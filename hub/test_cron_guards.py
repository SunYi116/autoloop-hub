#!/usr/bin/env python3
"""Unit tests for zero-token cron guards:
- cron_pr_batch_claude_digest.py
- cron_experiment_archive_guard.py
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cron_experiment_archive_guard as exp_guard
import cron_pr_batch_claude_digest as pr_digest


class TestPrBatchDigestGuard(unittest.TestCase):
    def test_first_run_initializes_watermark_without_posting(self):
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            calls = []

            def fake_runner(cmd, **kwargs):
                calls.append(cmd)
                if "pr" in cmd:
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps([
                            {"number": 10, "title": "feat: a", "mergedAt": "2026-12-18T01:00:00Z", "mergeCommit": {"oid": "aaaa1111"}, "changedFiles": 2},
                            {"number": 11, "title": "feat: b", "mergedAt": "2026-12-18T02:00:00Z", "mergeCommit": {"oid": "bbbb2222"}, "changedFiles": 3},
                        ]),
                    )
                raise AssertionError("Should not post comment on watermark init")

            events = pr_digest.run_digest(
                repos={"org/repo": 7},
                batch_size=3,
                state_path=state_path,
                gh_bin="gh",
                runner=fake_runner,
                utc_now="2026-12-18T03:00:00Z",
            )
            self.assertEqual(events, ["INIT org/repo watermark=#11"])
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["org/repo"]["last_digested_pr"], 11)
            self.assertEqual(len(calls), 1)

    def test_posts_english_batch_after_three_new_prs_and_blocks_leaks(self):
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            state_path.write_text(json.dumps({"org/repo": {"last_digested_pr": 10}}), encoding="utf-8")
            posted = []

            def fake_runner(cmd, **kwargs):
                if cmd[1] == "pr":
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps([
                            {"number": 11, "title": "feat: one", "mergedAt": "2026-12-18T01:00:00Z", "mergeCommit": {"oid": "1111aaaa"}, "changedFiles": 1},
                            {"number": 12, "title": "fix: two 中文标题", "mergedAt": "2026-12-18T02:00:00Z", "mergeCommit": {"oid": "2222bbbb"}, "changedFiles": 2},
                            {"number": 13, "title": "docs: three", "mergedAt": "2026-12-18T03:00:00Z", "mergeCommit": {"oid": "3333cccc"}, "changedFiles": 4},
                        ]),
                    )
                if cmd[1] == "issue":
                    posted.append(cmd)
                    return SimpleNamespace(returncode=0, stdout="")
                raise AssertionError(f"Unexpected cmd: {cmd}")

            events = pr_digest.run_digest(
                repos={"org/repo": 9},
                batch_size=3,
                state_path=state_path,
                gh_bin="gh",
                runner=fake_runner,
                utc_now="2026-12-18T04:00:00Z",
            )
            self.assertEqual(events, ["POSTED org/repo#9 batch=[11, 12, 13]"])
            self.assertEqual(len(posted), 1)
            body = posted[0][posted[0].index("--body") + 1]
            self.assertIn("PR #11", body)
            self.assertIn("PR #13", body)
            self.assertIsNone(pr_digest.FORBIDDEN_RE.search(body))
            saved = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["org/repo"]["last_digested_pr"], 13)

    def test_privacy_guard_blocks_internal_ip_in_title(self):
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            state_path.write_text(json.dumps({"org/repo": {"last_digested_pr": 10}}), encoding="utf-8")

            def fake_runner(cmd, **kwargs):
                if cmd[1] == "pr":
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps([
                            {"number": 11, "title": "bad " + ".".join(["100", "64", "0", "1"]) + " leak", "mergedAt": "2026-12-18T01:00:00Z", "mergeCommit": {"oid": "1111aaaa"}, "changedFiles": 1},
                        ]),
                    )
                raise AssertionError("Guard should have blocked posting")

            events = pr_digest.run_digest(
                repos={"org/repo": 9},
                batch_size=1,
                state_path=state_path,
                gh_bin="gh",
                runner=fake_runner,
                utc_now="2026-12-18T04:00:00Z",
            )
            self.assertEqual(events, ["GUARD_BLOCKED org/repo"])


class TestExperimentArchiveGuard(unittest.TestCase):
    def test_snapshots_finished_experiment_after_grace_and_alerts_once(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            res_dir = work_dir / "exp-01" / "results"
            res_dir.mkdir(parents=True)
            (res_dir / "arm_a.jsonl").write_text('{"ep": 1}\n{"ep": 2}\n', encoding="utf-8")
            (res_dir / "summary.json").write_text('{"ok": true}\n', encoding="utf-8")
            done_file = res_dir / "EXP_DONE"
            done_file.write_text("done\n", encoding="utf-8")

            now = time.time()
            # Fresh (< grace): ignored
            os.utime(done_file, (now - 60, now - 60))
            backup_root = root / "backups"
            state_path = root / "state.json"
            log_path = root / "unarchived.log"
            fake_cli = root / "agent-autoloop"
            fake_cli.write_text("#!/bin/sh\n", encoding="utf-8")
            emitted = []

            def fake_runner(cmd, **kwargs):
                emitted.append(cmd)
                return SimpleNamespace(returncode=0, stdout="")

            r_early = exp_guard.run_guard(
                work_dir=work_dir,
                backup_root=backup_root,
                state_path=state_path,
                log_path=log_path,
                cli_path=fake_cli,
                grace_seconds=900,
                now=now,
                runner=fake_runner,
            )
            self.assertEqual(r_early["tracked"], 0)
            self.assertEqual(len(emitted), 0)

            # Past grace (> 15 min): backed up and alerted once
            os.utime(done_file, (now - 1200, now - 1200))
            r_first = exp_guard.run_guard(
                work_dir=work_dir,
                backup_root=backup_root,
                state_path=state_path,
                log_path=log_path,
                cli_path=fake_cli,
                grace_seconds=900,
                now=now,
                runner=fake_runner,
            )
            self.assertEqual(r_first["tracked"], 1)
            self.assertEqual(r_first["newly_backed_up"], [("exp-01/EXP_DONE", 1, 2)])
            self.assertEqual(r_first["newly_alerted"], ["exp-01/EXP_DONE"])
            self.assertTrue((backup_root / "exp-01" / "arm_a.jsonl").exists())
            self.assertTrue((backup_root / "exp-01" / "summary.json").exists())
            self.assertTrue((backup_root / "exp-01" / "EXP_DONE").exists())
            self.assertEqual(len(emitted), 1)

            # Second run: idempotent, no duplicate backup or alert
            r_second = exp_guard.run_guard(
                work_dir=work_dir,
                backup_root=backup_root,
                state_path=state_path,
                log_path=log_path,
                cli_path=fake_cli,
                grace_seconds=900,
                now=now + 300,
                runner=fake_runner,
            )
            self.assertEqual(r_second["tracked"], 1)
            self.assertEqual(r_second["newly_backed_up"], [])
            self.assertEqual(r_second["newly_alerted"], [])
            self.assertEqual(len(emitted), 1)


if __name__ == "__main__":
    unittest.main()
