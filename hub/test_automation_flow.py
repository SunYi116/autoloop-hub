#!/usr/bin/env python3
"""Regression tests for queue stalls that stopped hands-free automation.

Each test pins one way a task used to stop moving without telling anyone:
a transient failure parked without a card, a merged PR left in `review`,
an orphaned task holding the shared plan/develop slot, an outage hold that never cleared,
or downstream work paused with no way to resume it.
"""
import contextlib
import datetime
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import hub_config
import plan_worker
import reviews
import tasks
import worker

HUB = Path(__file__).resolve().parent
OTHER_REPO = 'example-org/second-repo'


def cards(output):
    """Decision/notice blocks printed for the hub kernel."""
    blocks = []
    lines = output.splitlines()
    for i, line in enumerate(lines):
        if line == '```agent-autoloop' and i + 1 < len(lines):
            blocks.append(json.loads(lines[i + 1]))
    return blocks


class AutomationFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [patch.object(tasks, 'ROOT', Path(self.tmp.name)),
                        patch.object(worker.telemetry, 'ROOT', Path(self.tmp.name)),
                        patch.object(tasks, 'REPOSITORIES', (tasks.DEFAULT_REPO, OTHER_REPO))]
        for p in self.patches:
            p.start()
        self.db = tasks.connect()

    def tearDown(self):
        self.db.close()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def add(self, identity, kind='develop', repo=None, deps=None, priority=2):
        return tasks.add(self.db, dict(id=identity, title='Task '+identity, goal='Goal', acceptance='Evidence',
                                       kind=kind, repo=repo or tasks.DEFAULT_REPO, priority=priority,
                                       dependencies=deps or []))

    def state(self, identity):
        return self.db.execute('SELECT state FROM tasks WHERE id=?', (identity,)).fetchone()['state']

    def result(self, identity):
        return json.loads(self.db.execute('SELECT result FROM tasks WHERE id=?', (identity,)).fetchone()['result'])

    def expire_backoff(self, identity):
        result = self.result(identity)
        result['auto_resume']['after'] = '2000-01-01T00:00:00+00:00'
        with self.db:
            self.db.execute('UPDATE tasks SET result=? WHERE id=?', (json.dumps(result), identity))

    # 1. Plan and develop share one running slot by design; an orphaned plan task must not hold it
    #    forever (plan_worker recovers it), so the develop queue resumes on its own.
    def test_plan_and_develop_share_one_slot_and_orphans_release_it(self):
        self.add('plan-a', kind='plan')
        self.add('dev-a')
        self.assertEqual(tasks.claim(self.db, kind='plan')['id'], 'plan-a')
        self.assertIsNone(tasks.claim(self.db, kind='develop'))  # shared slot
        with patch.object(plan_worker, 'ask'), contextlib.redirect_stdout(io.StringIO()):
            plan_worker.run_queue(self.db)  # plan_worker holds worker.lock: plan-a is an orphan
        self.assertNotEqual(self.state('plan-a'), 'running')
        self.assertEqual(tasks.claim(self.db, kind='develop')['id'], 'dev-a')

    # 2. Transient failures requeue with a growing backoff, then fall back to the owner.
    def test_requeue_backs_off_and_stops_at_the_budget(self):
        self.add('x')
        delays = []
        for _ in range(tasks.AUTO_RESUME_LIMIT):
            self.assertEqual(tasks.claim(self.db)['id'], 'x')
            after = tasks.requeue(self.db, 'x', 'model_network', 'network down')
            self.assertIsNotNone(after)
            delays.append(datetime.datetime.fromisoformat(after))
            self.assertEqual(self.state('x'), 'ready')
            self.assertIsNone(tasks.claim(self.db))  # gated by the backoff
            self.expire_backoff('x')
        self.assertEqual(delays, sorted(delays))
        self.assertEqual(tasks.claim(self.db)['id'], 'x')
        self.assertIsNone(tasks.requeue(self.db, 'x', 'model_network', 'network down'))
        self.assertEqual(self.state('x'), 'running')  # caller hands it to the owner now
        history = [r['detail'] for r in self.db.execute("SELECT detail FROM history WHERE task='x'")]
        self.assertEqual(sum(d.startswith('Auto-resume (model_network)') for d in history), tasks.AUTO_RESUME_LIMIT)

    def test_owner_not_before_survives_an_automatic_requeue(self):
        tasks.add(self.db, dict(id='gated', title='T', goal='G', acceptance='A', kind='develop',
                                not_before='2000-01-01T00:00:00Z'))
        tasks.claim(self.db)
        tasks.requeue(self.db, 'gated', 'checkout', 'drop')
        row = self.db.execute("SELECT not_before FROM tasks WHERE id='gated'").fetchone()
        self.assertEqual(row['not_before'], '2000-01-01T00:00:00+00:00')  # replays of `add` stay idempotent
        tasks.add(self.db, dict(id='gated', title='T', goal='G', acceptance='A', kind='develop',
                                not_before='2000-01-01T00:00:00Z'))

    def test_model_network_failure_is_requeued_without_a_card(self):
        self.add('net')
        with patch.object(worker, 'execute', side_effect=worker.ModelNetworkFailure('Codex 连接中断')), \
                patch.object(worker.receipt_triage, 'diagnose') as triage, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            worker.run_queue(self.db, develop_only=True)
        triage.assert_not_called()  # no model call to classify a known outage
        self.assertEqual(cards(output.getvalue()), [])
        self.assertEqual(self.state('net'), 'ready')
        self.assertEqual(self.result('net')['auto_resume']['kind'], 'model_network')

    def test_exhausted_budget_blocks_with_a_resume_card(self):
        self.add('net')
        with self.db:
            self.db.execute("UPDATE tasks SET result=? WHERE id='net'",
                            (json.dumps({'auto_resume': {'count': tasks.AUTO_RESUME_LIMIT}}),))
        diagnosis = {'decision': 'hold', 'summary': '开发模型连接中断。', 'source': 'test'}
        with patch.object(worker, 'execute', side_effect=worker.ModelNetworkFailure('Codex 连接中断')), \
                patch.object(worker.receipt_triage, 'diagnose', return_value=diagnosis), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            worker.run_queue(self.db, develop_only=True)
        self.assertEqual(self.state('net'), 'blocked')
        ask = cards(output.getvalue())[0]['ask'][0]
        self.assertIn('继续任务', ask['options'][0])
        self.assertNotIn('auto_resume', self.result('net'))  # an owner resume gets a fresh budget

    def test_every_owner_hold_has_a_card(self):
        # 'other' used to block with a printed line only: nobody saw it, nothing resumed it.
        for kind in ('other', 'workspace', 'vm', 'interrupted', 'model_network', 'review_unavailable'):
            identity = 'hold-'+kind.replace('_', '-')
            self.add(identity)
            task = tasks.claim(self.db)
            with patch.object(worker, 'receipt') as receipt:
                worker.hand_off_failure(self.db, task, kind, {'summary': 'stopped'})
            self.assertTrue(receipt.called, kind)
            self.assertIn('继续任务', receipt.call_args.args[3][0], kind)
        self.add('quota')
        task = tasks.claim(self.db)
        with patch.object(worker, 'receipt') as receipt, contextlib.redirect_stdout(io.StringIO()):
            worker.hand_off_failure(self.db, task, 'codex_review_limit', {'summary': 'limit'})
        receipt.assert_not_called()  # cron_quota_resume.py resumes these

    def test_orphaned_develop_task_is_requeued_then_resumes(self):
        self.add('orphan')
        tasks.claim(self.db)  # a killed worker left it running
        with patch.object(worker, 'execute', return_value=('review', {})) as run, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            worker.run_queue(self.db, develop_only=True)
        run.assert_not_called()  # backoff first; the next tick resumes
        self.assertEqual(self.state('orphan'), 'ready')
        self.assertEqual(cards(output.getvalue()), [])
        self.expire_backoff('orphan')
        with patch.object(worker, 'execute', return_value=('review', {})) as run, \
                contextlib.redirect_stdout(io.StringIO()):
            worker.run_queue(self.db, develop_only=True)
        run.assert_called_once()
        self.assertEqual(self.state('orphan'), 'review')

    def test_run_model_flags_routing_discovery_outage_from_stdout(self):
        def fail(args, **kw):
            kw['stdout'].write('{"type":"turn.failed","error":{"message":"workspace routing discovery failed"}}\n')
            return worker.sp.CompletedProcess(args, 1)
        with patch.object(worker.sp, 'run', side_effect=fail) as run, patch.object(worker.time, 'sleep'), \
                patch.object(worker, 'command', side_effect=['base', '', 'base']):
            with self.assertRaises(worker.ModelNetworkFailure) as caught:
                worker.run_model({'attempts': 0}, tasks.ROOT, tasks.ROOT, 'base', 'prompt')
        self.assertEqual(run.call_count, 2)
        self.assertEqual(worker.failure_kind(caught.exception), 'model_network')
        with patch.object(worker.sp, 'run', side_effect=lambda args, **kw: worker.sp.CompletedProcess(args, 1)):
            with self.assertRaises(RuntimeError) as caught:
                worker.run_model({'attempts': 1}, tasks.ROOT, tasks.ROOT, None, 'prompt')
        self.assertNotIsInstance(caught.exception, worker.ModelNetworkFailure)  # real failures stay 'other'

    # 3. A merged PR completes its task in every enabled repository, so dependents run.
    def test_merged_pr_in_a_second_repo_unblocks_its_dependents(self):
        self.add('up', repo=OTHER_REPO)
        self.add('down', repo=OTHER_REPO, deps=['up'])
        tasks.claim(self.db)
        tasks.finish(self.db, 'up', 'review', {'pr': f'https://github.com/{OTHER_REPO}/pull/7'})
        self.assertIsNone(tasks.claim(self.db))
        with patch.object(reviews, 'api', return_value={'merged_at': '2026-12-23T00:00:00Z',
                                                        'merge_commit_sha': 'c'*40, 'state': 'closed'}) as api:
            self.assertEqual(reviews.settle_submitted(self.db), [('up', 'done')])
        api.assert_called_once_with('pulls/7', OTHER_REPO)
        self.assertEqual(tasks.claim(self.db)['id'], 'down')

    def test_closed_unmerged_pr_blocks_visibly_and_api_drops_are_skipped(self):
        for identity, number in (('closed', 8), ('flaky', 9), ('open', 10)):
            self.add(identity, repo=OTHER_REPO)
            tasks.claim(self.db)
            tasks.finish(self.db, identity, 'review', {'pr': f'https://github.com/{OTHER_REPO}/pull/{number}'})

        def api(path, repo):
            if path == 'pulls/8':
                return {'merged_at': None, 'state': 'closed'}
            if path == 'pulls/9':
                raise worker.CheckoutFailure('github_read')
            return {'merged_at': None, 'state': 'open'}
        with patch.object(reviews, 'api', side_effect=api), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(reviews.settle_submitted(self.db), [('closed', 'blocked')])
        self.assertEqual((self.state('closed'), self.state('flaky'), self.state('open')), ('blocked', 'review', 'review'))
        self.assertIn('PR 已关闭', self.result('closed')['next'])

    def test_pr_link_must_match_the_task_repository(self):
        self.add('mismatch', repo=OTHER_REPO)
        tasks.claim(self.db)
        tasks.finish(self.db, 'mismatch', 'review', {'pr': f'https://github.com/{tasks.DEFAULT_REPO}/pull/1'})
        with patch.object(reviews, 'api') as api:
            self.assertEqual(reviews.settle_submitted(self.db), [])
        api.assert_not_called()

    # 4. Task PRs open with delivery labels per repository policy, not only for the default repo.
    def test_pr_labels_follow_repository_policy(self):
        config = {'default_repo': tasks.DEFAULT_REPO, 'repos': {OTHER_REPO: {'auto_deliver_labels': ['deliver', 'autofix']},
                                                                'example-org/draft-only': {}}}
        with patch.object(hub_config, 'load_hub_config', return_value=config):
            self.assertEqual(hub_config.auto_deliver_labels(OTHER_REPO), ['deliver', 'autofix'])
            self.assertEqual(hub_config.auto_deliver_labels('example-org/draft-only'), [])
            self.assertEqual(hub_config.get_repo_policy('example-org/draft-only')['auto_deliver_labels'], [])
            with patch.object(worker, 'command') as command, \
                    patch.object(worker, 'api', side_effect=[[], [{'number': 3}]]), patch.object(worker.time, 'sleep'):
                self.assertEqual(worker.create_draft(OTHER_REPO, 'b', 't', Path('body.md'), 'q'), {'number': 3})
            argv = command.call_args.args[0]
            self.assertNotIn('--draft', argv)
            self.assertEqual([argv[i+1] for i, a in enumerate(argv) if a == '--label'], ['deliver', 'autofix'])
            with patch.object(worker, 'command') as command, patch.object(worker, 'api', return_value=[{'number': 4}]):
                worker.create_draft('example-org/draft-only', 'b', 't', Path('body.md'), 'q')
            self.assertIn('--draft', command.call_args.args[0])
            self.assertNotIn('--label', command.call_args.args[0])

    # 5. Plan lane: orphans from any claimer are recovered; self-clearing outages requeue.
    def test_plan_orphan_from_generic_worker_is_recovered(self):
        self.add('plan-orphan', kind='plan')
        tasks.claim(self.db)  # generic claimer: history says 'Worker claimed task'
        with patch.object(plan_worker, 'ask'), contextlib.redirect_stdout(io.StringIO()):
            plan_worker.run_queue(self.db)
        self.assertEqual(self.state('plan-orphan'), 'blocked')
        self.assertEqual(self.result('plan-orphan')['hold'], 'interrupted')

    def test_quota_hold_requeues_and_holds_the_lane_until_the_window(self):
        self.add('p1', kind='plan')
        self.add('p2', kind='plan')
        task = tasks.claim(self.db, kind='plan')
        with patch.object(plan_worker, 'ask'):
            plan_worker.hold(self.db, task, 'quota', {'planner': 'gemini'})
        with patch.object(plan_worker.gemini_bridge, 'plan') as plan, contextlib.redirect_stdout(io.StringIO()):
            plan_worker.run_queue(self.db)
        plan.assert_not_called()  # lane waits for the quota window instead of hammering
        self.assertEqual(self.state(task['id']), 'ready')
        self.assertEqual(self.result(task['id'])['auto_resume']['kind'], 'quota')
        self.expire_backoff(task['id'])
        self.assertFalse(plan_worker.outage_pending(self.db))

    def test_login_hold_still_waits_for_the_owner(self):
        self.add('p-login', kind='plan')
        task = tasks.claim(self.db, kind='plan')
        with patch.object(plan_worker, 'ask'):
            plan_worker.hold(self.db, task, 'login', {'planner': 'gemini'})
        plan_worker.auto_retry_holds(self.db)
        self.assertEqual(self.state('p-login'), 'blocked')

    # 6. Downstream paused by a major plan_impact can be resumed from the card.
    def test_replan_gate_card_and_resume(self):
        self.add('up')
        self.add('down', deps=['up'])
        tasks.claim(self.db)
        paused = tasks.apply_plan_impact(self.db, 'up', {'level': 'major', 'reason': 'contract changed'})
        self.assertEqual(paused, ['down'])
        result = {'pr': 'https://example.test/pr/1', 'paused_downstream': paused,
                  'plan_impact': {'level': 'major', 'reason': 'contract changed'}}
        with patch.object(worker, 'execute', return_value=('review', result)), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            with self.db:
                self.db.execute("UPDATE tasks SET state='ready' WHERE id='up'")
            worker.run_queue(self.db, develop_only=True)
        asks = [b['ask'][0] for b in cards(output.getvalue()) if 'ask' in b]
        self.assertEqual(len(asks), 1)
        self.assertEqual(json.loads(asks[0]['about'])['action'], 'replan_gate')
        context = Path(self.tmp.name)/'context.json'
        context.write_text(json.dumps({'answers': [{'card': 9, 'choice': 1, 'about': asks[0]['about']}]}), encoding='utf-8')
        with patch.dict('os.environ', {'AGENT_AUTOLOOP_CONTEXT': str(context)}), \
                patch.object(worker, 'execute', return_value=('review', {})), \
                contextlib.redirect_stdout(io.StringIO()):
            worker.run_queue(self.db, develop_only=True)
        self.assertNotEqual(self.state('down'), 'blocked')  # requeued (and claimable once 'up' is done)

    # 7. One delivery entry serves every enabled repository.
    def test_delivery_entry_routes_any_enabled_repository(self):
        spec = importlib.util.spec_from_file_location('delivery_entry', HUB/'delivery-entry.py')
        entry = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(entry)
        with patch.object(hub_config, 'get_all_repos', return_value=[tasks.DEFAULT_REPO, OTHER_REPO]):
            self.assertEqual(entry.parse_args(['deliver', OTHER_REPO]), ('deliver', OTHER_REPO))
            self.assertEqual(entry.parse_args(['poll']), ('poll', tasks.DEFAULT_REPO))
            with self.assertRaises(SystemExit):
                entry.parse_args(['deliver', 'stranger/repo'])
        self.assertEqual(entry.child_env(OTHER_REPO)['AUTOLOOP_DEFAULT_REPO'], OTHER_REPO)


if __name__ == '__main__':
    unittest.main()
