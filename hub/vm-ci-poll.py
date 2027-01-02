#!/usr/bin/env python3
"""Publish CPU check statuses; run PR code only inside the Linux ephemeral VM."""
import datetime
import shutil
import argparse
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import tempfile
import urllib.request
import uuid

import hub_config

REPO = hub_config.get_default_repo()
REMOTE = hub_config.get_remote_ssh()
GH = hub_config.resolve_cmd('gh', fallback='~/.local/bin/gh')
CONTEXT = 'isolated-vm-cpu'
env = dict(os.environ)
for scheme, proxy in urllib.request.getproxies().items():
    if scheme in ('http', 'https', 'all'):
        env[scheme.upper() + '_PROXY'] = proxy
_GH_CRED = GH.replace('\\', '/')
env.update(GIT_CONFIG_COUNT='3', GIT_CONFIG_KEY_0='credential.helper',
           GIT_CONFIG_VALUE_0=f'!"{_GH_CRED}" auth git-credential',
           GIT_CONFIG_KEY_1='core.hooksPath', GIT_CONFIG_VALUE_1=os.devnull,
           GIT_CONFIG_KEY_2='core.fsmonitor', GIT_CONFIG_VALUE_2='false')

VM_CI = os.path.expanduser('~/agent-ci/bin/vm-ci.py')

def vm_command(archive, repo):
    """The isolated-VM run for one repository: its own check profile, never the default repo's."""
    return [sys.executable, VM_CI, '--archive', str(archive), '--profile', hub_config.vm_profile(repo)]

def target_repo(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', default=hub_config.get_default_repo(), help='owner/name; must be in hub-config repos')
    parser.add_argument('--rerun', type=int, help='rerun the current head of one explicitly selected PR')
    args = parser.parse_args(argv)
    if args.repo not in hub_config.get_all_repos():
        parser.error(f'{args.repo} is not an enabled hub repository')
    return args

def gh(path, body=None):
    argv = [GH, 'api', f'repos/{REPO}/{path}']
    if body is not None:
        argv += ['--method', 'POST', '--input', '-']
    r = sp.run(argv, input=None if body is None else json.dumps(body), env=env,
               text=True, capture_output=True, check=True, timeout=60)
    return json.loads(r.stdout)

def status(sha, state, text):
    gh('statuses/' + sha, {'state': state, 'context': CONTEXT, 'description': text[:140]})

def main(argv=None):
    global REPO
    args = target_repo(argv)
    REPO = args.repo
    prs = gh('pulls?state=open&base=main&per_page=100')
    completed = 0
    for pr in prs:
        if args.rerun is not None and pr['number'] != args.rerun:
            continue
        if not {'deliver', 'ci-vm'}.intersection(label['name'] for label in pr['labels']):
            continue
        if (pr['head'].get('repo') or {}).get('full_name') != REPO:
            continue
        sha = pr['head']['sha']
        previous = next((s for s in gh(f'commits/{sha}/status')['statuses'] if s['context'] == CONTEXT), None)
        if previous and args.rerun != pr['number']:
            if previous['state'] in ('success', 'failure'):
                continue
            prev_desc = str(previous.get('description') or '')
            if not prev_desc.startswith('VM busy;'):
                age = datetime.datetime.now(datetime.timezone.utc) - datetime.datetime.fromisoformat(previous['updated_at'].replace('Z', '+00:00'))
                if age.total_seconds() < 1200:
                    continue
        if completed >= 2:
            break
        remote_file = os.path.expanduser('~/agent-ci/source-') + uuid.uuid4().hex + '.tar'
        status(sha, 'pending', 'Waiting for isolated KVM CPU checks (2 vCPU / 2 GiB)')
        try:
            with tempfile.TemporaryDirectory(prefix='autoloop-vm-ci-') as tmp:
                root = Path(tmp)
                git = ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'core.fsmonitor=false']
                def run(args, **kw):
                    return sp.run(args, env=env, check=True, timeout=120, capture_output=True, **kw)
                run(git + ['init', '--bare', '--template=', str(root / 'objects.git')])
                bare = git + ['--git-dir=' + str(root / 'objects.git')]
                run(bare + ['fetch', '--no-tags', f'https://github.com/{REPO}.git', sha])
                run(bare + ['archive', '--format=tar', '--output=' + str(root / 'source.tar'), sha])
                shutil.copyfile(root / 'source.tar', remote_file)
                r = sp.run(vm_command(remote_file, REPO),
                           env=env, capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=720)
                stdout_lines = [l for l in r.stdout.strip().splitlines() if l.strip()]
                if not stdout_lines and ('BlockingIOError' in r.stderr or 'fcntl.flock' in r.stderr):
                    status(sha, 'pending', 'VM busy; retry next poll')
                    print(f'PR #{pr["number"]} {sha[:12]}: VM busy (lock contention), skipping until next poll')
                    continue
                if not stdout_lines:
                    raise RuntimeError('VM returned empty output')
                receipt = json.loads(stdout_lines[-1])
                exit_code = receipt['exit_code']
                if (r.returncode != exit_code or not receipt['disk_and_keys_removed']
                        or receipt.get('error') or exit_code < 0 or exit_code in (124, 125, 255)):
                    raise RuntimeError('VM execution or cleanup did not complete')
                status(sha, 'success' if exit_code == 0 else 'failure',
                       ('CPU contracts passed; ' if exit_code == 0 else 'CPU contracts failed in guest; ') + receipt['id'])
                print(f'PR #{pr["number"]} {sha[:12]}: ' + json.dumps(receipt))
        except Exception as e:
            status(sha, 'error', 'VM infrastructure error; merge blocked until a successful rerun')
            # Exception strings may contain transport diagnostics; keep logs free of command environments.
            print(f'PR #{pr["number"]}: infrastructure error ({type(e).__name__})')
            raise
        finally:
            Path(remote_file).unlink(missing_ok=True)
        completed += 1
    if not completed:
        print(f'{REPO}：没有新的 PR 提交需要 VM CPU 检查。')

if __name__ == '__main__':
    main()
