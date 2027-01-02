"""Move a pinned development request and its patch over existing SSH (cross-platform)."""

import base64
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
from urllib.request import ProxyHandler, Request, build_opener
import uuid

import hub_config

REPO = hub_config.get_default_repo()
ALLOWED_REPOS = tuple(hub_config.get_all_repos())
EVENT = 'internal.autoloop.claude-develop'
RULE = 'Remote Claude 开发'
MODEL = 'claude-opus-5-5'
EFFORT = 'medium'
PERMISSION_MODE = 'auto'
PROFILE = {'model': MODEL, 'effort': EFFORT, 'permission_mode': PERMISSION_MODE}
LEGACY_PROFILE = {'model': 'claude-sonnet-4-6', 'effort': None, 'permission_mode': 'acceptEdits'}
MAX_PATCH = 200_000
MAX_TRANSFER = 300_000
HOME = hub_config.ROOT
REMOTE_SSH = hub_config.get_remote_ssh()
SSH_BIN = hub_config.resolve_cmd('ssh')
SSH = [SSH_BIN, '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
       '-o', 'ConnectTimeout=8', REMOTE_SSH]


class BridgeFailure(RuntimeError):
    def __init__(self, kind, message):
        self.kind = kind
        super().__init__(message)


def hub(path, body=None):
    source = json.loads((HOME / 'config.json').read_text(encoding='utf-8'))['source']
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode()
    req = Request('http://127.0.0.1:3350/v1/events' + path, data=data,
                  headers={'Authorization': 'Bearer ' + source['key'],
                           'Content-Type': 'application/json'})
    with build_opener(ProxyHandler({})).open(req, timeout=8) as response:
        return json.load(response)


def run_remote(root, task, base, prompt, wait=1380):
    ticket = uuid.uuid4().hex
    exchange = root / 'claude-exchange' / ticket
    exchange.parent.mkdir(mode=0o700, exist_ok=True)
    exchange.mkdir(mode=0o700)
    (exchange / 'request.json').write_text(json.dumps(
        {'repo': task['repo'], 'mode': task['kind'], 'base': base, 'prompt': prompt,
         'expires': time.time()+wait, 'timeout_s': int(wait),
         'profile': PROFILE, 'task': task['id']},
        ensure_ascii=False), encoding='utf-8')
    import shutil as _shutil
    try:
        response = hub('', {'id': ticket, 'type': EVENT, 'subject': ticket,
                            'summary': 'Mac Claude 开发 · ' + task['id']})
        if RULE not in response.get('routed', []) or RULE in response.get('paused', []):
            raise BridgeFailure('claude_worker', 'Mac Claude 开发入口不可用。')
        event = int(response['event'])
        deadline = time.monotonic() + wait
        result = exchange / 'result.json'

        def _parse_result_file():
            data = json.loads(result.read_text(encoding='utf-8'))
            if data.get('base') != base:
                raise BridgeFailure('workspace', 'Claude 回传基线与任务不一致。')
            if data.get('failure'):
                kind = data['failure']
                if kind not in ('claude_login', 'claude_limit', 'claude_worker', 'scope'):
                    kind = 'claude_worker'
                raise BridgeFailure(kind, 'Mac Claude 开发未完成。')
            if task['kind'] == 'plan':
                if data.get('patch') or not isinstance(data.get('report'), str):
                    raise BridgeFailure('scope', '只读分析回执异常。')
                return b'', data['report'], data.get('usage')
            patch = base64.b64decode(data['patch'], validate=True)
            if not 0 < len(patch) <= MAX_PATCH:
                raise BridgeFailure('scope', '候选差异为空或超过 200 KB。')
            if not isinstance(data.get('report'), str):
                raise BridgeFailure('claude_worker', 'Claude 回执格式不正确。')
            return patch, data['report'], data.get('usage')

        while time.monotonic() < deadline:
            if result.is_file():
                return _parse_result_file()
            runs = hub('/' + str(event))['runs']
            if runs and runs[-1].get('finishedAt') is not None and not result.is_file():
                break
            time.sleep(3)
        if result.is_file():
            return _parse_result_file()
        raise BridgeFailure('claude_worker', 'Mac Claude 未在时限内回传候选。')
    finally:
        _shutil.rmtree(exchange, ignore_errors=True)


def exchange_call(action, ticket, payload=None):
    # Use double-quoted $HOME so remote POSIX shell expands the remote user's home directory
    command = f'python3 "$HOME/.agent-autoloop/bin/claude_bridge.py" {shlex.quote(action)} {shlex.quote(ticket)}'
    return subprocess.run(SSH + [command], input=payload, capture_output=True,
                          timeout=20, check=True).stdout


