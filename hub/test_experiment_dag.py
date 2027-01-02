#!/usr/bin/env python3
"""Tests for hub/experiment_dag.py post-train DAG chaining, redline gates, and Feishu conclusion push."""
from __future__ import annotations

import json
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

import experiment_dag  # noqa: E402
import gpu_worker  # noqa: E402
import hub_config  # noqa: E402
import tasks  # noqa: E402


class TestExperimentDag(unittest.TestCase):
    def test_enqueue_pipeline_chains_train_val_eval_archive_and_guards_redline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_root = tasks.ROOT
            old_repos = tasks.REPOSITORIES
            tasks.ROOT = Path(td) / "tasks"
            tasks.REPOSITORIES = ("org/demo-research",)
            try:
                db = tasks.connect()
                # 1. Valid routine val pipeline chains train_r -> train_n -> val_eval -> archive_pr
                res = experiment_dag.enqueue_experiment_pipeline(
                    db,
                    {
                        "pipeline_id": "stage2-ab",
                        "repo": "org/demo-research",
                        "runner": "demo-runner",
                        "notify_feishu": True,
                        "train_tasks": [
                            {"id": "s2-train-r", "title": "Train Arm R", "spec": {"output_name": "arm_r.pt"}},
                            {"id": "s2-train-n", "title": "Train Arm N", "chain_prev": True, "spec": {"output_name": "arm_n.pt"}},
                        ],
                        "val_eval": {
                            "id": "s2-val-eval",
                            "title": "Eval Arm R vs Arm N on val",
                            "spec": {"split": "val", "arms": ["arm_r", "arm_n"]},
                        },
                        "archive_pr": {
                            "id": "s2-archive-pr",
                            "title": "Draft results PR for stage2-ab",
                        },
                    },
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["train_ids"], ["s2-train-r", "s2-train-n"])
                self.assertEqual(res["eval_id"], "s2-val-eval")
                self.assertEqual(res["archive_id"], "s2-archive-pr")

                row_n = db.execute("SELECT dependencies, spec FROM tasks WHERE id='s2-train-n'").fetchone()
                self.assertEqual(json.loads(row_n["dependencies"]), ["s2-train-r"])
                self.assertTrue(json.loads(row_n["spec"])["auto_accept"])

                row_ev = db.execute("SELECT dependencies, spec, not_before FROM tasks WHERE id='s2-val-eval'").fetchone()
                self.assertEqual(json.loads(row_ev["dependencies"]), ["s2-train-r", "s2-train-n"])
                self.assertIsNone(row_ev["not_before"])

                row_ar = db.execute("SELECT kind, dependencies FROM tasks WHERE id='s2-archive-pr'").fetchone()
                self.assertEqual(row_ar["kind"], "develop")
                self.assertEqual(json.loads(row_ar["dependencies"]), ["s2-val-eval"])

                # 2. Redline test/heldout eval is REJECTED atomically (even with non-empty train_tasks -> 0 partial DB rows!)
                before_cnt = db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
                with self.assertRaises(ValueError):
                    experiment_dag.enqueue_experiment_pipeline(
                        db,
                        {
                            "pipeline_id": "bad-test-pipe",
                            "repo": "org/demo-research",
                            "runner": "demo-runner",
                            "train_tasks": [{"id": "bad-partial-train", "title": "Should not persist"}],
                            "val_eval": {"id": "bad-heldout-eval", "title": "Final heldout eval", "spec": {"split": "test"}},
                        },
                    )
                after_cnt = db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
                self.assertEqual(after_cnt, before_cnt, "Rejected pipeline must not leave partial train tasks in tasks.db")

                # 3. With gate_redline=True, redline stage is pinned with far-future not_before & auto_accept=False
                gated = experiment_dag.enqueue_experiment_pipeline(
                    db,
                    {
                        "pipeline_id": "gated-pipe",
                        "repo": "org/demo-research",
                        "runner": "demo-runner",
                        "train_tasks": [],
                        "val_eval": {"id": "gated-heldout-eval", "title": "Final heldout eval", "spec": {"split": "test"}},
                    },
                    gate_redline=True,
                )
                row_g = db.execute("SELECT not_before, spec FROM tasks WHERE id=?", (gated["eval_id"],)).fetchone()
                self.assertEqual(row_g["not_before"], experiment_dag.HOLD_NOT_BEFORE)
                self.assertFalse(json.loads(row_g["spec"])["auto_accept"])
                db.close()
            finally:
                tasks.ROOT = old_root
                tasks.REPOSITORIES = old_repos

    def test_post_accept_hook_renders_comparison_table_enqueues_guarded_followup_and_pushes_feishu(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old_root = tasks.ROOT
            old_repos = tasks.REPOSITORIES
            tasks.ROOT = root / "tasks"
            tasks.REPOSITORIES = ("org/demo-research",)
            try:
                db = tasks.connect()
                spec = {
                    "runner": "demo-runner",
                    "mode": "eval_arms",
                    "split": "val",
                    "pipeline_id": "pipe-v3",
                    "auto_accept": True,
                    "notify_feishu": True,
                    "on_done_enqueue": [
                        {"id": "pipe-v3-heldout", "kind": "experiment", "title": "Final test split eval", "spec": {"runner": "demo-runner", "split": "test"}},
                        {"id": "pipe-v3-archive", "kind": "develop", "title": "Draft results PR"},
                    ],
                }
                tasks.add(db, {
                    "id": "pipe-v3-eval",
                    "repo": "org/demo-research",
                    "kind": "experiment",
                    "title": "Val eval",
                    "goal": "eval",
                    "acceptance": "ok",
                    "spec": spec,
                })
                tasks.claim(db, kind="experiment")
                receipt = {
                    "status": "ok",
                    "wall_s": 420,
                    "arms": {
                        "arm_r": {"sr": 0.85, "episodes": 20, "disconnected": 0},
                        "arm_n": {"sr": 0.75, "episodes": 20, "disconnected": 0},
                    },
                }
                tasks.finish(db, "pipe-v3-eval", "review", receipt)
                tasks.accept(db, "pipe-v3-eval")

                sent: list[str] = []

                def fake_send(cmd, **kwargs):
                    sent.append(str(kwargs.get("input") or ""))
                    return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

                task_row = dict(db.execute("SELECT * FROM tasks WHERE id='pipe-v3-eval'").fetchone())
                with patch.object(hub_config, "feishu_chat_config", return_value={"enabled": True, "owner_open_ids": ["ou_1"], "lark_bin": "lark-cli"}):
                    out = experiment_dag.on_experiment_accepted(db, task_row, spec, receipt, root=root, runner=fake_send)

                self.assertTrue(out["ok"])
                self.assertEqual(set(out["enqueued_followups"]), {"pipe-v3-heldout", "pipe-v3-archive"})
                # Redline heldout follow-up MUST be gated with far-future not_before & auto_accept=False
                r_held = db.execute("SELECT not_before, spec FROM tasks WHERE id='pipe-v3-heldout'").fetchone()
                self.assertEqual(r_held["not_before"], experiment_dag.HOLD_NOT_BEFORE)
                self.assertFalse(json.loads(r_held["spec"])["auto_accept"])

                # Comparison table + <30 episodes caution pushed to domestic Feishu (and never clobbers digest hash)
                self.assertTrue(out["feishu_push"]["sent"])
                self.assertEqual(len(sent), 1)
                self.assertIn("arm_r", sent[0])
                self.assertIn("0.850", sent[0])
                self.assertIn("<30", sent[0])
                self.assertTrue((root / "state" / "last_exp_pipeline_hash.txt").is_file())
                self.assertFalse((root / "state" / "last_feishu_digest_hash.txt").exists())
                db.close()
            finally:
                tasks.ROOT = old_root
                tasks.REPOSITORIES = old_repos


if __name__ == "__main__":
    unittest.main()
