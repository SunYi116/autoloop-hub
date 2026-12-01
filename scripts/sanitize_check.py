#!/usr/bin/env python3
"""静态守卫：检查全部 Python 脚本语法与敏感信息零泄露。"""
from __future__ import annotations

import py_compile
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

BAD_PATTERNS = [
    ("Private/Tailscale IP", re.compile(r"\b(?:100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+\.\d+|192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+)\b")),
    ("Personal Home Path", re.compile(r"(?:/Users/sunyi|/home/sy|/home/xie)")),
    ("Personal Handle/ID", re.compile(r"(?:SunYi116|147895388|tang-canran|suy1ney|\bsun yi\b)", re.I)),
    ("Token/Key/Feishu ID", re.compile(r"\b(?:cli_[a-zA-Z0-9]{10,}|oc_[a-f0-9]{16,}|ou_[a-f0-9]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,})\b")),
]


def main() -> int:
    errors: list[str] = []

    # 1. Python syntax check
    py_files = sorted(ROOT.rglob("*.py")) + [
        ROOT / "collab" / name for name in ("collab-dispatch", "agy-ask", "codex-worker")
    ]
    for p in py_files:
        if not p.exists():
            continue
        try:
            py_compile.compile(str(p), doraise=True)
        except Exception as exc:
            errors.append(f"[SYNTAX] {p.relative_to(ROOT)}: {exc}")

    # 2. Sensitive pattern scan
    for p in sorted(ROOT.rglob("*")):
        if not p.is_file() or ".git" in p.parts or p == Path(__file__).resolve():
            continue
        try:
            text = p.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for lineno, line in enumerate(text.splitlines(), 1):
            if "re.compile" in line or "SECRET =" in line:
                continue
            for label, pat in BAD_PATTERNS:
                m = pat.search(line)
                if m:
                    errors.append(f"[{label}] {p.relative_to(ROOT)}:{lineno}: {m.group(0)}")

    if errors:
        print("SANITIZE CHECK FAILED:", file=sys.stderr)
        for e in errors:
            print(" ", e, file=sys.stderr)
        return 1

    print(f"OK: checked {len(py_files)} Python scripts; 0 syntax errors; 0 sensitive leaks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
