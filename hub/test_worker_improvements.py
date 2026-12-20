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
        base = Path("/tmp/autoloop-test-root")
        a = autofix.repair_folder(base, "org/repo-alpha", 16)
        b = autofix.repair_folder(base, "org/repo-beta", 16)
        self.assertNotEqual(a, b)
        self.assertEqual(a.name, "16")
        self.assertEqual(b.name, "16")
        self.assertEqual(a.parent.name, "org__repo-alpha")
        self.assertEqual(b.parent.name, "org__repo-beta")


if __name__ == "__main__":
    unittest.main()
