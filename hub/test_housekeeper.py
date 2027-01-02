"""Cross-platform unit tests for `hub/housekeeper.py`."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

import housekeeper


def _init_tasks_db(db_path: Path, rows: list[tuple[str, str]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, state TEXT)")
    conn.executemany("INSERT INTO tasks (id, state) VALUES (?, ?)", rows)
    conn.commit()
    conn.close()


class HousekeeperTests(unittest.TestCase):
    def test_prunes_incomplete_downloads_and_trash_preserves_user_archives(self):
        with tempfile.TemporaryDirectory() as tmp:
            sb = Path(tmp) / "SyncBox"
            (sb / "downloads").mkdir(parents=True)
            (sb / ".stversions" / "old").mkdir(parents=True)
            (sb / "slides").mkdir(parents=True)
            (sb / "inbox").mkdir(parents=True)

            broken = sb / "downloads" / "stale.crdownload"
            broken.write_bytes(b"x" * 2048)
            normal_dl = sb / "downloads" / "manual.pdf"
            normal_dl.write_bytes(b"pdf" * 100)
            trash = sb / ".stversions" / "old" / "deleted~2026.zip"
            trash.write_bytes(b"z" * 4096)
            archive = sb / "slides" / "ppt_assets.zip"
            archive.write_bytes(b"a" * 4096)
            todos = sb / "inbox" / "todos.md"
            todos.write_text("- keep me\n", encoding="utf-8")

            future = time.time() + 10 * 86400
            r_inc = housekeeper.prune_incomplete_downloads(sb, ttl_hours=24, now_ts=future)
            r_trash = housekeeper.prune_syncbox_trash(sb, ttl_days=7, now_ts=future)

            self.assertEqual(r_inc["removed"], 1)
            self.assertEqual(r_trash["removed"], 1)
            self.assertFalse(broken.exists())
            self.assertFalse(trash.exists())
            self.assertFalse((sb / ".stversions" / "old").exists())
            self.assertTrue((sb / ".stversions").exists())
            self.assertTrue(normal_dl.exists())
            self.assertTrue(archive.exists())
            self.assertTrue(todos.exists())

    def test_syncbox_staging_enforces_ttl_cap_and_protects_recent_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            sb = Path(tmp) / "SyncBox"
            bd = sb / "inbox" / "browser-downloads"
            bd.mkdir(parents=True)
            ff = sb / "inbox" / "feishu-files"
            ff.mkdir(parents=True)

            f1 = bd / "old1.pdf"
            f1.write_bytes(b"1" * (6 * 1024 * 1024))
            f2 = ff / "old2.pdf"
            f2.write_bytes(b"2" * (6 * 1024 * 1024))

            res_fresh = housekeeper.prune_syncbox_staging(sb, ttl_days=14, max_mb=10, now_ts=time.time() + 60)
            self.assertEqual(res_fresh["removed"], 0)

            res_cap = housekeeper.prune_syncbox_staging(sb, ttl_days=14, max_mb=10, now_ts=time.time() + 7200)
            self.assertEqual(res_cap["removed"], 1)
            self.assertLessEqual(res_cap["remaining_bytes"], 10 * 1024 * 1024)

    def test_intermediate_symlink_segment_is_rejected(self):
        if os.name == "nt":
            self.skipTest("symlink privilege varies on Windows")
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "outside"
            (outside / "browser-downloads").mkdir(parents=True)
            victim = outside / "browser-downloads" / "important.pdf"
            victim.write_bytes(b"precious")

            sb = Path(tmp) / "SyncBox"
            sb.mkdir()
            (sb / "inbox").symlink_to(outside, target_is_directory=True)

            res = housekeeper.prune_syncbox_staging(sb, ttl_days=1, max_mb=10, now_ts=time.time() + 30 * 86400)
            self.assertEqual(res["removed"], 0)
            self.assertTrue(victim.exists())

    def test_hub_workdirs_preserves_active_unknown_and_repairs_metadata_and_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "hub"
            db_path = root / "tasks" / "tasks.db"
            _init_tasks_db(db_path, [
                ("t-running", "running"),
                ("t-review", "review"),
                ("t-unknown", "custom_in_flight"),
                ("t-done", "done"),
                ("t-cancelled", "cancelled"),
            ])
            for name in ("t-running", "t-review", "t-unknown", "t-done", "t-cancelled", "t-orphan"):
                d = root / "tasks" / "work" / name
                d.mkdir(parents=True)
                (d / "file.txt").write_text("hi", encoding="utf-8")
            (root / "worker" / "runs" / "run-1").mkdir(parents=True)
            (root / "worker" / "runs" / "run-1" / "out.log").write_text("ok", encoding="utf-8")

            # Namespaced repairs/<safe_repo>/<pr>/ must keep request.json & history.json, prune only head-*
            rep_pr = root / "repairs" / "org__repo" / "42"
            (rep_pr / "head-abc123456789").mkdir(parents=True)
            (rep_pr / "head-abc123456789" / "code.py").write_text("x", encoding="utf-8")
            (rep_pr / "request.json").write_text("{}", encoding="utf-8")
            (rep_pr / "history.json").write_text('{"stopped_heads":[]}', encoding="utf-8")
            # Legacy repairs/<pr>/head-* also pruned while preserving request.json
            rep_legacy = root / "repairs" / "91"
            (rep_legacy / "head-deadbeef1234").mkdir(parents=True)
            (rep_legacy / "head-deadbeef1234" / "code.py").write_text("y", encoding="utf-8")
            (rep_legacy / "request.json").write_text("{}", encoding="utf-8")

            # After 4 days: done/cancelled/runs/repair-checkouts pruned; active/unknown/orphan(7d)/repair-json preserved
            res = housekeeper.prune_hub_workdirs(root, work_ttl_days=3, orphan_ttl_days=7, now_ts=time.time() + 4 * 86400)
            self.assertEqual(res["skipped_active"], 3)
            self.assertEqual(res["removed"], 5)
            self.assertTrue((root / "tasks" / "work" / "t-running").exists())
            self.assertTrue((root / "tasks" / "work" / "t-review").exists())
            self.assertTrue((root / "tasks" / "work" / "t-unknown").exists())
            self.assertTrue((root / "tasks" / "work" / "t-orphan").exists())
            self.assertFalse((root / "tasks" / "work" / "t-done").exists())
            self.assertFalse((root / "tasks" / "work" / "t-cancelled").exists())
            self.assertFalse((root / "worker" / "runs" / "run-1").exists())
            self.assertFalse((rep_pr / "head-abc123456789").exists())
            self.assertFalse((rep_legacy / "head-deadbeef1234").exists())
            self.assertTrue((rep_pr / "request.json").exists())
            self.assertTrue((rep_pr / "history.json").exists())
            self.assertTrue((rep_legacy / "request.json").exists())

            # Corrupt DB: must fail closed and NOT remove t-orphan even after 10 days
            db_path.write_bytes(b"not a sqlite database")
            res_bad = housekeeper.prune_hub_workdirs(root, work_ttl_days=3, orphan_ttl_days=7, now_ts=time.time() + 10 * 86400)
            self.assertIn("tasks_db_unreadable_skipped_work_prune", res_bad["warnings"])
            self.assertTrue((root / "tasks" / "work" / "t-orphan").exists())

            # Missing DB with non-empty tasks/work: must also fail closed
            db_path.unlink()
            res_miss = housekeeper.prune_hub_workdirs(root, work_ttl_days=3, orphan_ttl_days=7, now_ts=time.time() + 10 * 86400)
            self.assertIn("tasks_db_unreadable_skipped_work_prune", res_miss["warnings"])
            self.assertTrue((root / "tasks" / "work" / "t-orphan").exists())

    def test_backups_per_prefix_retention_and_inplace_log_rotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "hub"
            bdir = root / "backups"
            bdir.mkdir(parents=True)
            for i in range(5):
                d = bdir / f"bin-2027010{i}"
                d.mkdir()
                (d / "f.py").write_text("x", encoding="utf-8")
            cfg_bak = bdir / "hub-config-20270101.json"
            cfg_bak.write_text("{}", encoding="utf-8")
            user_keep = bdir / "manual-note.txt"
            user_keep.write_text("do not delete", encoding="utf-8")

            r_bak = housekeeper.prune_old_backups(root, keep_latest=3)
            self.assertEqual(r_bak["removed"], 2)
            self.assertEqual(r_bak["kept"], 4)  # 3 bin-* + 1 hub-config*
            self.assertTrue(cfg_bak.exists(), "bin-* churn must not evict hub-config* backups")
            self.assertTrue(user_keep.exists())

            ldir = root / "logs"
            ldir.mkdir(parents=True)
            big_log = ldir / "worker.log"
            line = b"2027-01-02 INFO line-payload-0123456789\n"
            big_log.write_bytes(line * 70000)  # ~2.7 MB > 2 MB cap
            orig_ino = os.lstat(big_log).st_ino

            r_log = housekeeper.rotate_large_logs(root, max_mb=2, keep_mb=1)
            self.assertEqual(r_log["rotated"], 1)
            self.assertGreater(r_log["reclaimed_bytes"], 1024 * 1024)
            self.assertLessEqual(big_log.stat().st_size, 1024 * 1024)
            if os.name != "nt":
                self.assertEqual(os.lstat(big_log).st_ino, orig_ino)

    def test_disabled_config_skips_all_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "hub"
            sb = Path(tmp) / "SyncBox"
            (sb / "downloads").mkdir(parents=True)
            stale = sb / "downloads" / "x.crdownload"
            stale.write_bytes(b"a" * 1024)
            res = housekeeper.run_housekeeping(
                root=root,
                syncbox_dir=sb,
                cfg={"enabled": False},
                dry_run=False,
                now_ts=time.time() + 10 * 86400,
            )
            self.assertEqual(res["skipped"], "disabled")
            self.assertTrue(stale.exists())

    def test_emit_dedup_alerts_uses_emit_json_checks_rc_and_dedups_by_category(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "hub"
            fake_cli = Path(tmp) / "agent-autoloop"
            fake_cli.write_text("#!/bin/sh\n", encoding="utf-8")

            # Missing CLI -> returns False
            with patch.object(housekeeper.hub_config, "resolve_cmd", return_value=str(Path(tmp) / "missing-cli")), \
                 patch.object(housekeeper.shutil, "which", return_value=None):
                self.assertFalse(housekeeper._emit_dedup_alerts(root, ["low_ram_avail: 1.2GB < 2.5GB"], now_ts=1000.0))

            # Non-zero exit -> returns False and does not lock cooldown
            seen_cmds = []
            def fake_fail(cmd, **_kw):
                seen_cmds.append(cmd)
                return type("R", (), {"returncode": 1, "stdout": "", "stderr": "err"})()

            with patch.object(housekeeper.hub_config, "resolve_cmd", return_value=str(fake_cli)), \
                 patch.object(housekeeper.subprocess, "run", side_effect=fake_fail):
                self.assertFalse(housekeeper._emit_dedup_alerts(root, ["low_ram_avail: 1.2GB < 2.5GB"], now_ts=1000.0))

            # Exit 0 -> returns True with `emit --json`, then dedups fluctuating value within cooldown
            seen_cmds.clear()
            def fake_ok(cmd, **_kw):
                seen_cmds.append(cmd)
                return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

            with patch.object(housekeeper.hub_config, "resolve_cmd", return_value=str(fake_cli)), \
                 patch.object(housekeeper.subprocess, "run", side_effect=fake_ok):
                self.assertTrue(housekeeper._emit_dedup_alerts(root, ["low_ram_avail: 1.2GB < 2.5GB"], now_ts=1000.0))
                self.assertEqual(seen_cmds[0][1:3], ["emit", "--json"])
                payload = json.loads(seen_cmds[0][3])
                self.assertEqual(payload["type"], "housekeeper.alert")
                # Slightly different RAM number within 6h cooldown must be deduplicated
                self.assertFalse(housekeeper._emit_dedup_alerts(root, ["low_ram_avail: 1.1GB < 2.5GB"], now_ts=1600.0))
                self.assertEqual(len(seen_cmds), 1)
                # After 6h cooldown passes -> emits again
                self.assertTrue(housekeeper._emit_dedup_alerts(root, ["low_ram_avail: 1.1GB < 2.5GB"], now_ts=1000.0 + 7 * 3600))
                self.assertEqual(len(seen_cmds), 2)

    def test_end_to_end_dry_run_does_not_delete_and_flags_low_resources(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "hub"
            sb = Path(tmp) / "SyncBox"
            (sb / "downloads").mkdir(parents=True)
            stale = sb / "downloads" / "x.crdownload"
            stale.write_bytes(b"a" * 1024)

            fake_du = type("DU", (), {"total": 100 * 1024**3, "used": 90 * 1024**3, "free": 10 * 1024**3})()
            fake_ram = {"ram_total_gb": 15.0, "ram_avail_gb": 1.2, "swap_total_gb": 4.0, "swap_used_pct": 88.0}
            with patch.object(housekeeper.shutil, "disk_usage", return_value=fake_du), \
                 patch.object(housekeeper, "_read_ram_stats", return_value=fake_ram):
                res = housekeeper.run_housekeeping(
                    root=root,
                    syncbox_dir=sb,
                    cfg={"min_disk_free_gb": None, "min_ram_avail_gb": "bad", "max_swap_used_pct": 80},
                    dry_run=True,
                    now_ts=time.time() + 5 * 86400,
                )
            self.assertTrue(res["ok"])
            self.assertTrue(stale.exists(), "dry_run must not delete files")
            self.assertEqual(res["incomplete_downloads"]["removed"], 1)
            alerts = res["resources"]["alerts"]
            self.assertTrue(any("low_disk_free" in a for a in alerts))
            self.assertTrue(any("low_ram_avail" in a for a in alerts))
            self.assertTrue(any("high_swap_usage" in a for a in alerts))


if __name__ == "__main__":
    unittest.main()
