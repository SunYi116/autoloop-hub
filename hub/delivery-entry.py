#!/usr/bin/env python3
"""Launch the bundled delivery plugin with existing GitHub login and system proxy (Windows / macOS / Linux).

Usage: delivery-entry.py poll|deliver [owner/repo]

The repository defaults to hub-config default_repo. Pass any repository enabled in hub-config to
run one poll/deliver rule per repository from this single entry (no per-repo wrapper copies); the
child sees it as AUTOLOOP_DEFAULT_REPO, so delivery-autofix.ts and autofix.py use that repo's policy.
"""
from __future__ import annotations
import json
import os
from pathlib import Path
import subprocess
import sys
import urllib.request

import hub_config

HOME_DIR = Path.home()
APP = hub_config.ROOT / "app/plugins/delivery"
GH = hub_config.resolve_cmd("gh", fallback="~/.local/bin/gh")
NODE = hub_config.resolve_cmd("node", env_var="AUTOLOOP_NODE_BIN")


def parse_args(argv: list[str]) -> tuple[str, str]:
    mode = argv[0] if argv else ""
    if mode not in ("poll", "deliver") or len(argv) > 2:
        raise SystemExit("usage: delivery-entry.py poll|deliver [owner/repo]")
    repo = argv[1] if len(argv) == 2 else hub_config.get_default_repo()
    if repo not in hub_config.get_all_repos():
        raise SystemExit(f"repository {repo} is not enabled in hub-config.json")
    return mode, repo


def child_env(repo: str) -> dict:
    env = dict(os.environ)
    for scheme, proxy in urllib.request.getproxies().items():
        if scheme in ("http", "https", "all"):
            env[scheme.upper() + "_PROXY"] = proxy
    env.update(
        AUTOLOOP_DEFAULT_REPO=repo,
        GIT_CONFIG_COUNT="1",
        GIT_CONFIG_KEY_0="credential.helper",
        GIT_CONFIG_VALUE_0=f"!{GH} auth git-credential",
    )
    return env


def main(argv: list[str]) -> int:
    mode, repo = parse_args(argv)
    env = child_env(repo)
    if mode == "poll":
        r = subprocess.run(
            [GH, "api", f"repos/{repo}/contents/ops/delivery.json?ref=main"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if r.returncode:
            try:
                missing = json.loads(r.stdout).get("status") == "404"
            except ValueError:
                missing = False
            if missing:
                print(f"等待引导 PR：{repo} 的 main 尚无 ops/delivery.json，本轮不派交付任务。")
                return 0
            sys.stderr.write(r.stderr)
            return r.returncode
    entry = APP / "poll.ts" if mode == "poll" else hub_config.ROOT / "bin/delivery-autofix.ts"
    return subprocess.run([NODE, "--disable-warning=ExperimentalWarning", str(entry), repo], env=env).returncode


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
