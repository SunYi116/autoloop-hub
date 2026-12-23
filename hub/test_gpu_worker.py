"""CPU-only tests for the GPU experiment lane (ledger lane rules and gpu_worker). Cross-platform."""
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


if __name__ == '__main__':
    unittest.main()
