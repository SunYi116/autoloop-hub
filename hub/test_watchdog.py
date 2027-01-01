#!/usr/bin/env python3
"""Unit tests for hub/cron_watchdog.py (transient delivery retry + silent-stall alerting)."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import cron_watchdog
import tasks


class WatchdogTests(unittest.TestCase):
    def test_transient_matcher_distinguishes_hiccups_from_review_checklists(self):
        self.assertTrue(cron_watchdog.is_transient_delivery_failure("审查没有完成：unexpected EOF"))
        self.assertTrue(cron_watchdog.is_transient_delivery_failure("Command failed: gh api repos/a/b/contents/ops/delivery.json"))
        self.assertTrue(cron_watchdog.is_transient_delivery_failure("Failed to connect to github.com port 443: timed out"))
        self.assertFalse(cron_watchdog.is_transient_delivery_failure("审查清单第 1、2 条还没有写处理决定。"))

    def test_build_emit_command_uses_named_flags(self):
        bin_path = Path("/usr/local/bin/agent-autoloop")
        cmd = cron_watchdog.build_emit_command(
            bin_path,
            {"type": "pull_request.synchronize", "id": "w-1", "subject": "o/r#9", "summary": "retry", "detail": "{}", "link": "https://example.com"},
        )
        self.assertEqual(cmd[:3], [str(bin_path), "emit", "pull_request.synchronize"])
        self.assertIn("--subject", cmd)
        self.assertIn("o/r#9", cmd)
        self.assertIn("--id", cmd)

    def test_build_delivery_run_command_targets_repo_rule_and_subject(self):
        bin_path = Path("/usr/local/bin/agent-autoloop")
        cmd = cron_watchdog.build_delivery_run_command(bin_path, "org/demo-repo", 97, "transient retry")
        self.assertEqual(cmd, [str(bin_path), "run", "交付 · demo-repo", "--subject", "org/demo-repo#97", "--reason", "transient retry"])
        custom = cron_watchdog.build_delivery_run_command(bin_path, "org/demo-repo", 97, "r", rule_name="Custom Rule")
        self.assertEqual(custom[2], "Custom Rule")

    def test_transient_delivery_failure_retries_up_to_cap_then_alerts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            alert_log = root / "alerts.log"
            state = {"retries": {}, "alerts": {}}
            retried_calls = []
            emitted = []
            now = 1_800_000_000.0
            head = "a" * 40
            prs = [{"number": 97, "title": "test", "headRefOid": head, "labels": [{"name": "deliver"}]}]

            def fake_list(_repo, _gh):
                return prs

            def fake_status(_repo, _head, _gh):
                return "failure", "审查没有完成：transient reset", now - 3600

            def fake_retry(repo, number, reason):
                retried_calls.append((repo, number, reason))
                return True

            def fake_emit(payload):
                emitted.append(payload)
                return True

            # 3 retries spaced by cooldown
            for i in range(cron_watchdog.MAX_RETRIES):
                t = now + i * (cron_watchdog.RETRY_COOLDOWN_S + 5)
                res = cron_watchdog.check_prs(
                    ["org/repo"], state, now=t, gh_bin="gh",
                    list_prs_fn=fake_list, status_fn=fake_status, retry_fn=fake_retry, emitter=fake_emit, alert_log=alert_log,
                )
                self.assertEqual(res["retried"], [f"org/repo#97@{head[:12]}"])
                self.assertEqual(res["alerted"], [])
            self.assertEqual(len(retried_calls), cron_watchdog.MAX_RETRIES)

            # 4th pass exhausts retries and emits exactly one deduplicated stall alert
            t4 = now + 4 * (cron_watchdog.RETRY_COOLDOWN_S + 5)
            res4 = cron_watchdog.check_prs(
                ["org/repo"], state, now=t4, gh_bin="gh",
                list_prs_fn=fake_list, status_fn=fake_status, retry_fn=fake_retry, emitter=fake_emit, alert_log=alert_log,
            )
            self.assertEqual(res4["retried"], [])
            self.assertEqual(res4["alerted"], ["org/repo#97"])
            self.assertTrue(alert_log.exists())

            # 5th pass does not duplicate the alert
            res5 = cron_watchdog.check_prs(
                ["org/repo"], state, now=t4 + 600, gh_bin="gh",
                list_prs_fn=fake_list, status_fn=fake_status, retry_fn=fake_retry, emitter=fake_emit, alert_log=alert_log,
            )
            self.assertEqual(res5["alerted"], [])

    def test_stalled_blocked_and_review_tasks_alert_once_after_threshold(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(tasks, "ROOT", root):
                db = tasks.connect()
            try:
                old_ts = (datetime.now(timezone.utc) - timedelta(minutes=45)).isoformat()
                fresh_ts = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
                db.execute(
                    "INSERT INTO tasks (id, title, goal, acceptance, priority, dependencies, kind, state, created, updated, result, error, attempts, repo, spec, not_before) "
                    "VALUES (?, ?, ?, ?, 0, '[]', ?, ?, ?, ?, '{}', ?, 1, 'org/repo', '{}', NULL)",
                    ("exp-stalled", "t", "g", "a", "experiment", "blocked", old_ts, old_ts, "missing matplotlib"),
                )
                db.execute(
                    "INSERT INTO tasks (id, title, goal, acceptance, priority, dependencies, kind, state, created, updated, result, error, attempts, repo, spec, not_before) "
                    "VALUES (?, ?, ?, ?, 0, '[]', ?, ?, ?, ?, '{}', '', 1, 'org/repo', '{}', NULL)",
                    ("exp-fresh", "t", "g", "a", "experiment", "blocked", fresh_ts, fresh_ts),
                )
                db.commit()
                state = {"retries": {}, "alerts": {}}
                emitted = []
                now = datetime.now(timezone.utc).timestamp()
                alerted = cron_watchdog.check_tasks(
                    db, state, now=now, emitter=lambda p: (emitted.append(p) or True), alert_log=root / "a.log",
                )
                self.assertEqual(alerted, ["exp-stalled"])
                self.assertEqual(len(emitted), 1)
                self.assertEqual(emitted[0]["type"], "watchdog.stalled")
                # Deduplicated on second check
                self.assertEqual(
                    cron_watchdog.check_tasks(
                        db, state, now=now + 60, emitter=lambda p: (emitted.append(p) or True), alert_log=root / "a.log",
                    ),
                    [],
                )
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
