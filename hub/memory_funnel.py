#!/usr/bin/env python3
"""Two-stage `neat-freak` personal memory funnel for non-coding daily/academic deliverables.

Stage 1 (Nightly, DeepSeek / deterministic, zero-conflict single-file append):
  - `record_portfolio_artifact`: writes a <10-line text-only index card under
    `<root>/brain/portfolio/YYYY-MM-DD-<host>-<slug>-<hash>.md` (never stores binaries).
  - `capture_correction_candidate`: stores verbatim owner correction snippets under
    `<root>/brain/inbox-candidates/YYYY-MM-DD-<host>-<slug>-<hash>.md` (never directly
    overwrites `SKILL.md` or `profile.md`).

Stage 2 (Weekly / batch, Codex or Gemini under `neat-freak` editor discipline):
  - `collect_pending_candidates` + `build_neat_distill_batch` prepares a compact batch
    payload with `state_digest` for owner one-click confirmation before updating skills/preferences.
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

_SELF_DIR = Path(__file__).resolve().parent
for _cand in (_SELF_DIR, _SELF_DIR.parent / "memory"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

import brain_index  # noqa: E402
import hub_config  # noqa: E402

ROOT = hub_config.ROOT
SLUG_RE = re.compile(r"[^a-z0-9]+")
TOKEN_RE = re.compile(r"[a-z0-9_./-]{3,}|[\u4e00-\u9fff]{2,}", re.I)


def _extract_tokens(text: str) -> set[str]:
    out: set[str] = set()
    for tok in TOKEN_RE.findall(str(text or "").lower()):
        out.add(tok)
        if re.fullmatch(r"[\u4e00-\u9fff]{3,}", tok):
            for i in range(len(tok) - 1):
                out.add(tok[i : i + 2])
    return out


def _slug(text: str, fallback: str = "note") -> str:
    s = SLUG_RE.sub("-", str(text or "").lower()).strip("-")
    return (s[:36].strip("-") or fallback)


def _node_tag(host_tag: str = "") -> str:
    raw = host_tag or os.environ.get("AUTOLOOP_NODE_TAG") or hub_config.brain_sync_config().get("node_tag") or "hub"
    return _slug(str(raw), fallback="hub")[:12]


def record_portfolio_artifact(
    root: Path,
    title: str,
    *,
    domain: str = "general",
    artifact_ref: str = "",
    summary_lines: list[str] | None = None,
    host_tag: str = "",
) -> dict:
    """Write a <10-line text-only portfolio index card (never stores binary files or secrets)."""
    root = Path(root)
    brain_dir = root / "brain"
    port_dir = brain_dir / "portfolio"
    port_dir.mkdir(parents=True, exist_ok=True)

    clean_title = " ".join(brain_index.sanitize_brain_text(title).split())[:90]
    clean_domain = _slug(domain, fallback="general")
    clean_ref = brain_index.sanitize_brain_text(artifact_ref).strip()[:180]
    bullets = [
        " ".join(brain_index.sanitize_brain_text(ln).split())[:140]
        for ln in (summary_lines or [])[:3]
        if str(ln).strip()
    ]
    date_str = time.strftime("%Y-%m-%d", time.gmtime())
    h = hashlib.sha256(f"{date_str}|{clean_domain}|{clean_title}|{clean_ref}".encode("utf-8")).hexdigest()[:6]
    fname = f"{date_str}-{_node_tag(host_tag)}-{_slug(clean_title, fallback=clean_domain)}-{h}.md"
    note_path = port_dir / fname

    lines = [
        f"# {clean_title}",
        f"- Domain: `{clean_domain}` | Date: `{date_str}`",
    ]
    if clean_ref:
        lines.append(f"- Artifact: `{clean_ref}`")
    for b in bullets:
        lines.append(f"- {b}")
    note_path.write_text("\n".join(lines[:9]) + "\n", encoding="utf-8")
    idx = brain_index.rebuild_brain_index(brain_dir)
    return {"path": str(note_path), "stem": f"portfolio/{note_path.stem}", "lines": len(lines[:9]), "index": idx}


def capture_correction_candidate(
    root: Path,
    domain: str,
    verbatim_feedback: str,
    *,
    source_context: str = "",
    host_tag: str = "",
) -> dict:
    """Capture one verbatim owner correction into `brain/inbox-candidates/` for weekly `neat-freak` editing."""
    root = Path(root)
    brain_dir = root / "brain"
    cand_dir = brain_dir / "inbox-candidates"
    cand_dir.mkdir(parents=True, exist_ok=True)

    clean_domain = _slug(domain, fallback="general")
    clean_quote = brain_index.sanitize_brain_text(verbatim_feedback).strip()[:600]
    clean_ctx = " ".join(brain_index.sanitize_brain_text(source_context).split())[:200]
    if not clean_quote:
        raise ValueError("verbatim_feedback must be non-empty")

    date_str = time.strftime("%Y-%m-%d", time.gmtime())
    h = hashlib.sha256(f"{clean_domain}|{clean_quote}".encode("utf-8")).hexdigest()[:6]
    fname = f"{date_str}-{_node_tag(host_tag)}-{clean_domain}-{h}.md"
    cand_path = cand_dir / fname
    lines = [
        f"# Candidate Preference ({clean_domain})",
        f"- Domain: `{clean_domain}` | Date: `{date_str}`",
        f"- Context: {clean_ctx or 'interactive session'}",
        "",
        "## Owner Verbatim Correction",
        f"> {clean_quote.replace(chr(10), ' ')}",
    ]
    cand_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    idx = brain_index.rebuild_brain_index(brain_dir)
    return {"path": str(cand_path), "domain": clean_domain, "digest": h, "index": idx}


def load_domain_context(brain_dir: Path, domain: str, query_text: str = "", *, limit: int = 3) -> dict:
    """Load per-domain preference card + top matching portfolio index cards for non-coding `routine` tasks."""
    brain_dir = Path(brain_dir)
    clean_domain = _slug(domain, fallback="general")
    pref_path = brain_dir / "preferences" / f"{clean_domain}.md"
    preference_md = ""
    if pref_path.is_file() and not pref_path.is_symlink():
        preference_md = brain_index.sanitize_brain_text(pref_path.read_text(encoding="utf-8", errors="replace"))[:2000]

    portfolio_hits: list[dict] = []
    port_dir = brain_dir / "portfolio"
    if port_dir.is_dir():
        q_tokens = _extract_tokens(query_text)
        scored: list[tuple[int, str, dict]] = []
        for md in sorted(port_dir.glob("*.md")):
            if md.name.startswith(".") or md.is_symlink():
                continue
            try:
                raw = md.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            domain_match = f"`{clean_domain}`" in raw.lower()
            overlap = len(q_tokens & _extract_tokens(raw)) if q_tokens else 0
            if not domain_match and overlap == 0:
                continue
            score = (3 if domain_match else 0) + overlap * 2
            scored.append((
                score,
                md.stem,
                {"stem": md.stem, "content": brain_index.sanitize_brain_text(raw).strip()[:450]},
            ))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        portfolio_hits = [item for _, _, item in scored[: max(0, int(limit))]]
    return {"domain": clean_domain, "preference_md": preference_md, "portfolio": portfolio_hits}


def collect_pending_candidates(root: Path) -> list[dict]:
    """List pending verbatim preference candidates waiting for weekly `neat-freak` distillation."""
    cand_dir = Path(root) / "brain" / "inbox-candidates"
    if not cand_dir.is_dir():
        return []
    out: list[dict] = []
    for md in sorted(cand_dir.glob("*.md")):
        if md.name.startswith(".") or md.is_symlink():
            continue
        try:
            raw = md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
        out.append({"file": md.name, "path": str(md), "state_digest": digest, "content": brain_index.sanitize_brain_text(raw)[:800]})
    return out


def build_neat_distill_batch(root: Path, *, min_candidates: int = 1) -> dict:
    """Assemble weekly `neat-freak` distillation payload for Codex/Gemini editing + owner confirmation."""
    cands = collect_pending_candidates(root)
    if len(cands) < max(1, int(min_candidates)):
        return {"ready": False, "count": len(cands), "candidates": cands, "prompt": ""}
    prompt = (
        "你是遵循 neat-freak 原则的个人记忆编辑（编辑，不是记录员）。\n"
        "请审阅以下来自日常汇报/作业/PPT/复习资料对话的原始纠偏摘录：\n"
        "1. 合并重复项，丢弃偶发性一次要求；\n"
        "2. 精准指出每条应归入哪个分场景偏好卡（`brain/preferences/<domain>.md`）或 Skill，绝不塞满常驻 `profile.md`；\n"
        "3. 输出严格 JSON：`{\"proposals\": [{\"domain\": \"...\", \"target\": \"brain/preferences/...\", \"change\": \"...\", \"source_files\": [...]}]}`。\n\n"
        + json.dumps([{"file": c["file"], "content": c["content"]} for c in cands[:15]], ensure_ascii=False)
    )
    batch_digest = hashlib.sha256(json.dumps([c["state_digest"] for c in cands]).encode("utf-8")).hexdigest()[:12]
    return {"ready": True, "count": len(cands), "batch_digest": batch_digest, "candidates": cands, "prompt": prompt}


def archive_processed_candidates(root: Path, filenames: list[str]) -> int:
    """Move confirmed/dismissed candidate files out of `inbox-candidates/` into `archive/candidates/`."""
    brain_dir = Path(root) / "brain"
    cand_dir = brain_dir / "inbox-candidates"
    arch_dir = brain_dir / "archive" / "candidates"
    moved = 0
    for fn in filenames:
        safe_name = Path(str(fn)).name
        src = cand_dir / safe_name
        if src.is_file() and not src.is_symlink():
            arch_dir.mkdir(parents=True, exist_ok=True)
            src.replace(arch_dir / safe_name)
            moved += 1
    if moved:
        brain_index.rebuild_brain_index(brain_dir)
    return moved


def run_weekly_neat_freak_funnel(
    root: Path,
    *,
    min_candidates: int = 1,
    executor=None,
) -> dict:
    """Execute Stage-2 weekly `neat-freak` editing over BOTH memory candidates AND Skill evolution signals."""
    import harvest_collector  # noqa: E402
    import self_profile  # noqa: E402
    import skill_registry  # noqa: E402

    root = Path(root)
    batch = build_neat_distill_batch(root, min_candidates=min_candidates)
    skill_batch = skill_registry.build_skill_evolution_batch(root, min_signals=min_candidates)
    if not batch.get("ready") and not skill_batch.get("ready"):
        return {"ok": True, "status": "noop", "count": int(batch.get("count") or 0), "skill_signals": int(skill_batch.get("signal_count") or 0)}

    combined_prompts: list[str] = []
    if batch.get("ready"):
        combined_prompts.append(batch["prompt"])
    if skill_batch.get("ready"):
        combined_prompts.append(skill_batch["prompt"])
    full_prompt = "\n\n---\n\n".join(combined_prompts)

    if executor is not None:
        raw_out = str(executor(full_prompt) or "").strip()
    else:
        raw_out = self_profile._invoke_coach_model("gemini", full_prompt)
    clean_out = harvest_collector.sanitize_private_text(raw_out).strip()[:3200]
    digest = hashlib.sha256(
        f"{batch.get('batch_digest', '')}|{skill_batch.get('batch_digest', '')}".encode("utf-8")
    ).hexdigest()[:12]
    if not clean_out:
        return {"ok": False, "status": "empty_model_output", "count": batch["count"], "skill_signals": skill_batch["signal_count"], "batch_digest": digest}

    prop_path = root / "state" / "latest_memory_funnel_proposal.md"
    header = (
        f"# Weekly Neat-Freak Memory & Skill Evolution Proposal (`{digest}`)\n"
        f"- Memory Candidates: `{batch['count']}` | Skill Evolution Signals: `{skill_batch['signal_count']}` | Oversized Skills: `{skill_batch['oversized_count']}`\n\n"
    )
    harvest_collector.write_private_text(prop_path, header + clean_out + "\n")
    return {
        "ok": True,
        "status": "proposed",
        "count": batch["count"],
        "skill_signals": skill_batch["signal_count"],
        "oversized_skills": skill_batch["oversized_count"],
        "batch_digest": digest,
        "proposal_path": str(prop_path),
        "proposal_md": clean_out,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Two-stage personal memory funnel (portfolio index + correction candidates).")
    ap.add_argument("--root", default=str(ROOT))
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_port = sub.add_parser("portfolio", help="Record a <10-line text-only deliverable index card")
    p_port.add_argument("title")
    p_port.add_argument("--domain", default="general")
    p_port.add_argument("--ref", default="")
    p_port.add_argument("--summary", action="append", default=[])

    p_cand = sub.add_parser("candidate", help="Capture a verbatim owner correction candidate")
    p_cand.add_argument("domain")
    p_cand.add_argument("feedback")
    p_cand.add_argument("--context", default="")

    p_batch = sub.add_parser("distill-batch", help="Build weekly neat-freak distillation batch JSON")
    p_batch.add_argument("--min", type=int, default=1, dest="min_cands")

    p_weekly = sub.add_parser("run-weekly", help="Execute Stage-2 weekly neat-freak synthesis via Gemini/Codex")
    p_weekly.add_argument("--min", type=int, default=1, dest="min_cands")

    args = ap.parse_args(argv)
    target_root = Path(args.root).expanduser().resolve()
    if args.cmd == "portfolio":
        res = record_portfolio_artifact(target_root, args.title, domain=args.domain, artifact_ref=args.ref, summary_lines=args.summary)
    elif args.cmd == "candidate":
        res = capture_correction_candidate(target_root, args.domain, args.feedback, source_context=args.context)
    elif args.cmd == "run-weekly":
        res = run_weekly_neat_freak_funnel(target_root, min_candidates=args.min_cands)
    else:
        res = build_neat_distill_batch(target_root, min_candidates=args.min_cands)
    try:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    except UnicodeEncodeError:
        print(json.dumps(res, ensure_ascii=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
