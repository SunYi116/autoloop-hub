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

from datetime import date, datetime, timedelta, timezone
import argparse
import hashlib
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
    """Load living personal profile strictly for `friend`/`personal` mode (fail-closed for all other modes)."""
    norm_mode = str(mode or "engineering").strip().lower()
    if norm_mode not in ("friend", "personal"):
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
        scope_rule = (
            "1) 输出 0–1 条战术级建议（<=5 行），聚焦今天具体 Prompt 边界、沟通摩擦或作息提醒；"
            "2) 附 1 行「🛠️ 省力自动化雷达」：若今天对话中发现主人重复手动做的杂活/来回复制/可交 AI 自动跑的步骤，"
            "指出具体可合入 autoloop-hub 的小功能或定时任务（无明显机会写「无」，绝不硬凑）。"
        )
    elif norm_cadence == "weekly":
        model = "gemini"
        scope_rule = (
            "1) 输出 2–3 条中观复盘：跨 7 天识别是否某模块反复打补丁该重构、有无低收益内耗、精力是否偏离 now.md 主线；"
            "2) 必含「🛠️ 省力自动化建议（可合入 autoloop-hub）」：从本周真实对话锚点提炼 1–2 个能帮主人省精力的自动化新功能方案（含触发时机与预期收益），供主人一键立项开发。"
        )
    else:
        model = "gemini"
        scope_rule = "结合季度 timeline/ 与 identity.md 做宏观方向与认知演变复盘，提出 2–3 个高杠杆取舍问题及中台架构演进建议。"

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
                safe_sid = hashlib.sha256(str(sid or "item").encode("utf-8")).hexdigest()[:8]
                out = (pdir / f"{date_str}-{src}-{safe_sid}.md").resolve()
                if out.parent != pdir.resolve():
                    raise ValueError(f"Unsafe portfolio output path for session_id: {sid!r}")
                harvest_collector.write_private_text(
                    out,
                    f"# Portfolio Index ({src})\n- Date: `{date_str}` | Session: `{safe_sid}`\n\n{snippet}\n",
                )
                written.append(out.relative_to(bdir.resolve()).as_posix())
            elif route == "self_or_preference_candidate":
                cdir = harvest_collector.mkdir_private(bdir / "inbox-candidates")
                safe_sid = hashlib.sha256(str(sid or "cand").encode("utf-8")).hexdigest()[:8]
                out = (cdir / f"{date_str}-{src}-{safe_sid}.md").resolve()
                if out.parent != cdir.resolve():
                    raise ValueError(f"Unsafe candidate output path for session_id: {sid!r}")
                harvest_collector.write_private_text(
                    out,
                    f"# Self/Preference Candidate ({src})\n- Date: `{date_str}` | Session: `{safe_sid}`\n\n{snippet}\n",
                )
                written.append(out.relative_to(bdir.resolve()).as_posix())
            if sid:
                seen_ids.add(sig)

    # Also triage private mobile intake drops (`<harvest_dir>/mobile/*.md`):
    # - `health_full` / `health_summary` -> full daily record archived to `brain/self/health/YYYY-MM-DD.md`
    #   + compact 1-line summary candidate for `now.md`.
    # - `share` / `voice` / `idea` -> routed directly into `brain/inbox-candidates/` for auto-refresh.
    mobile_dir = hdir / "mobile"
    if mobile_dir.is_dir():
        def _mobile_sort_key(p: Path) -> tuple[float, str]:
            try:
                return (float(p.stat().st_mtime), p.name)
            except OSError:
                return (0.0, p.name)

        for mfp in sorted(mobile_dir.glob("*.md"), key=_mobile_sort_key):
            if mfp.is_symlink() or mfp.name.startswith("."):
                continue
            msig = f"mobile:{mfp.name}"
            if msig in seen_ids:
                continue
            try:
                mraw = mfp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            mlines = [ln.strip() for ln in mraw.splitlines() if ln.strip()]
            if not mlines:
                seen_ids.add(msig)
                continue
            header = mlines[0].lower()
            is_health_full = "(health_full)" in header
            is_health_summary = "(health_summary)" in header
            is_health = is_health_full or is_health_summary
            body_lines = [
                harvest_collector.sanitize_private_text(ln)
                for ln in mlines[1:]
                if not (ln.startswith("- Date:") and "| App:" in ln)
            ]
            explicit_date_m = re.search(r"(?im)^-\s*date\s*:\s*`?(20\d{2}-\d{2}-\d{2})`?", "\n".join(body_lines))
            date_m = explicit_date_m or DATE_ISO_RE.search(mfp.name) or DATE_ISO_RE.search(mraw[:200])
            rec_date = date_m.group(1) if date_m else date_str
            file_hash = hashlib.sha256(mfp.name.encode("utf-8")).hexdigest()[:8]
            if is_health:
                health_dir = harvest_collector.mkdir_private(bdir / "self" / "health")
                h_out = (health_dir / f"{rec_date}.md").resolve()
                if h_out.parent != health_dir.resolve():
                    raise ValueError(f"Unsafe health output path for date: {rec_date!r}")
                clipped = body_lines[:44]
                # Never allow a sparse `health_summary` to clobber an existing `health_full` archive for the same date.
                existing_head = h_out.read_text(encoding="utf-8", errors="replace")[:200] if h_out.is_file() else ""
                existing_is_full = (
                    "<!-- kind: health_full -->" in existing_head
                    or existing_head.lstrip().startswith("# Apple Health Full (")
                )
                if not (is_health_summary and existing_is_full):
                    kind_marker = "<!-- kind: health_full -->" if is_health_full else "<!-- kind: health_summary -->"
                    h_doc = f"# Apple Health ({rec_date})\n{kind_marker}\n\n" + "\n".join(clipped) + "\n"
                    harvest_collector.write_private_text(h_out, h_doc)
                    written.append(h_out.relative_to(bdir.resolve()).as_posix())
                # Compact 1-line summary candidate for `now.md`
                compact_parts = [
                    (ln[2:].strip() if ln.startswith("- ") else ln.strip())[:48]
                    for ln in clipped[:6]
                    if (ln[2:].strip() if ln.startswith("- ") else ln.strip())
                ]
                summary_line = f"健康数据同步({rec_date})：" + " | ".join(compact_parts)
                cdir = harvest_collector.mkdir_private(bdir / "inbox-candidates")
                c_out = (cdir / f"{rec_date}-ios-health-{file_hash}.md").resolve()
                if c_out.parent != cdir.resolve():
                    raise ValueError(f"Unsafe candidate output path for mobile file: {mfp.name!r}")
                harvest_collector.write_private_text(
                    c_out,
                    f"# Self/Preference Candidate (ios-health)\n- Date: `{rec_date}`\n\n- {summary_line[:240]}\n",
                )
                written.append(c_out.relative_to(bdir.resolve()).as_posix())
                counts["self_or_preference_candidate"] = counts.get("self_or_preference_candidate", 0) + 1
            else:
                def _strip_bullet(line: str) -> str:
                    s = line.strip()
                    return s[2:].strip() if s.startswith("- ") else s

                is_daily_sync = "| app: `ios-daily-sync`" in mraw[:260].lower() or any(
                    ln.strip() == "- Title: 每日全量生活与状态同步" for ln in body_lines[:3]
                )
                if is_daily_sync:
                    # Single-file overwrite snapshot (zero accumulation) preserving full weather/calendar/reminders/music/OCR.
                    self_dir = harvest_collector.mkdir_private(bdir / "self")
                    daily_out = (self_dir / "ios-daily-latest.md").resolve()
                    if daily_out.parent != self_dir.resolve():
                        raise ValueError("Unsafe ios-daily-latest path")
                    snap_body = [ln for ln in body_lines if not ln.startswith("- Title:")][:44]
                    harvest_collector.write_private_text(
                        daily_out,
                        f"# iOS Daily Snapshot ({rec_date})\n\n" + "\n".join(snap_body) + "\n",
                    )
                    written.append(daily_out.relative_to(bdir.resolve()).as_posix())
                    # Parse section buckets for a clean 1-line summary in now.md (preserving leading minus signs like `-1°C`).
                    sec_map: dict[str, list[str]] = {}
                    cur_sec = ""
                    for ln in snap_body:
                        s = _strip_bullet(ln)
                        if not s:
                            continue
                        if s.startswith("[") and s.endswith("]") and len(s) <= 32:
                            cur_sec = s[1:-1]
                            sec_map.setdefault(cur_sec, [])
                        elif cur_sec:
                            sec_map[cur_sec].append(s)
                    bits: list[str] = []
                    if sec_map.get("天气"):
                        bits.append(f"天气 {sec_map['天气'][0][:30]}")
                    if sec_map.get("日历"):
                        bits.append("日历 " + "/".join(x[:14] for x in sec_map["日历"][:3]))
                    if sec_map.get("提醒"):
                        bits.append("提醒 " + "/".join(x[:14] for x in sec_map["提醒"][:3]))
                    music_key = next((k for k in sec_map if "music" in k.lower()), "")
                    if music_key and sec_map.get(music_key):
                        bits.append("音乐 " + "/".join(x[:16] for x in sec_map[music_key][:2]))
                    one_line = f"日常同步({rec_date})：" + (" | ".join(bits) if bits else "已更新 ios-daily-latest")
                    cdir = harvest_collector.mkdir_private(bdir / "inbox-candidates")
                    c_out = (cdir / f"{rec_date}-ios-daily-{file_hash}.md").resolve()
                    if c_out.parent != cdir.resolve():
                        raise ValueError(f"Unsafe candidate output path for mobile file: {mfp.name!r}")
                    harvest_collector.write_private_text(
                        c_out,
                        f"# Self/Preference Candidate (ios-daily)\n- Date: `{rec_date}`\n\n- {one_line[:240]}\n",
                    )
                    written.append(c_out.relative_to(bdir.resolve()).as_posix())
                    counts["self_or_preference_candidate"] = counts.get("self_or_preference_candidate", 0) + 1
                else:
                    compact_lines = [_strip_bullet(ln)[:220] for ln in body_lines if _strip_bullet(ln)][:4]
                    if compact_lines:
                        cdir = harvest_collector.mkdir_private(bdir / "inbox-candidates")
                        c_out = (cdir / f"{rec_date}-ios-mobile-{file_hash}.md").resolve()
                        if c_out.parent != cdir.resolve():
                            raise ValueError(f"Unsafe candidate output path for mobile file: {mfp.name!r}")
                        snippet_m = "\n".join(f"- {u}" for u in compact_lines)
                        harvest_collector.write_private_text(
                            c_out,
                            f"# Self/Preference Candidate (ios-mobile)\n- Date: `{rec_date}`\n\n{snippet_m}\n",
                        )
                        written.append(c_out.relative_to(bdir.resolve()).as_posix())
                        counts["self_or_preference_candidate"] = counts.get("self_or_preference_candidate", 0) + 1
                    else:
                        counts["discard"] = counts.get("discard", 0) + 1
            seen_ids.add(msig)

    if state_path:
        harvest_collector.write_private_text(
            state_path,
            json.dumps({"triaged_ids": sorted(seen_ids)[-5000:]}, ensure_ascii=False, indent=2) + "\n",
        )
    return {"counts": counts, "written": written, "bug_records": bug_records}


