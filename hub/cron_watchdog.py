#!/usr/bin/env python3
"""Zero-token stall watchdog: auto-retry transient PR delivery failures & alert on stalled tasks/PRs.

Intended to run via cron every 10 minutes:
  */10 * * * * /usr/bin/python3 ~/.agent-autoloop/bin/cron_watchdog.py >> ~/.agent-autoloop/logs/watchdog-cron.log 2>&1

Responsibilities:
  1. Transient `delivery=failure` PRs (network/API drops, interrupted reviewer):
     re-emit `pull_request.synchronize` up to MAX_RETRIES times (with RETRY_COOLDOWN_S backoff)
     so transient hiccups never leave a PR silently stuck forever.
  2. Silent-stall alerting (> STALL_ALERT_S = 30 min):
     detect tasks stuck in `blocked` or `review` (`experiment`/`develop`) and non-transient or
     retry-exhausted `delivery=failure` PRs; write to watchdog-alerts.log and emit a deduplicated
     `watchdog.stalled` event via `agent-autoloop emit`.
"""
from __future__ import annotations

from datetime import datetime, timezone
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hub_config  # noqa: E402
import tasks  # noqa: E402

ROOT = hub_config.ROOT
STATE_FILE = ROOT / "logs" / "watchdog-state.json"
ALERT_LOG = ROOT / "logs" / "watchdog-alerts.log"

MAX_RETRIES = 3
RETRY_COOLDOWN_S = 600      # 10 min between retries
STALL_ALERT_S = 1800        # 30 min before emitting a stall alert
SELFHEAL_COOLDOWN_S = 86400 # 24 h dedup per error fingerprint
MAX_SELFHEAL_PER_DAY = 3    # hard daily budget to prevent runaway self-heal loops
POST_DEPLOY_ROLLBACK_WINDOW_S = 1800  # auto-rollback live bin/ if fresh traceback hits within 30 min of deploy

TRANSIENT_DELIVERY_RE = re.compile(
    r"(审查没有完成|Command failed:\s*gh api|Failed to connect|timed out|timeout|"
    r"Connection reset|GnuTLS|unexpected EOF|502|503|504|temporarily unavailable)",
    re.IGNORECASE,
)

TRANSIENT_TASK_ERROR_RE = re.compile(
    r"(GPU runner exited without a final receipt|Connection reset|Connection refused|"
    r"Broken pipe|timed out|timeout|temporarily unavailable|502|503|504|"
    r"ssh: connect to host|kex_exchange_identification|Could not resolve hostname|"
    r"gpu busy|Network is unreachable|"
    r"Codex独立审查尚未完成|Codex 未完成独立审查|审查没有完成|review_unavailable|隔离检查机忙)",
    re.IGNORECASE,
)

TRANSIENT_DIAGNOSIS_KINDS = frozenset({
    "review_unavailable",
    "model_network",
    "checkout",
    "github_read",
    "github_publish",
    "interrupted",
})

HUB_CODE_ERROR_RE = re.compile(
    r"\b(AttributeError|TypeError|NameError|KeyError|ImportError|ModuleNotFoundError|"
    r"SyntaxError|IndentationError|UnboundLocalError|ZeroDivisionError)\b"
)

HUB_FRAME_RE = re.compile(r'File "[^"]*[\\/](?:bin|hub|scripts)[\\/]([A-Za-z0-9_.-]+\.py)", line (\d+)')
HUB_TS_FRAME_RE = re.compile(r'(?:file://)?[^\s()]*[\\/](?:bin|hub|scripts)[\\/]([A-Za-z0-9_.-]+\.(?:ts|mjs|js)):(\d+)(?::\d+)?')
HUB_TS_ERROR_RE = re.compile(
    r'^\s*(TypeError|ReferenceError|SyntaxError|RangeError|URIError|ERR_[A-Z0-9_]+|Error):\s*(.+)$'
)
SELFHEAL_LOG_GLOBS = (
    "watchdog-cron.log",
    "gpu-lane.log",
    "worker*.log",
    "plan*.log",
    "scheduler*.log",
    "reflect*.log",
    "deploy*.log",
    "neat-freak*.log",
    "delivery*.log",
    "feishu*.log",
    "routine*.log",
)

