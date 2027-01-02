#!/usr/bin/env python3
"""Autonomous non-coding Ops Manager / Scheduler for Autoloop Hub.

Role boundary (never overlaps with Claude Coordinator or Gemini Strategist):
  - Default LLM backend: DeepSeek (unlimited quota via OpenAI-compatible HTTP API), with
    read-only Codex CLI and zero-LLM deterministic fallbacks (never consumes Gemini quota).
  - Hard Python guardrails (not relying on model obedience):
      1. Fixed JSON action allowlist: `create_task`, `reprioritize`, `retry_task`,
         `post_digest`, `escalate_card`. Never edits source files, never merges PRs.
      2. Deterministic redline routing in Python: never creates `kind='experiment'`; repos in
         `proposal_only_repos` (or outside `auto_enqueue_repos` when configured) and tasks
         touching redline/architecture keywords are forced into `kind='plan'` draft or
         `escalate_card` instead of direct `develop` execution.
      3. Zero-token early-exit when queue depth is met, nothing changed (`ops_hash` within
         cooldown), or daily spawn cap is reached.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

_SELF_DIR = Path(__file__).resolve().parent
for _cand in (_SELF_DIR, _SELF_DIR.parent / "memory"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

import brain_index  # noqa: E402
import hub_config  # noqa: E402
import ops_inbox  # noqa: E402
import reflect_worker  # noqa: E402
import tasks  # noqa: E402

ROOT = hub_config.ROOT
TODO_LINE_RE = re.compile(r"^(?P<prefix>\s*-\s*\[\s\]\s+)(?P<body>.+?)\s*$")
REPO_TAG_RE = re.compile(r"^\[(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)\]\s*(?P<rest>.+)$")
ROUTINE_TAG_RE = re.compile(r"^\[routine\]\s*(?P<rest>.+)$", re.I)
SCHEDULED_MARK_RE = re.compile(r"<!--\s*scheduled:([A-Za-z0-9_-]+)\s*-->")
ALLOWED_ACTIONS = frozenset({"create_task", "reprioritize", "retry_task", "post_digest", "escalate_card"})
REDLINE_KEYWORD_RE = re.compile(
    r"\b(?:gpu|experiment|scale_up[a-z0-9_]*|frozen|contract|redline|secret|credential|rotate|permission|delete\s+data)\b"
    r"|实验主线|新开实验|冻结配置|红线|改合同|改方案|轮换密钥|删数据|停服|权限",
    re.I,
)
READONLY_TASK_RE = re.compile(
    r"(?:只读|不改源码|不改代码|不开\s*PR|仅做排查|只做排查|只做只读|不修改代码|read[- ]?only|no\s+code\s+changes|do\s+not\s+modify\s+code)",
    re.I,
)
SAFE_RETRY_KINDS = frozenset({
    "checkout",
    "github_read",
    "github_publish",
    "model_network",
    "review_unavailable",
    "interrupted",
    "worker",
    "format",
    "ops_retry",
})
VAGUE_TODO_RE = re.compile(
    r"(?:优化一下|重构一下|整理一下|改一下|完善一下|处理一下|修一下|看看这个|improve|refactor|clean\s*up|polish\s+this)",
    re.I,
)
CONCRETE_ANCHOR_RE = re.compile(
    r"(?:[A-Za-z0-9_.-]+\.(?:py|ts|js|json|md|yml|yaml|sh)|/[A-Za-z0-9_.-]+|--[a-z0-9-]+|PR\s*#?\d+|#[0-9]+|`[^`]+`)",
    re.I,
)
BATCH_ALL_RE = re.compile(r"^\s*(?:全按推荐|全部推荐|全选推荐|all\s+recommended|ok\s+all)\s*$", re.I)
BATCH_ITEM_RE = re.compile(r"(\d+)\s*[:：\-]?\s*([ABCabc]|跳过|skip)", re.I)
BATCH_STRICT_ITEMS_RE = re.compile(
    r"^\s*(?:\d+\s*[:：\-]?\s*(?:[ABCabc]|跳过|skip))(?:\s*[,，;；、]?\s*\d+\s*[:：\-]?\s*(?:[ABCabc]|跳过|skip))*\s*$",
    re.I,
)


def is_strict_batch_reply(reply_text: str) -> bool:
    """True only when the entire message is a bulk approval reply (never hijacks normal prose)."""
    if not isinstance(reply_text, str) or not reply_text.strip():
        return False
    return bool(BATCH_ALL_RE.match(reply_text) or BATCH_STRICT_ITEMS_RE.match(reply_text))


def parse_backlog_markdown(path: Path, default_repo: str) -> list[dict]:
    """Parse unchecked `- [ ]` TODO entries that have not yet been scheduled."""
    if not path.is_file():
        return []
    items: list[dict] = []
    for line_no, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        m = TODO_LINE_RE.match(raw)
        if not m:
            continue
        body = m.group("body")
        if SCHEDULED_MARK_RE.search(body) or reflect_worker.PROMOTED_MARK_RE.search(body):
            continue
        repo = default_repo
        rest = body
        is_routine = False
        rtm = ROUTINE_TAG_RE.match(body)
        if rtm:
            is_routine = True
            repo = tasks.ROUTINE_DEFAULT_REPO
            rest = rtm.group("rest").strip()
        else:
            rm = REPO_TAG_RE.match(body)
            if rm:
                repo = rm.group("repo")
                rest = rm.group("rest").strip()
        if "|" in rest:
            title, details = [part.strip() for part in rest.split("|", 1)]
        else:
            title, details = rest.strip(), ""
        if not title:
            continue
        items.append({
            "file": str(path),
            "line": line_no,
            "repo": repo,
            "routine": is_routine,
            "title": title[:140],
            "details": details[:600],
            "raw": raw,
        })
    return items


def mark_todo_scheduled(path: Path, line_no: int, task_id: str) -> bool:
    """Append `<!-- scheduled:<task-id> -->` to the exact TODO line idempotently."""
    if not path.is_file():
        return False
    with hub_config.file_lock(path.with_suffix(".lock"), blocking=True):
        lines = path.read_text(encoding="utf-8").splitlines()
        idx = line_no - 1
        if idx < 0 or idx >= len(lines):
            return False
        if SCHEDULED_MARK_RE.search(lines[idx]):
            return False
        lines[idx] = f"{lines[idx].rstrip()} <!-- scheduled:{task_id} -->"
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        tmp.replace(path)
    return True


def _resolve_backlog_files(root: Path, cfg: dict) -> list[Path]:
    raw_files = cfg.get("backlog_files")
    if isinstance(raw_files, list) and raw_files:
        out = []
        for item in raw_files:
            p = Path(os.path.expanduser(str(item)))
            if not p.is_absolute():
                p = root / p
            out.append(p)
        return out
    return [root / "todos.md"]


def _count_lint_backlog(root: Path) -> int:
    backlog = root / "brain" / "lint-backlog.md"
    if not backlog.is_file():
        return 0
    try:
        return sum(1 for ln in backlog.read_text(encoding="utf-8", errors="replace").splitlines() if TODO_LINE_RE.match(ln))
    except OSError:
        return 0


def _recent_watchdog_alerts(root: Path, limit: int = 5) -> list[str]:
    alert_log = root / "logs" / "watchdog-alerts.log"
    if not alert_log.is_file():
        return []
    try:
        lines = [ln.strip() for ln in alert_log.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    except OSError:
        return []
    return [brain_index.sanitize_brain_text(ln)[:180] for ln in lines[-limit:]]


def build_mise(
    db,
    root: Path,
    *,
    backlog_files: list[Path] | None = None,
    max_slots: int | None = None,
    open_prs: list[dict] | None = None,
) -> dict:
    """Assemble deterministic `ops-state.json` / `mise.json` snapshot (excluding timestamps from hash)."""
    root = Path(root)
    sched_cfg = hub_config.scheduler_config()
    files = backlog_files if backlog_files is not None else _resolve_backlog_files(root, sched_cfg)
    default_repo = hub_config.get_default_repo()
    enabled_repos = set(hub_config.get_all_repos())

    todos: list[dict] = []
    routine_todos: list[dict] = []
    for bf in files:
        for item in parse_backlog_markdown(bf, default_repo):
            if item.get("routine") or item["repo"] == tasks.ROUTINE_DEFAULT_REPO:
                routine_todos.append(item)
            elif item["repo"] in enabled_repos:
                todos.append(item)

    counts = {s: 0 for s in ("ready", "running", "review", "blocked", "done")}
    for row in db.execute("SELECT state, COUNT(*) AS c FROM tasks WHERE kind NOT IN ('experiment', 'routine') GROUP BY state").fetchall():
        if row["state"] in counts:
            counts[row["state"]] = int(row["c"])

    slots = int(max_slots if max_slots is not None else hub_config.max_parallel_workers())
    active_repos = sorted({
        row["repo"] for row in db.execute("SELECT repo FROM tasks WHERE state='running' AND kind!='experiment'").fetchall()
    })
    ready_tasks = [
        {"id": r["id"], "repo": r["repo"], "title": r["title"], "priority": r["priority"], "kind": r["kind"]}
        for r in db.execute("SELECT id, repo, title, priority, kind FROM tasks WHERE state='ready' ORDER BY priority, created LIMIT 10").fetchall()
    ]
    recent_done = [
        {"id": r["id"], "repo": r["repo"], "title": r["title"]}
        for r in db.execute("SELECT id, repo, title FROM tasks WHERE state='done' ORDER BY updated DESC LIMIT 6").fetchall()
    ]
    recent_blocked = [
        {"id": r["id"], "repo": r["repo"], "title": r["title"], "error": brain_index.sanitize_brain_text(str(r["error"] or ""))[:140]}
        for r in db.execute("SELECT id, repo, title, error FROM tasks WHERE state='blocked' AND kind!='experiment' ORDER BY updated DESC LIMIT 6").fetchall()
    ]
    decisions = [
        {"scope": r["scope"], "quote": brain_index.sanitize_brain_text(str(r["quote"]))[:160]}
        for r in db.execute("SELECT scope, quote FROM decisions WHERE active=1 ORDER BY created DESC LIMIT 12").fetchall()
    ]
    exp_counts = {s: 0 for s in ("ready", "running", "review", "blocked")}
    for row in db.execute("SELECT state, COUNT(*) AS c FROM tasks WHERE kind='experiment' GROUP BY state").fetchall():
        if row["state"] in exp_counts:
            exp_counts[row["state"]] = int(row["c"])
    exp_running = [
        {"id": r["id"], "repo": r["repo"], "title": r["title"]}
        for r in db.execute("SELECT id, repo, title FROM tasks WHERE kind='experiment' AND state='running' LIMIT 4").fetchall()
    ]

    core = {
        "enabled_repos": sorted(enabled_repos),
        "auto_enqueue_repos": list(sched_cfg.get("auto_enqueue_repos") or []),
        "proposal_only_repos": list(sched_cfg.get("proposal_only_repos") or []),
        "queue_counts": counts,
        "experiment_lane": {"counts": exp_counts, "running": exp_running},
        "lint_backlog_count": _count_lint_backlog(root),
        "recurring_lint_candidates": reflect_worker.find_recurring_lint_candidates(root)[:6],
        "max_parallel_workers": slots,
        "available_slots": max(0, slots - counts["running"]),
        "active_repos": active_repos,
        "ready_tasks": ready_tasks,
        "unscheduled_todos": [
            {"repo": t["repo"], "title": t["title"], "details": t["details"], "file": Path(t["file"]).name, "line": t["line"]}
            for t in todos[:20]
        ],
        "unscheduled_routine_todos": [
            {"title": t["title"], "details": t["details"], "file": Path(t["file"]).name, "line": t["line"]}
            for t in routine_todos[:10]
        ],
        "recent_done": recent_done,
        "recent_blocked": recent_blocked,
        "open_prs": list(open_prs or [])[:12],
        "managed_repos": {
            "total": len(enabled_repos),
            "repos": sorted(enabled_repos)[:30],
        },
        "watchdog_alerts": _recent_watchdog_alerts(root),
        "decisions": decisions,
    }
    digest = hashlib.sha256(json.dumps(core, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    return {
        "mise_hash": digest,
        "ops_hash": digest,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        **core,
        "_todo_refs": todos[:20],
        "_routine_todo_refs": routine_todos[:10],
    }


def _load_sched_state(path: Path) -> dict:
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {"last_hash": "", "last_run_at": 0.0, "daily_date": "", "daily_count": 0}


def _save_sched_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _ops_prompt(mise: dict, max_spawn: int) -> str:
    payload = {k: v for k, v in mise.items() if not k.startswith("_")}
    return (
        "你是 Autoloop 中台的值班主管（Ops Manager / 项目秘书），不写代码、不改技术方案、不合 PR、不新开 GPU 实验。\n"
        f"请阅读以下 ops-state 快照，从 unscheduled_todos 分拣最多 {max_spawn} 条事项，并结合阻塞与进展输出严格 JSON：\n"
        '{"actions": ['
        '{"action": "create_task", "todo_index": 0, "id": "auto-...", "repo": "...", "title": "...", '
        '"goal": "...", "acceptance": "...", "kind": "develop", "priority": 2, "needs_owner": false}, '
        '{"action": "reprioritize", "task_id": "...", "priority": 1, "reason": "..."}, '
        '{"action": "retry_task", "task_id": "...", "reason": "..."}, '
        '{"action": "post_digest", "summary_md": "简明中文进展汇报（需拍板项置顶）"}, '
        '{"action": "escalate_card", "task_id": "可选阻塞任务ID", "title": "...", "reason": "...", "repo": "..."}'
        "]}\n"
        "硬约束：\n"
        "1. 只能输出上述 5 种白名单 action，禁止输出任何 shell 命令或代码改动。\n"
        "2. 严禁创建 kind='experiment'；涉及复杂架构变更、改实验方案、冻结配置或红线时，标 needs_owner=true 或用 escalate_card 上浮给主人/大管家。\n"
        "3. 无动作可输出 {\"actions\": []}。\n\n"
        + json.dumps(payload, ensure_ascii=False)
    )


def _extract_json_object(text: str) -> dict:
    raw = str(text or "").strip()
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    match = re.search(r"\{[\s\S]*\}", raw)
    if not match:
        return {}
    try:
        obj = json.loads(match.group(0))
        return obj if isinstance(obj, dict) else {}
    except json.JSONDecodeError:
        return {}


def _deepseek_planner(mise: dict, max_spawn: int) -> dict:
    """Call unlimited-quota DeepSeek OpenAI-compatible Chat Completions endpoint (zero Gemini usage)."""
    cfg = hub_config.scheduler_config()
    ds = cfg.get("deepseek") if isinstance(cfg.get("deepseek"), dict) else {}
    base_url = (os.environ.get("DEEPSEEK_BASE_URL") or str(ds.get("base_url") or "")).strip().rstrip("/")
    env_key = str(ds.get("env_key") or "DEEPSEEK_API_KEY").strip() or "DEEPSEEK_API_KEY"
    api_key = (os.environ.get(env_key) or "").strip()
    model = (os.environ.get("DEEPSEEK_MODEL") or str(ds.get("model") or "deepseek-chat")).strip()
    if not base_url or not api_key:
        return {"error": "deepseek_unconfigured", "actions": []}
    url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    body = json.dumps({
        "model": model,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": "You are a strict JSON-only Autoloop Ops Manager. Output valid JSON only."},
            {"role": "user", "content": _ops_prompt(mise, max_spawn)},
        ],
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
        return {"error": f"deepseek_http_error:{type(exc).__name__}", "actions": []}
    content = (((data.get("choices") or [{}])[0]).get("message") or {}).get("content") or ""
    parsed = _extract_json_object(content)
    return parsed if parsed else {"error": "deepseek_invalid_json", "actions": []}


def _codex_readonly_planner(mise: dict, max_spawn: int) -> dict:
    """Fallback read-only Codex CLI planner (zero Gemini usage, hardened sandbox env)."""
    codex_bin = hub_config.find_codex_binary() or hub_config.resolve_cmd("codex", fallback="~/.local/bin/codex")
    model = hub_config.resolve_codex_model()
    with tempfile.TemporaryDirectory(prefix="autoloop-ops-") as td:
        out_path = Path(td) / "ops.json"
        cmd = [
            codex_bin, "exec", "--ephemeral", "--ignore-user-config",
            *hub_config.codex_provider_args(), "--disable", "memories",
            "--skip-git-repo-check", "--sandbox", "read-only",
            "-m", model, "-c", 'model_reasoning_effort="low"', "-c", 'approval_policy="never"',
            "-o", str(out_path), "-",
        ]
        try:
            res = subprocess.run(
                cmd,
                input=_ops_prompt(mise, max_spawn),
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                env=hub_config.sandbox_subprocess_env(),
                timeout=120,
                **hub_config.subprocess_kwargs(),
            )
        except (OSError, subprocess.TimeoutExpired):
            return {"error": "codex_ops_failed", "actions": []}
        if res.returncode != 0 or not out_path.is_file():
            return {"error": "codex_ops_nonzero", "actions": []}
        parsed = _extract_json_object(out_path.read_text(encoding="utf-8"))
        return parsed if parsed else {"error": "codex_invalid_json", "actions": []}


def _fallback_deterministic_plan(mise: dict, max_spawn: int) -> dict:
    """Zero-LLM deterministic decomposer for well-formed TODO items (`--deterministic`)."""
    actions = []
    for idx, todo in enumerate(mise.get("unscheduled_todos") or []):
        if len(actions) >= max_spawn:
            break
        slug = re.sub(r"[^a-z0-9]+", "-", todo["title"].lower()).strip("-")[:32] or f"item-{idx}"
        h = hashlib.sha256(f"{todo['repo']}:{todo['title']}:{todo['line']}".encode("utf-8")).hexdigest()[:6]
        goal = todo["title"] + (f"\n补充说明：{todo['details']}" if todo["details"] else "")
        actions.append({
            "action": "create_task",
            "todo_index": idx,
            "id": f"auto-{slug}-{h}",
            "repo": todo["repo"],
            "title": todo["title"][:120],
            "goal": goal,
            "acceptance": "1. 改动严格位于仓库授权路径内；2. 补齐对应单元测试与静态校验全绿；3. 零敏感信息泄露。",
            "kind": "develop",
            "priority": 2,
            "needs_owner": False,
        })
    return {"actions": actions}


def _default_planner(mise: dict, max_spawn: int) -> dict:
    """Provider router: deepseek (default, unlimited) -> codex read-only -> deterministic."""
    provider = str(hub_config.scheduler_config().get("provider") or "deepseek").strip().lower()
    if provider == "deterministic":
        return _fallback_deterministic_plan(mise, max_spawn)
    if provider == "codex":
        return _codex_readonly_planner(mise, max_spawn)
    out = _deepseek_planner(mise, max_spawn)
    if out.get("error") == "deepseek_unconfigured":
        return _codex_readonly_planner(mise, max_spawn)
    return out


def _normalize_actions(planned: dict) -> list[dict]:
    """Accept both new `{"actions": [...]}` and legacy `{"tasks": [...]}` planner outputs."""
    if not isinstance(planned, dict):
        return []
    if isinstance(planned.get("actions"), list):
        return [a for a in planned["actions"] if isinstance(a, dict)]
    if isinstance(planned.get("tasks"), list):
        return [{"action": "create_task", **t} for t in planned["tasks"] if isinstance(t, dict)]
    return []


def _enforce_repo_and_redline_guard(repo: str, kind: str, title: str, goal: str, cfg: dict, acceptance: str = "") -> tuple[str, str | None]:
    """Hard Python guardrail: never auto-develop proposal-only repos or redline/architecture requests."""
    if kind not in ("develop", "plan"):
        return "", f"disallowed_kind:{kind}"
    proposal_only = set(cfg.get("proposal_only_repos") or [])
    auto_enqueue = set(cfg.get("auto_enqueue_repos") or [])
    blob = f"{title}\n{goal}\n{acceptance}"
    if REDLINE_KEYWORD_RE.search(blob):
        return "plan", "downgraded_redline_to_plan"
    if kind == "develop" and READONLY_TASK_RE.search(blob):
        return "plan", "downgraded_readonly_to_plan"
    if repo in proposal_only:
        return "plan", "downgraded_proposal_only_repo"
    if auto_enqueue and repo not in auto_enqueue:
        return "plan", "downgraded_outside_auto_enqueue"
    return kind, None


def _is_safely_retryable_row(row) -> bool:
    """Explicit allowlist check: only retry blocked non-experiment tasks whose diagnosis.kind/hold is transient."""
    if not row or row["state"] != "blocked" or row["kind"] == "experiment":
        return False
    try:
        res = json.loads(row["result"] or "{}")
    except json.JSONDecodeError:
        res = {}
    if not isinstance(res, dict):
        return False
    diag = res.get("diagnosis") if isinstance(res.get("diagnosis"), dict) else {}
    kind = str(diag.get("kind") or res.get("hold") or "").strip().lower()
    return kind in SAFE_RETRY_KINDS


def needs_clarification(todo: dict) -> dict | None:
    """10-second ambiguity gate: detect underspecified coarse TODOs and return a <=4-line clarification check."""
    if not isinstance(todo, dict):
        return None
    title = str(todo.get("title") or "").strip()
    details = str(todo.get("details") or "").strip()
    if not title or details:
        return None
    if CONCRETE_ANCHOR_RE.search(title):
        return None
    compact = re.sub(r"\s+", "", title)
    if len(compact) >= 12 and not VAGUE_TODO_RE.search(title):
        return None
    repo = str(todo.get("repo") or hub_config.get_default_repo())
    return {
        "repo": repo,
        "title": title[:120],
        "todo_file": str(todo.get("file") or ""),
        "todo_line": int(todo["line"]) if isinstance(todo.get("line"), int) else None,
        "lines": [
            f"目标：针对 `{repo}` 处理「{title[:60]}」",
            "预期交付物：明确改动文件与对应回归单测（或纯文档变更）",
            "不碰范围：受保护路径与既有核心配置保持不动",
            "确认方式：回复 ok（或选 A）即按上述范围开干，否则补充 1 句具体文件/目标",
        ],
        "recommended": "A",
        "options": ["A: 按上述范围开干 (推荐)", "B: 补充细节后再排", "C: 暂缓/跳过"],
    }


def promote_recurring_lint_tasks(
    db,
    root: Path,
    cfg: dict,
    *,
    dry_run: bool = False,
    max_promote: int = 1,
    budget_left: int = 1,
) -> tuple[list[str], list[dict]]:
    """Promote recurring `brain/lint-backlog.md` items (count >= 2) into structural guard tasks."""
    limit = min(max(0, int(max_promote)), max(0, int(budget_left)))
    if limit <= 0:
        return [], []
    enabled_repos = set(hub_config.get_all_repos())
    candidates = reflect_worker.find_recurring_lint_candidates(root)
    promoted_ids: list[str] = []
    downgraded: list[dict] = []
    backlog_path = Path(root) / "brain" / "lint-backlog.md"
    for cand in candidates:
        if len(promoted_ids) >= limit:
            break
        repo = str(cand.get("repo") or hub_config.get_default_repo())
        if repo not in enabled_repos:
            continue
        title = f"固化高频守卫：{str(cand.get('sample') or '')[:72]}"
        lessons_ref = ", ".join(cand.get("lessons") or []) or "brain/lint-backlog.md"
        goal = (
            f"以下问题在近期任务中复现了 {cand['count']} 次：{cand['sample']}\n"
            f"关联历史教训：{lessons_ref}\n"
            "请将该根因固化为对应的单元测试或静态守卫检查（报错附推荐改法），并在合并后清理冗余文字提醒。"
        )
        acceptance = "1. 新增可稳定复现并拦截该类错误的回归单测或静态守卫；2. 仓库既有测试与脱敏检查全绿；3. 无越界路径改动。"
        eff_kind, guard_note = _enforce_repo_and_redline_guard(repo, "develop", title, goal, cfg, acceptance=acceptance)
        if not eff_kind:
            continue
        tid = f"auto-guard-{cand['fingerprint']}"
        if not dry_run:
            existing_row = db.execute("SELECT state FROM tasks WHERE id=?", (tid,)).fetchone()
            if existing_row and existing_row["state"] in ("done", "cancelled"):
                for rev in range(2, 20):
                    cand_tid = f"{tid}-r{rev}"
                    if not db.execute("SELECT 1 FROM tasks WHERE id=?", (cand_tid,)).fetchone():
                        tid = cand_tid
                        break
        if dry_run:
            if guard_note:
                downgraded.append({"title": title, "repo": repo, "kind": eff_kind, "reason": guard_note, "task_id": tid})
            promoted_ids.append(tid)
            continue
        spec_obj = {
            "id": tid,
            "repo": repo,
            "title": title[:120],
            "goal": goal,
            "acceptance": acceptance,
            "kind": eff_kind,
            "priority": 3,
            "dependencies": [],
        }
        try:
            created = tasks.add(db, spec_obj, source="lint-backlog-auto-promote")
        except ValueError:
            if db.execute("SELECT 1 FROM tasks WHERE id=?", (tid,)).fetchone():
                reflect_worker.mark_lint_promoted(backlog_path, cand.get("lines") or [], tid)
            continue
        if guard_note:
            downgraded.append({"title": title, "repo": repo, "kind": eff_kind, "reason": guard_note, "task_id": created})
        reflect_worker.mark_lint_promoted(backlog_path, cand.get("lines") or [], created)
        promoted_ids.append(created)
    return promoted_ids, downgraded


def _load_fresh_state_md(root: Path | None, filename: str, *, max_age_hours: float = 36.0) -> str:
    if root is None:
        return ""
    fp = Path(root) / "state" / filename
    if not fp.is_file() or fp.is_symlink():
        return ""
    try:
        age = time.time() - fp.stat().st_mtime
        if age > max_age_hours * 3600.0:
            return ""
        return brain_index.sanitize_brain_text(fp.read_text(encoding="utf-8", errors="replace")).strip()
    except OSError:
        return ""


def push_digest_to_feishu(
    root: Path,
    summary_md: str,
    batch_card: dict,
    *,
    force_push: bool = False,
    hash_filename: str = "last_feishu_digest_hash.txt",
    idempotency_prefix: str = "autoloop-digest",
    runner=None,
) -> dict:
    """Push evening/morning digest (with Mirror Coach advice & owner approval items) to domestic Feishu DM.

    Fail-closed & zero-spam:
      - Requires `feishu_chat.enabled=true` and non-empty `owner_open_ids`.
      - Deduplicates by SHA-256 content hash (`state/<hash_filename>`) + Feishu `--idempotency-key`.
    """
    fcfg = hub_config.feishu_chat_config()
    owners = [str(x).strip() for x in (fcfg.get("owner_open_ids") or []) if str(x).strip()]
    if not force_push and (not fcfg.get("enabled") or not owners):
        return {"sent": False, "reason": "feishu_chat_disabled_or_no_owner"}
    if not owners:
        return {"sent": False, "reason": "no_owner_open_id"}
    raw_clean_md = brain_index.sanitize_brain_text(str(summary_md or "")).strip()
    if len(raw_clean_md) > 3800:
        approval_marker = "#### 待你一次批复"
        if approval_marker in raw_clean_md:
            head_part, tail_part = raw_clean_md.split(approval_marker, 1)
            approval_block = approval_marker + tail_part
            budget = max(0, 3800 - len(approval_block) - 24)
            if budget > 80:
                clean_md = head_part[:budget].rstrip() + "\n…（摘要已精简）\n\n" + approval_block
            else:
                clean_md = approval_block[:3800]
        else:
            clean_md = raw_clean_md[:3800]
    else:
        clean_md = raw_clean_md
    if not clean_md:
        return {"sent": False, "reason": "empty_summary"}

    content_hash = hashlib.sha256(clean_md.encode("utf-8")).hexdigest()[:16]
    safe_hash_name = Path(str(hash_filename or "last_feishu_digest_hash.txt")).name
    hash_file = Path(root) / "state" / safe_hash_name
    if not force_push and hash_file.is_file():
        try:
            if hash_file.read_text(encoding="utf-8").strip() == content_hash:
                return {"sent": False, "reason": "duplicate_digest", "hash": content_hash}
        except OSError:
            pass

    lark_bin = os.path.expanduser(str(fcfg.get("lark_bin") or "~/.local/bin/lark-cli"))
    run_fn = runner or subprocess.run
    try:
        proc = run_fn(
            [
                lark_bin, "im", "+messages-send",
                "--user-id", owners[0],
                "--markdown", "-",
                "--idempotency-key", f"{idempotency_prefix}-{content_hash}",
                "--as", "bot",
            ],
            input=clean_md,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
            **hub_config.subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"sent": False, "reason": f"send_error:{type(exc).__name__}", "hash": content_hash}
    if proc.returncode != 0:
        return {"sent": False, "reason": f"send_failed:{(proc.stderr or proc.stdout).strip()[:160]}", "hash": content_hash}
    hash_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = hash_file.with_suffix(".txt.tmp")
    tmp.write_text(content_hash + "\n", encoding="utf-8")
    tmp.replace(hash_file)
    return {"sent": True, "hash": content_hash, "items_count": len(batch_card.get("items") or [])}


ESCALATION_EXEC_VERBS = frozenset({"requeue_fix", "create_plan", "cancel_task", "hold_manual"})
_RECOMMEND_TAG_RE = re.compile(r"\s*[（(]\s*(?:Gemini\s*)?(?:默认)?推荐\s*[）)]\s*$")


def _resolve_escalation_task_id(esc: dict, mise: dict) -> str:
    explicit = str(esc.get("task_id") or "").strip()
    if explicit:
        return explicit
    blocked = mise.get("recent_blocked") if isinstance(mise.get("recent_blocked"), list) else []
    blob = f"{esc.get('title') or ''}\n{esc.get('reason') or ''}"
    for row in blocked:
        tid = str(row.get("id") or "").strip()
        if tid and tid in blob:
            return tid
    repo = str(esc.get("repo") or "").strip()
    if repo:
        repo_matches = [str(r.get("id") or "").strip() for r in blocked if str(r.get("repo") or "").strip() == repo and r.get("id")]
        if len(repo_matches) == 1:
            return repo_matches[0]
    return ""


def _default_escalation_plan(task_id: str) -> tuple[str, dict[str, dict[str, str]], str]:
    if task_id:
        return (
            "B",
            {
                "A": {"label": f"派 Codex 重排排查并修复 `{task_id[:36]}`", "exec": "requeue_fix"},
                "B": {"label": "保留现场，新建 plan 方案复审根因后再动代码", "exec": "create_plan"},
                "C": {"label": f"关闭并放弃阻塞任务 `{task_id[:36]}`，停止告警", "exec": "cancel_task"},
            },
            "任务已阻塞且禁止自动重试，先建 plan 复盘根因与候选改动比盲目重跑更稳妥。",
        )
    return (
        "A",
        {
            "A": {"label": "新建 plan 方案评审任务，给出根因与改动建议", "exec": "create_plan"},
            "B": {"label": "暂缓，由主人稍后手动排查处理", "exec": "hold_manual"},
            "C": {"label": "保持现状，暂不建单也不变更队列", "exec": "hold_manual"},
        },
        "未绑定单个阻塞任务，先以只读 plan 方案评审收敛边界最安全。",
    )


def _invoke_gemini_escalation_advisor(prompt: str) -> str:
    """Invoke Gemini via half-open auto-failover router (5060 local agy-ask <-> Mac mac-main)."""
    import channel_failover  # noqa: E402

    res = channel_failover.invoke_gemini_with_failover(prompt, root=ROOT, timeout=120)
    return str(res.get("output") or "").strip() if res.get("ok") else ""


def _collect_blocked_work_evidence(root: Path | None, task_id: str) -> dict:
    """Read-only Second Opinion evidence collector: extracts sanitized review findings, diff stat & failure tail."""
    if root is None or not task_id or not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", task_id):
        return {}
    work_root = (Path(root) / "tasks" / "work").resolve()
    tdir = (work_root / task_id).resolve()
    if work_root not in tdir.parents or not tdir.is_dir():
        return {}

    ev: dict[str, object] = {}
    cand_p = tdir / "candidate.json"
    if cand_p.is_file():
        try:
            cand = json.loads(cand_p.read_text(encoding="utf-8", errors="replace"))
            if isinstance(cand, dict):
                ev["candidate_sha"] = str(cand.get("sha") or "")[:12]
                ev["candidate_summary"] = brain_index.sanitize_brain_text(str(cand.get("summary") or ""))[:240]
        except (OSError, json.JSONDecodeError):
            pass

    for rname in ("codex-review.json", "codex-review.output.json"):
        rp = tdir / rname
        if rp.is_file():
            try:
                raw_r = rp.read_text(encoding="utf-8", errors="replace")[:1400]
                ev["codex_review"] = brain_index.sanitize_brain_text(raw_r).strip()
                break
            except OSError:
                pass

    for fname in ("failure-1.log", "vm-1-1.stderr"):
        fp = tdir / fname
        if fp.is_file():
            try:
                tail = "\n".join(fp.read_text(encoding="utf-8", errors="replace").splitlines()[-12:])
                if tail.strip():
                    ev[fname] = brain_index.sanitize_brain_text(tail)[:500]
            except OSError:
                pass

    repo_wt = tdir / "repo"
    if (repo_wt / ".git").exists():
        try:
            ds = subprocess.run(
                ["git", "-C", str(repo_wt), "diff", "--stat", "origin/main...HEAD"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=5, check=False, **hub_config.subprocess_kwargs(),
            )
            if ds.returncode == 0 and (ds.stdout or "").strip():
                ev["diff_stat"] = brain_index.sanitize_brain_text(ds.stdout.strip())[:500]
        except (OSError, subprocess.TimeoutExpired):
            pass
    return ev


def enrich_escalations_with_gemini(
    escalations: list[dict],
    mise: dict,
    *,
    root: Path | None = None,
    advisor=None,
    use_llm: bool = True,
) -> list[dict]:
    """Attach concrete executable A/B/C options, recommended choice, and Gemini Second-Opinion rationale."""
    if not escalations:
        return []
    blocked_by_id = {
        str(r.get("id") or "").strip(): r
        for r in (mise.get("recent_blocked") or [])
        if isinstance(r, dict) and r.get("id")
    }
    prepared: list[dict] = []
    for idx, raw in enumerate(escalations):
        esc = dict(raw)
        tid = _resolve_escalation_task_id(esc, mise)
        esc["task_id"] = tid
        b_row = blocked_by_id.get(tid) or {}
        work_ev = _collect_blocked_work_evidence(root, tid)
        prepared.append({
            "index": idx,
            "repo": str(esc.get("repo") or ""),
            "task_id": tid,
            "title": str(esc.get("title") or ""),
            "reason": str(esc.get("reason") or ""),
            "blocked_error": str(b_row.get("error") or ""),
            "work_evidence": work_ev,
        })

    gemini_by_idx: dict[int, dict] = {}
    if use_llm or advisor is not None:
        prompt = (
            "你是 Autoloop 中台的独立技术军师（Gemini）。下面有需要主人拍板的阻塞/红线告警（已附工位机候选 diff 摘要与 Codex 审查原文证据）。\n"
            "请先做独立「二诊」：如果存在 Codex 审查意见，严格区分「真实阻断缺陷（MUST_FIX）」与「风格/边缘吹毛求疵」；\n"
            "然后针对每条告警给出 3 个**具体、可执行**的中文处置选项（A/B/C），选出你最推荐的一项，写出 1–2 句直击根因的推荐理由，并给出可选的 `fix_guidance`（若选 requeue_fix 喂给 Codex 的精准修复指示，<=180字）。\n"
            "每个选项必须绑定到严格白名单 exec 动作之一：\n"
            "- requeue_fix：把阻塞任务重新放回队列，派 Codex 按 fix_guidance 定点修复（仅限存在 task_id 时）\n"
            "- create_plan：保留现有阻塞任务与候选改动不动，新建只读 plan 任务复盘根因与评审方案\n"
            "- cancel_task：关闭并放弃该阻塞任务，停止继续告警（仅限存在 task_id 时）\n"
            "- hold_manual：暂缓，留给主人手动介入排查\n"
            "严格只输出 JSON（不要 Markdown 代码块外的多余解释）：\n"
            '{"items": [{"index": 0, "recommended": "A|B|C", "rationale": "具体推荐理由（<=160字）", '
            '"fix_guidance": "若派 Codex 修复的具体定点指示（可选）", '
            '"options": {"A": {"label": "具体中文动作（<=44字）", "exec": "requeue_fix"}, '
            '"B": {"label": "...", "exec": "create_plan"}, "C": {"label": "...", "exec": "cancel_task"}}}]}\n\n'
            f"告警列表（含二诊证据）：{json.dumps(prepared, ensure_ascii=False)}\n"
            f"近期 watchdog 告警：{json.dumps((mise.get('watchdog_alerts') or [])[-4:], ensure_ascii=False)}"
        )
        raw_reply = str((advisor or _invoke_gemini_escalation_advisor)(prompt) or "").strip()
        parsed = _extract_json_object(raw_reply)
        for item in (parsed.get("items") or []) if isinstance(parsed.get("items"), list) else []:
            if isinstance(item, dict) and isinstance(item.get("index"), int):
                gemini_by_idx[item["index"]] = item

    enriched: list[dict] = []
    for idx, raw in enumerate(escalations):
        esc = dict(raw)
        tid = prepared[idx]["task_id"]
        def_rec, def_opts, def_rationale = _default_escalation_plan(tid)
        g_item = gemini_by_idx.get(idx)
        advisor_src = "gemini" if isinstance(g_item, dict) else "fallback"

        rec = str((g_item or {}).get("recommended") or def_rec).strip().upper()
        if rec not in ("A", "B", "C"):
            rec = def_rec

        raw_rationale = str((g_item or {}).get("rationale") or "").strip()
        if raw_rationale:
            rationale = brain_index.sanitize_brain_text(" ".join(raw_rationale.split()))[:220]
        else:
            rationale = def_rationale
            advisor_src = "fallback"

        raw_guidance = str((g_item or {}).get("fix_guidance") or "").strip()
        fix_guidance = brain_index.sanitize_brain_text(" ".join(raw_guidance.split()))[:240] if raw_guidance else ""

        raw_opts = (g_item or {}).get("options") if isinstance((g_item or {}).get("options"), dict) else {}
        option_actions: dict[str, str] = {}
        option_lines: list[str] = []
        rec_tag = "(Gemini推荐)" if advisor_src == "gemini" else "(默认推荐)"
        for letter in ("A", "B", "C"):
            entry = raw_opts.get(letter) if isinstance(raw_opts.get(letter), dict) else {}
            verb = str(entry.get("exec") or def_opts[letter]["exec"]).strip()
            if verb not in ESCALATION_EXEC_VERBS:
                verb = def_opts[letter]["exec"]
            if not tid and verb in ("requeue_fix", "cancel_task"):
                verb = "create_plan" if verb == "requeue_fix" else "hold_manual"
            raw_label = str(entry.get("label") or "").strip()
            if raw_label:
                clean_label = _RECOMMEND_TAG_RE.sub("", brain_index.sanitize_brain_text(" ".join(raw_label.split()))).strip()[:56]
            else:
                clean_label = def_opts[letter]["label"]
            if not clean_label or clean_label in ("采纳推荐方案", "稍后手动处理", "跳过"):
                clean_label = def_opts[letter]["label"]
            option_actions[letter] = verb
            suffix = f" {rec_tag}" if letter == rec else ""
            option_lines.append(f"{letter}: {clean_label}{suffix}")

        esc["task_id"] = tid
        esc["recommended"] = rec
        esc["rationale"] = rationale
        esc["fix_guidance"] = fix_guidance
        esc["advisor"] = advisor_src
        esc["options"] = option_lines
        esc["option_actions"] = option_actions
        enriched.append(esc)
    return enriched


def render_batched_digest_card(mise: dict, cycle_result: dict, *, root: Path | None = None) -> dict:
    """Build one consolidated Chinese digest + numbered batch-approval card with state digests & redline protection."""
    qc = mise.get("queue_counts") or {}
    exp_c = (mise.get("experiment_lane") or {}).get("counts") or {}
    items: list[dict] = []

    def _add_item(
        kind: str,
        repo: str,
        title: str,
        detail: str,
        options: list[str] | None = None,
        *,
        recommended: str = "A",
        rationale: str = "",
        advisor: str = "",
        is_redline: bool = False,
        state_anchor: str = "",
        meta: dict | None = None,
    ) -> None:
        num = len(items) + 1
        clean_title = brain_index.sanitize_brain_text(title)[:120]
        clean_detail = brain_index.sanitize_brain_text(detail)[:240]
        clean_rec = str(recommended or "A").strip().upper()
        if clean_rec not in ("A", "B", "C"):
            clean_rec = "A"
        clean_rationale = brain_index.sanitize_brain_text(rationale)[:200] if rationale else ""
        redline_check_blob = clean_title if kind == "clarification" else f"{clean_title}\n{clean_detail}"
        redline_flag = bool(is_redline or REDLINE_KEYWORD_RE.search(redline_check_blob))
        raw_key = f"{kind}|{repo}|{clean_title}|{state_anchor or mise.get('mise_hash', '')}"
        digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:12]
        item_obj = {
            "num": num,
            "item_id": f"{kind}-{digest[:8]}",
            "state_digest": digest,
            "is_redline": redline_flag,
            "kind": kind,
            "repo": repo,
            "title": clean_title,
            "detail": clean_detail,
            "recommended": clean_rec,
            "options": options or ["A: 采纳推荐方案 (推荐)", "B: 稍后手动处理", "C: 跳过"],
            "meta": dict(meta or {}),
        }
        if clean_rationale:
            item_obj["rationale"] = clean_rationale
        if advisor:
            item_obj["advisor"] = advisor
        items.append(item_obj)

    for clar in cycle_result.get("clarifications") or []:
        _add_item(
            "clarification",
            str(clar.get("repo") or ""),
            str(clar.get("title") or "模糊需求待确认"),
            " / ".join(clar.get("lines") or []),
            options=list(clar.get("options") or []),
            meta={"todo_file": clar.get("todo_file") or "", "todo_line": clar.get("todo_line")},
        )
    for esc in cycle_result.get("escalations") or []:
        if not esc.get("options") or not esc.get("option_actions"):
            esc = enrich_escalations_with_gemini([esc], mise, use_llm=False)[0]
        _add_item(
            "escalation",
            str(esc.get("repo") or ""),
            str(esc.get("title") or "升级确认"),
            str(esc.get("reason") or ""),
            options=list(esc.get("options") or []),
            recommended=str(esc.get("recommended") or "B"),
            rationale=str(esc.get("rationale") or ""),
            advisor=str(esc.get("advisor") or "fallback"),
            is_redline=True,
            state_anchor=str(esc.get("task_id") or ""),
            meta={
                "task_id": str(esc.get("task_id") or ""),
                "option_actions": dict(esc.get("option_actions") or {}),
                "fix_guidance": str(esc.get("fix_guidance") or ""),
            },
        )
    for dg in cycle_result.get("downgraded") or []:
        _add_item(
            "proposal",
            str(dg.get("repo") or ""),
            str(dg.get("title") or "草案任务"),
            f"已降级为 {dg.get('kind', 'plan')}（{dg.get('reason', '')}）",
            options=["A: 保留 plan 草案执行 (推荐)", "B: 调整范围后重排", "C: 取消此项"],
            is_redline=(dg.get("reason") == "downgraded_redline_to_plan"),
            meta={"task_id": dg.get("task_id") or ""},
        )
    for gid in cycle_result.get("promoted_guards") or []:
        _add_item("lint_promotion", "", f"高频教训升格守卫 `{gid}`", "同类问题复现 >= 2 次，已自动建低优守卫任务。", state_anchor=gid)

    funnel_md = _load_fresh_state_md(root, "latest_memory_funnel_proposal.md", max_age_hours=168.0)
    if funnel_md:
        f_first = " ".join(ln.strip("#- ").strip() for ln in funnel_md.splitlines() if ln.strip())[:160]
        _add_item(
            "memory_funnel",
            "",
            "周度 neat-freak 个人记忆精编提案",
            f_first or "详见 state/latest_memory_funnel_proposal.md",
            options=["A: 采纳并同步三机 (推荐)", "B: 稍后手动编辑", "C: 跳过本批"],
            state_anchor=hashlib.sha256(funnel_md.encode("utf-8")).hexdigest()[:12],
        )

    lines = [
        "### Autoloop 值班主管聚合简报",
        f"- 队列：ready={qc.get('ready', 0)} | running={qc.get('running', 0)} | review={qc.get('review', 0)} | blocked={qc.get('blocked', 0)} | done={qc.get('done', 0)}",
        f"- GPU 实验车道：ready={exp_c.get('ready', 0)} | running={exp_c.get('running', 0)} | review={exp_c.get('review', 0)} | blocked={exp_c.get('blocked', 0)}",
        f"- 本轮动作：入队 {len(cycle_result.get('enqueued') or [])} | 升格守卫 {len(cycle_result.get('promoted_guards') or [])} | 重试 {len(cycle_result.get('retried') or [])} | 调优 {len(cycle_result.get('reprioritized') or [])}",
    ]
    open_prs = mise.get("open_prs") or []
    if open_prs:
        pr_bits = ", ".join(f"{p.get('repo', '').split('/')[-1]}#{p.get('number')}" for p in open_prs[:6])
        lines.append(f"- 开放 PR（{len(open_prs)}）：{pr_bits}")

    coach_daily = _load_fresh_state_md(root, "latest_mirror_coach_daily.md", max_age_hours=36.0)
    coach_weekly = _load_fresh_state_md(root, "latest_mirror_coach_weekly.md", max_age_hours=168.0)
    if coach_daily or coach_weekly:
        lines.append("")
        lines.append("#### 镜像教练（带真实事件锚点）")
        if coach_daily:
            lines.append(coach_daily[:600])
        if coach_weekly:
            lines.append(coach_weekly[:900])
    if items:
        lines.append("")
        lines.append("#### 待你一次批复（括号内为推荐项；标 [红线] 项不参与全按推荐）")
        for it in items:
            badge = "[红线] " if it["is_redline"] else ""
            lines.append(f"{it['num']}. {badge}[{it['kind']}] **{it['title']}** — {it['detail']}")
            if it.get("rationale"):
                adv_label = f"Gemini 推荐 `{it['recommended']}`" if it.get("advisor") == "gemini" else f"默认推荐 `{it['recommended']}`"
                lines.append(f"   💡 **{adv_label}**：{it['rationale']}")
            lines.append("   " + " | ".join(it["options"]))
        lines.append("")
        lines.append("回复「全按推荐」或「1A 2B 3跳过」即可一次批复（红线项须显式指定序号确认）。")
    card_id = hashlib.sha256(
        "|".join(f"{it['item_id']}:{it['state_digest']}" for it in items).encode("utf-8")
    ).hexdigest()[:10] if items else ""
    return {"card_id": card_id, "summary_md": "\n".join(lines), "items": items}


def parse_batch_owner_reply(
    reply_text: str,
    items: list[dict],
    *,
    current_digests: dict[str, str] | None = None,
) -> list[dict]:
    """Parse bulk owner reply (`全按推荐` or `1A 2B 3跳过`) with state-digest expiry and redline protection."""
    if not items or not isinstance(reply_text, str) or not reply_text.strip():
        return []
    valid_nums = {int(it["num"]): it for it in items if isinstance(it, dict) and "num" in it}

    def _is_stale(it: dict) -> bool:
        if current_digests is None:
            return False
        iid = str(it.get("item_id") or "")
        expected = str(it.get("state_digest") or "")
        if not iid or not expected:
            return False
        return current_digests.get(iid) != expected

    if BATCH_ALL_RE.match(reply_text):
        out: list[dict] = []
        for num, it in sorted(valid_nums.items()):
            if _is_stale(it):
                out.append({"num": num, "item_id": it.get("item_id", ""), "choice": "skip", "action": "skipped_stale"})
            elif it.get("is_redline"):
                out.append({"num": num, "item_id": it.get("item_id", ""), "choice": "hold", "action": "blocked_redline"})
            else:
                out.append({"num": num, "item_id": it.get("item_id", ""), "choice": str(it.get("recommended") or "A").upper(), "action": "select"})
        return out

    decisions: dict[int, dict] = {}
    for m in BATCH_ITEM_RE.finditer(reply_text):
        num = int(m.group(1))
        if num not in valid_nums:
            continue
        it = valid_nums[num]
        if _is_stale(it):
            decisions[num] = {"num": num, "item_id": it.get("item_id", ""), "choice": "skip", "action": "skipped_stale"}
            continue
        raw_choice = m.group(2).strip().lower()
        if raw_choice in ("跳过", "skip"):
            decisions[num] = {"num": num, "item_id": it.get("item_id", ""), "choice": "skip", "action": "skip"}
        else:
            decisions[num] = {"num": num, "item_id": it.get("item_id", ""), "choice": raw_choice.upper(), "action": "select"}
    return [decisions[n] for n in sorted(decisions)]


def apply_batch_owner_reply(
    db,
    root: Path,
    reply_text: str,
    *,
    current_digests: dict[str, str] | None = None,
    dry_run: bool = False,
) -> dict:
    """Production consumer for `state/latest_batch_card.json`: parses bulk owner reply and mutates tasks/backlog."""
    root = Path(root)
    card_path = root / "state" / "latest_batch_card.json"
    if not card_path.is_file():
        return {"status": "no_batch_card", "decisions": [], "enqueued": [], "cancelled": []}
    try:
        card = json.loads(card_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"status": "invalid_batch_card", "decisions": [], "enqueued": [], "cancelled": []}
    items = card.get("items") if isinstance(card.get("items"), list) else []
    applied_items = dict(card.get("applied_items") or {}) if isinstance(card.get("applied_items"), dict) else {}
    # Recompute live state_digests automatically when caller did not supply them, so stale/drifted
    # redline escalations and vanished proposals are never executed against an outdated card.
    # Already-applied items keep their expected digest so replays cleanly report `skipped_applied`.
    eff_digests = current_digests
    if eff_digests is None:
        live_digests: dict[str, str] = {}
        for it in items:
            if not isinstance(it, dict):
                continue
            iid = str(it.get("item_id") or "")
            exp_d = str(it.get("state_digest") or "")
            if not iid or not exp_d:
                continue
            ikey_check = str(it.get("item_id") or it.get("num") or "")
            if ikey_check in applied_items:
                live_digests[iid] = exp_d
                continue
            meta_i = it.get("meta") if isinstance(it.get("meta"), dict) else {}
            if it.get("kind") == "escalation" and meta_i.get("task_id"):
                row_i = db.execute("SELECT state FROM tasks WHERE id=?", (str(meta_i["task_id"]),)).fetchone()
                live_digests[iid] = exp_d if (row_i and row_i["state"] == "blocked") else "drifted_task_state"
            elif it.get("kind") == "memory_funnel":
                f_md = _load_fresh_state_md(root, "latest_memory_funnel_proposal.md", max_age_hours=168.0)
                live_digests[iid] = exp_d if f_md else "drifted_missing_proposal"
            else:
                live_digests[iid] = exp_d
        eff_digests = live_digests
    decisions = parse_batch_owner_reply(reply_text, items, current_digests=eff_digests)
    if not decisions:
        return {"status": "no_matching_decisions", "decisions": [], "enqueued": [], "cancelled": []}

    item_by_num = {int(it["num"]): it for it in items if isinstance(it, dict) and "num" in it}
    cfg = hub_config.scheduler_config()
    enabled_repos = set(hub_config.get_all_repos())
    enqueued: list[str] = []
    requeued: list[str] = []
    cancelled: list[str] = []
    held_manual: list[str] = []
    action_summaries: list[str] = []
    held_redline: list[int] = []
    skipped_stale: list[int] = []
    skipped_applied: list[int] = []

    for dec in decisions:
        num = int(dec["num"])
        act = dec["action"]
        if act == "blocked_redline":
            held_redline.append(num)
            continue
        if act == "skipped_stale":
            skipped_stale.append(num)
            continue
        it = item_by_num.get(num)
        if not it:
            continue
        ikey = str(it.get("item_id") or num)
        if ikey in applied_items:
            skipped_applied.append(num)
            action_summaries.append(f"#{num} 已批复过，自动跳过")
            continue
        choice = str(dec.get("choice") or "").upper()
        if act == "skip":
            applied_items[ikey] = {"choice": "skip", "action": "skip", "at": tasks.now()}
            action_summaries.append(f"#{num} 已跳过")
            continue
        if act != "select":
            continue
        meta = it.get("meta") if isinstance(it.get("meta"), dict) else {}
        item_executed = False
        if it.get("kind") == "clarification" and choice == "A":
            repo = str(it.get("repo") or hub_config.get_default_repo())
            if repo not in enabled_repos:
                continue
            title = str(it.get("title") or "").strip()[:120]
            goal = f"{title}\n主人已通过聚合批复卡确认按默认范围执行（item={it.get('item_id', '')}）。"
            acceptance = "1. 改动严格位于仓库授权路径内；2. 补齐对应单元测试与静态校验全绿；3. 零敏感信息泄露。"
            eff_kind, _ = _enforce_repo_and_redline_guard(repo, "develop", title, goal, cfg, acceptance=acceptance)
            if not eff_kind:
                continue
            tid = f"auto-clar-{str(it.get('state_digest') or num)[:8]}"
            if not dry_run:
                try:
                    created = tasks.add(
                        db,
                        {
                            "id": tid,
                            "repo": repo,
                            "title": title,
                            "goal": goal,
                            "acceptance": acceptance,
                            "kind": eff_kind,
                            "priority": 2,
                            "dependencies": [],
                        },
                        source="batch-reply-confirmed",
                    )
                    enqueued.append(created)
                    action_summaries.append(f"#{num} 已按确认范围入队 `{created}`")
                    item_executed = True
                    tfile = str(meta.get("todo_file") or "")
                    tline = meta.get("todo_line")
                    if tfile and isinstance(tline, int):
                        mark_todo_scheduled(Path(tfile), tline, created)
                except ValueError as exc:
                    if db.execute("SELECT 1 FROM tasks WHERE id=?", (tid,)).fetchone():
                        action_summaries.append(f"#{num} 任务 `{tid}` 已存在，自动跳过")
                        item_executed = True
                    else:
                        action_summaries.append(f"#{num} 入队失败（{str(exc)[:80]}）")
            else:
                enqueued.append(tid)
                item_executed = True
        elif it.get("kind") == "proposal" and choice == "C":
            tid = str(meta.get("task_id") or "").strip()
            if tid and not dry_run:
                with db:
                    changed = db.execute(
                        "UPDATE tasks SET state='cancelled', updated=? WHERE id=? AND state IN ('ready','blocked') AND kind!='experiment'",
                        (tasks.now(), tid),
                    ).rowcount
                    if changed == 1:
                        db.execute(
                            "INSERT INTO history(task,at,state,detail) VALUES(?,?,?,?)",
                            (tid, tasks.now(), "cancelled", "Cancelled via owner batch card reply"),
                        )
                        cancelled.append(tid)
                        action_summaries.append(f"#{num} 已取消草案 `{tid}`")
                        item_executed = True
            elif tid:
                cancelled.append(tid)
                action_summaries.append(f"#{num} 预览取消草案 `{tid}`")
                item_executed = True
        elif it.get("kind") == "escalation":
            opt_actions = meta.get("option_actions") if isinstance(meta.get("option_actions"), dict) else {}
            verb = str(opt_actions.get(choice) or "").strip()
            if verb not in ESCALATION_EXEC_VERBS:
                continue
            tid = str(meta.get("task_id") or "").strip()
            if verb == "requeue_fix" and tid:
                row = db.execute("SELECT id, kind, state, result FROM tasks WHERE id=?", (tid,)).fetchone()
                if not row or row["state"] != "blocked" or row["kind"] == "experiment":
                    action_summaries.append(f"#{num} 跳过重排 `{tid}`（当前非可重排阻塞任务）")
                    continue
                if not dry_run:
                    try:
                        res_obj = json.loads(row["result"] or "{}")
                    except json.JSONDecodeError:
                        res_obj = {}
                    if not isinstance(res_obj, dict):
                        res_obj = {}
                    res_obj.pop("auto_resume", None)
                    guidance = str(meta.get("fix_guidance") or it.get("rationale") or "").strip()[:240]
                    res_obj["owner_override"] = {
                        "at": tasks.now(),
                        "action": "requeue_fix",
                        "item_id": it.get("item_id", ""),
                        "fix_guidance": guidance,
                    }
                    head_sha = str(res_obj.get("head") or "").strip()
                    if head_sha:
                        res_obj["review_repair"] = {"policy": "owner-batch-override", "head": head_sha, "remaining": 1}
                    with db:
                        changed = db.execute(
                            "UPDATE tasks SET state='ready', result=?, error='', not_before=NULL, updated=? "
                            "WHERE id=? AND state='blocked' AND kind!='experiment'",
                            (json.dumps(res_obj, ensure_ascii=False), tasks.now(), tid),
                        ).rowcount
                        if changed == 1:
                            db.execute(
                                "INSERT INTO history(task,at,state,detail) VALUES(?,?,?,?)",
                                (tid, tasks.now(), "ready", f"Owner batch reply confirmed requeue_fix ({it.get('item_id', '')})"),
                            )
                            requeued.append(tid)
                            action_summaries.append(f"#{num} 已重排派 Codex 修复 `{tid}`")
                            item_executed = True
                else:
                    requeued.append(tid)
                    action_summaries.append(f"#{num} 预览重排修复 `{tid}`")
                    item_executed = True
            elif verb == "create_plan":
                repo = str(it.get("repo") or hub_config.get_default_repo())
                if repo not in enabled_repos:
                    continue
                pid = f"plan-esc-{str(it.get('state_digest') or num)[:8]}"
                ptitle = f"根因复审：{str(it.get('title') or tid or '阻塞告警')[:90]}"
                pgoal = (
                    f"主人通过聚合批复卡要求先复盘根因再改代码（item={it.get('item_id', '')}，关联任务={tid or '无'}）。\n"
                    f"背景：{it.get('detail', '')}\n"
                    f"建议参考：{it.get('rationale', '')}"
                )
                pacc = "1. 给出可复现根因分析与影响面；2. 明确是否复用现有候选改动或拆新 PR；3. 形成可执行修复方案后提交审阅。"
                if not dry_run:
                    try:
                        created = tasks.add(
                            db,
                            {
                                "id": pid,
                                "repo": repo,
                                "title": ptitle[:120],
                                "goal": pgoal,
                                "acceptance": pacc,
                                "kind": "plan",
                                "priority": 1,
                                "dependencies": [],
                            },
                            source="batch-reply-escalation-plan",
                        )
                        enqueued.append(created)
                        action_summaries.append(f"#{num} 已新建复审 plan `{created}`")
                        item_executed = True
                    except ValueError as exc:
                        if db.execute("SELECT 1 FROM tasks WHERE id=?", (pid,)).fetchone():
                            action_summaries.append(f"#{num} 复审 plan `{pid}` 已存在")
                            item_executed = True
                        else:
                            action_summaries.append(f"#{num} 新建复审 plan 失败（{str(exc)[:80]}）")
                else:
                    enqueued.append(pid)
                    action_summaries.append(f"#{num} 预览新建 plan `{pid}`")
                    item_executed = True
            elif verb == "cancel_task" and tid:
                row = db.execute("SELECT id, kind, state FROM tasks WHERE id=?", (tid,)).fetchone()
                if not row or row["kind"] == "experiment" or row["state"] not in ("ready", "blocked"):
                    action_summaries.append(f"#{num} 跳过关闭 `{tid}`（实验车道或非可关闭状态）")
                    continue
                if not dry_run:
                    with db:
                        changed = db.execute(
                            "UPDATE tasks SET state='cancelled', updated=? "
                            "WHERE id=? AND state IN ('ready','blocked') AND kind!='experiment'",
                            (tasks.now(), tid),
                        ).rowcount
                        if changed == 1:
                            db.execute(
                                "INSERT INTO history(task,at,state,detail) VALUES(?,?,?,?)",
                                (tid, tasks.now(), "cancelled", f"Cancelled via owner batch reply ({it.get('item_id', '')})"),
                            )
                            cancelled.append(tid)
                            action_summaries.append(f"#{num} 已关闭阻塞任务 `{tid}`")
                            item_executed = True
                else:
                    cancelled.append(tid)
                    action_summaries.append(f"#{num} 预览关闭任务 `{tid}`")
                    item_executed = True
            elif verb == "hold_manual":
                tag = tid or str(it.get("item_id") or num)
                if tid and not dry_run:
                    row = db.execute("SELECT state FROM tasks WHERE id=?", (tid,)).fetchone()
                    if row:
                        with db:
                            db.execute(
                                "INSERT INTO history(task,at,state,detail) VALUES(?,?,?,?)",
                                (tid, tasks.now(), row["state"], f"Owner batch reply chose hold_manual ({it.get('item_id', '')})"),
                            )
                held_manual.append(tag)
                action_summaries.append(f"#{num} 已保留现场待手动处理（`{tag}`）")
                item_executed = True
        elif it.get("kind") == "memory_funnel":
            prop_path = root / "state" / "latest_memory_funnel_proposal.md"
            if choice == "A":
                if not dry_run and prop_path.is_file():
                    applied_dir = root / "state" / "applied_proposals"
                    applied_dir.mkdir(parents=True, exist_ok=True)
                    dest = applied_dir / f"{time.strftime('%Y%m%d-%H%M%S')}-memory-funnel.md"
                    dest.write_text(prop_path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                    prop_path.unlink(missing_ok=True)
                action_summaries.append(f"#{num} 已确认采纳记忆精编提案并归档（请按需执行三机同步）")
                item_executed = True
            elif choice == "B":
                held_manual.append(str(it.get("item_id") or num))
                action_summaries.append(f"#{num} 保留记忆精编提案待手动编辑")
                item_executed = True
            elif choice == "C":
                if not dry_run:
                    prop_path.unlink(missing_ok=True)
                action_summaries.append(f"#{num} 已跳过并清除本批记忆精编提案")
                item_executed = True
        else:
            item_executed = True

        if item_executed:
            applied_items[ikey] = {"choice": choice, "action": act, "at": tasks.now()}

    if not dry_run:
        card["applied_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        card["applied_decisions"] = decisions
        card["applied_items"] = applied_items
        tmp_c = card_path.with_suffix(".json.tmp")
        tmp_c.write_text(json.dumps(card, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp_c.replace(card_path)

    return {
        "status": "applied",
        "decisions": decisions,
        "enqueued": enqueued,
        "requeued": requeued,
        "cancelled": cancelled,
        "held_manual": held_manual,
        "action_summaries": action_summaries,
        "held_redline": held_redline,
        "skipped_stale": skipped_stale,
        "skipped_applied": skipped_applied,
    }


def _fetch_open_prs_summary(repos: list[str], limit_per_repo: int = 5) -> list[dict]:
    """Best-effort read-only open PR summary via `gh` CLI; skipped when offline or unavailable."""
    if (os.environ.get("AUTOLOOP_OFFLINE_OPS") or "").strip() == "1":
        return []
    gh_bin = hub_config.resolve_cmd("gh", fallback="~/.local/bin/gh")
    summary: list[dict] = []
    for repo in repos[:6]:
        if "<your-" in repo or "/" not in repo:
            continue
        try:
            res = subprocess.run(
                [gh_bin, "pr", "list", "--repo", repo, "--state", "open", "--limit", str(limit_per_repo),
                 "--json", "number,title,isDraft"],
                capture_output=True, text=True, encoding="utf-8", timeout=8, check=True,
                **hub_config.subprocess_kwargs(),
            )
            prs = json.loads(res.stdout or "[]")
            for pr in prs:
                summary.append({
                    "repo": repo,
                    "number": int(pr["number"]),
                    "title": brain_index.sanitize_brain_text(str(pr.get("title") or ""))[:80],
                    "draft": bool(pr.get("isDraft")),
                })
        except Exception:
            continue
    return summary


def run_scheduler_cycle(
    db,
    root: Path,
    *,
    backlog_files: list[Path] | None = None,
    planner=None,
    escalation_advisor=None,
    deterministic: bool = False,
    dry_run: bool = False,
    force: bool = False,
    digest_mode: bool = False,
    open_prs: list[dict] | None = None,
    now: float | None = None,
) -> dict:
    """Run one bounded Ops Manager / Scheduler cycle with zero-token early exits and hard Python guardrails."""
    root = Path(root)
    now_ts = time.time() if now is None else float(now)
    cfg = hub_config.scheduler_config()
    if not force and not digest_mode and not cfg.get("enabled", False):
        return {"status": "disabled", "enqueued": []}
    target_depth = max(1, int(cfg.get("target_queue_depth") or max(2, hub_config.max_parallel_workers())))
    max_spawn = max(1, min(5, int(cfg.get("max_spawn_per_cycle") or 2)))
    max_daily = max(1, int(cfg.get("max_daily_tasks") or 12))
    cooldown = max(60, int(cfg.get("cooldown_seconds") or 300))

    state_path = root / "state" / "scheduler_state.json"
    state = _load_sched_state(state_path)
    today = time.strftime("%Y-%m-%d", time.gmtime(now_ts))
    if state.get("daily_date") != today:
        state["daily_date"] = today
        state["daily_count"] = 0

    mise = build_mise(db, root, backlog_files=backlog_files, open_prs=open_prs)
    mise_public = {k: v for k, v in mise.items() if not k.startswith("_")}
    if not dry_run:
        (root / "state").mkdir(parents=True, exist_ok=True)
        encoded = json.dumps(mise_public, ensure_ascii=False, indent=2) + "\n"
        (root / "state" / "ops-state.json").write_text(encoded, encoding="utf-8")
        (root / "state" / "mise.json").write_text(encoded, encoding="utf-8")

    queued = mise["queue_counts"]["ready"] + mise["queue_counts"]["running"]
    _enabled_repos_check = set(hub_config.get_all_repos())
    _default_repo_check = hub_config.get_default_repo()
    has_recurring_lint = any(
        str(c.get("repo") or _default_repo_check) in _enabled_repos_check
        for c in (mise.get("recurring_lint_candidates") or [])
    )
    has_routine_todos = bool(mise.get("_routine_todo_refs"))
    if not force and not digest_mode:
        if queued >= target_depth and not mise["recent_blocked"] and not has_routine_todos:
            return {"status": "idle_queue_full", "queued": queued, "target_depth": target_depth, "enqueued": []}
        if not mise["unscheduled_todos"] and not mise["recent_blocked"] and not has_recurring_lint and not has_routine_todos:
            return {"status": "idle_no_todos", "queued": queued, "enqueued": []}
        if state["daily_count"] >= max_daily and (mise["unscheduled_todos"] or has_recurring_lint):
            return {"status": "capped_daily_limit", "daily_count": state["daily_count"], "max_daily": max_daily, "enqueued": []}
        if state.get("last_hash") == mise["mise_hash"] and (now_ts - float(state.get("last_run_at") or 0.0)) < cooldown:
            return {"status": "idle_cooldown", "mise_hash": mise["mise_hash"], "enqueued": []}

    budget_left = max(0, max_daily - state["daily_count"])
    if force:
        allowed_spawn = min(max_spawn, budget_left)
    elif digest_mode and (not cfg.get("enabled", False) or queued >= target_depth):
        allowed_spawn = 0
    else:
        allowed_spawn = min(max_spawn, max(0, target_depth - queued), budget_left)

    enabled_repos = set(hub_config.get_all_repos())
    todo_refs = mise.get("_todo_refs") or []
    enqueued: list[str] = []
    enqueued_routine: list[str] = []
    promoted_guards: list[str] = []

    # Deterministically route `[routine]` backlog items strictly into `kind='routine'` (never `develop`/PR/VM).
    for rt_item in (mise.get("_routine_todo_refs") or [])[:max_spawn]:
        if len(enqueued_routine) >= budget_left:
            break
        rt_goal = rt_item["title"] + (f"\n补充说明：{rt_item['details']}" if rt_item.get("details") else "")
        if dry_run:
            enqueued_routine.append("dry-run-routine")
            continue
        try:
            rt_tid = ops_inbox.enqueue_routine_task(db, rt_item["title"], rt_goal, source="ops-manager-routine")
        except ValueError:
            continue
        enqueued_routine.append(rt_tid)
        mark_todo_scheduled(Path(rt_item["file"]), int(rt_item["line"]), rt_tid)
    downgraded: list[dict] = []
    reprioritized: list[str] = []
    retried: list[str] = []
    clarifications: list[dict] = []
    escalations: list[dict] = []
    digest_written = ""
    skipped: list[dict] = []

    if has_recurring_lint and allowed_spawn > 0:
        p_ids, p_dg = promote_recurring_lint_tasks(
            db, root, cfg, dry_run=dry_run, max_promote=1, budget_left=allowed_spawn
        )
        promoted_guards.extend(p_ids)
        downgraded.extend(p_dg)
        allowed_spawn = max(0, allowed_spawn - len(p_ids))

    need_planner = bool(digest_mode or mise["unscheduled_todos"] or mise["recent_blocked"])
    actions: list[dict] = []
    if need_planner:
        plan_fn = planner or (_fallback_deterministic_plan if deterministic else _default_planner)
        planned = plan_fn(mise, max(0, allowed_spawn))
        actions = _normalize_actions(planned)

    for act in actions:
        action_name = str(act.get("action") or "").strip()
        if action_name not in ALLOWED_ACTIONS:
            skipped.append({"action": action_name, "reason": "disallowed_action"})
            continue

        if action_name == "create_task":
            if len(enqueued) >= allowed_spawn:
                skipped.append({"title": str(act.get("title") or ""), "reason": "spawn_cap_reached"})
                continue
            title_raw = str(act.get("title") or "").strip()[:120]
            if act.get("needs_owner"):
                escalations.append({
                    "repo": str(act.get("repo") or ""),
                    "title": str(act.get("title") or ""),
                    "reason": "needs_owner",
                })
                skipped.append({"title": str(act.get("title") or ""), "reason": "needs_owner"})
                continue
            t_idx_raw = act.get("todo_index")
            t_idx_resolved: int | None = None
            if type(t_idx_raw) is int and 0 <= t_idx_raw < len(todo_refs):
                t_idx_resolved = t_idx_raw
            elif isinstance(t_idx_raw, str) and t_idx_raw.strip().isdigit():
                cand_i = int(t_idx_raw.strip())
                if 0 <= cand_i < len(todo_refs):
                    t_idx_resolved = cand_i
            if t_idx_resolved is None and title_raw:
                norm_act_title = " ".join(title_raw.lower().split())
                for idx_ref, ref_item in enumerate(todo_refs):
                    if " ".join(str(ref_item.get("title") or "").lower().split()) == norm_act_title:
                        t_idx_resolved = idx_ref
                        break
            if not act.get("clarified"):
                clar_target = (
                    todo_refs[t_idx_resolved]
                    if t_idx_resolved is not None
                    else {
                        "repo": str(act.get("repo") or hub_config.get_default_repo()),
                        "title": title_raw,
                        "details": (
                            str(act.get("goal") or "").strip()
                            if str(act.get("goal") or "").strip() and str(act.get("goal") or "").strip() != title_raw
                            else ""
                        ),
                    }
                )
                clar = needs_clarification(clar_target)
                if clar is not None:
                    clarifications.append(clar)
                    skipped.append({"title": clar["title"], "reason": "needs_clarification"})
                    continue
            repo = str(act.get("repo") or hub_config.get_default_repo())
            if repo not in enabled_repos:
                skipped.append({"title": str(act.get("title") or ""), "reason": f"unconfigured_repo:{repo}"})
                continue
            title = str(act.get("title") or "").strip()[:120]
            goal = str(act.get("goal") or "").strip()
            acceptance = str(act.get("acceptance") or "").strip()
            if not title or not goal or not acceptance:
                skipped.append({"title": title, "reason": "incomplete_fields"})
                continue
            eff_kind, guard_note = _enforce_repo_and_redline_guard(
                repo, str(act.get("kind") or "develop"), title, goal, cfg, acceptance=acceptance
            )
            if not eff_kind:
                skipped.append({"title": title, "reason": guard_note or "disallowed_kind"})
                continue
            raw_id = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(act.get("id") or "")).strip("-")[:72]
            if not raw_id:
                raw_id = "auto-" + hashlib.sha256(f"{repo}:{title}".encode("utf-8")).hexdigest()[:10]
            prio = int(act.get("priority", 2)) if str(act.get("priority", 2)).isdigit() and int(act.get("priority", 2)) in range(4) else 2
            spec_obj = {
                "id": raw_id,
                "repo": repo,
                "title": title,
                "goal": goal,
                "acceptance": acceptance,
                "kind": eff_kind,
                "priority": prio,
                "dependencies": [],
            }
            if dry_run:
                if guard_note:
                    downgraded.append({"title": title, "repo": repo, "kind": eff_kind, "reason": guard_note, "task_id": raw_id})
                enqueued.append(raw_id)
                continue
            try:
                tid = tasks.add(db, spec_obj, source="ops-manager")
            except ValueError as exc:
                skipped.append({"title": title, "reason": str(exc)})
                continue
            if guard_note:
                downgraded.append({"title": title, "repo": repo, "kind": eff_kind, "reason": guard_note, "task_id": tid})
            enqueued.append(tid)
            if t_idx_resolved is not None and 0 <= t_idx_resolved < len(todo_refs):
                ref = todo_refs[t_idx_resolved]
                mark_todo_scheduled(Path(ref["file"]), int(ref["line"]), tid)

        elif action_name == "reprioritize":
            tid = str(act.get("task_id") or "").strip()
            try:
                prio = int(act.get("priority"))
            except (TypeError, ValueError):
                skipped.append({"task_id": tid, "reason": "invalid_priority"})
                continue
            if not tid or prio not in range(4):
                skipped.append({"task_id": tid, "reason": "invalid_priority"})
                continue
            if not dry_run:
                with db:
                    changed = db.execute(
                        "UPDATE tasks SET priority=?, updated=? WHERE id=? AND state='ready'",
                        (prio, tasks.now(), tid),
                    ).rowcount
                    if changed == 1:
                        reason = brain_index.sanitize_brain_text(str(act.get("reason") or "ops reprioritize"))[:140]
                        db.execute(
                            "INSERT INTO history(task,at,state,detail) VALUES(?,?,?,?)",
                            (tid, tasks.now(), "ready", f"Ops manager set priority={prio}: {reason}"),
                        )
                        reprioritized.append(tid)
            else:
                reprioritized.append(tid)

        elif action_name == "retry_task":
            tid = str(act.get("task_id") or "").strip()
            row = db.execute("SELECT id, kind, state, result, error FROM tasks WHERE id=?", (tid,)).fetchone() if tid else None
            if not _is_safely_retryable_row(row):
                skipped.append({"task_id": tid, "reason": "not_safely_retryable"})
                continue
            if not dry_run:
                reason = brain_index.sanitize_brain_text(str(act.get("reason") or "ops safe retry"))[:140]
                if tasks.requeue(db, tid, "ops_retry", reason, from_state="blocked", delay_minutes=0):
                    retried.append(tid)
                else:
                    skipped.append({"task_id": tid, "reason": "requeue_budget_exhausted"})
            else:
                retried.append(tid)

        elif action_name == "post_digest":
            md = brain_index.sanitize_brain_text(str(act.get("summary_md") or "")).strip()
            if md:
                digest_written = md[:4000]
                if not dry_run:
                    digest_path = root / "state" / "latest_ops_digest.md"
                    digest_path.parent.mkdir(parents=True, exist_ok=True)
                    tmp_d = digest_path.with_suffix(".md.tmp")
                    tmp_d.write_text(digest_written + "\n", encoding="utf-8")
                    tmp_d.replace(digest_path)

        elif action_name == "escalate_card":
            escalations.append({
                "task_id": str(act.get("task_id") or "").strip()[:80],
                "repo": str(act.get("repo") or ""),
                "title": brain_index.sanitize_brain_text(str(act.get("title") or ""))[:120],
                "reason": brain_index.sanitize_brain_text(str(act.get("reason") or ""))[:240],
            })

    if escalations:
        use_gemini_adv = (
            escalation_advisor is not None
            or (planner is None and not deterministic and not dry_run and (os.environ.get("AUTOLOOP_OFFLINE_OPS") or "").strip() != "1")
        )
        escalations = enrich_escalations_with_gemini(
            escalations,
            mise,
            root=root,
            advisor=escalation_advisor,
            use_llm=use_gemini_adv,
        )

    if not dry_run:
        post_mise = build_mise(db, root, backlog_files=backlog_files, open_prs=open_prs) if (enqueued or promoted_guards or reprioritized or retried) else mise
        state["last_hash"] = post_mise["mise_hash"]
        state["last_run_at"] = now_ts
        state["daily_count"] = int(state.get("daily_count") or 0) + len(enqueued) + len(promoted_guards)
        _save_sched_state(state_path, state)

    acted = bool(enqueued or enqueued_routine or promoted_guards or reprioritized or retried or digest_written or escalations or clarifications)
    out = {
        "status": "scheduled" if (enqueued or enqueued_routine or promoted_guards) else ("ops_acted" if acted else "no_tasks_enqueued"),
        "mise_hash": mise["mise_hash"],
        "enqueued": enqueued,
        "enqueued_routine": enqueued_routine,
        "promoted_guards": promoted_guards,
        "downgraded": downgraded,
        "reprioritized": reprioritized,
        "retried": retried,
        "clarifications": clarifications,
        "escalations": escalations,
        "digest_written": bool(digest_written),
        "skipped": skipped,
        "daily_count": state["daily_count"],
    }
    batch_card = render_batched_digest_card(mise, out, root=root)
    out["batch_card"] = batch_card
    if not dry_run and (digest_mode or batch_card["items"]):
        card_path = root / "state" / "latest_batch_card.json"
        card_path.parent.mkdir(parents=True, exist_ok=True)
        # Preserve applied_items for any item_id still present with unchanged state_digest so re-sending
        # a digest never wipes idempotency and causes duplicate execution.
        if card_path.is_file():
            try:
                prev_card = json.loads(card_path.read_text(encoding="utf-8"))
                prev_applied = prev_card.get("applied_items") if isinstance(prev_card, dict) else None
                if isinstance(prev_applied, dict) and prev_applied:
                    new_keys = {str(it.get("item_id") or "") for it in batch_card.get("items") or []}
                    carried = {k: v for k, v in prev_applied.items() if k in new_keys}
                    if carried:
                        batch_card["applied_items"] = carried
            except (OSError, json.JSONDecodeError):
                pass
        tmp_c = card_path.with_name(f"{card_path.name}.{os.getpid()}.{time.time_ns()}.tmp")
        tmp_c.write_text(json.dumps(batch_card, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp_c.replace(card_path)
    if not dry_run and digest_mode:
        digest_path = root / "state" / "latest_ops_digest.md"
        digest_path.parent.mkdir(parents=True, exist_ok=True)
        final_digest = digest_written or batch_card["summary_md"]
        coach_hdr = "#### 镜像教练（带真实事件锚点）"
        approval_hdr = "#### 待你一次批复（括号内为推荐项；标 [红线] 项不参与全按推荐）"
        if digest_written and coach_hdr in batch_card["summary_md"] and "镜像教练" not in digest_written:
            coach_part = batch_card["summary_md"].split(coach_hdr, 1)[1].split(approval_hdr, 1)[0].strip()
            final_digest = digest_written.rstrip() + "\n\n" + coach_hdr + ("\n" + coach_part if coach_part else "")
        if digest_written and batch_card["items"] and approval_hdr in batch_card["summary_md"] and approval_hdr not in digest_written:
            approval_part = batch_card["summary_md"].split(approval_hdr, 1)[1].strip()
            final_digest = final_digest.rstrip() + "\n\n" + approval_hdr + ("\n" + approval_part if approval_part else "")
        tmp_d = digest_path.with_suffix(".md.tmp")
        tmp_d.write_text(final_digest.rstrip() + "\n", encoding="utf-8")
        tmp_d.replace(digest_path)
        out["feishu_push"] = push_digest_to_feishu(root, final_digest, batch_card)
    elif not dry_run and batch_card["items"]:
        out["feishu_push"] = push_digest_to_feishu(root, batch_card["summary_md"], batch_card)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="DeepSeek/Codex-driven Ops Manager & Scheduler for Autoloop.")
    ap.add_argument("--root", default=str(ROOT), help="Autoloop hub root directory")
    ap.add_argument("--deterministic", action="store_true", help="Decompose TODOs deterministically without LLM")
    ap.add_argument("--digest", action="store_true", help="Force a digest/ops pass even if queue is full")
    ap.add_argument("--dry-run", action="store_true", help="Compute ops-state and candidate actions without mutating tasks.db")
    ap.add_argument("--force", action="store_true", help="Ignore queue depth and cooldown early-exit gates")
    ap.add_argument("--apply-reply", default="", help="Apply owner bulk reply (`全按推荐` or `1A 2B`) to latest_batch_card.json")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    args = ap.parse_args(argv)

    target_root = Path(args.root).expanduser().resolve()
    old_tasks_root = tasks.ROOT
    tasks.ROOT = target_root / "tasks"
    if args.apply_reply:
        try:
            with closing(tasks.connect()) as db:
                result = apply_batch_owner_reply(db, target_root, args.apply_reply, dry_run=args.dry_run)
        finally:
            tasks.ROOT = old_tasks_root
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    prs = _fetch_open_prs_summary(hub_config.get_all_repos()) if args.digest else None
    try:
        with closing(tasks.connect()) as db:
            result = run_scheduler_cycle(
                db,
                target_root,
                deterministic=args.deterministic,
                digest_mode=args.digest,
                dry_run=args.dry_run,
                force=args.force,
                open_prs=prs,
            )
    finally:
        tasks.ROOT = old_tasks_root
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(
            f"[scheduler_worker] status={result['status']} enqueued={len(result.get('enqueued') or [])} "
            f"reprioritized={len(result.get('reprioritized') or [])} retried={len(result.get('retried') or [])}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
