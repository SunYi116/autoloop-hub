#!/usr/bin/env python3
"""Living personal profile (`brain/self/`), 4-way nightly harvest triage & Mirror Coach (v3.0).

Hard privacy & quality invariants:
  1. `brain/self/{identity.md, now.md, timeline/YYYY-QX.md}` is strictly private and editable
     directly by the owner ("mirror sovereignty"). NEVER imported or injected by `worker.py`
     or `plan_worker.py` (public engineering paths stay 100% isolated).
  2. Nightly 4-way triage (`triage_harvest_record`) follows Section 3.0 iron rule: real hub/script
     tracebacks route to `bug_fix` (code PR), never prose memory.
  3. Mirror Coach (`build_mirror_coach_brief`) enforces zero platitudes: 0 anchors -> "今日无特别建议";
     routes daily tactical review to Codex and weekly/quarterly architectural/life review to Gemini.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
import time

_SELF_DIR = Path(__file__).resolve().parent
for _cand in (_SELF_DIR, _SELF_DIR.parent / "memory"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

import brain_index  # noqa: E402
import harvest_collector  # noqa: E402

BUG_TRACEBACK_RE = re.compile(
    r"Traceback \(most recent call last\)|File \"[^\"]*[\\/](?:bin|hub|scripts)[\\/]|delivery-autofix\.ts:\d+",
    re.I,
)
PORTFOLIO_SIGNAL_RE = re.compile(
    r"(?:终稿|定稿|已完成.*(?:汇报|报告|作业|PPT|讲义|复习|小抄)|\.pptx|\.docx|Notion\s*组会)",
    re.I,
)
SELF_OR_PREF_RE = re.compile(
    r"(?:以后都|记住我|我不喜欢|我偏好|别再|熬夜|睡眠|精力|迷茫|纠结|想买|想玩|人生|职业|娱乐|电影|游戏|节奏|风格)",
    re.I,
)


def _current_quarter(now_ts: float | None = None) -> str:
    tm = time.gmtime(now_ts if now_ts is not None else time.time())
    q = (tm.tm_mon - 1) // 3 + 1
    return f"{tm.tm_year}-Q{q}"


def ensure_self_scaffold(brain_dir: Path, *, now_ts: float | None = None) -> dict:
    """Idempotently create editable seed templates under `<brain_dir>/self/` with 0700/0600 permissions."""
    bdir = harvest_collector.mkdir_private(Path(brain_dir))
    self_dir = harvest_collector.mkdir_private(bdir / "self")
    tl_dir = harvest_collector.mkdir_private(self_dir / "timeline")
    quarter = _current_quarter(now_ts)

    templates = {
        self_dir / "identity.md": (
            "# Identity (Owner Editable Seed)\n\n"
            "- Core values & decision style: pragmatic, evidence-first, concise, dislikes fluff.\n"
            "- Long-term horizons: (fill or let weekly confirmed updates refine).\n"
            "- Life & entertainment tastes: (fill or share via mobile shortcut).\n"
        ),
        self_dir / "now.md": (
            "# Now (Rolling Current Focus — Refreshed Weekly)\n\n"
            "- Active focus: (auto-refreshed from confirmed weekly digest).\n"
            "- Energy & sleep rhythm: (optional weekly aggregate).\n"
            "- Current life / entertainment interests: (optional).\n"
        ),
        tl_dir / f"{quarter}.md": (
            f"# Timeline {quarter}\n\n"
            "<!-- Quarterly turning points, key decisions, and cognitive milestones -->\n"
        ),
    }
    created: list[str] = []
    for path, content in templates.items():
        if not path.exists():
            harvest_collector.write_private_text(path, content)
            created.append(path.relative_to(bdir).as_posix())
        else:
            harvest_collector.chmod_private(path, is_dir=False)
    return {"self_dir": str(self_dir), "created": created, "quarter": quarter}


def load_self_context(brain_dir: Path, *, mode: str = "friend", max_chars: int = 2800) -> dict:
    """Load living personal profile strictly for `friend`/`personal` mode; returns empty for `engineering`."""
    norm_mode = str(mode or "engineering").strip().lower()
    if norm_mode == "engineering":
        return {
            "mode": "engineering",
            "context_md": "",
            "files_loaded": [],
            "tone_instruction": "冷静严谨、实测说话的工程师下属，只基于代码与验收事实沟通。",
        }

    self_dir = Path(brain_dir) / "self"
    sections: list[str] = []
    loaded: list[str] = []
    used = 0

    candidates: list[Path] = [self_dir / "identity.md", self_dir / "now.md"]
    tl_dir = self_dir / "timeline"
    if tl_dir.is_dir():
        tl_files = sorted([p for p in tl_dir.glob("*.md") if not p.name.startswith(".") and not p.is_symlink()], reverse=True)
        if tl_files:
            candidates.append(tl_files[0])

    for fp in candidates:
        if not fp.is_file() or fp.is_symlink():
            continue
        remaining = max_chars - used
        if remaining < 80:
            break
        raw = harvest_collector.sanitize_private_text(fp.read_text(encoding="utf-8", errors="replace")).strip()
        if not raw:
            continue
        snippet = raw[:remaining]
        sections.append(snippet)
        loaded.append(fp.relative_to(Path(brain_dir)).as_posix())
        used += len(snippet)

    return {
        "mode": "friend",
        "context_md": "\n\n---\n\n".join(sections),
        "files_loaded": loaded,
        "tone_instruction": (
            "以认识很久的坦诚老朋友口吻交流：结合 identity.md 与 now.md 的当下处境给具体建议；"
            "不演戏、不灌廉价鸡汤、不盲目顺着夸，该给反方视角或提醒早睡休息时直说。"
        ),
    }


def triage_harvest_record(record: dict) -> dict:
    """4-way nightly triage strictly honoring Section 3.0 iron rule: bugs -> code PR, never prose memory."""
    turns = record.get("turns") if isinstance(record.get("turns"), list) else []
    blob = "\n".join(str(t.get("text") or "") for t in turns if isinstance(t, dict))
    if BUG_TRACEBACK_RE.search(blob):
        return {"route": "bug_fix", "reason": "hub_or_script_traceback_detected"}
    if PORTFOLIO_SIGNAL_RE.search(blob):
        return {"route": "portfolio", "reason": "completed_non_code_deliverable"}
    if SELF_OR_PREF_RE.search(blob) or int(record.get("friction_hits") or 0) >= 1:
        return {"route": "self_or_preference_candidate", "reason": "owner_signal_or_correction"}
    return {"route": "discard", "reason": "ephemeral_lookup_or_noise"}


def build_mirror_coach_brief(
    brain_dir: Path,
    anchors: list[dict],
    *,
    cadence: str = "daily",
) -> dict:
    """Build cadence-routed Mirror Coach brief (Section 3.4): zero platitudes, real anchors required."""
    norm_cadence = str(cadence or "daily").strip().lower()
    if norm_cadence not in ("daily", "weekly", "quarterly"):
        raise ValueError("cadence must be daily, weekly, or quarterly")

    if not anchors:
        return {
            "cadence": norm_cadence,
            "skip": True,
            "recommended_model": "codex" if norm_cadence == "daily" else "gemini",
            "output_md": "今日无特别建议。" if norm_cadence == "daily" else "本周期无显著高摩擦锚点，保持当前节奏即可。",
            "prompt": "",
        }

    self_ctx = load_self_context(brain_dir, mode="friend", max_chars=1800)
    if norm_cadence == "daily":
        model = "codex"
        scope_rule = "仅输出 0–1 条战术级建议（严格 <=5 行），聚焦今天具体 Prompt 边界、沟通摩擦或作息提醒；若无真实盲区只写「今日无特别建议」。"
    elif norm_cadence == "weekly":
        model = "gemini"
        scope_rule = "输出 2–3 条中观复盘：跨 7 天识别是否某模块反复打补丁该重构、有无低收益内耗、精力是否偏离 now.md 主线。"
    else:
        model = "gemini"
        scope_rule = "结合季度 timeline/ 与 identity.md 做宏观方向与认知演变复盘，提出 2–3 个高杠杆取舍问题。"

    prompt = (
        "你是主人的镜像教练（不灌鸡汤、不硬凑大道理、每条必须绑定下方真实事件锚点并给出立即可用的替代做法）。\n"
        f"频率档位：{norm_cadence}｜规则：{scope_rule}\n\n"
        f"【主人当下画像（私有）】\n{self_ctx['context_md'] or '（暂无种子画像）'}\n\n"
        f"【高摩擦/转折真实锚点】\n{json.dumps(anchors[:6], ensure_ascii=False)}"
    )
    return {
        "cadence": norm_cadence,
        "skip": False,
        "recommended_model": model,
        "anchor_count": len(anchors),
        "prompt": prompt,
    }


def run_harvest_triage(harvest_dir: Path, brain_dir: Path, *, state_path: Path | None = None) -> dict:
    """Idempotently execute 4-way nightly harvest triage into private brain directories (0700/0600)."""
    hdir = Path(harvest_dir)
    bdir = harvest_collector.mkdir_private(Path(brain_dir))
    counts = {"bug_fix": 0, "portfolio": 0, "self_or_preference_candidate": 0, "discard": 0}
    written: list[str] = []
    bug_records: list[dict] = []
    if not hdir.is_dir():
        return {"counts": counts, "written": written, "bug_records": bug_records}

    seen_ids: set[str] = set()
    if state_path and state_path.is_file():
        try:
            st = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(st, dict):
                seen_ids = set(st.get("triaged_ids") or [])
        except (OSError, json.JSONDecodeError):
            pass

    date_str = time.strftime("%Y-%m-%d", time.gmtime())
    for fp in sorted(hdir.glob("*.jsonl")):
        if fp.is_symlink():
            continue
        try:
            lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for raw in lines:
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            sid = str(rec.get("session_id") or "")
            sig = f"{sid}:{rec.get('user_turns', 0)}:{rec.get('friction_hits', 0)}"
            if sid and sig in seen_ids:
                continue
            decision = triage_harvest_record(rec)
            route = decision["route"]
            counts[route] = counts.get(route, 0) + 1
            src = harvest_collector._slug(str(rec.get("source") or "agent"), fallback="agent")
            user_lines = [
                harvest_collector.sanitize_private_text(str(t.get("text") or ""))[:220]
                for t in (rec.get("turns") or [])
                if isinstance(t, dict) and t.get("role") == "user"
            ]
            snippet = "\n".join(f"- {u}" for u in user_lines[:4]) or "- (no user text)"
            if route == "bug_fix":
                bug_records.append({"session_id": sid, "source": src, "reason": decision["reason"], "sample": user_lines[:2]})
            elif route == "portfolio":
                pdir = harvest_collector.mkdir_private(bdir / "portfolio")
                out = pdir / f"{date_str}-{src}-{sid[:8] or 'item'}.md"
                harvest_collector.write_private_text(
                    out,
                    f"# Portfolio Index ({src})\n- Date: `{date_str}` | Session: `{sid}`\n\n{snippet}\n",
                )
                written.append(out.relative_to(bdir).as_posix())
            elif route == "self_or_preference_candidate":
                cdir = harvest_collector.mkdir_private(bdir / "inbox-candidates")
                out = cdir / f"{date_str}-{src}-{sid[:8] or 'cand'}.md"
                harvest_collector.write_private_text(
                    out,
                    f"# Self/Preference Candidate ({src})\n- Date: `{date_str}` | Session: `{sid}`\n\n{snippet}\n",
                )
                written.append(out.relative_to(bdir).as_posix())
            if sid:
                seen_ids.add(sig)

    if state_path:
        harvest_collector.write_private_text(
            state_path,
            json.dumps({"triaged_ids": sorted(seen_ids)[-5000:]}, ensure_ascii=False, indent=2) + "\n",
        )
    return {"counts": counts, "written": written, "bug_records": bug_records}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Living personal profile scaffold, 4-way triage & Mirror Coach brief builder.")
    ap.add_argument("--brain-dir", required=True, help="Private brain directory")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="Idempotently scaffold brain/self/{identity.md, now.md, timeline/}")
    p_load = sub.add_parser("load", help="Preview loaded context for friend or engineering mode")
    p_load.add_argument("--mode", default="friend", choices=("friend", "engineering"))
    p_tri = sub.add_parser("triage", help="Run 4-way Section 3.0 triage on harvest JSONL buffers")
    p_tri.add_argument("--harvest-dir", required=True, help="Private harvest directory")
    p_tri.add_argument("--state", default="", help="Optional triage state JSON path")
    p_coach = sub.add_parser("coach", help="Extract high-friction anchors and build Mirror Coach brief")
    p_coach.add_argument("--harvest-dir", required=True, help="Private harvest directory")
    p_coach.add_argument("--cadence", default="daily", choices=("daily", "weekly", "quarterly"))
    p_coach.add_argument("--max-items", type=int, default=6)

    args = ap.parse_args(argv)
    bdir = Path(args.brain_dir).expanduser().resolve()
    if args.cmd == "init":
        res = ensure_self_scaffold(bdir)
    elif args.cmd == "load":
        res = load_self_context(bdir, mode=args.mode)
    elif args.cmd == "triage":
        spath = Path(args.state).expanduser().resolve() if args.state else (bdir / ".triage_state.json")
        res = run_harvest_triage(Path(args.harvest_dir).expanduser().resolve(), bdir, state_path=spath)
    else:
        anchors = harvest_collector.extract_high_friction_anchors(
            Path(args.harvest_dir).expanduser().resolve(), max_items=args.max_items
        )
        res = build_mirror_coach_brief(bdir, anchors, cadence=args.cadence)
    try:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    except UnicodeEncodeError:
        print(json.dumps(res, ensure_ascii=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
