#!/usr/bin/env python3
"""Tests for cron_doctor synthetic health probes, read-only develop guard, and blocked-PR Second Opinion."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HUB_DIR = Path(__file__).resolve().parent
MEM_DIR = HUB_DIR.parent / "memory"
for _p in (HUB_DIR, MEM_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import cron_doctor  # noqa: E402
import hub_config  # noqa: E402
import scheduler_worker  # noqa: E402
import tasks  # noqa: E402


class TestCronDoctorAndSecondOpinion(unittest.TestCase):
    def test_doctor_catches_missing_vm_profile_model_drift_and_dedups_feishu_alert(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vmci = root / "vm-ci.py"
            vmci.write_text(
                "CHECKS = {\n"
                "    'demo-research': 'python3 scripts/check.py',\n"
                "    'demo-router': 'python3 scripts/check.py',\n"
                "}\n",
                encoding="utf-8",
            )
            bdir = root / "brain"
            (bdir / ".git").mkdir(parents=True)

            # 1. Missing `autoloop-hub` profile detected
            with patch.object(hub_config, "scheduler_config", return_value={"auto_enqueue_repos": ["org/autoloop-hub"], "deepseek": {"base_url": "https://api.example.invalid/v1", "env_key": "TEST_DS_KEY", "model": "deepseek-flash-2"}}), \
                 patch.object(hub_config, "load_hub_config", return_value={"selfheal_repo": "org/autoloop-hub"}), \
                 patch.object(hub_config, "get_default_repo", return_value="org/demo-research"):
                vm_res = cron_doctor.check_vm_ci_profiles(vmci)
            self.assertFalse(vm_res["ok"])
            self.assertEqual(vm_res["missing"], [{"repo": "org/autoloop-hub", "profile": "autoloop-hub"}])

            # 2. Gemini invalid model drift extracts Available models + alert deduplicates
            sent_alerts: list[str] = []

            def fake_run(cmd, **kwargs):
                s = " ".join(str(x) for x in cmd)
                if "agy-ask" in s:
                    return subprocess.CompletedProcess(
                        cmd, 1, stdout="",
                        stderr="invalid model selection\nAvailable models:\n  Gemini Helium (High)\n  Gemini Hydrogen (High)\n",
                    )
                if "codex-worker" in s:
                    return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}', stderr="")
                if "publish_shared_memory.py" in s:
                    return subprocess.CompletedProcess(cmd, 0, stdout="usage", stderr="")
                if "status" in s and "--porcelain" in s:
                    return subprocess.CompletedProcess(cmd, 0, stdout="UU self/now.md\n", stderr="")
                if "+messages-send" in s:
                    sent_alerts.append(str(kwargs.get("input") or ""))
                    return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch.dict(os.environ, {"TEST_DS_KEY": "dummy-key"}, clear=False), \
                 patch.object(hub_config, "scheduler_config", return_value={"auto_enqueue_repos": ["org/autoloop-hub"], "deepseek": {"base_url": "https://api.example.invalid/v1", "env_key": "TEST_DS_KEY", "model": "deepseek-flash-2"}}), \
                 patch.object(hub_config, "load_hub_config", return_value={"selfheal_repo": "org/autoloop-hub"}), \
                 patch.object(hub_config, "get_default_repo", return_value="org/demo-research"), \
                 patch.object(hub_config, "feishu_chat_config", return_value={"enabled": True, "owner_open_ids": ["ou_1"], "lark_bin": "lark-cli"}), \
                 patch("shutil.which", side_effect=lambda name: f"/usr/bin/{name}"):
                rep1 = cron_doctor.run_doctor(
                    root, vm_ci_path=vmci, brain_dir=bdir, emit_alert=True,
                    runner=fake_run, http_probe=lambda *a: {"ok": True, "status": "ok"},
                )
                rep2 = cron_doctor.run_doctor(
                    root, vm_ci_path=vmci, brain_dir=bdir, emit_alert=True,
                    runner=fake_run, http_probe=lambda *a: {"ok": True, "status": "ok"},
                )
            self.assertFalse(rep1["ok"])
            self.assertIn("Gemini Helium (High)", rep1["checks"]["models"]["channels"]["gemini_agy"]["available_models"])
            self.assertFalse(rep1["checks"]["memory_and_brain"]["components"]["brain_git"]["ok"])
            self.assertEqual(len(sent_alerts), 1)
            self.assertIn("Gemini Helium (High)", sent_alerts[0])
            self.assertEqual(rep2["feishu_alert"]["reason"], "duplicate_alert")
            # Must NOT overwrite digest dedup hash, and must fail-closed when feishu_chat.enabled=False
            self.assertFalse((root / "state" / "last_feishu_digest_hash.txt").exists())
            self.assertTrue((root / "state" / "last_doctor_alert_hash.txt").is_file())
            with patch.dict(os.environ, {"TEST_DS_KEY": "dummy-key"}, clear=False), \
                 patch.object(hub_config, "scheduler_config", return_value={"auto_enqueue_repos": ["org/autoloop-hub"], "deepseek": {"base_url": "https://api.example.invalid/v1", "env_key": "TEST_DS_KEY", "model": "deepseek-flash-2"}}), \
                 patch.object(hub_config, "load_hub_config", return_value={"selfheal_repo": "org/autoloop-hub"}), \
                 patch.object(hub_config, "get_default_repo", return_value="org/demo-research"), \
                 patch.object(hub_config, "feishu_chat_config", return_value={"enabled": False, "owner_open_ids": ["ou_1"], "lark_bin": "lark-cli"}), \
                 patch("shutil.which", side_effect=lambda name: f"/usr/bin/{name}"):
                rep_off = cron_doctor.run_doctor(
                    root, vm_ci_path=vmci, brain_dir=bdir, emit_alert=True,
                    runner=fake_run, http_probe=lambda *a: {"ok": True, "status": "ok"},
                )
            self.assertFalse(rep_off["feishu_alert"]["sent"])
            self.assertEqual(rep_off["feishu_alert"]["reason"], "feishu_chat_disabled_or_no_owner")
            self.assertEqual(len(sent_alerts), 1)

    def test_readonly_guard_downgrades_develop_and_second_opinion_injects_fix_guidance(self) -> None:
        # 1. Read-only task MUST be downgraded from develop to plan even on auto_enqueue_repos
        cfg = {"auto_enqueue_repos": ["org/autoloop-hub"], "proposal_only_repos": []}
        eff, note = scheduler_worker._enforce_repo_and_redline_guard(
            "org/autoloop-hub",
            "develop",
            "排查推荐字段来源",
            "只做只读排查与结论回帖，不改源码、不开 PR。",
            cfg,
        )
        self.assertEqual(eff, "plan")
        self.assertEqual(note, "downgraded_readonly_to_plan")

        # 2. Blocked-PR Second Opinion reads candidate.json + codex-review.json and writes fix_guidance on requeue_fix
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old_root = tasks.ROOT
            old_repos = tasks.REPOSITORIES
            tasks.ROOT = root / "tasks"
            tasks.REPOSITORIES = ("org/eng-repo",)
            try:
                db = tasks.connect()
                tasks.add(db, {"id": "blk-so-1", "repo": "org/eng-repo", "title": "Router fix", "goal": "g", "acceptance": "a", "kind": "develop"})
                with db:
                    db.execute(
                        "UPDATE tasks SET state='blocked', error='Codex review failed', result=? WHERE id='blk-so-1'",
                        (json.dumps({"head": "abc123456789"}),),
                    )
                wdir = root / "tasks" / "work" / "blk-so-1"
                wdir.mkdir(parents=True)
                (wdir / "candidate.json").write_text(json.dumps({"sha": "abc123456789", "summary": "sticky router"}), encoding="utf-8")
                (wdir / "codex-review.json").write_text(
                    json.dumps({"sha": "abc123456789", "findings": ["MUST_FIX: off-by-one in sticky_router.py:42", "nit: docstring"]}),
                    encoding="utf-8",
                )

                seen_prompts: list[str] = []

                def fake_gemini(prompt: str) -> str:
                    seen_prompts.append(prompt)
                    return json.dumps({
                        "items": [{
                            "index": 0,
                            "recommended": "A",
                            "rationale": "Codex 提的 2 条里仅 sticky_router.py:42 越界为真实 MUST_FIX，docstring 属风格可忽略。",
                            "fix_guidance": "只修复 sticky_router.py:42 的 off-by-one 越界并补 1 个单测，勿改动无关风格。",
                            "options": {
                                "A": {"label": "派 Codex 按二诊指示定点修 sticky_router.py:42", "exec": "requeue_fix"},
                                "B": {"label": "先转 plan 复审路由方案", "exec": "create_plan"},
                                "C": {"label": "关闭任务", "exec": "cancel_task"},
                            },
                        }]
                    }, ensure_ascii=False)

                sched_cfg = {"enabled": True, "auto_enqueue_repos": ["org/eng-repo"], "proposal_only_repos": []}
                with patch.object(hub_config, "get_all_repos", return_value=["org/eng-repo"]), \
                     patch.object(hub_config, "get_default_repo", return_value="org/eng-repo"), \
                     patch.object(hub_config, "scheduler_config", return_value=sched_cfg), \
                     patch.object(hub_config, "feishu_chat_config", return_value={"enabled": False, "owner_open_ids": []}):
                    res = scheduler_worker.run_scheduler_cycle(
                        db, root, backlog_files=[],
                        planner=lambda m, ms: {"actions": [{"action": "escalate_card", "task_id": "blk-so-1", "repo": "org/eng-repo", "title": "Router blocked", "reason": "Codex review rejected"}]},
                        escalation_advisor=fake_gemini,
                        digest_mode=True,
                    )
                    self.assertEqual(len(seen_prompts), 1)
                    self.assertIn("off-by-one in sticky_router.py:42", seen_prompts[0])
                    self.assertIn("sticky router", seen_prompts[0])

                    applied = scheduler_worker.apply_batch_owner_reply(db, root, "1A")
                    self.assertEqual(applied["requeued"], ["blk-so-1"])
                    row = db.execute("SELECT state, result FROM tasks WHERE id='blk-so-1'").fetchone()
                    self.assertEqual(row["state"], "ready")
                    r_obj = json.loads(row["result"])
                    self.assertIn("off-by-one", r_obj["owner_override"]["fix_guidance"])
                    self.assertEqual(r_obj["review_repair"]["head"], "abc123456789")
                    self.assertEqual(r_obj["review_repair"]["remaining"], 1)
                    # Verify worker.repair_authorized actually accepts owner-batch-override!
                    import worker
                    self.assertTrue(worker.repair_authorized(db, {"id": "blk-so-1"}, "abc123456789"))
                    self.assertFalse(worker.repair_authorized(db, {"id": "blk-so-1"}, "other-head"))
                db.close()
            finally:
                tasks.ROOT = old_root
                tasks.REPOSITORIES = old_repos


if __name__ == "__main__":
    unittest.main()