CAREER_ROUTE_RE = re.compile(
    r"(?:实习|求职|读博|offer|薪资|面试|职业|毕业|career|internship|research\s+lab)",
    re.I,
)
RESOURCES_ROUTE_RE = re.compile(
    r"(?:vpn|api|服务器|gpu|3090|5090|5060|5070|a100|tailscale|ssh|显卡|代理|算力|外设|设备|资源|endpoint)",
    re.I,
)
PREFERENCES_ROUTE_RE = re.compile(
    r"(?:ppt|组会|讲义|排版|ai味|汇报|画图|字体|口吻|风格|preference|审查|配色|模板)",
    re.I,
)
DATE_ISO_RE = re.compile(r"(?<!\d)(20\d{2}-\d{2}-\d{2})(?!\d)")
DDL_EXPIRY_RE = re.compile(r"(?:闭卷|考试|DDL|截止|exam|deadline|考完即)", re.I)
DONE_MARKER_RE = re.compile(r"(?:已考完|\[done\]|\[expired\]|^\s*-\s*\[x\])", re.I)
AUTO_SECTION_HEADER = "## 自动更新动态"
_HEADING_RE = re.compile(r"^#{1,6}\s+")


def _parse_iso_date(val: str) -> date | None:
    try:
        return datetime.strptime(val, "%Y-%m-%d").date()
    except ValueError:
        return None


