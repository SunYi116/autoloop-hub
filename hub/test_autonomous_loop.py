#!/usr/bin/env python3
"""Comprehensive regression tests for the 5 autonomous-factory upgrades:
1. Autonomous non-coding scheduler_worker.py (mise, early-exit gates, safety boundaries, TODO stamping)
2. Sandbox allowlisted self-test contracts in worker.py and autofix.py
3. Parallel multi-worktree slot pool, cross-repo concurrent claim(), and PID-aware orphan recovery
4. Deterministic fast-lane vs strict-lane classifier (lane_policy.py) & delivery-autofix.ts wiring
5. Post-merge automatic reflect_worker.py + zero-token brain_index.py progressive wikilink index
6. Isolated Bombadil mock_dashboard_server.py mutation & CSRF state machine
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "hub"))
sys.path.insert(0, str(ROOT / "memory"))
sys.path.insert(0, str(ROOT / "scripts"))

import autofix
import brain_index
import hub_config
import lane_policy
import reflect_worker
import scheduler_worker
import tasks
import worker


class TestAutonomousFactoryV2(unittest.TestCase):
    def test_lane_policy_fast_vs_strict_boundaries(self) -> None:
        policy = {
            "high_risk_paths": ["src/auth/**", "configs/prod*.json"],
            "blocked_paths": [".env"],
            "forbidden_files": ["secrets.txt"],
            "pinned_files": {"configs/frozen.json": "deadbeef"},
            "auto_deliver_labels": ["deliver", "autofix"],
            "fast_lane": {
                "enabled": True,
                "allowed_paths": ["docs/**", "*.md", "tests/**", "hub/test_*.py"],
                "max_files": 4,
                "labels": ["deliver", "autofix", "fast-lane"],
            },
        }
        # Pure docs + tests within limit -> fast
        res_fast = lane_policy.classify_lane("org/repo", ["README.md", "docs/guide.md", "hub/test_foo.py"], policy)
        self.assertEqual(res_fast["lane"], "fast")
        self.assertIn("fast-lane", res_fast["labels"])

        # Disabled fast_lane -> strict
        pol_off = {**policy, "fast_lane": {"enabled": False}}
        self.assertEqual(lane_policy.classify_lane("org/repo", ["README.md"], pol_off)["lane"], "strict")

        # Exceeds max_files -> strict
        many = [f"docs/f{i}.md" for i in range(5)]
        self.assertEqual(lane_policy.classify_lane("org/repo", many, policy)["lane"], "strict")

        # Touches pinned or high-risk path -> strict
        self.assertEqual(lane_policy.classify_lane("org/repo", ["configs/frozen.json"], policy)["lane"], "strict")
        self.assertEqual(lane_policy.classify_lane("org/repo", ["src/auth/login.py"], policy)["lane"], "strict")

        # Touches runtime code outside fast allowlist -> strict
        self.assertEqual(lane_policy.classify_lane("org/repo", ["README.md", "hub/worker.py"], policy)["lane"], "strict")

        # Ensure delivery-autofix.ts wires fast-lane opt-in skip_vm_gate safely
        ts_src = (ROOT / "hub" / "delivery-autofix.ts").read_text(encoding="utf-8")
        self.assertIn("isFastLanePr", ts_src)
        self.assertIn("skip_vm_gate", ts_src)

    def test_sandbox_self_test_authorization_is_opt_in_and_explicit(self) -> None:
        w_off = worker.build_develop_discipline(is_repair=False, attempt=1, sandbox_tests=[])
        self.assertNotIn("Offline sandbox self-test", w_off)

        w_on = worker.build_develop_discipline(
            is_repair=False, attempt=1, sandbox_tests=["python3 scripts/sanitize_check.py", "pytest -q"]
        )
        self.assertIn("Offline sandbox self-test", w_on)
        self.assertIn("python3 scripts/sanitize_check.py", w_on)

        a_off = autofix.build_autofix_discipline(1, "review", sandbox_tests=[])
        self.assertNotIn("沙箱白名单自测", a_off)

        a_on = autofix.build_autofix_discipline(1, "review", sandbox_tests=["pytest -q"])
        self.assertIn("沙箱白名单自测", a_on)
        self.assertIn("pytest -q", a_on)

    def test_parallel_claim_allows_cross_repo_and_blocks_same_repo_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_root = tasks.ROOT
            old_repos = tasks.REPOSITORIES
            try:
                tasks.ROOT = Path(td)
                tasks.REPOSITORIES = ("org/repo-a", "org/repo-b")
                db = tasks.connect()
                tasks.add(db, {"id": "a1", "repo": "org/repo-a", "title": "A1", "goal": "g", "acceptance": "a", "kind": "develop"})
                tasks.add(db, {"id": "a2", "repo": "org/repo-a", "title": "A2", "goal": "g", "acceptance": "a", "kind": "develop"})
                tasks.add(db, {"id": "b1", "repo": "org/repo-b", "title": "B1", "goal": "g", "acceptance": "a", "kind": "develop"})

                with patch.object(hub_config, "allow_same_repo_parallel", return_value=False):
                    t1 = tasks.claim(db, kind="develop", max_running=2)
                    self.assertEqual(t1["id"], "a1")
                    # Second parallel slot must skip a2 (same repo) and claim b1 (different repo)
                    t2 = tasks.claim(db, kind="develop", max_running=2)
                    self.assertEqual(t2["id"], "b1")
                    # Slot limit 2 reached -> returns None
                    self.assertIsNone(tasks.claim(db, kind="develop", max_running=2))

                # If same-repo parallel is explicitly enabled and max_running=3, a2 can be claimed
                with patch.object(hub_config, "allow_same_repo_parallel", return_value=True):
                    t3 = tasks.claim(db, kind="develop", max_running=3)
                    self.assertEqual(t3["id"], "a2")
                db.close()
            finally:
                tasks.ROOT = old_root
                tasks.REPOSITORIES = old_repos

    def test_parallel_slot_pool_and_pid_aware_orphan_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_root = tasks.ROOT
            old_repos = tasks.REPOSITORIES
            try:
                root = Path(td)
                tasks.ROOT = root
                tasks.REPOSITORIES = ("org/repo-a", "org/repo-b")
                s0 = worker.acquire_worker_slot(root, max_slots=2)
                s1 = worker.acquire_worker_slot(root, max_slots=2)
                s2 = worker.acquire_worker_slot(root, max_slots=2)
                self.assertIsNotNone(s0)
                self.assertIsNotNone(s1)
                self.assertIsNone(s2)
                self.assertEqual({s0[0], s1[0]}, {0, 1})
                for _, fp in (s0, s1):
                    hub_config.release_lock(fp)
                    fp.close()

                db = tasks.connect()
                tasks.add(db, {"id": "live-task", "repo": "org/repo-a", "title": "Live", "goal": "g", "acceptance": "a", "kind": "develop"})
                tasks.add(db, {"id": "dead-task", "repo": "org/repo-b", "title": "Dead", "goal": "g", "acceptance": "a", "kind": "develop"})
                with patch.object(hub_config, "allow_same_repo_parallel", return_value=False):
                    tasks.claim(db, kind="develop", max_running=2)
                    tasks.claim(db, kind="develop", max_running=2)
                with db:
                    db.execute("UPDATE tasks SET result=? WHERE id=?", (json.dumps({"worker_pid": 999991}), "live-task"))
                    db.execute("UPDATE tasks SET result=? WHERE id=?", (json.dumps({"worker_pid": 999992}), "dead-task"))

                with patch.object(worker, "pid_alive", side_effect=lambda p: p == 999991):
                    recovered = worker.recover_orphaned_running(db, develop_only=True, max_slots=2)
                self.assertEqual(recovered, ["dead-task"])
                live_state = db.execute("SELECT state FROM tasks WHERE id='live-task'").fetchone()["state"]
                dead_state = db.execute("SELECT state FROM tasks WHERE id='dead-task'").fetchone()["state"]
                self.assertEqual(live_state, "running")
                self.assertEqual(dead_state, "ready")
                db.close()
            finally:
                tasks.ROOT = old_root
                tasks.REPOSITORIES = old_repos

    def test_autonomous_scheduler_mise_safety_guards_and_todo_stamping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_root = tasks.ROOT
            old_repos = tasks.REPOSITORIES
            try:
                root = Path(td)
                tasks.ROOT = root
                tasks.REPOSITORIES = ("org/repo-a",)
                todos = root / "todos.md"
                todos.write_text(
                    "# Backlog\n"
                    "- [ ] [org/repo-a] Add CLI flag test | cover edge cases\n"
                    "- [ ] [org/repo-a] Run final GPU sweep | should be blocked by kind guard\n"
                    "- [x] Already done item\n",
                    encoding="utf-8",
                )
                db = tasks.connect()

                def fake_planner(mise, max_spawn):
                    return {
                        "tasks": [
                            {
                                "todo_index": 0,
                                "id": "auto-cli-flag-test",
                                "repo": "org/repo-a",
                                "title": "Add CLI flag test",
                                "goal": "Add unit test for CLI flag",
                                "acceptance": "Unit test passes",
                                "kind": "develop",
                                "priority": 2,
                                "needs_owner": False,
                            },
                            {
                                "todo_index": 1,
                                "id": "auto-gpu-illegal",
                                "repo": "org/repo-a",
                                "title": "Run final GPU sweep",
                                "goal": "Illegal auto GPU experiment",
                                "acceptance": "Never allowed",
                                "kind": "experiment",
                                "priority": 1,
                                "needs_owner": False,
                            },
                        ]
                    }

                sched_cfg = {
                    "enabled": True,
                    "backlog_files": [str(todos)],
                    "target_queue_depth": 2,
                    "max_spawn_per_cycle": 2,
                    "max_daily_tasks": 5,
                    "cooldown_seconds": 300,
                }
                with patch.object(hub_config, "get_all_repos", return_value=["org/repo-a"]), \
                     patch.object(hub_config, "get_default_repo", return_value="org/repo-a"), \
                     patch.object(hub_config, "scheduler_config", return_value=sched_cfg):
                    res = scheduler_worker.run_scheduler_cycle(db, root, planner=fake_planner, now=1000.0)
                    self.assertEqual(res["status"], "scheduled")
                    self.assertEqual(res["enqueued"], ["auto-cli-flag-test"])
                    self.assertTrue(any(s["reason"] == "disallowed_kind:experiment" for s in res["skipped"]))
                    self.assertIn("<!-- scheduled:auto-cli-flag-test -->", todos.read_text(encoding="utf-8"))

                    # Second cycle within cooldown with same mise hash -> zero-token early exit
                    called = []
                    res2 = scheduler_worker.run_scheduler_cycle(
                        db, root, planner=lambda m, n: called.append(1) or {"tasks": []}, now=1050.0
                    )
                    self.assertEqual(res2["status"], "idle_cooldown")
                    self.assertEqual(called, [])
                db.close()
            finally:
                tasks.ROOT = old_root
                tasks.REPOSITORIES = old_repos

    def test_post_merge_reflect_and_brain_wikilink_index_redacts_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Clean merge with zero friction -> skipped without creating noisy note
            clean = reflect_worker.reflect_merged_commit(root, "org/repo-a", "1111aaaa2222bbbb", commit_subject="docs: typo")
            self.assertEqual(clean["status"], "skipped_clean_merge")

            # Merge with review findings -> writes <50 line sanitized note, updates lint-backlog, rebuilds index.md
            lan_ip = ".".join(["192", "168", "1", "99"])
            res = reflect_worker.reflect_merged_commit(
                root,
                "org/repo-a",
                "3333cccc4444dddd",
                commit_subject="fix: guard path leak",
                changed_files=["hub/autofix.py", "hub/test_worker_improvements.py"],
                repair_turns=2,
                findings=[f"Missing unit test for leak {lan_ip}"],
            )
            self.assertEqual(res["status"], "written")
            self.assertTrue(res["backlog_updated"])
            note_text = Path(res["note_path"]).read_text(encoding="utf-8")
            self.assertNotIn(lan_ip, note_text)
            self.assertIn("<redacted>", note_text)
            self.assertLessEqual(len(note_text.splitlines()), 50)

            idx_path = root / "brain" / "index.md"
            self.assertTrue(idx_path.is_file())
            idx_text = idx_path.read_text(encoding="utf-8")
            self.assertIn("[[lessons/", idx_text)
            self.assertIn("[[lint-backlog]]", idx_text)
            self.assertTrue(brain_index.rebuild_brain_index(root / "brain", check_only=True)["ok"])

            # Idempotent re-run skips duplicate
            dup = reflect_worker.reflect_merged_commit(root, "org/repo-a", "3333cccc4444dddd", repair_turns=2)
            self.assertEqual(dup["status"], "skipped_duplicate")

    def test_mock_dashboard_server_state_mutations_and_routes(self) -> None:
        import mock_dashboard_server as mds

        mds.STATE = mds.initial_state()
        snap = mds.apply_mutation({"action": "toggle_maintenance", "slot_id": "linux:codex", "enabled": True})
        self.assertNotEqual(snap["routes"]["develop"]["selected"], "linux:codex")
        self.assertTrue(snap["routes"]["develop"]["is_failover"])

        snap2 = mds.apply_mutation({"action": "clear_cooldown", "slot_id": "linux:gemini"})
        gemini = next(s for m in snap2["machines"] for s in m["slots"] if s["id"] == "linux:gemini")
        self.assertEqual(gemini["status"], "healthy")


if __name__ == "__main__":
    unittest.main()
