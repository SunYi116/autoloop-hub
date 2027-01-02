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
import re
import shutil
import signal
import subprocess
import sys
import time
from contextlib import closing, contextmanager

sys.path.insert(0, str(Path(__file__).resolve().parent))
import hub_config  # noqa: E402
import tasks  # noqa: E402

AUTO = hub_config.ROOT
LOCK: Path | None = None
EXPERIMENTS = AUTO / 'experiments'
HOSTS = EXPERIMENTS / 'hosts.json'


def resolve_lock() -> Path:
    """Return the configured GPU lease path; fail loudly if gpu_lease is unset."""
    if LOCK is not None:
        return LOCK
    raw = os.environ.get('AUTOLOOP_GPU_LEASE') or hub_config.load_hub_config().get('gpu_lease')
    if not raw or not str(raw).strip():
        raise RuntimeError('gpu_lease must be configured in hub-config.json (e.g. locks/gpu-3090.lock)')
    return AUTO / str(raw).strip()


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
DEFAULT_MIN_DISK_GB = 15
DEFAULT_MIN_RAM_GB = 2.0
PROTECTED_REVIEW_TOKENS = ('final', 'heldout', 'blind', 'g3', 'gate')
_SYSTEMD_UNIT_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.@-]*\.service$')


def _parse_meminfo_avail_gb(text: str) -> float | None:
    for line in (text or '').splitlines():
        if line.startswith('MemAvailable:'):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1]) / (1024.0 * 1024.0)
    return None