_SENSITIVE_PATH_RE = re.compile(r"(?:/home/[^/\s'\"]+|/Users/[^/\s'\"]+|[A-Za-z]:\\Users\\[^\\\s'\"]+)")
_PRIVATE_IP_RE = re.compile(
    r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|"
    r"172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3})\b"
)
_SECRET_TOKEN_RE = re.compile(
    r"(?:Bearer\s+[A-Za-z0-9._~+/=-]{8,}|"
    r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat|sk|sl)_[A-Za-z0-9_-]{12,}\b|"
    r"\bsk-(?:proj-)?[A-Za-z0-9_-]{12,}\b|"
    r"\bAKIA[0-9A-Z]{16}\b)",
    re.IGNORECASE,
)


def is_transient_delivery_failure(description: str) -> bool:
    return bool(description and TRANSIENT_DELIVERY_RE.search(description))


def is_transient_task_error(error: str, result_json: str = "") -> bool:
    if error and (HUB_CODE_ERROR_RE.search(error) or "Traceback (most recent call last):" in error):
        return False
    if error and TRANSIENT_TASK_ERROR_RE.search(error):
        return True
    if result_json:
        try:
            payload = json.loads(result_json)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            diag = payload.get("diagnosis")
            if isinstance(diag, dict) and str(diag.get("kind") or "") in TRANSIENT_DIAGNOSIS_KINDS:
                return True
    return False


def sanitize_incident_text(text: str) -> str:
    """Strip local home paths, private IPs, and token-like secrets before creating a public hub task."""
    cleaned = _SENSITIVE_PATH_RE.sub("<HOME>", text or "")
    cleaned = _PRIVATE_IP_RE.sub("<PRIVATE_IP>", cleaned)
    cleaned = _SECRET_TOKEN_RE.sub("<REDACTED_TOKEN>", cleaned)
    return cleaned


def incident_fingerprint(module: str, exc_type: str, message: str) -> str:
    norm_msg = re.sub(r"\b\d+\b", "<N>", sanitize_incident_text(message).strip())[:160]
    raw = f"{module}|{exc_type}|{norm_msg}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


NON_BUG_WORKER_RUNTIME_RE = re.compile(
    r"(?:No code changes produced|隔离 CPU 检查未返回结果|Task no longer running)",
    re.I,
)


def extract_hub_tracebacks(text: str, source_name: str) -> list[dict]:
    """Extract hub Python tracebacks referencing bin/hub/scripts/*.py from a log tail."""
    incidents: list[dict] = []
    if not text or "Traceback (most recent call last):" not in text:
        return incidents
    blocks = text.split("Traceback (most recent call last):")
    for raw_block in blocks[1:]:
        lines = [ln.rstrip() for ln in raw_block.splitlines()[:30]]
        frames = [m for ln in lines for m in HUB_FRAME_RE.finditer(ln)]
        if not frames:
            continue
        last_frame = frames[-1]
        module = last_frame.group(1)
        line_no = last_frame.group(2)
        exc_line = ""
        for ln in lines:
            stripped = ln.strip()
            if HUB_CODE_ERROR_RE.match(stripped) or re.match(r"^[A-Z][A-Za-z0-9_]*Error:", stripped):
                exc_line = stripped
                break
        if not exc_line:
            continue
        exc_type = exc_line.split(":", 1)[0].strip()
        if exc_type == "RuntimeError" and NON_BUG_WORKER_RUNTIME_RE.search(exc_line):
            continue
        summary = sanitize_incident_text(exc_line)[:220]
        snippet = sanitize_incident_text("\n".join(lines[:14]))[:600]
        fp = incident_fingerprint(module, exc_type, exc_line)
        incidents.append({
            "fingerprint": fp,
            "module": module,
            "line": line_no,
            "exc_type": exc_type,
            "summary": summary,
            "snippet": snippet,
            "source": source_name,
        })
    return incidents


def extract_hub_ts_errors(text: str, source_name: str) -> list[dict]:
    """Extract Node/TypeScript runtime exceptions referencing bin/hub/scripts/*.{ts,js,mjs}."""
    incidents: list[dict] = []
    if not text:
        return incidents
    lines = text.splitlines()
    for idx, raw in enumerate(lines):
        m_err = HUB_TS_ERROR_RE.match(raw)
        if not m_err:
            continue
        exc_type = m_err.group(1).strip()
        if exc_type == "Error" and TRANSIENT_DELIVERY_RE.search(raw):
            continue
        window = lines[idx : idx + 15]
        frames = [fm for ln in window[1:] for fm in HUB_TS_FRAME_RE.finditer(ln)]
        if not frames:
            continue
        first_frame = frames[0]
        module = first_frame.group(1)
        line_no = first_frame.group(2)
        summary = sanitize_incident_text(raw.strip())[:220]
        snippet = sanitize_incident_text("\n".join(window[:10]))[:600]
        fp = incident_fingerprint(module, exc_type, raw.strip())
        incidents.append({
            "fingerprint": fp,
            "module": module,
            "line": line_no,
            "exc_type": exc_type,
            "summary": summary,
            "snippet": snippet,
            "source": source_name,
        })
    return incidents


