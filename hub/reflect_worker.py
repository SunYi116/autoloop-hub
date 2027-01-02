#!/usr/bin/env python3
"""Post-merge & post-task automatic reflection worker (inspired by poteto/brainmaxxing reflect).

Captures lessons from tasks/PRs that experienced review rejections or repair turns into
concise (<50 lines) single-topic markdown notes under `<root>/brain/lessons/`, routes
enforceable items into `<root>/brain/lint-backlog.md`, and rebuilds `brain/index.md`
mechanically at zero token cost.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

_SELF_DIR = Path(__file__).resolve().parent
for _cand in (_SELF_DIR, _SELF_DIR.parent / "memory"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

import brain_index  # noqa: E402
import hub_config  # noqa: E402

ROOT = hub_config.ROOT
SLUG_RE = re.compile(r"[^a-z0-9]+")
UNCHECKED_LINT_RE = re.compile(r"^\s*-\s*\[\s\]\s+(.+?)\s*$")
PROMOTED_MARK_RE = re.compile(r"<!--\s*promoted:([A-Za-z0-9_-]+)\s*-->")
BACKLOG_REPO_RE = re.compile(r"\(([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)@[A-Za-z0-9_-]{4,80}\)")
WIKILINK_RE = re.compile(r"\[\[([^\]]+)\]\]")


def _slugify(text: str, fallback: str = "lesson") -> str:
    s = SLUG_RE.sub("-", str(text or "").lower()).strip("-")
    return (s[:48].strip("-") or fallback)


def _load_state(path: Path) -> dict:
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {"reflected": {}}


def _save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def _is_structural_candidate(findings: list[str], changed_files: list[str]) -> bool:
    blob = " ".join(findings).lower()
    if any(k in blob for k in ("test", "lint", "leak", "path", "schema", "sha", "contract", "单测", "守卫", "泄露", "路径", "合同")):
        return True
    return any(f.startswith(("tests/", "scripts/", "hub/test_")) for f in changed_files)


def reflect_merged_commit(
    root: Path,
    repo: str,
    sha: str,
    *,
    commit_subject: str = "",
    changed_files: list[str] | None = None,
    repair_turns: int = 0,
    findings: list[str] | None = None,
    force: bool = False,
) -> dict:
    """Idempotently capture a concise post-merge lesson note when a merge had friction or findings."""
    root = Path(root)
    state_path = root / "state" / "reflect_state.json"
    state = _load_state(state_path)
    ref_token = sha[:12] if re.fullmatch(r"[0-9a-fA-F]{12,40}", str(sha or "")) else str(sha or "")[:48]
    key = f"{repo}@{ref_token}"
    clean_findings = [" ".join(brain_index.sanitize_brain_text(f).split()) for f in (findings or []) if str(f).strip()]
    clean_files = []
    for f in (changed_files or []):
        raw_f = str(f).strip()
        if not raw_f:
            continue
        san_f = brain_index.sanitize_brain_text(raw_f).replace("\\", "/")
        while san_f.startswith("./"):
            san_f = san_f[2:]
        clean_files.append(san_f)
    clean_subject = " ".join(brain_index.sanitize_brain_text(commit_subject or f"merge {sha[:12]}").split())

    prev = state.get("reflected", {}).get(key)
    if not force and isinstance(prev, dict) and prev.get("note"):
        return {"status": "skipped_duplicate", "key": key}

    # Durability & noise filter: skip clean merges without poisoning reflect_state against later friction lookup.
    if not force and repair_turns <= 0 and not clean_findings:
        return {"status": "skipped_clean_merge", "key": key}

    brain_dir = root / "brain"
    lessons_dir = brain_dir / "lessons"
    lessons_dir.mkdir(parents=True, exist_ok=True)
    date_str = time.strftime("%Y-%m-%d", time.gmtime())
    short_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()[:6]
    host_tag = _slugify(os.environ.get("AUTOLOOP_NODE_TAG") or "hub", fallback="hub")[:12]
    slug = _slugify(clean_subject, fallback="merge-lesson")
    note_path = lessons_dir / f"{date_str}-{host_tag}-{slug}-{short_hash}.md"

    structural = _is_structural_candidate(clean_findings, clean_files)
    path_prefixes: list[str] = []
    for cf in clean_files:
        prefix = cf.split("/", 1)[0] + "/" if "/" in cf else cf
        if prefix not in path_prefixes:
            path_prefixes.append(prefix)
    lines = [
        f"# {clean_subject[:80]}",
        "",
        f"- Repo: `{repo}` (`{sha[:12]}`)",
        f"- Paths: {', '.join(f'`{p}`' for p in path_prefixes[:6]) if path_prefixes else 'none'}",
        "- Guard PR: `none`",
        f"- Repair turns: `{int(repair_turns)}`",
        f"- Structural enforcement candidate: `{'yes' if structural else 'review'}`",
    ]
    if clean_files:
        lines.append(f"- Files: {', '.join(f'`{f}`' for f in clean_files[:8])}")
    if clean_findings:
        lines.append("")
        lines.append("## Findings / Friction")
        for item in clean_findings[:6]:
            lines.append(f"- {item[:180]}")
    lines.append("")
    lines.append("## Next Structural Action")
    if structural:
        lines.append("- Encode the root cause as a static guard or regression test with a clear replacement hint, then delete redundant prose rules.")
    else:
        lines.append("- Verify whether this recurs across >= 2 tasks before promoting into a lint rule or skill update.")

    tmp_note = note_path.with_name(f".{note_path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp_note.write_text("\n".join(lines[:48]) + "\n", encoding="utf-8")
    if os.name != "nt":
        try:
            os.chmod(tmp_note, 0o600)
        except OSError:
            pass
    tmp_note.replace(note_path)

    backlog_updated = False
    if structural and clean_findings:
        backlog_path = brain_dir / "lint-backlog.md"
        existing = backlog_path.read_text(encoding="utf-8") if backlog_path.is_file() else "# Lint & Structural Guard Backlog\n\n"
        marker = f"({repo}@{sha[:12]})"
        if marker not in existing:
            entry = f"- [ ] {clean_findings[0][:140]} {marker} -> [[lessons/{note_path.stem}]]\n"
            tmp_b = backlog_path.with_suffix(".md.tmp")
            tmp_b.write_text(existing.rstrip() + "\n" + entry, encoding="utf-8")
            tmp_b.replace(backlog_path)
            backlog_updated = True

    idx_result = brain_index.rebuild_brain_index(brain_dir)
    state.setdefault("reflected", {})[key] = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "note": f"lessons/{note_path.stem}",
        "backlog_updated": backlog_updated,
    }
    _save_state(state_path, state)
    return {
        "status": "written",
        "key": key,
        "note_path": str(note_path),
        "backlog_updated": backlog_updated,
        "index": idx_result,
    }


def reflect_recent_tasks(root: Path, *, limit: int = 20) -> list[dict]:
    """Scan recently finished tasks in tasks.db that had retries/review findings and reflect them."""
    root = Path(root)
    db_path = root / "tasks" / "tasks.db"
    if not db_path.is_file():
        return []
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    results: list[dict] = []
    try:
        rows = conn.execute(
            "SELECT id, repo, title, attempts, result, updated FROM tasks "
            "WHERE state IN ('done', 'review') AND kind != 'routine' ORDER BY updated DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        for row in rows:
            try:
                res = json.loads(row["result"] or "{}")
            except json.JSONDecodeError:
                res = {}
            head = str(res.get("head") or row["id"])
            attempts = int(row["attempts"] or 0)
            recovery = str(res.get("recovery") or "").strip()
            findings = []
            if recovery:
                findings.append(recovery)
            arb = res.get("gemini_arbiter")
            if isinstance(arb, dict) and arb.get("reason"):
                findings.append(f"Arbiter {arb.get('verdict', '')}: {arb.get('reason')}")
            if attempts > 1 or findings:
                out = reflect_merged_commit(
                    root,
                    str(row["repo"] or hub_config.get_default_repo()),
                    head,
                    commit_subject=str(row["title"] or row["id"]),
                    repair_turns=max(0, attempts - 1),
                    findings=findings,
                )
                results.append(out)
    except sqlite3.Error:
        return []
    finally:
        conn.close()
    return results


def _normalize_lint_fingerprint(text: str) -> str:
    cleaned = BACKLOG_REPO_RE.sub("", text)
    cleaned = re.sub(r"->\s*\[\[[^\]]+\]\]", "", cleaned)
    cleaned = re.sub(r"\b\d+\b", "<n>", cleaned.lower())
    cleaned = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", " ", cleaned).strip()
    return " ".join(cleaned.split())[:160]


def find_recurring_lint_candidates(root: Path, *, min_count: int = 2) -> list[dict]:
    """Group unchecked, unpromoted `brain/lint-backlog.md` entries that recur >= `min_count` times."""
    backlog_path = Path(root) / "brain" / "lint-backlog.md"
    if not backlog_path.is_file():
        return []
    default_repo = hub_config.get_default_repo()
    groups: dict[tuple[str, str], dict] = {}
    for line_no, raw in enumerate(backlog_path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
        m = UNCHECKED_LINT_RE.match(raw)
        if not m or PROMOTED_MARK_RE.search(raw):
            continue
        body = m.group(1)
        m_repo = BACKLOG_REPO_RE.search(body)
        repo = m_repo.group(1) if m_repo else default_repo
        norm = _normalize_lint_fingerprint(body)
        if not norm:
            continue
        fp = hashlib.sha256(f"{repo}|{norm}".encode("utf-8")).hexdigest()[:10]
        key = (repo, fp)
        bucket = groups.setdefault(
            key,
            {
                "repo": repo,
                "fingerprint": fp,
                "normalized": norm,
                "count": 0,
                "sample": brain_index.sanitize_brain_text(re.sub(r"\s*->\s*\[\[[^\]]+\]\]", "", body)).strip()[:160],
                "lines": [],
                "lessons": [],
            },
        )
        bucket["count"] += 1
        bucket["lines"].append(line_no)
        for wl in WIKILINK_RE.findall(body):
            if wl not in bucket["lessons"]:
                bucket["lessons"].append(wl)
    recurring = [g for g in groups.values() if g["count"] >= max(2, int(min_count))]
    recurring.sort(key=lambda g: (-g["count"], g["repo"], g["fingerprint"]))
    return recurring


def mark_lint_promoted(backlog_path: Path, line_numbers: list[int], task_id: str) -> int:
    """Idempotently stamp `<!-- promoted:<task_id> -->` on the given 1-indexed backlog lines."""
    backlog_path = Path(backlog_path)
    if not backlog_path.is_file() or not line_numbers:
        return 0
    lines = backlog_path.read_text(encoding="utf-8").splitlines()
    target_set = {int(n) for n in line_numbers}
    stamped = 0
    for idx in range(len(lines)):
        if (idx + 1) in target_set and UNCHECKED_LINT_RE.match(lines[idx]) and not PROMOTED_MARK_RE.search(lines[idx]):
            lines[idx] = f"{lines[idx].rstrip()} <!-- promoted:{task_id} -->"
            stamped += 1
    if stamped:
        tmp = backlog_path.with_suffix(".md.tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        tmp.replace(backlog_path)
    return stamped


def prune_stale_lessons(
    brain_dir: Path,
    *,
    max_age_days: int = 60,
    merged_guard_prs: set[str] | None = None,
    now_ts: float | None = None,
) -> dict:
    """Archive lessons whose guard PR is merged or that exceeded `max_age_days` without hits."""
    brain_dir = Path(brain_dir)
    lessons_dir = brain_dir / "lessons"
    archive_dir = brain_dir / "archive" / "lessons"
    if not lessons_dir.is_dir():
        return {"pruned": [], "kept": 0}
    now_val = time.time() if now_ts is None else float(now_ts)
    merged_set = {str(x).strip().lower() for x in (merged_guard_prs or set()) if str(x).strip()}
    pruned: list[dict] = []
    kept = 0
    for md in sorted(lessons_dir.glob("*.md")):
        if md.name.startswith(".") or md.is_symlink():
            continue
        try:
            raw = md.read_text(encoding="utf-8", errors="replace")
            age_days = (now_val - md.stat().st_mtime) / 86400.0
        except OSError:
            continue
        reason = ""
        if brain_index._guard_pr_resolved(raw):
            reason = "guard_pr_resolved"
        else:
            m_pr = brain_index._GUARD_PR_LINE_RE.search(raw)
            pr_val = m_pr.group(1).strip().lower() if m_pr else ""
            if pr_val and pr_val in merged_set:
                reason = "guard_pr_merged"
            elif max_age_days > 0 and age_days >= max_age_days:
                reason = f"stale_{int(age_days)}d"
        if reason:
            archive_dir.mkdir(parents=True, exist_ok=True)
            md.replace(archive_dir / md.name)
            pruned.append({"file": md.name, "reason": reason})
        else:
            kept += 1
    if pruned:
        brain_index.rebuild_brain_index(brain_dir)
    return {"pruned": pruned, "kept": kept}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Automatically reflect completed tasks/merges into brain vault.")
    ap.add_argument("--root", default=str(ROOT), help="Autoloop hub root directory")
    ap.add_argument("--limit", type=int, default=20, help="Recent completed tasks to inspect")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    args = ap.parse_args(argv)

    outcomes = reflect_recent_tasks(Path(args.root), limit=args.limit)
    written = [o for o in outcomes if o.get("status") == "written"]
    payload = {"inspected": len(outcomes), "written": len(written), "outcomes": outcomes}
    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"[reflect_worker] inspected={len(outcomes)} written={len(written)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
