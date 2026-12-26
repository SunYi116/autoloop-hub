#!/usr/bin/env python3
"""Regression tests for delivery gates that could never pass, and a redline guard that never stopped alerting.

- ops/delivery.json named a CI job (`check`) that its workflow does not have (`ci (...)`): every PR waited forever.
- vm-ci-poll.py used sys without importing it and served only the default repository.
- VM checks for a second repository ran the default repository's contract (no --profile).
- post_merge_verify flagged an owner-approved file by its mere presence, then re-alerted every 5 minutes.
"""
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import hub_config

HUB = Path(__file__).resolve().parent
ROOT = HUB.parent


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HUB / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def workflow_jobs(text):
    """(job id, display name) pairs from a GitHub workflow, without a YAML dependency."""
    jobs, in_jobs, current = [], False, None
    for line in text.splitlines():
        if re.match(r'^jobs:\s*$', line):
            in_jobs = True
            continue
        if in_jobs and re.match(r'^\S', line):
            break
        found = re.match(r'^  ([A-Za-z0-9_-]+):\s*$', line) if in_jobs else None
        if found:
            current = found[1]
            jobs.append([current, current])
            continue
        named = re.match(r'^    name:\s*(.+?)\s*$', line) if in_jobs and current else None
        if named:
            jobs[-1][1] = named[1].strip('"\'')
    return jobs


def delivery_job_matches(job, jobs):
    """Mirror of the delivery engine: a job counts when its shown name is `job` or starts with `job (`."""
    return any(name == job or name.startswith(job + ' (') for _, name in jobs)


class DeliveryGateTests(unittest.TestCase):
    def test_delivery_check_job_exists_in_its_workflow(self):
        config = json.loads((ROOT / 'ops' / 'delivery.json').read_text(encoding='utf-8'))
        workflow = ROOT / '.github' / 'workflows' / config['check']['workflow']
        self.assertTrue(workflow.is_file(), f'ops/delivery.json check.workflow {workflow.name} does not exist')
        jobs = workflow_jobs(workflow.read_text(encoding='utf-8'))
        self.assertTrue(delivery_job_matches(config['check']['job'], jobs),
                        f"ops/delivery.json check.job {config['check']['job']!r} matches no job in {workflow.name} "
                        f"({[name for _, name in jobs]}); delivery would wait on it forever. Use the job's shown name.")

    def test_job_matcher_follows_the_delivery_engine(self):
        jobs = workflow_jobs('on: push\njobs:\n  ci:\n    name: ci (${{ matrix.os }})\n    runs-on: x\n  lint:\n    runs-on: x\n')
        self.assertTrue(delivery_job_matches('ci', jobs))
        self.assertTrue(delivery_job_matches('lint', jobs))
        self.assertFalse(delivery_job_matches('check', jobs))

    def test_vm_poll_imports_and_runs_each_repo_with_its_own_profile(self):
        poll = load('vm_ci_poll_under_test', 'vm-ci-poll.py')
        command = poll.vm_command('/tmp/source.tar', 'example-org/second-repo')
        self.assertEqual(command[-2:], ['--profile', 'second-repo'])
        self.assertTrue(command[0])  # sys.executable resolved: sys is imported
        with patch.object(hub_config, 'get_all_repos', return_value=['a/one', 'example-org/second-repo']):
            self.assertEqual(poll.target_repo(['--repo', 'example-org/second-repo']).repo, 'example-org/second-repo')
            with self.assertRaises(SystemExit), patch('sys.stderr'):
                poll.target_repo(['--repo', 'someone/else'])

    def test_vm_profile_can_be_overridden_per_repo(self):
        cfg = {'repos': {'org/a': {'vm_profile': 'custom'}}}
        with patch.object(hub_config, 'load_hub_config', return_value=cfg):
            self.assertEqual(hub_config.vm_profile('org/a'), 'custom')
            self.assertEqual(hub_config.vm_profile('org/b'), 'b')

    def test_every_vm_ci_call_passes_a_profile(self):
        for name in ('autofix.py', 'worker.py'):
            source = (HUB / name).read_text(encoding='utf-8')
            calls = re.findall(r"vm-ci\.py'\)?\s*,\s*'--archive'[^\]]*\]", source)
            self.assertTrue(calls, f'{name}: vm-ci.py call not found; update this guard with the new call shape')
            for call in calls:
                self.assertIn('--profile', call, f'{name}: pass --profile so each repo runs its own VM contract')
        self.assertIn("'--profile', hub_config.vm_profile(repo)", (HUB / 'vm-ci-poll.py').read_text(encoding='utf-8'))


class RedlinePinTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mirror = Path(self.tmp.name)
        (self.mirror / 'configs').mkdir()
        self.approved = self.mirror / 'configs' / 'approved.json'
        self.approved.write_bytes(b'{"frozen": true}\n')
        self.digest = hashlib.sha256(self.approved.read_bytes()).hexdigest()
        self.pmv = load('post_merge_verify_under_test', 'post_merge_verify.py')

    def tearDown(self):
        self.tmp.cleanup()

    def test_approved_file_with_its_pinned_hash_is_not_a_breach(self):
        policy = {'pinned_files': {'configs/approved.json': self.digest}}
        self.assertEqual(self.pmv.redline_failures(self.mirror, policy), [])

    def test_changed_or_missing_pinned_file_is_a_breach(self):
        policy = {'pinned_files': {'configs/approved.json': self.digest}}
        self.approved.write_bytes(b'{"frozen": false}\n')
        self.assertIn('与已批准哈希不一致', self.pmv.redline_failures(self.mirror, policy)[0])
        self.approved.unlink()
        self.assertIn('缺失', self.pmv.redline_failures(self.mirror, policy)[0])


class ReviewLedgerContractTests(unittest.TestCase):
    """Guard against v1.13.1 review-ledger deadlocks in delivery-autofix.ts and autofix.py."""

    KEPT_HANDLING = re.compile(
        r'^(?:不改|不修改|不采纳|保留|误报|不成立|不适用|无需|维持|设计如此|有意|接受|不做|暂不|已知|代码不改|说明不改|按既有|按现有)'
    )

    def test_override_notes_match_upstream_kept_handling_prefix(self):
        ts_src = (HUB / 'delivery-autofix.ts').read_text(encoding='utf-8')
        py_src = (HUB / 'autofix.py').read_text(encoding='utf-8')

        m_prefix = re.search(r'KEPT_OVERRIDE_PREFIX\s*=\s*"([^"]+)"', ts_src)
        self.assertIsNotNone(m_prefix, 'delivery-autofix.ts must define KEPT_OVERRIDE_PREFIX')
        self.assertRegex(
            m_prefix.group(1),
            self.KEPT_HANDLING,
            'KEPT_OVERRIDE_PREFIX must match upstream review-ledger.ts KEPT_HANDLING regex',
        )
        self.assertIn('formatKeptOverrideNote("本人通过中台决定卡确认放行"', ts_src)
        self.assertIn('formatKeptOverrideNote("Gemini 仲裁放行"', ts_src)
        # Ensure stale non-KEPT_HANDLING literals do not creep back.
        self.assertNotIn("owner_note = f'本人通过中台决定卡确认放行", py_src)
        self.assertNotIn("note = f'Gemini 仲裁放行", py_src)
        self.assertIn("owner_note = f'不改，原因：本人通过中台决定卡确认放行", py_src)
        self.assertIn("note = f'不改，原因：Gemini 仲裁放行", py_src)

    def test_delivery_autofix_handles_unfilled_checklist_refusals_without_missing_owner_export(self):
        ts_src = (HUB / 'delivery-autofix.ts').read_text(encoding='utf-8')
        self.assertNotRegex(
            ts_src,
            r'import\s*\{[^}]*\bOWNER\b[^}]*\}\s*from\s*"\.\./app/plugins/delivery/review-ledger\.ts"',
            'upstream v1.13.1 review-ledger.ts does not export OWNER',
        )
        self.assertIn('"审查清单第"', ts_src)
        self.assertIn('"审查清单已出"', ts_src)
        self.assertIn('isUnhandledChecklistRefusal(message)', ts_src)
        self.assertIn('if (rounds <= 1 && !message.startsWith("连续两轮审查"))', ts_src)
        self.assertIn('process.argv[2] || process.env.AUTOLOOP_DEFAULT_REPO', ts_src)


