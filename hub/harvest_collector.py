#!/usr/bin/env python3
"""Zero-token incremental multi-agent & web-export harvester for Autoloop v3.0.

Collects high-signal metadata and owner/assistant conversation turns (stripping bulky tool
outputs and redacting secrets/IPs/local paths) into per-host single-file JSONL buffers under
`<harvest_dir>/YYYY-MM-DD-<host>-<source>.jsonl`, with automatic 14-day retention rotation
and deterministic high-friction anchor extraction for the Mirror Coach.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import zipfile

_SELF_DIR = Path(__file__).resolve().parent
for _cand in (_SELF_DIR, _SELF_DIR.parent / "memory"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

import brain_index  # noqa: E402
import hub_config  # noqa: E402

ROOT = hub_config.ROOT
DEFAULT_RETENTION_DAYS = 14
FRICTION_RE = re.compile(
    r"(?:不对|重写|返工|还是不行|又错了|卡住|报错|traceback|failed|rejected|revert|绕路|跑偏)",
    re.I,
)
SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slug(val: str, fallback: str = "hub") -> str:
    s = SLUG_RE.sub("-", str(val or "").lower()).strip("-")
    return (s[:16].strip("-") or fallback)


def _load_state(path: Path) -> dict:
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("watermarks", {})
                data.setdefault("seen_export_ids", [])
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {"watermarks": {}, "seen_export_ids": []}


def _save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    state["seen_export_ids"] = list(state.get("seen_export_ids") or [])[-5000:]
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _extract_text_field(val) -> str:
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        parts: list[str] = []
        for item in val:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                t = item.get("text") or item.get("content") or ""
                if isinstance(t, str):
                    parts.append(t)
        return "\n".join(parts)
    if isinstance(val, dict):
        t = val.get("text") or val.get("content") or val.get("parts") or ""
        return _extract_text_field(t)
    return ""


def _parse_jsonl_transcript(path: Path, source: str, *, max_turns: int = 12) -> dict | None:
    """Parse AGY / Codex / Claude JSONL session into a compact sanitized summary (drops bulky tool output)."""
    turns: list[dict] = []
    user_turns = 0
    friction_hits = 0
    try:
        raw_lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in raw_lines[:400]:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        # Normalize role across AGY, Codex rollout, and Claude project JSONL schemas
        role = str(
            obj.get("role")
            or (obj.get("message") or {}).get("role")
            or (obj.get("payload") or {}).get("role")
            or obj.get("type")
            or ""
        ).strip().lower()
        if role in ("tool", "tool_result", "function_call", "function_call_output", "system"):
            continue
        if role in ("human", "user", "user_message"):
            norm_role = "user"
        elif role in ("assistant", "model", "agent_message"):
            norm_role = "assistant"
        else:
            continue
        raw_text = (
            _extract_text_field(obj.get("content"))
            or _extract_text_field((obj.get("message") or {}).get("content"))
            or _extract_text_field((obj.get("payload") or {}).get("content"))
            or _extract_text_field(obj.get("text"))
        ).strip()
        if not raw_text:
            continue
        clean_text = brain_index.sanitize_brain_text(" ".join(raw_text.split()))[:360]
        if norm_role == "user":
            user_turns += 1
            if FRICTION_RE.search(clean_text):
                friction_hits += 1
        if len(turns) < max_turns:
            turns.append({"role": norm_role, "text": clean_text})
    if not turns:
        return None
    sid = hashlib.sha256(f"{source}|{path.name}|{path.stat().st_size}".encode("utf-8")).hexdigest()[:12]
    return {
        "session_id": sid,
        "source": source,
        "file_stem": path.stem[:48],
        "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "user_turns": user_turns,
        "friction_hits": friction_hits,
        "turns": turns,
    }


def harvest_local_agents(
    harvest_dir: Path,
    *,
    state_path: Path,
    agy_dir: Path | None = None,
    codex_dir: Path | None = None,
    claude_dir: Path | None = None,
    host_tag: str = "hub",
    max_turns_per_session: int = 12,
) -> dict:
    """Incrementally harvest AGY / Codex / Claude local JSONL logs by file mtime watermark."""
    harvest_dir = Path(harvest_dir)
    harvest_dir.mkdir(parents=True, exist_ok=True)
    state = _load_state(state_path)
    watermarks = state["watermarks"]
    date_str = time.strftime("%Y-%m-%d", time.gmtime())
    host = _slug(host_tag, fallback="hub")

    sources: list[tuple[str, Path | None, str]] = [
        ("agy", agy_dir, "**/transcript.jsonl"),
        ("codex", codex_dir, "**/rollout-*.jsonl"),
        ("claude", claude_dir, "**/*.jsonl"),
    ]
    harvested_counts: dict[str, int] = {}
    written_files: list[str] = []

    for src_name, src_root, pattern in sources:
        if src_root is None or not Path(src_root).is_dir():
            harvested_counts[src_name] = 0
            continue
        last_ts = float(watermarks.get(src_name) or 0.0)
        max_seen_ts = last_ts
        records: list[dict] = []
        for fpath in sorted(Path(src_root).glob(pattern)):
            if not fpath.is_file() or fpath.is_symlink():
                continue
            try:
                mtime = float(fpath.stat().st_mtime)
            except OSError:
                continue
            if mtime <= last_ts:
                continue
            rec = _parse_jsonl_transcript(fpath, src_name, max_turns=max_turns_per_session)
            if rec:
                records.append(rec)
            if mtime > max_seen_ts:
                max_seen_ts = mtime
        if records:
            out_path = harvest_dir / f"{date_str}-{host}-{src_name}.jsonl"
            with out_path.open("a", encoding="utf-8") as fh:
                for rec in records:
                    fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            written_files.append(str(out_path))
        watermarks[src_name] = max_seen_ts
        harvested_counts[src_name] = len(records)

    _save_state(state_path, state)
    return {"counts": harvested_counts, "total": sum(harvested_counts.values()), "files": written_files}


def _parse_chatgpt_mapping(conv: dict, max_turns: int = 12) -> list[dict]:
    mapping = conv.get("mapping")
    if not isinstance(mapping, dict):
        return []
    turns: list[dict] = []
    for node in mapping.values():
        if not isinstance(node, dict):
            continue
        msg = node.get("message")
        if not isinstance(msg, dict):
            continue
        role = str((msg.get("author") or {}).get("role") or "").lower()
        if role not in ("user", "assistant"):
            continue
        txt = _extract_text_field(msg.get("content")).strip()
        if not txt:
            continue
        turns.append({"role": role, "text": brain_index.sanitize_brain_text(" ".join(txt.split()))[:360]})
        if len(turns) >= max_turns:
            break
    return turns


def _extract_web_conversations(payload, max_turns: int = 12) -> list[dict]:
    items = payload if isinstance(payload, list) else ([payload] if isinstance(payload, dict) else [])
    out: list[dict] = []
    for conv in items:
        if not isinstance(conv, dict):
            continue
        cid = str(conv.get("id") or conv.get("uuid") or conv.get("conversation_id") or "").strip()
        title = brain_index.sanitize_brain_text(str(conv.get("title") or conv.get("name") or "web-chat"))[:100]
        turns = _parse_chatgpt_mapping(conv, max_turns=max_turns)
        if not turns:
            raw_msgs = conv.get("messages") or conv.get("chat_messages") or []
            if isinstance(raw_msgs, list):
                for m in raw_msgs:
                    if not isinstance(m, dict):
                        continue
                    role = str(m.get("role") or m.get("sender") or "").lower()
                    norm_role = "user" if role in ("user", "human") else ("assistant" if role in ("assistant", "model") else "")
                    if not norm_role:
                        continue
                    txt = _extract_text_field(m.get("content") or m.get("text")).strip()
                    if txt:
                        turns.append({"role": norm_role, "text": brain_index.sanitize_brain_text(" ".join(txt.split()))[:360]})
                    if len(turns) >= max_turns:
                        break
        if not turns:
            continue
        if not cid:
            cid = hashlib.sha256(f"{title}|{turns[0]['text']}".encode("utf-8")).hexdigest()[:12]
        user_turns = sum(1 for t in turns if t["role"] == "user")
        friction_hits = sum(1 for t in turns if t["role"] == "user" and FRICTION_RE.search(t["text"]))
        out.append({
            "session_id": cid[:48],
            "source": "web-export",
            "title": title,
            "captured_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "user_turns": user_turns,
            "friction_hits": friction_hits,
            "turns": turns,
        })
    return out


def harvest_web_exports(
    exports_dir: Path,
    harvest_dir: Path,
    *,
    state_path: Path,
    host_tag: str = "hub",
) -> dict:
    """Idempotently parse official web LLM export `.json` / `.zip` drops into `harvest/`."""
    exports_dir = Path(exports_dir)
    harvest_dir = Path(harvest_dir)
    if not exports_dir.is_dir():
        return {"imported": 0, "skipped_duplicates": 0, "files": []}
    harvest_dir.mkdir(parents=True, exist_ok=True)
    state = _load_state(state_path)
    seen = set(state.get("seen_export_ids") or [])
    new_records: list[dict] = []
    dup_count = 0

    for fp in sorted(exports_dir.iterdir()):
        if not fp.is_file() or fp.is_symlink():
            continue
        payloads: list = []
        if fp.suffix.lower() == ".json":
            try:
                payloads.append(json.loads(fp.read_text(encoding="utf-8", errors="replace")))
            except (OSError, json.JSONDecodeError):
                continue
        elif fp.suffix.lower() == ".zip":
            try:
                with zipfile.ZipFile(fp, "r") as zf:
                    for member in zf.namelist():
                        if member.endswith("conversations.json") or member.endswith(".json"):
                            info = zf.getinfo(member)
                            if info.file_size > 25 * 1024 * 1024:
                                continue
                            try:
                                payloads.append(json.loads(zf.read(member).decode("utf-8", errors="replace")))
                            except json.JSONDecodeError:
                                continue
            except (OSError, zipfile.BadZipFile):
                continue
        for pl in payloads:
            for rec in _extract_web_conversations(pl):
                if rec["session_id"] in seen:
                    dup_count += 1
                    continue
                seen.add(rec["session_id"])
                state["seen_export_ids"].append(rec["session_id"])
                new_records.append(rec)

    written: list[str] = []
    if new_records:
        date_str = time.strftime("%Y-%m-%d", time.gmtime())
        out_path = harvest_dir / f"{date_str}-{_slug(host_tag)}-webexport.jsonl"
        with out_path.open("a", encoding="utf-8") as fh:
            for rec in new_records:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        written.append(str(out_path))
    _save_state(state_path, state)
    return {"imported": len(new_records), "skipped_duplicates": dup_count, "files": written}


def rotate_harvest(harvest_dir: Path, *, retention_days: int = DEFAULT_RETENTION_DAYS, now_ts: float | None = None) -> list[str]:
    """Delete raw harvest buffers older than `retention_days` (default 14 days)."""
    harvest_dir = Path(harvest_dir)
    if not harvest_dir.is_dir() or retention_days <= 0:
        return []
    now_val = time.time() if now_ts is None else float(now_ts)
    cutoff = now_val - float(retention_days) * 86400.0
    removed: list[str] = []
    for fp in sorted(harvest_dir.rglob("*")):
        if not fp.is_file() or fp.is_symlink() or fp.name.startswith("."):
            continue
        try:
            if fp.stat().st_mtime < cutoff:
                fp.unlink(missing_ok=True)
                removed.append(fp.relative_to(harvest_dir).as_posix())
        except OSError:
            continue
    return removed


def extract_high_friction_anchors(harvest_dir: Path, *, max_items: int = 6) -> list[dict]:
    """Zero-token pre-filter extracting high-friction / multi-round anchors for Mirror Coach diagnosis."""
    harvest_dir = Path(harvest_dir)
    if not harvest_dir.is_dir():
        return []
    anchors: list[dict] = []
    for fp in sorted(harvest_dir.glob("*.jsonl"), reverse=True):
        if fp.is_symlink():
            continue
        try:
            lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for raw in lines:
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            u_turns = int(rec.get("user_turns") or 0)
            f_hits = int(rec.get("friction_hits") or 0)
            if u_turns < 6 and f_hits < 1:
                continue
            user_samples = [t["text"] for t in (rec.get("turns") or []) if isinstance(t, dict) and t.get("role") == "user"]
            anchors.append({
                "session_id": str(rec.get("session_id") or ""),
                "source": str(rec.get("source") or ""),
                "user_turns": u_turns,
                "friction_hits": f_hits,
                "sample_prompts": user_samples[:3],
            })
            if len(anchors) >= max_items:
                return anchors
    return anchors


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Incremental local Agent & web-export harvester with 14-day rotation.")
    ap.add_argument("--harvest-dir", required=True, help="Private harvest output directory (e.g. SyncBox/harvest)")
    ap.add_argument("--exports-dir", default="", help="Optional web LLM export directory (e.g. SyncBox/inbox/exports)")
    ap.add_argument("--state", default="", help="State watermark JSON path")
    ap.add_argument("--agy-dir", default="", help="Optional AGY brain/transcript root")
    ap.add_argument("--codex-dir", default="", help="Optional Codex sessions root")
    ap.add_argument("--claude-dir", default="", help="Optional Claude projects root")
    ap.add_argument("--host-tag", default="hub", help="Short host tag for conflict-free filenames")
    ap.add_argument("--retention-days", type=int, default=DEFAULT_RETENTION_DAYS)
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)

    hdir = Path(args.harvest_dir).expanduser().resolve()
    spath = Path(args.state).expanduser().resolve() if args.state else (ROOT / "state" / "harvest_state.json")
    local_res = harvest_local_agents(
        hdir,
        state_path=spath,
        agy_dir=Path(args.agy_dir).expanduser() if args.agy_dir else None,
        codex_dir=Path(args.codex_dir).expanduser() if args.codex_dir else None,
        claude_dir=Path(args.claude_dir).expanduser() if args.claude_dir else None,
        host_tag=args.host_tag,
    )
    exp_res = (
        harvest_web_exports(Path(args.exports_dir).expanduser(), hdir, state_path=spath, host_tag=args.host_tag)
        if args.exports_dir
        else {"imported": 0, "skipped_duplicates": 0, "files": []}
    )
    rotated = rotate_harvest(hdir, retention_days=args.retention_days)
    payload = {"local": local_res, "exports": exp_res, "rotated_count": len(rotated)}
    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"[harvest_collector] local={local_res['total']} exports={exp_res['imported']} rotated={len(rotated)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
