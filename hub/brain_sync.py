#!/usr/bin/env python3
"""Warm-tier private Git brain + skills synchronizer (zero 3-machine conflict contract).

Guarantees:
  1. `brain/index.md` and binary deliverables (`.pptx`, `.docx`, `.pdf`, images, archives,
     raw attachments) are enforced in `.gitignore` so they NEVER enter Git or cause conflicts.
  2. Every sync runs `git pull --rebase --autostash`, deterministically rebuilds local
     `brain/index.md` (20ms, zero token), and commits/pushes only clean single-file notes.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

_SELF_DIR = Path(__file__).resolve().parent
for _cand in (_SELF_DIR, _SELF_DIR.parent / "memory"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

import brain_index  # noqa: E402
import hub_config  # noqa: E402

REQUIRED_GITIGNORE_LINES = (
    "# Auto-generated locally by hub/brain_index.py (never commit to avoid multi-machine conflicts)",
    "index.md",
    "brain/index.md",
    "skills-manifest.json",
    "brain/skills-manifest.json",
    "# Binary deliverables, secrets, and raw attachments stay in SyncBox / local storage only",
    "*.pptx",
    "*.docx",
    "*.pdf",
    "*.png",
    "*.jpg",
    "*.jpeg",
    "*.gif",
    "*.webp",
    "*.svg",
    "*.zip",
    "*.marginpkg",
    ".env",
    ".env.*",
    "*.key",
    "*.pem",
    "inbox/attachments/",
    ".DS_Store",
    "*.tmp",
)
ALLOWED_SYNC_DIRS = (
    "brain/lessons/",
    "brain/preferences/",
    "brain/portfolio/",
    "brain/inbox-candidates/",
    "brain/self/",
    "brain/archive/",
    "brain/skills/",
    "brain/skill-evolution/",
    "skills/",
    "skill-evolution/",
    "lessons/",
    "preferences/",
    "portfolio/",
    "inbox-candidates/",
    "self/",
    "archive/",
)
ALLOWED_SYNC_EXTS = frozenset({".md", ".txt", ".json", ".yaml", ".yml"})
SKILL_EXTRA_EXTS = frozenset({".py", ".sh"})


def is_allowed_sync_relpath(rel_path: str) -> bool:
    """Strict allowlist of text note/skill paths allowed to be staged into the private brain Git repo."""
    norm = str(rel_path or "").replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if not norm or norm in ("index.md", "brain/index.md", "skills-manifest.json", "brain/skills-manifest.json") or norm.endswith("/index.md"):
        return False
    if norm == ".gitignore":
        return True
    parts = [p for p in norm.split("/") if p]
    if ".." in parts or any(p.startswith(".") for p in parts):
        return False
    if not any(norm.startswith(pref) for pref in ALLOWED_SYNC_DIRS):
        return False
    ext = Path(norm).suffix.lower()
    if norm.startswith(("skills/", "brain/skills/")):
        return ext in ALLOWED_SYNC_EXTS or ext in SKILL_EXTRA_EXTS
    return ext in ALLOWED_SYNC_EXTS


def ensure_vault_gitignore(vault_dir: Path) -> bool:
    """Ensure required conflict-prevention and privacy rules exist in `<vault_dir>/.gitignore`."""
    vault_dir = Path(vault_dir)
    vault_dir.mkdir(parents=True, exist_ok=True)
    gi = vault_dir / ".gitignore"
    existing_lines = gi.read_text(encoding="utf-8").splitlines() if gi.is_file() else []
    existing_set = {ln.strip() for ln in existing_lines}
    missing = [ln for ln in REQUIRED_GITIGNORE_LINES if ln.strip() not in existing_set]
    if not missing:
        return False
    merged = existing_lines + ([""] if existing_lines and existing_lines[-1].strip() else []) + missing
    tmp = gi.with_suffix(".tmp")
    tmp.write_text("\n".join(merged).rstrip() + "\n", encoding="utf-8")
    tmp.replace(gi)
    return True


def _run_git(argv: list[str], cwd: Path, runner=None) -> subprocess.CompletedProcess:
    if runner is not None:
        return runner(argv, cwd)
    git_bin = hub_config.resolve_cmd("git")
    return subprocess.run(
        [git_bin, "-c", "core.quotepath=false", *argv],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
        **hub_config.subprocess_kwargs(),
    )


def _has_git_rebase_in_progress(vault_dir: Path) -> bool:
    git_dir = vault_dir / ".git"
    return (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists()


def sync_vault(
    vault_dir: Path,
    *,
    remote: str = "origin",
    branch: str = "main",
    push: bool = True,
    runner=None,
) -> dict:
    """Pull remote brain updates safely, rebuild local `brain/index.md`, and push clean text notes."""
    vault_dir = Path(vault_dir)
    if not (vault_dir / ".git").exists() and (vault_dir.parent / ".git").exists():
        vault_dir = vault_dir.parent
    brain_dir = vault_dir / "brain" if (vault_dir / "brain").is_dir() else vault_dir
    gitignore_updated = ensure_vault_gitignore(vault_dir)

    git_present = (vault_dir / ".git").exists()
    pulled = False
    pushed = False
    committed = False
    warnings: list[str] = []
    pull_blocked = False

    if git_present:
        if _has_git_rebase_in_progress(vault_dir):
            warnings.append("git_conflict_detected:rebase_in_progress")
            pull_blocked = True
        else:
            r_pull = _run_git(["pull", "--rebase", "--autostash", remote, branch], vault_dir, runner=runner)
            if r_pull.returncode == 0:
                pulled = True
            else:
                err_txt = (r_pull.stderr or r_pull.stdout or "").strip()
                if "couldn't find remote ref" in err_txt.lower():
                    # Initial push to an empty bare remote branch: proceed cleanly.
                    pulled = False
                else:
                    warnings.append(f"git_pull_failed: {err_txt[:180]}")
                    pull_blocked = True

    idx = brain_index.rebuild_brain_index(brain_dir)
    if not idx.get("ok"):
        warnings.append("brain_index_sensitive_pattern_detected")
        return {
            "ok": False,
            "vault_dir": str(vault_dir),
            "gitignore_updated": gitignore_updated,
            "pulled": pulled,
            "committed": False,
            "pushed": False,
            "index": idx,
            "warnings": warnings,
        }

    if git_present and push and not pull_blocked:
        if _has_git_rebase_in_progress(vault_dir):
            warnings.append("git_conflict_detected:rebase_in_progress")
        else:
            r_st = _run_git(["status", "--porcelain", "-uall"], vault_dir, runner=runner)
            if r_st.returncode != 0:
                warnings.append(f"git_status_failed: {(r_st.stderr or r_st.stdout).strip()[:180]}")
            else:
                candidates: list[str] = []
                skipped_paths: list[str] = []
                conflicted: list[str] = []
                for ln in (r_st.stdout or "").splitlines():
                    if len(ln) < 4:
                        continue
                    xy = ln[:2]
                    rel = ln[3:].strip()
                    if " -> " in rel:
                        rel = rel.split(" -> ", 1)[1].strip()
                    rel = rel.strip('"')
                    if "U" in xy or xy in ("AA", "DD"):
                        conflicted.append(rel)
                        continue
                    if not is_allowed_sync_relpath(rel):
                        skipped_paths.append(rel)
                        continue
                    fp = vault_dir / rel
                    if fp.is_symlink():
                        skipped_paths.append(rel)
                        continue
                    if fp.is_file():
                        try:
                            txt = fp.read_text(encoding="utf-8", errors="replace")
                        except OSError:
                            skipped_paths.append(rel)
                            continue
                        if any(rx.search(txt) for rx in brain_index.SECRET_PATTERNS):
                            warnings.append(f"secret_blocked:{rel}")
                            continue
                    candidates.append(rel)

                if conflicted:
                    warnings.append(f"git_conflict_detected:{','.join(conflicted[:5])}")
                elif candidates and not any(w.startswith("secret_blocked:") for w in warnings):
                    r_add = _run_git(["add", "--", *candidates], vault_dir, runner=runner)
                    if r_add.returncode != 0:
                        warnings.append(f"git_add_failed: {(r_add.stderr or r_add.stdout).strip()[:180]}")
                    else:
                        r_commit = _run_git(
                            ["commit", "-m", "chore(brain): sync incremental notes and skills"],
                            vault_dir,
                            runner=runner,
                        )
                        if r_commit.returncode != 0:
                            warnings.append(f"git_commit_failed: {(r_commit.stderr or r_commit.stdout).strip()[:180]}")
                        else:
                            committed = True

                # Push whenever we committed OR local branch is still ahead of remote from a previous failed push.
                if not conflicted and not any(w.startswith("secret_blocked:") for w in warnings):
                    need_push = committed
                    if not need_push:
                        r_ahead = _run_git(["rev-list", "--count", f"{remote}/{branch}..HEAD"], vault_dir, runner=runner)
                        if r_ahead.returncode == 0 and (r_ahead.stdout or "").strip().isdigit():
                            need_push = int((r_ahead.stdout or "").strip()) > 0
                    if need_push:
                        r_push = _run_git(["push", remote, branch], vault_dir, runner=runner)
                        if r_push.returncode == 0:
                            pushed = True
                        else:
                            warnings.append(f"git_push_failed: {(r_push.stderr or r_push.stdout).strip()[:180]}")

    return {
        "ok": len(warnings) == 0,
        "vault_dir": str(vault_dir),
        "gitignore_updated": gitignore_updated,
        "pulled": pulled,
        "committed": committed,
        "pushed": pushed,
        "index": idx,
        "warnings": warnings,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Conflict-free warm-tier Git brain vault sync.")
    ap.add_argument("--dir", default=None, help="Override brain vault directory")
    ap.add_argument("--no-push", action="store_true", help="Pull and rebuild index only")
    ap.add_argument("--force", action="store_true", help="Run even when brain_sync.enabled is false")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)

    cfg = hub_config.brain_sync_config()
    if not args.force and not cfg.get("enabled", False):
        res = {"ok": True, "status": "disabled", "pulled": False, "pushed": False}
        if args.as_json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print("[brain_sync] disabled in hub-config.json (set brain_sync.enabled=true)")
        return 0
    raw_dir = args.dir or cfg.get("repo_dir") or "brain-vault"
    vdir = Path(os.path.expanduser(str(raw_dir)))
    if not vdir.is_absolute():
        vdir = hub_config.ROOT / vdir
    res = sync_vault(
        vdir,
        remote=str(cfg.get("remote") or "origin"),
        branch=str(cfg.get("branch") or "main"),
        push=not args.no_push,
    )
    if args.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"[brain_sync] ok={res['ok']} notes={res['index']['note_count']} pulled={res['pulled']} pushed={res['pushed']}")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
