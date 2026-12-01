#!/usr/bin/env python3
"""Launch the bundled delivery plugin with existing GitHub login and system proxy (Windows / macOS / Linux)."""
from __future__ import annotations
import json
import os
from pathlib import Path
import subprocess
import sys
import urllib.request

import hub_config

REPO = hub_config.get_default_repo()
HOME_DIR = Path.home()
APP = hub_config.ROOT / "app/plugins/delivery"
GH = hub_config.resolve_cmd("gh", fallback="~/.local/bin/gh")
NODE = hub_config.resolve_cmd("node", env_var="AUTOLOOP_NODE_BIN")

env = dict(os.environ)
for scheme, proxy in urllib.request.getproxies().items():
    if scheme in ("http", "https", "all"):
        env[scheme.upper() + "_PROXY"] = proxy
env.update(
    GIT_CONFIG_COUNT="1",
    GIT_CONFIG_KEY_0="credential.helper",
    GIT_CONFIG_VALUE_0=f"!{GH} auth git-credential",
)

mode = sys.argv[1] if len(sys.argv) > 1 else ""
if mode not in ("poll", "deliver"):
    raise SystemExit("expected poll or deliver")
if mode == "poll":
    r = subprocess.run(
        [GH, "api", f"repos/{REPO}/contents/ops/delivery.json?ref=main"],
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
            print("等待引导 PR：main 尚无 ops/delivery.json，本轮不派交付任务。")
            raise SystemExit(0)
        sys.stderr.write(r.stderr)
        raise SystemExit(r.returncode)

entry = APP / "poll.ts" if mode == "poll" else hub_config.ROOT / "bin/delivery-autofix.ts"
raise SystemExit(
    subprocess.run([NODE, "--disable-warning=ExperimentalWarning", str(entry), REPO], env=env).returncode
)