class AutofixMultiRepoTests(unittest.TestCase):
    """Guard against autofix.py ignoring AUTOFIX_REPO / AUTOLOOP_REPO / CLI repo overrides."""

    def test_resolve_target_repo_honors_env_and_cli_for_enabled_repos(self):
        autofix = load('autofix_under_test', 'autofix.py')
        enabled = ['a/one', 'example-org/second-repo']
        with patch.object(hub_config, 'get_all_repos', return_value=enabled), \
             patch.object(hub_config, 'get_default_repo', return_value='a/one'):
            self.assertEqual(autofix.resolve_target_repo([], {}), 'a/one')
            self.assertEqual(
                autofix.resolve_target_repo([], {'AUTOFIX_REPO': 'example-org/second-repo'}),
                'example-org/second-repo',
            )
            self.assertEqual(
                autofix.resolve_target_repo([], {'AUTOLOOP_REPO': 'example-org/second-repo'}),
                'example-org/second-repo',
            )
            self.assertEqual(
                autofix.resolve_target_repo(['example-org/second-repo'], {}),
                'example-org/second-repo',
            )
            with self.assertRaises(ValueError):
                autofix.resolve_target_repo([], {'AUTOFIX_REPO': 'someone/unconfigured'})

    def test_get_git_author_falls_back_to_owner_noreply_when_unconfigured(self):
        cfg = {'owner': 'example-user', 'owner_id': 424242}
        fake_missing = type('R', (), {'returncode': 1, 'stdout': ''})()
        with patch.object(hub_config, 'load_hub_config', return_value=cfg), \
             patch.dict('os.environ', {}, clear=True), \
             patch.object(hub_config.subprocess, 'run', return_value=fake_missing):
            name, email = hub_config.get_git_author()
            self.assertEqual(name, 'example-user')
            self.assertEqual(email, '424242+example-user@users.noreply.github.com')

    def test_recover_dirty_checkout_archives_patch_and_resets_same_head(self):
        import subprocess as sp
        autofix = load('autofix_dirty_test', 'autofix.py')
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            checkout = folder / 'head-abc'
            checkout.mkdir()
            env_git = ['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.com']
            sp.run(env_git + ['init'], cwd=checkout, check=True, capture_output=True)
            (checkout / 'a.txt').write_text('v1\n', encoding='utf-8')
            sp.run(env_git + ['add', 'a.txt'], cwd=checkout, check=True, capture_output=True)
            sp.run(env_git + ['commit', '-m', 'init'], cwd=checkout, check=True, capture_output=True)
            expected = sp.check_output(['git', 'rev-parse', 'HEAD'], cwd=checkout, text=True).strip()
            (checkout / 'a.txt').write_text('v2 dirty\n', encoding='utf-8')
            (checkout / 'untracked.tmp').write_text('junk\n', encoding='utf-8')

            self.assertTrue(autofix.recover_dirty_checkout(checkout, folder, expected))
            self.assertEqual((checkout / 'a.txt').read_text(encoding='utf-8'), 'v1\n')
            self.assertFalse((checkout / 'untracked.tmp').exists())
            patches = list(folder.glob('abandoned-*.patch'))
            self.assertEqual(len(patches), 1)
            self.assertIn('v2 dirty', patches[0].read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()

    def test_forbidden_files_still_fail_on_presence(self):
        failures = self.pmv.redline_failures(self.mirror, {'forbidden_files': ['configs/approved.json']})
        self.assertEqual(len(failures), 1)

    def test_same_failure_alerts_once_per_commit(self):
        state = self.mirror / 'state' / 'alert.json'
        self.assertTrue(self.pmv.should_alert(state, 'a' * 40, 'broken'))
        self.assertFalse(self.pmv.should_alert(state, 'a' * 40, 'broken'))
        self.assertTrue(self.pmv.should_alert(state, 'a' * 40, 'broken differently'))
        self.assertTrue(self.pmv.should_alert(state, 'b' * 40, 'broken differently'))


if __name__ == '__main__':
    unittest.main()
