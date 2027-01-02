#!/usr/bin/env python3
"""Regression tests for full-repo audit Batch 1 (security, redlines, redaction & rollback)."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

HUB_DIR = Path(__file__).resolve().parent
REPO_ROOT = HUB_DIR.parent
for _p in (HUB_DIR, REPO_ROOT / "memory", REPO_ROOT / "scripts"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import brain_index  # noqa: E402
import cron_watchdog  # noqa: E402
import experiment_dag  # noqa: E402
import gemini_arbiter  # noqa: E402
import gpu_worker  # noqa: E402
import harvest_collector  # noqa: E402
import hub_config  # noqa: E402
import post_merge_verify  # noqa: E402
import reflect_worker  # noqa: E402
import remember  # noqa: E402
import safe_deploy_hub  # noqa: E402
import sanitize_check  # noqa: E402
import worker  # noqa: E402


class TestAuditBatch1SecurityAndRedlines(unittest.TestCase):
    def test_hub_config_path_matches_preserves_dotfiles_and_single_star_semantics(self) -> None:
        self.assertTrue(hub_config.path_matches(".env", "**/.env"))
        self.assertTrue(hub_config.path_matches("sub/.env", ".env"))
        self.assertTrue(hub_config.path_matches(".github/workflows/ci.yml", "**/.github/**"))
        self.assertTrue(hub_config.path_matches("./.env", ".env"))
        self.assertFalse(hub_config.path_matches("env.py", ".env.*"))
        self.assertFalse(hub_config.path_matches("env.json", ".env.*"))
        self.assertFalse(hub_config.path_matches("hub/test_x/evil.py", "hub/test_*.py"))
        self.assertTrue(hub_config.path_matches("hub/test_tasks.py", "hub/test_*.py"))

    def test_experiment_redline_catches_underscores_and_auto_accept_cannot_bypass(self) -> None:
        for bad_id in ("v2_final_eval", "libero_blind_run", "eval_heldout", "frozen_v2_ckpt", "eval_test_split"):
            self.assertTrue(
                experiment_dag.is_redline_experiment_stage({"id": bad_id, "stage": "eval"}),
                f"Expected redline hit for {bad_id}",
            )
        self.assertTrue(
            experiment_dag.is_redline_experiment_stage(
                {"id": "exp-1", "spec": {"config": "configs/final_eval.json"}}
            )
        )
        self.assertFalse(
            gpu_worker.should_auto_accept(
                {"id": "v2-final-blind-g3", "title": "blind eval"},
                {"auto_accept": True},
                {"status": "ok"},
            )
        )
        self.assertFalse(
            gpu_worker.should_auto_accept(
                {"id": "run-1", "title": "normal"},
                {"auto_accept": True, "eval_split": "heldout"},
                {"status": "ok"},
            )
        )

    def test_worker_receipt_escapes_backticks_as_literal_unicode_escape(self) -> None:
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            worker.receipt("t-1", "detail with ```fence``` inside", "title")
        rendered = buf.getvalue()
        body = rendered.split("```agent-autoloop\n", 1)[1].rsplit("\n```", 1)[0]
        self.assertNotIn("`", body)
        self.assertIn("\\u0060", body)
        parsed = json.loads(body)
        self.assertIn("```fence```", parsed["notice"][0]["text"])

    def test_post_merge_verify_matches_glob_forbidden_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mirror = Path(td)
            (mirror / "weights").mkdir()
            (mirror / "weights" / "model.pt").write_bytes(b"123")
            (mirror / "sub").mkdir()
            (mirror / "sub" / ".env").write_text("X=1\n", encoding="utf-8")
            failures = post_merge_verify.redline_failures(
                mirror,
                {"forbidden_files": ["*.pt", "**/.env"], "pinned_files": {}},
            )
            self.assertEqual(len(failures), 2)

    def test_gemini_arbiter_runs_sandboxed_and_strips_host_secrets(self) -> None:
        seen: dict = {}

        def fake_run(cmd, **kwargs):
            seen["cmd"] = list(cmd)
            seen["cwd"] = kwargs.get("cwd")
            seen["env"] = dict(kwargs.get("env") or {})
            seen["encoding"] = kwargs.get("encoding")
            return subprocess.CompletedProcess(cmd, 0, stdout="OVERRIDE_OK\nsafe", stderr="")

        fake_gh = "ghp_" + "secret" + ("1" * 20)
        fake_ds = "sk-" + "test" + ("1" * 16)
        with patch.dict(os.environ, {"GH_TOKEN": fake_gh, "DEEPSEEK_API_KEY": fake_ds}, clear=False), \
             patch("subprocess.run", side_effect=fake_run):
            res = gemini_arbiter.arbitrate("test prompt")
        self.assertEqual(res["verdict"], "OVERRIDE_OK")
        self.assertIn("--sandbox", seen["cmd"])
        self.assertIn("--settings", seen["cmd"])
        self.assertEqual(seen["encoding"], "utf-8")
        self.assertNotIn("GH_TOKEN", seen["env"])
        self.assertNotIn("DEEPSEEK_API_KEY", seen["env"])

    def test_redaction_covers_json_secrets_sk_aiza_and_reflect_files(self) -> None:
        raw_json = '{"api_key": "super_secret_value_12345", "password": "pw_value_999"}'
        cleaned_h = harvest_collector.sanitize_private_text(raw_json)
        self.assertNotIn("super_secret_value_12345", cleaned_h)
        self.assertNotIn("pw_value_999", cleaned_h)

        fake_bearer_val = "tok_" + "abcdef123456"
        fake_aiza = "AIza" + "SyDummyKeyValue1234567890"
        fake_sk = "sk-" + "0123456789abcdef0123456789abcdef"
        cleaned_b = brain_index.sanitize_brain_text(
            raw_json + " Authorization: " + "Bearer " + fake_bearer_val + " " + fake_aiza + " " + fake_sk
        )
        self.assertNotIn("super_secret_value_12345", cleaned_b)
        self.assertNotIn(fake_bearer_val, cleaned_b)
        self.assertNotIn(fake_aiza, cleaned_b)
        self.assertNotIn(fake_sk, cleaned_b)
        # Already-redacted Authorization: Bearer <redacted> must NOT trigger sensitive_pattern false positive
        self.assertFalse(any(rx.search("Authorization: Bearer <redacted>") for rx in brain_index.SECRET_PATTERNS))
        self.assertFalse(any(rx.search("Bearer <redacted>") for rx in brain_index.SECRET_PATTERNS))

        sec_rx = dict(sanitize_check.PATTERNS)["Secret/Token/Webhook"]
        self.assertIsNotNone(sec_rx.search(fake_sk))
        self.assertIsNotNone(sec_rx.search(fake_aiza))
        self.assertIsNotNone(sec_rx.search("Authorization: " + "Bearer " + "abcdef1234567890"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home_file = "/" + "Users" + "/alice/secret.py"
            res = reflect_worker.reflect_merged_commit(
                root,
                "owner/repo",
                "abcdef123456",
                commit_subject="fix leak",
                changed_files=[fake_home_file],
                repair_turns=1,
                findings=["Bearer " + "tok_1234567890abcd leaked"],
            )
            self.assertEqual(res["status"], "written")
            note_file = Path(res["note_path"]) if "note_path" in res else next((root / "brain" / "lessons").glob("*.md"))
            note_text = note_file.read_text(encoding="utf-8")
            self.assertNotIn("/" + "Users" + "/alice/", note_text)
            self.assertNotIn("tok_1234567890abcd", note_text)

    def test_safe_deploy_fail_closed_on_diff_error_and_watchdog_ignores_predeploy_logs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            repo.mkdir()
            (root / "bin").mkdir()
            (root / "bin" / "deployed_sha.txt").write_text("deadbeef1234\n", encoding="utf-8")

            def fake_run(cmd, **kwargs):
                if "fetch" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if "diff" in cmd:
                    return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: bad revision")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch("subprocess.run", side_effect=fake_run), \
                 patch("subprocess.check_output", return_value="cafebabe5678\n"):
                out = safe_deploy_hub.safe_deploy(repo, hub_root=root, dry_run=True)
            self.assertEqual(out["status"], "rejected_diff_failed")

        # Watchdog Tier-3 rollback ignores pre-deploy traceback bytes before deployed_log_offsets.json
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "bin").mkdir()
            (root / "logs").mkdir()
            (root / "state").mkdir()
            old_tb = (
                "Traceback (most recent call last):\n"
                '  File "/tmp/bin/cron_watchdog.py", line 10, in x\n'
                "ValueError: old pre-deploy error\n"
            )
            log_p = root / "logs" / "watchdog-cron.log"
            log_p.write_text(old_tb, encoding="utf-8")
            now_ts = time.time()
            (root / "bin" / "deployed_sha.txt").write_text("abc123456789\n", encoding="utf-8")
            (root / "bin" / "deployed_files.json").write_text('["cron_watchdog.py"]\n', encoding="utf-8")
            (root / "state" / "deployed_log_offsets.json").write_text(
                json.dumps({"sha": "abc123456789", "ts": now_ts, "offsets": {"watchdog-cron.log": log_p.stat().st_size}}),
                encoding="utf-8",
            )
            # Even if a benign info line is appended after deploy, old traceback MUST NOT trigger rollback
            with log_p.open("a", encoding="utf-8") as fh:
                fh.write("WATCHDOG_OK synced_models=0\n")
            os.utime(log_p, (now_ts + 5, now_ts + 5))

            import tasks
            with patch.object(cron_watchdog, "ROOT", root), \
                 patch.object(tasks, "ROOT", root / "tasks"):
                summary = cron_watchdog.run_watchdog(
                    now=now_ts + 10,
                    state_file=root / "state" / "wd.json",
                    alert_log=root / "logs" / "alerts.log",
                    dry_run=True,
                )
            self.assertIsNone(summary["rolled_back"])

    def test_remember_rolls_back_source_file_when_publish_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "shared-memory" / "source"
            src.mkdir(parents=True)
            prof = src / "profile.md"
            orig = "# 个人偏好\n- [2027-01-01] 原始条目\n"
            prof.write_text(orig, encoding="utf-8")

            with patch.object(remember, "ROOT", root), \
                 patch.object(remember, "SOURCE", src), \
                 patch.object(remember, "LOCK_FILE", root / "shared-memory" / "memory.lock"), \
                 patch.object(remember, "run_publish", return_value=1):
                rc = remember.cmd_update("profile", "原始条目", "会导致超限的新条目", sync_rules=False)
            self.assertEqual(rc, 1)
            self.assertEqual(prof.read_text(encoding="utf-8"), orig)

            with self.assertRaises(ValueError):
                remember.check_no_secrets("-----BEGIN " + "RSA PRIVATE KEY-----")


if __name__ == "__main__":
    unittest.main()
