"""CPU-only tests for the GPU experiment lane (ledger lane rules and gpu_worker). Cross-platform."""
from contextlib import nullcontext
import json
from pathlib import Path
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

import hub_config
import tasks
import gpu_worker

SPEC = {'runner': 'fake'}
OTHER_REPO = 'example-org/second-repo'


class LaneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.patches = [patch.object(tasks, 'ROOT', root / 'tasks'),
                        patch.object(gpu_worker, 'LOCK', root / 'locks/gpu.lock'),
                        patch.object(gpu_worker, 'EXPERIMENTS', root / 'experiments'),
                        patch.object(gpu_worker, 'HOSTS', root / 'experiments/hosts.json'),
                        patch.object(gpu_worker, 'yield_gpu_services', lambda *_a, **_kw: nullcontext([])),
                        patch.object(gpu_worker, 'POLL_S', 0.05),
                        patch.object(tasks, 'REPOSITORIES', (tasks.DEFAULT_REPO, OTHER_REPO))]
        for p in self.patches:
            p.start()
        self.db = tasks.connect()
        self.root = root

    def tearDown(self):
        self.db.close()
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def add(self, identity, kind='develop', priority=2, repo=OTHER_REPO, spec=None, deps=None):
        value = dict(id=identity, title='T', goal='G', acceptance='A', kind=kind, priority=priority, repo=repo,
                     dependencies=deps or [])
        if kind == 'experiment':
            value['spec'] = spec or SPEC
        return tasks.add(self.db, value)

    def approve(self, repo=OTHER_REPO):
        with self.db:
            self.db.execute('INSERT INTO decisions VALUES(?,?,?,?,?,?,1)',
                            ('gpu-lane-test', repo, 'approved', 'test', None, tasks.now()))

    def runner(self, body):
        path = self.root / 'runner.py'
        path.write_text(textwrap.dedent(body), encoding='utf-8')
        return patch.object(gpu_worker, 'runners', lambda: {'fake': path})

    def test_experiment_lane_is_independent_of_develop_and_plan(self):
        self.add('exp', 'experiment', 0)
        self.add('dev', 'develop', 1)
        self.add('plan', 'plan', 1)
        self.assertEqual(tasks.claim(self.db, kind='experiment')['id'], 'exp')
        self.assertEqual(tasks.claim(self.db, kind='develop')['id'], 'dev')
        self.assertIsNone(tasks.claim(self.db, kind='plan'), 'plan and develop still share one slot')
        self.assertIsNone(tasks.claim(self.db, kind='experiment'), 'one experiment at a time')

    def test_unfiltered_claim_never_takes_an_experiment(self):
        self.add('exp', 'experiment', 0)
        self.assertIsNone(tasks.claim(self.db))

    def test_experiment_requires_runner_spec_and_spec_is_part_of_identity(self):
        with self.assertRaises(ValueError):
            tasks.add(self.db, dict(id='x', title='T', goal='G', acceptance='A', kind='experiment'))
        with self.assertRaises(ValueError):
            tasks.add(self.db, dict(id='y', title='T', goal='G', acceptance='A', kind='develop', spec={'runner': 'a'}))
        self.add('z', 'experiment', spec={'runner': 'fake', 'n': 1})
        with self.assertRaises(ValueError):
            self.add('z', 'experiment', spec={'runner': 'fake', 'n': 2})

    def test_unapproved_repo_does_not_start(self):
        self.add('exp', 'experiment')
        self.assertEqual(gpu_worker.tick(gpu_check=lambda: [], sleep=lambda s: None), 'idle')
        self.assertEqual(self.db.execute("SELECT state FROM tasks WHERE id='exp'").fetchone()[0], 'ready')

    def test_busy_gpu_leaves_task_ready(self):
        self.approve()
        self.add('exp', 'experiment')
        self.assertEqual(gpu_worker.tick(gpu_check=lambda: ['3090:123, python'], sleep=lambda s: None), 'gpu busy')
        self.assertEqual(gpu_worker.tick(gpu_check=lambda: None, sleep=lambda s: None), 'gpu unreachable')
        self.assertEqual(self.db.execute("SELECT state FROM tasks WHERE id='exp'").fetchone()[0], 'ready')

    def test_successful_run_goes_to_review_with_receipt(self):
        self.approve()
        self.add('exp', 'experiment')
        with self.runner('''
            import json, sys
            work = sys.argv[sys.argv.index('--workdir') + 1]
            json.dump({'status': 'ok', 'arms': {'a': {'sr': 0.9}}}, open(work + '/receipt.json', 'w'))
        '''):
            self.assertEqual(gpu_worker.tick(gpu_check=lambda: [], sleep=lambda s: None), 'ran exp')
        row = self.db.execute("SELECT state, result FROM tasks WHERE id='exp'").fetchone()
        self.assertEqual(row[0], 'review')
        self.assertEqual(json.loads(row[1])['arms']['a']['sr'], 0.9)

    def test_failed_run_is_blocked_and_reports_error(self):
        self.approve()
        self.add('exp', 'experiment')
        with self.runner('''
            import json, sys
            work = sys.argv[sys.argv.index('--workdir') + 1]
            json.dump({'status': 'failed', 'error': 'arm X failed'}, open(work + '/receipt.json', 'w'))
            sys.exit(1)
        '''):
            gpu_worker.tick(gpu_check=lambda: [], sleep=lambda s: None)
        row = self.db.execute("SELECT state, error FROM tasks WHERE id='exp'").fetchone()
        self.assertEqual(tuple(row), ('blocked', 'arm X failed'))

    def test_orphaned_running_experiment_is_recovered(self):
        self.add('exp', 'experiment')
        tasks.claim(self.db, kind='experiment')
        gpu_worker.tick(gpu_check=lambda: [], sleep=lambda s: None)
        row = self.db.execute("SELECT state, error FROM tasks WHERE id='exp'").fetchone()
        self.assertEqual(row[0], 'blocked')
        self.assertIn('without a final receipt', row[1])

    def test_lease_is_exclusive(self):
        gpu_worker.LOCK.parent.mkdir(parents=True)
        with gpu_worker.LOCK.open('a+b') as held:
            hub_config.acquire_lock(held, blocking=True)
            self.assertEqual(gpu_worker.tick(gpu_check=lambda: [], sleep=lambda s: None), 'lease held')

    def test_dependencies_must_be_done(self):
        self.approve()
        self.add('dev', 'develop')
        self.add('exp', 'experiment', deps=['dev'])
        self.assertEqual(gpu_worker.tick(gpu_check=lambda: [], sleep=lambda s: None), 'idle')

    def test_unset_gpu_lease_fails_loudly(self):
        with patch.object(gpu_worker, 'LOCK', None), \
             patch.object(hub_config, 'load_hub_config', return_value={}), \
             patch.dict('os.environ', {}, clear=False):
            import os
            os.environ.pop('AUTOLOOP_GPU_LEASE', None)
            with self.assertRaises(RuntimeError):
                gpu_worker.resolve_lock()

    def test_not_before_skips_future_experiment_and_claims_ready_other_repo(self):
        with self.db:
            self.db.execute('INSERT INTO decisions VALUES(?,?,?,?,?,?,1)',
                            ('gpu-lane-r1', tasks.DEFAULT_REPO, 'approved', 'test', None, tasks.now()))
            self.db.execute('INSERT INTO decisions VALUES(?,?,?,?,?,?,1)',
                            ('gpu-lane-r2', OTHER_REPO, 'approved', 'test', None, tasks.now()))
        tasks.add(self.db, dict(
            id='fleet-future', title='F', goal='G', acceptance='A', kind='experiment',
            priority=0, repo=tasks.DEFAULT_REPO, spec=SPEC, not_before='2099-01-01T00:00:00+00:00'))
        tasks.add(self.db, dict(
            id='vla-ready', title='V', goal='G', acceptance='A', kind='experiment',
            priority=1, repo=OTHER_REPO, spec=SPEC))
        cand = gpu_worker.next_candidate(self.db)
        self.assertIsNotNone(cand)
        self.assertEqual(cand['id'], 'vla-ready')

    def test_clearing_not_before_on_final_task_requires_owner_decision(self):
        tasks.add(self.db, dict(
            id='fleet-heldout-final', title='F', goal='G', acceptance='A', kind='experiment',
            priority=0, repo=OTHER_REPO, spec=SPEC, not_before='2099-01-01T00:00:00+00:00'))
        with self.assertRaises(ValueError):
            tasks.set_not_before(self.db, 'fleet-heldout-final', None)
        self.approve()
        self.assertIsNone(tasks.set_not_before(
            self.db, 'fleet-heldout-final', None, actor='owner', reason='approved early', decision_id='gpu-lane-test'))
        hist = self.db.execute("SELECT detail FROM history WHERE task='fleet-heldout-final' ORDER BY rowid DESC LIMIT 1").fetchone()[0]
        self.assertIn('decision=gpu-lane-test', hist)
        self.assertIn('reason=approved early', hist)

    def test_orphan_recovery_attempts_pid_and_remote_cleanup(self):
        self.add('exp', 'experiment')
        tasks.claim(self.db, kind='experiment')
        folder = gpu_worker.EXPERIMENTS / 'exp'
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'runner.pid').write_text('999999', encoding='utf-8')
        (folder / 'remote_pid.json').write_text(json.dumps({'ssh': [], 'pid': 999999}), encoding='utf-8')
        with patch.object(gpu_worker, '_kill_pid_group') as kill_local, \
             patch.object(gpu_worker, '_kill_remote_pid') as kill_remote:
            gpu_worker.tick(gpu_check=lambda: [], sleep=lambda s: None)
            kill_local.assert_called_once_with(999999)
            kill_remote.assert_called_once()
        self.assertFalse((folder / 'runner.pid').exists())

    def test_auto_accept_end_to_end_marks_done_and_unlocks_downstream(self):
        self.approve()
        self.add('exp-stage2-r', 'experiment', 0, spec={'runner': 'fake', 'auto_accept': True})
        self.add('exp-stage2-n', 'experiment', 1, spec={'runner': 'fake', 'auto_accept': True}, deps=['exp-stage2-r'])
        body = """
        import json, sys
        from pathlib import Path
        out = Path(sys.argv[sys.argv.index('--workdir') + 1])
        out.mkdir(parents=True, exist_ok=True)
        (out / 'receipt.json').write_text(json.dumps({'status': 'ok', 'arms': {}}), encoding='utf-8')
        """
        with self.runner(body), patch.object(gpu_worker, 'run_preflight', return_value=None):
            outcome = gpu_worker.tick(gpu_check=lambda: [], sleep=lambda _: None)
        self.assertEqual(outcome, 'ran exp-stage2-r')
        r_state = self.db.execute("SELECT state FROM tasks WHERE id='exp-stage2-r'").fetchone()[0]
        self.assertEqual(r_state, 'done')
        nxt = gpu_worker.next_candidate(self.db)
        self.assertIsNotNone(nxt)
        self.assertEqual(nxt['id'], 'exp-stage2-n')