def serve(action, ticket, *, directory='claude-exchange'):
    if not re.fullmatch(r'[a-f0-9]{32}', ticket):
        raise ValueError('Invalid exchange ticket')
    task_home = Path(os.environ.get('AUTOLOOP_TASK_HOME', str(HOME / 'tasks')))
    exchange = task_home / directory / ticket
    request = exchange / 'request.json'
    if not request.is_file() or exchange.is_symlink():
        raise ValueError('Unknown exchange ticket')
    if action == 'take':
        data = request.read_bytes()
        if json.loads(data)['expires'] <= time.time():
            raise ValueError('Development ticket expired')
        (exchange / 'claimed').mkdir(mode=0o700)
        sys.stdout.buffer.write(data)
    elif action == 'put':
        if not (exchange / 'claimed').is_dir():
            raise ValueError('Exchange has not been claimed')
        data = sys.stdin.buffer.read(MAX_TRANSFER + 1)
        if len(data) > MAX_TRANSFER:
            raise ValueError('Result exceeds transfer limit')
        target = exchange / 'result.json'
        if target.exists():
            raise FileExistsError('Result already submitted')
        tmp_path = exchange / f'.result.{os.getpid()}.{time.time_ns()}.tmp'
        tmp_path.write_bytes(data)
        try:
            os.replace(tmp_path, target)
        except OSError:
            tmp_path.unlink(missing_ok=True)
            raise
    else:
        raise ValueError('Unknown exchange action')


def mac_develop(request):
    base = request['base']
    if request['repo'] not in ALLOWED_REPOS or not re.fullmatch(r'[a-f0-9]{40}', base):
        raise ValueError('Invalid repository or base')
    # Tickets already issued before the profile change keep their original settings.
    profile = request.get('profile', LEGACY_PROFILE)
    if profile not in (PROFILE, LEGACY_PROFILE):
        raise ValueError('Unexpected development profile')
    git_bin = hub_config.resolve_cmd('git')
    gh_bin = hub_config.resolve_cmd('gh')
    git = [git_bin, '-c', f'core.hooksPath={os.devnull}', '-c', 'core.fsmonitor=false',
           '-c', 'credential.helper=', '-c',
           f'credential.helper=!{gh_bin} auth git-credential']
    env = dict(os.environ, GIT_LFS_SKIP_SMUDGE='1', GIT_TERMINAL_PROMPT='0', GH_PROMPT_DISABLED='1')

    def run(args, cwd, timeout=30):
        return subprocess.run(git + args, cwd=cwd, env=env, check=True,
                              capture_output=True, timeout=timeout).stdout

    identity = request.get('task') or request.get('_ticket')
    if not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', identity):
        raise ValueError('Invalid workspace identity')
    parent = HOME / 'claude-workspaces'
    parent.mkdir(mode=0o700, exist_ok=True)
    repo = parent / identity
    if repo.is_symlink():
        raise ValueError('Workspace symlink is not allowed')
    repo.mkdir(mode=0o700, exist_ok=True)
    # Fetch the pinned source already present on the hub through existing SSH.
    # A failed initial fetch has no HEAD and is safe to resume only with no working files.
    if not (repo / '.git').exists():
        run(['init', '--template='], repo)
    head = subprocess.run(git + ['rev-parse', '--verify', 'HEAD'], cwd=repo,
                          env=env, capture_output=True, timeout=15)
    if head.returncode:
        if any(path.name != '.git' for path in repo.iterdir()):
            raise ValueError('Uninitialized workspace contains files; inspect before retry')
        task = request.get('task')
        if task and REMOTE_SSH and re.fullmatch(r'[A-Za-z0-9_-]{1,80}', task):
            source = (f'ssh://{REMOTE_SSH}/~/.agent-autoloop/tasks/work/'
                      + task + '/repo')
            env['GIT_SSH_COMMAND'] = shlex.join(SSH[:-1])
        else:
            source = 'https://github.com/' + request['repo'] + '.git'
        run(['fetch', '--depth=1', '--no-tags', source, base], repo, 180)
        run(['checkout', '--detach', base], repo, 35)
    elif head.stdout.decode().strip() != base:
        raise ValueError('Preserved workspace base changed')
    if isinstance(request.get('timeout_s'), (int, float)) and request['timeout_s'] > 0:
        seconds_left = int(request['timeout_s'])
    else:
        seconds_left = int(request['expires'] - time.time())
    if seconds_left <= 15:
        return {'failure': 'claude_worker'}
    claude = str(Path.home() / '.local/bin/claude')
    effort = ['--effort', profile['effort']] if profile['effort'] else []
    analysis = request.get('mode') == 'plan'
    prompt = request['prompt']
    if run(['status', '--porcelain'], repo):
        prompt += ('\nThis task has preserved in-scope partial edits from an interrupted attempt. '
                   'Inspect and finish those edits. Preserve original task scope and evidence.')
    logs = repo.parent / (identity + '-logs')
    if logs.is_symlink():
        raise ValueError('Diagnostic symlink is not allowed')
    logs.mkdir(mode=0o700, exist_ok=True)
    stamp = str(time.time_ns())
    stdout = logs / (stamp + '.stdout')
    stderr = logs / (stamp + '.stderr')
    metadata = logs / (stamp + '.json')
    started = time.time()
    try:
        with stdout.open('w', encoding='utf-8') as out, stderr.open('w', encoding='utf-8') as err:
            proc = subprocess.run(
                [claude, '-p', '--model', profile['model'], *effort, '--output-format', 'json',
                 '--restricted', '--safe-mode', '--strict-mcp-config',
                 '--mcp-config', '{"mcpServers":{}}', '--tools',
                 'Read,Glob,Grep' if analysis else 'Read,Glob,Grep,Edit,Write',
                 '--permission-mode', profile['permission_mode'], '--max-turns', '30',
                 '--no-session-persistence'],
                cwd=repo, input=prompt, text=True, encoding='utf-8', errors='replace', stdout=out, stderr=err,
                timeout=min(1200, seconds_left-15))
    except subprocess.TimeoutExpired:
        metadata.write_text(json.dumps({'started': started, 'ended': time.time(),
                                        'stage': 'model_timeout', 'workspace_preserved': True}))
        return {'failure': 'claude_worker', 'stage': 'model_timeout',
                'workspace_preserved': True}
    metadata.write_text(json.dumps({'started': started, 'ended': time.time(),
                                    'returncode': proc.returncode, 'workspace_preserved': True}))
    output = stdout.read_text(encoding='utf-8')
    errors = stderr.read_text(encoding='utf-8')
    try:
        result = json.loads(output)
    except ValueError:
        result = {}
    if proc.returncode or result.get('is_error') or result.get('subtype') != 'success':
        diagnostic = str(result.get('result', '')) + ' ' + errors
        if re.search(r'rate limit|usage limit|limit reached|429|out of extra usage|hit your limit', diagnostic, re.I):
            return {'failure': 'claude_limit'}
        if re.search(r'not logged in|log in|auth(?:entication|orization)|401|403', diagnostic, re.I):
            return {'failure': 'claude_login'}
        return {'failure': 'claude_worker'}
    reported_models = result.get('modelUsage') or {}
    if reported_models and profile['model'] not in reported_models:
        return {'failure': 'claude_worker'}
    if analysis:
        if run(['status', '--porcelain'], repo):
            return {'failure': 'scope'}
        usage = result.get('usage') or {}
        return {'patch': '', 'report': str(result.get('result', ''))[:12000],
                'usage': {'input': usage.get('input_tokens'), 'output': usage.get('output_tokens')}}
    run(['add', '-A', '--', '.'], repo)
    staged_paths = [
        p.decode('utf-8', errors='replace')
        for p in run(['diff', '--cached', '--name-only', '-z', base, '--'], repo).split(b'\0')
        if p
    ]
    if not staged_paths or any(not hub_config.path_allowed(request['repo'], p) for p in staged_paths):
        return {'failure': 'scope'}
    patch = run(['diff', '--cached', '--no-ext-diff', '--no-renames', '--binary', base, '--'], repo)
    if not patch or len(patch) > MAX_PATCH:
        return {'failure': 'scope'}
    usage = result.get('usage') or {}
    return {'patch': base64.b64encode(patch).decode(), 'report': str(result.get('result', ''))[:3500],
            'usage': {'input': usage.get('input_tokens'), 'output': usage.get('output_tokens')}}