def extract_all_hub_incidents(text: str, source_name: str) -> list[dict]:
    """Extract both Python tracebacks and Node/TS exceptions from a log or error blob."""
    out = extract_hub_tracebacks(text, source_name)
    out.extend(extract_hub_ts_errors(text, source_name))
    return out


def parse_iso_ts(value: str | None) -> float | None:
    if not value:
        return None
    try:
        raw = value.replace("Z", "+00:00")
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def load_state(path: Path = STATE_FILE) -> dict:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("retries", {})
                data.setdefault("task_retries", {})
                data.setdefault("alerts", {})
                data.setdefault("selfheal", {})
                return data
        except Exception:
            pass
    return {"retries": {}, "task_retries": {}, "alerts": {}, "selfheal": {}}


def save_state(state: dict, path: Path = STATE_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def build_emit_command(cli: Path, payload: dict) -> list[str]:
    cmd = [str(cli), "emit", str(payload["type"])]
    for flag, key in (("--id", "id"), ("--subject", "subject"), ("--summary", "summary"), ("--detail", "detail"), ("--link", "link")):
        val = payload.get(key)
        if val:
            cmd += [flag, str(val)]
    return cmd


def build_delivery_run_command(cli: Path, repo: str, number: int, reason: str, rule_name: str | None = None) -> list[str]:
    short = repo.split("/")[-1]
    rule = rule_name or f"交付 · {short}"
    return [str(cli), "run", rule, "--subject", f"{repo}#{number}", "--reason", reason]


def emit_hub_event(payload: dict) -> bool:
    cli = Path(hub_config.resolve_cmd("agent-autoloop", fallback="~/.local/bin/agent-autoloop"))
    if not cli.exists():
        return False
    res = subprocess.run(
        build_emit_command(cli, payload),
        capture_output=True,
        text=True,
        timeout=30,
    )
    return res.returncode == 0


def discover_active_codex_models(codex_home: Path | None = None) -> list[str]:
    """Read Codex CLI's live models_cache.json and return supported model slugs ordered by priority."""
    return hub_config.discover_codex_models(codex_home)


def sync_codex_models(*, codex_home: Path | None = None, rules_path: Path | None = None) -> list[str]:
    """Auto-heal stale Codex model names in config.toml and rules.json using live models_cache.json or codex_provider."""
    home = codex_home or Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    provider = hub_config.get_codex_provider()
    prov_model = str(provider.get("model") or "").strip() if isinstance(provider, dict) else ""
    if prov_model:
        active = [prov_model]
    else:
        active = discover_active_codex_models(home)
    if not active:
        return []
    preferred = active[0]
    valid = set(active)
    changes: list[str] = []

    cfg_toml = home / "config.toml"
    if cfg_toml.exists():
        try:
            raw = cfg_toml.read_text(encoding="utf-8")
            # Do not overwrite model when a custom model_provider (e.g. OpenAI-compatible gateway) is configured.
            has_custom_provider = bool(re.search(r'^\s*model_provider\s*=\s*"(?!openai")[^"]+"', raw, flags=re.MULTILINE))
            m = re.search(r'^(model\s*=\s*")([^"]+)(")', raw, flags=re.MULTILINE)
            if not has_custom_provider and m and m.group(2) not in valid:
                old = m.group(2)
                updated = raw[:m.start()] + f'{m.group(1)}{preferred}{m.group(3)}' + raw[m.end():]
                tmp = cfg_toml.with_suffix(".toml.tmp")
                tmp.write_text(updated, encoding="utf-8")
                tmp.replace(cfg_toml)
                changes.append(f"config.toml:{old}->{preferred}")
        except Exception:
            pass

    rpath = rules_path if rules_path is not None else (ROOT / "rules.json")
    if rpath.exists():
        try:
            data = json.loads(rpath.read_text(encoding="utf-8"))
            agents = data.get("agents") if isinstance(data, dict) else None
            dirty = False
            if isinstance(agents, dict):
                for name, spec in agents.items():
                    if not isinstance(spec, dict) or spec.get("use") != "codex":
                        continue
                    old = str(spec.get("model") or "").strip()
                    if old and old not in valid:
                        spec["model"] = preferred
                        changes.append(f"rules.json:{name}:{old}->{preferred}")
                        dirty = True
            if dirty:
                tmp = rpath.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                tmp.replace(rpath)
        except Exception:
            pass
    return changes


def trigger_delivery_retry(repo: str, number: int, reason: str) -> bool:
    cli = Path(hub_config.resolve_cmd("agent-autoloop", fallback="~/.local/bin/agent-autoloop"))
    if not cli.exists():
        return False
    repo_cfg = hub_config.get_repo_policy(repo)
    rule_name = str(repo_cfg.get("delivery_rule") or "").strip() or None
    res = subprocess.run(
        build_delivery_run_command(cli, repo, number, reason, rule_name=rule_name),
        capture_output=True,
        text=True,
        timeout=30,
    )
    return res.returncode == 0


def list_open_deliver_prs(repo: str, gh_bin: str) -> list[dict]:
    try:
        res = subprocess.run(
            [
                gh_bin, "pr", "list", "-R", repo, "--state", "open",
                "--json", "number,title,headRefOid,updatedAt,labels,statusCheckRollup",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if res.returncode != 0 or not res.stdout.strip():
        return []
    try:
        prs = json.loads(res.stdout)
    except ValueError:
        return []
    return [
        pr for pr in prs
        if any((lb.get("name") == "deliver") for lb in (pr.get("labels") or []))
    ]


def latest_delivery_status(repo: str, head: str, gh_bin: str) -> tuple[str, str, float | None]:
    try:
        res = subprocess.run(
            [gh_bin, "api", f"repos/{repo}/commits/{head}/statuses"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "", "", None
    if res.returncode != 0 or not res.stdout.strip():
        return "", "", None
    try:
        statuses = json.loads(res.stdout)
    except ValueError:
        return "", "", None
    for item in statuses:
        if item.get("context") == "delivery":
            return (
                str(item.get("state") or ""),
                str(item.get("description") or ""),
                parse_iso_ts(item.get("updated_at") or item.get("created_at")),
            )
    return "", "", None


def record_alert(alert_key: str, subject: str, summary: str, state: dict, *, now: float, emitter=emit_hub_event, alert_log: Path = ALERT_LOG) -> bool:
    if alert_key in state["alerts"]:
        return False
    alert_log.parent.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
    with alert_log.open("a", encoding="utf-8") as f:
        f.write(f"[{ts}] STALL {subject}: {summary}\n")
    emitter({
        "id": f"watchdog-alert-{alert_key}",
        "source": "cron-watchdog",
        "type": "watchdog.stalled",
        "subject": subject,
        "summary": summary[:200],
        "detail": json.dumps({"alert_key": alert_key, "subject": subject, "summary": summary}, ensure_ascii=False),
    })
    state["alerts"][alert_key] = ts
    return True


def check_prs(repos: list[str], state: dict, *, now: float, gh_bin: str, list_prs_fn=list_open_deliver_prs, status_fn=latest_delivery_status, retry_fn=trigger_delivery_retry, emitter=emit_hub_event, alert_log: Path = ALERT_LOG) -> dict:
    retried: list[str] = []
    alerted: list[str] = []
    for repo in repos:
        for pr in list_prs_fn(repo, gh_bin):
            number = int(pr["number"])
            head = str(pr.get("headRefOid") or "")
            if not head:
                continue
            st, desc, updated_ts = status_fn(repo, head, gh_bin)
            if st != "failure":
                continue
            age_s = (now - updated_ts) if updated_ts is not None else STALL_ALERT_S + 1
            retry_key = f"{repo}#{number}@{head[:12]}"
            rec = state["retries"].get(retry_key) or {"count": 0, "last_at": 0.0}
            if is_transient_delivery_failure(desc) and rec["count"] < MAX_RETRIES:
                if now - float(rec.get("last_at", 0.0)) >= RETRY_COOLDOWN_S:
                    attempt = int(rec["count"]) + 1
                    reason = f"watchdog transient delivery retry ({attempt}/{MAX_RETRIES}): {desc[:120]}"
                    ok = retry_fn(repo, number, reason)
                    if ok:
                        state["retries"][retry_key] = {"count": attempt, "last_at": now}
                        retried.append(retry_key)
                        continue
                else:
                    continue
            if age_s >= STALL_ALERT_S:
                akey = f"pr:{repo}#{number}@{head[:12]}:{int(updated_ts or 0)}"
                msg = f"PR #{number} ({head[:12]}) delivery=failure 停摆 {int(age_s // 60)} 分钟：{desc[:140]}"
                if record_alert(akey, f"{repo}#{number}", msg, state, now=now, emitter=emitter, alert_log=alert_log):
                    alerted.append(f"{repo}#{number}")
    return {"retried": retried, "alerted": alerted}


def auto_retry_transient_tasks(db, state: dict, *, now: float, dry_run: bool = False) -> list[str]:
    """Tier 1: automatically retry blocked tasks whose error is clearly transient infra noise."""
    retried: list[str] = []
    state.setdefault("task_retries", {})
    rows = db.execute(
        "SELECT id, repo, kind, state, updated, error, result FROM tasks WHERE state='blocked' AND kind IN ('experiment', 'develop')"
    ).fetchall()
    for row in rows:
        tid = str(row["id"])
        err = str(row["error"] or "")
        res_json = str(row["result"] or "")
        if not is_transient_task_error(err, res_json):
            continue
        rec = state["task_retries"].get(tid) or {"count": 0, "last_at": 0.0}
        if int(rec.get("count", 0)) >= MAX_RETRIES:
            continue
        if now - float(rec.get("last_at", 0.0)) < RETRY_COOLDOWN_S:
            continue
        if not dry_run:
            attempt = int(rec.get("count", 0)) + 1
            now_iso = tasks.now()
            with db:
                changed = db.execute(
                    "UPDATE tasks SET state='ready', updated=? WHERE id=? AND state='blocked'",
                    (now_iso, tid),
                ).rowcount
                if changed != 1:
                    continue
                db.execute(
                    "INSERT INTO history(task,at,state,detail) VALUES(?,?,?,?)",
                    (tid, now_iso, "ready", f"watchdog Tier-1 transient auto-retry ({attempt}/{MAX_RETRIES})"),
                )
            tasks.write_handoff(db, tid)
            state["task_retries"][tid] = {"count": attempt, "last_at": now}
        retried.append(tid)
    return retried


def resolve_selfheal_repo() -> str | None:
    cfg = hub_config.load_hub_config()
    explicit = str(cfg.get("selfheal_repo") or "").strip()
    if explicit:
        return explicit
    for repo in hub_config.get_all_repos():
        if repo.lower().endswith("/autoloop-hub"):
            return repo
    return None


def queue_selfheal_incidents(
    db,
    state: dict,
    *,
    now: float,
    log_dir: Path | None = None,
    hub_repo: str | None = None,
    dry_run: bool = False,
) -> list[str]:
    """Tier 2: detect real hub Python tracebacks and queue deduplicated self-heal develop tasks."""
    target_repo = hub_repo or resolve_selfheal_repo()
    if not target_repo:
        return []
    state.setdefault("selfheal", {})
    recent_24h = [
        ts for ts in state["selfheal"].values()
        if isinstance(ts, (int, float)) and (now - float(ts)) < SELFHEAL_COOLDOWN_S
    ]
    remaining_budget = max(0, MAX_SELFHEAL_PER_DAY - len(recent_24h))
    if remaining_budget == 0:
        return []

    ldir = log_dir if log_dir is not None else (ROOT / "logs")
    incidents_by_fp: dict[str, dict] = {}
    scanned_logs: list[Path] = []
    if ldir.is_dir():
        seen_names: set[str] = set()
        for pat in SELFHEAL_LOG_GLOBS:
            for fpath in sorted(ldir.glob(pat)):
                if fpath.is_file() and fpath.name not in seen_names:
                    seen_names.add(fpath.name)
                    scanned_logs.append(fpath)
    for fpath in scanned_logs:
        try:
            tail = fpath.read_text(encoding="utf-8", errors="ignore")[-24_000:]
        except OSError:
            continue
        for inc in extract_all_hub_incidents(tail, fpath.name):
            incidents_by_fp[inc["fingerprint"]] = inc

    work_root = ROOT / "tasks" / "work"
    for row in db.execute(
        "SELECT id, error FROM tasks WHERE state='blocked' AND kind IN ('develop', 'experiment', 'plan', 'routine')"
    ).fetchall():
        tid = str(row["id"])
        if tid.startswith("selfheal-"):
            continue
        err_txt = str(row["error"] or "")
        if err_txt:
            for inc in extract_all_hub_incidents(err_txt, f"{tid}/tasks.error"):
                incidents_by_fp[inc["fingerprint"]] = inc
        if work_root.is_dir():
            fdir = work_root / tid
            if fdir.is_dir():
                for flog in sorted(fdir.glob("failure-*.log"))[-2:]:
                    try:
                        txt = flog.read_text(encoding="utf-8", errors="ignore")[-8_000:]
                    except OSError:
                        continue
                    for inc in extract_all_hub_incidents(txt, f"{tid}/{flog.name}"):
                        incidents_by_fp[inc["fingerprint"]] = inc

    queued: list[str] = []
    for fp, inc in incidents_by_fp.items():
        if len(queued) >= remaining_budget:
            break
        last_seen = state["selfheal"].get(fp)
        if isinstance(last_seen, (int, float)) and (now - float(last_seen)) < SELFHEAL_COOLDOWN_S:
            continue
        tid = f"selfheal-{fp}"
        if db.execute("SELECT id FROM tasks WHERE id=?", (tid,)).fetchone():
            state["selfheal"][fp] = now
            continue
        title = f"self-heal: fix {inc['exc_type']} in {inc['module']} ({fp})"
        goal = (
            f"Automated Tier-2 hub self-healing incident `{fp}` detected in `{inc['source']}`.\n"
            f"Location: `{inc['module']}` line {inc['line']} — `{inc['summary']}`.\n"
            f"Sanitized traceback excerpt:\n```\n{inc['snippet']}\n```\n"
            "Requirements: diagnose the root cause strictly inside `hub/` or `scripts/`, apply a minimal fix, "
            "add a regression unit test reproducing this exact failure, and never touch secrets, permissions, "
            "branch protection, or experiment contracts."
        )
        acceptance = (
            "Root cause fixed strictly under hub/ or scripts/, regression unit test added and passing, "
            "scripts/sanitize_check.py clean, and cross-platform CI + independent review pass."
        )
        if not dry_run:
            try:
                tasks.add(
                    db,
                    {
                        "id": tid,
                        "title": title,
                        "goal": goal,
                        "acceptance": acceptance,
                        "priority": 1,
                        "dependencies": [],
                        "kind": "develop",
                        "repo": target_repo,
                        "spec": {},
                    },
                    source="watchdog-selfheal",
                )
                state["selfheal"][fp] = now
            except ValueError:
                continue
        queued.append(tid)
    return queued


def maybe_rollback_recent_deploy(
    incidents: list[dict],
    state: dict,
    *,
    now: float,
    bin_dir: Path | None = None,
    dry_run: bool = False,
    rollback_runner=None,
    alert_log: Path = ALERT_LOG,
) -> str | None:
    """Tier-3 runtime guard: if a hub traceback hits within 30 min of a deploy, auto-rollback live bin/."""
    if not incidents:
        return None
    bdir = bin_dir if bin_dir is not None else (ROOT / "bin")
    sha_file = bdir / "deployed_sha.txt"
    if not sha_file.exists():
        return None
    try:
        deploy_mtime = sha_file.stat().st_mtime
        deployed_sha = sha_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not deployed_sha or (now - deploy_mtime) > POST_DEPLOY_ROLLBACK_WINDOW_S:
        return None
    state.setdefault("rolled_back_shas", {})
    if deployed_sha in state["rolled_back_shas"]:
        return None

    manifest_file = bdir / "deployed_files.json"
    deployed_names: set[str] = set()
    if manifest_file.exists():
        try:
            loaded = json.loads(manifest_file.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                deployed_names = {str(x) for x in loaded}
        except Exception:
            pass
    if deployed_names and not any(inc.get("module") in deployed_names for inc in incidents):
        return None

    if dry_run:
        return deployed_sha

    if rollback_runner is not None:
        ok = bool(rollback_runner(deployed_sha))
    else:
        deployer = bdir / "safe_deploy_hub.py"
        if not deployer.exists():
            return None
        res = subprocess.run(
            [sys.executable, str(deployer), "--rollback", "--hub-root", str(ROOT)],
            capture_output=True, text=True, timeout=60,
        )
        ok = res.returncode == 0
    if ok:
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        state["rolled_back_shas"][deployed_sha] = ts
        alert_log.parent.mkdir(parents=True, exist_ok=True)
        mods = sorted({str(i.get("module")) for i in incidents if i.get("module")})
        with alert_log.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] POST_DEPLOY_ROLLBACK sha={deployed_sha[:12]} modules={','.join(mods)}\n")
        return deployed_sha
    return None


def latest_main_ci_runs(repo: str, gh_bin: str) -> list[dict]:
    try:
        res = subprocess.run(
            [
                gh_bin, "run", "list", "-R", repo, "--branch", "main",
                "--limit", "10", "--json", "headSha,status,conclusion,workflowName,url",
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if res.returncode != 0 or not res.stdout.strip():
        return []
    try:
        data = json.loads(res.stdout)
        return data if isinstance(data, list) else []
    except ValueError:
        return []


def check_post_merge_main_ci(
    db,
    repos: list[str],
    state: dict,
    *,
    now: float,
    gh_bin: str,
    runs_fn=latest_main_ci_runs,
    dry_run: bool = False,
) -> list[str]:
    """Queue a clean `git revert` PR task when a newly merged commit turns `main` CI red (per-workflow)."""
    queued: list[str] = []
    state.setdefault("reverted_shas", {})
    for repo in repos:
        runs = runs_fn(repo, gh_bin)
        if len(runs) < 2:
            continue
        by_wf: dict[str, list[dict]] = {}
        for r in runs:
            wf = str(r.get("workflowName") or "default")
            by_wf.setdefault(wf, []).append(r)
        for wf_name, wf_runs in by_wf.items():
            if len(wf_runs) < 2:
                continue
            latest, prev = wf_runs[0], wf_runs[1]
            if latest.get("status") != "completed" or latest.get("conclusion") != "failure":
                continue
            if prev.get("conclusion") != "success":
                continue
            sha = str(latest.get("headSha") or "").strip()
            if not sha or sha == str(prev.get("headSha") or "").strip():
                continue
            key = f"{repo}@{sha[:12]}"
            if key in state["reverted_shas"]:
                continue
            tid = f"revert-main-{sha[:12]}"
            if db.execute("SELECT id FROM tasks WHERE id=?", (tid,)).fetchone():
                state["reverted_shas"][key] = now
                continue
            if not dry_run:
                try:
                    tasks.add(
                        db,
                        {
                            "id": tid,
                            "title": f"auto-revert: main CI regression on {sha[:12]}",
                            "goal": (
                                f"Post-merge CI workflow `{wf_name}` failed on `main` commit `{sha}` "
                                "after the preceding `main` run succeeded. Run `git revert --no-edit "
                                f"{sha}` on a new branch, verify all tests and sanitize checks pass, and open a clean "
                                "Revert PR labeled `deliver` for independent GPT/Gemini review and Squash auto-merge "
                                "(never force-push `main`)."
                            ),
                            "acceptance": (
                                f"Clean revert PR for `{sha[:12]}` passes CI, sanitize gate, and independent review, "
                                "restoring `main` to green without rewriting git history."
                            ),
                            "priority": 0,
                            "dependencies": [],
                            "kind": "develop",
                            "repo": repo,
                            "spec": {},
                        },
                        source="watchdog-post-merge-revert",
                    )
                    state["reverted_shas"][key] = now
                except ValueError:
                    continue
            queued.append(tid)
    return queued


def check_tasks(db, state: dict, *, now: float, emitter=emit_hub_event, alert_log: Path = ALERT_LOG, dry_run: bool = False) -> list[str]:
    alerted: list[str] = []
    rows = db.execute(
        "SELECT id, repo, kind, state, updated, error FROM tasks WHERE state IN ('blocked', 'review') AND kind IN ('experiment', 'develop')"
    ).fetchall()
    for row in rows:
        updated_ts = parse_iso_ts(row["updated"])
        if updated_ts is None:
            continue
        age_s = now - updated_ts
        if age_s < STALL_ALERT_S:
            continue
        akey = f"task:{row['id']}:{row['state']}:{row['updated']}"
        err = (row["error"] or "").strip().replace("\n", " ")[:120]
        detail = f"（{err}）" if err else ""
        msg = f"任务 {row['id']} ({row['kind']}) 停在 {row['state']} 已 {int(age_s // 60)} 分钟{detail}"
        if dry_run:
            if akey not in state["alerts"]:
                alerted.append(row["id"])
        elif record_alert(akey, f"{row['repo']}::{row['id']}", msg, state, now=now, emitter=emitter, alert_log=alert_log):
            alerted.append(row["id"])
    return alerted


def run_watchdog(*, now: float | None = None, state_file: Path = STATE_FILE, alert_log: Path = ALERT_LOG, dry_run: bool = False) -> dict:
    ts = time.time() if now is None else now
    state = load_state(state_file)
    synced_models = [] if dry_run else sync_codex_models()
    gh_bin = hub_config.resolve_cmd("gh", fallback="~/.local/bin/gh")
    repos = hub_config.get_all_repos()
    pr_res = {"retried": [], "alerted": []} if dry_run else check_prs(repos, state, now=ts, gh_bin=gh_bin, alert_log=alert_log)
    db = tasks.connect()
    try:
        task_retried = auto_retry_transient_tasks(db, state, now=ts, dry_run=dry_run)
        if not dry_run:
            try:
                import routine_worker
                routine_worker.recover_expired_routine_orphans(db, now=ts)
            except Exception:
                pass
        selfheal_queued = queue_selfheal_incidents(db, state, now=ts, dry_run=dry_run)
        # Collect ONLY post-deploy hub tracebacks for Tier-3 runtime rollback check
        recent_incidents: list[dict] = []
        ldir = ROOT / "logs"
        sha_file = ROOT / "bin" / "deployed_sha.txt"
        deploy_mtime = 0.0
        deployed_sha = ""
        if sha_file.is_file():
            try:
                deploy_mtime = sha_file.stat().st_mtime
                deployed_sha = sha_file.read_text(encoding="utf-8").strip()
            except OSError:
                pass
        deploy_offsets: dict[str, int] = {}
        offsets_file = ROOT / "state" / "deployed_log_offsets.json"
        if offsets_file.is_file() and deployed_sha:
            try:
                odata = json.loads(offsets_file.read_text(encoding="utf-8"))
                if isinstance(odata, dict) and str(odata.get("sha") or "") == deployed_sha:
                    raw_off = odata.get("offsets") or {}
                    if isinstance(raw_off, dict):
                        deploy_offsets = {str(k): max(0, int(v)) for k, v in raw_off.items()}
            except (OSError, ValueError, TypeError):
                pass
        if deployed_sha and (ts - deploy_mtime) <= POST_DEPLOY_ROLLBACK_WINDOW_S:
            for fname in ("watchdog-cron.log", "gpu-lane.log"):
                fpath = ldir / fname
                if not fpath.is_file():
                    continue
                try:
                    st = fpath.stat()
                    if fname not in deploy_offsets and st.st_mtime <= deploy_mtime:
                        continue
                    start_off = deploy_offsets.get(fname, 0)
                    if start_off > st.st_size:
                        start_off = 0  # log rotated after deploy
                    if fname in deploy_offsets and st.st_size <= start_off:
                        continue
                    with fpath.open("rb") as fh:
                        if start_off > 0:
                            fh.seek(start_off)
                        chunk = fh.read()[-16_000:].decode("utf-8", errors="replace")
                    if chunk.strip():
                        recent_incidents.extend(extract_hub_tracebacks(chunk, fname))
                except OSError:
                    pass
        rolled_back = maybe_rollback_recent_deploy(recent_incidents, state, now=ts, dry_run=dry_run, alert_log=alert_log)
        revert_queued = [] if dry_run else check_post_merge_main_ci(db, repos, state, now=ts, gh_bin=gh_bin, dry_run=dry_run)
        task_alerts = check_tasks(db, state, now=ts, alert_log=alert_log, dry_run=dry_run)
    finally:
        db.close()
    if not dry_run:
        save_state(state, state_file)
    return {
        "synced_models": synced_models,
        "retried": pr_res["retried"],
        "task_retried": task_retried,
        "selfheal_queued": selfheal_queued,
        "rolled_back": rolled_back,
        "revert_queued": revert_queued,
        "pr_alerts": pr_res["alerted"],
        "task_alerts": task_alerts,
    }


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Zero-token stall watchdog and Tier 1/2/3 self-healing trigger.")
    ap.add_argument("--dry-run", action="store_true", help="Inspect state without mutating tasks, configs, or alerts")
    cli_args = ap.parse_args()
    summary = run_watchdog(dry_run=cli_args.dry_run)
    prefix = "WATCHDOG_DRY_RUN_OK" if cli_args.dry_run else "WATCHDOG_OK"
    print(
        f"{prefix} synced_models={len(summary['synced_models'])} retried={len(summary['retried'])} "
        f"task_retried={len(summary['task_retried'])} selfheal={len(summary['selfheal_queued'])} "
        f"rollback={1 if summary['rolled_back'] else 0} revert={len(summary['revert_queued'])} "
        f"pr_alerts={len(summary['pr_alerts'])} task_alerts={len(summary['task_alerts'])}"
    )