class RunnerConfigTests(unittest.TestCase):
    def test_runners_come_from_hub_config(self):
        cfg = {'experiment_runners': {'arms': 'bin/exp_arms.py'}}
        with patch.object(hub_config, 'load_hub_config', return_value=cfg):
            self.assertEqual(gpu_worker.runners(), {'arms': hub_config.ROOT / 'bin' / 'exp_arms.py'})
        with patch.object(hub_config, 'load_hub_config', return_value={}):
            self.assertEqual(gpu_worker.runners(), {})

    def test_lane_is_portable_and_config_driven(self):
        source = (Path(__file__).resolve().parent / 'gpu_worker.py').read_text(encoding='utf-8')
        self.assertNotIn('import fcntl', source, 'use hub_config.acquire_lock so the lane runs on every OS')
        self.assertNotRegex(source, r'RUNNERS\s*=\s*\{', 'configure runners in hub-config experiment_runners')

    def test_should_auto_accept_routine_runs_but_keeps_final_in_review(self):
        ok = {'status': 'ok', 'arms': {'a': {'disconnected': 0}}}
        self.assertTrue(gpu_worker.should_auto_accept({'id': 'exp-lane-smoke'}, {'mode': 'eval_arms'}, ok))
        self.assertTrue(gpu_worker.should_auto_accept({'id': 'exp-extract'}, {'mode': 'extract_prefixes'}, ok))
        self.assertTrue(gpu_worker.should_auto_accept({'id': 'exp-train'}, {'auto_accept': True}, ok))
        self.assertFalse(gpu_worker.should_auto_accept({'id': 'exp-heldout-final'}, {'mode': 'eval_arms'}, ok))
        self.assertFalse(gpu_worker.should_auto_accept({'id': 'exp-smoke'}, {'auto_accept': False}, ok))
        self.assertFalse(gpu_worker.should_auto_accept({'id': 'exp-smoke'}, {}, {'status': 'ok', 'arms': {'a': {'disconnected': 1}}}))

    def test_preflight_blocks_low_disk_space(self):
        with tempfile.TemporaryDirectory() as tmp:
            hp = Path(tmp) / 'hosts.json'
            hp.write_text(json.dumps({'gpus': {'3090': {'ssh': []}}}), encoding='utf-8')
            fake_df = type('R', (), {'returncode': 0, 'stdout': 'Avail\n8G\n', 'stderr': ''})()
            with patch.object(gpu_worker.subprocess, 'run', return_value=fake_df):
                err = gpu_worker.run_preflight({'min_disk_gb': 15}, hosts_path=hp)
                self.assertIn('low disk space', err or '')

    def test_preflight_passes_remote_vendor_and_ld_library_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            hp = Path(tmp) / 'hosts.json'
            hp.write_text(json.dumps({
                'gpus': {'gpu0': {'ssh': ['ssh-gpu']}},
                'demo_runner': {
                    'remote_python': '/opt/py/bin/python',
                    'remote_base': '/srv/exp',
                    'remote_vendor': '/srv/onnx:/srv/vendor',
                    'remote_ld_library_path': '/srv/cuda/lib',
                    'preflight_imports': ['onnxruntime'],
                },
            }), encoding='utf-8')
            calls = []
            def fake_run(cmd, **_kw):
                calls.append(cmd)
                if any('df -BG' in str(c) for c in cmd):
                    return type('R', (), {'returncode': 0, 'stdout': 'Avail\n50G\n', 'stderr': ''})()
                return type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()
            with patch.object(gpu_worker.subprocess, 'run', side_effect=fake_run):
                err = gpu_worker.run_preflight({'runner': 'demo-runner', 'min_disk_gb': 15}, hosts_path=hp)
            self.assertIsNone(err)
            imp_cmd = ' '.join(calls[-1])
            self.assertIn('PYTHONPATH=/srv/onnx:/srv/vendor:/srv/exp/eval_pkgs:$PYTHONPATH', imp_cmd)
            self.assertIn('LD_LIBRARY_PATH=/srv/cuda/lib:$LD_LIBRARY_PATH', imp_cmd)

    def test_preflight_blocks_low_ram(self):
        with tempfile.TemporaryDirectory() as tmp:
            hp = Path(tmp) / 'hosts.json'
            hp.write_text(json.dumps({'gpus': {'5060': {'ssh': ['ssh-gpu']}}}), encoding='utf-8')
            def fake_run(cmd, **_kw):
                joined = ' '.join(str(c) for c in cmd)
                if 'df -BG' in joined:
                    return type('R', (), {'returncode': 0, 'stdout': 'Avail\n50G\n', 'stderr': ''})()
                if 'MemAvailable' in joined:
                    # 1.0 GiB available (< 2.0 GiB default)
                    return type('R', (), {'returncode': 0, 'stdout': '1048576\n', 'stderr': ''})()
                return type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()
            with patch.object(gpu_worker.subprocess, 'run', side_effect=fake_run):
                err = gpu_worker.run_preflight({'min_disk_gb': 15, 'min_ram_gb': 2.0}, hosts_path=hp)
            self.assertIn('low available RAM', err or '')

    def test_yield_gpu_services_pauses_only_active_and_restores_on_error(self):
        calls = []
        def fake_run(cmd, **_kw):
            calls.append(cmd)
            if 'is-active' in cmd:
                svc = cmd[-1]
                rc = 0 if svc == 'autoloop-chrome-hub.service' else 3
                return type('R', (), {'returncode': rc, 'stdout': '', 'stderr': ''})()
            return type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()

        with patch.object(gpu_worker.sys, 'platform', 'linux'), \
             patch.object(gpu_worker.shutil, 'which', return_value='/usr/bin/systemctl'), \
             patch.object(gpu_worker.subprocess, 'run', side_effect=fake_run):
            with self.assertRaises(RuntimeError):
                with gpu_worker.yield_gpu_services([
                    'autoloop-browser-mcp.service',
                    'autoloop-chrome-hub.service',
                    '--bad-flag.service',
                ]) as paused:
                    self.assertEqual(paused, ['autoloop-chrome-hub.service'])
                    raise RuntimeError('boom')

        stops = [c[-1] for c in calls if 'stop' in c]
        starts = [c[-1] for c in calls if 'start' in c]
        self.assertEqual(stops, ['autoloop-chrome-hub.service'])
        self.assertEqual(starts, ['autoloop-chrome-hub.service'])
        self.assertFalse(any('--bad-flag.service' in c for c in calls))

    def test_yield_gpu_services_logs_warning_when_restore_fails(self):
        logs = []
        def fake_run(cmd, **_kw):
            if 'start' in cmd:
                return type('R', (), {'returncode': 1, 'stdout': '', 'stderr': 'failed'})()
            return type('R', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()

        with patch.object(gpu_worker.sys, 'platform', 'linux'), \
             patch.object(gpu_worker.shutil, 'which', return_value='/usr/bin/systemctl'), \
             patch.object(gpu_worker.subprocess, 'run', side_effect=fake_run), \
             patch.object(gpu_worker, 'log', side_effect=logs.append):
            with gpu_worker.yield_gpu_services(['autoloop-chrome-hub.service']) as paused:
                self.assertEqual(paused, ['autoloop-chrome-hub.service'])

        self.assertTrue(any('WARNING: failed to restore' in m for m in logs))
        self.assertFalse(any('restored paused services' in m and 'WARNING' not in m for m in logs))


if __name__ == '__main__':
    unittest.main()
