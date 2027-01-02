#!/usr/bin/env python3
"""Pre-publish safety gate: checks Python syntax and scans for leaked IPs, paths, and tokens.

Never prints matched secret values (only reports category, file, and line number).
"""
from __future__ import annotations
from pathlib import Path
import py_compile
import re
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent

PATTERNS = [
    ("Tailscale/CGNAT IP", re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")),
    ("LAN IP (192.168/10/172.16-31)", re.compile(r"\b(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b")),
    ("Absolute Home Path", re.compile(r"(?:/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/|[A-Za-z]:\\Users\\[A-Za-z0-9._-]+\\)")),
    ("Secret/Token/Webhook", re.compile(r"(?:\bgh[pousr]_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}|\bsk-(?:(?:ant|proj)-)?[A-Za-z0-9_-]{16,}|\bAIza[0-9A-Za-z_-]{20,}|(?i:\bAuthorization\s*:\s*Bearer\s+[A-Za-z0-9._~+/=-]{8,})|-----BEGIN [A-Z ]*PRIVATE KEY-----|open\.(?:feishu\.cn|larksuite\.com)/open-apis/bot/v2/hook/[A-Za-z0-9_-]+|\bcli_[a-f0-9]{16}\b)")),
]

SKIP_DIRS = {".git", "__pycache__", ".venv", "node_modules"}
TEXT_SUFFIXES = {".py", ".sh", ".ps1", ".ts", ".js", ".json", ".md", ".env", ".txt", ".yml", ".yaml", ""}


def iter_files(root: Path):
    for p in sorted(root.rglob("*")):
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        if p.is_file():
            yield p


def main() -> int:
    errors: list[str] = []
    py_count = 0

    for p in iter_files(REPO_ROOT):
        rel = p.relative_to(REPO_ROOT).as_posix()
        if p.suffix == ".py" or (p.parent.name == "collab" and p.is_file()):
            py_count += 1
            try:
                py_compile.compile(str(p), doraise=True)
            except py_compile.PyCompileError as exc:
                errors.append(f"[Syntax] {rel}: {exc.msg}")

        if p.suffix not in TEXT_SUFFIXES and not p.name.startswith(".env"):
            continue
        raw = p.read_bytes()
        text = None
        for enc in ("utf-8", "utf-16"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            continue
        for idx, line in enumerate(text.splitlines(), 1):
            for label, rx in PATTERNS:
                if rx.search(line):
                    # Redact matched value completely so secrets never leak to CI/terminal logs
                    errors.append(f"[{label}] {rel}:{idx}")

    if errors:
        print("SANITIZE CHECK FAILED:")
        for e in errors:
            print("  " + e)
        return 1

    print(f"OK: checked {py_count} Python scripts; 0 syntax errors; 0 sensitive leaks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
