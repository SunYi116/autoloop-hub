"""Unit tests for three-machine AI failover router (account-pool, heterogeneity, shedding)."""
from __future__ import annotations

import importlib
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HUB_DIR = Path(__file__).resolve().parent
REPO_ROOT = HUB_DIR.parent
sys.path.insert(0, str(HUB_DIR))


class TestAIRouter(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        policy = json.loads((REPO_ROOT / "configs" / "routing-policy.example.json").read_text(encoding="utf-8"))
        (self.home / "routing_policy.json").write_text(json.dumps(policy), encoding="utf-8")
        os.environ["AUTOLOOP_HOME"] = str(self.home)
        import ai_router
        self.router = importlib.reload(ai_router)
        self.router.POLICY_PATH = self.home / "routing_policy.json"
        self.router.STATE_PATH = self.home / "router_state.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _select(self, *args, codex_q=None, **kwargs):
        with mock.patch.object(self.router, "_worker_online_map", return_value={}),              mock.patch.object(self.router.quotas, "codex", return_value=codex_q):
            return self.router.select_slot(*args, **kwargs)

    def test_primary_routes_and_heterogeneous_reviewer(self) -> None:
        dev = self._select("develop")
        self.assertEqual(dev["selected"], "linux:codex")
        self.assertFalse(dev["is_failover"])

        rev = self._select("review", author_provider="codex")
        self.assertEqual(rev["selected"], "win:claude")
        self.assertTrue(rev["is_failover"])

    def test_machine_failure_hysteresis_fails_over_to_mac_codex(self) -> None:
        self.router.record_outcome("linux:codex", False, reason="timeout", is_quota=False)
        # 1st failure -> degraded, normal priority still stays on primary
        r1 = self._select("develop", priority="normal")
        self.assertEqual(r1["selected"], "linux:codex")

        # 2nd failure -> triggers hysteresis cooldown, fails over to mac:codex
        self.router.record_outcome("linux:codex", False, reason="timeout", is_quota=False)
        r2 = self._select("develop", priority="normal")
        self.assertEqual(r2["selected"], "mac:codex")
        self.assertTrue(r2["is_failover"])

    def test_shared_account_pool_quota_prevents_ping_pong(self) -> None:
        # Put linux:codex and mac:codex on the same account_pool to verify quota skips both
        pol = json.loads(self.router.POLICY_PATH.read_text(encoding="utf-8"))
        for s in pol["slots"]:
            if s["provider"] == "codex":
                s["account_pool"] = "shared-codex-acct"
        self.router.POLICY_PATH.write_text(json.dumps(pol), encoding="utf-8")

        self.router.record_outcome("linux:codex", False, reason="429", resets_at=time.time() + 600, is_quota=True)
        r = self._select("develop")
        self.assertEqual(r["selected"], "linux:dsh")
        self.assertTrue(r["is_failover"])

    def test_proactive_shedding_for_low_priority_at_85pct(self) -> None:
        high_q = {"at": time.time(), "windows": [{"name": "5h", "used": 90.0, "minutes": 300, "resets": time.time() + 1800}]}
        r_low = self._select("develop", priority="low", codex_q=high_q)
        self.assertEqual(r_low["selected"], "mac:codex")
        r_high = self._select("develop", priority="high", codex_q=high_q)
        self.assertEqual(r_high["selected"], "linux:codex")

    def test_capability_tag_filter(self) -> None:
        r = self._select("develop", required_caps=["linux-gpu"])
        self.assertEqual(r["selected"], "linux:codex")


if __name__ == "__main__":
    unittest.main()