def _check_ram_avail_gb(ssh: list[str]) -> float | None:
    if not ssh:
        meminfo = Path('/proc/meminfo')
        if not meminfo.is_file():
            return None
        try:
            return _parse_meminfo_avail_gb(meminfo.read_text(encoding='utf-8', errors='replace'))
        except OSError:
            return None
    try:
        out = subprocess.run(
            [*ssh, "awk '/^MemAvailable:/ {print $2}' /proc/meminfo 2>/dev/null || true"],
            capture_output=True, text=True, timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode == 0:
        val = (out.stdout or '').strip().splitlines()
        if val and val[-1].strip().isdigit():
            return int(val[-1].strip()) / (1024.0 * 1024.0)
    return None


def _safe_float(val, default: float) -> float:
    if val is None:
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


@contextmanager
def yield_gpu_services(services: list[str] | None = None):
    """Pause configured user systemd services (e.g. persistent Chrome) during a GPU run and restore in finally."""
    if services is None:
        raw = hub_config.housekeeper_config().get('gpu_yield_services') or []
        services = [str(s).strip() for s in raw if isinstance(s, str)]
    valid = [s for s in services if _SYSTEMD_UNIT_RE.match(s)]
    paused: list[str] = []
    can_manage = bool(valid) and sys.platform.startswith('linux') and shutil.which('systemctl') is not None
    try:
        if can_manage:
            for svc in valid:
                try:
                    chk = subprocess.run(
                        ['systemctl', '--user', 'is-active', '--quiet', '--', svc],
                        capture_output=True, text=True, timeout=10,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    continue
                if chk.returncode != 0:
                    continue
                try:
                    res = subprocess.run(
                        ['systemctl', '--user', 'stop', '--', svc],
                        capture_output=True, text=True, timeout=20,
                    )
                    if res.returncode == 0:
                        paused.append(svc)
                except (OSError, subprocess.TimeoutExpired):
                    continue
            if paused:
                log(f'paused non-critical services for GPU run: {", ".join(paused)}')
        yield paused
    finally:
        restored: list[str] = []
        failed_restore: list[str] = []
        for svc in reversed(paused):
            try:
                res = subprocess.run(
                    ['systemctl', '--user', 'start', '--', svc],
                    capture_output=True, text=True, timeout=20,
                )
                if res.returncode == 0:
                    restored.append(svc)
                else:
                    failed_restore.append(svc)
            except (OSError, subprocess.TimeoutExpired):
                failed_restore.append(svc)
        if restored:
            log(f'restored paused services after GPU run: {", ".join(restored)}')
        if failed_restore:
            log(f'WARNING: failed to restore paused services after GPU run: {", ".join(failed_restore)}')


def should_auto_accept(task: dict, spec: dict, receipt: dict) -> bool:
    """Auto-accept clean routine runs (smoke/extract or explicit auto_accept=True); keep final/heldout/G3 in review."""
    if receipt.get('status') != 'ok':
        return False
    if spec.get('auto_accept') is False:
        return False
    arms = receipt.get('arms') or {}
    if isinstance(arms, dict):
        for arm in arms.values():
            if isinstance(arm, dict) and int(arm.get('disconnected') or 0) > 0:
                return False
    # Redline & protected review tokens ALWAYS require owner review, even if spec.auto_accept=True.
    tid = str(task.get('id') or '').lower()
    if any(tok in tid for tok in PROTECTED_REVIEW_TOKENS):
        return False
    try:
        import experiment_dag  # noqa: E402
        if experiment_dag.is_redline_experiment_stage({**task, 'spec': spec}):
            return False
    except Exception:
        pass
    if spec.get('auto_accept') is True:
        return True
    mode = str(spec.get('mode') or '').lower()
    return mode in ('extract_prefixes', 'smoke') or 'smoke' in tid


def run_preflight(spec: dict, *, hosts_path: Path | None = None) -> str | None:
    """Fast pre-launch check on target GPU host: disk free space and optional Python imports."""
    hp = HOSTS if hosts_path is None else hosts_path
    if not hp.exists():
        return None
    try:
        hosts = json.loads(hp.read_text(encoding='utf-8'))
    except Exception:
        return None
    min_gb = float(spec.get('min_disk_gb', DEFAULT_MIN_DISK_GB))
    if min_gb > 0:
        for name, host in (hosts.get('gpus') or {}).items():
            ssh = list(host.get('ssh') or [])
            try:
                out = subprocess.run(
                    [*ssh, 'df -BG --output=avail /home 2>/dev/null || df -BG --output=avail /'] if ssh
                    else ['sh', '-c', 'df -BG --output=avail /home 2>/dev/null || df -BG --output=avail /'],
                    capture_output=True, text=True, timeout=20,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue
            if out.returncode == 0:
                lines = [ln.strip() for ln in out.stdout.splitlines() if ln.strip()]
                if len(lines) >= 2 and lines[-1].rstrip('G').isdigit():
                    avail_gb = float(lines[-1].rstrip('G'))
                    if avail_gb < min_gb:
                        return f'preflight: low disk space on {name} ({avail_gb:.0f}GB < {min_gb:.0f}GB)'
    min_ram_gb = _safe_float(spec.get('min_ram_gb'), DEFAULT_MIN_RAM_GB)
    if min_ram_gb > 0:
        for name, host in (hosts.get('gpus') or {}).items():
            ssh = list(host.get('ssh') or [])
            avail_ram = _check_ram_avail_gb(ssh)
            if avail_ram is not None and avail_ram < min_ram_gb:
                return f'preflight: low available RAM on {name} ({avail_ram:.1f}GB < {min_ram_gb:.1f}GB)'
    runner_key = str(spec.get('runner') or '').replace('-', '_')
    rcfg = hosts.get(runner_key) or {}
    imports = list(spec.get('preflight_imports') or rcfg.get('preflight_imports') or [])
    if imports:
        py = rcfg.get('remote_python')
        ssh = list(rcfg.get('ssh') or [])
        if not ssh:
            for host in (hosts.get('gpus') or {}).values():
                cand_ssh = list(host.get('ssh') or []) if isinstance(host, dict) else []
                if cand_ssh:
                    ssh = cand_ssh
                    break
        if py and ssh:
            py_paths: list[str] = []
            if rcfg.get('remote_vendor'):
                py_paths.append(str(rcfg['remote_vendor']))
            if rcfg.get('remote_base'):
                py_paths.append(f"{rcfg['remote_base']}/eval_pkgs")
            env_parts: list[str] = []
            if py_paths:
                env_parts.append(f"PYTHONPATH={':'.join(py_paths)}:$PYTHONPATH")
            if rcfg.get('remote_ld_library_path'):
                env_parts.append(f"LD_LIBRARY_PATH={rcfg['remote_ld_library_path']}:$LD_LIBRARY_PATH")
            env_prefix = (' '.join(env_parts) + ' ') if env_parts else ''
            check_py = '; '.join(f'import {m}' for m in imports)
            try:
                res = subprocess.run(
                    [*ssh, f"{env_prefix}{py} -c {json.dumps(check_py)}"],
                    capture_output=True, text=True, timeout=30,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                return f'preflight: import check failed to run ({exc})'
            if res.returncode != 0:
                err_tail = (res.stderr or res.stdout or '').strip().splitlines()[-1:]
                return f'preflight: missing Python dependency ({imports}): {" ".join(err_tail)}'
    return None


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


def _kill_pid_group(pid: int) -> None:
    """Terminate a lingering runner process group (POSIX) or process."""
    if pid <= 0:
        return
    try:
        if hasattr(os, 'killpg'):
            os.killpg(pid, signal.SIGTERM)
        else:
            os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        return
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        except OSError:
            return
        time.sleep(0.2)
    try:
        if hasattr(os, 'killpg'):
            os.killpg(pid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _kill_remote_pid(remote_pid_file: Path) -> None:
    """Terminate a recorded remote GPU process and confirm exit before releasing lease."""
    if not remote_pid_file.exists():
        return
    try:
        info = json.loads(remote_pid_file.read_text(encoding='utf-8'))
        ssh = info.get('ssh') or []
        pid = int(info.get('pid') or 0)
        if pid > 0:
            cmd = f'kill -TERM {pid} 2>/dev/null || true; sleep 2; kill -0 {pid} 2>/dev/null && kill -KILL {pid} 2>/dev/null || true'
            subprocess.run([*ssh, cmd] if ssh else ['sh', '-c', cmd], capture_output=True, text=True, timeout=30)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    finally:
        remote_pid_file.unlink(missing_ok=True)


def recover_orphans(db) -> list[str]:
    """Only called while holding the lease, so any running experiment has no live worker."""
    ids = [r['id'] for r in db.execute("SELECT id FROM tasks WHERE state='running' AND kind='experiment'")]
    for identity in ids:
        folder = EXPERIMENTS / identity
        pid_file = folder / 'runner.pid'
        if pid_file.exists():
            try:
                _kill_pid_group(int(pid_file.read_text(encoding='utf-8').strip()))
            except ValueError:
                pass
            pid_file.unlink(missing_ok=True)
        _kill_remote_pid(folder / 'remote_pid.json')
        receipt = folder / 'receipt.json'
        if receipt.exists():
            try:
                result = json.loads(receipt.read_text(encoding='utf-8'))
                if not isinstance(result, dict):
                    result = {'status': 'failed', 'error': 'corrupt receipt.json'}
            except (OSError, json.JSONDecodeError):
                result = {'status': 'failed', 'error': 'corrupt receipt.json'}
        else:
            result = {}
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
            if not tasks.not_yet(row) and all(x == 'done' for x in deps) and approved(db, row['repo']):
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
    with yield_gpu_services():
        preflight_err = run_preflight(spec)
        if preflight_err:
            tasks.finish(db, identity, 'blocked', {'status': 'failed', 'error': preflight_err}, preflight_err)
            log(f'{identity} blocked: {preflight_err}')
            return
        (folder / 'spec.json').write_text(json.dumps(spec, indent=2) + '\n')
        timeout_s = int(spec.get('timeout_s', DEFAULT_TIMEOUT_S))
        started = time.time()
        with (folder / 'runner.log').open('ab') as out:
            proc = subprocess.Popen([sys.executable, str(runner), '--task', identity, '--spec', str(folder / 'spec.json'),
                                     '--workdir', str(folder)], stdout=out, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        (folder / 'runner.pid').write_text(str(proc.pid), encoding='utf-8')
        log(f'started {identity} runner pid={proc.pid}')
        stopped = ''
        try:
            while proc.poll() is None:
                time.sleep(POLL_S)
                if proc.poll() is not None:
                    break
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
                    _kill_remote_pid(folder / 'remote_pid.json')
                    break
        finally:
            (folder / 'runner.pid').unlink(missing_ok=True)
        receipt_path = folder / 'receipt.json'
        if receipt_path.exists():
            try:
                receipt = json.loads(receipt_path.read_text(encoding='utf-8'))
                if not isinstance(receipt, dict):
                    receipt = {'status': 'failed', 'error': 'corrupt receipt.json'}
            except (OSError, json.JSONDecodeError):
                receipt = {'status': 'failed', 'error': 'corrupt receipt.json'}
        else:
            receipt = {}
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
            if should_auto_accept(task, spec, receipt):
                tasks.accept(db, identity)
                log(f'{identity} finished; auto-accepted -> done')
                try:
                    import experiment_dag
                    experiment_dag.on_experiment_accepted(db, task, spec, receipt)
                except Exception as exc:
                    log(f'{identity} post-accept DAG hook warning: {exc}')
            else:
                log(f'{identity} finished; awaiting review')


def tick(*, gpu_check=gpu_processes, sleep=time.sleep) -> str:
    lock_path = resolve_lock()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open('a+b') as lease, closing(tasks.connect()) as db:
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
