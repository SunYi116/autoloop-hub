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

TRANSIENT_DELIVERY_RE = re.compile(
    r"(审查没有完成|Command failed:\s*gh api|Failed to connect|timed out|timeout|"
    r"Connection reset|GnuTLS|unexpected EOF|502|503|504|temporarily unavailable)",
    re.IGNORECASE,
)


def is_transient_delivery_failure(description: str) -> bool:
    return bool(description and TRANSIENT_DELIVERY_RE.search(description))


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
                data.setdefault("alerts", {})
                return data
        except Exception:
            pass
    return {"retries": {}, "alerts": {}}


def save_state(state: dict, path: Path = STATE_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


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
    home = codex_home or Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    cache = home / "models_cache.json"
    if not cache.exists():
        return []
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
    except Exception:
        return []
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return []
    listed = [m for m in models if isinstance(m, dict) and m.get("slug") and m.get("visibility") == "list"]
    pool = listed or [m for m in models if isinstance(m, dict) and m.get("slug")]
    pool.sort(key=lambda m: (int(m.get("priority", 999)) if str(m.get("priority", "")).isdigit() else 999, str(m.get("slug"))))
    seen: list[str] = []
    for item in pool:
        slug = str(item["slug"]).strip()
        if slug and slug not in seen:
            seen.append(slug)
    return seen


def sync_codex_models(*, codex_home: Path | None = None, rules_path: Path | None = None) -> list[str]:
    """Auto-heal stale Codex model names in config.toml and rules.json using live models_cache.json."""
    home = codex_home or Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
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
            m = re.search(r'^(model\s*=\s*")([^"]+)(")', raw, flags=re.MULTILINE)
            if m and m.group(2) not in valid:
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
    res = subprocess.run(
        [
            gh_bin, "pr", "list", "-R", repo, "--state", "open",
            "--json", "number,title,headRefOid,updatedAt,labels,statusCheckRollup",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return []
    prs = json.loads(res.stdout)
    return [
        pr for pr in prs
        if any((lb.get("name") == "deliver") for lb in (pr.get("labels") or []))
    ]


def latest_delivery_status(repo: str, head: str, gh_bin: str) -> tuple[str, str, float | None]:
    res = subprocess.run(
        [gh_bin, "api", f"repos/{repo}/commits/{head}/statuses"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return "", "", None
    statuses = json.loads(res.stdout)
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
            if age_s >= STALL_ALERT_S:
                akey = f"pr:{repo}#{number}@{head[:12]}:{int(updated_ts or 0)}"
                msg = f"PR #{number} ({head[:12]}) delivery=failure 停摆 {int(age_s // 60)} 分钟：{desc[:140]}"
                if record_alert(akey, f"{repo}#{number}", msg, state, now=now, emitter=emitter, alert_log=alert_log):
                    alerted.append(f"{repo}#{number}")
    return {"retried": retried, "alerted": alerted}


def check_tasks(db, state: dict, *, now: float, emitter=emit_hub_event, alert_log: Path = ALERT_LOG) -> list[str]:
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
        if record_alert(akey, f"{row['repo']}::{row['id']}", msg, state, now=now, emitter=emitter, alert_log=alert_log):
            alerted.append(row["id"])
    return alerted


def run_watchdog(*, now: float | None = None, state_file: Path = STATE_FILE, alert_log: Path = ALERT_LOG) -> dict:
    ts = time.time() if now is None else now
    state = load_state(state_file)
    synced_models = sync_codex_models()
    gh_bin = hub_config.resolve_cmd("gh", fallback="~/.local/bin/gh")
    repos = hub_config.get_all_repos()
    pr_res = check_prs(repos, state, now=ts, gh_bin=gh_bin, alert_log=alert_log)
    db = tasks.connect()
    try:
        task_alerts = check_tasks(db, state, now=ts, alert_log=alert_log)
    finally:
        db.close()
    save_state(state, state_file)
    return {
        "synced_models": synced_models,
        "retried": pr_res["retried"],
        "pr_alerts": pr_res["alerted"],
        "task_alerts": task_alerts,
    }


if __name__ == "__main__":
    summary = run_watchdog()
    print(
        f"WATCHDOG_OK synced_models={len(summary['synced_models'])} retried={len(summary['retried'])} "
        f"pr_alerts={len(summary['pr_alerts'])} task_alerts={len(summary['task_alerts'])}"
    )
