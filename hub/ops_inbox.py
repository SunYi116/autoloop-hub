#!/usr/bin/env python3
"""Unified multi-entry intake CLI & library (AGY / Codex / Feishu / SyncBox todos.md).

Allows the owner to submit coarse ideas, code tasks, or non-coding `routine` requests
from any interactive client (Antigravity Gemini, Codex, Feishu chat, or markdown todos)
into a single consistent inbox backed by `todos.md` and `tasks.db`.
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

import brain_index  # noqa: E402
import hub_config  # noqa: E402
import tasks  # noqa: E402

ROOT = hub_config.ROOT
MAC_DESKTOP_HINT_RE = re.compile(
    r"\.(?:pptx|docx|pdf|key)\b|\b(?:ppt|pptx|docx|keynote|libreoffice|mn5|marginnote|anki)\b"
    r"|幻灯片|演示文稿|排版|视觉渲染|拆书|脑图|复习卡|一页纸|小抄|课程\s*PDF|作业原稿",
    re.I,
)
DOMAIN_HINTS = (
    ("group-meeting", re.compile(r"组会|周报|汇报|notion|导师|progress\s+report", re.I)),
    ("academic-ppt", re.compile(r"\bpptx?\b|幻灯片|答辩|宣讲|slide|deck", re.I)),
    ("exam-study", re.compile(r"复习|考试|讲义|小抄|一页纸|真题|mn5|marginnote|脑图|带学", re.I)),
    ("coursework-doc", re.compile(r"作业|实验报告|课程报告|论文|开题|docx|latex", re.I)),
)


def infer_routine_capability(text: str, attachments: list[dict] | None = None) -> str:
    """Route desktop rendering / MarginNote / Office-binary tasks to `mac-desktop`, pure text to `linux-text`."""
    blob = str(text or "")
    for att in attachments or []:
        blob += " " + str(att.get("name") or "") + " " + str(att.get("path") or "")
    return "mac-desktop" if MAC_DESKTOP_HINT_RE.search(blob) else "linux-text"


def infer_routine_domain(text: str) -> str:
    blob = str(text or "")
    for domain, rx in DOMAIN_HINTS:
        if rx.search(blob):
            return domain
    return "general"


def append_todo(
    root: Path,
    title: str,
    *,
    repo: str | None = None,
    routine: bool = False,
    details: str = "",
    attachments: list[dict] | None = None,
    source: str = "cli",
    backlog_file: Path | None = None,
) -> dict:
    """Append one normalized unchecked TODO entry to `todos.md` and audit it in `inbox/intake.jsonl`."""
    root = Path(root)
    clean_title = " ".join(brain_index.sanitize_brain_text(title).split())[:140]
    clean_details = " ".join(brain_index.sanitize_brain_text(details).split())[:500]
    if not clean_title:
        raise ValueError("title must be non-empty")

    target_repo = tasks.ROUTINE_DEFAULT_REPO if routine else (repo or hub_config.get_default_repo())
    tag = "[routine]" if routine else f"[{target_repo}]"
    line = f"- [ ] {tag} {clean_title}" + (f" | {clean_details}" if clean_details else "")

    todo_path = Path(backlog_file) if backlog_file is not None else (root / "todos.md")
    todo_path.parent.mkdir(parents=True, exist_ok=True)
    with hub_config.file_lock(todo_path.with_suffix(".lock"), blocking=True):
        existing = todo_path.read_text(encoding="utf-8") if todo_path.is_file() else "# Autoloop Inbox TODOs\n\n"
        if existing and not existing.endswith("\n"):
            existing += "\n"
        tmp = todo_path.with_name(f"{todo_path.name}.{os.getpid()}.{time.time_ns()}.tmp")
        tmp.write_text(existing + line + "\n", encoding="utf-8")
        tmp.replace(todo_path)

    intake_dir = root / "inbox"
    intake_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": str(source or "cli")[:40],
        "routine": bool(routine),
        "repo": target_repo,
        "title": clean_title,
        "details": clean_details,
        "attachments": [
            {"name": str(a.get("name") or "")[:120], "size": int(a.get("size") or 0), "ext": str(a.get("ext") or "")[:16]}
            for a in (attachments or [])[:8]
            if isinstance(a, dict)
        ],
    }
    with (intake_dir / "intake.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    return {"file": str(todo_path), "line": line, "record": record}


def enqueue_routine_task(
    db,
    title: str,
    goal: str,
    *,
    domain: str | None = None,
    capability: str | None = None,
    delivery_target: str = "feishu",
    skill: str = "",
    attachments: list[dict] | None = None,
    priority: int = 2,
    source: str = "ops-inbox",
) -> str:
    """Enqueue a non-coding `kind='routine'` task with capability routing and attachment metadata."""
    clean_title = " ".join(brain_index.sanitize_brain_text(title).split())[:120]
    clean_goal = brain_index.sanitize_brain_text(goal).strip()
    if not clean_title or not clean_goal:
        raise ValueError("routine task requires non-empty title and goal")
    eff_domain = domain or infer_routine_domain(f"{clean_title}\n{clean_goal}")
    eff_cap = capability or infer_routine_capability(f"{clean_title}\n{clean_goal}", attachments)
    att_sig = "|".join(
        f"{a.get('name', '')}:{a.get('rel_path', '')}"
        for a in (attachments or [])[:6]
        if isinstance(a, dict)
    )
    eff_prio = int(priority) if int(priority) in range(4) else 2
    eff_target = str(delivery_target or "feishu")
    h = hashlib.sha256(
        f"{eff_domain}|{eff_cap}|{eff_target}|{eff_prio}|{clean_title}|{clean_goal}|{att_sig}|{time.strftime('%Y%m%d')}".encode("utf-8")
    ).hexdigest()[:8]
    slug = re.sub(r"[^a-z0-9]+", "-", clean_title.lower()).strip("-")[:28] or eff_domain
    tid = f"routine-{slug}-{h}"
    spec = {
        "domain": eff_domain,
        "capability": eff_cap,
        "delivery_target": str(delivery_target or "feishu"),
        "skill": str(skill or ""),
        "attachments": [
            {
                "name": str(a.get("name") or "")[:120],
                "rel_path": str(a.get("rel_path") or "")[:240],
                "preview": brain_index.sanitize_brain_text(str(a.get("preview") or ""))[:600],
            }
            for a in (attachments or [])[:6]
            if isinstance(a, dict)
        ],
    }
    return tasks.add(
        db,
        {
            "id": tid,
            "repo": tasks.ROUTINE_DEFAULT_REPO,
            "title": clean_title,
            "goal": clean_goal,
            "acceptance": "1. 按用户个人风格与对应场景偏好卡产出清晰成品；2. 附带 4 行收口交付卡；3. 严禁泄露隐私到公开代码仓。",
            "kind": "routine",
            "priority": int(priority) if int(priority) in range(4) else 2,
            "dependencies": [],
            "spec": spec,
        },
        source=source,
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Unified multi-client inbox for Autoloop Hub (AGY / Codex / Feishu).")
    ap.add_argument("--root", default=str(ROOT), help="Autoloop hub root directory")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add", help="Append a coarse idea or task to the unified todos.md inbox")
    p_add.add_argument("title", help="Task or idea summary")
    p_add.add_argument("--repo", default=None, help="Target repository (owner/repo)")
    p_add.add_argument("--routine", action="store_true", help="Mark as non-coding personal/daily routine item")
    p_add.add_argument("--details", default="", help="Optional constraints or extra context")
    p_add.add_argument("--source", default="cli", help="Originating client (agy / codex / feishu / cli)")

    p_rt = sub.add_parser("routine", help="Directly enqueue a non-coding kind=routine task into tasks.db")
    p_rt.add_argument("title", help="Routine task title")
    p_rt.add_argument("--goal", default="", help="Detailed prompt/goal (defaults to title)")
    p_rt.add_argument("--domain", default=None, help="Preference domain (group-meeting / academic-ppt / exam-study / coursework-doc / general)")
    p_rt.add_argument("--capability", default=None, help="Required worker capability (linux-text / mac-desktop)")
    p_rt.add_argument("--delivery", default="feishu", help="Delivery target (feishu / notion / local)")
    p_rt.add_argument("--skill", default="", help="Optional preferred skill name")
    p_rt.add_argument("--priority", type=int, default=2, choices=range(4))
    p_rt.add_argument("--source", default="cli")

    args = ap.parse_args(argv)
    target_root = Path(args.root).expanduser().resolve()
    if args.cmd == "add":
        res = append_todo(
            target_root,
            args.title,
            repo=args.repo,
            routine=args.routine,
            details=args.details,
            source=args.source,
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0

    old_tasks_root = tasks.ROOT
    tasks.ROOT = target_root / "tasks"
    try:
        with closing(tasks.connect()) as db:
            tid = enqueue_routine_task(
                db,
                args.title,
                args.goal or args.title,
                domain=args.domain,
                capability=args.capability,
                delivery_target=args.delivery,
                skill=args.skill,
                priority=args.priority,
                source=args.source,
            )
    finally:
        tasks.ROOT = old_tasks_root
    print(json.dumps({"enqueued_routine": tid}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