def mac_main():
    context = json.loads(Path(os.environ['AGENT_AUTOLOOP_CONTEXT']).read_text(encoding='utf-8'))
    event, = context['events']
    ticket = event['subject']
    if event['source'] != 'local' or event['type'] != EVENT or event['id'] != ticket:
        raise ValueError('Unexpected development event')
    if not re.fullmatch(r'[a-f0-9]{32}', ticket):
        raise ValueError('Invalid development ticket')
    request = json.loads(exchange_call('take', ticket))
    request['_ticket'] = ticket
    try:
        result = mac_develop(request)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        logs = HOME / 'claude-workspaces' / (ticket + '-bridge-logs')
        logs.mkdir(mode=0o700, parents=True, exist_ok=True)
        details = {'exception': type(error).__name__, 'at': time.time()}
        if isinstance(error, subprocess.TimeoutExpired):
            details.update(stage='bootstrap_timeout', timeout=error.timeout)
        if isinstance(error, (subprocess.TimeoutExpired, subprocess.CalledProcessError)):
            for key in ('stdout', 'stderr'):
                value = getattr(error, key, None)
                if value:
                    (logs / key).write_bytes(value if isinstance(value, bytes) else value.encode())
        (logs / 'error.json').write_text(json.dumps(details), encoding='utf-8')
        result = {'failure': 'claude_worker', 'stage': details.get('stage', 'bootstrap_error'),
                  'exception': details['exception']}

    result['base'] = request['base']
    exchange_call('put', ticket, json.dumps(result, ensure_ascii=False).encode())
    print('已回传 Mac Claude 开发结果。')


if __name__ == '__main__':
    if sys.argv[1:] == ['mac']:
        mac_main()
    else:
        serve(*sys.argv[1:])