def _today_date(today_str: str | None = None) -> date:
    if today_str:
        parsed = _parse_iso_date(str(today_str).strip())
        if parsed is not None:
            return parsed
    return datetime.now(timezone.utc).date()


def _quarter_for_date(d: date) -> str:
    return f"{d.year}-Q{(d.month - 1) // 3 + 1}"


def _classify_self_target(text: str) -> str:
    if CAREER_ROUTE_RE.search(text):
        return "career"
    if RESOURCES_ROUTE_RE.search(text):
        return "resources"
    if PREFERENCES_ROUTE_RE.search(text):
        return "preferences"
    return "now"


def _append_timeline_entries(brain_dir: Path, entries: list[str], *, today: date) -> Path | None:
    clean_entries = [e.strip() for e in entries if e and e.strip()]
    if not clean_entries:
        return None
    tl_dir = harvest_collector.mkdir_private(Path(brain_dir) / "self" / "timeline")
    tl_path = tl_dir / f"{_quarter_for_date(today)}.md"
    existing = tl_path.read_text(encoding="utf-8", errors="replace") if tl_path.is_file() else f"# Timeline {_quarter_for_date(today)}\n\n"
    existing_lines = existing.splitlines()
    added: list[str] = []
    for item in clean_entries:
        norm = item if item.startswith("- ") else f"- {item}"
        if norm not in existing_lines and norm not in added:
            added.append(norm)
    if not added:
        return tl_path
    body = existing.rstrip() + "\n" + "\n".join(added) + "\n"
    harvest_collector.write_private_text(tl_path, body)
    return tl_path


