#!/usr/bin/env python3
"""Regression tests for full-repo audit Batch 4 (brain_sync, harvest, self_profile, shared_memory & CLI)."""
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
REPO_ROOT = HUB_DIR.parent
for _p in (HUB_DIR, REPO_ROOT / "memory", REPO_ROOT / "collab"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import brain_sync  # noqa: E402
import harvest_collector  # noqa: E402
import memory_funnel  # noqa: E402
import mobile_intake  # noqa: E402
import remote_ask  # noqa: E402
import self_profile  # noqa: E402
import shared_memory  # noqa: E402
import step_graph  # noqa: E402


class TestAuditBatch4MemoryBrainAndCLI(unittest.TestCase):
    def test_brain_sync_pushes_previously_stranded_ahead_commits_even_with_clean_tree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vault = Path(td) / "vault"
            (vault / ".git").mkdir(parents=True)
            seen_cmds: list[list[str]] = []

            def fake_git(cmd, cwd=None, **kwargs):
                seen_cmds.append(list(cmd))
                if "pull" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if "status" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                if "rev-list" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout="2\n", stderr="")
                if "push" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            res = brain_sync.sync_vault(vault, push=True, runner=fake_git)
            self.assertTrue(res["ok"])
            self.assertFalse(res["committed"])
            self.assertTrue(res["pushed"])
            self.assertTrue(any("push" in c for c in seen_cmds))

    def test_harvest_collector_keeps_latest_turns_so_late_tracebacks_are_not_dropped(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            jl = Path(td) / "session.jsonl"
            lines = []
            for i in range(1, 20):
                lines.append(json.dumps({"role": "user", "content": f"ordinary turn number {i}"}))
            lines.append(json.dumps({"role": "user", "content": "Traceback (most recent call last): late crash in hub/worker.py"}))
            jl.write_text("\n".join(lines) + "\n", encoding="utf-8")
            rec = harvest_collector._parse_jsonl_transcript(jl, "agy", max_turns=6)
            self.assertIsNotNone(rec)
            texts = " ".join(t["text"] for t in rec["turns"])
            self.assertIn("Traceback (most recent call last)", texts)
            triaged = self_profile.triage_harvest_record(rec)
            self.assertEqual(triaged["route"], "bug_fix")

    def test_auto_refresh_preserves_memory_funnel_preference_candidates_and_health_full_protection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bdir = root / "brain"
            hdir = root / "harvest"
            self_profile.ensure_self_scaffold(bdir)

            # 1. memory_funnel structured preference candidate must NOT be drained by nightly auto_refresh_self_files
            memory_funnel.capture_correction_candidate(root, "ppt", "封面不要副标题，字号统一 18pt")
            refresh_res = self_profile.auto_refresh_self_files(bdir, today_str="2027-01-02")
            self.assertEqual(refresh_res["applied_count"], 0)
            batch = memory_funnel.build_neat_distill_batch(root, min_candidates=1)
            self.assertTrue(batch["ready"])
            self.assertEqual(batch["count"], 1)

            # 2. mobile_intake writes health_full marker so sparse health_summary cannot overwrite it
            mobile_intake.ingest_mobile_payload(
                hdir,
                {"kind": "health_full", "metrics": {"date": "2027-01-02", "sleep_hours": 7.5, "vo2max": 48.2}},
                brain_dir=bdir,
            )
            full_p = bdir / "self" / "health" / "2027-01-02.md"
            self.assertIn("<!-- kind: health_full -->", full_p.read_text(encoding="utf-8"))
            self.assertIn("48.2", full_p.read_text(encoding="utf-8"))

            # Now ingest a sparse health_summary for the same date and run triage
            mobile_intake.ingest_mobile_payload(
                hdir,
                {"kind": "health_summary", "date": "2027-01-02", "steps": 6000},
            )
            self_profile.run_harvest_triage(hdir, bdir)
            self.assertIn("48.2", full_p.read_text(encoding="utf-8"))

    def test_shared_memory_recovers_corrupt_cache_and_step_graph_blocks_absolute_escape(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "source"
            src.mkdir()
            (src / "profile.md").write_text("# Profile\n- concise\n", encoding="utf-8")
            (src / "resources.md").write_text("# Resources\n- local\n", encoding="utf-8")
            corrupt_cache = root / "memory" / "current.json"
            corrupt_cache.parent.mkdir(parents=True)
            corrupt_cache.write_text("{corrupt json", encoding="utf-8")

            with patch.object(shared_memory, "CACHE", corrupt_cache):
                bundle = shared_memory.compile_source(src)
            self.assertIn("revision", bundle)
            self.assertIn("profile", bundle["documents"])

            # step_graph must reject absolute paths escaping work_dir
            work = root / "work"
            work.mkdir()
            outside = (root / "outside.txt").resolve()
            with self.assertRaises(ValueError):
                step_graph._resolve_output_path(str(outside), work_dir=work)

    def test_remote_ask_uses_ssh_stdin_for_large_prompts_without_scp(self) -> None:
        seen_cmds: list[list[str]] = []
        seen_inputs: list[str] = []

        def fake_run(cmd, **kwargs):
            seen_cmds.append(list(cmd))
            seen_inputs.append(str(kwargs.get("input") or ""))
            return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true, "response": "DONE"}', stderr="")

        big_prompt = "x" * 9000
        with patch("subprocess.run", side_effect=fake_run):
            out = remote_ask.dispatch({"target": "codex", "prompt": big_prompt, "timeout": 60}, ssh_host="example-host")
        self.assertTrue(out["ok"])
        self.assertEqual(len(seen_cmds), 1)
        self.assertNotIn("scp", " ".join(seen_cmds[0]))
        self.assertIn(big_prompt, seen_inputs[0])

    def test_brain_index_redacts_pii_and_exempts_env_placeholders(self) -> None:
        import brain_index

        fake_id = "110101" + "19900101" + "1234"
        fake_bank = "622202" + "1234567890" + "123"
        fake_phone = "138" + "0013" + "8000"
        hex_sha = "a" + fake_phone + "f"
        raw = (
            f"身份证{fake_id} 卡号{fake_bank} 手机{fake_phone} "
            f"密码：Abc12345 ts=1798884423 ms=1798884423000 sha={hex_sha}\n"
            f"注意不要提交密码：\n- 一律走环境变量\n"
        )
        clean = brain_index.sanitize_brain_text(raw)
        self.assertNotIn(fake_id, clean)
        self.assertNotIn(fake_bank, clean)
        self.assertNotIn("手机" + fake_phone, clean)
        self.assertNotIn("Abc12345", clean)
        self.assertIn("密码：<redacted>", clean)
        self.assertIn("ts=1798884423", clean)
        self.assertIn("ms=1798884423000", clean)
        self.assertIn(f"sha={hex_sha}", clean)
        self.assertIn("注意不要提交密码：\n- 一律走环境变量", clean)

        with tempfile.TemporaryDirectory() as td:
            bdir = Path(td)
            (bdir / "skill.md").write_text(
                'curl -H "Authorization: Bearer $MN_CLI_TOKEN" -H "X-Key: api_key=${MY_KEY}" https://example.com\n'
                "注意不要提交密码：\n- 一律走环境变量\n"
                f"commit={hex_sha}\n",
                encoding="utf-8",
            )
            res = brain_index.rebuild_brain_index(bdir)
            self.assertTrue(res["ok"], f"Placeholders/multiline/hex should not trigger sensitive_pattern: {res}")

    def test_mobile_intake_health_full_merges_same_day_and_rounds_floats(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hdir = root / "harvest"
            bdir = root / "brain"
            self_profile.ensure_self_scaffold(bdir)
            # First sync (e.g. morning sleep)
            mobile_intake.ingest_mobile_payload(
                hdir,
                {"kind": "health_full", "date": "2027-01-02", "sleep_hours": 7.25, "resting_heart_rate": 57},
                brain_dir=bdir,
            )
            # Second sync (e.g. 23:30 full day without watch wearing)
            mobile_intake.ingest_mobile_payload(
                hdir,
                {
                    "kind": "health_full",
                    "date": "2027-01-02",
                    "steps": 8420,
                    "walking_running_distance": 5.839123456,
                    "flights_climbed": 9,
                },
                brain_dir=bdir,
            )
            body = (bdir / "self" / "health" / "2027-01-02.md").read_text(encoding="utf-8")
            self.assertIn("sleep_hours: 7.25", body)
            self.assertIn("resting_heart_rate: 57", body)
            self.assertIn("steps: 8420", body)
            self.assertIn("walking_running_distance: 5.84", body)
            self.assertIn("flights_climbed: 9", body)
            now_txt = (bdir / "self" / "now.md").read_text(encoding="utf-8")
            self.assertIn("睡眠 7.25", now_txt)
            self.assertIn("步数 8420", now_txt)
            self.assertIn("步行距离 5.84", now_txt)


if __name__ == "__main__":
    unittest.main()
