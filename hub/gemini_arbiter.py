#!/usr/bin/env python3
"""跨平台本机直连 Gemini 仲裁器（支持 Windows / macOS / Linux，自动解析 agy 路径）。"""
from __future__ import annotations
import json
import os
import subprocess
import sys

import hub_config

AGY = hub_config.resolve_cmd("agy", env_var="AUTOLOOP_AGY_BIN", fallback="~/.local/bin/agy")


def arbitrate(prompt: str, timeout: int = 75) -> dict:
    env = os.environ.copy()
    try:
        r = subprocess.run(
            [AGY, "--disable-slash-commands", "--output-format", "text", "--print-timeout", f"{timeout}s", "-p", prompt],
            text=True,
            capture_output=True,
            timeout=timeout + 15,
            env=env,
        )
    except Exception as exc:
        return {"verdict": "UNAVAILABLE", "reason": str(exc)[:140]}

    out = (r.stdout or "").strip()
    if r.returncode != 0 or not out:
        err = (r.stderr or out or f"exit={r.returncode}").strip()
        return {"verdict": "UNAVAILABLE", "reason": err[:140]}

    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    first = lines[0] if lines else ""
    reason = " ".join(lines[1:])[:140] if len(lines) > 1 else ""
    import re
    m = re.fullmatch(r"(?:VERDICT:\s*)?(OVERRIDE_OK|MUST_FIX)", first, flags=re.I)
    if m:
        verdict = m.group(1).upper()
        default_msg = "Gemini 仲裁判定非阻断/误报，可放行合并" if verdict == "OVERRIDE_OK" else "Gemini 仲裁判定存在真实阻断缺陷，须继续修复"
        return {"verdict": verdict, "reason": reason or default_msg}
    return {"verdict": "UNAVAILABLE", "reason": f"未识别裁决：{first[:80]}"}


if __name__ == "__main__":
    prompt = sys.argv[1] if len(sys.argv) > 1 else sys.stdin.read()
    print(json.dumps(arbitrate(prompt), ensure_ascii=False))
