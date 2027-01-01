#!/usr/bin/env python3
"""Autonomous non-coding Scheduler agent for Autoloop Hub (inspired by poteto/noodle schedule + mise).

Workflow:
  1. Zero-token `build_mise()` gathers unchecked backlog items from configured markdown TODO files,
     current `tasks.db` queue depth & available parallel slots, recent failures/completions, and
     recorded owner decisions.
  2. Early-exit at zero token cost when queue already meets `target_queue_depth`, no unchecked TODOs
     exist, `mise_hash` is unchanged within cooldown, or daily spawn cap is reached.
  3. Invokes a non-coding planner (default: `gemini_bridge.plan`, injectable for tests) to decompose
     coarse TODOs into concrete `develop`/`plan` tasks.
  4. Validates every proposal against enabled repos & safety boundaries (never auto-schedules GPU
     `experiment` tasks or tasks marked `needs_owner`), inserts into `tasks.db`, and stamps
     `<!-- scheduled:<task-id> -->` onto source TODO lines to prevent duplicate scheduling.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time

_SELF_DIR = Path(__file__).resolve().parent
for _cand in (_SELF_DIR, _SELF_DIR.parent / "memory"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

import hub_config  # noqa: E402
import tasks  # noqa: E402

ROOT = hub_config.ROOT
TODO_LINE_RE = re.compile(r"^(?P<prefix>\s*-\s*\[\s\]\s+)(?P<body>.+?)\s*$")
REPO_TAG_RE = re.compile(r"^\[(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)\]\s*(?P<rest>.+)$")
SCHEDULED_MARK_RE = re.compile(r"<!--\s*scheduled:([A-Za-z0-9_-]+)\s*-->")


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
        if SCHEDULED_MARK_RE.search(body):
            continue
        repo = default_repo
        rest = body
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
            "title": title[:140],
            "details": details[:600],
            "raw": raw,
        })
    return items


def mark_todo_scheduled(path: Path, line_no: int, task_id: str) -> bool:
    """Append `<!-- scheduled:<task-id> -->` to the exact TODO line idempotently."""
    if not path.is_file():
        return False
    lines = path.read_text(encoding="utf-8").splitlines()
    idx = line_no - 1
    if idx < 0 or idx >= len(lines):
        return False
    if SCHEDULED_MARK_RE.search(lines[idx]):
        return False
    lines[idx] = f"{lines[idx].rstrip()} <!-- scheduled:{task_id} -->"
    tmp = path.with_suffix(path.suffix + ".tmp")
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


def build_mise(db, root: Path, *, backlog_files: list[Path] | None = None, max_slots: int | None = None) -> dict:
    """Assemble a deterministic mise snapshot (excluding volatile timestamps from hash)."""
    root = Path(root)
    sched_cfg = hub_config.scheduler_config()
    files = backlog_files if backlog_files is not None else _resolve_backlog_files(root, sched_cfg)
    default_repo = hub_config.get_default_repo()
    enabled_repos = set(hub_config.get_all_repos())

    todos: list[dict] = []
    for bf in files:
        for item in parse_backlog_markdown(bf, default_repo):
            if item["repo"] in enabled_repos:
                todos.append(item)

    counts = {s: 0 for s in ("ready", "running", "review", "blocked", "done")}
    for row in db.execute("SELECT state, COUNT(*) AS c FROM tasks WHERE kind!='experiment' GROUP BY state").fetchall():
        if row["state"] in counts:
            counts[row["state"]] = int(row["c"])

    slots = int(max_slots if max_slots is not None else hub_config.max_parallel_workers())
    active_repos = sorted({
        row["repo"] for row in db.execute("SELECT repo FROM tasks WHERE state='running' AND kind!='experiment'").fetchall()
    })
    recent_done = [
        {"id": r["id"], "repo": r["repo"], "title": r["title"]}
        for r in db.execute("SELECT id, repo, title FROM tasks WHERE state='done' ORDER BY updated DESC LIMIT 6").fetchall()
    ]
    recent_blocked = [
        {"id": r["id"], "repo": r["repo"], "title": r["title"], "error": str(r["error"] or "")[:140]}
        for r in db.execute("SELECT id, repo, title, error FROM tasks WHERE state='blocked' ORDER BY updated DESC LIMIT 6").fetchall()
    ]
    decisions = [
        {"scope": r["scope"], "quote": str(r["quote"])[:160]}
        for r in db.execute("SELECT scope, quote FROM decisions WHERE active=1 ORDER BY created DESC LIMIT 12").fetchall()
    ]

    core = {
        "enabled_repos": sorted(enabled_repos),
        "queue_counts": counts,
        "max_parallel_workers": slots,
        "available_slots": max(0, slots - counts["running"]),
        "active_repos": active_repos,
        "unscheduled_todos": [
            {"repo": t["repo"], "title": t["title"], "details": t["details"], "file": Path(t["file"]).name, "line": t["line"]}
            for t in todos[:20]
        ],
        "recent_done": recent_done,
        "recent_blocked": recent_blocked,
        "decisions": decisions,
    }
    digest = hashlib.sha256(json.dumps(core, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]
    return {
        "mise_hash": digest,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        **core,
        "_todo_refs": todos[:20],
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


def _default_planner(mise: dict, max_spawn: int) -> dict:
    """Invoke non-coding Gemini planner to convert coarse TODOs into concrete tasks.db specs."""
    import gemini_bridge

    payload = {k: v for k, v in mise.items() if not k.startswith("_")}
    prompt = (
        "你是不写代码的 Autoloop 自动排班主管（Scheduler）。请阅读以下 mise 状态，"
        f"从 unscheduled_todos 中挑选最多 {max_spawn} 条适合自动执行的事项，拆解为标准任务单。\n"
        "硬约束：\n"
        "1. 严禁自动创建 kind='experiment'（GPU 实验）任务，只允许 'develop' 或 'plan'。\n"
        "2. 涉及删数据、改密钥/权限、修改冻结实验合同或主线方向的事项，标记 needs_owner=true 而不是排入执行。\n"
        "3. report 必须是严格 JSON 对象：{\"tasks\": [{\"todo_index\": 0, \"id\": \"auto-...\", \"repo\": \"...\", "
        "\"title\": \"...\", \"goal\": \"...\", \"acceptance\": \"...\", \"kind\": \"develop\", \"priority\": 2, "
        "\"needs_owner\": false}]}\n\n"
        + json.dumps(payload, ensure_ascii=False)
    )
    resp = gemini_bridge.plan("autoloop-scheduler", prompt, timeout=120)
    if not isinstance(resp, dict) or resp.get("failure"):
        return {"error": str((resp or {}).get("failure") or "planner_failed"), "tasks": []}
    report = str(resp.get("report") or "").strip()
    match = re.search(r"\{[\s\S]*\}", report)
    if not match:
        return {"error": "invalid_json_report", "tasks": []}
    try:
        parsed = json.loads(match.group(0))
        return parsed if isinstance(parsed, dict) else {"tasks": []}
    except json.JSONDecodeError:
        return {"error": "json_decode_error", "tasks": []}


def _fallback_deterministic_plan(mise: dict, max_spawn: int) -> dict:
    """Zero-LLM deterministic decomposer for well-formed TODO items (`--deterministic`)."""
    out = []
    for idx, todo in enumerate(mise.get("unscheduled_todos") or []):
        if len(out) >= max_spawn:
            break
        slug = re.sub(r"[^a-z0-9]+", "-", todo["title"].lower()).strip("-")[:32] or f"item-{idx}"
        h = hashlib.sha256(f"{todo['repo']}:{todo['title']}:{todo['line']}".encode("utf-8")).hexdigest()[:6]
        goal = todo["title"] + (f"\n补充说明：{todo['details']}" if todo["details"] else "")
        out.append({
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
    return {"tasks": out}


def run_scheduler_cycle(
    db,
    root: Path,
    *,
    backlog_files: list[Path] | None = None,
    planner=None,
    deterministic: bool = False,
    dry_run: bool = False,
    force: bool = False,
    now: float | None = None,
) -> dict:
    """Run one bounded scheduler cycle with zero-token early exits and safety caps."""
    root = Path(root)
    now_ts = time.time() if now is None else float(now)
    cfg = hub_config.scheduler_config()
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

    mise = build_mise(db, root, backlog_files=backlog_files)
    mise_public = {k: v for k, v in mise.items() if not k.startswith("_")}
    mise_file = root / "state" / "mise.json"
    if not dry_run:
        mise_file.parent.mkdir(parents=True, exist_ok=True)
        mise_file.write_text(json.dumps(mise_public, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    queued = mise["queue_counts"]["ready"] + mise["queue_counts"]["running"]
    if not force and queued >= target_depth:
        return {"status": "idle_queue_full", "queued": queued, "target_depth": target_depth, "enqueued": []}
    if not mise["unscheduled_todos"]:
        return {"status": "idle_no_todos", "queued": queued, "enqueued": []}
    if not force and state["daily_count"] >= max_daily:
        return {"status": "capped_daily_limit", "daily_count": state["daily_count"], "max_daily": max_daily, "enqueued": []}
    if not force and state.get("last_hash") == mise["mise_hash"] and (now_ts - float(state.get("last_run_at") or 0.0)) < cooldown:
        return {"status": "idle_cooldown", "mise_hash": mise["mise_hash"], "enqueued": []}

    budget_left = max(0, max_daily - state["daily_count"])
    allowed_spawn = min(max_spawn, max(1, target_depth - queued), budget_left) if not force else max_spawn
    if allowed_spawn <= 0:
        return {"status": "capped_daily_limit", "enqueued": []}

    plan_fn = planner or (_fallback_deterministic_plan if deterministic else _default_planner)
    planned = plan_fn(mise, allowed_spawn)
    proposals = planned.get("tasks") if isinstance(planned, dict) else []
    if not isinstance(proposals, list):
        proposals = []

    enabled_repos = set(hub_config.get_all_repos())
    todo_refs = mise.get("_todo_refs") or []
    enqueued: list[str] = []
    skipped: list[dict] = []

    for item in proposals[:allowed_spawn]:
        if not isinstance(item, dict):
            continue
        if item.get("needs_owner"):
            skipped.append({"title": str(item.get("title") or ""), "reason": "needs_owner"})
            continue
        kind = str(item.get("kind") or "develop")
        if kind not in ("develop", "plan"):
            skipped.append({"title": str(item.get("title") or ""), "reason": f"disallowed_kind:{kind}"})
            continue
        repo = str(item.get("repo") or hub_config.get_default_repo())
        if repo not in enabled_repos:
            skipped.append({"title": str(item.get("title") or ""), "reason": f"unconfigured_repo:{repo}"})
            continue
        raw_id = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(item.get("id") or "")).strip("-")[:72]
        if not raw_id:
            raw_id = "auto-" + hashlib.sha256(f"{repo}:{item.get('title')}".encode("utf-8")).hexdigest()[:10]
        spec_obj = {
            "id": raw_id,
            "repo": repo,
            "title": str(item.get("title") or "").strip()[:120],
            "goal": str(item.get("goal") or "").strip(),
            "acceptance": str(item.get("acceptance") or "").strip(),
            "kind": kind,
            "priority": int(item.get("priority", 2)) if int(item.get("priority", 2)) in range(4) else 2,
            "dependencies": [],
        }
        if not spec_obj["title"] or not spec_obj["goal"] or not spec_obj["acceptance"]:
            skipped.append({"title": spec_obj["title"], "reason": "incomplete_fields"})
            continue
        if dry_run:
            enqueued.append(raw_id)
            continue
        try:
            tid = tasks.add(db, spec_obj, source="autonomous-scheduler")
        except ValueError as exc:
            skipped.append({"title": spec_obj["title"], "reason": str(exc)})
            continue
        enqueued.append(tid)
        t_idx = item.get("todo_index")
        if isinstance(t_idx, int) and 0 <= t_idx < len(todo_refs):
            ref = todo_refs[t_idx]
            mark_todo_scheduled(Path(ref["file"]), int(ref["line"]), tid)

    if not dry_run:
        post_mise = build_mise(db, root, backlog_files=backlog_files) if enqueued else mise
        state["last_hash"] = post_mise["mise_hash"]
        state["last_run_at"] = now_ts
        state["daily_count"] = int(state.get("daily_count") or 0) + len(enqueued)
        _save_sched_state(state_path, state)

    return {
        "status": "scheduled" if enqueued else "no_tasks_enqueued",
        "mise_hash": mise["mise_hash"],
        "enqueued": enqueued,
        "skipped": skipped,
        "daily_count": state["daily_count"],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Autonomous non-coding scheduler for Autoloop tasks.db.")
    ap.add_argument("--root", default=str(ROOT), help="Autoloop hub root directory")
    ap.add_argument("--deterministic", action="store_true", help="Decompose TODOs deterministically without calling LLM")
    ap.add_argument("--dry-run", action="store_true", help="Compute mise and candidate tasks without mutating tasks.db")
    ap.add_argument("--force", action="store_true", help="Ignore queue depth and cooldown early-exit gates")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    args = ap.parse_args(argv)

    with closing(tasks.connect()) as db:
        result = run_scheduler_cycle(
            db,
            Path(args.root),
            deterministic=args.deterministic,
            dry_run=args.dry_run,
            force=args.force,
        )
    if args.as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"[scheduler_worker] status={result['status']} enqueued={len(result.get('enqueued') or [])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
