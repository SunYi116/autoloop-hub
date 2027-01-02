#!/usr/bin/env python3
"""Regression tests for full-repo audit Batch 3 (Feishu, scheduler, repo_sync, reflect & verifier)."""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HUB_DIR = Path(__file__).resolve().parent
REPO_ROOT = HUB_DIR.parent
for _p in (HUB_DIR, REPO_ROOT / "memory"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import feishu_ops_chat  # noqa: E402
import hub_config  # noqa: E402
import ops_inbox  # noqa: E402
import reflect_worker  # noqa: E402
import repo_sync  # noqa: E402
import ruminate_reviews  # noqa: E402
import scheduler_worker  # noqa: E402
import tasks  # noqa: E402


class TestAuditBatch3SchedulerFeishuAndRoutine(unittest.TestCase):
    def test_push_digest_preserves_approval_section_when_summary_exceeds_3800_chars(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            long_body = "### Autoloop 简报\n" + ("长正文背景说明。" * 500)
            approval = "\n\n#### 待你一次批复（括号内为推荐项；标 [红线] 项不参与全按推荐）\n1. [红线] 重要阻塞项确认\n   A: 修复 | B: 复审 | C: 跳过"
            seen_inputs: list[str] = []

            def fake_send(cmd, **kwargs):
                seen_inputs.append(str(kwargs.get("input") or ""))
                return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

            with patch.object(hub_config, "feishu_chat_config", return_value={"enabled": True, "owner_open_ids": ["ou_1"], "lark_bin": "lark-cli"}):
                res = scheduler_worker.push_digest_to_feishu(root, long_body + approval, {"items": []}, runner=fake_send)
            self.assertTrue(res["sent"])
            self.assertLessEqual(len(seen_inputs[0]), 3800)
            self.assertIn("#### 待你一次批复", seen_inputs[0])
            self.assertIn("[红线] 重要阻塞项确认", seen_inputs[0])

    def test_apply_batch_reply_checks_live_escalation_drift_and_executes_memory_funnel(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old_root = tasks.ROOT
            try:
                tasks.ROOT = root / "tasks"
                with closing(tasks.connect()) as db:
                    tasks.add(db, {"id": "esc-1", "title": "t1", "goal": "g1", "acceptance": "a1", "kind": "develop"})
                    # Move task to done so the escalation card item is now drifted/stale
                    db.execute("UPDATE tasks SET state='done' WHERE id='esc-1'")
                    db.commit()

                    prop_p = root / "state" / "latest_memory_funnel_proposal.md"
                    prop_p.parent.mkdir(parents=True, exist_ok=True)
                    prop_p.write_text("# Memory Proposal\n- keep concise\n", encoding="utf-8")

                    card = {
                        "card_id": "c1",
                        "items": [
                            {
                                "num": 1,
                                "item_id": "escalation-11111111",
                                "state_digest": "111111111111",
                                "is_redline": True,
                                "kind": "escalation",
                                "repo": hub_config.get_default_repo(),
                                "title": "已完成的告警",
                                "recommended": "A",
                                "meta": {"task_id": "esc-1", "option_actions": {"A": "requeue_fix"}},
                            },
                            {
                                "num": 2,
                                "item_id": "memory_funnel-22222222",
                                "state_digest": "222222222222",
                                "is_redline": False,
                                "kind": "memory_funnel",
                                "repo": "",
                                "title": "周度精编",
                                "recommended": "A",
                                "meta": {},
                            },
                        ],
                    }
                    (root / "state" / "latest_batch_card.json").write_text(json.dumps(card, ensure_ascii=False), encoding="utf-8")
                    # Production call omits current_digests; live DB check must skip drifted #1 and execute #2
                    out = scheduler_worker.apply_batch_owner_reply(db, root, "1A 2A")
                    self.assertIn(1, out["skipped_stale"])
                    self.assertFalse(prop_p.exists(), "memory_funnel proposal should be archived/cleared after A")
                    self.assertTrue(any((root / "state" / "applied_proposals").glob("*-memory-funnel.md")))
            finally:
                tasks.ROOT = old_root

    def test_repo_sync_preserves_auto_deliver_labels_as_list(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_p = root / "hub-config.json"
            cfg_p.write_text(json.dumps({"owner": "alice", "default_repo": "alice/main", "repos": {}}, ensure_ascii=False), encoding="utf-8")
            discovered = [{"nameWithOwner": "alice/newrepo", "isPrivate": False, "isArchived": False, "isFork": False, "defaultBranchRef": {"name": "main"}}]
            res = repo_sync.sync_repos_into_config(
                cfg_p,
                discovered,
                policy={"enabled": True, "auto_deliver_labels": True, "default_tier": "proposal_only"},
            )
            self.assertEqual(res["newly_added"], ["alice/newrepo"])
            saved = json.loads(cfg_p.read_text(encoding="utf-8"))
            self.assertEqual(saved["repos"]["alice/newrepo"]["auto_deliver_labels"], ["deliver", "autofix"])

    def test_ops_inbox_hashes_attachments_into_routine_id_and_feishu_rejects_empty_download(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old_root = tasks.ROOT
            try:
                tasks.ROOT = root / "tasks"
                with closing(tasks.connect()) as db:
                    t1 = ops_inbox.enqueue_routine_task(db, "周报整理", "按本周数据整理", attachments=[{"name": "a.pdf", "rel_path": "inbox/a.pdf"}])
                    t2 = ops_inbox.enqueue_routine_task(db, "周报整理", "按本周数据整理", attachments=[{"name": "b.pdf", "rel_path": "inbox/b.pdf"}])
                    self.assertNotEqual(t1, t2)
            finally:
                tasks.ROOT = old_root

            self.assertNotIn("batch_reply", feishu_ops_chat.ALLOWED_CHAT_ACTIONS)
            with self.assertRaises(ValueError):
                feishu_ops_chat.save_inbound_attachment(
                    root,
                    "om_1",
                    {"kind": "file", "file_key": "fk_1", "name": "empty.txt"},
                    cfg={"max_attachment_mb": 10},
                    download_fn=lambda mid, fk, k, dst: dst.write_bytes(b""),
                )

    def test_reflect_worker_skips_routine_and_ruminate_ignores_passed_review_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old_root = tasks.ROOT
            try:
                tasks.ROOT = root / "tasks"
                with closing(tasks.connect()) as db:
                    tasks.add(db, {"id": "routine-alpha-1", "kind": "routine", "title": "周报", "goal": "g", "acceptance": "a"})
                    db.execute(
                        "UPDATE tasks SET state='done', attempts=2, result=? WHERE id='routine-alpha-1'",
                        (json.dumps({"recovery": "重试过一次"}),),
                    )
                    db.commit()
                ref = reflect_worker.reflect_recent_tasks(root)
                self.assertEqual(ref, [])
            finally:
                tasks.ROOT = old_root

            self.assertEqual(ruminate_reviews.extract_history_signal('{"recovery": "已按审查意见自动修复 1 次并通过复审。"}'), "")


if __name__ == "__main__":
    unittest.main()
