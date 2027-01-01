#!/usr/bin/env python3
"""Unit tests for Tier-1 transient task retry, Tier-2 self-heal incident queueing, and Tier-3 canary rollback."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "hub"))
sys.path.insert(0, str(ROOT / "scripts"))

import cron_watchdog
import safe_deploy_hub
import tasks


class SelfHealTests(unittest.TestCase):
    def test_tier1_retries_transient_blocked_task_and_ignores_code_tracebacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(tasks, "ROOT", root):
                db = tasks.connect()
                try:
                    old_ts = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
                    db.execute(
                        "INSERT INTO tasks (id, title, goal, acceptance, priority, dependencies, kind, state, created, updated, result, error, attempts, repo, spec, not_before) "
                        "VALUES (?, ?, ?, ?, 0, '[]', 'experiment', 'blocked', ?, ?, '{}', ?, 1, 'org/repo', '{}', NULL)",
                        ("exp-net", "t", "g", "a", old_ts, old_ts, "ssh: connect to host timed out"),
                    )
                    db.execute(
                        "INSERT INTO tasks (id, title, goal, acceptance, priority, dependencies, kind, state, created, updated, result, error, attempts, repo, spec, not_before) "
                        "VALUES (?, ?, ?, ?, 0, '[]', 'develop', 'blocked', ?, ?, '{}', ?, 1, 'org/repo', '{}', NULL)",
                        ("dev-bug", "t", "g", "a", old_ts, old_ts, "AttributeError: module has no attribute 'foo'"),
                    )
                    db.commit()
                    state = {"retries": {}, "task_retries": {}, "alerts": {}, "selfheal": {}}
                    now = 1_800_000_000.0
                    retried = cron_watchdog.auto_retry_transient_tasks(db, state, now=now)
                    self.assertEqual(retried, ["exp-net"])
                    self.assertEqual(db.execute("SELECT state FROM tasks WHERE id='exp-net'").fetchone()[0], "ready")
                    self.assertEqual(db.execute("SELECT state FROM tasks WHERE id='dev-bug'").fetchone()[0], "blocked")
                finally:
                    db.close()

    def test_tier2_extracts_sanitizes_dedups_and_caps_selfheal_tasks(self):
        fake_home = "/" + "home" + "/alice"
        fake_ip = ".".join(("100", "64", "0", "1"))
        fake_tok = "ghp" + "_" + ("X" * 20)
        sample_log = (
            "Traceback (most recent call last):\n"
            f'  File "{fake_home}/.agent-autoloop/bin/cron_watchdog.py", line 113, in trigger_delivery_retry\n'
            "    repo_cfg = hub_config.get_repo_config(repo)\n"
            f"AttributeError: module 'hub_config' has no attribute 'get_repo_config' at {fake_ip} with {fake_tok}\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_dir = root / "logs"
            log_dir.mkdir(parents=True)
            (log_dir / "watchdog-cron.log").write_text(sample_log, encoding="utf-8")
            with patch.object(tasks, "ROOT", root), \
                 patch.object(tasks, "REPOSITORIES", ("org/autoloop-hub",)), \
                 patch.object(cron_watchdog, "ROOT", root):
                db = tasks.connect()
                try:
                    state = {"retries": {}, "task_retries": {}, "alerts": {}, "selfheal": {}}
                    now = 1_800_000_000.0
                    queued = cron_watchdog.queue_selfheal_incidents(
                        db, state, now=now, log_dir=log_dir, hub_repo="org/autoloop-hub",
                    )
                    self.assertEqual(len(queued), 1)
                    tid = queued[0]
                    self.assertTrue(tid.startswith("selfheal-"))
                    row = db.execute("SELECT repo, kind, goal FROM tasks WHERE id=?", (tid,)).fetchone()
                    self.assertEqual(row["repo"], "org/autoloop-hub")
                    self.assertEqual(row["kind"], "develop")
                    self.assertNotIn(fake_home, row["goal"])
                    self.assertNotIn(fake_ip, row["goal"])
                    self.assertNotIn(fake_tok, row["goal"])
                    self.assertIn("<HOME>", row["goal"])
                    self.assertIn("<PRIVATE_IP>", row["goal"])
                    self.assertIn("<REDACTED_TOKEN>", row["goal"])

                    # Verify Bearer, sk-proj-, and AKIA credentials are also stripped
                    extra = " ".join([
                        "Bearer " + "tok" + "1234567890",
                        "sk-" + "proj-" + ("Z" * 16),
                        "AKIA" + ("12345678" * 2),
                    ])
                    cleaned_extra = cron_watchdog.sanitize_incident_text(extra)
                    self.assertNotIn("tok1234567890", cleaned_extra)
                    self.assertNotIn("Z" * 16, cleaned_extra)
                    self.assertNotIn("12345678", cleaned_extra)
                    self.assertEqual(cleaned_extra.count("<REDACTED_TOKEN>"), 3)

                    # Second call within 24h deduplicates cleanly
                    queued2 = cron_watchdog.queue_selfheal_incidents(
                        db, state, now=now + 600, log_dir=log_dir, hub_repo="org/autoloop-hub",
                    )
                    self.assertEqual(queued2, [])
                finally:
                    db.close()

    def test_tier3_safe_deploy_rolls_back_instantly_on_canary_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo_dir = base / "repo"
            hub_root = base / "hub_root"
            bin_dir = hub_root / "bin"
            (repo_dir / "hub").mkdir(parents=True)
            (repo_dir / "scripts").mkdir(parents=True)
            bin_dir.mkdir(parents=True)

            # Live known-good version in bin/
            (bin_dir / "worker.py").write_text("VERSION = 'good'\n", encoding="utf-8")
            (bin_dir / "deployed_sha.txt").write_text("oldsha\n", encoding="utf-8")

            # Candidate version in local git repo (modifies worker.py AND adds brand-new module new_mod.py)
            (repo_dir / "hub" / "worker.py").write_text("VERSION = 'broken_candidate'\n", encoding="utf-8")
            (repo_dir / "hub" / "new_mod.py").write_text("NEW = True\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo_dir), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", str(repo_dir), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo_dir), "commit", "-q", "-m", "candidate"], check=True)

            # Canary raises TimeoutExpired -> instant rollback restores VERSION = 'good' AND removes new_mod.py
            def boom(*_a, **_kw):
                raise subprocess.TimeoutExpired(cmd=["test"], timeout=5)

            res_fail = safe_deploy_hub.safe_deploy(
                repo_dir, hub_root, skip_git_fetch=True,
                canary_fn=boom,
            )
            self.assertEqual(res_fail["status"], "rolled_back")
            self.assertIn("TimeoutExpired", res_fail["reason"])
            self.assertEqual((bin_dir / "worker.py").read_text(encoding="utf-8"), "VERSION = 'good'\n")
            self.assertFalse((bin_dir / "new_mod.py").exists(), "Rollback must delete newly added candidate files")
            self.assertEqual((bin_dir / "deployed_sha.txt").read_text(encoding="utf-8"), "oldsha\n")
            self.assertTrue((hub_root / "logs" / "watchdog-alerts.log").exists())

            # Canary passes -> deploys candidate & updates deployed_sha.txt
            res_ok = safe_deploy_hub.safe_deploy(
                repo_dir, hub_root, skip_git_fetch=True,
                canary_fn=lambda *_a, **_kw: (True, "ALL_CANARY_CHECKS_PASSED"),
            )
            self.assertEqual(res_ok["status"], "deployed")
            self.assertEqual((bin_dir / "worker.py").read_text(encoding="utf-8"), "VERSION = 'broken_candidate'\n")

            # Diff path guard rejects unsafe files outside allowlist
            ok_safe, bad_safe = safe_deploy_hub.is_safe_diff(["hub/worker.py", "scripts/safe_deploy_hub.py"])
            self.assertTrue(ok_safe)
            self.assertEqual(bad_safe, [])
            ok_bad, bad_list = safe_deploy_hub.is_safe_diff(["hub/worker.py", ".github/workflows/ci.yml"])
            self.assertFalse(ok_bad)
            self.assertEqual(bad_list, [".github/workflows/ci.yml"])


if __name__ == "__main__":
    unittest.main()
