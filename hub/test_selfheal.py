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
sys.path.insert(0, str(ROOT / "memory"))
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

                    # Verify sk_, Bearer, sk-proj-, and AKIA credentials are all stripped
                    extra = " ".join([
                        "sk_" + ("S" * 16),
                        "Bearer " + "tok" + "1234567890",
                        "sk-" + "proj-" + ("Z" * 16),
                        "AKIA" + ("12345678" * 2),
                    ])
                    cleaned_extra = cron_watchdog.sanitize_incident_text(extra)
                    self.assertNotIn("S" * 16, cleaned_extra)
                    self.assertNotIn("tok1234567890", cleaned_extra)
                    self.assertNotIn("Z" * 16, cleaned_extra)
                    self.assertNotIn("12345678", cleaned_extra)
                    self.assertEqual(cleaned_extra.count("<REDACTED_TOKEN>"), 4)

                    # Second call within 24h deduplicates cleanly
                    queued2 = cron_watchdog.queue_selfheal_incidents(
                        db, state, now=now + 600, log_dir=log_dir, hub_repo="org/autoloop-hub",
                    )
                    self.assertEqual(queued2, [])

                    # Expected worker business-guard RuntimeErrors must NOT spawn false selfheal incidents
                    non_bug_tb = (
                        "Traceback (most recent call last):\n"
                        '  File "/srv/autoloop/bin/worker.py", line 681, in execute\n'
                        "    raise RuntimeError('No code changes produced. Inspect report before retrying.')\n"
                        "RuntimeError: No code changes produced. Inspect report before retrying.\n"
                        "Traceback (most recent call last):\n"
                        '  File "/srv/autoloop/bin/worker.py", line 856, in _run_vm_once\n'
                        "    raise RuntimeError('隔离 CPU 检查未返回结果，候选提交已保留。查看任务目录的 VM 日志。')\n"
                        "RuntimeError: 隔离 CPU 检查未返回结果，候选提交已保留。查看任务目录的 VM 日志。\n"
                    )
                    self.assertEqual(cron_watchdog.extract_hub_tracebacks(non_bug_tb, "failure-1.log"), [])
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

            # Canary passes -> deploys candidate & records deployed_files.json; manual --rollback also removes new_mod.py
            res_ok = safe_deploy_hub.safe_deploy(
                repo_dir, hub_root, skip_git_fetch=True,
                canary_fn=lambda *_a, **_kw: (True, "ALL_CANARY_CHECKS_PASSED"),
            )
            self.assertEqual(res_ok["status"], "deployed")
            self.assertEqual((bin_dir / "worker.py").read_text(encoding="utf-8"), "VERSION = 'broken_candidate'\n")
            self.assertTrue((bin_dir / "new_mod.py").exists())
            snap = safe_deploy_hub.latest_snapshot(hub_root / "backups")
            self.assertIsNotNone(snap)
            safe_deploy_hub.restore_snapshot(snap, bin_dir)
            self.assertEqual((bin_dir / "worker.py").read_text(encoding="utf-8"), "VERSION = 'good'\n")
            self.assertFalse((bin_dir / "new_mod.py").exists(), "Manual --rollback must also delete newly added files")

            # Diff path guard rejects unsafe files outside allowlist
            ok_safe, bad_safe = safe_deploy_hub.is_safe_diff(["hub/worker.py", "scripts/safe_deploy_hub.py"])
            self.assertTrue(ok_safe)
            self.assertEqual(bad_safe, [])
            ok_bad, bad_list = safe_deploy_hub.is_safe_diff(["hub/worker.py", ".github/workflows/ci.yml"])
            self.assertFalse(ok_bad)
            self.assertEqual(bad_list, [".github/workflows/ci.yml"])

    def test_post_deploy_runtime_rollback_and_post_merge_main_revert(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bin_dir = root / "bin"
            bin_dir.mkdir(parents=True)
            (bin_dir / "deployed_sha.txt").write_text("deadbeef12345678\n", encoding="utf-8")
            (bin_dir / "deployed_files.json").write_text(json.dumps(["worker.py"]), encoding="utf-8")

            state = {"retries": {}, "task_retries": {}, "alerts": {}, "selfheal": {}}
            now = (bin_dir / "deployed_sha.txt").stat().st_mtime + 120
            called = []
            rolled = cron_watchdog.maybe_rollback_recent_deploy(
                [{"module": "worker.py", "exc_type": "RuntimeError"}],
                state,
                now=now,
                bin_dir=bin_dir,
                rollback_runner=lambda sha: (called.append(sha) or True),
                alert_log=root / "logs" / "alerts.log",
            )
            self.assertEqual(rolled, "deadbeef12345678")
            self.assertEqual(called, ["deadbeef12345678"])

            # Post-merge main CI regression queues clean revert PR task
            with patch.object(tasks, "ROOT", root), patch.object(tasks, "REPOSITORIES", ("org/app",)):
                db = tasks.connect()
                try:
                    runs = [
                        {"headSha": "bad0000000001111", "status": "completed", "conclusion": "failure", "workflowName": "CI"},
                        {"headSha": "good000000000000", "status": "completed", "conclusion": "success", "workflowName": "CI"},
                    ]
                    queued = cron_watchdog.check_post_merge_main_ci(
                        db, ["org/app"], state, now=now, gh_bin="gh", runs_fn=lambda _r, _g: runs,
                    )
                    self.assertEqual(queued, ["revert-main-bad000000000"])
                    row = db.execute("SELECT repo, kind, goal FROM tasks WHERE id=?", (queued[0],)).fetchone()
                    self.assertEqual(row["repo"], "org/app")
                    self.assertIn("git revert --no-edit bad0000000001111", row["goal"])
                finally:
                    db.close()

    def test_tier1_retries_review_unavailable_and_worker_salvages_completed_stdout(self):
        import worker

        # 1. Watchdog Tier-1 matches Chinese review_unavailable error and diagnosis.kind,
        # while still refusing real review_failed findings or code tracebacks.
        self.assertTrue(
            cron_watchdog.is_transient_task_error(
                "Codex独立审查尚未完成，候选提交已保留且未提交草稿PR，当前不具备安全推进条件。"
            )
        )
        self.assertTrue(
            cron_watchdog.is_transient_task_error(
                "unknown localized hold message",
                json.dumps({"diagnosis": {"kind": "review_unavailable"}}),
            )
        )
        self.assertFalse(
            cron_watchdog.is_transient_task_error(
                "Codex 审查提出问题：real bug",
                json.dumps({"diagnosis": {"kind": "review_failed"}}),
            )
        )
        self.assertFalse(
            cron_watchdog.is_transient_task_error(
                "AttributeError: broken",
                json.dumps({"diagnosis": {"kind": "review_unavailable"}}),
            )
        )

        # 2. Worker salvages valid completed JSON agent_message emitted before TimeoutExpired
        with tempfile.TemporaryDirectory() as tmp:
            stdout_file = Path(tmp) / "codex-review-1.stdout"
            stdout_file.write_text(
                "\n".join([
                    json.dumps({"type": "item.started", "item": {"id": "1", "type": "reasoning"}}),
                    json.dumps({
                        "type": "item.completed",
                        "item": {
                            "id": "2",
                            "type": "agent_message",
                            "text": json.dumps({"findings": ["file.py:10 real bug"], "suggestions": ["minor style"]}),
                        },
                    }),
                ]),
                encoding="utf-8",
            )
            salvaged = worker._salvage_review_stdout(stdout_file)
            self.assertEqual(salvaged, {"findings": ["file.py:10 real bug"], "suggestions": ["minor style"]})

            bad_stdout = Path(tmp) / "incomplete.stdout"
            bad_stdout.write_text('{"type":"item.started"}\n', encoding="utf-8")
            self.assertIsNone(worker._salvage_review_stdout(bad_stdout))

        # 3. Single-gate pre-PR review skips repos with auto-delivery labels enabled (both main & VM-repair paths)
        with patch.object(worker.hub_config, "auto_deliver_labels", return_value=["deliver", "autofix"]):
            self.assertTrue(worker.should_skip_pre_pr_review("org/demo-repo", False))
        with patch.object(worker.hub_config, "auto_deliver_labels", return_value=[]):
            self.assertFalse(worker.should_skip_pre_pr_review("org/no-delivery-repo", False))
            self.assertTrue(worker.should_skip_pre_pr_review("org/no-delivery-repo", True))

        # Guard: no remaining raw `if repo != REPO:` guards around review_candidate() in worker.py
        worker_src = (ROOT / "hub" / "worker.py").read_text(encoding="utf-8")
        self.assertNotIn("if repo != REPO:", worker_src)

        # 4. Real run_queue() path: when review_unavailable has a candidate head and triage returns 'hold',
        # run_queue() must still fall back to tasks.requeue() instead of hard-blocking.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(tasks, "ROOT", root), \
                 patch.object(tasks, "REPOSITORIES", ("org/demo-repo",)), \
                 patch.object(worker.tasks, "ROOT", root), \
                 patch.object(worker.tasks, "REPOSITORIES", ("org/demo-repo",)), \
                 patch.object(worker.telemetry, "step", return_value=None), \
                 patch.object(worker, "record_failure", return_value=None), \
                 patch.object(worker, "candidate_head", return_value="a" * 40), \
                 patch.object(worker, "execute", side_effect=worker.claude_bridge.BridgeFailure("review_unavailable", "timeout")), \
                 patch.object(worker.receipt_triage, "diagnose", return_value={"decision": "hold", "summary": "hold", "source": "triage"}):
                db = tasks.connect()
                try:
                    now_ts = datetime.now(timezone.utc).isoformat()
                    db.execute(
                        "INSERT INTO tasks (id, title, goal, acceptance, priority, dependencies, kind, state, created, updated, result, error, attempts, repo, spec, not_before) "
                        "VALUES ('dev-requeue-test', 't', 'g', 'a', 1, '[]', 'develop', 'ready', ?, ?, '{}', '', 0, 'org/demo-repo', '{}', NULL)",
                        (now_ts, now_ts),
                    )
                    db.commit()
                    worker.run_queue(db, develop_only=True)
                    row = db.execute("SELECT state, result FROM tasks WHERE id='dev-requeue-test'").fetchone()
                    self.assertEqual(row["state"], "ready")
                    res = json.loads(row["result"] or "{}")
                    self.assertIn("auto_resume", res)
                    self.assertEqual(res["auto_resume"]["kind"], "review_unavailable")
                finally:
                    db.close()


if __name__ == "__main__":
    unittest.main()
