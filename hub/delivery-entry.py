#!/usr/bin/env python3
"""Launch the bundled delivery plugin with the Mac's existing GitHub login and system proxy."""
import json
import os
from pathlib import Path
import subprocess
import sys
import urllib.request

REPO = '<your-github>/<your-repo>'
HOME_DIR = Path.home()
APP = HOME_DIR / '.agent-autoloop/app/plugins/delivery'
NODE = HOME_DIR / '.local/share/agent-autoloop-runtime/node-v24.22.2-linux-x64/bin/node'
env = dict(os.environ)
env['PATH'] = os.path.expanduser('~/.local/bin') + ':/usr/bin:/bin:/usr/sbin:/sbin'
for scheme, proxy in urllib.request.getproxies().items():
    if scheme in ('http', 'https', 'all'):
        env[scheme.upper() + '_PROXY'] = proxy
env.update(GIT_CONFIG_COUNT='1', GIT_CONFIG_KEY_0='credential.helper',
           GIT_CONFIG_VALUE_0='!$HOME/.local/bin/gh auth git-credential')
mode = sys.argv[1]
if mode not in ('poll', 'deliver'):
    raise SystemExit('expected poll or deliver')
if mode == 'poll':
    r = subprocess.run([os.path.expanduser('~/.local/bin/gh'), 'api', f'repos/{REPO}/contents/ops/delivery.json?ref=main'],
                       env=env, capture_output=True, text=True, timeout=60)
    if r.returncode:
        try:
            missing = json.loads(r.stdout).get('status') == '404'
        except ValueError:
            missing = False
        if missing:
            print('等待引导 PR：main 尚无 ops/delivery.json，本轮不派交付任务。')
            raise SystemExit(0)
        sys.stderr.write(r.stderr)
        raise SystemExit(r.returncode)
entry = APP / 'poll.ts' if mode == 'poll' else HOME_DIR / '.agent-autoloop/bin/delivery-autofix.ts'
os.execve(str(NODE), [str(NODE), '--disable-warning=ExperimentalWarning', str(entry), REPO], env)
