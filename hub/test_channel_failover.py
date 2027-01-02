#!/usr/bin/env python3
"""Tests for hub/channel_failover.py half-open circuit breaker, Mac Gemini failover & Automation Radar."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

HUB_DIR = Path(__file__).resolve().parent
MEM_DIR = HUB_DIR.parent / "memory"
for _p in (HUB_DIR, MEM_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import channel_failover  # noqa: E402
import cron_doctor  # noqa: E402
import self_profile  # noqa: E402


class TestChannelFailoverAndAutomationRadar(unittest.TestCase):
    def test_half_open_circuit_breaker_fails_over_to_mac_and_auto_recovers_silently(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            t0 = 1_800_000_000.0
            local_calls: list[str] = []
            mac_calls: list[str] = []
            local_logged_in = {"ok": False}

            def fake_local(prompt: str):
                local_calls.append(prompt)
                if local_logged_in["ok"]:
                    return True, "from-5060-local", ""
                return False, "", "Eligibility check failed: Your current account is not eligible"

            def fake_mac(prompt: str):
                mac_calls.append(prompt)
                return True, "from-mac-main", ""

            # 1. Primary 5060 fails eligibility -> trips 30m cooldown and seamlessly serves via Mac in the SAME call
            r1 = channel_failover.invoke_gemini_with_failover(
                "p1", root=root, local_runner=fake_local, mac_runner=fake_mac, now=t0
            )
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["slot"], "mac-main-agy")
            self.assertEqual(r1["output"], "from-mac-main")
            self.assertEqual(len(local_calls), 1)
            self.assertEqual(len(mac_calls), 1)

            # 2. During cooldown (10 min later), primary is SKIPPED (0 wasted latency) and Mac answers directly
            r2 = channel_failover.invoke_gemini_with_failover(
                "p2", root=root, local_runner=fake_local, mac_runner=fake_mac, now=t0 + 600
            )
            self.assertTrue(r2["ok"])
            self.assertEqual(r2["slot"], "mac-main-agy")
            self.assertEqual(len(local_calls), 1, "Primary must be skipped during cooldown")
            self.assertEqual(len(mac_calls), 2)

            # 3. Owner silently logs back into 5060 WITHOUT telling anyone; after cooldown (31 min), half-open probe auto-recovers 5060!
            local_logged_in["ok"] = True
            r3 = channel_failover.invoke_gemini_with_failover(
                "p3", root=root, local_runner=fake_local, mac_runner=fake_mac, now=t0 + 1860
            )
            self.assertTrue(r3["ok"])
            self.assertEqual(r3["slot"], "local-agy")
            self.assertEqual(r3["output"], "from-5060-local")
            self.assertTrue(r3["recovered"])
            self.assertEqual(len(local_calls), 2)
            self.assertEqual(len(mac_calls), 2)

            # 4. Subsequent call stays on healthy primary 5060
            r4 = channel_failover.invoke_gemini_with_failover(
                "p4", root=root, local_runner=fake_local, mac_runner=fake_mac, now=t0 + 1900
            )
            self.assertEqual(r4["slot"], "local-agy")
            self.assertFalse(r4["recovered"])

    def test_concurrent_recovery_not_clobbered_by_inflight_failover(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spath = root / "state" / "channel_health.json"
            t0 = 1_800_000_000.0
            # Trip local-agy into cooldown first
            channel_failover.mark_slot_failed("gemini", "local-agy", "401 login", state_path=spath, now=t0)

            def fake_mac_while_doctor_recovers_primary(prompt: str):
                # Simulate cron_doctor concurrently recovering local-agy while Mac call is in-flight
                channel_failover.mark_slot_healthy("gemini", "local-agy", state_path=spath, now=t0 + 60)
                return True, "mac-reply", ""

            res = channel_failover.invoke_gemini_with_failover(
                "p-inflight",
                root=root,
                local_runner=lambda p: (False, "", "should-be-skipped"),
                mac_runner=fake_mac_while_doctor_recovers_primary,
                now=t0 + 50,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["slot"], "mac-main-agy")
            # Disk state must preserve local-agy as healthy (not clobbered back to open!)
            disk = json.loads(spath.read_text(encoding="utf-8"))
            self.assertEqual(disk["channels"]["gemini"]["local-agy"]["status"], "healthy")
            self.assertEqual(disk["channels"]["gemini"]["mac-main-agy"]["status"], "healthy")

    def test_cron_doctor_reports_failover_mac_active_and_mirror_coach_includes_automation_radar(self) -> None:
        import subprocess
        from unittest.mock import patch
        import hub_config

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            def fake_run(cmd, **kwargs):
                s = " ".join(str(x) for x in cmd)
                if "agy-ask" in s:
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Eligibility check failed")
                if "codex-worker" in s:
                    return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}', stderr="")
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            with patch.object(hub_config, "scheduler_config", return_value={"deepseek": {"base_url": "https://api.example.invalid/v1", "env_key": "K", "model": "ds"}}), \
                 patch.dict("os.environ", {"K": "dummy"}), \
                 patch("shutil.which", side_effect=lambda name: f"/usr/bin/{name}"):
                m_res = cron_doctor.check_model_channels(
                    root=root,
                    runner=fake_run,
                    http_probe=lambda *a: {"ok": True, "status": "ok"},
                    mac_gemini_probe=lambda prompt: (True, "OK", ""),
                )
            self.assertTrue(m_res["ok"])
            self.assertEqual(m_res["channels"]["gemini_agy"]["status"], "failover_mac_active")

            # Automation Radar instruction present in both daily & weekly Mirror Coach briefs
            bdir = root / "brain"
            self_profile.ensure_self_scaffold(bdir)
            anchors = [{"session_id": "s1", "source": "agy", "user_turns": 6, "friction_hits": 2, "sample_prompts": ["每次都要手动同步"]}]
            daily = self_profile.build_mirror_coach_brief(bdir, anchors, cadence="daily")
            weekly = self_profile.build_mirror_coach_brief(bdir, anchors, cadence="weekly")
            self.assertIn("省力自动化雷达", daily["prompt"])
            self.assertIn("省力自动化建议", weekly["prompt"])
            self.assertIn("autoloop-hub", weekly["prompt"])


if __name__ == "__main__":
    unittest.main()