HEALTH_SUMMARY_START = "<!-- health-summary:start -->"
HEALTH_SUMMARY_END = "<!-- health-summary:end -->"


def update_health_summary_in_now(brain_dir: Path, date_str: str, summary_line: str) -> dict:
    """Idempotently refresh a single 1-line Apple Health summary inside `brain/self/now.md`."""
    bdir = harvest_collector.mkdir_private(Path(brain_dir))
    ensure_self_scaffold(bdir)
    now_path = bdir / "self" / "now.md"
    clean_sum = " ".join(harvest_collector.sanitize_private_text(summary_line).split()).strip()[:200]
    clean_date = str(date_str or "").strip()
    if not clean_sum:
        return {"ok": False, "updated": False, "reason": "empty_summary"}

    block = f"{HEALTH_SUMMARY_START}\n- 近期健康/精力摘要（`{clean_date}`）：{clean_sum}\n{HEALTH_SUMMARY_END}"
    import hub_config  # noqa: E402
    with hub_config.file_lock(bdir / ".self.lock", blocking=True):
        raw = now_path.read_text(encoding="utf-8", errors="replace") if now_path.is_file() else "# Now\n"
        pattern = re.compile(
            re.escape(HEALTH_SUMMARY_START) + r".*?" + re.escape(HEALTH_SUMMARY_END),
            re.S,
        )
        if pattern.search(raw):
            new_raw = pattern.sub(lambda _m: block, raw, count=1)
        else:
            lines = raw.splitlines()
            insert_at = 1 if lines and lines[0].startswith("#") else 0
            new_lines = lines[:insert_at] + ["", block, ""] + lines[insert_at:]
            new_raw = "\n".join(new_lines)
        new_raw = new_raw.rstrip() + "\n"
        if new_raw == raw:
            return {"ok": True, "updated": False, "file": "self/now.md"}
        harvest_collector.write_private_text(now_path, new_raw)
    return {"ok": True, "updated": True, "file": "self/now.md", "summary": clean_sum}


