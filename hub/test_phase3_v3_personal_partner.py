#!/usr/bin/env python3
"""Regression tests for v3.0 Phase 2B & Phase 3 modules:
1. `hub/harvest_collector.py`: incremental AGY/Codex/Claude harvesting, web export zip/json dedup,
   14-day retention rotation, and zero-token high-friction anchor extraction.
2. `hub/self_profile.py`: private `brain/self/` scaffold, hard engineering isolation (never loaded
   by `worker.py`/`plan_worker.py`), 4-way Section 3.0 triage, and cadence-routed Mirror Coach.
3. `hub/mobile_intake.py`: fail-closed Bearer auth, rate/size limits, aggregate-only health_summary.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT / "hub", ROOT / "memory"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import harvest_collector  # noqa: E402
import mobile_intake  # noqa: E402
import self_profile  # noqa: E402


class TestPhase3PersonalPartnerV3(unittest.TestCase):
    def test_harvest_local_agents_web_exports_rotation_and_friction_anchors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hdir = root / "harvest"
            state_path = root / "state" / "harvest_state.json"

            # 1. Mock AGY & Codex transcripts (tool outputs must be stripped; secrets redacted)
            agy_dir = root / "agy" / "conv1"
            agy_dir.mkdir(parents=True)
            fake_tok = "ghp_" + ("a" * 24)
            (agy_dir / "transcript.jsonl").write_text(
                "\n".join([
                    json.dumps({"role": "user", "content": f"帮我改一下这个脚本，密钥 {fake_tok}"}),
                    json.dumps({"role": "tool_result", "content": "HUGE_TOOL_DUMP_SHOULD_BE_DROPPED"}),
                    json.dumps({"role": "assistant", "content": "好的，已经改好。"}),
                    json.dumps({"role": "user", "content": "不对，刚才又报错了，重写一下"}),
                ]) + "\n",
                encoding="utf-8",
            )
            codex_dir = root / "codex" / "sessions" / "2027" / "01" / "02"
            codex_dir.mkdir(parents=True)
            (codex_dir / "rollout-01.jsonl").write_text(
                json.dumps({"type": "user_message", "text": "Fix worker lock race"}) + "\n",
                encoding="utf-8",
            )

            res1 = harvest_collector.harvest_local_agents(
                hdir, state_path=state_path, agy_dir=root / "agy", codex_dir=root / "codex", host_tag="mac"
            )
            self.assertEqual(res1["total"], 2)
            # Second incremental run with no new files must harvest 0
            res2 = harvest_collector.harvest_local_agents(
                hdir, state_path=state_path, agy_dir=root / "agy", codex_dir=root / "codex", host_tag="mac"
            )
            self.assertEqual(res2["total"], 0)
            agy_out = next(hdir.glob("*-mac-agy.jsonl")).read_text(encoding="utf-8")
            self.assertNotIn("HUGE_TOOL_DUMP_SHOULD_BE_DROPPED", agy_out)
            self.assertNotIn(fake_tok, agy_out)
            self.assertIn("<redacted>", agy_out)

            # 2. Web export zip idempotent dedup
            exp_dir = root / "exports"
            exp_dir.mkdir()
            conv_json = json.dumps([
                {
                    "id": "web-conv-1",
                    "title": "Weekend travel ideas",
                    "messages": [
                        {"role": "user", "content": "周末想放松一下，推荐安静的城市短途"},
                        {"role": "assistant", "content": "可以考虑周边湖边步行路线。"},
                    ],
                }
            ])
            with zipfile.ZipFile(exp_dir / "chatgpt-export.zip", "w") as zf:
                zf.writestr("conversations.json", conv_json)
            w1 = harvest_collector.harvest_web_exports(exp_dir, hdir, state_path=state_path, host_tag="mac")
            w2 = harvest_collector.harvest_web_exports(exp_dir, hdir, state_path=state_path, host_tag="mac")
            self.assertEqual(w1["imported"], 1)
            self.assertEqual(w2["imported"], 0)
            self.assertEqual(w2["skipped_duplicates"], 1)

            # 3. High-friction anchor extraction catches the friction AGY session
            anchors = harvest_collector.extract_high_friction_anchors(hdir, max_items=4)
            self.assertEqual(len(anchors), 1)
            self.assertEqual(anchors[0]["source"], "agy")
            self.assertGreaterEqual(anchors[0]["friction_hits"], 1)

            # 4. 14-day rotation deletes stale files while keeping fresh ones
            old_file = hdir / "2026-12-01-mac-old.jsonl"
            old_file.write_text("{}\n", encoding="utf-8")
            now_ts = time.time()
            os.utime(old_file, (now_ts - 20 * 86400, now_ts - 20 * 86400))
            removed = harvest_collector.rotate_harvest(hdir, retention_days=14, now_ts=now_ts)
            self.assertIn("2026-12-01-mac-old.jsonl", removed)
            self.assertFalse(old_file.exists())

            # 5. Growing active JSONL session must upsert (not duplicate) & keep stable session_id
            agy_file = agy_dir / "transcript.jsonl"
            fake_bearer = "super_secret_" + "999"
            fake_sk = "sk-" + "test" + ("1" * 14)
            fake_webhook = "https://" + "hooks.slack.com" + "/services/T0/B0/XX"
            fake_home = "/" + "Users" + "/alice/private"
            with agy_file.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"role": "user", "content": f"还是不行，Authorization: Bearer {fake_bearer} api_key={fake_sk} {fake_webhook} {fake_home}"}) + "\n")
            future_ts = time.time() + 5
            os.utime(agy_file, (future_ts, future_ts))
            res3 = harvest_collector.harvest_local_agents(
                hdir, state_path=state_path, agy_dir=root / "agy", codex_dir=root / "codex", host_tag="mac"
            )
            self.assertEqual(res3["counts"]["agy"], 1)
            agy_out_path = next(hdir.glob("*-mac-agy.jsonl"))
            agy_lines = [ln for ln in agy_out_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(agy_lines), 1)  # Upserted cleanly, zero duplicate records!
            self.assertNotIn(fake_bearer, agy_lines[0])
            self.assertNotIn(fake_sk, agy_lines[0])
            self.assertNotIn("hooks.slack.com", agy_lines[0])
            self.assertNotIn(fake_home, agy_lines[0])
            anchors_after = harvest_collector.extract_high_friction_anchors(hdir, max_items=4)
            self.assertEqual(len(anchors_after), 1)

            # 6. POSIX private permissions (0700 dirs, 0600 files)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(hdir.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(agy_out_path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(state_path.stat().st_mode), 0o600)

            # 7. End-to-end CLI wiring: harvest_collector --run-triage --coach-cadence daily + self_profile triage/coach
            bdir = root / "brain"
            self_profile.ensure_self_scaffold(bdir)
            triage_res = self_profile.run_harvest_triage(hdir, bdir, state_path=root / "state" / "triage.json")
            self.assertGreaterEqual(triage_res["counts"]["self_or_preference_candidate"], 1)
            self.assertTrue(triage_res["written"])
            rc = harvest_collector.main([
                "--harvest-dir", str(hdir),
                "--state", str(state_path),
                "--brain-dir", str(bdir),
                "--run-triage",
                "--coach-cadence", "daily",
                "--json",
            ])
            self.assertEqual(rc, 0)
            # Regression guard: Windows cp1252 stdout must not raise UnicodeEncodeError
            import io
            from unittest.mock import patch
            cp1252_out = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
            with patch.object(sys, "stdout", cp1252_out):
                self.assertEqual(
                    harvest_collector.main([
                        "--harvest-dir", str(hdir),
                        "--state", str(state_path),
                        "--brain-dir", str(bdir),
                        "--coach-cadence", "daily",
                        "--json",
                    ]),
                    0,
                )
                self.assertEqual(self_profile.main(["--brain-dir", str(bdir), "coach", "--harvest-dir", str(hdir)]), 0)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE((bdir / "self").stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE((bdir / "self" / "identity.md").stat().st_mode), 0o600)

    def test_self_profile_hard_engineering_isolation_4way_triage_and_mirror_coach(self) -> None:
        # Static privacy guard: worker.py and plan_worker.py MUST NEVER import or read self_profile / brain/self
        for fname in ("worker.py", "plan_worker.py"):
            src = (ROOT / "hub" / fname).read_text(encoding="utf-8")
            self.assertNotIn("self_profile", src)
            self.assertNotIn("brain/self", src)

        with tempfile.TemporaryDirectory() as td:
            bdir = Path(td) / "brain"
            sc = self_profile.ensure_self_scaffold(bdir)
            self.assertEqual(len(sc["created"]), 3)
            # Re-running scaffold MUST NOT overwrite owner edits ("mirror sovereignty")
            id_path = bdir / "self" / "identity.md"
            id_path.write_text("# Identity\n- Direct, values real evidence, enjoys sci-fi games.\n", encoding="utf-8")
            sc2 = self_profile.ensure_self_scaffold(bdir)
            self.assertEqual(sc2["created"], [])
            self.assertIn("sci-fi games", id_path.read_text(encoding="utf-8"))

            # Engineering mode loads ZERO personal profile; Friend mode loads identity + now + timeline
            eng = self_profile.load_self_context(bdir, mode="engineering")
            self.assertEqual(eng["context_md"], "")
            self.assertEqual(eng["files_loaded"], [])
            fr = self_profile.load_self_context(bdir, mode="friend")
            self.assertIn("sci-fi games", fr["context_md"])
            self.assertGreaterEqual(len(fr["files_loaded"]), 2)

            # Path traversal & Windows-illegal session_id regression guard in run_harvest_triage
            mal_hdir = Path(td) / "mal_harvest"
            mal_hdir.mkdir()
            (mal_hdir / "2027-01-02-web.jsonl").write_text(
                "\n".join([
                    json.dumps({"session_id": "a/../../escape", "source": "web-export", "turns": [{"role": "user", "text": "记住我以后喜欢极简风"}]}),
                    json.dumps({"session_id": "urn:uuid:1234/5678", "source": "web-export", "turns": [{"role": "user", "text": "已完成课程报告终稿.docx"}]}),
                ]) + "\n",
                encoding="utf-8",
            )
            mal_res = self_profile.run_harvest_triage(mal_hdir, bdir)
            self.assertEqual(len(mal_res["written"]), 2)
            for rel in mal_res["written"]:
                self.assertNotIn("..", rel)
                self.assertNotIn(":", rel)
                self.assertTrue(rel.startswith("inbox-candidates/") or rel.startswith("portfolio/"))
                target_file = (bdir / rel).resolve()
                self.assertTrue(target_file.is_file())
                self.assertIn(target_file.parent, ((bdir / "inbox-candidates").resolve(), (bdir / "portfolio").resolve()))

            # 4-way Section 3.0 triage: traceback -> bug_fix (never memory), deliverable -> portfolio, pref -> candidate, trivia -> discard
            self.assertEqual(
                self_profile.triage_harvest_record({"turns": [{"role": "user", "text": 'Traceback (most recent call last): File "/tmp/hub/worker.py", line 10'}]})["route"],
                "bug_fix",
            )
            self.assertEqual(
                self_profile.triage_harvest_record({"turns": [{"role": "user", "text": "今天已完成组会汇报终稿并更新 Notion 组会页"}]})["route"],
                "portfolio",
            )
            self.assertEqual(
                self_profile.triage_harvest_record({"turns": [{"role": "user", "text": "记住我以后不喜欢太长的早报"}]})["route"],
                "self_or_preference_candidate",
            )
            self.assertEqual(
                self_profile.triage_harvest_record({"turns": [{"role": "user", "text": "Python datetime strftime format code"}]})["route"],
                "discard",
            )

            # Mirror Coach: 0 anchors -> skip with no platitudes; daily -> codex; weekly -> gemini
            empty_daily = self_profile.build_mirror_coach_brief(bdir, [], cadence="daily")
            self.assertTrue(empty_daily["skip"])
            self.assertEqual(empty_daily["output_md"], "今日无特别建议。")
            real_daily = self_profile.build_mirror_coach_brief(
                bdir, [{"session_id": "s1", "source": "agy", "user_turns": 7, "friction_hits": 2, "sample_prompts": ["不对重写"]}], cadence="daily"
            )
            self.assertFalse(real_daily["skip"])
            self.assertEqual(real_daily["recommended_model"], "codex")
            real_weekly = self_profile.build_mirror_coach_brief(
                bdir, [{"session_id": "s1", "source": "agy", "user_turns": 7, "friction_hits": 2, "sample_prompts": ["不对重写"]}], cadence="weekly"
            )
            self.assertEqual(real_weekly["recommended_model"], "gemini")

    def test_mobile_intake_fail_closed_auth_health_aggregate_and_rate_limit(self) -> None:
        self.assertFalse(mobile_intake.verify_bearer_token("Bearer anything", ""))
        self.assertFalse(mobile_intake.verify_bearer_token("Bearer wrong", "secret123"))
        self.assertTrue(mobile_intake.verify_bearer_token("Bearer secret123", "secret123"))

        with tempfile.TemporaryDirectory() as td:
            hdir = Path(td) / "harvest"
            # Health summary strips granular lists/dicts and keeps only aggregate whitelisted fields
            res_h = mobile_intake.ingest_mobile_payload(
                hdir,
                {
                    "kind": "health_summary",
                    "date": "2027-01-02",
                    "sleep_hours": 7.2,
                    "steps": 8400,
                    "raw_heart_rate_samples": [72, 74, 76],
                },
            )
            content = Path(res_h["path"]).read_text(encoding="utf-8")
            self.assertIn("sleep_hours: `7.2`", content)
            self.assertNotIn("raw_heart_rate_samples", content)
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(Path(res_h["path"]).stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE((hdir / "mobile").stat().st_mode), 0o700)

            # Mobile share payload must redact Bearer/webhook secrets too
            fake_mob_tok = "mob_secret_" + "888"
            fake_mob_hook = "https://" + "hooks.slack.com" + "/services/A/B/C"
            res_s = mobile_intake.ingest_mobile_payload(
                hdir,
                {"kind": "share", "source_app": "safari", "url": fake_mob_hook, "text": f"Authorization: Bearer {fake_mob_tok}"},
            )
            s_text = Path(res_s["path"]).read_text(encoding="utf-8")
            self.assertNotIn(fake_mob_tok, s_text)
            self.assertNotIn("hooks.slack.com", s_text)

            # Live local HTTP server smoke test: 401 unauthorized, 200 authorized, 429 rate-limited
            handler = mobile_intake.make_handler(hdir, "tok_test_999", max_body_bytes=4096, max_per_minute=2)
            srv = mobile_intake.HTTPServer(("127.0.0.1", 0), handler)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                url = f"http://127.0.0.1:{port}/v1/mobile/intake"
                body = json.dumps({"kind": "share", "source_app": "bilibili", "title": "好视频", "url": "https://example.invalid/v"}).encode("utf-8")
                with self.assertRaises(urllib.error.HTTPError) as ctx401:
                    urllib.request.urlopen(urllib.request.Request(url, data=body, method="POST"))
                self.assertEqual(ctx401.exception.code, 401)

                for _ in range(2):
                    req = urllib.request.Request(url, data=body, headers={"Authorization": "Bearer tok_test_999"}, method="POST")
                    with urllib.request.urlopen(req) as resp:
                        self.assertEqual(resp.status, 200)

                req3 = urllib.request.Request(url, data=body, headers={"Authorization": "Bearer tok_test_999"}, method="POST")
                with self.assertRaises(urllib.error.HTTPError) as ctx429:
                    urllib.request.urlopen(req3)
                self.assertEqual(ctx429.exception.code, 429)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_real_agy_codex_schemas_and_auto_refresh_with_ddl_pruning_and_git_sync(self) -> None:
        import subprocess
        import brain_sync
        import feishu_ops_chat
        import tasks

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agy_dir = root / "agy" / "conv-real" / ".system_generated" / "logs"
            codex_dir = root / "codex" / "2027" / "01" / "02"
            hdir = root / "harvest"
            bdir = root / "brain"
            state_path = root / "state.json"
            agy_dir.mkdir(parents=True, exist_ok=True)
            codex_dir.mkdir(parents=True, exist_ok=True)

            # Real AGY <USER_REQUEST> schema + real Codex user_message & preamble skip
            (agy_dir / "transcript.jsonl").write_text(
                json.dumps({
                    "event": "turn",
                    "prompt": "<USER_REQUEST>记住我以后汇报都用四段式，不要写废话<ADDITIONAL_METADATA>time</ADDITIONAL_METADATA></USER_REQUEST>",
                }, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            (codex_dir / "rollout-2027-01-02-real.jsonl").write_text(
                "\n".join([
                    json.dumps({"payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "# AGENTS.md instructions huge preamble"}]}}, ensure_ascii=False),
                    json.dumps({"payload": {"type": "user_message", "message": "我打算研二出去实习，关注具身底座方向"}}, ensure_ascii=False),
                    json.dumps({"payload": {"type": "user_message", "message": "最近想周末补觉顺便玩玩游戏"}}, ensure_ascii=False),
                ]) + "\n",
                encoding="utf-8",
            )

            hres = harvest_collector.harvest_local_agents(
                hdir, state_path=state_path, agy_dir=root / "agy", codex_dir=root / "codex", host_tag="mac"
            )
            self.assertEqual(hres["counts"]["agy"], 1)
            self.assertEqual(hres["counts"]["codex"], 1)
            codex_raw = (hdir / sorted(p.name for p in hdir.glob("*-codex.jsonl"))[0]).read_text(encoding="utf-8")
            self.assertNotIn("AGENTS.md instructions", codex_raw)
            self.assertIn("实习", codex_raw)

            # Seed now.md with 1 expired exam DDL + 1 future target
            self_profile.ensure_self_scaffold(bdir)
            (bdir / "self" / "now.md").write_text(
                "# Now\n"
                "- **近期 DDL**：2027-01-04 闭卷考试冲刺收尾\n"
                "- **科研目标**：目标 2027-01-31 达成 Gate G3\n",
                encoding="utf-8",
            )
            id_before = (bdir / "self" / "identity.md").read_text(encoding="utf-8")

            # Run triage -> auto_refresh on 2027-01-05 (1 day after expired exam DDL)
            tri = self_profile.run_harvest_triage(hdir, bdir, state_path=root / "tri.json")
            self.assertGreaterEqual(tri["counts"]["self_or_preference_candidate"], 2)

            ref = self_profile.auto_refresh_self_files(bdir, today_str="2027-01-05")
            self.assertTrue(ref["ok"])
            self.assertEqual(ref["pruned_count"], 1)
            self.assertGreaterEqual(ref["applied_count"], 2)
            # Processed candidates moved to archive/candidates (idempotent on second run)
            self.assertEqual(list((bdir / "inbox-candidates").glob("*.md")), [])
            self.assertGreaterEqual(len(list((bdir / "archive" / "candidates").glob("*.md"))), 2)
            ref2 = self_profile.auto_refresh_self_files(bdir, today_str="2027-01-05")
            self.assertEqual(ref2["applied_count"], 0)
            self.assertEqual(ref2["pruned_count"], 0)

            now_txt = (bdir / "self" / "now.md").read_text(encoding="utf-8")
            self.assertNotIn("2027-01-04 闭卷考试", now_txt)
            self.assertIn("2027-01-31", now_txt)
            self.assertIn("玩玩游戏", now_txt)
            tl_txt = (bdir / "self" / "timeline" / "2027-Q1.md").read_text(encoding="utf-8")
            self.assertIn("2027-01-04 闭卷考试", tl_txt)
            self.assertIn("实习", (bdir / "self" / "career.md").read_text(encoding="utf-8"))
            self.assertIn("四段式", (bdir / "preferences" / "communication-and-craft.md").read_text(encoding="utf-8"))
            # Core identity.md MUST NOT be silently mutated by auto_refresh
            self.assertEqual((bdir / "self" / "identity.md").read_text(encoding="utf-8"), id_before)

            # Bug tracebacks MUST be rejected from update_self_note (Section 3.0 iron rule)
            rej = self_profile.update_self_note(bdir, 'Traceback (most recent call last): File "/tmp/hub/worker.py", line 5')
            self.assertFalse(rej["updated"])

            # Live Feishu update_self_note action updates brain/self immediately (and never mutates identity.md)
            old_tasks_root = tasks.ROOT
            tasks.ROOT = root / "tasks"
            try:
                db = tasks.connect()
                ev = {
                    "sender": {"sender_id": {"open_id": "ou_owner_1"}},
                    "message": {"message_id": "m_live_1", "chat_id": "c_live", "message_type": "text", "content": json.dumps({"text": "服务器 5090 换新配额了"})},
                }
                res_chat = feishu_ops_chat.handle_inbound_event(
                    db,
                    root,
                    ev,
                    cfg={"owner_open_ids": ["ou_owner_1"]},
                    llm_fn=lambda *a, **kw: {
                        "reply": "已记住。",
                        "actions": [{"action": "update_self_note", "target": "identity", "text": "服务器 5090 换新配额了"}],
                    },
                )
                db.close()
            finally:
                tasks.ROOT = old_tasks_root
            self.assertEqual(res_chat["status"], "replied")
            self.assertIn("5090 换新配额", (bdir / "self" / "resources.md").read_text(encoding="utf-8"))
            self.assertEqual((bdir / "self" / "identity.md").read_text(encoding="utf-8"), id_before)

            # brain_sync with `-uall` must stage brand-new nested folders (`self/`, `preferences/`, `archive/`)
            bare = root / "bare.git"
            subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
            subprocess.run(["git", "init", "-b", "main", str(bdir)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(bdir), "config", "user.name", "Test"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(bdir), "config", "user.email", "test@example.invalid"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(bdir), "remote", "add", "origin", str(bare)], check=True, capture_output=True)
            sync_res = brain_sync.sync_vault(bdir, remote="origin", branch="main", push=True)
            self.assertTrue(sync_res["ok"], sync_res)
            self.assertTrue(sync_res["committed"], sync_res)
            self.assertTrue(sync_res["pushed"], sync_res)
            ls_tree = subprocess.run(["git", "--git-dir", str(bare), "ls-tree", "-r", "--name-only", "main"], capture_output=True, text=True, check=True).stdout
            self.assertIn(".gitignore", ls_tree)
            self.assertIn("self/now.md", ls_tree)
            self.assertIn("self/resources.md", ls_tree)
            self.assertNotIn("index.md", ls_tree)

    def test_pr42_independent_review_regression_guards(self) -> None:
        import subprocess
        import brain_sync
        import feishu_ops_chat

        # 1. brain_sync: .gitignore allowlisted; UU conflict aborts staging/commit; nested <vault>/brain resolves parent .git
        self.assertTrue(brain_sync.is_allowed_sync_relpath(".gitignore"))
        with tempfile.TemporaryDirectory() as td:
            vdir = Path(td) / "vault"
            bdir = vdir / "brain"
            (bdir / "self").mkdir(parents=True)
            (bdir / "self" / "now.md").write_text("# Now\n- clean\n", encoding="utf-8")
            (vdir / ".git").mkdir()

            calls: list[list[str]] = []

            def conflict_git(argv, cwd):
                calls.append(list(argv))
                if argv[:2] == ["status", "--porcelain"]:
                    return subprocess.CompletedProcess(argv, 0, stdout="UU brain/self/now.md\n", stderr="")
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

            res_conf = brain_sync.sync_vault(bdir, runner=conflict_git)
            self.assertFalse(res_conf["ok"])
            self.assertFalse(res_conf["committed"])
            self.assertTrue(any("git_conflict_detected" in w for w in res_conf["warnings"]))
            self.assertEqual(Path(res_conf["vault_dir"]).resolve(), vdir.resolve())
            self.assertFalse(any(c[:1] in (["add"], ["commit"], ["push"]) for c in calls))

        # 2. harvest_collector: Windows path redaction in AGY <USER_REQUEST>, Claude tool_result skip, AGY parts support
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            agy_tx = root / "agy" / "c1" / ".system_generated" / "logs" / "transcript.jsonl"
            claude_tx = root / "claude" / "proj" / "s1.jsonl"
            agy_tx.parent.mkdir(parents=True)
            claude_tx.parent.mkdir(parents=True)
            agy_tx.write_text(
                "\n".join([
                    json.dumps({"role": "user", "content": "LONG_PREAMBLE " * 40 + "<USER_REQUEST>检查 C:\\Users\\alice\\secret.txt 文件</USER_REQUEST>"}, ensure_ascii=False),
                    json.dumps({"role": "user", "parts": [{"text": "用 parts 格式发来的一句话"}]}, ensure_ascii=False),
                ]) + "\n",
                encoding="utf-8",
            )
            claude_tx.write_text(
                "\n".join([
                    json.dumps({"role": "user", "content": [{"type": "tool_result", "content": "报错 traceback noisy tool output"}]}),
                    json.dumps({"role": "user", "content": [{"type": "text", "text": "正常提问内容"}]}),
                ]) + "\n",
                encoding="utf-8",
            )
            hres = harvest_collector.harvest_local_agents(
                root / "harvest", state_path=root / "st.json", agy_dir=root / "agy", claude_dir=root / "claude", host_tag="win"
            )
            self.assertEqual(hres["counts"]["agy"], 1)
            self.assertEqual(hres["counts"]["claude"], 1)
            agy_out = (root / "harvest" / sorted(p.name for p in (root / "harvest").glob("*-agy.jsonl"))[0]).read_text(encoding="utf-8")
            self.assertNotIn("alice", agy_out)
            self.assertIn("用 parts 格式发来的一句话", agy_out)
            cl_out = (root / "harvest" / sorted(p.name for p in (root / "harvest").glob("*-claude.jsonl"))[0]).read_text(encoding="utf-8")
            self.assertNotIn("noisy tool output", cl_out)
            self.assertIn("正常提问内容", cl_out)

        # 3. self_profile: fail-closed mode allowlist + preserve owner sections below `## 自动更新动态` + Chinese no-space date
        with tempfile.TemporaryDirectory() as td:
            bdir = Path(td) / "brain"
            self_profile.ensure_self_scaffold(bdir)
            self.assertEqual(self_profile.load_self_context(bdir, mode="dev")["context_md"], "")
            self.assertEqual(self_profile.load_self_context(bdir, mode="unknown")["context_md"], "")
            now_p = bdir / "self" / "now.md"
            now_p.write_text(
                "# Now\n"
                "- 2027-01-04闭卷考试冲刺\n"
                "- 已完成阶段 B，下一步继续推进阶段 C\n\n"
                "## 自动更新动态\n"
                "- `2027-01-02` 旧动态\n\n"
                "## 我的手动备忘\n"
                "千万不要删掉这段手动备忘。\n",
                encoding="utf-8",
            )
            self_profile.update_self_note(bdir, "周末想打游戏放松", target="now", today_str="2027-01-05")
            pr = self_profile.prune_expired_now_items(bdir, today_str="2027-01-05")
            self.assertEqual(len(pr["archived"]), 1)
            after = now_p.read_text(encoding="utf-8")
            self.assertIn("## 我的手动备忘", after)
            self.assertIn("千万不要删掉这段手动备忘。", after)
            self.assertIn("已完成阶段 B，下一步继续推进阶段 C", after)
            self.assertNotIn("2027-01-04闭卷考试冲刺", after)

        # 4. feishu_ops_chat sys_prompt advertises update_self_note
        fsrc = (ROOT / "hub" / "feishu_ops_chat.py").read_text(encoding="utf-8")
        self.assertIn('"action": "update_self_note"', fsrc)

    def test_mobile_health_full_and_mobile_triage_into_private_brain(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hdir = root / "harvest"
            bdir = root / "brain"

            # 1. Full Apple Health payload accepted, sanitized, and persisted with 0600 perms
            res_full = mobile_intake.ingest_mobile_payload(
                hdir,
                {
                    "kind": "health_full",
                    "source_app": "ios-health",
                    "date": "2027-01-02",
                    "sleep": "7.4h",
                    "steps": 9200,
                    "heart_rate": "68 bpm",
                    "resting_heart_rate": "57 bpm",
                    "hrv": "64 ms",
                    "blood_oxygen": "99%",
                    "respiratory_rate": "14 /min",
                    "active_energy": "480 kcal",
                    "exercise_minutes": "42 min",
                    "workouts": "Running 5km",
                    "api_key": "kv_secret_123456",
                    "password": "pw_secret_abcdef",
                    "notes": "Bearer secret_health_tok_999",
                },
            )
            self.assertTrue(res_full["ok"])
            self.assertEqual(res_full["kind"], "health_full")
            txt = Path(res_full["path"]).read_text(encoding="utf-8")
            self.assertIn("hrv: 64 ms", txt)
            self.assertIn("blood_oxygen: 99%", txt)
            self.assertIn("workouts: Running 5km", txt)
            self.assertNotIn("secret_health_tok_999", txt)
            self.assertNotIn("kv_secret_123456", txt)
            self.assertNotIn("pw_secret_abcdef", txt)

            # 2. Two same-day share drops + health_summary MUST NOT collide or clobber health_full
            mobile_intake.ingest_mobile_payload(
                hdir,
                {"kind": "share", "source_app": "ios-share", "title": "好文章1", "text": "周末想试一下新的端侧推理框架"},
            )
            mobile_intake.ingest_mobile_payload(
                hdir,
                {"kind": "share", "source_app": "ios-share", "title": "好文章2", "text": "晚上想买一本新的哲学书"},
            )
            mobile_intake.ingest_mobile_payload(
                hdir,
                {"kind": "health_summary", "date": "2027-01-02", "sleep_hours": 7.0, "steps": 8000},
            )
            tri = self_profile.run_harvest_triage(hdir, bdir, state_path=root / "tri_state.json")
            self.assertEqual(tri["counts"]["self_or_preference_candidate"], 4)
            health_file = bdir / "self" / "health" / "2027-01-02.md"
            self.assertTrue(health_file.is_file())
            self.assertIn("blood_oxygen: 99%", health_file.read_text(encoding="utf-8"))

            # Idempotent re-triage does not duplicate
            tri2 = self_profile.run_harvest_triage(hdir, bdir, state_path=root / "tri_state.json")
            self.assertEqual(tri2["written"], [])

            ref = self_profile.auto_refresh_self_files(bdir, today_str="2027-01-02")
            self.assertTrue(ref["ok"])
            self.assertGreaterEqual(ref["applied_count"], 3)
            now_txt = (bdir / "self" / "now.md").read_text(encoding="utf-8")
            self.assertIn("健康数据同步(2027-01-02)", now_txt)
            self.assertIn("端侧推理框架", now_txt)
            self.assertIn("哲学书", now_txt)

            # 3. ios-daily-sync preserves leading minus sign (-1°C), writes single overwrite snapshot, and adds 1 concise line to now.md
            mobile_intake.ingest_mobile_payload(
                hdir,
                {
                    "kind": "share",
                    "source_app": "ios-daily-sync",
                    "title": "每日全量生活与状态同步",
                    "text": "[天气]\n-1°C，大部晴朗无云\n[日历]\n考试\n[提醒]\n复习\n[Apple Music]\nThe Last Waltz\n",
                },
            )
            tri3 = self_profile.run_harvest_triage(hdir, bdir, state_path=root / "tri_state.json")
            self.assertEqual(tri3["counts"]["self_or_preference_candidate"], 1)
            daily_snap = bdir / "self" / "ios-daily-latest.md"
            self.assertTrue(daily_snap.is_file())
            self.assertIn("-1°C，大部晴朗无云", daily_snap.read_text(encoding="utf-8"))
            self.assertIn("The Last Waltz", daily_snap.read_text(encoding="utf-8"))
            self_profile.auto_refresh_self_files(bdir, today_str="2027-01-02")
            now_after = (bdir / "self" / "now.md").read_text(encoding="utf-8")
            self.assertIn("天气 -1°C，大部晴朗无云", now_after)
            self.assertIn("音乐 The Last Waltz", now_after)

    def test_health_full_direct_archive_mirror_coach_execution_and_weekly_funnel_in_digest(self) -> None:
        import memory_funnel
        import scheduler_worker

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hdir = root / "harvest"
            bdir = root / "brain"
            sdir = root / "state"
            self_profile.ensure_self_scaffold(bdir)
            now_p = bdir / "self" / "now.md"
            now_p.write_text("# Now\n\n- 手动保留主线内容\n", encoding="utf-8")

            # 1. Direct brain_dir archiving on kind=health_full + idempotent now.md 1-line summary
            res_hf = mobile_intake.ingest_mobile_payload(
                hdir,
                {
                    "kind": "health_full",
                    "source_app": "ios-health",
                    "date": "2027-01-02",
                    "metrics": {
                        "sleep_hours": 7.4,
                        "steps": 9200,
                        "resting_heart_rate": 58,
                        "hrv_ms": 62,
                        "spo2": "99%",
                    },
                },
                brain_dir=bdir,
            )
            self.assertEqual(res_hf.get("health_archive"), "self/health/2027-01-02.md")
            self.assertTrue(res_hf.get("now_summary_updated"))
            hf_path = bdir / "self" / "health" / "2027-01-02.md"
            self.assertTrue(hf_path.is_file())
            self.assertIn("hrv_ms: 62", hf_path.read_text(encoding="utf-8"))
            now_txt = now_p.read_text(encoding="utf-8")
            self.assertIn("手动保留主线内容", now_txt)
            self.assertIn("睡眠 7.4", now_txt)
            self.assertIn("步数 9200", now_txt)
            # Re-posting updated health_full replaces the marker block in place (never duplicates)
            mobile_intake.ingest_mobile_payload(
                hdir,
                {"kind": "health_full", "date": "2027-01-02", "sleep_hours": 8.0, "steps": 10500},
                brain_dir=bdir,
            )
            now_txt2 = now_p.read_text(encoding="utf-8")
            self.assertEqual(now_txt2.count(self_profile.HEALTH_SUMMARY_START), 1)
            self.assertIn("睡眠 8.0", now_txt2)
            self.assertIn("手动保留主线内容", now_txt2)

            # 2. Mirror Coach execution: 0 anchors -> skip LLM; real anchor -> daily codex / weekly gemini
            called_models: list[str] = []

            def fake_exec(model: str, prompt: str) -> str:
                called_models.append(model)
                return f"[{model}] 锚点建议：把边界条件写在第一句，避免多轮返工。"

            c_empty = self_profile.run_mirror_coach(bdir, hdir, sdir, cadence="daily", executor=fake_exec)
            self.assertTrue(c_empty["skipped_llm"])
            self.assertEqual(called_models, [])
            self.assertEqual(c_empty["output_md"], "今日无特别建议。")

            # Add one real friction record in harvest
            (hdir / "2027-01-02-mac-agy.jsonl").write_text(
                json.dumps({
                    "session_id": "s-fric-1",
                    "source": "agy",
                    "user_turns": 6,
                    "friction_hits": 2,
                    "turns": [{"role": "user", "text": "不对，又返工了，下次先确认边界"}],
                }) + "\n",
                encoding="utf-8",
            )
            c_daily = self_profile.run_mirror_coach(bdir, hdir, sdir, cadence="daily", executor=fake_exec)
            self.assertFalse(c_daily["skipped_llm"])
            self.assertEqual(c_daily["model"], "codex")
            self.assertIn("[codex]", (sdir / "latest_mirror_coach_daily.md").read_text(encoding="utf-8"))

            c_weekly = self_profile.run_mirror_coach(bdir, hdir, sdir, cadence="weekly", executor=fake_exec)
            self.assertEqual(c_weekly["model"], "gemini")
            self.assertEqual(called_models, ["codex", "gemini"])

            # 3. Weekly neat-freak memory funnel execution -> proposal file -> surfaced in digest batch card
            noop_f = memory_funnel.run_weekly_neat_freak_funnel(root, executor=lambda p: "SHOULD_NOT_RUN")
            self.assertEqual(noop_f["status"], "noop")
            memory_funnel.capture_correction_candidate(root, "academic-ppt", "封面不要写副标题，全用蓝海军风")
            prop_f = memory_funnel.run_weekly_neat_freak_funnel(
                root, executor=lambda p: "- 建议更新 `brain/preferences/academic-ppt.md`：封面无副标题"
            )
            self.assertEqual(prop_f["status"], "proposed")
            self.assertTrue((sdir / "latest_memory_funnel_proposal.md").is_file())

            card = scheduler_worker.render_batched_digest_card(
                {"queue_counts": {"ready": 0}, "experiment_counts": {}, "open_prs": []},
                {"enqueued": [], "promoted_guards": [], "retried": [], "reprioritized": []},
                root=root,
            )
            self.assertIn("镜像教练", card["summary_md"])
            self.assertIn("[codex]", card["summary_md"])
            self.assertTrue(any(it["kind"] == "memory_funnel" for it in card["items"]))

            # 4. Feishu digest/approval push: disabled -> noop; enabled -> sends via `im +messages-send --user-id --markdown -` & deduplicates
            from unittest.mock import patch
            import hub_config

            sent_calls = []

            def fake_send(cmd, **kwargs):
                sent_calls.append((cmd, kwargs.get("input", "")))
                class _R:
                    returncode = 0
                    stdout = "{}"
                    stderr = ""
                return _R()

            with patch.object(hub_config, "feishu_chat_config", return_value={"enabled": False, "owner_open_ids": ["ou_1"]}):
                r_off = scheduler_worker.push_digest_to_feishu(root, card["summary_md"], card, runner=fake_send)
            self.assertFalse(r_off["sent"])
            self.assertEqual(sent_calls, [])

            with patch.object(hub_config, "feishu_chat_config", return_value={"enabled": True, "owner_open_ids": ["ou_1"], "lark_bin": "lark-cli"}):
                r_on = scheduler_worker.push_digest_to_feishu(root, card["summary_md"], card, runner=fake_send)
                r_dup = scheduler_worker.push_digest_to_feishu(root, card["summary_md"], card, runner=fake_send)
            self.assertTrue(r_on["sent"])
            self.assertFalse(r_dup["sent"])
            self.assertEqual(r_dup["reason"], "duplicate_digest")
            self.assertEqual(len(sent_calls), 1)
            self.assertEqual(sent_calls[0][0][1:3], ["im", "+messages-send"])
            self.assertIn("--user-id", sent_calls[0][0])
            self.assertIn("--markdown", sent_calls[0][0])
            self.assertIn("镜像教练", sent_calls[0][1])

            # 5. Regression guards from PR #50 review:
            #    (a) regex backreferences (`\1`, `\g<0>`) in health summary do not crash update_health_summary_in_now
            upd_re = self_profile.update_health_summary_in_now(bdir, "2027-01-02", r"睡眠 7.5h (\1 \g<0>)")
            self.assertTrue(upd_re["ok"])
            self.assertIn(r"\1 \g<0>", now_p.read_text(encoding="utf-8"))

            #    (b) _invoke_coach_model catches TimeoutExpired on first model, passes prompt via stdin, and falls back
            import shutil
            import subprocess
            seen_cmds: list[tuple[list[str], str]] = []

            def fake_run_fallback(cmd, **kwargs):
                seen_cmds.append((list(cmd), str(kwargs.get("input") or "")))
                if len(seen_cmds) == 1:
                    raise subprocess.TimeoutExpired(cmd=cmd, timeout=120)
                return subprocess.CompletedProcess(cmd, 0, stdout="fallback-codex-advice", stderr="")

            with patch.object(hub_config, "ROOT", root), \
                 patch.object(shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"), \
                 patch.object(subprocess, "run", side_effect=fake_run_fallback):
                fb_out = self_profile._invoke_coach_model("gemini", "-leading-dash prompt body")
            self.assertEqual(fb_out, "fallback-codex-advice")
            self.assertEqual(len(seen_cmds), 2)
            self.assertEqual(seen_cmds[0][1], "-leading-dash prompt body")
            self.assertNotIn("-leading-dash prompt body", seen_cmds[0][0])

            #    (c) push_digest_to_feishu catches OSError/TimeoutExpired cleanly
            def boom_send(cmd, **kwargs):
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=30)

            with patch.object(hub_config, "feishu_chat_config", return_value={"enabled": True, "owner_open_ids": ["ou_1"], "lark_bin": "lark-cli"}):
                r_err = scheduler_worker.push_digest_to_feishu(root, card["summary_md"] + "\nnew", card, runner=boom_send)
            self.assertFalse(r_err["sent"])
            self.assertIn("TimeoutExpired", r_err["reason"])

    def test_mobile_image_ocr_vlm_redaction_fallback_and_size_caps(self) -> None:
        tiny_png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        with tempfile.TemporaryDirectory() as td:
            hdir = Path(td) / "harvest"

            # 1. VLM OCR succeeds, redacts secrets, drops raw base64 (never written to disk)
            fake_vlm_tok = "secret_vlm_" + "777"
            res_ok = mobile_intake.ingest_mobile_payload(
                hdir,
                {
                    "kind": "image_ocr",
                    "source_app": "ios-screenshot",
                    "title": "截屏笔记",
                    "image_base64": f"data:image/png;base64,{tiny_png_b64}",
                    "fallback_text": "rough ios ocr",
                },
                ocr_fn=lambda b64, mime: (f"精准正文：今天气温 -1°C，Authorization: Bearer {fake_vlm_tok}\n摘要：降温注意保暖", "vlm-test"),
            )
            self.assertTrue(res_ok["ok"])
            self.assertEqual(res_ok["kind"], "image_ocr")
            body_ok = Path(res_ok["path"]).read_text(encoding="utf-8")
            self.assertIn("精准正文：今天气温 -1°C", body_ok)
            self.assertIn("OCR-Engine: `vlm-test`", body_ok)
            self.assertNotIn("secret_vlm_777", body_ok)
            self.assertNotIn(tiny_png_b64, body_ok)

            # 2. VLM fails/returns empty -> gracefully falls back to fallback_text
            res_fb = mobile_intake.ingest_mobile_payload(
                hdir,
                {
                    "kind": "image_ocr",
                    "source_app": "ios-screenshot",
                    "image_base64": tiny_png_b64,
                    "fallback_text": "离线兜底文本",
                },
                ocr_fn=lambda b64, mime: ("", "timeout"),
            )
            fb_body = Path(res_fb["path"]).read_text(encoding="utf-8")
            self.assertIn("离线兜底文本", fb_body)
            self.assertIn("OCR-Engine: `fallback`", fb_body)

            # 3. Invalid base64 rejected fast
            with self.assertRaises(ValueError):
                mobile_intake.ingest_mobile_payload(
                    hdir,
                    {"kind": "image_ocr", "image_base64": "!!!not-base64!!!"},
                    ocr_fn=lambda b64, mime: ("ok", "m"),
                )

            # 4. HTTP handler allows larger image_ocr body while still enforcing max_body_bytes on non-image share
            handler = mobile_intake.make_handler(
                hdir,
                "tok_vlm_1",
                max_body_bytes=256,
                max_image_body_bytes=4096,
                max_per_minute=10,
                ocr_fn=lambda b64, mime: ("清晰识别结果", "vlm-http"),
            )
            srv = mobile_intake.HTTPServer(("127.0.0.1", 0), handler)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                url = f"http://127.0.0.1:{port}/v1/mobile/intake"
                # Oversized `share` (>256B) still gets 413
                big_share = json.dumps({"kind": "share", "text": "x" * 400}).encode("utf-8")
                with self.assertRaises(urllib.error.HTTPError) as ctx413:
                    urllib.request.urlopen(urllib.request.Request(url, data=big_share, headers={"Authorization": "Bearer tok_vlm_1"}, method="POST"))
                self.assertEqual(ctx413.exception.code, 413)

                # Larger `image_ocr` (>256B, <=4096B) succeeds with 200
                img_payload = json.dumps({"kind": "image_ocr", "image_base64": tiny_png_b64, "title": "t" * 200}).encode("utf-8")
                self.assertGreater(len(img_payload), 256)
                with urllib.request.urlopen(urllib.request.Request(url, data=img_payload, headers={"Authorization": "Bearer tok_vlm_1"}, method="POST")) as resp:
                    self.assertEqual(resp.status, 200)
                    body_resp = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(body_resp.get("ocr_engine"), "vlm-http")
            finally:
                srv.shutdown()
                srv.server_close()

            # 5. run_vision_ocr disabled guard, URL scheme validation, IncompleteRead/malformed JSON failover
            import http.client
            from unittest.mock import patch

            txt_off, err_off = mobile_intake.run_vision_ocr(tiny_png_b64, cfg={"enabled": False})
            self.assertEqual((txt_off, err_off), ("", "vision_ocr_disabled"))

            with patch.dict(os.environ, {"TEST_VLM_KEY": "k_test_only"}, clear=False):
                txt_bad_url, err_bad_url = mobile_intake.run_vision_ocr(
                    tiny_png_b64,
                    cfg={
                        "enabled": True,
                        "base_url": "file:///etc/passwd",
                        "model": "m-primary",
                        "env_key": "TEST_VLM_KEY",
                    },
                )
            self.assertEqual((txt_bad_url, err_bad_url), ("", "vision_ocr_invalid_url"))

            seen_models: list[str] = []

            class _FakeResp:
                def __init__(self, payload) -> None:
                    self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

                def read(self, amt: int = -1) -> bytes:
                    return self._raw if amt < 0 else self._raw[:amt]

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            def fake_urlopen(req, timeout=30):
                body = json.loads(req.data.decode("utf-8"))
                seen_models.append(body["model"])
                if body["model"] == "m-incomplete":
                    raise http.client.IncompleteRead(b"partial")
                if body["model"] == "m-malformed":
                    return _FakeResp({"choices": [None]})
                return _FakeResp({"choices": [{"message": {"content": [{"type": "text", "text": "多模态回退成功"}]}}]})

            with patch.dict(os.environ, {"TEST_VLM_KEY": "k_test_only"}, clear=False), \
                 patch.object(urllib.request, "urlopen", side_effect=fake_urlopen):
                txt_vlm, used_model = mobile_intake.run_vision_ocr(
                    f"DATA:IMAGE/PNG;BASE64,{tiny_png_b64}",
                    cfg={
                        "enabled": True,
                        "base_url": "https://example.invalid/v1",
                        "model": "m-incomplete",
                        "fallback_models": ["m-malformed", "m-fallback"],
                        "env_key": "TEST_VLM_KEY",
                        "timeout_seconds": 15,
                    },
                )
            self.assertEqual(seen_models, ["m-incomplete", "m-malformed", "m-fallback"])
            self.assertEqual(used_model, "m-fallback")
            self.assertEqual(txt_vlm, "多模态回退成功")


if __name__ == "__main__":
    unittest.main()
