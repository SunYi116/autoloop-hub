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
    def test_default_model_and_effort_match_astra_medium(self) -> None:
        self.assertEqual(worker.TASK_MODEL, "gpt-6.3-astra")
        self.assertEqual(worker.DEVELOP_REASONING_EFFORT, "medium")
        self.assertEqual(autofix.AUTOFIX_MODEL, "gpt-6.3-astra")
        self.assertEqual(autofix.AUTOFIX_EFFORT, "medium")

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


if __name__ == "__main__":
    unittest.main()