def _invoke_coach_model(recommended_model: str, prompt: str) -> str:
    """Invoke Codex (daily) or Gemini with Codex fallback (weekly/quarterly) for Mirror Coach."""
    import os
    import shutil
    import subprocess
    import hub_config  # noqa: E402

    def _build_cmd(bin_path: str, extra_args: list[str]) -> list[str]:
        if os.name == "nt" and Path(bin_path).suffix.lower() not in {".exe", ".cmd", ".bat", ".com"}:
            return [sys.executable, bin_path, *extra_args]
        return [bin_path, *extra_args]

    def _run_agy() -> str:
        import channel_failover  # noqa: E402

        res = channel_failover.invoke_gemini_with_failover(prompt, root=hub_config.ROOT, timeout=120)
        return str(res.get("output") or "").strip() if res.get("ok") else ""

    def _run_codex() -> str:
        bin_path = shutil.which("codex-worker")
        if not bin_path:
            cands = [
                Path.home() / ".local" / "bin" / ("codex-worker.cmd" if os.name == "nt" else "codex-worker"),
                Path.home() / ".local" / "bin" / "codex-worker",
                hub_config.ROOT / "bin" / "collab" / "codex-worker",
            ]
            bin_path = next((str(p) for p in cands if p.is_file()), "")
        if not bin_path:
            return ""
        try:
            proc = subprocess.run(
                _build_cmd(bin_path, ["--mode", "review"]),
                input=prompt,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=150, check=False, **hub_config.subprocess_kwargs(),
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return (proc.stdout or "").strip() if proc.returncode == 0 else ""

    if recommended_model == "gemini":
        out = _run_agy() or _run_codex()
    else:
        out = _run_codex() or _run_agy()
    return harvest_collector.sanitize_private_text(out).strip()[:2400]


def run_mirror_coach(
    brain_dir: Path,
    harvest_dir: Path,
    state_dir: Path,
    *,
    cadence: str = "daily",
    max_items: int = 6,
    executor=None,
) -> dict:
    """Execute Section 3.4 Mirror Coach (0 anchors -> zero-LLM skip; real anchors -> Codex/Gemini -> state file)."""
    bdir = Path(brain_dir)
    hdir = Path(harvest_dir)
    sdir = harvest_collector.mkdir_private(Path(state_dir))
    anchors = harvest_collector.extract_high_friction_anchors(hdir, max_items=max_items)
    brief = build_mirror_coach_brief(bdir, anchors, cadence=cadence)
    out_path = sdir / f"latest_mirror_coach_{brief['cadence']}.md"

    if brief.get("skip"):
        output_md = str(brief.get("output_md") or "今日无特别建议。")
        harvest_collector.write_private_text(out_path, output_md + "\n")
        return {
            "ok": True,
            "cadence": brief["cadence"],
            "skipped_llm": True,
            "anchor_count": 0,
            "model": brief["recommended_model"],
            "output_path": str(out_path),
            "output_md": output_md,
        }

    exec_fn = executor or _invoke_coach_model
    raw_out = str(exec_fn(brief["recommended_model"], brief["prompt"]) or "").strip()
    clean_out = harvest_collector.sanitize_private_text(raw_out).strip()[:2400]
    if not clean_out:
        clean_out = "今日无特别建议。" if brief["cadence"] == "daily" else "本周期无显著高摩擦锚点，保持当前节奏即可。"
    harvest_collector.write_private_text(out_path, clean_out + "\n")
    return {
        "ok": True,
        "cadence": brief["cadence"],
        "skipped_llm": False,
        "anchor_count": len(anchors),
        "model": brief["recommended_model"],
        "output_path": str(out_path),
        "output_md": clean_out,
    }


def _split_auto_section(text: str) -> tuple[str, list[str], str]:
    lines = text.splitlines()
    idx = None
    for i, ln in enumerate(lines):
        if ln.strip() == AUTO_SECTION_HEADER:
            idx = i
            break
    if idx is None:
        return text.rstrip(), [], ""
    prefix = "\n".join(lines[:idx]).rstrip()
    bullets: list[str] = []
    suffix_start = len(lines)
    for j in range(idx + 1, len(lines)):
        s = lines[j].strip()
        if _HEADING_RE.match(s):
            suffix_start = j
            break
        if s.startswith("- "):
            bullets.append(s)
    suffix = "\n".join(lines[suffix_start:]).rstrip() if suffix_start < len(lines) else ""
    return prefix, bullets, suffix


def _join_auto_section(prefix: str, bullets: list[str], suffix: str = "") -> str:
    parts: list[str] = []
    if prefix.rstrip():
        parts.append(prefix.rstrip())
    if bullets:
        parts.append(f"{AUTO_SECTION_HEADER}\n" + "\n".join(bullets))
    if suffix.strip():
        parts.append(suffix.rstrip())
    return "\n\n".join(parts).rstrip() + "\n"


def update_self_note(
    brain_dir: Path,
    text: str,
    *,
    target: str = "auto",
    today_str: str | None = None,
    source: str = "live",
    max_auto_bullets: int = 8,
) -> dict:
    """Real-time or nightly append/update of one personal fact into `brain/self/` or `brain/preferences/`."""
    bdir = harvest_collector.mkdir_private(Path(brain_dir))
    ensure_self_scaffold(bdir)
    today = _today_date(today_str)
    dstr = today.isoformat()
    clean_text = " ".join(harvest_collector.sanitize_private_text(str(text or "")).split()).strip()[:260]
    if not clean_text:
        return {"ok": False, "reason": "empty_text", "updated": False}
    if BUG_TRACEBACK_RE.search(clean_text):
        return {"ok": False, "reason": "bug_traceback_routed_to_code_not_memory", "updated": False}

    norm_target = str(target or "auto").strip().lower()
    if norm_target == "auto":
        norm_target = _classify_self_target(clean_text)
    target_map = {
        "now": bdir / "self" / "now.md",
        "career": bdir / "self" / "career.md",
        "resources": bdir / "self" / "resources.md",
        "identity": bdir / "self" / "identity.md",
        "preferences": bdir / "preferences" / "communication-and-craft.md",
    }
    if norm_target not in target_map:
        raise ValueError(f"unsupported self note target: {norm_target}")

    fp = target_map[norm_target]
    if not fp.is_file():
        headers = {
            "career": "# Career · 实习与职业规划\n",
            "resources": "# Resources · 设备、算力与接入清单\n",
            "preferences": "# Communication & Craft · 表达与偏好\n",
        }
        harvest_collector.write_private_text(fp, headers.get(norm_target, f"# {norm_target.title()}\n"))

    raw = fp.read_text(encoding="utf-8", errors="replace")
    prefix, bullets, suffix = _split_auto_section(raw)
    # Deduplicate ignoring date prefix so repeated mentions do not bloat the file.
    normalized_existing = {re.sub(r"^-\s*`?20\d{2}-\d{2}-\d{2}`?\s*[:：]?\s*", "", b).strip().lower() for b in bullets}
    if clean_text.lower() in normalized_existing or clean_text.lower() in prefix.lower() or clean_text.lower() in suffix.lower():
        return {"ok": True, "target": norm_target, "file": fp.relative_to(bdir).as_posix(), "updated": False, "reason": "duplicate"}

    entry = f"- `{dstr}` {clean_text}"
    bullets.append(entry)
    rolled: list[str] = []
    if len(bullets) > max(1, int(max_auto_bullets)):
        overflow = len(bullets) - max(1, int(max_auto_bullets))
        rolled = bullets[:overflow]
        bullets = bullets[overflow:]
        _append_timeline_entries(bdir, [f"{r}（{norm_target} 自动滚入归档）" for r in rolled], today=today)

    harvest_collector.write_private_text(fp, _join_auto_section(prefix, bullets, suffix))
    idx = brain_index.rebuild_brain_index(bdir)
    return {
        "ok": True,
        "target": norm_target,
        "source": source,
        "file": fp.relative_to(bdir).as_posix(),
        "updated": True,
        "rolled_to_timeline": len(rolled),
        "index_notes": idx.get("note_count", 0),
    }


def prune_expired_now_items(brain_dir: Path, *, today_str: str | None = None, auto_ttl_days: int = 14) -> dict:
    """Move expired DDL/completed bullets and stale (>14d) auto-updates from `now.md` into `timeline/YYYY-QX.md`."""
    bdir = Path(brain_dir)
    now_path = bdir / "self" / "now.md"
    if not now_path.is_file():
        return {"archived": [], "changed": False}

    today = _today_date(today_str)
    cutoff = today - timedelta(days=max(1, int(auto_ttl_days)))
    raw = now_path.read_text(encoding="utf-8", errors="replace")
    prefix, auto_bullets, suffix = _split_auto_section(raw)

    def _prune_prose_block(block: str) -> tuple[str, list[str]]:
        kept_lines: list[str] = []
        block_archived: list[str] = []
        for ln in block.splitlines():
            stripped = ln.strip()
            if stripped.startswith("- "):
                dates = [d for d in (_parse_iso_date(m) for m in DATE_ISO_RE.findall(stripped)) if d is not None]
                has_expired_ddl = bool(dates and max(dates) < today and DDL_EXPIRY_RE.search(stripped))
                has_done = bool(DONE_MARKER_RE.search(stripped))
                if has_expired_ddl or has_done:
                    block_archived.append(f"`{today.isoformat()}` [已过期/完成归档] {stripped[2:].strip()}")
                    continue
            kept_lines.append(ln)
        return "\n".join(kept_lines), block_archived

    kept_prefix, arch_prefix = _prune_prose_block(prefix)
    kept_suffix, arch_suffix = _prune_prose_block(suffix)
    archived: list[str] = [*arch_prefix, *arch_suffix]

    kept_auto: list[str] = []
    for b in auto_bullets:
        m = DATE_ISO_RE.search(b)
        b_date = _parse_iso_date(m.group(1)) if m else None
        if (b_date is not None and b_date < cutoff) or DONE_MARKER_RE.search(b):
            archived.append(f"{b[2:].strip()}（自动滚入归档）")
            continue
        kept_auto.append(b)

    if not archived:
        return {"archived": [], "changed": False}

    _append_timeline_entries(bdir, archived, today=today)
    harvest_collector.write_private_text(now_path, _join_auto_section(kept_prefix, kept_auto, kept_suffix))
    brain_index.rebuild_brain_index(bdir)
    return {"archived": archived, "changed": True}


def auto_refresh_self_files(
    brain_dir: Path,
    *,
    today_str: str | None = None,
    max_candidates: int = 20,
    auto_ttl_days: int = 14,
) -> dict:
    """Idempotently fold `inbox-candidates/*.md` into `brain/self/*` & `preferences/`, prune expired `now.md` items, and archive processed candidates."""
    bdir = harvest_collector.mkdir_private(Path(brain_dir))
    ensure_self_scaffold(bdir)
    pruned = prune_expired_now_items(bdir, today_str=today_str, auto_ttl_days=auto_ttl_days)

    cand_dir = bdir / "inbox-candidates"
    arch_dir = harvest_collector.mkdir_private(bdir / "archive" / "candidates")
    applied: list[dict] = []
    archived_files: list[str] = []
    updated_files: set[str] = set()
    if pruned.get("changed"):
        updated_files.add("self/now.md")

    if cand_dir.is_dir():
        cand_files = [p for p in sorted(cand_dir.glob("*.md")) if not p.name.startswith(".") and not p.is_symlink()]
        for fp in cand_files[: max(1, int(max_candidates))]:
            try:
                raw = fp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            # Preserve structured domain preference candidates (`# Candidate Preference (...)`) for
            # weekly `memory_funnel` neat-freak distillation instead of draining them nightly.
            if raw.lstrip().startswith("# Candidate Preference ("):
                continue
            snippets: list[str] = []
            for ln in raw.splitlines():
                s = ln.strip()
                if not s or s.startswith("#") or s.startswith("- Date:") or s.startswith("- Domain:") or s.startswith("- Context:"):
                    continue
                if s.startswith("> "):
                    cand_txt = s[2:].strip()
                elif s.startswith("- "):
                    cand_txt = s[2:].strip()
                else:
                    continue
                if cand_txt and cand_txt != "(no user text)":
                    snippets.append(cand_txt)
            for item in snippets[:3]:
                res = update_self_note(bdir, item, target="auto", today_str=today_str, source=f"candidate:{fp.stem}")
                if res.get("updated"):
                    applied.append({"candidate": fp.name, "target": res["target"], "file": res["file"]})
                    updated_files.add(res["file"])
            dst = arch_dir / fp.name
            if dst.exists():
                dst = arch_dir / f"{fp.stem}-{int(time.time())}.md"
            fp.replace(dst)
            archived_files.append(dst.relative_to(bdir).as_posix())

    idx = brain_index.rebuild_brain_index(bdir)
    return {
        "ok": True,
        "pruned_count": len(pruned.get("archived") or []),
        "applied_count": len(applied),
        "updated_files": sorted(updated_files),
        "archived_candidates": archived_files,
        "index_notes": idx.get("note_count", 0),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Living personal profile scaffold, live note update, auto-refresh, 4-way triage & Mirror Coach.")
    ap.add_argument("--brain-dir", required=True, help="Private brain directory")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("init", help="Idempotently scaffold brain/self/{identity.md, now.md, timeline/}")
    p_load = sub.add_parser("load", help="Preview loaded context for friend or engineering mode")
    p_load.add_argument("--mode", default="friend", choices=("friend", "engineering"))
    p_note = sub.add_parser("note", help="Real-time append/update one personal fact into brain/self or preferences")
    p_note.add_argument("--text", required=True, help="Fact or preference to record")
    p_note.add_argument("--target", default="auto", choices=("auto", "now", "career", "resources", "preferences", "identity"))
    p_note.add_argument("--today", default="", help="Optional override date YYYY-MM-DD")
    p_note.add_argument("--sync", action="store_true", help="Commit and push private brain vault via brain_sync")
    p_ref = sub.add_parser("refresh", help="Auto-fold inbox-candidates and prune expired now.md items")
    p_ref.add_argument("--today", default="", help="Optional override date YYYY-MM-DD")
    p_ref.add_argument("--sync", action="store_true", help="Commit and push private brain vault via brain_sync")
    p_tri = sub.add_parser("triage", help="Run 4-way Section 3.0 triage on harvest JSONL buffers")
    p_tri.add_argument("--harvest-dir", required=True, help="Private harvest directory")
    p_tri.add_argument("--state", default="", help="Optional triage state JSON path")
    p_coach = sub.add_parser("coach", help="Extract high-friction anchors and build or execute Mirror Coach brief")
    p_coach.add_argument("--harvest-dir", required=True, help="Private harvest directory")
    p_coach.add_argument("--cadence", default="daily", choices=("daily", "weekly", "quarterly"))
    p_coach.add_argument("--max-items", type=int, default=6)
    p_coach.add_argument("--execute", action="store_true", help="Invoke Codex/Gemini and persist latest_mirror_coach_<cadence>.md")
    p_coach.add_argument("--state-dir", default="", help="State output dir for --execute (default: <brain-dir>/../state)")

    args = ap.parse_args(argv)
    bdir = Path(args.brain_dir).expanduser().resolve()
    if args.cmd == "init":
        res = ensure_self_scaffold(bdir)
    elif args.cmd == "load":
        res = load_self_context(bdir, mode=args.mode)
    elif args.cmd == "note":
        res = update_self_note(bdir, args.text, target=args.target, today_str=(args.today or None), source="cli-note")
        if args.sync and res.get("updated"):
            import brain_sync  # noqa: E402
            import hub_config  # noqa: E402

            scfg = hub_config.brain_sync_config()
            res["brain_sync"] = brain_sync.sync_vault(
                bdir,
                remote=str(scfg.get("remote") or "origin"),
                branch=str(scfg.get("branch") or "main"),
                push=True,
            )
    elif args.cmd == "refresh":
        res = auto_refresh_self_files(bdir, today_str=(args.today or None))
        if args.sync:
            import brain_sync  # noqa: E402
            import hub_config  # noqa: E402

            scfg = hub_config.brain_sync_config()
            res["brain_sync"] = brain_sync.sync_vault(
                bdir,
                remote=str(scfg.get("remote") or "origin"),
                branch=str(scfg.get("branch") or "main"),
                push=True,
            )
    elif args.cmd == "triage":
        spath = Path(args.state).expanduser().resolve() if args.state else (bdir / ".triage_state.json")
        res = run_harvest_triage(Path(args.harvest_dir).expanduser().resolve(), bdir, state_path=spath)
    else:
        hdir = Path(args.harvest_dir).expanduser().resolve()
        if args.execute:
            sdir = Path(args.state_dir).expanduser().resolve() if args.state_dir else (bdir.parent / "state")
            res = run_mirror_coach(bdir, hdir, sdir, cadence=args.cadence, max_items=args.max_items)
        else:
            anchors = harvest_collector.extract_high_friction_anchors(hdir, max_items=args.max_items)
            res = build_mirror_coach_brief(bdir, anchors, cadence=args.cadence)
    try:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    except UnicodeEncodeError:
        print(json.dumps(res, ensure_ascii=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
