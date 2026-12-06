#!/usr/bin/env python3
"""Optional helper: initialize a cross-machine SyncBox directory and global Git ignore rules.

Safe and idempotent on macOS, Linux, and Windows (Python 3.9+, stdlib only).
Never modifies existing files unless --force is passed.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

SUBDIRS = (
    "inbox",
    "downloads",
    "papers/refs",
    "papers/figures",
    "coursework",
    "slides",
)

STIGNORE_CONTENT = """// Ignore incomplete browser downloads, Office temp locks, OS metadata, and huge disk images
*.crdownload
*.part
*.download
*.tmp
~$*
.DS_Store
Thumbs.db
*.dmg
*.iso
*.pkg
"""

SCRATCH_HEADER = """# 跨机临时草稿与报错中转板（SyncBox/inbox/scratch.md）

随手贴长报错、Prompt、实验表格或评审意见，其他机器上的 AI 可直接读取。

---
"""

GITIGNORE_GLOBAL = """# OS & Office temp locks
.DS_Store
Thumbs.db
desktop.ini
~$*

# LaTeX build artifacts
*.aux
*.bbl
*.blg
*.fdb_latexmk
*.fls
*.log
*.out
*.synctex.gz
*.toc
*.nav
*.snm
*.vrb

# Python / Node / Env caches
__pycache__/
*.py[cod]
.venv/
node_modules/

# Large ML weights (keep on GPU servers, never commit to Git)
*.pt
*.pth
*.ckpt
*.safetensors
*.gguf
"""


def init_syncbox(root: Path, force: bool = False) -> list[str]:
    created: list[str] = []
    root.mkdir(parents=True, exist_ok=True)
    for rel in SUBDIRS:
        d = root / rel
        if not d.exists():
            d.mkdir(parents=True, exist_ok=True)
            created.append(f"dir:{rel}")

    stignore = root / ".stignore"
    if force or not stignore.exists():
        stignore.write_text(STIGNORE_CONTENT, encoding="utf-8")
        created.append("file:.stignore")

    scratch = root / "inbox" / "scratch.md"
    if force or not scratch.exists():
        scratch.write_text(SCRATCH_HEADER, encoding="utf-8")
        created.append("file:inbox/scratch.md")

    return created


def install_global_gitignore(target: Path, configure_git: bool = True, force: bool = False) -> Path:
    if force or not target.exists():
        target.write_text(GITIGNORE_GLOBAL, encoding="utf-8")
    if configure_git:
        subprocess.run(["git", "config", "--global", "core.excludesfile", str(target)], check=True)
        subprocess.run(["git", "config", "--global", "init.defaultBranch", "main"], check=True)
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Initialize SyncBox directory tree (.stignore + scratch.md) and optional global .gitignore_global."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path.home() / "SyncBox",
        help="Target SyncBox root path (default: ~/SyncBox; on Windows e.g. D:\\SyncBox)",
    )
    parser.add_argument(
        "--install-gitignore",
        action="store_true",
        help="Also write ~/.gitignore_global and configure git core.excludesfile + init.defaultBranch=main",
    )
    parser.add_argument("--force", action="store_true", help="Overwrite existing .stignore / scratch.md / .gitignore_global")
    args = parser.parse_args(argv)

    created = init_syncbox(args.root, force=args.force)
    print(f"SyncBox ready at: {args.root}")
    if created:
        print("Created/updated:", ", ".join(created))
    else:
        print("All directories and template files already present.")

    if args.install_gitignore:
        gi = install_global_gitignore(Path.home() / ".gitignore_global", configure_git=True, force=args.force)
        print(f"Configured global gitignore: {gi}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
