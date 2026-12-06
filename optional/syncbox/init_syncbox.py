#!/usr/bin/env python3
"""Optional multi-machine helper: initialize a SyncBox directory and global Git ignore rules.

Single-machine users do NOT need SyncBox; use this only when syncing non-code artifacts
(screenshots, slides, docs, PDFs) across multiple machines (e.g. via Syncthing).
Safe and idempotent on macOS, Linux, and Windows (Python 3.9+, stdlib only).
"""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path

PRESET_SUBDIRS: dict[str, tuple[str, ...]] = {
    "general": (
        "inbox",
        "downloads",
        "docs",
        "assets",
    ),
    "research": (
        "inbox",
        "downloads",
        "papers/refs",
        "papers/figures",
        "coursework",
        "slides",
    ),
}

STIGNORE_CONTENT = """// Ignore Git repos, secrets, model weights, caches, incomplete downloads, and OS metadata
.git
.env
.env.*
*.pem
*.key
*.p12
*.safetensors
*.pt
*.pth
*.ckpt
*.gguf
*.bin
node_modules
.venv
__pycache__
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

可选多机工作区：随手贴长报错、Prompt、表格或评审意见，其他设备上的 AI 可直接读取。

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


def init_syncbox(
    root: Path,
    preset: str = "general",
    subdirs: tuple[str, ...] | None = None,
    force: bool = False,
) -> list[str]:
    if subdirs is None:
        if preset not in PRESET_SUBDIRS:
            raise ValueError(f"Unknown preset {preset!r}; choose from {sorted(PRESET_SUBDIRS)}")
        target_subdirs = PRESET_SUBDIRS[preset]
    else:
        target_subdirs = tuple(s.strip().strip("/\\") for s in subdirs if s.strip())

    created: list[str] = []
    root.mkdir(parents=True, exist_ok=True)
    for rel in target_subdirs:
        d = root / rel
        if not d.exists():
            d.mkdir(parents=True, exist_ok=True)
            created.append(f"dir:{rel}")

    stignore = root / ".stignore"
    if force or not stignore.exists():
        stignore.write_text(STIGNORE_CONTENT, encoding="utf-8")
        created.append("file:.stignore")

    inbox_dir = root / "inbox"
    if inbox_dir.is_dir():
        scratch = inbox_dir / "scratch.md"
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
        description="Optional multi-machine helper: initialize SyncBox (.stignore + scratch.md) and optional global .gitignore_global."
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path.home() / "SyncBox",
        help="Target SyncBox root path (default: ~/SyncBox; on Windows e.g. D:\\SyncBox)",
    )
    parser.add_argument(
        "--preset",
        choices=sorted(PRESET_SUBDIRS.keys()),
        default="general",
        help="Directory preset: general (inbox/downloads/docs/assets) or research (papers/coursework/slides)",
    )
    parser.add_argument(
        "--subdirs",
        default="",
        help="Optional comma-separated custom subdirectories overriding --preset (e.g. inbox,docs,slides)",
    )
    parser.add_argument(
        "--install-gitignore",
        action="store_true",
        help="Also write ~/.gitignore_global and configure git core.excludesfile + init.defaultBranch=main",
    )
    parser.add_argument("--force", action="store_true", help="Overwrite existing .stignore / scratch.md / .gitignore_global")
    args = parser.parse_args(argv)

    custom = tuple(args.subdirs.split(",")) if args.subdirs.strip() else None
    created = init_syncbox(args.root, preset=args.preset, subdirs=custom, force=args.force)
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
