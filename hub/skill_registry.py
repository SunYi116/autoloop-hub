#!/usr/bin/env python3
"""Decoupled Hub Skill Registry & Living Skill+Memory Evolution Engine (`hub/skill_registry.py`).

Solves two problems simultaneously:
  1. **Zero-bloat cross-AI skill sharing**: discovers both public generic skills
     (`<repo>/skills/`) and private personal skills (`<brain>/skills/`, private overrides
     public, never touches public Git), builds a tiny `<3 KB` `skills-manifest.json`, and
     dynamically injects ONLY Top-K matching skills into `routine_worker`, `feishu_ops_chat`,
     or CLI callers — keeping idle skills at 0 context tokens.
  2. **Living evolution as taste & needs change**: captures verbatim taste upgrades,
     requirement changes, and corrections into `brain/skill-evolution/inbox/`, distills
     unified `neat-freak` evolution proposals (replacing outdated rules & pruning bloat
     rather than appending blindly), and applies owner-confirmed updates atomically into
     private Git-backed `brain/skills/` + syncs to local client directories.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time

_SELF_DIR = Path(__file__).resolve().parent
for _cand in (_SELF_DIR, _SELF_DIR.parent / "memory"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

import brain_index  # noqa: E402
import harvest_collector  # noqa: E402
import hub_config  # noqa: E402

SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
EXPLICIT_SKILL_RE = re.compile(r"(?:^|[\s(（【，。！？；：、]|[^\x00-\x7f])\/([a-z0-9][a-z0-9_-]{1,48})(?=$|[\s.,!?;:）)】，。！？；：、]|[^\x00-\x7f])", re.I)
TOKEN_RE = re.compile(r"[a-z0-9_-]{2,}|[\u4e00-\u9fff]{2,}", re.I)
SAFE_SKILL_EXTS = frozenset({".md", ".txt", ".json", ".yaml", ".yml", ".py", ".sh"})
BLOAT_LINE_THRESHOLD = 220

DOMAIN_SKILL_HINTS: dict[str, tuple[str, ...]] = {
    "academic-ppt": ("academic-ppt", "unslop"),
    "group-meeting": ("group-meeting-report", "unslop"),
    "coursework-doc": ("chinese-academic-doc", "unslop"),
    "exam-study": ("exam-review-materials", "one-page-exam-sheet"),
    "frontend": ("frontend-craft", "verify-feature-map"),
    "paper": ("systems-paper-writing", "unslop"),
}


def _extract_tokens(text: str) -> set[str]:
    out: set[str] = set()
    for tok in TOKEN_RE.findall(str(text or "").lower()):
        out.add(tok)
        if re.fullmatch(r"[\u4e00-\u9fff]{3,}", tok):
            for i in range(len(tok) - 1):
                out.add(tok[i : i + 2])
    return out


def parse_skill_frontmatter(raw: str, fallback_name: str = "") -> dict:
    """Parse YAML-like frontmatter from SKILL.md using stdlib only (handles BOM & multiline blocks)."""
    text = str(raw or "").lstrip("\ufeff")
    meta: dict = {
        "name": fallback_name,
        "description": "",
        "disable_model_invocation": False,
        "tags": [],
        "body": text,
    }
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return meta
    end_idx = None
    for idx in range(1, min(len(lines), 60)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return meta

    fm_lines = lines[1:end_idx]
    body = "\n".join(lines[end_idx + 1 :]).lstrip("\n")
    meta["body"] = body
    i = 0
    while i < len(fm_lines):
        ln = fm_lines[i]
        i += 1
        if ":" not in ln or ln.startswith((" ", "\t")):
            continue
        k, v = ln.split(":", 1)
        key = k.strip().lower().replace("-", "_")
        raw_val = v.strip()
        val = raw_val.strip('"').strip("'")
        if key == "name" and val:
            meta["name"] = val
        elif key == "description":
            if raw_val in (">", "|", ">-", "|-"):
                block: list[str] = []
                while i < len(fm_lines) and (fm_lines[i].startswith((" ", "\t")) or not fm_lines[i].strip()):
                    if fm_lines[i].strip():
                        block.append(fm_lines[i].strip())
                    i += 1
                meta["description"] = " ".join(block)
            elif val:
                meta["description"] = val
        elif key == "disable_model_invocation":
            meta["disable_model_invocation"] = val.lower() in ("true", "1", "yes")
        elif key == "tags":
            if raw_val:
                raw_t = val.strip("[]")
                meta["tags"] = [t.strip().strip('"').strip("'") for t in raw_t.split(",") if t.strip()]
            else:
                items: list[str] = []
                while i < len(fm_lines) and fm_lines[i].lstrip().startswith("- "):
                    items.append(fm_lines[i].lstrip()[2:].strip().strip('"').strip("'"))
                    i += 1
                meta["tags"] = [t for t in items if t]
    return meta


def default_public_skills_dir() -> Path:
    """Resolve public repo skills directory (`<repo>/skills` or `<hub_root>/skills`)."""
    repo_cand = _SELF_DIR.parent / "skills"
    if repo_cand.is_dir():
        return repo_cand
    mirror_cand = hub_config.ROOT / "autoloop-hub-mirror" / "skills"
    if mirror_cand.is_dir():
        return mirror_cand
    return hub_config.ROOT / "skills"


def discover_skills(
    *,
    public_dir: Path | None = None,
    private_dir: Path | None = None,
) -> dict[str, dict]:
    """Discover skills across public and private roots; private overrides public by name."""
    pub = Path(public_dir) if public_dir is not None else default_public_skills_dir()
    priv = Path(private_dir) if private_dir is not None else (hub_config.ROOT / "brain" / "skills")

    catalog: dict[str, dict] = {}
    for scope, base in (("public", pub), ("private", priv)):
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir()):
            if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
                continue
            skill_md = entry / "SKILL.md"
            if not skill_md.is_file() or skill_md.is_symlink():
                continue
            try:
                raw = skill_md.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            meta = parse_skill_frontmatter(raw, fallback_name=entry.name)
            name = str(meta.get("name") or entry.name).strip().lower()
            if not SKILL_NAME_RE.fullmatch(name):
                continue
            line_count = len(raw.splitlines())
            catalog[name] = {
                "name": name,
                "dir_name": entry.name,
                "scope": scope,
                "description": harvest_collector.sanitize_private_text(str(meta.get("description") or ""))[:240],
                "on_demand": bool(meta.get("disable_model_invocation", False)),
                "tags": [
                    harvest_collector.sanitize_private_text(str(t)).strip()[:48]
                    for t in (meta.get("tags") or [])
                    if str(t).strip()
                ][:12],
                "line_count": line_count,
                "sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12],
                "skill_dir": str(entry),
                "skill_md": str(skill_md),
            }
    return catalog


def rebuild_skill_manifest(
    root: Path,
    *,
    public_dir: Path | None = None,
    private_dir: Path | None = None,
) -> dict:
    """Build compact `<root>/state/skills-manifest.json` (metadata only, zero body bloat)."""
    root = Path(root)
    priv = Path(private_dir) if private_dir is not None else (root / "brain" / "skills")
    catalog = discover_skills(public_dir=public_dir, private_dir=priv)
    entries = []
    for name in sorted(catalog):
        item = catalog[name]
        entries.append({
            "name": item["name"],
            "scope": item["scope"],
            "on_demand": item["on_demand"],
            "description": item["description"],
            "tags": item["tags"],
            "line_count": item["line_count"],
            "sha256": item["sha256"],
        })
    manifest = {
        "schema_version": 1,
        "updated_at": round(time.time(), 3),
        "count": len(entries),
        "skills": entries,
    }
    manifest_path = root / "state" / "skills-manifest.json"
    harvest_collector.write_private_text(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    return {"ok": True, "count": len(entries), "manifest_path": str(manifest_path), "skills": entries}


def get_skill_content(
    name: str,
    *,
    public_dir: Path | None = None,
    private_dir: Path | None = None,
    max_chars: int = 8000,
) -> dict | None:
    """Load one skill's metadata and sanitized SKILL.md body on demand."""
    clean = str(name or "").strip().lower().lstrip("/")
    if not SKILL_NAME_RE.fullmatch(clean):
        return None
    catalog = discover_skills(public_dir=public_dir, private_dir=private_dir)
    item = catalog.get(clean)
    if not item:
        return None
    raw = Path(item["skill_md"]).read_text(encoding="utf-8", errors="replace")
    return {
        **item,
        "content": harvest_collector.sanitize_private_text(raw)[: max(200, int(max_chars))],
    }


