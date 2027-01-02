#!/usr/bin/env python3
"""跨平台本机直连 Gemini 仲裁器（支持 Windows / macOS / Linux，自动解析 agy 路径）。"""
from __future__ import annotations
import json
import re
import subprocess
import sys
import tempfile

import hub_config

AGY = hub_config.resolve_cmd("agy", env_var="AUTOLOOP_AGY_BIN", fallback="~/.local/bin/agy")
DENY = [
    "read_file(*)",
    "write_file(*)",
    "command(*)",
    "mcp(*)",
    "read_url(*)",
    "execute_url(*)",
    "download_url(*)",
]


def arbitrate(prompt: str, timeout: int = 75) -> dict:
    env = hub_config.sandbox_subprocess_env()
    settings = json.dumps({"useG1Credits": False, "permissions": {"deny": DENY}})
    try:
        with tempfile.TemporaryDirectory(prefix="autoloop-arbiter-") as workdir:
            r = subprocess.run(
                [
                    AGY,
                    "--settings",
                    settings,
                    "--sandbox",
                    "--disable-slash-commands",
                    "--output-format",
                    "text",
                    "--print-timeout",
                    f"{timeout}s",
                    "-p",
                    prompt,
                ],
                cwd=workdir,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=timeout + 15,
                env=env,
                **hub_config.subprocess_kwargs(),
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
    m = re.fullmatch(r"(?:VERDICT:\s*)?(OVERRIDE_OK|MUST_FIX)", first, flags=re.I)
    if m:
        verdict = m.group(1).upper()
        default_msg = "Gemini 仲裁判定非阻断/误报，可放行合并" if verdict == "OVERRIDE_OK" else "Gemini 仲裁判定存在真实阻断缺陷，须继续修复"
        return {"verdict": verdict, "reason": reason or default_msg}
    return {"verdict": "UNAVAILABLE", "reason": f"未识别裁决：{first[:80]}"}


if __name__ == "__main__":
    prompt = sys.argv[1] if len(sys.argv) > 1 else sys.stdin.read()
    print(json.dumps(arbitrate(prompt), ensure_ascii=False))
