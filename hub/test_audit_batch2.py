#!/usr/bin/env python3
"""Regression tests for full-repo audit Batch 2 (deadlocks, concurrency, GPU, autofix & watchdogs)."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

HUB_DIR = Path(__file__).resolve().parent
REPO_ROOT = HUB_DIR.parent
for _p in (HUB_DIR, REPO_ROOT / "memory"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import codex_failover  # noqa: E402
import cron_doctor  # noqa: E402
import cron_experiment_archive_guard  # noqa: E402
import cron_quota_resume  # noqa: E402
import cron_watchdog  # noqa: E402
import gpu_worker  # noqa: E402
import hub_config  # noqa: E402
import routine_worker  # noqa: E402
import tasks  # noqa: E402


class TestAuditBatch2DeadlocksAndRecovery(unittest.TestCase):
    def test_routine_lane_allows_parallel_personal_routine_and_recovers_expired_lease(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_root = tasks.ROOT
            try:
                tasks.ROOT = Path(td)
                with closing(tasks.connect()) as db:
                    tasks.add(db, {"id": "rt-1", "kind": "routine", "title": "t1", "goal": "g1", "acceptance": "a1", "spec": {"capability": "linux-text"}})
                    tasks.add(db, {"id": "rt-2", "kind": "routine", "title": "t2", "goal": "g2", "acceptance": "a2", "spec": {"capability": "mac-desktop"}})
                    c1 = routine_worker.hub_claim_routine_task(db, node_capabilities=["linux-text"], force=True)
                    c2 = routine_worker.hub_claim_routine_task(db, node_capabilities=["mac-desktop"], force=True)
                    self.assertEqual(c1["status"], "claimed")
                    self.assertEqual(c2["status"], "claimed")
                    self.assertEqual(c1["task"]["id"], "rt-1")
                    self.assertEqual(c2["task"]["id"], "rt-2")

                    # Expire rt-1 lease and verify automatic orphan recovery requeues it
                    res1 = json.loads(c1["task"]["result"])
                    self.assertIn("lease_expires_at", res1)
                    rec = routine_worker.recover_expired_routine_orphans(db, now=res1["lease_expires_at"] + 10)
                    self.assertIn("rt-1", rec)
                    row = db.execute("SELECT state FROM tasks WHERE id='rt-1'").fetchone()
                    self.assertEqual(row["state"], "ready")
            finally:
                tasks.ROOT = old_root

    def test_gpu_worker_survives_corrupt_receipt_json_during_orphan_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_root = tasks.ROOT
            old_exp = gpu_worker.EXPERIMENTS
            try:
                root = Path(td)
                tasks.ROOT = root
                gpu_worker.EXPERIMENTS = root / "experiments"
                with closing(tasks.connect()) as db:
                    tasks.add(
                        db,
                        {
                            "id": "exp-corrupt",
                            "kind": "experiment",
                            "title": "corrupt receipt test",
                            "goal": "verify recovery",
                            "acceptance": "blocked cleanly",
                            "spec": {"runner": "dummy"},
                        },
                    )
                    db.execute("UPDATE tasks SET state='running' WHERE id='exp-corrupt'")
                    db.commit()
                    exp_dir = gpu_worker.EXPERIMENTS / "exp-corrupt"
                    exp_dir.mkdir(parents=True)
                    (exp_dir / "receipt.json").write_text("{truncated json", encoding="utf-8")
                    recovered = gpu_worker.recover_orphans(db)
                    self.assertEqual(recovered, ["exp-corrupt"])
                    row = db.execute("SELECT state, result FROM tasks WHERE id='exp-corrupt'").fetchone()
                    self.assertEqual(row["state"], "blocked")
                    self.assertIn("corrupt receipt.json", row["result"])
            finally:
                tasks.ROOT = old_root
                gpu_worker.EXPERIMENTS = old_exp

    def test_archive_guard_uses_named_emit_flags_and_handles_corrupt_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_p = root / "state.json"
            state_p.write_text("{bad json", encoding="utf-8")
            loaded = cron_experiment_archive_guard.load_state(state_p)
            self.assertEqual(loaded, {"backed_up": {}, "alerted": {}})

            exp_dir = root / "exp-a" / "results"
            exp_dir.mkdir(parents=True)
            (exp_dir / "EXP_DONE").write_text("done\n", encoding="utf-8")
            (exp_dir / "metrics.json").write_text('{"ok": true}\n', encoding="utf-8")
            fake_cli = root / "agent-autoloop"
            fake_cli.write_text("#!/bin/sh\n", encoding="utf-8")
            seen_cmds: list[list[str]] = []

            def fake_run(cmd, **kwargs):
                seen_cmds.append(list(cmd))
                return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

            res = cron_experiment_archive_guard.run_guard(
                work_dir=root,
                backup_root=root / "backups",
                state_path=state_p,
                log_path=root / "alerts.log",
                cli_path=fake_cli,
                grace_seconds=0,
                runner=fake_run,
            )
            self.assertEqual(len(res["newly_alerted"]), 1)
            self.assertEqual(seen_cmds[0][1:3], ["emit", "experiment.unarchived"])
            self.assertNotIn("--json", seen_cmds[0])

    def test_codex_failover_pushes_skipped_slots_behind_healthy_fallbacks(self) -> None:
        import ai_router
        fake_sel = {
            "selected": "win:claude",
            "skipped": [{"slot": "linux:codex", "reason": "冷却中"}],
        }
        fake_pol = {"routes": {"review": ["linux:codex", "win:claude", "linux:dsh"]}}
        with patch.object(ai_router, "POLICY_PATH", Path(__file__)), \
             patch.object(ai_router, "select_slot", return_value=fake_sel), \
             patch.object(ai_router, "_load_policy", return_value=fake_pol):
            chain = codex_failover.select_review_chain()
        self.assertEqual(chain, ["win:claude", "linux:dsh", "linux:codex"])

    def test_cron_doctor_clears_dedup_hash_upon_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hash_file = root / "state" / "last_doctor_alert_hash.txt"
            hash_file.parent.mkdir(parents=True)
            hash_file.write_text("stalehash\n", encoding="utf-8")
            with patch.object(cron_doctor, "check_vm_ci_profiles", return_value={"ok": True, "status": "ok", "profiles": [], "missing": []}), \
                 patch.object(cron_doctor, "check_model_channels", return_value={"ok": True, "channels": {}}), \
                 patch.object(cron_doctor, "check_memory_and_brain", return_value={"ok": True, "components": {}}), \
                 patch.object(cron_doctor, "check_repo_drift", return_value={"ok": True, "status": "ok"}):
                rep = cron_doctor.run_doctor(root, skip_llm=True, emit_alert=True)
            self.assertTrue(rep["ok"])
            self.assertFalse(hash_file.exists())

    def test_cron_watchdog_groups_main_ci_by_workflow_and_quota_resume_uses_updated_ts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_root = tasks.ROOT
            try:
                tasks.ROOT = Path(td)
                with closing(tasks.connect()) as db:
                    runs = [
                        {"headSha": "bbbbbbbbbbbb", "status": "completed", "conclusion": "failure", "workflowName": "Nightly"},
                        {"headSha": "aaaaaaaaaaaa", "status": "completed", "conclusion": "success", "workflowName": "CI"},
                    ]
                    state: dict = {"retries": {}, "task_retries": {}, "alerts": {}, "selfheal": {}}
                    # Different workflow names must NOT trigger a false revert PR
                    queued = cron_watchdog.check_post_merge_main_ci(
                        db, [hub_config.get_default_repo()], state, now=time.time(), gh_bin="gh",
                        runs_fn=lambda r, g: runs, dry_run=True,
                    )
                    self.assertEqual(queued, [])
            finally:
                tasks.ROOT = old_root

        # find_limit_evidence with no log files uses updated_at (not sliding time.time())
        old_upd = "2027-01-01T00:00:00+00:00"
        is_lim, resume_ts, _ = cron_quota_resume.find_limit_evidence(
            "nonexistent-task-id-xyz", "usage limit reached", updated_at=old_upd
        )
        self.assertTrue(is_lim)
        self.assertLess(resume_ts, time.time())


if __name__ == "__main__":
    unittest.main()
