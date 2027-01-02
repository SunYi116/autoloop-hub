#!/usr/bin/env python3
"""Unit tests for worker/autofix model defaults, transient error matching, and dirty-worktree resume."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "hub"))
sys.path.insert(0, str(ROOT / "memory"))

import autofix
import worker


class TestWorkerImprovements(unittest.TestCase):
    def test_default_model_resolves_dynamically_and_migrates_retired_models(self) -> None:
        import json
        import tempfile
        import hub_config

        self.assertEqual(worker.TASK_MODEL, hub_config.resolve_codex_model())
        self.assertEqual(worker.DEVELOP_REASONING_EFFORT, "medium")
        self.assertEqual(autofix.AUTOFIX_MODEL, hub_config.resolve_codex_model())
        self.assertEqual(autofix.AUTOFIX_EFFORT, "medium")
        with tempfile.TemporaryDirectory() as tmp:
            ch = Path(tmp)
            (ch / "models_cache.json").write_text(json.dumps({
                "models": [
                    {"slug": "gpt-hidden", "priority": 1, "visibility": "hide"},
                    {"slug": "gpt-live-top", "priority": 2, "visibility": "list"},
                    {"slug": "gpt-live-alt", "priority": 3, "visibility": "list"},
                ]
            }), encoding="utf-8")
            self.assertEqual(hub_config.resolve_codex_model(codex_home=ch), "gpt-live-top")
            self.assertEqual(hub_config.resolve_codex_model("gpt-retired", codex_home=ch), "gpt-live-top")
            self.assertEqual(hub_config.resolve_codex_model("gpt-live-alt", codex_home=ch), "gpt-live-alt")

            # Custom codex_provider bypasses ChatGPT-account cache and emits -c override flags
            from unittest.mock import patch
            prov = {
                "name": "gw",
                "display_name": "gateway",
                "base_url": "https://example.invalid/v1",
                "wire_api": "responses",
                "env_key": "GW_API_KEY",
                "model": "gpt-custom-pro",
            }
            with patch.object(hub_config, "load_hub_config", return_value={"codex_provider": prov}):
                self.assertEqual(hub_config.resolve_codex_model(codex_home=ch), "gpt-custom-pro")
                args = hub_config.codex_provider_args()
                self.assertIn('model_provider="gw"', args)
                self.assertIn('model_providers.gw.base_url="https://example.invalid/v1"', args)
                self.assertIn('model_providers.gw.env_key="GW_API_KEY"', args)

    def test_transient_error_regex_matches_timeout_and_transport_closed(self) -> None:
        samples = [
            "ERROR codex_models_manager::manager: failed to refresh available models: request timed out",
            "ERROR rmcp::transport::worker: worker quit with fatal: Transport channel closed",
            "502 Bad Gateway",
            "connection reset by peer",
            "spawnSync git ETIMEDOUT",
        ]
        for s in samples:
            self.assertIsNotNone(worker.TRANSIENT_MODEL_ERROR_RE.search(s), f"Should match transient error: {s}")
        self.assertIsNone(worker.TRANSIENT_MODEL_ERROR_RE.search("401 Unauthorized"))
        self.assertIsNone(worker.TRANSIENT_MODEL_ERROR_RE.search("SyntaxError: invalid syntax"))

    def test_autofix_repair_folder_isolates_same_pr_number_across_repos(self) -> None:
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            a = autofix.repair_folder(base, "org/repo-alpha", 16)
            b = autofix.repair_folder(base, "org/repo-beta", 16)
            self.assertNotEqual(a, b)
            self.assertEqual(a.parent.name, "org__repo-alpha")
            self.assertEqual(b.parent.name, "org__repo-beta")
            # Simulate writing independent history.json per repo
            a.mkdir(parents=True)
            b.mkdir(parents=True)
            (a / "history.json").write_text(json.dumps({"turns": 3}), encoding="utf-8")
            (b / "history.json").write_text(json.dumps({"turns": 0}), encoding="utf-8")
            self.assertEqual(json.loads((autofix.repair_folder(base, "org/repo-alpha", 16) / "history.json").read_text())["turns"], 3)
            self.assertEqual(json.loads((autofix.repair_folder(base, "org/repo-beta", 16) / "history.json").read_text())["turns"], 0)

            # Upgrade compatibility: legacy repairs/<number>/ with matching repo is preserved,
            # while a different repo with the same PR number still gets isolated.
            legacy = base / "repairs" / "42"
            legacy.mkdir(parents=True)
            (legacy / "request.json").write_text(json.dumps({"repo": "org/repo-alpha", "number": 42}), encoding="utf-8")
            (legacy / "history.json").write_text(json.dumps({"turns": 2, "stopped_heads": ["abc"]}), encoding="utf-8")
            self.assertEqual(autofix.repair_folder(base, "org/repo-alpha", 42), legacy)
            self.assertEqual(autofix.repair_folder(base, "org/repo-beta", 42), base / "repairs" / "org__repo-beta" / "42")


    def test_transient_github_matcher_covers_gnutls_transport_drops(self) -> None:
        import subprocess as sp
        transient = [
            "fatal: unable to access 'https://github.com/o/r.git/': GnuTLS recv error (-110): The TLS connection was non-properly terminated.",
            "fatal: unable to access 'https://github.com/o/r.git/': gnutls_handshake() failed: The TLS connection was non-properly terminated.",
            "error: RPC failed; curl 56 GnuTLS recv error (-9)\nfatal: early EOF",
            b"fatal: unable to access: Could not resolve host: github.com",
        ]
        for stderr in transient:
            err = sp.CalledProcessError(128, ["git", "push"], stderr=stderr)
            self.assertTrue(worker.transient_github_connection(err), stderr)
        for stderr in ("remote: Permission to o/r.git denied.\nfatal: ... 403", "! [rejected] (non-fast-forward)"):
            self.assertFalse(worker.transient_github_connection(sp.CalledProcessError(1, ["git"], stderr=stderr)), stderr)

    def test_push_branch_retries_once_then_reports_github_publish(self) -> None:
        import subprocess as sp
        from unittest.mock import patch
        drop = sp.CalledProcessError(128, ["git", "push"], stderr="GnuTLS recv error (-110): The TLS connection was non-properly terminated.")
        with patch.object(worker, "command", side_effect=[drop, "ok"]) as cmd, patch.object(worker.time, "sleep"):
            self.assertEqual(worker.push_branch(Path("."), "autoloop/task-x"), "ok")
            self.assertEqual(cmd.call_count, 2)
        with patch.object(worker, "command", side_effect=[drop, drop]), patch.object(worker.time, "sleep"):
            with self.assertRaises(worker.CheckoutFailure) as caught:
                worker.push_branch(Path("."), "autoloop/task-x")
            self.assertEqual(worker.failure_kind(caught.exception), "github_publish")
        denied = sp.CalledProcessError(128, ["git", "push"], stderr="remote: Permission denied ... 403")
        with patch.object(worker, "command", side_effect=[denied]) as cmd:
            with self.assertRaises(sp.CalledProcessError):
                worker.push_branch(Path("."), "autoloop/task-x")
            self.assertEqual(cmd.call_count, 1)

    def test_checkout_retries_an_interrupted_download_once(self) -> None:
        from unittest.mock import patch
        with patch.object(worker, "_checkout_once", side_effect=[worker.CheckoutFailure("checkout"), None]) as once, \
                patch.object(worker.time, "sleep"):
            worker.checkout("o/r", "https://github.com/o/r.git", Path("repo"))
            self.assertEqual(once.call_count, 2)
        with patch.object(worker, "_checkout_once", side_effect=[worker.CheckoutFailure("github_access")]) as once:
            with self.assertRaises(worker.CheckoutFailure):
                worker.checkout("o/r", "https://github.com/o/r.git", Path("repo"))
            self.assertEqual(once.call_count, 1)

    def test_autofix_imports_standalone_without_pythonpath(self) -> None:
        import os
        import subprocess as sp
        repo_root = Path(__file__).resolve().parent.parent
        autofix_path = repo_root / "hub" / "autofix.py"
        clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        res = sp.run(
            [
                sys.executable,
                "-c",
                (
                    "import importlib.util; "
                    f"s=importlib.util.spec_from_file_location('autofix_standalone', {str(autofix_path)!r}); "
                    "m=importlib.util.module_from_spec(s); s.loader.exec_module(m); "
                    "assert hasattr(m, 'repair_folder') and hasattr(m, 'AUTOFIX_MODEL')"
                ),
            ],
            env=clean_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, f"standalone autofix import failed: {res.stderr}")
        setup_src = (repo_root / "scripts" / "setup.py").read_text(encoding="utf-8")
        self.assertIn("hub_config.py", setup_src)

    def test_autofix_discipline_injects_premise_attack_on_turn_two_and_bad_example_cleanup(self) -> None:
        t1 = autofix.build_autofix_discipline(1, "review")
        self.assertIn("守卫测试铁律", t1)
        self.assertIn("反面范例同波次清除", t1)
        self.assertIn("执行举证段", t1)
        self.assertNotIn("Attack-the-Premise", t1)

        t2 = autofix.build_autofix_discipline(2, "vm-cpu")
        self.assertIn("Attack-the-Premise", t2)
        self.assertIn("第 2 轮前提证伪", t2)
        self.assertIn("vm-cpu", t2)

    def test_worker_develop_discipline_and_review_static_inference_contract(self) -> None:
        d1 = worker.build_develop_discipline(is_repair=False, attempt=1)
        self.assertIn("legacy/dead examples", d1)
        self.assertIn("verification evidence", d1)
        self.assertNotIn("Attack-the-Premise", d1)

        d2 = worker.build_develop_discipline(is_repair=True, attempt=2)
        self.assertIn("Attack-the-Premise", d2)

        worker_src = (ROOT / "hub" / "worker.py").read_text(encoding="utf-8")
        self.assertIn("[未实跑推断]", worker_src)
        delivery_src = (ROOT / "hub" / "delivery-autofix.ts").read_text(encoding="utf-8")
        self.assertIn("[未实跑推断]", delivery_src)

    def test_codex_worker_review_and_debug_contracts_distinguish_unverified_inference(self) -> None:
        codex_worker_src = (ROOT / "collab" / "codex-worker").read_text(encoding="utf-8")
        self.assertIn("[UNVERIFIED_INFERENCE]", codex_worker_src)
        self.assertIn("deterministic trigger path", codex_worker_src)
        self.assertIn("falsify the shared premise", codex_worker_src)
        arch_skill = ROOT / "skills" / "arch-how" / "SKILL.md"
        self.assertTrue(arch_skill.is_file())
        self.assertIn("Open Questions", arch_skill.read_text(encoding="utf-8"))

    def test_remote_ask_forwards_custom_model_provider_past_ignore_user_config(self) -> None:
        import importlib.util
        import os
        import tempfile
        from unittest.mock import patch

        spec = importlib.util.spec_from_file_location("collab_remote_ask_under_test", ROOT / "collab" / "remote_ask.py")
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        with tempfile.TemporaryDirectory() as td:
            codex_home = Path(td)
            (codex_home / "config.toml").write_text(
                'model_provider = "custom_gw"\n\n'
                "[model_providers.custom_gw]\n"
                'name = "gw"\n'
                'base_url = "https://example.invalid/v1"\n'
                'wire_api = "responses"\n'
                'env_key = "CUSTOM_GW_KEY"\n',
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"CODEX_HOME": str(codex_home)}, clear=False):
                cmd = mod.build_codex_cmd({"mode": "review", "model": "gpt-test"}, "codex", Path(td) / "out.md")
            self.assertIn("--ignore-user-config", cmd)
            self.assertIn('model_provider="custom_gw"', cmd)
            self.assertIn('model_providers.custom_gw.base_url="https://example.invalid/v1"', cmd)
            self.assertIn('model_providers.custom_gw.env_key="CUSTOM_GW_KEY"', cmd)

    def test_attention_only_feishu_suppresses_routine_pr_and_delivery_notices(self) -> None:
        import json
        import os
        import subprocess
        import shutil
        import tempfile
        from unittest.mock import patch
        import hub_config
        import tasks
        import worker

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "hub-config.json"
            cfg_path.write_text(json.dumps({"notifications": {"attention_only": True}}), encoding="utf-8")
            with patch.object(hub_config, "HUB_CONFIG_PATH", cfg_path), patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AUTOLOOP_ATTENTION_ONLY_FEISHU", None)
                self.assertTrue(hub_config.attention_only_feishu())
                # Explicit env false must override hub-config.json true.
                with patch.dict(os.environ, {"AUTOLOOP_ATTENTION_ONLY_FEISHU": "0"}, clear=False):
                    self.assertFalse(hub_config.attention_only_feishu())
                with patch.dict(os.environ, {"AUTOLOOP_ATTENTION_ONLY_FEISHU": "false"}, clear=False):
                    self.assertFalse(hub_config.attention_only_feishu())

            cfg_path.write_text(json.dumps({"notifications": {"attention_only": False}}), encoding="utf-8")
            with patch.object(hub_config, "HUB_CONFIG_PATH", cfg_path):
                with patch.dict(os.environ, {"AUTOLOOP_ATTENTION_ONLY_FEISHU": "1"}, clear=False):
                    self.assertTrue(hub_config.attention_only_feishu())

            # Exercise worker.run_queue() notice suppression vs ask preservation vs normal receipt.
            with patch.object(tasks, "ROOT", Path(td)), \
                 patch.object(worker.telemetry, "ROOT", Path(td)), \
                 patch.dict(os.environ, {"AGENT_AUTOLOOP_CONTEXT": ""}, clear=False):
                db = tasks.connect()
                tasks.add(db, {
                    "id": "t-attn-1",
                    "title": "Routine PR task",
                    "kind": "develop",
                    "repo": "<your-github>/<your-repo>",
                    "goal": "test notice suppression",
                    "acceptance": "tests pass",
                    "allowed_paths": ["docs/**"],
                })
                receipt_calls = []
                with patch.object(worker, "execute", return_value=("review", {"pr": "https://github.com/example/repo/pull/1"})), \
                     patch.object(worker, "receipt", side_effect=lambda *a, **kw: receipt_calls.append((a, kw))), \
                     patch.object(hub_config, "attention_only_feishu", return_value=True):
                    worker.run_queue(db, develop_only=True)
                self.assertEqual(receipt_calls, [])

                # When attention IS required (paused_downstream ask card), receipt still fires even under attention_only=True.
                tasks.add(db, {
                    "id": "t-attn-ask",
                    "title": "Major impact PR task",
                    "kind": "develop",
                    "repo": "<your-github>/<your-repo>",
                    "goal": "test ask preservation",
                    "acceptance": "tests pass",
                    "allowed_paths": ["docs/**"],
                })
                with patch.object(worker, "execute", return_value=("review", {
                         "pr": "https://github.com/example/repo/pull/2",
                         "paused_downstream": ["t-down-1"],
                         "plan_impact": {"reason": "major delta"},
                     })), \
                     patch.object(worker, "receipt", side_effect=lambda *a, **kw: receipt_calls.append((a, kw))), \
                     patch.object(hub_config, "attention_only_feishu", return_value=True):
                    worker.run_queue(db, develop_only=True)
                self.assertEqual(len(receipt_calls), 1)
                self.assertIn("执行结果影响后续计划", receipt_calls[0][0][0])

                receipt_calls.clear()
                tasks.add(db, {
                    "id": "t-attn-2",
                    "title": "Normal PR task",
                    "kind": "develop",
                    "repo": "<your-github>/<your-repo>",
                    "goal": "test normal receipt",
                    "acceptance": "tests pass",
                    "allowed_paths": ["docs/**"],
                })
                with patch.object(worker, "execute", return_value=("review", {"pr": "https://github.com/example/repo/pull/3"})), \
                     patch.object(worker, "receipt", side_effect=lambda *a, **kw: receipt_calls.append((a, kw))), \
                     patch.object(hub_config, "attention_only_feishu", return_value=False):
                    worker.run_queue(db, develop_only=True)
                self.assertEqual(len(receipt_calls), 1)
                self.assertIn("PR 已提交", receipt_calls[0][0][0])
                db.close()

        # Verify delivery-autofix.ts env-first override logic & template sync.
        delivery_src = (ROOT / "hub" / "delivery-autofix.ts").read_text(encoding="utf-8")
        self.assertIn("function resolveAttentionOnlyFeishu(", delivery_src)
        self.assertIn("has(issue, \"deliver-attended\") || attentionOnlyFeishu", delivery_src)
        if shutil.which("node"):
            m_idx = delivery_src.index("function resolveAttentionOnlyFeishu(")
            fn_end = delivery_src.index("\nconst attentionOnlyFeishu", m_idx)
            js_fn = (
                delivery_src[m_idx:fn_end]
                .replace(": unknown", "")
                .replace(": any", "")
                .replace(": boolean", "")
            )
            probe = (
                js_fn
                + "\nconst assert = require('assert');"
                + "\nassert.strictEqual(resolveAttentionOnlyFeishu('', {notifications:{attention_only:true}}), true);"
                + "\nassert.strictEqual(resolveAttentionOnlyFeishu('0', {notifications:{attention_only:true}}), false);"
                + "\nassert.strictEqual(resolveAttentionOnlyFeishu('false', {notifications:{attention_only:true}}), false);"
                + "\nassert.strictEqual(resolveAttentionOnlyFeishu('yes', {notifications:{attention_only:false}}), true);"
                + "\nassert.strictEqual(resolveAttentionOnlyFeishu(undefined, {}), false);"
            )
            res = subprocess.run(["node", "-e", probe], capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, res.stderr)

        example_cfg = json.loads((ROOT / "configs" / "hub-config.example.json").read_text(encoding="utf-8"))
        self.assertIn("notifications", example_cfg)
        self.assertIn("attention_only", example_cfg["notifications"])

    def test_publish_shared_memory_cli_help_runs_cleanly(self) -> None:
        import subprocess
        proc = subprocess.run(
            [sys.executable, str(ROOT / "memory" / "publish_shared_memory.py"), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--check", proc.stdout)


from test_audit_batch1 import TestAuditBatch1SecurityAndRedlines  # noqa: E402, F401
from test_audit_batch2 import TestAuditBatch2DeadlocksAndRecovery  # noqa: E402, F401
from test_audit_batch3 import TestAuditBatch3SchedulerFeishuAndRoutine  # noqa: E402, F401
from test_audit_batch4 import TestAuditBatch4MemoryBrainAndCLI  # noqa: E402, F401
from test_autonomous_loop import TestAutonomousFactoryV2  # noqa: E402, F401
from test_channel_failover import TestChannelFailoverAndAutomationRadar  # noqa: E402, F401
from test_cron_doctor import TestCronDoctorAndSecondOpinion  # noqa: E402, F401
from test_experiment_dag import TestExperimentDag  # noqa: E402, F401
from test_phase3_v3_personal_partner import TestPhase3PersonalPartnerV3  # noqa: E402, F401
from test_repo_sync import TestRepoSync  # noqa: E402, F401

if __name__ == "__main__":
    unittest.main()
