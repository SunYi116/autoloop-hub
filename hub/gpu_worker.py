#!/usr/bin/env python3
"""GPU experiment lane for the task ledger.

Cron runs this every two minutes. One process at a time holds the GPU lease
(hub-config `gpu_lease`, default locks/gpu.lock) for the whole run, so experiments
never overlap on the GPU. Hand-launched GPU jobs must take the same lease:
    flock -n ~/.agent-autoloop/locks/gpu.lock <command>

Runners are configured, not hard-coded: hub-config `experiment_runners` maps a
spec.runner name to a script. GPU hosts to probe live in experiments/hosts.json
(see configs/gpu-hosts.example.json).

A tick:
  1. takes the lease, or exits if another run holds it;
  2. marks experiment tasks left 'running' by a dead runner as blocked;
  3. picks the next ready experiment whose repository has an active owner
     approval decision (id starting with 'gpu-lane-');
  4. waits until both GPUs show no compute process, then claims the task;
  5. runs the task's runner, stopping it if the task leaves 'running';
  6. records the runner's receipt: 'review' on success, 'blocked' otherwise.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from contextlib import closing

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hub_config  # noqa: E402
import tasks  # noqa: E402

AUTO = hub_config.ROOT
LOCK = AUTO / str(hub_config.load_hub_config().get('gpu_lease') or 'locks/gpu.lock')
EXPERIMENTS = AUTO / 'experiments'
HOSTS = EXPERIMENTS / 'hosts.json'


def runners() -> dict:
    """spec.runner name -> script, from hub-config `experiment_runners` (relative paths are under the hub home)."""
    configured = hub_config.load_hub_config().get('experiment_runners') or {}
    return {str(name): (AUTO / Path(str(path)).expanduser()) for name, path in configured.items()}


def stop(proc, *, force=False) -> None:
    """Stop the runner and its children: the process group on POSIX, the process elsewhere."""
    if hasattr(os, 'killpg'):
        os.killpg(proc.pid, signal.SIGKILL if force else signal.SIGTERM)
    elif force:
        proc.kill()
    else:
        proc.terminate()
APPROVAL_PREFIX = 'gpu-lane-'
POLL_S = 30
IDLE_CHECKS = 2
DEFAULT_TIMEOUT_S = 6 * 3600


def log(message: str) -> None:
    print(time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), message, flush=True)


def approved(db, repo: str) -> bool:
    return any(d['id'].startswith(APPROVAL_PREFIX) for d in tasks.decisions(db, repo))


def gpu_processes() -> list[str] | None:
    """Compute processes on the edge GPU and the fleet host GPU; None if unreachable."""
    hosts = json.loads(HOSTS.read_text(encoding='utf-8'))
    query = ['nvidia-smi', '--query-compute-apps=pid,process_name', '--format=csv,noheader']
    found: list[str] = []
    for name, host in hosts['gpus'].items():
        try:
            out = subprocess.run([*host.get('ssh', []), *query], capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if out.returncode != 0:
            return None
        found += [f'{name}:{line.strip()}' for line in out.stdout.splitlines() if line.strip()]
    return found


def recover_orphans(db) -> list[str]:
    """Only called while holding the lease, so any running experiment has no live runner."""
    ids = [r['id'] for r in db.execute("SELECT id FROM tasks WHERE state='running' AND kind='experiment'")]
    for identity in ids:
        receipt = EXPERIMENTS / identity / 'receipt.json'
        result = json.loads(receipt.read_text(encoding='utf-8')) if receipt.exists() else {}
        result.setdefault('next', 'Inspect the experiment folder, then retry; finished arms are skipped.')
        tasks.finish(db, identity, 'blocked', result, 'GPU runner exited without a final receipt')
        log(f'recovered orphan {identity}')
    return ids


def next_candidate(db):
    """Peek at the task claim() would take, without claiming it."""
    seen = []
    db.execute('BEGIN')
    try:
        for row in db.execute("SELECT * FROM tasks WHERE state='ready' AND kind='experiment' ORDER BY priority,created,id"):
            deps = [db.execute('SELECT state FROM tasks WHERE id=?', (x,)).fetchone()[0]
                    for x in json.loads(row['dependencies'])]
            if all(x == 'done' for x in deps) and approved(db, row['repo']):
                seen.append(dict(row))
                break
    finally:
        db.commit()
    return seen[0] if seen else None


def run_task(db, task: dict) -> None:
    identity = task['id']
    spec = json.loads(task['spec'] or '{}')
    runner = runners().get(spec.get('runner'))
    folder = EXPERIMENTS / identity
    folder.mkdir(parents=True, exist_ok=True)
    if runner is None or not runner.exists():
        tasks.finish(db, identity, 'blocked', {}, f'Unknown experiment runner: {spec.get("runner")!r}')
        return
    (folder / 'spec.json').write_text(json.dumps(spec, indent=2) + '\n')
    timeout_s = int(spec.get('timeout_s', DEFAULT_TIMEOUT_S))
    started = time.time()
    with (folder / 'runner.log').open('ab') as out:
        proc = subprocess.Popen([sys.executable, str(runner), '--task', identity, '--spec', str(folder / 'spec.json'),
                                 '--workdir', str(folder)], stdout=out, stderr=subprocess.STDOUT,
                                start_new_session=True)
    (folder / 'runner.pid').write_text(str(proc.pid))
    log(f'started {identity} runner pid={proc.pid}')
    stopped = ''
    while proc.poll() is None:
        time.sleep(POLL_S)
        state = db.execute('SELECT state FROM tasks WHERE id=?', (identity,)).fetchone()[0]
        if state != 'running':
            stopped = f'task moved to {state}'
        elif time.time() - started > timeout_s:
            stopped = f'timeout after {timeout_s}s'
        if stopped:
            stop(proc)
            try:
                proc.wait(timeout=120)
            except subprocess.TimeoutExpired:
                stop(proc, force=True)
                proc.wait()
    receipt_path = folder / 'receipt.json'
    receipt = json.loads(receipt_path.read_text(encoding='utf-8')) if receipt_path.exists() else {}
    receipt['wall_s'] = round(time.time() - started)
    if db.execute('SELECT state FROM tasks WHERE id=?', (identity,)).fetchone()[0] != 'running':
        log(f'{identity} left running ({stopped}); runner stopped')
        return
    if stopped or proc.returncode != 0 or receipt.get('status') != 'ok':
        error = stopped or receipt.get('error') or f'runner exit code {proc.returncode}'
        receipt.setdefault('next', 'Inspect the experiment folder, then retry; finished arms are skipped.')
        tasks.finish(db, identity, 'blocked', receipt, error)
        log(f'{identity} blocked: {error}')
    else:
        receipt.setdefault('next', 'Review the arms, then archive the results in a results PR.')
        tasks.finish(db, identity, 'review', receipt)
        log(f'{identity} finished; awaiting review')


def tick(*, gpu_check=gpu_processes, sleep=time.sleep) -> str:
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with LOCK.open('a+b') as lease, closing(tasks.connect()) as db:
        try:
            hub_config.acquire_lock(lease, blocking=False)
        except BlockingIOError:
            return 'lease held'
        recover_orphans(db)
        task = next_candidate(db)
        if task is None:
            return 'idle'
        for attempt in range(IDLE_CHECKS):
            busy = gpu_check()
            if busy is None:
                return 'gpu unreachable'
            if busy:
                log(f'gpu busy, {task["id"]} waits: {busy[:4]}')
                return 'gpu busy'
            if attempt + 1 < IDLE_CHECKS:
                sleep(10)
        claimed = tasks.claim(db, kind='experiment', accept=lambda row: approved(db, row['repo']))
        if claimed is None:
            return 'nothing claimable'
        run_task(db, claimed)
        return 'ran ' + claimed['id']


if __name__ == '__main__':
    log(tick())
