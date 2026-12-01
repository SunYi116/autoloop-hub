"""Read only the Codex account's numeric quota windows."""
import json
from pathlib import Path
import subprocess
import threading
import time

_LOCK = threading.Lock()
_snapshot = None
_last_attempt = 0


def read_codex():
    messages = (
        {'id': 1, 'method': 'initialize', 'params': {'clientInfo': {
            'name': 'autoloop_dashboard', 'title': 'Autoloop Dashboard', 'version': '1.0'}}},
        {'method': 'initialized'},
        {'id': 2, 'method': 'account/rateLimits/read'},
    )
    # Keep stdin open while the server replies. The caller enforces the deadline.
    p = subprocess.Popen([str(Path.home()/'.local/bin/codex'), 'app-server', '--listen', 'stdio://'],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         text=True)
    expired = threading.Timer(8, lambda: p.kill() if p.poll() is None else None)
    expired.start()
    try:
        for message in messages:
            p.stdin.write(json.dumps(message)+'\n')
        p.stdin.flush()
        for line in p.stdout:
            message = json.loads(line)
            if message.get('id') != 2:
                continue
            data = message['result']
            limits = data.get('rateLimitsByLimitId') or {'codex': data['rateLimits']}
            rows = []
            for identity, item in limits.items():
                for part in ('primary', 'secondary'):
                    window = item.get(part)
                    if not window or type(window.get('usedPercent')) not in (int, float):
                        continue
                    rows.append(dict(name=item.get('limitName') or identity,
                                     model=item.get('normalModelSlug'), used=window['usedPercent'],
                                     minutes=window.get('windowDurationMins'), resets=window.get('resetsAt')))
            return dict(at=time.time(), windows=rows)
    finally:
        expired.cancel()
        if p.poll() is None:
            p.terminate()
        try:
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        p.stdin.close()
        p.stdout.close()


def codex():
    global _snapshot, _last_attempt
    with _LOCK:
        if time.monotonic() - _last_attempt >= 90 or not _last_attempt:
            _last_attempt = time.monotonic()
            try:
                _snapshot = read_codex() or _snapshot
            except (OSError, ValueError, KeyError, TypeError):
                pass
        if _snapshot is None:
            return {'windows': [], 'at': None, 'stale': True}
        return {**_snapshot, 'stale': time.time()-_snapshot['at'] > 120}
