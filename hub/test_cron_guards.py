#!/usr/bin/env python3
"""Unit tests for zero-token cron guards:
- cron_pr_batch_claude_digest.py
- cron_experiment_archive_guard.py
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cron_experiment_archive_guard as exp_guard
import cron_neat_freak_check as neat_freak
import cron_pr_batch_claude_digest as pr_digest
import ruminate_reviews


class TestPrBatchDigestGuard(unittest.TestCase):
    def test_first_run_initializes_watermark_and_fewer_than_batch_does_not_post(self):
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"

            def init_runner(cmd, **kwargs):
                if cmd[1] == "pr":
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps([
                            {"number": 10, "title": "feat: a", "mergedAt": "2026-12-18T01:00:00Z", "mergeCommit": {"oid": "aaaa1111"}, "changedFiles": 2},
                            {"number": 11, "title": "feat: b", "mergedAt": "2026-12-18T02:00:00Z", "mergeCommit": {"oid": "bbbb2222"}, "changedFiles": 3},
                        ]),
                    )
                raise AssertionError("Should not post comment on watermark init")

            events = pr_digest.run_digest(
                repos={"org/repo": 7},
                batch_size=3,
                state_path=state_path,
                gh_bin="gh",
                runner=init_runner,
                utc_now="2026-12-18T03:00:00Z",
            )
            self.assertEqual(events, ["INIT org/repo watermark=#11"])

            # Only 2 new PRs (< batch_size=3): must NOT post
            def two_new_runner(cmd, **kwargs):
                if cmd[1] == "pr":
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps([
                            {"number": 12, "title": "feat: c", "mergedAt": "2026-12-18T03:01:00Z", "mergeCommit": {"oid": "cccc3333"}, "changedFiles": 1},
                            {"number": 13, "title": "feat: d", "mergedAt": "2026-12-18T03:02:00Z", "mergeCommit": {"oid": "dddd4444"}, "changedFiles": 1},
                        ]),
                    )
                raise AssertionError("Should not post before reaching batch_size")

            events2 = pr_digest.run_digest(
                repos={"org/repo": 7},
                batch_size=3,
                state_path=state_path,
                gh_bin="gh",
                runner=two_new_runner,
                utc_now="2026-12-18T03:10:00Z",
            )
            self.assertEqual(events2, [])

    def test_late_merged_older_pr_included_and_redirects_to_open_handoff_issue(self):
        with tempfile.TemporaryDirectory() as td:
            state_path = Path(td) / "state.json"
            state_path.write_text(
                json.dumps({
                    "org/repo": {
                        "last_digested_pr": 15,
                        "watermark_merged_at": "2026-12-18T02:00:00Z",
                        "digested_prs": [14, 15],
                    }
                }),
                encoding="utf-8",
            )
            posted = []
            lan_ip = ".".join(["192", "168", "1", "10"])
            win_path = "C:\\" + "Users\\" + "alice\\secret"

            def fake_runner(cmd, **kwargs):
                if cmd[1] == "pr":
                    return SimpleNamespace(
                        returncode=0,
                        stdout=json.dumps([
                            # Older PR number #9 merged AFTER watermark!
                            {"number": 9, "title": f"fix: leak {lan_ip}", "mergedAt": "2026-12-18T02:30:00Z", "mergeCommit": {"oid": "9999aaaa"}, "changedFiles": 1},
                            {"number": 16, "title": f"fix: path {win_path}", "mergedAt": "2026-12-18T03:00:00Z", "mergeCommit": {"oid": "1616bbbb"}, "changedFiles": 2},
                            {"number": 17, "title": "docs: clean", "mergedAt": "2026-12-18T03:30:00Z", "mergeCommit": {"oid": "1717cccc"}, "changedFiles": 3},
                        ]),
                    )
                if cmd[1] == "issue" and cmd[2] == "list":
                    # Configured issue #7 was closed; new open handoff board is #42
                    return SimpleNamespace(returncode=0, stdout=json.dumps([{"number": 42}]))
                if cmd[1] == "issue" and cmd[2] == "comment":
                    posted.append(cmd)
                    return SimpleNamespace(returncode=0, stdout="")
                raise AssertionError(f"Unexpected cmd: {cmd}")

            events = pr_digest.run_digest(
                repos={"org/repo": 7},
                batch_size=3,
                state_path=state_path,
                gh_bin="gh",
                runner=fake_runner,
                utc_now="2026-12-18T04:00:00Z",
            )
            self.assertEqual(events, ["POSTED org/repo#42 batch=[9, 16, 17]"])
            self.assertEqual(len(posted), 1)
            body = posted[0][posted[0].index("--body") + 1]
            self.assertIn("PR #9", body)
            self.assertIn("(redacted title)", body)
            self.assertNotIn(lan_ip, body)
            self.assertNotIn("alice", body)
            self.assertIn("docs: clean", body)


class TestExperimentArchiveGuard(unittest.TestCase):
    def test_snapshots_readonly_supports_json_only_and_retries_failed_emit(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            work_dir = root / "work"
            res_dir = work_dir / "exp-01" / "results"
            res_dir.mkdir(parents=True)
            (res_dir / "summary.json").write_text('{"sr": 0.94}\n', encoding="utf-8")
            done_file = res_dir / "EXP_DONE"
            done_file.write_text("done\n", encoding="utf-8")

            now = time.time()
            os.utime(done_file, (now - 1200, now - 1200))
            backup_root = root / "backups"
            state_path = root / "state.json"
            log_path = root / "unarchived.log"
            fake_cli = root / "agent-autoloop"
            fake_cli.write_text("#!/bin/sh\n", encoding="utf-8")

            # First run: emit fails (rc=1) -> snapshot succeeds & is read-only, but NOT marked alerted
            r_fail = exp_guard.run_guard(
                work_dir=work_dir,
                backup_root=backup_root,
                state_path=state_path,
                log_path=log_path,
                cli_path=fake_cli,
                grace_seconds=900,
                now=now,
                runner=lambda cmd, **kw: SimpleNamespace(returncode=1, stdout=""),
            )
            self.assertEqual(r_fail["tracked"], 1)
            self.assertEqual(r_fail["newly_alerted"], [])
            snap = backup_root / "exp-01__EXP_DONE" / "summary.json"
            self.assertEqual(snap.read_text(encoding="utf-8"), '{"sr": 0.94}\n')
            self.assertEqual(stat.S_IMODE(snap.stat().st_mode) & stat.S_IWUSR, 0)

            # Second run: emit succeeds (rc=0) -> now marked alerted, no duplicate backup
            r_ok = exp_guard.run_guard(
                work_dir=work_dir,
                backup_root=backup_root,
                state_path=state_path,
                log_path=log_path,
                cli_path=fake_cli,
                grace_seconds=900,
                now=now + 60,
                runner=lambda cmd, **kw: SimpleNamespace(returncode=0, stdout=""),
            )
            self.assertEqual(r_ok["newly_backed_up"], [])
            self.assertEqual(r_ok["newly_alerted"], ["exp-01/EXP_DONE"])

            # Restore write bit before TemporaryDirectory cleanup on Windows/POSIX
            for p in (backup_root / "exp-01__EXP_DONE").iterdir():
                os.chmod(p, stat.S_IRUSR | stat.S_IWUSR)


class TestReviewRumination(unittest.TestCase):
    def test_clusters_recurring_rejections_and_redacts_private_values(self):
        import sqlite3
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lan_ip = ".".join(["192", "168", "10", "5"])
            home_path = "/" + "Users/" + "alice/secret.py"
            r1 = root / "repairs" / "org__repo-a" / "11"
            r2 = root / "repairs" / "org__repo-a" / "12"
            r1.mkdir(parents=True)
            r2.mkdir(parents=True)
            (r1 / "request.json").write_text(json.dumps({
                "repo": "org/repo-a",
                "number": 11,
                "kind": "review",
                "findings": [
                    {"title": f"1. Missing unit test for leak at {home_path}:42 ({lan_ip})"},
                    {"title": "2. One-off typo in README"},
                ],
            }), encoding="utf-8")
            (r2 / "request.json").write_text(json.dumps({
                "repo": "org/repo-a",
                "number": 12,
                "kind": "review",
                "findings": [
                    {"title": f"3. Missing unit test for leak at {home_path}:99 ({lan_ip})"},
                ],
            }), encoding="utf-8")

            tasks_dir = root / "tasks"
            tasks_dir.mkdir(parents=True)
            conn = sqlite3.connect(str(tasks_dir / "tasks.db"))
            conn.execute("CREATE TABLE tasks(id TEXT PRIMARY KEY, repo TEXT)")
            conn.execute("CREATE TABLE history(seq INTEGER PRIMARY KEY, task TEXT, at TEXT, state TEXT, detail TEXT)")
            conn.execute("INSERT INTO tasks(id, repo) VALUES('t-1', 'org/repo-b'), ('t-2', 'org/repo-b')")
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            conn.execute("INSERT INTO history(task, at, state, detail) VALUES('t-1', ?, 'blocked', '审查退回：缺少回归单测 #101')", (now_iso,))
            conn.execute("INSERT INTO history(task, at, state, detail) VALUES('t-2', ?, 'blocked', '审查退回：缺少回归单测 #205')", (now_iso,))
            conn.execute(
                "INSERT INTO history(task, at, state, detail) VALUES('t-1', ?, 'running', ?)",
                (now_iso, "Codex 正在修复提交 3e55d8222338c8b252dfdc30d38569d69b1ac337 的独立审查意见。"),
            )
            diag_json = json.dumps({"result": {"diagnosis": {"kind": "checkout", "summary": "GitHub 连接超时"}}}, ensure_ascii=False)
            conn.execute("INSERT INTO history(task, at, state, detail) VALUES('t-1', ?, 'blocked', ?)", (now_iso, diag_json))
            conn.execute("INSERT INTO history(task, at, state, detail) VALUES('t-2', ?, 'blocked', ?)", (now_iso, diag_json))
            conn.commit()
            conn.close()

            report = ruminate_reviews.ruminate(root, days=30, min_count=2)
            self.assertEqual(report["scanned_repairs"], 2)
            self.assertEqual(report["scanned_history"], 4)
            self.assertEqual(len(report["candidates"]), 3)
            md = ruminate_reviews.format_markdown(report)
            self.assertNotIn(lan_ip, md)
            self.assertNotIn("alice", md)
            self.assertIn("<redacted>", md)
            self.assertIn("[checkout] GitHub 连接超时", md)
            self.assertNotIn("正在修复提交", md)
            self.assertNotIn("One-off typo", md)

    def test_timestamp_normalization_does_not_swallow_following_paths_or_words(self):
        fp1 = ruminate_reviews.normalize_finding_key("2026-12-30T12:00:00Z/foo/bar.py failed")
        fp2 = ruminate_reviews.normalize_finding_key("2026-12-30T12:00:00Z/baz/qux.py failed")
        self.assertIn("foo bar py", fp1)
        self.assertIn("baz qux py", fp2)
        self.assertNotEqual(fp1, fp2)


class TestNeatFreakMemoryAudit(unittest.TestCase):
    def test_audit_detects_stale_paths_duplicates_and_applies_meditate_threshold(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            (repo / "hub").mkdir(parents=True)
            (repo / "hub" / "existing.py").write_text("x = 1\n", encoding="utf-8")

            sm_dir = root / "shared-memory" / "source"
            sm_dir.mkdir(parents=True)
            (sm_dir / "profile.md").write_text("# Profile\n- Keep concise replies\n", encoding="utf-8")
            (sm_dir / "project.md").write_text(
                "# Project\n"
                "- Active entry `hub/existing.py`\n"
                "- Removed entry `hub/deleted_one.py`\n"
                "- Repeat rule for testing audit detection\n"
                "- Repeat rule for testing audit detection\n",
                encoding="utf-8",
            )
            findings = neat_freak.audit_memory_sources(sm_dir, [repo])
            kinds = [f["kind"] for f in findings]
            self.assertIn("stale_path", kinds)
            self.assertIn("duplicate_bullet", kinds)
            self.assertNotIn("hub/existing.py", " ".join(f["detail"] for f in findings))
            # 2 actionable findings (< threshold 3) -> early exit ok=True
            actionable = [f for f in findings if f["severity"] == "actionable"]
            self.assertEqual(len(actionable), 2)
            self.assertLess(len(actionable), neat_freak.MEDITATE_MIN_FINDINGS)

            # Adding a 3rd actionable finding crosses the meditate threshold
            (sm_dir / "project.md").write_text(
                (sm_dir / "project.md").read_text(encoding="utf-8") + "- Another ghost `scripts/gone_two.py`\n",
                encoding="utf-8",
            )
            findings_3 = neat_freak.audit_memory_sources(sm_dir, [repo])
            actionable_3 = [f for f in findings_3 if f["severity"] == "actionable"]
            self.assertGreaterEqual(len(actionable_3), neat_freak.MEDITATE_MIN_FINDINGS)

            # 0-byte memory file is always critical regardless of threshold
            (sm_dir / "broken.md").write_text("   \n", encoding="utf-8")
            findings_crit = neat_freak.audit_memory_sources(sm_dir, [repo])
            self.assertTrue(any(f["kind"] == "empty_file" and f["severity"] == "critical" for f in findings_crit))


if __name__ == "__main__":
    unittest.main()
