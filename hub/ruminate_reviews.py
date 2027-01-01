#!/usr/bin/env python3
"""Zero-token offline review-rejection miner (inspired by brainmaxxing/ruminate).

Scans local Autoloop `repairs/**/request.json` and `tasks/tasks.db` history to cluster
recurring review rejections and autofix failures, emitting a sanitized candidate list
for structural enforcement (lint rules, static guards, or unit tests).
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
import urllib.parse

ROOT = Path(os.environ.get("AUTOLOOP_HUB_HOME") or (Path.home() / ".agent-autoloop"))

REDACT_PATTERNS = (
    re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"),
    re.compile(r"\b(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"),
    re.compile(r"(?:/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/|[A-Za-z]:\\Users\\[A-Za-z0-9._-]+\\)"),
    re.compile(r"(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-(?:ant|proj)?-?[A-Za-z0-9_-]{16,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|open\.(?:feishu\.cn|larksuite\.com)/open-apis/bot/v2/hook/[A-Za-z0-9_-]+|cli_[a-f0-9]{16})"),
)
LEADING_INDEX_RE = re.compile(r"^\s*(?:\d+[\.\)]\s*|[-*]\s*)+")
HASH_OR_NUM_RE = re.compile(r"(?:\b[0-9a-f]{7,40}\b|#\d+|:\d+\b|\b\d{4}-\d{2}-\d{2}(?:T[\d:+Z-]+)?\b)", re.I)
NOISE_DETAIL_RE = re.compile(r"^(?:Codex|Opus)\s+正在修复提交\s+[0-9a-f]{7,40}\s+的独立审查意见", re.I)


def extract_history_signal(detail: str) -> str:
    """Extract human-readable failure signal from raw history.detail (plain text or embedded JSON)."""
    raw = str(detail or "").strip()
    if not raw or NOISE_DETAIL_RE.match(raw):
        return ""
    if raw.startswith("{"):
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            return raw
        if isinstance(obj, dict):
            res = obj.get("result") if isinstance(obj.get("result"), dict) else obj
            diag = res.get("diagnosis") if isinstance(res.get("diagnosis"), dict) else {}
            kind = str(diag.get("kind") or "").strip()
            summary = str(diag.get("summary") or res.get("error") or obj.get("error") or "").strip()
            if kind and summary:
                return f"[{kind}] {summary}"
            if summary:
                return summary
            if kind:
                return f"[{kind}]"
    return raw


def sanitize_text(text: str) -> str:
    cleaned = " ".join(str(text or "").split())
    for rx in REDACT_PATTERNS:
        cleaned = rx.sub("<redacted>", cleaned)
    return cleaned.strip()


def normalize_finding_key(text: str) -> str:
    cleaned = sanitize_text(text)
    cleaned = LEADING_INDEX_RE.sub("", cleaned)
    cleaned = HASH_OR_NUM_RE.sub("<n>", cleaned)
    cleaned = re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]+", " ", cleaned).strip().lower()
    return cleaned[:120]


def suggest_guard_action(sample: str) -> str:
    low = sample.lower()
    if any(k in low for k in ("leak", "secret", "ip", "path", "泄露", "路径", "凭据")):
        return "在 scripts/sanitize_check.py 或静态检查脚本补充正则守卫并写明替代写法"
    if any(k in low for k in ("test", "单测", "回归", "guard", "守卫", "check.py")):
        return "补充对应单元测试并在 autofix 守卫卡点覆盖该目录/模式"
    if any(k in low for k in ("sha", "hash", "contract", "合同", "schema", "格式", "json")):
        return "将字段/哈希契约固化为加载期 schema 断言与回归单测"
    if any(k in low for k in ("timeout", "lock", "retry", "并发", "超时", "锁")):
        return "在核心调度层补齐有界超时/锁重试单测，并核验是否属于前提假设错误"
    return "优先升级为结构约束或带替代写法提示的静态 lint / 单元测试，完成后清理对应文字规则"


def _parse_iso_ts(value: str) -> float | None:
    if not value:
        return None
    try:
        dt = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def collect_repair_findings(root: Path, *, cutoff_ts: float) -> tuple[int, list[dict]]:
    repairs_dir = root / "repairs"
    if not repairs_dir.is_dir():
        return 0, []
    scanned = 0
    items: list[dict] = []
    for req_file in sorted(repairs_dir.rglob("request.json")):
        try:
            st = req_file.stat()
            if st.st_mtime < cutoff_ts:
                continue
            data = json.loads(req_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        scanned += 1
        repo = str(data.get("repo") or "unknown")
        pr_num = data.get("number")
        kind = str(data.get("kind") or "review")
        source_id = f"{repo}#{pr_num}" if pr_num else f"{repo}:{kind}"
        for finding in data.get("findings") or []:
            if isinstance(finding, dict):
                raw = str(finding.get("title") or finding.get("text") or "").strip()
            else:
                raw = str(finding or "").strip()
            if raw:
                items.append({"repo": repo, "source": source_id, "kind": kind, "raw": raw})
    return scanned, items


def collect_db_failures(root: Path, *, cutoff_ts: float) -> tuple[int, list[dict]]:
    db_path = root / "tasks" / "tasks.db"
    if not db_path.is_file():
        return 0, []
    items: list[dict] = []
    scanned = 0
    uri = f"file:{urllib.parse.quote(str(db_path.resolve()))}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        repo_expr = "t.repo" if "repo" in cols else "'default'"
        rows = conn.execute(
            f"SELECT h.task, h.at, h.state, h.detail, {repo_expr} AS repo "
            "FROM history h LEFT JOIN tasks t ON t.id = h.task "
            "WHERE h.state IN ('blocked', 'failed') OR h.detail LIKE '%审查%' OR h.detail LIKE '%失败%'"
        ).fetchall()
        for row in rows:
            ts = _parse_iso_ts(str(row["at"] or ""))
            if ts is not None and ts < cutoff_ts:
                continue
            detail = extract_history_signal(str(row["detail"] or ""))
            if not detail:
                continue
            scanned += 1
            items.append({
                "repo": str(row["repo"] or "default"),
                "source": f"task:{row['task']}",
                "kind": str(row["state"] or "history"),
                "raw": detail,
            })
    except sqlite3.Error:
        return 0, []
    finally:
        conn.close()
    return scanned, items


def ruminate(root: Path, *, days: int = 30, min_count: int = 2, now: float | None = None) -> dict:
    now_ts = time.time() if now is None else float(now)
    cutoff_ts = now_ts - max(1, int(days)) * 86400.0
    scanned_repairs, repair_items = collect_repair_findings(root, cutoff_ts=cutoff_ts)
    scanned_history, db_items = collect_db_failures(root, cutoff_ts=cutoff_ts)
    all_items = repair_items + db_items

    buckets: dict[str, dict] = {}
    for entry in all_items:
        fp = normalize_finding_key(entry["raw"])
        if len(fp) < 4:
            continue
        sample = sanitize_text(entry["raw"])[:180]
        b = buckets.get(fp)
        if b is None:
            b = {
                "fingerprint": fp,
                "sample": sample,
                "count": 0,
                "repos": set(),
                "sources": set(),
                "kinds": set(),
            }
            buckets[fp] = b
        b["count"] += 1
        b["repos"].add(entry["repo"])
        b["sources"].add(entry["source"])
        b["kinds"].add(entry["kind"])

    candidates = []
    for b in buckets.values():
        if b["count"] >= max(1, int(min_count)):
            candidates.append({
                "fingerprint": b["fingerprint"],
                "sample": b["sample"],
                "count": b["count"],
                "unique_sources": len(b["sources"]),
                "repos": sorted(b["repos"]),
                "sources": sorted(b["sources"])[:6],
                "kinds": sorted(b["kinds"]),
                "suggested_action": suggest_guard_action(b["sample"]),
            })
    candidates.sort(key=lambda item: (-item["count"], -item["unique_sources"], item["fingerprint"]))
    return {
        "days": int(days),
        "min_count": int(min_count),
        "scanned_repairs": scanned_repairs,
        "scanned_history": scanned_history,
        "total_findings": len(all_items),
        "candidates": candidates,
    }


def format_markdown(report: dict) -> str:
    lines = [
        f"# Autoloop 审查退回反刍报告（近 {report['days']} 天，阈值 >= {report['min_count']} 次）",
        "",
        f"- 扫描修复记录：`{report['scanned_repairs']}` 份；任务历史：`{report['scanned_history']}` 条；总计样本：`{report['total_findings']}` 条",
        f"- 命中候选模式：`{len(report['candidates'])}` 项",
        "",
    ]
    if not report["candidates"]:
        lines.append("当前窗口内未发现达到阈值的高频重复退回模式。")
        return "\n".join(lines) + "\n"
    for idx, cand in enumerate(report["candidates"], 1):
        repos = ", ".join(cand["repos"])
        sources = ", ".join(cand["sources"])
        lines.append(f"## {idx}. 出现 {cand['count']} 次（跨 {cand['unique_sources']} 个来源）")
        lines.append(f"- 代表条目：{cand['sample']}")
        lines.append(f"- 涉及仓库：`{repos}`（来源：`{sources}`）")
        lines.append(f"- 建议固化动作：{cand['suggested_action']}")
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Mine recurring Autoloop review rejections into lint/test candidates.")
    ap.add_argument("--root", default=str(ROOT), help="Autoloop hub root directory")
    ap.add_argument("--days", type=int, default=30, help="Lookback window in days (default: 30)")
    ap.add_argument("--min-count", type=int, default=2, help="Minimum recurrence count to report (default: 2)")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON instead of Markdown")
    ap.add_argument("--output", default=None, help="Optional output file path")
    args = ap.parse_args(argv)

    report = ruminate(Path(args.root), days=args.days, min_count=args.min_count)
    rendered = json.dumps(report, ensure_ascii=False, indent=2) + "\n" if args.as_json else format_markdown(report)
    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
