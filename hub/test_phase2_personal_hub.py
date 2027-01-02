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

                res = routine_worker.run_routine_once(
                    db, root, node_capabilities=["linux-text"], executor=fake_exec,
                    verifier=lambda t, p, md, sp: {
                        "verdict": "APPROVE", "approved": True, "blocking_issues": [], "suggestions": [],
                        "evidence_summary": "离线单测桩校验通过",
                    },
                )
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

    def test_routine_independent_verification_formats_and_auto_repair_loop(self) -> None:
        import zipfile
        import routine_verifier

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Mechanical PPTX check catches blank slide & text overflow; clean PPTX passes
            bad_pptx = root / "bad.pptx"
            with zipfile.ZipFile(bad_pptx, "w") as zf:
                zf.writestr("ppt/slides/slide1.xml", "<p:sld xmlns:p='p' xmlns:a='a'><a:p><a:t>" + ("字" * 800) + "</a:t></a:p></p:sld>")
                zf.writestr("ppt/slides/slide2.xml", "<p:sld xmlns:p='p' xmlns:a='a'></p:sld>")
            m_pptx = routine_verifier.run_mechanical_checks(bad_pptx)
            self.assertFalse(m_pptx["ok"])
            self.assertTrue(any("溢出" in x for x in m_pptx["blocking_issues"]))
            self.assertTrue(any("空白页" in x for x in m_pptx["blocking_issues"]))

            # 2. Mechanical DOCX check catches raw markdown tokens (`**bold**`, `###`)
            bad_docx = root / "bad.docx"
            with zipfile.ZipFile(bad_docx, "w") as zf:
                zf.writestr("word/document.xml", "<w:document xmlns:w='w'><w:body><w:p><w:t>### 未渲染标题 **加粗**</w:t></w:p></w:body></w:document>")
            m_docx = routine_verifier.run_mechanical_checks(bad_docx)
            self.assertFalse(m_docx["ok"])
            self.assertTrue(any("Markdown" in x for x in m_docx["blocking_issues"]))

            # 3. Mechanical HTML check catches missing local asset, path traversal, and unclosed script tag
            bad_html = root / "page.html"
            bad_html.write_text("<html><body><img src='missing.png'><img src='../../etc/hosts'><script>console.log(1)</body></html>", encoding="utf-8")
            m_html = routine_verifier.run_mechanical_checks(bad_html)
            self.assertFalse(m_html["ok"])
            self.assertTrue(any("missing.png" in x for x in m_html["blocking_issues"]))
            self.assertTrue(any("越出交付目录" in x for x in m_html["blocking_issues"]))
            self.assertTrue(any("<script>" in x for x in m_html["blocking_issues"]))

            # 4. Visual VLM check rejects layout overflow, string issues, empty-issue REJECT, and non-JSON fail-safe
            img_p = root / "slide1.png"
            img_p.write_bytes(b"\x89PNG\r\n\x1a\n" + (b"\x00" * 100))
            v_rej = routine_verifier.run_visual_vlm_check(
                [img_p],
                vlm_fn=lambda b64, mime: (json.dumps({"verdict": "REJECT", "issues": ["右下角表格文字溢出边框"]}), "vlm-audit"),
            )
            self.assertEqual(v_rej["status"], "issues")
            self.assertTrue(any("溢出边框" in x for x in v_rej["issues"]))

            v_empty_rej = routine_verifier.run_visual_vlm_check(
                [img_p],
                vlm_fn=lambda b64, mime: (json.dumps({"verdict": "REJECT", "issues": []}), "vlm-audit"),
            )
            self.assertEqual(v_empty_rej["status"], "issues")
            self.assertEqual(len(v_empty_rej["issues"]), 1)

            v_str_rej = routine_verifier.run_visual_vlm_check(
                [img_p],
                vlm_fn=lambda b64, mime: (json.dumps({"verdict": "REJECT", "issues": "右下角溢出"}), "vlm-audit"),
            )
            self.assertEqual(v_str_rej["issues"], ["视觉第1页：右下角溢出"])

            v_plain = routine_verifier.run_visual_vlm_check(
                [img_p],
                vlm_fn=lambda b64, mime: ("第1页文字重叠", "vlm-audit"),
            )
            self.assertEqual(v_plain["status"], "skipped_unavailable")

            # 5. End-to-end routine_worker auto-repair loop: round 1 has TODO placeholder -> REJECT -> round 2 fixes -> APPROVE
            old_root = tasks.ROOT
            old_repos = tasks.REPOSITORIES
            try:
                tasks.ROOT = root / "tasks"
                tasks.REPOSITORIES = ("org/code-repo",)
                db = tasks.connect()
                tid = ops_inbox.enqueue_routine_task(
                    db,
                    "撰写实验阶段汇报稿",
                    "包含关键指标与结论，不可留占位符",
                    delivery_target="local",
                )
                seen_feedback: list[list[str]] = []

                def two_round_exec(task, domain_ctx):
                    fb = list(domain_ctx.get("repair_feedback") or [])
                    seen_feedback.append(fb)
                    if not fb:
                        return {"content_md": "# 汇报草稿\n\n这里还有 TODO 待补充。", "summary": "初稿"}
                    return {"content_md": "# 汇报定稿\n\n已完成全部实测数据核对与结论整理，可直接提交。", "summary": "已修复占位符并定稿"}

                res = routine_worker.run_routine_once(
                    db,
                    root,
                    node_capabilities=["linux-text"],
                    executor=two_round_exec,
                    verifier=lambda t, p, md, sp: routine_verifier.verify_deliverable(
                        t, p, content_md=md, spec=sp, render_visual=False,
                        reviewer=lambda *a: {"verdict": "APPROVE", "blocking_issues": [], "suggestions": [], "engine": "test-critic"},
                    ),
                )
                self.assertEqual(res["status"], "done")
                self.assertEqual(res["task_id"], tid)
                self.assertEqual(len(seen_feedback), 2)
                self.assertTrue(any("TODO" in x for x in seen_feedback[1]))
                self.assertIn("独立验收通过（第 2 轮）", res["delivery_card"])
                self.assertEqual(res["result"]["verification"]["rounds"], 2)

                # 6. Exhausted repair rounds stays fail-closed `blocked` (never silently delivers broken work)
                tid2 = ops_inbox.enqueue_routine_task(db, "坏稿拦截测试", "禁止占位符", delivery_target="local")
                res_bad = routine_worker.run_routine_once(
                    db,
                    root,
                    node_capabilities=["linux-text"],
                    executor=lambda t, ctx: {"content_md": "# 永远未完成\n\nTBD", "summary": "草稿"},
                    verifier=lambda t, p, md, sp: routine_verifier.verify_deliverable(
                        t, p, content_md=md, spec=sp, render_visual=False,
                        reviewer=lambda *a: {"verdict": "APPROVE", "blocking_issues": [], "suggestions": [], "engine": "test-critic"},
                    ),
                )
                self.assertEqual(res_bad["status"], "blocked")
                self.assertEqual(res_bad["task_id"], tid2)
                self.assertIn("TBD", res_bad["error"])
                db.close()
            finally:
                tasks.ROOT = old_root
                tasks.REPOSITORIES = old_repos

    def test_codex_failover_process_group_timeout_preflight_and_breaker(self) -> None:
        import os
        import codex_failover
        sys.path.insert(0, str(ROOT / "collab"))
        import remote_ask

        # 1. Error classification accurately tags credits, auth, network, and timeout
        c_cred = codex_failover.classify_codex_failure("ERROR: Your workspace is out of credits. Add credits to continue.", returncode=1)
        self.assertEqual(c_cred["category"], "quota_or_credits")
        self.assertTrue(c_cred["is_quota"])

        c_auth = codex_failover.classify_codex_failure("Failed to refresh token: Please log out and sign in again.", returncode=1)
        self.assertEqual(c_auth["category"], "auth")
        self.assertFalse(c_auth["is_quota"])

        c_to = codex_failover.classify_codex_failure("", timed_out=True)
        self.assertEqual(c_to["category"], "timeout")

        # 2. Fast-fail provider env_key preflight catches missing key before spawning CLI
        with patch.object(hub_config, "get_codex_provider", return_value={"name": "sublane", "env_key": "SUBLANE_API_KEY"}):
            ok_miss, msg_miss = codex_failover.check_codex_provider_env({})
            self.assertFalse(ok_miss)
            self.assertIn("SUBLANE_API_KEY", msg_miss)
            ok_has, _ = codex_failover.check_codex_provider_env({"SUBLANE_API_KEY": "k_val"})
            self.assertTrue(ok_has)

        # 3. Process-group safe runner kills sleeping command cleanly on timeout without hanging
        r_to = codex_failover.run_subprocess_safe([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.4)
        self.assertTrue(r_to["timed_out"])
        self.assertLess(r_to["elapsed"], 5.0)

        # 4. Circuit-breaker records failure on primary slot and fails over cleanly to backup reviewer
        recorded: list[tuple[str, bool, bool]] = []

        def fake_record(slot_id, ok, *, reason="", is_quota=False):
            recorded.append((slot_id, ok, is_quota))
            return True

        fo = codex_failover.review_with_failover(
            lambda: (None, c_cred),
            primary_slot="linux:codex",
            fallback_reviewers=[("linux:dsh", lambda: {"findings": [], "suggestions": ["clean via fallback"]})],
            record_fn=fake_record,
        )
        self.assertTrue(fo["ok"])
        self.assertTrue(fo["failover"])
        self.assertEqual(fo["slot"], "linux:dsh")
        self.assertEqual(recorded, [("linux:codex", False, True), ("linux:dsh", True, False)])

        # 4b. Primary raising OSError (e.g. missing codex binary) still trips breaker and fails over cleanly
        recorded.clear()

        def boom_primary():
            raise FileNotFoundError("codex not found")

        fo_exc = codex_failover.review_with_failover(
            boom_primary,
            primary_slot="linux:codex",
            fallback_reviewers=[("linux:dsh", lambda: {"findings": [], "suggestions": []})],
            record_fn=fake_record,
        )
        self.assertTrue(fo_exc["ok"])
        self.assertEqual(fo_exc["slot"], "linux:dsh")
        self.assertEqual(recorded, [("linux:codex", False, False), ("linux:dsh", True, False)])

        # 5. remote_ask build_codex_cmd includes --ephemeral and fast-fails missing custom env_key
        with tempfile.TemporaryDirectory() as td:
            cmd = remote_ask.build_codex_cmd({"mode": "review", "model": "gpt-6.3-astra", "effort": "low"}, "/bin/codex", Path(td) / "o.md")
            self.assertIn("--ephemeral", cmd)
            with patch.object(remote_ask, "resolve_cli", return_value="/bin/codex"), \
                 patch.object(remote_ask, "_codex_provider_env_key", return_value=("sublane", "MISSING_TEST_KEY_XYZ")):
                env_backup = os.environ.pop("MISSING_TEST_KEY_XYZ", None)
                try:
                    out = remote_ask.run_codex({"mode": "review", "cwd": td, "prompt": "hi"})
                finally:
                    if env_backup is not None:
                        os.environ["MISSING_TEST_KEY_XYZ"] = env_backup
            self.assertFalse(out["ok"])
            self.assertEqual(out.get("error_category"), "auth")
            self.assertIn("MISSING_TEST_KEY_XYZ", out["error"])

    def test_step_graph_checkpoint_localized_retry_and_invalidation(self) -> None:
        import routine_verifier
        import step_graph

        # 1. Cycle detection rejects invalid DAG fast
        with self.assertRaises(ValueError):
            step_graph.validate_graph([
                {"id": "a", "depends_on": ["b"]},
                {"id": "b", "depends_on": ["a"]},
            ])

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ckpt_dir = root / "checkpoints"
            work_dir = root / "work"
            work_dir.mkdir()
            steps = [
                {"id": "collect", "name": "采集", "depends_on": [], "outputs": ["data.txt"]},
                {"id": "train", "name": "训练", "depends_on": ["collect"], "outputs": ["ckpt.bin"]},
                {"id": "side_doc", "name": "并行文档", "depends_on": ["collect"], "outputs": ["doc.md"]},
                {"id": "eval", "name": "评测", "depends_on": ["train"], "outputs": ["eval.json"]},
            ]

            executed: list[str] = []
            fail_train_once = {"flag": True}

            def runner(step, upstream):
                sid = step["id"]
                executed.append(sid)
                if sid == "train" and fail_train_once["flag"]:
                    fail_train_once["flag"] = False
                    raise RuntimeError("cuda oom transient")
                for rel in step.get("outputs") or []:
                    (work_dir / rel).write_text(f"{sid}-ok", encoding="utf-8")
                return {"summary": f"{sid} done", "data": {"from": sid, "up": sorted(upstream.keys())}}

            # Run 1: collect + side_doc succeed; train fails; eval blocked_upstream
            r1 = step_graph.run_step_graph("exp-42", steps, runner, checkpoint_dir=ckpt_dir, work_dir=work_dir, max_parallel=2)
            self.assertFalse(r1["ok"])
            self.assertIn("collect", r1["completed"])
            self.assertIn("side_doc", r1["completed"])
            self.assertIn("train", r1["failed"])
            self.assertEqual(r1["blocked_upstream"], ["eval"])

            # Run 2 (localized retry): collect & side_doc MUST be skipped from checkpoint; ONLY train + eval run!
            executed.clear()
            r2 = step_graph.run_step_graph("exp-42", steps, runner, checkpoint_dir=ckpt_dir, work_dir=work_dir, max_parallel=2)
            self.assertTrue(r2["ok"])
            self.assertEqual(sorted(r2["skipped_cached"]), ["collect", "side_doc"])
            self.assertEqual(executed, ["train", "eval"])

            # Run 3 (invalidate_from="train" as str + Path object in data): cascades ONLY to train + eval
            executed.clear()
            r3 = step_graph.run_step_graph(
                "exp-42", steps,
                lambda st, up: {**runner(st, up), "data": {"artifact": work_dir / "ckpt.bin"}},
                checkpoint_dir=ckpt_dir, work_dir=work_dir,
                invalidate_from="train", max_parallel=2,
            )
            self.assertTrue(r3["ok"])
            self.assertEqual(sorted(r3["skipped_cached"]), ["collect", "side_doc"])
            self.assertEqual(executed, ["train", "eval"])

            # Tampering with cached output file invalidates only that step on next run
            (work_dir / "doc.md").write_text("tampered-content", encoding="utf-8")
            executed.clear()
            r4 = step_graph.run_step_graph("exp-42", steps, runner, checkpoint_dir=ckpt_dir, work_dir=work_dir, max_parallel=2)
            self.assertTrue(r4["ok"])
            self.assertEqual(executed, ["side_doc"])

            # 4. Integrated with routine_worker: first attempt fails at step `render`, retry skips `research` & `draft`
            old_root = tasks.ROOT
            old_repos = tasks.REPOSITORIES
            try:
                tasks.ROOT = root / "tasks"
                tasks.REPOSITORIES = ("org/code-repo",)
                db = tasks.connect()
                tid = ops_inbox.enqueue_routine_task(db, "分步制作课程报告", "按四步流水线产出", delivery_target="local")
                db.execute(
                    "UPDATE tasks SET spec=? WHERE id=?",
                    (json.dumps({"domain": "course", "capability": "linux-text", "pipeline": "routine_deliverable"}), tid),
                )
                db.commit()

                step_calls: list[str] = []
                render_fail = {"once": True}

                def pipe_runner(step, up):
                    step_calls.append(step["id"])
                    if step["id"] == "render" and render_fail["once"]:
                        render_fail["once"] = False
                        raise RuntimeError("soffice glitch")
                    return {"summary": f"{step['id']} ok", "data": step["id"]}

                out_a = routine_worker.run_routine_once(db, root, node_capabilities=["linux-text"], step_runner=pipe_runner)
                self.assertEqual(out_a["status"], "blocked")
                self.assertEqual(step_calls, ["research", "draft", "render"])

                # Re-open task and retry -> skips research & draft automatically!
                db.execute("UPDATE tasks SET state='ready' WHERE id=?", (tid,))
                db.commit()
                step_calls.clear()
                out_b = routine_worker.run_routine_once(
                    db, root, node_capabilities=["linux-text"],
                    step_runner=pipe_runner,
                    executor=lambda t, ctx: {"content_md": "# 课程报告定稿\n\n所有步骤已核验通过。", "summary": "四步流水线完成"},
                    verifier=lambda t, p, md, sp: routine_verifier.verify_deliverable(
                        t, p, content_md=md, spec=sp, render_visual=False,
                        reviewer=lambda *a: {"verdict": "APPROVE", "blocking_issues": [], "suggestions": [], "engine": "critic"},
                    ),
                )
                self.assertEqual(out_b["status"], "done")
                self.assertEqual(step_calls, ["render", "verify"])
                self.assertEqual(sorted(out_b["result"]["step_graph"]["skipped_cached"]), ["draft", "research"])
                db.close()
            finally:
                tasks.ROOT = old_root
                tasks.REPOSITORIES = old_repos

    def test_remote_mac_desktop_routine_consumer_roundtrip_and_feishu_delivery(self) -> None:
        import subprocess
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as td:
            hub_root = Path(td) / "hub"
            mac_root = Path(td) / "mac"
            deliv_dir = Path(td) / "SyncBox" / "deliverables"
            old_root = tasks.ROOT
            old_repos = tasks.REPOSITORIES
            tasks.ROOT = hub_root / "tasks"
            tasks.REPOSITORIES = ("org/demo",)
            try:
                db = tasks.connect()
                tid = ops_inbox.enqueue_routine_task(
                    db,
                    "制作组会 6 页学术 PPT 大纲",
                    "根据最新实验进展整理 6 页蓝海军风 PPT 大纲",
                    domain="academic-ppt",
                    delivery_target="feishu",
                )
                row = db.execute("SELECT spec FROM tasks WHERE id=?", (tid,)).fetchone()
                self.assertEqual(json.loads(row["spec"])["capability"], "mac-desktop")

                sent_feishu: list[str] = []

                def fake_feishu(cmd, **kwargs):
                    sent_feishu.append(str(kwargs.get("input") or ""))
                    return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

                # Bridge SSH calls in-process to hub_claim_routine_task & hub_finish_routine_task
                def fake_ssh(cmd, **kwargs):
                    remote_cmd = cmd[-1]
                    if "--hub-claim-json" in remote_cmd:
                        claimed = routine_worker.hub_claim_routine_task(db, node_capabilities=["mac-desktop"], force=True)
                        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(claimed, ensure_ascii=False), stderr="")
                    if "--hub-finish-json" in remote_cmd:
                        payload = json.loads(kwargs.get("input") or "{}")
                        with patch.object(hub_config, "feishu_chat_config", return_value={"enabled": True, "owner_open_ids": ["ou_1"], "lark_bin": "lark-cli"}):
                            fin = routine_worker.hub_finish_routine_task(db, hub_root, payload, runner=fake_feishu)
                        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(fin, ensure_ascii=False), stderr="")
                    return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="unknown")

                # 1. Remote consumer claims mac-desktop task, runs locally, finishes on hub, pushes 4-line Feishu card
                out = routine_worker.run_remote_routine_once(
                    "demo-hub",
                    mac_root,
                    node_capabilities=["mac-desktop"],
                    deliverables_dir=deliv_dir,
                    executor=lambda t, ctx: {"content_md": "# 组会 PPT 6 页大纲\n\n- 第 1 页：核心结论", "summary": "已完成 6 页 PPT 大纲"},
                    verifier=lambda t, p, md, sp: {"verdict": "APPROVE", "approved": True, "blocking_issues": [], "evidence_summary": "版面与脱敏通过"},
                    ssh_runner=fake_ssh,
                    force=True,
                )
                self.assertEqual(out["status"], "done")
                self.assertEqual(out["task_id"], tid)
                self.assertTrue((deliv_dir / f"{tid}.md").is_file())
                self.assertEqual(db.execute("SELECT state FROM tasks WHERE id=?", (tid,)).fetchone()["state"], "done")
                self.assertTrue(out["feishu_push"]["sent"])
                self.assertEqual(len(sent_feishu), 1)
                self.assertIn("SyncBox/deliverables/", sent_feishu[0])
                self.assertFalse((hub_root / "state" / "last_feishu_digest_hash.txt").exists())

                # 2. Second poll sees idle (0 executor calls)
                called_idle = []
                out_idle = routine_worker.run_remote_routine_once(
                    "demo-hub", mac_root, node_capabilities=["mac-desktop"],
                    executor=lambda *a: called_idle.append(1), ssh_runner=fake_ssh, force=True,
                )
                self.assertEqual(out_idle["status"], "idle")
                self.assertEqual(called_idle, [])

                # 3. Local executor crash MUST finish task as blocked on hub (never orphaned in running!)
                tid2 = ops_inbox.enqueue_routine_task(db, "渲染汇报 PPTX 视觉检查", "整理并渲染 PPT", domain="academic-ppt")
                out_err = routine_worker.run_remote_routine_once(
                    "demo-hub", mac_root, node_capabilities=["mac-desktop"],
                    deliverables_dir=deliv_dir,
                    executor=lambda *a: (_ for _ in ()).throw(RuntimeError("local font missing")),
                    ssh_runner=fake_ssh,
                    force=True,
                )
                self.assertEqual(out_err["status"], "blocked")
                self.assertEqual(db.execute("SELECT state FROM tasks WHERE id=?", (tid2,)).fetchone()["state"], "blocked")

                # 4. Security & contract guards:
                #    (a) leading-dash remote_hub rejected (prevents SSH option injection)
                bad_hub = routine_worker.run_remote_routine_once("-oProxyCommand=evil", mac_root, ssh_runner=fake_ssh)
                self.assertEqual(bad_hub["status"], "invalid_remote_hub")

                #    (b) remote_bin shell metacharacters are safely quoted and SSH timeout returns structured error
                seen_cmds: list[list[str]] = []

                def timeout_ssh(cmd, **kwargs):
                    seen_cmds.append(list(cmd))
                    raise subprocess.TimeoutExpired(cmd=cmd, timeout=30)

                r_to = routine_worker.run_remote_routine_once(
                    "demo-hub", mac_root, remote_bin="/tmp/a;rm -rf /", ssh_runner=timeout_ssh,
                )
                self.assertEqual(r_to["status"], "remote_claim_error")
                self.assertEqual(r_to["error"], "TimeoutExpired")
                self.assertIn("--", seen_cmds[0])
                self.assertIn("'/tmp/a;rm -rf /'", seen_cmds[0][-1])

                #    (c) hub_finish_routine_task rejects non-routine develop task AND rejects replay on already-done task
                tasks.add(db, {"id": "dev-other-1", "repo": "org/demo", "kind": "develop", "title": "t", "goal": "g", "acceptance": "a"})
                tasks.claim(db, kind="develop")
                with self.assertRaises(ValueError):
                    routine_worker.hub_finish_routine_task(db, hub_root, {"task_id": "dev-other-1", "state": "done", "result": {}})
                port_before = len(list((hub_root / "brain" / "portfolio").glob("*.md")))
                with self.assertRaises(ValueError):
                    routine_worker.hub_finish_routine_task(db, hub_root, {"task_id": tid, "state": "done", "result": {}})
                self.assertEqual(len(list((hub_root / "brain" / "portfolio").glob("*.md"))), port_before)
                db.close()
            finally:
                tasks.ROOT = old_root
                tasks.REPOSITORIES = old_repos

    def test_skill_registry_on_demand_sync_and_living_evolution(self) -> None:
        import skill_registry

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pub_dir = root / "public_skills"
            priv_dir = root / "brain" / "skills"
            target_client = root / "client_agy_skills"

            # Seed public skills (one on-demand, one auto) + private override + third-party client skill
            (pub_dir / "unslop").mkdir(parents=True)
            (pub_dir / "unslop" / "SKILL.md").write_text(
                "---\nname: unslop\ndescription: Strip AI tells\ndisable-model-invocation: true\n---\n\n# Unslop\n1. No fluff.\n",
                encoding="utf-8",
            )
            (pub_dir / "reframe").mkdir(parents=True)
            (pub_dir / "reframe" / "SKILL.md").write_text(
                "---\nname: reframe\ndescription: Turn vague ideas into exact terms\ndisable-model-invocation: true\n---\n\n# Reframe\nGive 6-10 terms.\n",
                encoding="utf-8",
            )
            (priv_dir / "academic-ppt").mkdir(parents=True)
            (priv_dir / "academic-ppt" / "SKILL.md").write_text(
                "---\nname: academic-ppt\ndescription: Chinese academic PPT blue-navy flat deck\n---\n\n# Academic PPT\nUse flat vectors.\n",
                encoding="utf-8",
            )
            (target_client / "unrelated-plugin").mkdir(parents=True)
            (target_client / "unrelated-plugin" / "SKILL.md").write_text("# Keep me\n", encoding="utf-8")

            # 1. Manifest generation & private override discovery
            man = skill_registry.rebuild_skill_manifest(root, public_dir=pub_dir, private_dir=priv_dir)
            self.assertEqual(man["count"], 3)
            self.assertTrue((root / "state" / "skills-manifest.json").is_file())

            # 2. On-demand selection: idle `reframe` NOT loaded unless explicitly invoked with `/reframe`
            sel_idle = skill_registry.select_skills_for_task(
                "做一个蓝海军风学术答辩 PPT", domain="academic-ppt", public_dir=pub_dir, private_dir=priv_dir, limit=2
            )
            names_idle = [s["name"] for s in sel_idle]
            self.assertIn("academic-ppt", names_idle)
            self.assertNotIn("reframe", names_idle)

            sel_explicit = skill_registry.select_skills_for_task(
                "请用/reframe，帮我梳理这个模糊想法", domain="general", public_dir=pub_dir, private_dir=priv_dir, limit=2
            )
            self.assertEqual([s["name"] for s in sel_explicit], ["reframe"])

            # 2b. BOM + multiline frontmatter + redaction on description/tags + hidden dirs/symlinks blocked in sync
            fake_skill_bearer = "top_secret_" + "88"
            fake_skill_sk = "sk-" + "1234567890123456"
            (priv_dir / "secret-desc").mkdir(parents=True)
            (priv_dir / "secret-desc" / "SKILL.md").write_text(
                f"\ufeff---\nname: secret-desc\ndescription: >\n  Test with Authorization: Bearer {fake_skill_bearer}\ntags:\n  - api_key={fake_skill_sk}\n  - clean-tag\n---\n\n# Body\n",
                encoding="utf-8",
            )
            (priv_dir / "secret-desc" / ".hidden").mkdir()
            (priv_dir / "secret-desc" / ".hidden" / "leak.py").write_text("SECRET=1\n", encoding="utf-8")
            man_sec = skill_registry.rebuild_skill_manifest(root, public_dir=pub_dir, private_dir=priv_dir)
            man_raw = (root / "state" / "skills-manifest.json").read_text(encoding="utf-8")
            self.assertNotIn(fake_skill_bearer, man_raw)
            self.assertNotIn(fake_skill_sk, man_raw)
            self.assertGreaterEqual(man_sec["count"], 4)

            # 3. Multi-client sync mirrors merged skills, preserves third-party skills, and skips hidden dirs
            syn = skill_registry.sync_skills_to_targets([target_client], public_dir=pub_dir, private_dir=priv_dir)
            self.assertEqual(syn["total_skills"], 4)
            self.assertTrue((target_client / "academic-ppt" / "SKILL.md").is_file())
            self.assertTrue((target_client / "reframe" / "SKILL.md").is_file())
            self.assertTrue((target_client / "unrelated-plugin" / "SKILL.md").is_file())
            self.assertFalse((target_client / "secret-desc" / ".hidden" / "leak.py").exists())

            # 4. Living evolution: capture taste upgrade (sanitizes domain + feedback) -> proposal -> apply
            fake_sig_tok = "secret_skill_" + "99"
            sig = skill_registry.capture_skill_signal(
                root / "brain",
                "academic-ppt",
                f"以后 PPT 封面不要副标题，密钥 Authorization: Bearer {fake_sig_tok}",
                signal_type="taste_upgrade",
                domain="academic-ppt` Bearer bad_tok\nINJECT",
            )
            self.assertTrue(sig["ok"])
            sig_body = Path(sig["path"]).read_text(encoding="utf-8")
            self.assertNotIn(fake_sig_tok, sig_body)
            self.assertNotIn("bad_tok", sig_body)
            self.assertNotIn("INJECT", sig_body)

            batch = skill_registry.build_skill_evolution_batch(root)
            self.assertTrue(batch["ready"])
            self.assertEqual(batch["signal_count"], 1)

            # memory_funnel.run_weekly_neat_freak_funnel picks up skill signals even with 0 memory inbox-candidates
            prop = memory_funnel.run_weekly_neat_freak_funnel(
                root, executor=lambda p: '{"updates":[{"skill":"academic-ppt","action":"update"}]}'
            )
            self.assertEqual(prop["status"], "proposed")
            self.assertEqual(prop["skill_signals"], 1)

            # Apply owner-confirmed update into private brain/skills + sync to client + archive signal
            applied = skill_registry.apply_skill_evolution(
                root / "brain",
                "academic-ppt",
                "---\nname: academic-ppt\ndescription: Chinese academic PPT v2\n---\n\n# Academic PPT\n- Cover has no subtitle.\n",
                summary="remove cover subtitle per taste upgrade",
                archive_signals=[sig["file"]],
                sync_targets=[target_client],
                public_dir=pub_dir,
            )
            self.assertTrue(applied["ok"])
            self.assertEqual(applied["archived_signals"], [sig["file"]])
            self.assertIn("Cover has no subtitle", (target_client / "academic-ppt" / "SKILL.md").read_text(encoding="utf-8"))
            self.assertTrue((root / "brain" / "skill-evolution" / "changelog.md").is_file())
            self.assertEqual(skill_registry.collect_skill_signals(root / "brain"), [])

            # 5. Bloat & AGENTS.md ablation audit + brain_sync allowlist for skills & evolution
            (priv_dir / "huge-skill").mkdir(parents=True)
            (priv_dir / "huge-skill" / "SKILL.md").write_text("# Huge\n" + ("- line\n" * 240), encoding="utf-8")
            bloat = skill_registry.audit_skill_bloat(public_dir=pub_dir, private_dir=priv_dir, max_lines=220)
            self.assertFalse(bloat["ok"])
            self.assertEqual([o["name"] for o in bloat["oversized"]], ["huge-skill"])

            fake_repo = root / "demo_repo"
            (fake_repo / "scripts").mkdir(parents=True)
            (fake_repo / "scripts" / "check.py").write_text("print('ok')\n", encoding="utf-8")
            (fake_repo / "AGENTS.md").write_text("# Rules\n- 不提交密码和密钥\n" + ("- rule\n" * 130), encoding="utf-8")
            ab = skill_registry.audit_agents_md_ablation(fake_repo, max_lines=120)
            self.assertFalse(ab["ok"])
            self.assertGreaterEqual(len(ab["candidates"]), 2)

            self.assertTrue(brain_sync.is_allowed_sync_relpath("brain/skills/academic-ppt/SKILL.md"))
            self.assertTrue(brain_sync.is_allowed_sync_relpath("skills/academic-ppt/helper.py"))
            self.assertTrue(brain_sync.is_allowed_sync_relpath("skill-evolution/changelog.md"))
            self.assertFalse(brain_sync.is_allowed_sync_relpath("brain/skills-manifest.json"))
            self.assertFalse(brain_sync.is_allowed_sync_relpath("skills/foo/.env.json"))
            self.assertFalse(brain_sync.is_allowed_sync_relpath("brain/skills/../../outside.py"))

            # 6. Verify 4 curated public skills exist and pass frontmatter parse cleanly
            pub_cat = skill_registry.discover_skills(public_dir=ROOT / "skills", private_dir=root / "empty_priv")
            for req_name in ("reframe", "in-your-own-words", "unslop", "verify-feature-map"):
                self.assertIn(req_name, pub_cat)
                self.assertTrue(pub_cat[req_name]["on_demand"])

    def test_browser_session_watch_loopback_guard_login_expiry_change_and_downloads(self) -> None:
        import os as _os
        import time as _time
        import browser_session_watch

        # 1. Strict loopback SSRF guard rejects non-loopback, userinfo, and query/path in cdp_url
        for bad_cdp in (
            "http://198.51.100.5:9223",
            "http://user:pass@127.0.0.1:9223",
            "http://127.0.0.1:9223/evil?x=1",
        ):
            with self.assertRaises(ValueError):
                browser_session_watch.check_cdp_health(bad_cdp)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dl_dir = root / "downloads"
            dl_dir.mkdir()
            (dl_dir / "paper_2027.pdf").write_bytes(b"%PDF-1.4\n" + (b"x" * 2048))
            (dl_dir / "partial.crdownload").write_bytes(b"tmp")
            # Secret spanning past 300-char boundary must be redacted BEFORE slicing; .json must NOT emit plaintext preview
            fake_dl_tok = "secret_boundary_tok_" + "999"
            (dl_dir / "notes.md").write_text(("a" * 290) + f" Authorization: Bearer {fake_dl_tok}\n", encoding="utf-8")
            (dl_dir / "creds.json").write_text('{"refresh_token": "rt_do_not_preview_123"}', encoding="utf-8")

            sites_p = root / "browser-sites.json"
            sites_p.write_text(
                "\ufeff" + json.dumps({
                    "cdp_url": "http://127.0.0.1:9223",
                    "downloads_dir": str(dl_dir),
                    "sites": [
                        {"id": "portal", "name": "教务平台", "url": "https://portal.example.edu/home", "mode": "login_check", "login_redirect_patterns": "/login"},
                        {"name": "中文作业板", "url": "https://course.example.edu/hw", "mode": "change_watch"},
                        {"name": "中文公告板", "url": "https://course.example.edu/news", "mode": "change_watch"},
                    ],
                }, ensure_ascii=False),
                encoding="utf-8",
            )

            class _FakeOpener:
                def open(self, url, timeout=5.0):
                    payload = {"Browser": "Chrome/158"} if url.endswith("/json/version") else [
                        {"type": "page", "title": "首页公告", "url": "https://course.example.edu/news"},
                        {"type": "page", "title": "作业列表", "url": "https://course.example.edu/hw"},
                        {"type": "page", "title": "请登录 - 统一认证", "url": "https://portal.example.edu/login"},
                    ]
                    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

                    class _R:
                        def read(self, n=-1):
                            return raw if n < 0 else raw[:n]

                        def __enter__(self):
                            return self

                        def __exit__(self, *a):
                            return False

                    return _R()

            # 2. Default probe_fn=None path: matches exact path-prefix tabs on same host & distinct Chinese site IDs
            r0 = browser_session_watch.run_browser_watch_cycle(
                root, sites_path=sites_p, downloads_dir=dl_dir, cdp_opener=_FakeOpener()
            )
            self.assertTrue(r0["ok"])
            self.assertTrue(any("教务平台" in a and "续登" in a for a in r0["attention"]))
            by_name = {s["name"]: s for s in r0["sites"]}
            self.assertNotEqual(by_name["中文作业板"]["id"], by_name["中文公告板"]["id"])
            self.assertEqual(by_name["中文作业板"]["status"], "baseline_recorded")
            self.assertEqual(by_name["中文公告板"]["status"], "baseline_recorded")

            # Verify pre-truncation redaction & no .json plaintext preview in portfolio cards
            port_blob = "\n".join(p.read_text(encoding="utf-8") for p in (root / "brain" / "portfolio").glob("*.md"))
            self.assertNotIn("secret_boundary_tok_999", port_blob)
            self.assertNotIn("rt_do_not_preview_123", port_blob)

            # 3. Change watch with probe_fn detects real delta while keeping unchanged sites quiet
            hw_text = {"v": "作业1：1月10日截止；新增作业2：1月15日截止"}

            def fake_probe(url, cfg):
                if "portal" in url:
                    return {"final_url": "https://portal.example.edu/home", "title": "教务平台", "text": "已登录"}
                if "/hw" in url:
                    return {"final_url": url, "title": "作业板", "text": hw_text["v"]}
                return {"final_url": url, "title": "首页公告", "text": "首页公告"}

            r2 = browser_session_watch.run_browser_watch_cycle(
                root, sites_path=sites_p, downloads_dir=dl_dir, probe_fn=fake_probe, cdp_opener=_FakeOpener()
            )
            self.assertEqual(r2["downloads_indexed"], [])
            self.assertTrue(any("中文作业板" in a and "新变化" in a for a in r2["attention"]))
            self.assertFalse(any("教务平台" in a for a in r2["attention"]))

            # 4. Corrupt browser-sites.json emits explicit attention warning (never silent pass)
            bad_sites = root / "bad-sites.json"
            bad_sites.write_text("{broken json", encoding="utf-8")
            r_bad = browser_session_watch.run_browser_watch_cycle(
                root, sites_path=bad_sites, downloads_dir=dl_dir, cdp_opener=_FakeOpener()
            )
            self.assertTrue(any("解析失败" in a for a in r_bad["attention"]))

            # 5. TTL pruning respects ctime/mtime protection & cleans aged files when now_ts advances
            now_future = _time.time() + 20 * 86400
            art_dir = root / "browser" / "artifacts"
            art_dir.mkdir(parents=True)
            old_shot = art_dir / "old.png"
            old_shot.write_bytes(b"\x89PNG\r\n\x1a\n")

            # With current now_ts, freshly downloaded file with old mtime is protected by ctime!
            _os.utime(dl_dir / "paper_2027.pdf", (_time.time() - 20 * 86400, _time.time() - 20 * 86400))
            r_prot = browser_session_watch.prune_old_downloads(dl_dir, retention_days=14, now_ts=_time.time())
            self.assertNotIn("paper_2027.pdf", r_prot["removed"])
            self.assertTrue((dl_dir / "paper_2027.pdf").exists())

            # Once truly aged (>14d past both mtime & ctime), both downloads and stale artifacts are pruned
            r3 = browser_session_watch.run_browser_watch_cycle(
                root, sites_path=sites_p, downloads_dir=dl_dir, probe_fn=fake_probe, cdp_opener=_FakeOpener(), now_ts=now_future
            )
            self.assertIn("paper_2027.pdf", r3["downloads_pruned"])
            self.assertFalse((dl_dir / "paper_2027.pdf").exists())
            self.assertEqual(r3["artifacts_pruned"], 1)
            self.assertFalse(old_shot.exists())

            # 6. Pass 2 size-cap eviction removes oldest >1h file while keeping <1h active files & ignoring symlinks
            cap_dir = root / "cap_dl"
            cap_dir.mkdir()
            old_big = cap_dir / "old_archive.zip"
            old_big.write_bytes(b"0" * (6 * 1024 * 1024))
            new_big = cap_dir / "new_archive.zip"
            new_big.write_bytes(b"1" * (6 * 1024 * 1024))
            outside = root / "outside.pdf"
            outside.write_bytes(b"%PDF-1.4\noutside")
            try:
                (cap_dir / "link.pdf").symlink_to(outside)
            except OSError:
                pass
            # Advance now_ts by 2 hours for old_big vs keep new_big fresh (simulate via future now_ts=ctime+7200 and touch new_big? No: patch lstat via mtime/ctime? Simply test with max_total_mb=10 & now_ts = now + 7200)
            p2 = browser_session_watch.prune_old_downloads(
                cap_dir, retention_days=30, max_total_mb=10, now_ts=_time.time() + 7200
            )
            self.assertEqual(len(p2["removed"]), 1)
            self.assertTrue(outside.exists())


if __name__ == "__main__":
    unittest.main()
