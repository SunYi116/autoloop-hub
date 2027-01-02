"""Cross-platform unit tests for `hub/housekeeper.py`."""
from __future__ import annotations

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

            # Within 1 hour: protected even when over 10 MB cap
            res_fresh = housekeeper.prune_syncbox_staging(sb, ttl_days=14, max_mb=10, now_ts=time.time() + 60)
            self.assertEqual(res_fresh["removed"], 0)

            # After 2 hours: over 10 MB cap triggers oldest-first prune (keeping 1 file <= 10 MB)
            res_cap = housekeeper.prune_syncbox_staging(sb, ttl_days=14, max_mb=10, now_ts=time.time() + 7200)
            self.assertEqual(res_cap["removed"], 1)
            self.assertLessEqual(res_cap["remaining_bytes"], 10 * 1024 * 1024)

    def test_hub_workdirs_preserves_active_tasks_and_fails_closed_on_corrupt_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "hub"
            db_path = root / "tasks" / "tasks.db"
            _init_tasks_db(db_path, [
                ("t-running", "running"),
                ("t-review", "review"),
                ("t-done", "done"),
                ("t-canceled", "canceled"),
            ])
            for name in ("t-running", "t-review", "t-done", "t-canceled", "t-orphan"):
                d = root / "tasks" / "work" / name
                d.mkdir(parents=True)
                (d / "file.txt").write_text("hi", encoding="utf-8")
            (root / "worker" / "runs" / "run-1").mkdir(parents=True)
            (root / "worker" / "runs" / "run-1" / "out.log").write_text("ok", encoding="utf-8")
            (root / "repairs" / "pr-1").mkdir(parents=True)
            (root / "repairs" / "pr-1" / "diff.txt").write_text("ok", encoding="utf-8")

            # After 4 days: done/canceled/runs/repairs pruned; running/review/orphan(7d) preserved
            res = housekeeper.prune_hub_workdirs(root, work_ttl_days=3, orphan_ttl_days=7, now_ts=time.time() + 4 * 86400)
            self.assertEqual(res["skipped_active"], 2)
            self.assertEqual(res["removed"], 4)
            self.assertTrue((root / "tasks" / "work" / "t-running").exists())
            self.assertTrue((root / "tasks" / "work" / "t-review").exists())
            self.assertTrue((root / "tasks" / "work" / "t-orphan").exists())
            self.assertFalse((root / "tasks" / "work" / "t-done").exists())
            self.assertFalse((root / "tasks" / "work" / "t-canceled").exists())
            self.assertFalse((root / "worker" / "runs" / "run-1").exists())
            self.assertFalse((root / "repairs" / "pr-1").exists())

            # Corrupt DB: must fail closed and NOT remove t-orphan even after 10 days
            db_path.write_bytes(b"not a sqlite database")
            res_bad = housekeeper.prune_hub_workdirs(root, work_ttl_days=3, orphan_ttl_days=7, now_ts=time.time() + 10 * 86400)
            self.assertIn("tasks_db_unreadable_skipped_work_prune", res_bad["warnings"])
            self.assertTrue((root / "tasks" / "work" / "t-orphan").exists())

    def test_backups_retention_and_inplace_log_rotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "hub"
            bdir = root / "backups"
            bdir.mkdir(parents=True)
            for i in range(5):
                d = bdir / f"bin-2027010{i}"
                d.mkdir()
                (d / "f.py").write_text("x", encoding="utf-8")
            user_keep = bdir / "manual-note.txt"
            user_keep.write_text("do not delete", encoding="utf-8")

            r_bak = housekeeper.prune_old_backups(root, keep_latest=3)
            self.assertEqual(r_bak["removed"], 2)
            self.assertEqual(r_bak["kept"], 3)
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
                    cfg={"min_disk_free_gb": 40, "min_ram_avail_gb": 2.5, "max_swap_used_pct": 80},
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