def select_skills_for_task(
    query_text: str,
    *,
    domain: str = "general",
    public_dir: Path | None = None,
    private_dir: Path | None = None,
    limit: int = 2,
    max_total_chars: int = 3600,
) -> list[dict]:
    """Select Top-K relevant skills on demand (explicit `/skill` mentions win; idle skills cost 0 tokens)."""
    catalog = discover_skills(public_dir=public_dir, private_dir=private_dir)
    if not catalog or limit <= 0:
        return []

    explicit = [m.group(1).lower() for m in EXPLICIT_SKILL_RE.finditer(str(query_text or ""))]
    chosen_names: list[str] = []
    for ex in explicit:
        if ex in catalog and ex not in chosen_names:
            chosen_names.append(ex)

    clean_domain = str(domain or "general").strip().lower()
    domain_hints = set(DOMAIN_SKILL_HINTS.get(clean_domain, ()))
    q_tokens = _extract_tokens(f"{clean_domain} {query_text}")

    scored: list[tuple[int, str]] = []
    for name, item in catalog.items():
        if name in chosen_names:
            continue
        # Respect `on_demand` (`disable-model-invocation: true`) unless domain-hinted or explicitly invoked
        if item["on_demand"] and name not in domain_hints:
            continue
        score = 0
        if name in domain_hints:
            score += 6
        if re.search(rf"(?<![a-z0-9_-]){re.escape(name)}(?![a-z0-9_-])", str(query_text or "").lower()):
            score += 8
        skill_tokens = _extract_tokens(f"{name} {item['description']} {' '.join(item['tags'])}")
        overlap = len(q_tokens & skill_tokens)
        score += overlap * 2
        if score >= 4:
            scored.append((score, name))

    scored.sort(key=lambda x: (-x[0], x[1]))
    for _, name in scored:
        if len(chosen_names) >= limit:
            break
        chosen_names.append(name)

    selected: list[dict] = []
    remaining_chars = max(400, int(max_total_chars))
    for name in chosen_names[:limit]:
        item = catalog[name]
        try:
            raw = Path(item["skill_md"]).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        body = harvest_collector.sanitize_private_text(parse_skill_frontmatter(raw, fallback_name=name)["body"]).strip()
        if not body:
            continue
        per_cap = min(remaining_chars, max(300, int(max_total_chars // max(1, limit))))
        snippet = body[:per_cap]
        remaining_chars = max(0, remaining_chars - len(snippet))
        selected.append({
            "name": name,
            "scope": item["scope"],
            "description": item["description"],
            "content": snippet,
        })
        if remaining_chars < 200:
            break
    return selected


def format_skills_prompt_block(selected: list[dict]) -> str:
    if not selected:
        return ""
    blocks = ["\n【按需挂载技能（仅本轮生效）】"]
    for sk in selected:
        blocks.append(f"### /{sk['name']} ({sk['scope']})\n{sk['content']}")
    return "\n\n".join(blocks) + "\n"


def sync_skills_to_targets(
    targets: list[Path],
    *,
    public_dir: Path | None = None,
    private_dir: Path | None = None,
    dry_run: bool = False,
) -> dict:
    """Safely mirror merged (public + private) text skills into multi-client target directories.

    Never deletes unrelated third-party/plugin skills already present in a target directory.
    """
    catalog = discover_skills(public_dir=public_dir, private_dir=private_dir)
    report: dict[str, dict] = {}
    for raw_t in targets:
        tdir = Path(raw_t).expanduser().resolve()
        synced: list[str] = []
        skipped: list[str] = []
        if not dry_run:
            tdir.mkdir(parents=True, exist_ok=True)
        for name, item in sorted(catalog.items()):
            src_dir = Path(item["skill_dir"]).resolve()
            raw_dst_dir = tdir / name
            if raw_dst_dir.is_symlink():
                skipped.append(name)
                continue
            dst_dir = raw_dst_dir.resolve()
            if not dst_dir.is_relative_to(tdir):
                skipped.append(name)
                continue
            if src_dir == dst_dir:
                skipped.append(name)
                continue
            if not dry_run:
                dst_dir.mkdir(parents=True, exist_ok=True)
                for src_file in sorted(src_dir.rglob("*")):
                    if src_file.is_symlink() or not src_file.is_file():
                        continue
                    rel = src_file.relative_to(src_dir)
                    if any(part.startswith(".") for part in rel.parts):
                        continue
                    if src_file.suffix.lower() not in SAFE_SKILL_EXTS:
                        continue
                    if not src_file.resolve().is_relative_to(src_dir):
                        continue
                    raw_dst_file = dst_dir / rel
                    if raw_dst_file.is_symlink() or any(
                        (dst_dir / Path(*rel.parts[: i + 1])).is_symlink() for i in range(len(rel.parts) - 1)
                    ):
                        continue
                    dst_file = raw_dst_file.resolve()
                    if not dst_file.is_relative_to(dst_dir):
                        continue
                    dst_file.parent.mkdir(parents=True, exist_ok=True)
                    data = src_file.read_bytes()
                    if not dst_file.is_file() or dst_file.read_bytes() != data:
                        shutil.copy2(src_file, dst_file)
            synced.append(name)
        report[str(tdir)] = {"synced": synced, "skipped": skipped, "count": len(synced)}
    return {"ok": True, "dry_run": dry_run, "total_skills": len(catalog), "targets": report}


# ---------------------------------------------------------------------------
# Living Skill + Memory Evolution (conversation -> taste upgrade -> neat-freak prune -> Git apply)
# ---------------------------------------------------------------------------

def capture_skill_signal(
    brain_dir: Path,
    skill_name: str,
    feedback: str,
    *,
    signal_type: str = "taste_upgrade",
    domain: str = "general",
    source_context: str = "",
) -> dict:
    """Record a sanitized verbatim taste/requirement/correction signal for future Skill evolution."""
    bdir = harvest_collector.mkdir_private(Path(brain_dir))
    inbox = harvest_collector.mkdir_private(bdir / "skill-evolution" / "inbox")

    clean_skill = str(skill_name or "general").strip().lower().lstrip("/")
    if not SKILL_NAME_RE.fullmatch(clean_skill):
        clean_skill = re.sub(r"[^a-z0-9_-]+", "-", clean_skill).strip("-")[:48] or "general"
    clean_type = str(signal_type or "taste_upgrade").strip().lower()
    if clean_type not in ("taste_upgrade", "requirement_change", "correction", "deprecation"):
        clean_type = "taste_upgrade"
    raw_dom = harvest_collector.sanitize_private_text(str(domain or "general")).strip()
    first_dom = re.split(r"[\s`]+", raw_dom, maxsplit=1)[0] if raw_dom else "general"
    clean_domain = re.sub(r"[^a-z0-9_-]+", "-", first_dom.lower()).strip("-")[:48] or "general"
    clean_fb = harvest_collector.sanitize_private_text(str(feedback or "")).strip()[:800]
    if not clean_fb:
        raise ValueError("feedback must be non-empty")
    clean_ctx = " ".join(harvest_collector.sanitize_private_text(source_context).split())[:200]
    date_str = time.strftime("%Y-%m-%d", time.gmtime())
    h = hashlib.sha256(f"{clean_skill}|{clean_type}|{clean_fb}".encode("utf-8")).hexdigest()[:8]
    fname = f"{date_str}-{clean_skill}-{clean_type}-{h}.md"
    fp = inbox / fname
    lines = [
        f"# Skill Evolution Signal (`{clean_skill}`)",
        f"- Skill: `{clean_skill}` | Type: `{clean_type}` | Domain: `{clean_domain}` | Date: `{date_str}`",
        f"- Context: {clean_ctx or 'conversation'}",
        "",
        "## Owner Feedback / Taste Shift",
        f"> {clean_fb.replace(chr(10), ' ')}",
    ]
    harvest_collector.write_private_text(fp, "\n".join(lines) + "\n")
    return {"ok": True, "skill": clean_skill, "signal_type": clean_type, "file": fname, "path": str(fp)}


def collect_skill_signals(brain_dir: Path) -> list[dict]:
    """List all pending skill-evolution signal cards under `brain/skill-evolution/inbox/`."""
    inbox = Path(brain_dir) / "skill-evolution" / "inbox"
    if not inbox.is_dir():
        return []
    out: list[dict] = []
    for fp in sorted(inbox.glob("*.md")):
        if fp.name.startswith(".") or fp.is_symlink():
            continue
        try:
            raw = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        m_sk = re.search(r"- Skill:\s*`([^`]+)`", raw)
        m_tp = re.search(r"Type:\s*`([^`]+)`", raw)
        out.append({
            "file": fp.name,
            "path": str(fp),
            "skill": m_sk.group(1) if m_sk else "general",
            "signal_type": m_tp.group(1) if m_tp else "taste_upgrade",
            "digest": hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10],
            "content": harvest_collector.sanitize_private_text(raw)[:900],
        })
    return out


def audit_skill_bloat(
    *,
    public_dir: Path | None = None,
    private_dir: Path | None = None,
    max_lines: int = BLOAT_LINE_THRESHOLD,
) -> dict:
    """Identify oversized skills (>max_lines) that should be pruned/ablated under `neat-freak` discipline."""
    catalog = discover_skills(public_dir=public_dir, private_dir=private_dir)
    oversized: list[dict] = []
    for name, item in sorted(catalog.items()):
        if item["line_count"] > max_lines:
            oversized.append({
                "name": name,
                "scope": item["scope"],
                "line_count": item["line_count"],
                "recommendation": f"超出 {max_lines} 行阈值，建议按四步消融法下沉或删减冗余散文",
            })
    return {"total_skills": len(catalog), "oversized": oversized, "ok": len(oversized) == 0}


def audit_agents_md_ablation(repo_dir: Path, *, max_lines: int = 120) -> dict:
    """Audit a repository's AGENTS.md for bloat and prose rules already enforced mechanically in scripts/tests."""
    rdir = Path(repo_dir)
    agents_md = rdir / "AGENTS.md"
    if not agents_md.is_file():
        return {"ok": True, "present": False, "line_count": 0, "candidates": []}
    lines = agents_md.read_text(encoding="utf-8", errors="replace").splitlines()
    candidates: list[str] = []
    if len(lines) > max_lines:
        candidates.append(f"AGENTS.md 过长（{len(lines)} > {max_lines} 行），建议按四步消融法精简")

    # Detect mechanical guard files present in the repo that can absorb repetitive prose rules
    has_check_py = (rdir / "scripts" / "check.py").is_file() or (rdir / "scripts" / "sanitize_check.py").is_file()
    if has_check_py:
        joined = "\n".join(lines)
        if re.search(r"不提交密码|密钥|token|私有主机名|绝对路径", joined) and len(lines) > 60:
            candidates.append("已存在 scripts/check.py 或 sanitize_check.py 机械守卫，可核对并裁剪重复的脱敏/格式散文说明")
    return {
        "ok": len(candidates) == 0,
        "present": True,
        "line_count": len(lines),
        "candidates": candidates,
    }


def build_skill_evolution_batch(
    root: Path,
    *,
    public_dir: Path | None = None,
    min_signals: int = 1,
    repo_dirs: list[Path] | None = None,
) -> dict:
    """Assemble pending skill-evolution signals + bloat/ablation audit into a `neat-freak` editor batch."""
    root = Path(root)
    bdir = root / "brain"
    signals = collect_skill_signals(bdir)
    # Audit private brain skills by default (and optional explicit public_dir) so isolated roots stay clean.
    priv_dir = bdir / "skills"
    bloat = audit_skill_bloat(
        public_dir=(public_dir if public_dir is not None else (bdir / "__none__")),
        private_dir=priv_dir,
    )
    agents_audits = [
        {"repo": Path(rd).name, **audit_agents_md_ablation(Path(rd))}
        for rd in (repo_dirs or [])
        if Path(rd).is_dir()
    ]
    flagged_agents = [a for a in agents_audits if not a["ok"]]
    if len(signals) < max(1, int(min_signals)) and not bloat["oversized"] and not flagged_agents:
        return {
            "ready": False,
            "signal_count": len(signals),
            "oversized_count": 0,
            "agents_flagged_count": 0,
            "signals": signals,
            "bloat": bloat,
            "agents_audits": agents_audits,
            "prompt": "",
        }

    prompt = (
        "你是遵循 neat-freak 与「非结构化文本是负债」原则的 Skill 与个人记忆编辑。\n"
        "请审阅以下近期对话沉淀的品味升级/需求变化/纠偏信号，以及过胖 Skill / AGENTS.md 消融体检报告：\n"
        "1. 优先**就地替换过时条款、合并重复规则、删除已被 scripts/check.py 或单测守住的文字规则**，绝不盲目追加堆长；\n"
        "2. 明确每条改动属于哪个 Skill（`brain/skills/<name>/SKILL.md`）、偏好卡（`brain/preferences/<domain>.md`）还是 `AGENTS.md` 瘦身建议；\n"
        "3. 输出严格 JSON：`{\"updates\": [{\"skill\": \"...\", \"action\": \"update|prune|create|deprecate\", \"reason\": \"...\", \"change_summary\": \"...\", \"source_files\": [...]}]}`。\n\n"
        f"待进化信号：{json.dumps([{'file': s['file'], 'skill': s['skill'], 'type': s['signal_type'], 'content': s['content']} for s in signals[:15]], ensure_ascii=False)}\n"
        f"过胖技能体检：{json.dumps(bloat['oversized'][:8], ensure_ascii=False)}\n"
        f"AGENTS.md 消融体检：{json.dumps(flagged_agents[:5], ensure_ascii=False)}"
    )
    digest = hashlib.sha256(
        json.dumps([s["digest"] for s in signals] + [o["name"] for o in bloat["oversized"]] + [a["repo"] for a in flagged_agents]).encode("utf-8")
    ).hexdigest()[:12]
    return {
        "ready": True,
        "signal_count": len(signals),
        "oversized_count": len(bloat["oversized"]),
        "agents_flagged_count": len(flagged_agents),
        "batch_digest": digest,
        "signals": signals,
        "bloat": bloat,
        "agents_audits": agents_audits,
        "prompt": prompt,
    }


def apply_skill_evolution(
    brain_dir: Path,
    skill_name: str,
    new_content: str,
    *,
    summary: str = "",
    archive_signals: list[str] | None = None,
    sync_targets: list[Path] | None = None,
    public_dir: Path | None = None,
) -> dict:
    """Atomically write an owner-confirmed Skill update into private `brain/skills/<name>/SKILL.md`.

    Also logs a compact changelog entry, archives consumed signals, and optionally syncs
    the updated skill to local multi-AI client directories. Every change lives inside the
    private Git brain so any update is 1-command `git revert`-able.
    """
    clean_name = str(skill_name or "").strip().lower().lstrip("/")
    if not SKILL_NAME_RE.fullmatch(clean_name):
        raise ValueError(f"invalid skill name: {skill_name!r}")
    body = harvest_collector.sanitize_private_text(str(new_content or "")).strip()
    if len(body) < 20:
        raise ValueError("new skill content is too short")

    bdir = harvest_collector.mkdir_private(Path(brain_dir))
    skills_root = harvest_collector.mkdir_private(bdir / "skills")
    target_dir = (skills_root / clean_name).resolve()
    if not target_dir.is_relative_to(skills_root.resolve()):
        raise ValueError("skill path escapes brain/skills")
    harvest_collector.mkdir_private(target_dir)
    skill_md = target_dir / "SKILL.md"
    harvest_collector.write_private_text(skill_md, body + "\n")

    # Append compact 1-line changelog entry (capped to last 80 entries to prevent bloat)
    evo_dir = harvest_collector.mkdir_private(bdir / "skill-evolution")
    clog = evo_dir / "changelog.md"
    existing_lines = clog.read_text(encoding="utf-8", errors="replace").splitlines() if clog.is_file() else ["# Skill Evolution Changelog", ""]
    header = existing_lines[:2] if existing_lines[:1] == ["# Skill Evolution Changelog"] else ["# Skill Evolution Changelog", ""]
    entries = [ln for ln in existing_lines[len(header) :] if ln.strip()]
    date_str = time.strftime("%Y-%m-%d", time.gmtime())
    clean_sum = " ".join(harvest_collector.sanitize_private_text(summary or "updated skill").split())[:160]
    entries.append(f"- `{date_str}` `{clean_name}` ({len(body.splitlines())} lines): {clean_sum}")
    harvest_collector.write_private_text(clog, "\n".join(header + entries[-80:]) + "\n")

    # Archive consumed signal files
    archived: list[str] = []
    if archive_signals:
        inbox = evo_dir / "inbox"
        arch = harvest_collector.mkdir_private(bdir / "archive" / "skill-evolution")
        for fn in archive_signals:
            safe_fn = Path(str(fn)).name
            src = inbox / safe_fn
            if src.is_file() and not src.is_symlink():
                src.replace(arch / safe_fn)
                archived.append(safe_fn)

    sync_res = None
    if sync_targets:
        sync_res = sync_skills_to_targets(sync_targets, public_dir=public_dir, private_dir=skills_root)

    return {
        "ok": True,
        "skill": clean_name,
        "path": str(skill_md),
        "line_count": len(body.splitlines()),
        "archived_signals": archived,
        "sync": sync_res,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Decoupled Hub Skill Registry & Living Skill Evolution CLI.")
    ap.add_argument("--root", default=str(hub_config.ROOT))
    ap.add_argument("--public-dir", default="", help="Optional override for public skills dir")
    ap.add_argument("--private-dir", default="", help="Optional override for private brain/skills dir")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="List all public + private skills and rebuild manifest")
    p_get = sub.add_parser("get", help="Print one skill's content on demand")
    p_get.add_argument("name")
    p_match = sub.add_parser("match", help="Test on-demand Top-K skill selection for a query")
    p_match.add_argument("query")
    p_match.add_argument("--domain", default="general")
    p_match.add_argument("--limit", type=int, default=2)
    p_sync = sub.add_parser("sync", help="Sync merged skills to one or more client skill directories")
    p_sync.add_argument("--target", action="append", required=True)
    p_sync.add_argument("--dry-run", action="store_true")
    p_sig = sub.add_parser("signal", help="Capture a taste/requirement/correction signal for Skill evolution")
    p_sig.add_argument("--skill", required=True)
    p_sig.add_argument("--text", required=True)
    p_sig.add_argument("--type", dest="signal_type", default="taste_upgrade")
    p_sig.add_argument("--domain", default="general")
    p_aud = sub.add_parser("audit", help="Audit skills for bloat (>220 lines), AGENTS.md ablation, and pending evolution signals")
    p_aud.add_argument("--repo-dir", action="append", default=[], help="Optional repo path to audit AGENTS.md ablation")

    args = ap.parse_args(argv)
    root = Path(args.root).expanduser().resolve()
    pub = Path(args.public_dir).expanduser().resolve() if args.public_dir else None
    priv = Path(args.private_dir).expanduser().resolve() if args.private_dir else (root / "brain" / "skills")

    if args.cmd == "list":
        res = rebuild_skill_manifest(root, public_dir=pub, private_dir=priv)
    elif args.cmd == "get":
        res = get_skill_content(args.name, public_dir=pub, private_dir=priv) or {"ok": False, "error": "skill_not_found"}
    elif args.cmd == "match":
        res = {"ok": True, "matched": select_skills_for_task(args.query, domain=args.domain, public_dir=pub, private_dir=priv, limit=args.limit)}
    elif args.cmd == "sync":
        res = sync_skills_to_targets([Path(t) for t in args.target], public_dir=pub, private_dir=priv, dry_run=args.dry_run)
    elif args.cmd == "signal":
        res = capture_skill_signal(root / "brain", args.skill, args.text, signal_type=args.signal_type, domain=args.domain)
    else:
        res = {
            "ok": True,
            "bloat": audit_skill_bloat(public_dir=pub, private_dir=priv),
            "agents_ablation": [
                {"repo": Path(rd).expanduser().resolve().name, **audit_agents_md_ablation(Path(rd).expanduser().resolve())}
                for rd in (args.repo_dir or [])
            ],
            "pending_signals": len(collect_skill_signals(root / "brain")),
        }
    try:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    except UnicodeEncodeError:
        print(json.dumps(res, ensure_ascii=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
