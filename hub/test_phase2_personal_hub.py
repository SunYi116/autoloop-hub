#!/usr/bin/env python3
"""Comprehensive regression tests for Phase 2 & v2.2 upgrades:
1. Full hub log + tasks.error + Node/TS error self-healing detection in `cron_watchdog.py`
2. Unified multi-client inbox (`ops_inbox.py`) and capability-routed `kind='routine'` lane (`routine_worker.py`)
3. Conversational Feishu Ops Agent (`feishu_ops_chat.py`) with multi-turn memory, attachment intake & owner auth
4. Warm-tier conflict-free private Git brain sync (`brain_sync.py`)
5. Two-stage `neat-freak` personal memory funnel (`memory_funnel.py`)
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT / "hub", ROOT / "memory"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import brain_sync  # noqa: E402
import cron_watchdog  # noqa: E402
import feishu_ops_chat  # noqa: E402
import hub_config  # noqa: E402
import memory_funnel  # noqa: E402
import ops_inbox  # noqa: E402
import routine_worker  # noqa: E402
import tasks  # noqa: E402


class TestPhase2PersonalHub(unittest.TestCase):
    def test_watchdog_v22_scans_all_hub_logs_ts_errors_and_tasks_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_root = tasks.ROOT
            old_repos = tasks.REPOSITORIES
            try:
                root = Path(td)
                tasks.ROOT = root / "tasks"
                tasks.REPOSITORIES = ("org/autoloop-hub",)
                logs_dir = root / "logs"
                logs_dir.mkdir(parents=True)
                # 1. Python traceback in scheduler.log (previously missed)
                (logs_dir / "scheduler.log").write_text(
                    'Traceback (most recent call last):\n'
                    '  File "/tmp/hub/scheduler_worker.py", line 188, in run_scheduler_cycle\n'
                    'KeyError: \'missing_field\'\n',
                    encoding="utf-8",
                )
                # 2. Node/TS exception in delivery.log (previously missed)
                (logs_dir / "delivery.log").write_text(
                    "TypeError: Cannot read properties of undefined (reading 'sha')\n"
                    "    at runDelivery (file:///tmp/hub/delivery-autofix.ts:242:18)\n",
                    encoding="utf-8",
                )
                db = tasks.connect()
                # 3. Traceback stored directly in tasks.error
                tasks.add(
                    db,
                    {
                        "id": "broken-plan-1",
                        "repo": "org/autoloop-hub",
                        "title": "Plan broke",
                        "goal": "g",
                        "acceptance": "a",
                        "kind": "plan",
                    },
                )
                tasks.claim(db, kind="plan")
                tasks.finish(
                    db,
                    "broken-plan-1",
                    "blocked",
                    {"completed": "failed"},
                    'Traceback (most recent call last):\n  File "/tmp/bin/plan_worker.py", line 91, in prompt\nAttributeError: bad_attr\n',
                )
                state = {"selfheal": {}}
                queued = cron_watchdog.queue_selfheal_incidents(
                    db, state, now=1_700_000_000.0, log_dir=logs_dir, hub_repo="org/autoloop-hub"
                )
                self.assertEqual(len(queued), 3)
                titles = [r["title"] for r in db.execute("SELECT title FROM tasks WHERE id LIKE 'selfheal-%'").fetchall()]
                self.assertTrue(any("scheduler_worker.py" in t for t in titles))
                self.assertTrue(any("delivery-autofix.ts" in t for t in titles))
                self.assertTrue(any("plan_worker.py" in t for t in titles))
                db.close()
            finally:
                tasks.ROOT = old_root
                tasks.REPOSITORIES = old_repos

    def test_routine_lane_isolation_capability_routing_and_4line_delivery_card(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_root = tasks.ROOT
            old_repos = tasks.REPOSITORIES
            try:
                root = Path(td)
                tasks.ROOT = root / "tasks"
                tasks.REPOSITORIES = ("org/code-repo",)
                (root / "brain" / "preferences").mkdir(parents=True)
                (root / "brain" / "preferences" / "group-meeting.md").write_text(
                    "# Group Meeting Style\n- Plain Chinese, black text only, no PR jargon.\n",
                    encoding="utf-8",
                )
                db = tasks.connect()
                # Enqueue one mac-desktop PPT task and one linux-text group meeting draft
                t_ppt = ops_inbox.enqueue_routine_task(
                    db,
                    "制作课程答辩 PPT 幻灯片",
                    "生成 8 页原生矢量 pptx 并用 LibreOffice 核验排版",
                    delivery_target="local",
                )
                t_rep = ops_inbox.enqueue_routine_task(
                    db,
                    "起草本周组会汇报 Notion 草稿",
                    "整理本周实测表格与大白话短板结论",
                    delivery_target="notion",
                )
                # Engineering claim MUST NEVER pick up routine tasks
                self.assertIsNone(tasks.claim(db, kind=None))
                self.assertIsNone(tasks.claim(db, kind="develop"))

                # Linux text node claims ONLY the group-meeting task (skips mac-desktop PPT task)
                seen_ctx: dict = {}

                def fake_exec(task, domain_ctx):
                    seen_ctx.update(domain_ctx)
                    return {
                        "content_md": "# 本周进展\n表格与结论清晰。",
                        "summary": "已按组会风格生成本周汇报草稿",
                        "verification": "已核对全黑字无工程黑话",
                        "deliverable_ref": "Notion://group-meeting-draft",
                        "caveats": "待补充周五最新消融表",
                    }

                res = routine_worker.run_routine_once(db, root, node_capabilities=["linux-text"], executor=fake_exec)
                self.assertEqual(res["status"], "done")
                self.assertEqual(res["task_id"], t_rep)
                self.assertIn("Plain Chinese", seen_ctx.get("preference_md", ""))
                self.assertIn("1. **做了什么**", res["delivery_card"])
                self.assertIn("3. **成品直达**：Notion://group-meeting-draft", res["delivery_card"])
                # PPT task remains ready waiting for a mac-desktop worker
                self.assertEqual(db.execute("SELECT state FROM tasks WHERE id=?", (t_ppt,)).fetchone()["state"], "ready")
                # Portfolio card written (<10 lines, text-only)
                port_files = list((root / "brain" / "portfolio").glob("*.md"))
                self.assertEqual(len(port_files), 1)
                self.assertLessEqual(len(port_files[0].read_text(encoding="utf-8").splitlines()), 9)
                db.close()
            finally:
                tasks.ROOT = old_root
                tasks.REPOSITORIES = old_repos

    def test_feishu_ops_chat_multiturn_attachments_owner_auth_and_redline_batch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            old_root = tasks.ROOT
            old_repos = tasks.REPOSITORIES
            try:
                root = Path(td)
                tasks.ROOT = root / "tasks"
                tasks.REPOSITORIES = ("org/eng-repo",)
                (root / "state").mkdir(parents=True)
                (root / "state" / "ops-state.json").write_text(json.dumps({"queue_counts": {"ready": 1}}), encoding="utf-8")
                db = tasks.connect()
                fcfg = {
                    "enabled": True,
                    "owner_open_ids": ["ou_owner_1"],
                    "max_history_turns": 12,
                    "max_attachment_mb": 5,
                    "attachments_dir": "inbox/attachments",
                }

                # 1. Unauthorized sender is rejected
                unauth = feishu_ops_chat.handle_inbound_event(
                    db,
                    root,
                    {
                        "sender": {"sender_id": {"open_id": "ou_stranger"}},
                        "message": {"message_id": "m0", "chat_id": "c1", "message_type": "text", "content": '{"text":"hi"}'},
                    },
                    cfg=fcfg,
                )
                self.assertEqual(unauth["status"], "rejected_unauthorized")

                # 1b. Flat lark-cli event schema (`sender_id` string + `sender_type`) & bot echo guard
                bot_self = feishu_ops_chat.parse_feishu_message_event({
                    "type": "im.message.receive_v1",
                    "sender_id": "ou_owner_1",
                    "sender_type": "bot",
                    "message_id": "om_bot_1",
                    "chat_id": "oc_chat_1",
                    "message_type": "text",
                    "content": "echo",
                })
                self.assertIsNone(bot_self)
                flat_parsed = feishu_ops_chat.parse_feishu_message_event({
                    "type": "im.message.receive_v1",
                    "sender_id": "ou_owner_1",
                    "sender_type": "user",
                    "message_id": "om_flat_1",
                    "chat_id": "oc_chat_1",
                    "message_type": "text",
                    "content": "你好，看看中台状态",
                })
                self.assertIsNotNone(flat_parsed)
                self.assertEqual(flat_parsed["sender_open_id"], "ou_owner_1")
                self.assertEqual(flat_parsed["text"], "你好，看看中台状态")

                # 1c. Reply helper invokes real `im +messages-reply` (not deprecated `im message reply`)
                sent_cmds = []

                def fake_runner(cmd, **kwargs):
                    sent_cmds.append(cmd)
                    class _R:
                        returncode = 0
                        stdout = "{}"
                        stderr = ""
                    return _R()

                ok_reply = feishu_ops_chat._send_feishu_reply("om_flat_1", "oc_chat_1", "已收到", fcfg, runner=fake_runner)
                self.assertTrue(ok_reply)
                self.assertEqual(sent_cmds[0][1:3], ["im", "+messages-reply"])
                self.assertIn("--text", sent_cmds[0])

                # 2. Owner sends a file with traversal characters -> safely stored inside inbox/attachments/
                def fake_download(msg_id, fkey, kind, dest_path: Path):
                    dest_path.write_text("# Lecture Notes\nKey topic: Fourier transform.\n", encoding="utf-8")

                att_res = feishu_ops_chat.handle_inbound_event(
                    db,
                    root,
                    {
                        "sender": {"sender_id": {"open_id": "ou_owner_1"}},
                        "message": {
                            "message_id": "m1",
                            "chat_id": "c1",
                            "message_type": "file",
                            "content": json.dumps({"file_key": "fk_1", "file_name": "../../evil/dsp_notes.md"}),
                        },
                    },
                    download_fn=fake_download,
                    cfg=fcfg,
                )
                self.assertEqual(att_res["status"], "attachment_saved")
                self.assertEqual(att_res["attachment"]["name"], "dsp_notes.md")
                self.assertIn("Fourier transform", att_res["attachment"]["preview"])

                # 3. Follow-up conversational turn uses session memory + attachment to enqueue routine & capture preference
                captured_turns: list[dict] = []

                def fake_llm(user_text, session, ops_state, batch_card):
                    captured_turns.extend(session.get("turns") or [])
                    return {
                        "reply": "好的，已按刚上传的 dsp_notes.md 建好复习整理任务，并记下你的偏好。",
                        "actions": [
                            {
                                "action": "enqueue_routine",
                                "title": "整理 DSP 复习资料",
                                "goal": "基于 dsp_notes.md 整理直觉版讲义",
                                "domain": "exam-study",
                                "use_recent_attachments": True,
                            },
                            {
                                "action": "capture_preference",
                                "domain": "exam-study",
                                "feedback": "先讲直觉再推公式，易混点加对比表",
                            },
                            {"action": "shell_exec", "cmd": "rm -rf /"},  # must be rejected
                        ],
                    }

                turn2 = feishu_ops_chat.handle_inbound_event(
                    db,
                    root,
                    {
                        "sender": {"sender_id": {"open_id": "ou_owner_1"}},
                        "message": {
                            "message_id": "m2",
                            "chat_id": "c1",
                            "message_type": "text",
                            "content": json.dumps({"text": "按刚才发的文件帮我整理复习资料，以后先讲直觉再推公式"}),
                        },
                    },
                    llm_fn=fake_llm,
                    cfg=fcfg,
                )
                self.assertEqual(turn2["status"], "replied")
                self.assertTrue(len(captured_turns) >= 2)
                self.assertTrue(any(e["action"] == "enqueue_routine" for e in turn2["executed"]))
                self.assertTrue(any(e["action"] == "capture_preference" for e in turn2["executed"]))
                self.assertTrue(any(s["reason"] == "disallowed_action" for s in turn2["skipped"]))
                rt_row = db.execute("SELECT spec FROM tasks WHERE kind='routine'").fetchone()
                rt_spec = json.loads(rt_row["spec"])
                self.assertEqual(rt_spec["attachments"][0]["name"], "dsp_notes.md")

                # 4. Bulk reply in Feishu respects redline exemption
                (root / "state" / "latest_batch_card.json").write_text(
                    json.dumps({
                        "items": [
                            {"num": 1, "item_id": "a", "state_digest": "d1", "is_redline": False, "recommended": "A"},
                            {"num": 2, "item_id": "b", "state_digest": "d2", "is_redline": True, "recommended": "A"},
                        ]
                    }),
                    encoding="utf-8",
                )
                bulk = feishu_ops_chat.handle_inbound_event(
                    db,
                    root,
                    {
                        "sender": {"sender_id": {"open_id": "ou_owner_1"}},
                        "message": {"message_id": "m3", "chat_id": "c1", "message_type": "text", "content": '{"text":"全按推荐"}'},
                    },
                    cfg=fcfg,
                )
                self.assertEqual(bulk["status"], "batch_replied")
                self.assertIn("[红线]", bulk["reply"])
                db.close()
            finally:
                tasks.ROOT = old_root
                tasks.REPOSITORIES = old_repos

    def test_brain_sync_gitignore_and_memory_funnel_weekly_distill(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            brain_sync.ensure_vault_gitignore(root)
            gi = (root / ".gitignore").read_text(encoding="utf-8")
            self.assertIn("brain/index.md", gi)
            self.assertIn("*.pptx", gi)
            self.assertIn("inbox/attachments/", gi)

            # Single-file candidate capture + weekly neat-freak batch + archive
            c1 = memory_funnel.capture_correction_candidate(root, "academic-ppt", "封面用白底藏青渐变，不要圆角卡片", host_tag="mac")
            self.assertTrue(Path(c1["path"]).is_file())
            batch = memory_funnel.build_neat_distill_batch(root, min_candidates=1)
            self.assertTrue(batch["ready"])
            self.assertEqual(batch["count"], 1)
            self.assertIn("neat-freak", batch["prompt"])
            moved = memory_funnel.archive_processed_candidates(root, [batch["candidates"][0]["file"]])
            self.assertEqual(moved, 1)
            self.assertEqual(memory_funnel.collect_pending_candidates(root), [])

            # sync_vault runs pull -> rebuild index -> add/commit/push cleanly via mocked git runner
            (root / ".git").mkdir()
            calls: list[list[str]] = []

            def fake_git(argv, cwd):
                calls.append(list(argv))
                if argv[:2] == ["status", "--porcelain"]:
                    return subprocess.CompletedProcess(argv, 0, stdout="?? brain/portfolio/a.md\n", stderr="")
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

            res = brain_sync.sync_vault(root, runner=fake_git)
            self.assertTrue(res["ok"])
            self.assertTrue(res["pulled"])
            self.assertTrue(res["pushed"])
            self.assertTrue(any(c[:2] == ["pull", "--rebase"] for c in calls))
            # Allowlist staging must pass explicit paths (never `git add -A`)
            self.assertFalse(any(c[:2] == ["add", "-A"] for c in calls))
            self.assertTrue(any(c[:2] == ["add", "--"] and "brain/portfolio/a.md" in c for c in calls))

    def test_pr40_codex_review_security_and_contract_regression_guards(self) -> None:
        import scheduler_worker

        with tempfile.TemporaryDirectory() as td:
            old_root = tasks.ROOT
            old_repos = tasks.REPOSITORIES
            try:
                root = Path(td)
                tasks.ROOT = root / "tasks"
                tasks.REPOSITORIES = ("org/eng-repo",)
                db = tasks.connect()

                # Guard 1: Feishu owner allowlist MUST fail-closed when owner_open_ids is empty
                fail_closed = feishu_ops_chat.handle_inbound_event(
                    db,
                    root,
                    {
                        "sender": {"sender_id": {"open_id": "ou_anyone"}},
                        "message": {"message_id": "m_fc", "chat_id": "c_fc", "message_type": "text", "content": '{"text":"hi"}'},
                    },
                    cfg={"enabled": True, "owner_open_ids": []},
                )
                self.assertEqual(fail_closed["status"], "rejected_unauthorized")

                # Guard 2: `[routine]` TODO in todos.md routes strictly to kind='routine', NEVER kind='develop'
                todos = root / "todos.md"
                ops_inbox.append_todo(root, "整理周五组会汇报草稿", routine=True, details="表格在前", backlog_file=todos)
                sched_cfg = {
                    "enabled": True,
                    "provider": "deterministic",
                    "auto_enqueue_repos": ["org/eng-repo"],
                    "proposal_only_repos": [],
                    "target_queue_depth": 2,
                    "max_spawn_per_cycle": 2,
                    "max_daily_tasks": 10,
                    "cooldown_seconds": 300,
                }
                with patch.object(hub_config, "get_all_repos", return_value=["org/eng-repo"]), \
                     patch.object(hub_config, "get_default_repo", return_value="org/eng-repo"), \
                     patch.object(hub_config, "scheduler_config", return_value=sched_cfg):
                    sres = scheduler_worker.run_scheduler_cycle(db, root, backlog_files=[todos], deterministic=True)
                self.assertEqual(sres["enqueued"], [])
                self.assertEqual(len(sres["enqueued_routine"]), 1)
                rt_kind = db.execute("SELECT kind FROM tasks WHERE id=?", (sres["enqueued_routine"][0],)).fetchone()["kind"]
                self.assertEqual(rt_kind, "routine")
                self.assertIn("<!-- scheduled:", todos.read_text(encoding="utf-8"))

                # Guard 6: routine.enabled=false blocks run_routine_once
                with patch.object(hub_config, "routine_config", return_value={"enabled": False, "node_capabilities": ["linux-text"]}):
                    dis_rt = routine_worker.run_routine_once(db, root)
                self.assertEqual(dis_rt["status"], "disabled")

                # Guard 7: attachment declared_size > max_attachment_mb rejected BEFORE download_fn runs
                called = []

                def should_not_download(*args):
                    called.append(args)

                oversized = feishu_ops_chat.handle_inbound_event(
                    db,
                    root,
                    {
                        "sender": {"sender_id": {"open_id": "ou_ok"}},
                        "message": {
                            "message_id": "m_big",
                            "chat_id": "c_big",
                            "message_type": "file",
                            "content": json.dumps({"file_key": "fk_big", "file_name": "huge.pdf", "file_size": 50 * 1024 * 1024}),
                        },
                    },
                    download_fn=should_not_download,
                    cfg={"enabled": True, "owner_open_ids": ["ou_ok"], "max_attachment_mb": 5, "attachments_dir": "inbox/attachments"},
                )
                self.assertEqual(oversized["status"], "attachment_error")
                self.assertEqual(called, [])

                # Low-risk Guard: duplicate message_id is ignored idempotently
                fcfg_ok = {"enabled": True, "owner_open_ids": ["ou_ok"], "max_history_turns": 10}
                ev_dup = {
                    "sender": {"sender_id": {"open_id": "ou_ok"}},
                    "message": {"message_id": "m_dup_1", "chat_id": "c_dup", "message_type": "text", "content": '{"text":"hello"}'},
                }
                first = feishu_ops_chat.handle_inbound_event(db, root, ev_dup, llm_fn=lambda *a: {"reply": "ok", "actions": []}, cfg=fcfg_ok)
                second = feishu_ops_chat.handle_inbound_event(db, root, ev_dup, llm_fn=lambda *a: {"reply": "ok", "actions": []}, cfg=fcfg_ok)
                self.assertEqual(first["status"], "replied")
                self.assertEqual(second["status"], "duplicate_ignored")
                db.close()
            finally:
                tasks.ROOT = old_root
                tasks.REPOSITORIES = old_repos

        # Guard 3, 4, 5: brain_sync allowlist staging rejects arbitrary files, respects enabled=false, surfaces commit failure
        with tempfile.TemporaryDirectory() as td:
            vdir = Path(td)
            (vdir / ".git").mkdir()
            (vdir / "brain" / "portfolio").mkdir(parents=True)
            (vdir / "brain" / "portfolio" / "note.md").write_text("# Clean\n", encoding="utf-8")
            (vdir / "secret.env").write_text("TOKEN=123\n", encoding="utf-8")
            self.assertFalse(brain_sync.is_allowed_sync_relpath("secret.env"))
            self.assertFalse(brain_sync.is_allowed_sync_relpath("brain/index.md"))
            self.assertTrue(brain_sync.is_allowed_sync_relpath("brain/portfolio/note.md"))

            def failing_commit_git(argv, cwd):
                if argv[:2] == ["status", "--porcelain"]:
                    return subprocess.CompletedProcess(argv, 0, stdout="?? secret.env\n?? brain/portfolio/note.md\n", stderr="")
                if argv[:1] == ["commit"]:
                    return subprocess.CompletedProcess(argv, 1, stdout="", stderr="author identity unknown")
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

            res_fail = brain_sync.sync_vault(vdir, runner=failing_commit_git)
            self.assertFalse(res_fail["ok"])
            self.assertTrue(any("git_commit_failed" in w for w in res_fail["warnings"]))

            with patch.object(hub_config, "brain_sync_config", return_value={"enabled": False, "repo_dir": str(vdir)}):
                rc = brain_sync.main(["--json"])
            self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
