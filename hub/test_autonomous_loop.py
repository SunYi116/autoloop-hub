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

        # Ensure delivery-autofix.ts re-verifies PR changed files before allowing fast-lane VM skip
        ts_src = (ROOT / "hub" / "delivery-autofix.ts").read_text(encoding="utf-8")
        self.assertIn("isFastLanePr", ts_src)
        self.assertIn("skip_vm_gate", ts_src)
        self.assertIn("isFastLaneFilesSafe", ts_src)
        self.assertIn("pulls/${current.number}/files?per_page=100", ts_src)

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
                try:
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
                finally:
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
            # Clean merge with zero friction -> skipped without poisoning reflect_state
            clean = reflect_worker.reflect_merged_commit(root, "org/repo-a", "1111aaaa2222bbbb", commit_subject="docs: typo")
            self.assertEqual(clean["status"], "skipped_clean_merge")
            # Subsequent call with real friction on the same SHA must still write a note
            upgraded = reflect_worker.reflect_merged_commit(
                root, "org/repo-a", "1111aaaa2222bbbb", commit_subject="docs: typo", repair_turns=1, findings=["fixed broken link"]
            )
            self.assertEqual(upgraded["status"], "written")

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

    def test_sandbox_subprocess_env_disables_gpu_and_strips_unrelated_secrets(self) -> None:
        base = {
            "PATH": "/usr/bin",
            "GH_TOKEN": "ghp_dummy_secret_value",
            "FEISHU_WEBHOOK_URL": "https://example.invalid/hook",
            "DEEPSEEK_API_KEY": "sk-dummy-ds",
            "GW_CUSTOM_KEY": "keep-this-provider-key",
            "CUDA_VISIBLE_DEVICES": "0,1",
        }
        prov = {
            "name": "gw",
            "base_url": "https://example.invalid/v1",
            "wire_api": "responses",
            "env_key": "GW_CUSTOM_KEY",
            "model": "gpt-custom",
        }
        with patch.object(hub_config, "load_hub_config", return_value={"codex_provider": prov}):
            env = hub_config.sandbox_subprocess_env(base)
        self.assertEqual(env["CUDA_VISIBLE_DEVICES"], "")
        self.assertEqual(env["NVIDIA_VISIBLE_DEVICES"], "none")
        self.assertNotIn("GH_TOKEN", env)
        self.assertNotIn("FEISHU_WEBHOOK_URL", env)
        self.assertNotIn("DEEPSEEK_API_KEY", env)
        self.assertEqual(env["GW_CUSTOM_KEY"], "keep-this-provider-key")

        # Without a custom codex_provider, standard OPENAI_API_KEY must be preserved
        fake_openai_key = "sk-" + "standard-codex-key"
        base_openai = {**base, "OPENAI_API_KEY": fake_openai_key}
        with patch.object(hub_config, "load_hub_config", return_value={}):
            env2 = hub_config.sandbox_subprocess_env(base_openai)
        self.assertEqual(env2["OPENAI_API_KEY"], fake_openai_key)
        self.assertNotIn("GH_TOKEN", env2)
        self.assertEqual(env2["CUDA_VISIBLE_DEVICES"], "")

    def test_separate_plan_lane_decouples_plan_lock_and_develop_claim(self) -> None:
        import plan_worker

        with tempfile.TemporaryDirectory() as td:
            old_root = tasks.ROOT
            old_repos = tasks.REPOSITORIES
            try:
                tasks.ROOT = Path(td)
                tasks.REPOSITORIES = ("org/repo-a",)
                db = tasks.connect()
                tasks.add(db, {"id": "p1", "repo": "org/repo-a", "title": "Plan 1", "goal": "g", "acceptance": "a", "kind": "plan"})
                tasks.add(db, {"id": "d1", "repo": "org/repo-a", "title": "Dev 1", "goal": "g", "acceptance": "a", "kind": "develop"})

                with patch.object(hub_config, "separate_plan_lane", return_value=True):
                    self.assertEqual(plan_worker.plan_lock_path().name, "plan.lock")
                    t_plan = tasks.claim(db, kind="plan", separate_plan_lane=True, worker_pid=55501)
                    self.assertEqual(t_plan["id"], "p1")
                    self.assertEqual(json.loads(t_plan["result"])["worker_pid"], 55501)
                    # Running plan task must NOT be recovered by worker.py when separate_plan_lane=True
                    self.assertEqual(worker.recover_orphaned_running(db, develop_only=False, max_slots=2, separate_plan_lane=True), [])
                    self.assertEqual(db.execute("SELECT state FROM tasks WHERE id='p1'").fetchone()["state"], "running")
                    # With separate_plan_lane=True, kind=None claims only develop and never steals plan
                    t_dev = tasks.claim(db, kind=None, max_running=2, separate_plan_lane=True, worker_pid=55502, worker_slot=1)
                    self.assertEqual(t_dev["id"], "d1")
                    self.assertEqual(json.loads(t_dev["result"])["worker_pid"], 55502)
                    self.assertEqual(json.loads(t_dev["result"])["worker_slot"], 1)
                db.close()
            finally:
                tasks.ROOT = old_root
                tasks.REPOSITORIES = old_repos

    def test_ops_manager_deepseek_default_redline_downgrade_and_5_actions(self) -> None:
        with patch.object(hub_config, "load_hub_config", return_value={}):
            self.assertEqual(hub_config.scheduler_config()["provider"], "deepseek")
        with tempfile.TemporaryDirectory() as td:
            old_root = tasks.ROOT
            old_repos = tasks.REPOSITORIES
            try:
                root = Path(td)
                tasks.ROOT = root
                tasks.REPOSITORIES = ("org/eng-repo", "org/research-repo")
                todos = root / "todos.md"
                todos.write_text(
                    "- [ ] [org/eng-repo] Update scale_up_prod training contract | needs plan\n"
                    "- [ ] [org/eng-repo] Tidy CLI help text | safe quick fix\n",
                    encoding="utf-8",
                )
                db = tasks.connect()
                tasks.add(db, {"id": "r-ready", "repo": "org/eng-repo", "title": "Ready", "goal": "g", "acceptance": "a", "kind": "develop", "priority": 3})
                tasks.add(db, {"id": "b-transient", "repo": "org/eng-repo", "title": "Blocked net", "goal": "g", "acceptance": "a", "kind": "develop"})
                tasks.add(db, {"id": "b-scope", "repo": "org/eng-repo", "title": "Blocked scope", "goal": "g", "acceptance": "a", "kind": "develop"})
                tasks.add(db, {"id": "b-decision", "repo": "org/eng-repo", "title": "Blocked decision", "goal": "g", "acceptance": "a", "kind": "plan"})
                with db:
                    db.execute(
                        "UPDATE tasks SET state='blocked', result=?, error='网络抖动' WHERE id='b-transient'",
                        (json.dumps({"diagnosis": {"kind": "model_network"}}),),
                    )
                    db.execute(
                        "UPDATE tasks SET state='blocked', result=?, error='现有任务权限不足，或候选改动超出允许的文件范围。' WHERE id='b-scope'",
                        (json.dumps({"diagnosis": {"kind": "scope"}}),),
                    )
                    db.execute(
                        "UPDATE tasks SET state='blocked', result=?, error='请选择实验方案 A 还是 B？' WHERE id='b-decision'",
                        (json.dumps({"hold": "decision"}),),
                    )

                def fake_ops_planner(mise, max_spawn):
                    return {
                        "actions": [
                            {
                                "action": "create_task",
                                "todo_index": 0,
                                "id": "auto-scale-up-prod",
                                "repo": "org/eng-repo",
                                "title": "Update scale_up_prod config",
                                "goal": "Touch scale_up_prod.json",
                                "acceptance": "Reviewed",
                                "kind": "develop",
                                "priority": 1,
                            },
                            {
                                "action": "create_task",
                                "todo_index": 1,
                                "id": "auto-eng-help",
                                "repo": "org/eng-repo",
                                "title": "Tidy CLI help text",
                                "goal": "Improve help string",
                                "acceptance": "Tests pass",
                                "kind": "develop",
                                "priority": 2,
                            },
                            {"action": "reprioritize", "task_id": "r-ready", "priority": 0, "reason": "unblock downstream"},
                            {"action": "retry_task", "task_id": "b-transient", "reason": "network recovered"},
                            {"action": "retry_task", "task_id": "b-scope", "reason": "should be rejected by allowlist"},
                            {"action": "retry_task", "task_id": "b-decision", "reason": "should never bypass owner decision"},
                            {"action": "post_digest", "summary_md": "## 今日中台简报\n- 需你拍板：1 项"},
                            {"action": "escalate_card", "repo": "org/research-repo", "title": "架构变更待确认", "reason": "涉及主线实验"},
                            {"action": "shell_exec", "cmd": "rm -rf /"},
                        ]
                    }

                sched_cfg = {
                    "enabled": True,
                    "provider": "deepseek",
                    "backlog_files": [str(todos)],
                    "auto_enqueue_repos": ["org/eng-repo"],
                    "proposal_only_repos": ["org/research-repo"],
                    "target_queue_depth": 5,
                    "max_spawn_per_cycle": 3,
                    "max_daily_tasks": 10,
                    "cooldown_seconds": 300,
                }
                with patch.object(hub_config, "get_all_repos", return_value=["org/eng-repo", "org/research-repo"]), \
                     patch.object(hub_config, "get_default_repo", return_value="org/eng-repo"), \
                     patch.object(hub_config, "scheduler_config", return_value=sched_cfg):
                    res = scheduler_worker.run_scheduler_cycle(db, root, planner=fake_ops_planner, force=True)

                # Underscore-suffixed scale_up_* keyword MUST downgrade even in auto_enqueue repo
                kind_redline = db.execute("SELECT kind FROM tasks WHERE id='auto-scale-up-prod'").fetchone()["kind"]
                kind_eng = db.execute("SELECT kind FROM tasks WHERE id='auto-eng-help'").fetchone()["kind"]
                self.assertEqual(kind_redline, "plan")
                self.assertEqual(kind_eng, "develop")
                self.assertEqual(db.execute("SELECT priority FROM tasks WHERE id='r-ready'").fetchone()["priority"], 0)
                self.assertEqual(db.execute("SELECT state FROM tasks WHERE id='b-transient'").fetchone()["state"], "ready")
                self.assertEqual(db.execute("SELECT state FROM tasks WHERE id='b-scope'").fetchone()["state"], "blocked")
                self.assertEqual(db.execute("SELECT state FROM tasks WHERE id='b-decision'").fetchone()["state"], "blocked")
                self.assertTrue(res["digest_written"])
                self.assertTrue((root / "state" / "latest_ops_digest.md").is_file())
                self.assertEqual(len(res["escalations"]), 1)
                self.assertTrue(any(s.get("reason") == "disallowed_action" for s in res["skipped"]))
                self.assertEqual(sum(1 for s in res["skipped"] if s.get("reason") == "not_safely_retryable"), 2)

                # Disabled scheduler returns disabled; digest_mode when queue full allows 0 spawns
                disabled_cfg = {**sched_cfg, "enabled": False, "target_queue_depth": 1}
                with patch.object(hub_config, "get_all_repos", return_value=["org/eng-repo"]), \
                     patch.object(hub_config, "get_default_repo", return_value="org/eng-repo"), \
                     patch.object(hub_config, "scheduler_config", return_value=disabled_cfg):
                    self.assertEqual(scheduler_worker.run_scheduler_cycle(db, root)["status"], "disabled")
                    res_dig = scheduler_worker.run_scheduler_cycle(
                        db, root, planner=fake_ops_planner, digest_mode=True
                    )
                    self.assertEqual(res_dig["enqueued"], [])
                    self.assertTrue(res_dig["digest_written"])
                db.close()
            finally:
                tasks.ROOT = old_root
                tasks.REPOSITORIES = old_repos

    def test_ops_state_includes_experiment_lane_and_lint_backlog_count(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_root = tasks.ROOT
            old_repos = tasks.REPOSITORIES
            try:
                root = Path(td)
                tasks.ROOT = root
                tasks.REPOSITORIES = ("org/repo-a",)
                (root / "brain").mkdir(parents=True)
                (root / "brain" / "lint-backlog.md").write_text(
                    "# Backlog\n- [ ] Add guard A\n- [x] Done guard\n- [ ] Add guard B\n",
                    encoding="utf-8",
                )
                db = tasks.connect()
                tasks.add(
                    db,
                    {
                        "id": "exp-1",
                        "repo": "org/repo-a",
                        "title": "GPU Sweep",
                        "goal": "g",
                        "acceptance": "a",
                        "kind": "experiment",
                        "spec": {"runner": "demo"},
                    },
                )
                tasks.claim(db, kind="experiment")
                with patch.object(hub_config, "get_all_repos", return_value=["org/repo-a"]), \
                     patch.object(hub_config, "get_default_repo", return_value="org/repo-a"):
                    mise = scheduler_worker.build_mise(db, root)
                self.assertEqual(mise["lint_backlog_count"], 2)
                self.assertEqual(mise["experiment_lane"]["counts"]["running"], 1)
                self.assertEqual(mise["experiment_lane"]["running"][0]["id"], "exp-1")
                db.close()
            finally:
                tasks.ROOT = old_root
                tasks.REPOSITORIES = old_repos

    def test_worker_fast_lane_skip_vm_gate_runs_before_vm_ci(self) -> None:
        worker_src = (ROOT / "hub" / "worker.py").read_text(encoding="utf-8")
        idx_classify = worker_src.index("lane_info, skip_vm_for_fast = _classify_candidate_lane(sha)")
        idx_vm = worker_src.index("vm, record = _run_vm_once(sha)")
        self.assertLess(idx_classify, idx_vm)
        self.assertIn("'id': 'fast-lane-skipped'", worker_src)

    def test_brain_lesson_retrieval_enforces_hard_privacy_and_repo_scope(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            brain = Path(td) / "brain"
            (brain / "lessons").mkdir(parents=True)
            (brain / "portfolio").mkdir(parents=True)
            (brain / "preferences").mkdir(parents=True)

            # Personal/academic files containing identical keywords MUST NEVER be returned.
            (brain / "portfolio" / "2027-01-report.md").write_text(
                "# Confidential Coursework Report\n- Repo: `org/repo-a`\nContains sandbox_subprocess_env secret note.\n",
                encoding="utf-8",
            )
            (brain / "preferences" / "ppt-style.md").write_text(
                "# Personal PPT Preferences\nsandbox_subprocess_env styling note.\n",
                encoding="utf-8",
            )
            # Engineering lessons: matching repo, general engineering, and unrelated repo.
            (brain / "lessons" / "2027-01-01-sandbox-env.md").write_text(
                "# Strip secrets in sandbox_subprocess_env\n- Repo: `org/repo-a`\n- Always unset GH_TOKEN before running pytest.\n",
                encoding="utf-8",
            )
            (brain / "lessons" / "2027-01-02-general-guard.md").write_text(
                "# Add regression guard on review failure\n- Repo: `general-engineering`\n- Codify sandbox_subprocess_env checks.\n",
                encoding="utf-8",
            )
            (brain / "lessons" / "2027-01-02-other-repo.md").write_text(
                "# Other repo sandbox_subprocess_env note\n- Repo: `org/repo-b`\n- Should be filtered out for repo-a.\n",
                encoding="utf-8",
            )

            hits = brain_index.retrieve_relevant_lessons(
                brain,
                "org/repo-a",
                "Fix sandbox_subprocess_env secret handling",
                limit=4,
            )
            stems = [h["stem"] for h in hits]
            self.assertIn("2027-01-01-sandbox-env", stems)
            self.assertIn("2027-01-02-general-guard", stems)
            self.assertNotIn("2027-01-02-other-repo", stems)
            self.assertNotIn("2027-01-report", stems)
            self.assertNotIn("ppt-style", stems)
            rendered = brain_index.format_lessons_context(hits)
            self.assertIn("Historical engineering lessons", rendered)
            self.assertNotIn("Confidential Coursework", rendered)
            self.assertNotIn("Personal PPT", rendered)

            # Verify worker.py and plan_worker.py wire retrieve_relevant_lessons cleanly.
            worker_src = (ROOT / "hub" / "worker.py").read_text(encoding="utf-8")
            plan_src = (ROOT / "hub" / "plan_worker.py").read_text(encoding="utf-8")
            self.assertIn("brain_index.retrieve_relevant_lessons", worker_src)
            self.assertIn("brain_index.retrieve_relevant_lessons", plan_src)

    def test_recurring_lint_backlog_auto_promotion_and_proposal_downgrade(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_root = tasks.ROOT
            old_repos = tasks.REPOSITORIES
            try:
                root = Path(td)
                tasks.ROOT = root
                tasks.REPOSITORIES = ("org/eng-repo", "org/research-repo")
                (root / "brain").mkdir(parents=True)
                (root / "brain" / "lint-backlog.md").write_text(
                    "# Lint Backlog\n\n"
                    "- [ ] Missing sanitize guard on path output (org/eng-repo@11111111) -> [[lessons/a]]\n"
                    "- [ ] Missing sanitize guard on path output (org/eng-repo@22222222) -> [[lessons/b]]\n"
                    "- [ ] Missing contract SHA check (org/research-repo@33333333) -> [[lessons/c]]\n"
                    "- [ ] Missing contract SHA check (org/research-repo@44444444) -> [[lessons/d]]\n"
                    "- [ ] Single occurrence only (org/eng-repo@55555555) -> [[lessons/e]]\n",
                    encoding="utf-8",
                )
                cands = reflect_worker.find_recurring_lint_candidates(root, min_count=2)
                self.assertEqual(len(cands), 2)
                self.assertEqual({c["repo"] for c in cands}, {"org/eng-repo", "org/research-repo"})

                db = tasks.connect()
                sched_cfg = {
                    "enabled": True,
                    "provider": "deterministic",
                    "auto_enqueue_repos": ["org/eng-repo"],
                    "proposal_only_repos": ["org/research-repo"],
                    "target_queue_depth": 4,
                    "max_spawn_per_cycle": 3,
                    "max_daily_tasks": 10,
                    "cooldown_seconds": 300,
                }
                with patch.object(hub_config, "get_all_repos", return_value=["org/eng-repo", "org/research-repo"]), \
                     patch.object(hub_config, "get_default_repo", return_value="org/eng-repo"), \
                     patch.object(hub_config, "scheduler_config", return_value=sched_cfg):
                    promoted, downgraded = scheduler_worker.promote_recurring_lint_tasks(
                        db, root, sched_cfg, max_promote=2, budget_left=2
                    )
                    self.assertEqual(len(promoted), 2)
                    rows = {r["repo"]: r["kind"] for r in db.execute("SELECT repo, kind FROM tasks").fetchall()}
                    self.assertEqual(rows["org/eng-repo"], "develop")
                    self.assertEqual(rows["org/research-repo"], "plan")
                    self.assertEqual(len(downgraded), 1)
                    # Re-running must be idempotent because lines were stamped with <!-- promoted:... -->
                    cands_after = reflect_worker.find_recurring_lint_candidates(root, min_count=2)
                    self.assertEqual(cands_after, [])
                db.close()
            finally:
                tasks.ROOT = old_root
                tasks.REPOSITORIES = old_repos

    def test_ambiguity_clarification_batched_card_and_bulk_reply_parser(self) -> None:
        vague = {"repo": "org/eng-repo", "title": "优化一下", "details": ""}
        clar = scheduler_worker.needs_clarification(vague)
        self.assertIsNotNone(clar)
        self.assertEqual(len(clar["lines"]), 4)
        self.assertEqual(clar["recommended"], "A")

        concrete = {"repo": "org/eng-repo", "title": "Fix hub/worker.py lock race", "details": ""}
        self.assertIsNone(scheduler_worker.needs_clarification(concrete))
        detailed = {"repo": "org/eng-repo", "title": "优化一下", "details": "把 README 命令表补全"}
        self.assertIsNone(scheduler_worker.needs_clarification(detailed))

        with tempfile.TemporaryDirectory() as td:
            old_root = tasks.ROOT
            old_repos = tasks.REPOSITORIES
            try:
                root = Path(td)
                tasks.ROOT = root
                tasks.REPOSITORIES = ("org/eng-repo",)
                todos = root / "todos.md"
                todos.write_text("- [ ] [org/eng-repo] 优化一下\n", encoding="utf-8")
                db = tasks.connect()
                sched_cfg = {
                    "enabled": True,
                    "provider": "deterministic",
                    "auto_enqueue_repos": ["org/eng-repo"],
                    "proposal_only_repos": [],
                    "target_queue_depth": 2,
                    "max_spawn_per_cycle": 2,
                    "max_daily_tasks": 10,
                    "cooldown_seconds": 300,
                }
                with patch.object(hub_config, "get_all_repos", return_value=["org/eng-repo"]), \
                     patch.object(hub_config, "get_default_repo", return_value="org/eng-repo"), \
                     patch.object(hub_config, "scheduler_config", return_value=sched_cfg):
                    res = scheduler_worker.run_scheduler_cycle(
                        db, root, backlog_files=[todos], deterministic=True, digest_mode=True
                    )
                self.assertEqual(res["enqueued"], [])
                self.assertEqual(len(res["clarifications"]), 1)
                card = res["batch_card"]
                self.assertIn("全按推荐", card["summary_md"])
                self.assertEqual(len(card["items"]), 1)
                self.assertTrue((root / "state" / "latest_batch_card.json").is_file())

                # Bulk reply parsing: redline exemption, state_digest expiry, mixed shorthand, invalid index
                sample_items = [
                    {"num": 1, "item_id": "clar-1", "state_digest": "aaa", "is_redline": False, "recommended": "A"},
                    {"num": 2, "item_id": "esc-2", "state_digest": "bbb", "is_redline": True, "recommended": "A"},
                    {"num": 3, "item_id": "prop-3", "state_digest": "ccc", "is_redline": False, "recommended": "A"},
                ]
                all_dec = scheduler_worker.parse_batch_owner_reply(
                    "全按推荐",
                    sample_items,
                    current_digests={"clar-1": "aaa", "esc-2": "bbb", "prop-3": "DRIFTED"},
                )
                self.assertEqual(
                    [(d["num"], d["action"], d["choice"]) for d in all_dec],
                    [
                        (1, "select", "A"),
                        (2, "blocked_redline", "hold"),
                        (3, "skipped_stale", "skip"),
                    ],
                )
                mixed = scheduler_worker.parse_batch_owner_reply(
                    "1A 2A 3跳过 99A",
                    sample_items,
                    current_digests={"clar-1": "aaa", "esc-2": "bbb", "prop-3": "ccc"},
                )
                self.assertEqual(
                    [(d["num"], d["action"], d["choice"]) for d in mixed],
                    [(1, "select", "A"), (2, "select", "A"), (3, "skip", "skip")],
                )
                db.close()
            finally:
                tasks.ROOT = old_root
                tasks.REPOSITORIES = old_repos

    def test_v21_lesson_path_hard_filter_zero_match_pruning_and_safe_deploy_non_hub(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            brain = Path(td) / "brain"
            (brain / "lessons").mkdir(parents=True)
            (brain / "lessons" / "2027-01-01-hub-worker.md").write_text(
                "# Worker lock race\n- Repo: `org/repo-a`\n- Paths: `hub/`\n- Guard PR: `none`\n- Lock contention detail.\n",
                encoding="utf-8",
            )
            (brain / "lessons" / "2027-01-01-hub-resolved.md").write_text(
                "# Worker lock resolved\n- Repo: `org/repo-a`\n- Paths: `hub/`\n- Guard PR: `merged #38`\n- Already fixed.\n",
                encoding="utf-8",
            )
            # Zero match on unrelated path prefix -> 0 injected (never pad irrelevant notes)
            none_hits = brain_index.retrieve_relevant_lessons(
                brain, "org/repo-a", "worker lock", target_paths=["scripts/"], limit=3
            )
            self.assertEqual(none_hits, [])
            # Exact path match returns only active (non-merged) lesson
            matched = brain_index.retrieve_relevant_lessons(
                brain, "org/repo-a", "worker lock", target_paths=["hub/worker.py"], limit=3
            )
            self.assertEqual([m["stem"] for m in matched], ["2027-01-01-hub-worker"])

            # Pruning archives merged guard_pr lessons cleanly
            pruned = reflect_worker.prune_stale_lessons(brain, max_age_days=60)
            self.assertEqual(len(pruned["pruned"]), 1)
            self.assertEqual(pruned["pruned"][0]["file"], "2027-01-01-hub-resolved.md")
            self.assertTrue((brain / "archive" / "lessons" / "2027-01-01-hub-resolved.md").is_file())

        # safe_deploy_hub ignores non-hub dirs (collab/, skills/) while still blocking .github/ and ops/
        sys.path.insert(0, str(ROOT / "scripts"))
        import safe_deploy_hub
        ok_non_hub, bad_non_hub = safe_deploy_hub.is_safe_diff(["hub/worker.py", "collab/codex-worker", "skills/arch-how/SKILL.md"])
        self.assertTrue(ok_non_hub)
        self.assertEqual(bad_non_hub, [])
        hub_f, ign_f, bad_f = safe_deploy_hub.split_deploy_diff(["collab/codex-worker", "skills/arch-how/SKILL.md"])
        self.assertEqual(hub_f, [])
        self.assertEqual(ign_f, ["collab/codex-worker", "skills/arch-how/SKILL.md"])
        self.assertEqual(bad_f, [])
        ok_ops, bad_ops = safe_deploy_hub.is_safe_diff(["hub/worker.py", "ops/delivery.json"])
        self.assertFalse(ok_ops)
        self.assertEqual(bad_ops, ["ops/delivery.json"])

    def test_pr39_codex_review_regression_guards(self) -> None:
        # Guard 1 + Low-risk: missing Repo header and cross-org same-basename repo are rejected; newer mtime wins ties.
        with tempfile.TemporaryDirectory() as td:
            brain = Path(td) / "brain"
            (brain / "lessons").mkdir(parents=True)
            (brain / "lessons" / "a-no-repo.md").write_text("# Missing repo\nfoo_token detail\n", encoding="utf-8")
            (brain / "lessons" / "b-other-org.md").write_text("# Other org\n- Repo: `other-org/service`\nfoo_token detail\n", encoding="utf-8")
            older = brain / "lessons" / "z-older.md"
            newer = brain / "lessons" / "a-newer.md"
            older.write_text("# Older note\n- Repo: `my-org/service`\nfoo_token detail\n", encoding="utf-8")
            newer.write_text("# Newer note\n- Repo: `my-org/service`\nfoo_token detail\n", encoding="utf-8")
            os.utime(older, (1_700_000_000, 1_700_000_000))
            os.utime(newer, (1_700_010_000, 1_700_010_000))
            hits = brain_index.retrieve_relevant_lessons(brain, "my-org/service", "foo_token", limit=4)
            self.assertEqual([h["stem"] for h in hits], ["a-newer", "z-older"])

        # Guard 2: promoted backlog lines are skipped by parse_backlog_markdown (never re-scheduled).
        with tempfile.TemporaryDirectory() as td:
            bl = Path(td) / "lint-backlog.md"
            bl.write_text(
                "- [ ] Missing guard (org/r@111111) <!-- promoted:auto-guard-abc -->\n"
                "- [ ] Fresh todo item | with details\n",
                encoding="utf-8",
            )
            parsed = scheduler_worker.parse_backlog_markdown(bl, "org/r")
            self.assertEqual(len(parsed), 1)
            self.assertEqual(parsed[0]["title"], "Fresh todo item")

        # Guard 3 + Guard 4: ambiguity gate cannot be bypassed by omitting todo_index; apply_batch_owner_reply closes loop.
        with tempfile.TemporaryDirectory() as td:
            old_root = tasks.ROOT
            old_repos = tasks.REPOSITORIES
            try:
                root = Path(td)
                tasks.ROOT = root
                tasks.REPOSITORIES = ("org/eng-repo",)
                todos = root / "todos.md"
                todos.write_text("- [ ] [org/eng-repo] 优化一下\n", encoding="utf-8")
                db = tasks.connect()
                sched_cfg = {
                    "enabled": True,
                    "provider": "deterministic",
                    "auto_enqueue_repos": ["org/eng-repo"],
                    "proposal_only_repos": [],
                    "target_queue_depth": 2,
                    "max_spawn_per_cycle": 2,
                    "max_daily_tasks": 10,
                    "cooldown_seconds": 300,
                }

                # Model omits todo_index (or sends string index) on a vague TODO -> MUST still be intercepted!
                def bypass_attempt_planner(mise, max_spawn):
                    return {
                        "actions": [
                            {
                                "action": "create_task",
                                "repo": "org/eng-repo",
                                "title": "优化一下",
                                "goal": "优化一下",
                                "acceptance": "tests pass",
                                "kind": "develop",
                            }
                        ]
                    }

                with patch.object(hub_config, "get_all_repos", return_value=["org/eng-repo"]), \
                     patch.object(hub_config, "get_default_repo", return_value="org/eng-repo"), \
                     patch.object(hub_config, "scheduler_config", return_value=sched_cfg):
                    res = scheduler_worker.run_scheduler_cycle(
                        db, root, backlog_files=[todos], planner=bypass_attempt_planner, digest_mode=True
                    )
                    self.assertEqual(res["enqueued"], [])
                    self.assertEqual(len(res["clarifications"]), 1)
                    # Production consumer applies owner reply `全按推荐` -> enqueues clarified task & stamps todos.md
                    applied = scheduler_worker.apply_batch_owner_reply(db, root, "全按推荐")
                    self.assertEqual(applied["status"], "applied")
                    self.assertEqual(len(applied["enqueued"]), 1)
                    self.assertIn("<!-- scheduled:", todos.read_text(encoding="utf-8"))
                db.close()
            finally:
                tasks.ROOT = old_root
                tasks.REPOSITORIES = old_repos

    def test_gemini_escalation_recommendations_and_feishu_batch_execution(self) -> None:
        import feishu_ops_chat
        import scheduler_worker
        import tasks

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old_root = tasks.ROOT
            old_repos = tasks.REPOSITORIES
            tasks.ROOT = root / "tasks"
            tasks.REPOSITORIES = ("org/eng-repo", "org/research-repo")
            try:
                db = tasks.connect()
                # Seed 2 blocked develop tasks + 1 blocked experiment task
                for tid, repo, title, kind in [
                    ("blk-fix-1", "org/eng-repo", "修复 gpu_worker AttributeError", "develop"),
                    ("blk-plan-2", "org/research-repo", "多 GPU 路由改造", "develop"),
                    ("blk-cancel-3", "org/eng-repo", "废弃旧脚本清理", "develop"),
                ]:
                    tasks.add(db, {"id": tid, "repo": repo, "title": title, "goal": "g", "acceptance": "a", "kind": kind})
                    with db:
                        db.execute(
                            "UPDATE tasks SET state='blocked', error='isolated check failed', not_before='2099-01-01T00:00:00+00:00' WHERE id=?",
                            (tid,),
                        )
                tasks.add(
                    db,
                    {
                        "id": "exp-blk-4",
                        "repo": "org/research-repo",
                        "title": "GPU 实验阻塞",
                        "goal": "g",
                        "acceptance": "a",
                        "kind": "experiment",
                        "spec": {"runner": "python run.py"},
                    },
                )
                with db:
                    db.execute("UPDATE tasks SET state='blocked', error='oom' WHERE id='exp-blk-4'")

                def esc_planner(mise, max_spawn):
                    return {
                        "actions": [
                            {"action": "escalate_card", "repo": "org/eng-repo", "title": "selfheal 失败（blk-fix-1）", "reason": "AttributeError 未通过隔离检查"},
                            {"action": "escalate_card", "repo": "org/research-repo", "task_id": "blk-plan-2", "title": "Codex 审查未通过", "reason": "候选改动存在方案分歧"},
                            {"action": "escalate_card", "repo": "org/eng-repo", "task_id": "blk-cancel-3", "title": "旧脚本已无用", "reason": "连续阻塞超 1 小时"},
                            {"action": "escalate_card", "repo": "org/research-repo", "task_id": "exp-blk-4", "title": "GPU 实验 OOM", "reason": "显存不足"},
                        ]
                    }

                def fake_gemini_advisor(prompt: str) -> str:
                    self.assertIn("blk-fix-1", prompt)
                    return json.dumps({
                        "items": [
                            {
                                "index": 0,
                                "recommended": "A",
                                "rationale": "属于确定性 AttributeError，派 Codex 补单测并重跑隔离检查成本最低。",
                                "options": {
                                    "A": {"label": "派 Codex 补单测修复 AttributeError", "exec": "requeue_fix"},
                                    "B": {"label": "保留现场，先建 plan 排查改动", "exec": "create_plan"},
                                    "C": {"label": "关闭该 selfheal 任务", "exec": "rm_rf_disallowed"},
                                },
                            },
                            {
                                "index": 1,
                                "recommended": "B",
                                "rationale": "多 GPU 路由审查分歧涉架构边界，先建 plan 审清接口比盲修稳妥。",
                                "options": {
                                    "A": {"label": "派 Codex 直接重修路由", "exec": "requeue_fix"},
                                    "B": {"label": "先转 plan 复审路由接口方案", "exec": "create_plan"},
                                    "C": {"label": "关闭放弃该路由任务", "exec": "cancel_task"},
                                },
                            },
                            {
                                "index": 2,
                                "recommended": "C",
                                "rationale": "旧脚本已无保留价值，直接关闭消除持续告警噪音。",
                                "options": {
                                    "A": {"label": "派 Codex 重修旧脚本", "exec": "requeue_fix"},
                                    "B": {"label": "暂缓手动处理", "exec": "hold_manual"},
                                    "C": {"label": "直接关闭废弃任务停止告警", "exec": "cancel_task"},
                                },
                            },
                        ]
                    }, ensure_ascii=False)

                sched_cfg = {
                    "enabled": True,
                    "auto_enqueue_repos": ["org/eng-repo"],
                    "proposal_only_repos": ["org/research-repo"],
                    "max_daily_tasks": 10,
                    "cooldown_seconds": 60,
                }
                with patch.object(hub_config, "get_all_repos", return_value=["org/eng-repo", "org/research-repo"]), \
                     patch.object(hub_config, "get_default_repo", return_value="org/eng-repo"), \
                     patch.object(hub_config, "scheduler_config", return_value=sched_cfg), \
                     patch.object(hub_config, "feishu_chat_config", return_value={"enabled": False, "owner_open_ids": []}):
                    res = scheduler_worker.run_scheduler_cycle(
                        db,
                        root,
                        backlog_files=[],
                        planner=esc_planner,
                        escalation_advisor=fake_gemini_advisor,
                        digest_mode=True,
                    )
                    card = res["batch_card"]
                    self.assertIn("💡 **Gemini 推荐 `A`**", card["summary_md"])
                    self.assertIn("💡 **Gemini 推荐 `B`**", card["summary_md"])
                    self.assertIn("(Gemini推荐)", card["summary_md"])
                    self.assertNotIn("采纳推荐方案", card["summary_md"])
                    # Disallowed verb `rm_rf_disallowed` on item 0 choice C must fall back safely to `cancel_task`
                    self.assertEqual(card["items"][0]["meta"]["option_actions"]["C"], "cancel_task")
                    self.assertEqual(card["items"][0]["meta"]["task_id"], "blk-fix-1")
                    # Item 3 omitted by Gemini -> clean deterministic concrete fallback (never generic)
                    self.assertEqual(card["items"][3]["advisor"], "fallback")
                    self.assertIn("💡 **默认推荐", card["summary_md"])

                    fcfg = {"enabled": True, "owner_open_ids": ["ou_owner_1"]}
                    # 1. `全按推荐` MUST still hold all [红线] escalation items without mutating DB
                    r_all = feishu_ops_chat.handle_inbound_event(
                        db,
                        root,
                        {
                            "sender": {"sender_id": {"open_id": "ou_owner_1"}},
                            "message": {"message_id": "m_all", "chat_id": "c1", "message_type": "text", "content": '{"text":"全按推荐"}'},
                        },
                        cfg=fcfg,
                    )
                    self.assertEqual(r_all["status"], "batch_replied")
                    self.assertIn("[红线]", r_all["reply"])
                    self.assertEqual(db.execute("SELECT state FROM tasks WHERE id='blk-fix-1'").fetchone()["state"], "blocked")

                    # 2. Compact reply without spaces (`1a2b3c4a`) matches strict batch parser & executes real verbs
                    self.assertTrue(scheduler_worker.is_strict_batch_reply("1a2a3a"))
                    self.assertTrue(scheduler_worker.is_strict_batch_reply("1a2b3c4a"))
                    self.assertFalse(scheduler_worker.is_strict_batch_reply("帮我看下 1a2a3a 什么情况"))
                    r_exec = feishu_ops_chat.handle_inbound_event(
                        db,
                        root,
                        {
                            "sender": {"sender_id": {"open_id": "ou_owner_1"}},
                            "message": {"message_id": "m_exec", "chat_id": "c1", "message_type": "text", "content": '{"text":"1a2b3c4a"}'},
                        },
                        cfg=fcfg,
                    )
                    self.assertEqual(r_exec["status"], "batch_replied")
                    self.assertIn("已执行：", r_exec["reply"])
                    row1 = db.execute("SELECT state, not_before FROM tasks WHERE id='blk-fix-1'").fetchone()
                    self.assertEqual(row1["state"], "ready")
                    self.assertIsNone(row1["not_before"])
                    self.assertEqual(db.execute("SELECT state FROM tasks WHERE id='blk-cancel-3'").fetchone()["state"], "cancelled")
                    # Item 2 created a new plan task
                    plan_rows = db.execute("SELECT id, kind, repo FROM tasks WHERE id LIKE 'plan-esc-%'").fetchall()
                    self.assertEqual(len(plan_rows), 1)
                    self.assertEqual(plan_rows[0]["kind"], "plan")
                    self.assertEqual(plan_rows[0]["repo"], "org/research-repo")
                    # Experiment task MUST NOT be auto-requeued or cancelled by escalation actions
                    self.assertEqual(db.execute("SELECT state FROM tasks WHERE id='exp-blk-4'").fetchone()["state"], "blocked")
                    r_exp_cancel = scheduler_worker.apply_batch_owner_reply(db, root, "4C")
                    self.assertEqual(db.execute("SELECT state FROM tasks WHERE id='exp-blk-4'").fetchone()["state"], "blocked")
                    self.assertEqual(r_exp_cancel["cancelled"], [])

                    # 3. Replay guard: sending `1C` after `1A` was already applied MUST NOT cancel `blk-fix-1`
                    r_replay = scheduler_worker.apply_batch_owner_reply(db, root, "1C")
                    self.assertIn(1, r_replay["skipped_applied"])
                    self.assertEqual(db.execute("SELECT state FROM tasks WHERE id='blk-fix-1'").fetchone()["state"], "ready")

                    # 4. Normal prose containing `1C` MUST NOT be hijacked by batch card (routes cleanly to chat LLM)
                    r_prose = feishu_ops_chat.handle_inbound_event(
                        db,
                        root,
                        {
                            "sender": {"sender_id": {"open_id": "ou_owner_1"}},
                            "message": {"message_id": "m_prose", "chat_id": "c1", "message_type": "text", "content": '{"text":"帮我看下 1C 那个报错"}'},
                        },
                        cfg=fcfg,
                        llm_fn=lambda *a, **kw: {"reply": "好的，正在查看 1C 报错。", "actions": []},
                    )
                    self.assertEqual(r_prose["status"], "replied")
                    self.assertIn("查看 1C", r_prose["reply"])
                    self.assertEqual(db.execute("SELECT state FROM tasks WHERE id='blk-fix-1'").fetchone()["state"], "ready")
                db.close()
            finally:
                tasks.ROOT = old_root
                tasks.REPOSITORIES = old_repos


if __name__ == "__main__":
    unittest.main()
