#!/usr/bin/env python3
"""Cross-machine storage, log & resource housekeeper for Autoloop Hub.

Safety invariants (strictly regenerable / staging / trash targets only):
  - NEVER touches source repos, `experiments/`, `brain/`, `brain-vault/`, `shared-memory/`,
    `skills/`, `tasks.db`, `hub.db`, or user archive folders (`SyncBox/slides`, `papers`,
    `coursework`, `inbox/todos.md`).
  - NEVER follows symlinks (`lstat` + `S_ISLNK` rejection + `os.walk(..., followlinks=False)`),
    verifies directory containment via `.resolve()`, and protects recently touched files/dirs.
  - Fails closed for `tasks/work/` if `tasks.db` exists but cannot be read, so active task
    workspaces (`running`, `ready`, `blocked`, `review`) are never removed.
  - Truncates oversized `logs/*.log` files in-place (`r+b` tail preserve) so live daemons
    appending via `>>` keep their open file descriptors intact.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time

_SELF_DIR = Path(__file__).resolve().parent
if str(_SELF_DIR) not in sys.path:
    sys.path.insert(0, str(_SELF_DIR))

import hub_config  # noqa: E402

INCOMPLETE_SUFFIXES = frozenset({".crdownload", ".part", ".tmp", ".download"})
SYNCBOX_STAGING_SUBDIRS = (
    "inbox/browser-downloads",
    "inbox/feishu-files",
    "inbox/attachments",
    "inbox/harvest",
)
ACTIVE_TASK_STATES = frozenset({"running", "ready", "blocked", "review"})
TERMINAL_TASK_STATES = frozenset({"done", "canceled"})
BACKUP_PREFIXES = ("bin-", "hub-config")
MIN_PROTECT_SECONDS = 3600
ALERT_COOLDOWN_SECONDS = 6 * 3600


def _clamp_int(val, default: int, lo: int, hi: int) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _clamp_float(val, default: float, lo: float, hi: float) -> float:
    try:
        n = float(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _entry_ts(st: os.stat_result) -> float:
    return max(float(st.st_mtime), float(st.st_ctime))


def _is_direct_child(base: Path, target: Path) -> bool:
    try:
        return target.parent.resolve() == base.resolve()
    except OSError:
        return False


def _dir_latest_ts(path: Path) -> tuple[float, int]:
    """Return (latest_ts, approx_bytes) for a directory without following symlinks."""
    st_root = os.lstat(path)
    latest = _entry_ts(st_root)
    total_bytes = 0
    for cur_root, dirs, files in os.walk(path, followlinks=False):
        cur_p = Path(cur_root)
        # Do not descend into symlinked subdirectories.
        kept_dirs: list[str] = []
        for d in dirs:
            dp = cur_p / d
            try:
                dst = os.lstat(dp)
            except OSError:
                continue
            if stat.S_ISLNK(dst.st_mode):
                continue
            latest = max(latest, _entry_ts(dst))
            kept_dirs.append(d)
        dirs[:] = kept_dirs
        for fn in files:
            fp = cur_p / fn
            try:
                fst = os.lstat(fp)
            except OSError:
                continue
            if stat.S_ISLNK(fst.st_mode):
                continue
            latest = max(latest, _entry_ts(fst))
            if stat.S_ISREG(fst.st_mode):
                total_bytes += int(fst.st_size)
    return latest, total_bytes


def _on_rmtree_error(func, path, _exc_info):  # noqa: ANN001
    try:
        os.chmod(path, 0o700)
        func(path)
    except OSError:
        pass


def _safe_rmtree(path: Path, base: Path, *, dry_run: bool) -> bool:
    """Remove a direct child directory of `base` after verifying it is not a symlink."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False
    if not _is_direct_child(base, path):
        return False
    if dry_run:
        return True
    try:
        shutil.rmtree(path, onerror=_on_rmtree_error)
        return True
    except OSError:
        return False


def prune_incomplete_downloads(
    syncbox_dir: Path,
    *,
    ttl_hours: int = 24,
    dry_run: bool = False,
    now_ts: float | None = None,
) -> dict:
    """Remove abandoned incomplete download files (`.crdownload`, `.part`, `.tmp`, `.download`)."""
    now = time.time() if now_ts is None else now_ts
    ttl_s = max(MIN_PROTECT_SECONDS, _clamp_int(ttl_hours, 24, 1, 720) * 3600)
    removed = 0
    reclaimed = 0
    for rel in ("downloads", "inbox"):
        sub = syncbox_dir / rel
        try:
            sst = os.lstat(sub)
        except OSError:
            continue
        if stat.S_ISLNK(sst.st_mode) or not stat.S_ISDIR(sst.st_mode):
            continue
        for cur_root, dirs, files in os.walk(sub, followlinks=False):
            cur_p = Path(cur_root)
            dirs[:] = [
                d for d in dirs
                if not (cur_p / d).is_symlink()
            ]
            for fn in files:
                fp = cur_p / fn
                if fp.suffix.lower() not in INCOMPLETE_SUFFIXES:
                    continue
                try:
                    st = os.lstat(fp)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                if (now - _entry_ts(st)) < ttl_s:
                    continue
                if not dry_run:
                    try:
                        fp.unlink()
                    except OSError:
                        continue
                removed += 1
                reclaimed += int(st.st_size)
    return {"removed": removed, "reclaimed_bytes": reclaimed}


def prune_syncbox_trash(
    syncbox_dir: Path,
    *,
    ttl_days: int = 7,
    dry_run: bool = False,
    now_ts: float | None = None,
) -> dict:
    """Prune aged Syncthing `.stversions` trash files and remove empty subfolders inside it."""
    now = time.time() if now_ts is None else now_ts
    ttl_s = max(MIN_PROTECT_SECONDS, _clamp_int(ttl_days, 7, 1, 365) * 86400)
    trash = syncbox_dir / ".stversions"
    try:
        tst = os.lstat(trash)
    except OSError:
        return {"removed": 0, "reclaimed_bytes": 0}
    if stat.S_ISLNK(tst.st_mode) or not stat.S_ISDIR(tst.st_mode):
        return {"removed": 0, "reclaimed_bytes": 0}

    removed = 0
    reclaimed = 0
    for cur_root, dirs, files in os.walk(trash, topdown=False, followlinks=False):
        cur_p = Path(cur_root)
        for fn in files:
            fp = cur_p / fn
            try:
                st = os.lstat(fp)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if (now - _entry_ts(st)) < ttl_s:
                continue
            if not dry_run:
                try:
                    fp.unlink()
                except OSError:
                    continue
            removed += 1
            reclaimed += int(st.st_size)
        if not dry_run and cur_p != trash:
            try:
                if not any(cur_p.iterdir()):
                    cur_p.rmdir()
            except OSError:
                pass
    return {"removed": removed, "reclaimed_bytes": reclaimed}


def prune_syncbox_staging(
    syncbox_dir: Path,
    *,
    ttl_days: int = 14,
    max_mb: int = 500,
    dry_run: bool = False,
    now_ts: float | None = None,
) -> dict:
    """Apply TTL + oldest-first byte cap across SyncBox binary staging subdirs (never touches user archives)."""
    now = time.time() if now_ts is None else now_ts
    ttl_s = max(MIN_PROTECT_SECONDS, _clamp_int(ttl_days, 14, 1, 365) * 86400)
    max_bytes = _clamp_int(max_mb, 500, 10, 50_000) * 1024 * 1024

    items: list[tuple[float, int, Path]] = []
    for rel in SYNCBOX_STAGING_SUBDIRS:
        sub = syncbox_dir / rel
        try:
            sst = os.lstat(sub)
        except OSError:
            continue
        if stat.S_ISLNK(sst.st_mode) or not stat.S_ISDIR(sst.st_mode):
            continue
        for cur_root, dirs, files in os.walk(sub, followlinks=False):
            cur_p = Path(cur_root)
            dirs[:] = [d for d in dirs if not (cur_p / d).is_symlink()]
            for fn in files:
                fp = cur_p / fn
                if fp.name.startswith(".") or fp.suffix.lower() in INCOMPLETE_SUFFIXES:
                    continue
                try:
                    st = os.lstat(fp)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                items.append((_entry_ts(st), int(st.st_size), fp))

    items.sort(key=lambda t: t[0])  # oldest first
    removed = 0
    reclaimed = 0
    kept: list[tuple[float, int, Path]] = []
    for ts, size, fp in items:
        age = now - ts
        if age >= ttl_s and age >= MIN_PROTECT_SECONDS:
            if not dry_run:
                try:
                    fp.unlink()
                except OSError:
                    kept.append((ts, size, fp))
                    continue
            removed += 1
            reclaimed += size
        else:
            kept.append((ts, size, fp))

    total = sum(sz for _, sz, _ in kept)
    for ts, size, fp in kept:
        if total <= max_bytes:
            break
        if (now - ts) < MIN_PROTECT_SECONDS:
            continue
        if not dry_run:
            try:
                fp.unlink()
            except OSError:
                continue
        total -= size
        removed += 1
        reclaimed += size

    return {"removed": removed, "reclaimed_bytes": reclaimed, "remaining_bytes": total}


def _load_task_states(db_path: Path) -> tuple[bool, dict[str, str]]:
    """Read task id -> state map from tasks.db read-only. Returns (ok, mapping)."""
    if not db_path.exists():
        return True, {}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error:
        try:
            conn = sqlite3.connect(str(db_path), timeout=5.0)
        except sqlite3.Error:
            return False, {}
    try:
        rows = conn.execute("SELECT id, state FROM tasks").fetchall()
        return True, {str(r[0]): str(r[1]) for r in rows}
    except sqlite3.Error:
        return False, {}
    finally:
        conn.close()


def prune_hub_workdirs(
    root: Path,
    *,
    work_ttl_days: int = 3,
    orphan_ttl_days: int = 7,
    dry_run: bool = False,
    now_ts: float | None = None,
) -> dict:
    """Prune stale completed `tasks/work/<id>`, `worker/runs/*`, and `repairs/*` directories."""
    now = time.time() if now_ts is None else now_ts
    work_ttl_s = max(MIN_PROTECT_SECONDS, _clamp_int(work_ttl_days, 3, 1, 90) * 86400)
    orphan_ttl_s = max(MIN_PROTECT_SECONDS, _clamp_int(orphan_ttl_days, 7, 1, 90) * 86400)

    removed = 0
    reclaimed = 0
    skipped_active = 0
    warnings: list[str] = []

    db_path = root / "tasks" / "tasks.db"
    db_ok, states = _load_task_states(db_path)

    work_dir = root / "tasks" / "work"
    if not db_ok:
        warnings.append("tasks_db_unreadable_skipped_work_prune")
    elif work_dir.is_dir() and not work_dir.is_symlink():
        for child in list(work_dir.iterdir()):
            try:
                st = os.lstat(child)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                continue
            state = states.get(child.name)
            if state in ACTIVE_TASK_STATES:
                skipped_active += 1
                continue
            latest_ts, approx_bytes = _dir_latest_ts(child)
            age = now - latest_ts
            threshold = work_ttl_s if state in TERMINAL_TASK_STATES else orphan_ttl_s
            if age < threshold:
                continue
            if _safe_rmtree(child, work_dir, dry_run=dry_run):
                removed += 1
                reclaimed += approx_bytes

    for rel in ("worker/runs", "repairs"):
        base = root / rel
        if not base.is_dir() or base.is_symlink():
            continue
        for child in list(base.iterdir()):
            try:
                st = os.lstat(child)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                continue
            latest_ts, approx_bytes = _dir_latest_ts(child)
            if (now - latest_ts) < work_ttl_s:
                continue
            if _safe_rmtree(child, base, dry_run=dry_run):
                removed += 1
                reclaimed += approx_bytes

    return {
        "removed": removed,
        "reclaimed_bytes": reclaimed,
        "skipped_active": skipped_active,
        "warnings": warnings,
    }


def prune_old_backups(
    root: Path,
    *,
    keep_latest: int = 10,
    dry_run: bool = False,
) -> dict:
    """Keep only the newest `keep_latest` hub deploy/config backups under `root/backups`."""
    keep = _clamp_int(keep_latest, 10, 2, 200)
    bdir = root / "backups"
    if not bdir.is_dir() or bdir.is_symlink():
        return {"removed": 0, "reclaimed_bytes": 0, "kept": 0}

    entries: list[tuple[float, Path, bool]] = []
    for child in list(bdir.iterdir()):
        if not any(child.name.startswith(pref) for pref in BACKUP_PREFIXES):
            continue
        try:
            st = os.lstat(child)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode):
            continue
        is_dir = stat.S_ISDIR(st.st_mode)
        if not (is_dir or stat.S_ISREG(st.st_mode)):
            continue
        entries.append((_entry_ts(st), child, is_dir))

    entries.sort(key=lambda t: t[0], reverse=True)  # newest first
    removed = 0
    reclaimed = 0
    for _, child, is_dir in entries[keep:]:
        if is_dir:
            _, approx_bytes = _dir_latest_ts(child)
            if _safe_rmtree(child, bdir, dry_run=dry_run):
                removed += 1
                reclaimed += approx_bytes
        else:
            try:
                sz = int(os.lstat(child).st_size)
            except OSError:
                continue
            if not _is_direct_child(bdir, child):
                continue
            if not dry_run:
                try:
                    child.unlink()
                except OSError:
                    continue
            removed += 1
            reclaimed += sz
    return {"removed": removed, "reclaimed_bytes": reclaimed, "kept": min(len(entries), keep)}


def rotate_large_logs(
    root: Path,
    *,
    max_mb: int = 20,
    keep_mb: int = 2,
    dry_run: bool = False,
) -> dict:
    """Truncate oversized `logs/*.log` files in-place (preserving inode) to keep the latest tail."""
    max_mb_c = _clamp_int(max_mb, 20, 2, 500)
    keep_mb_c = _clamp_int(keep_mb, 2, 1, max(1, max_mb_c - 1))
    max_bytes = max_mb_c * 1024 * 1024
    keep_bytes = keep_mb_c * 1024 * 1024

    ldir = root / "logs"
    if not ldir.is_dir() or ldir.is_symlink():
        return {"rotated": 0, "reclaimed_bytes": 0}

    rotated = 0
    reclaimed = 0
    for child in list(ldir.iterdir()):
        if child.suffix.lower() != ".log":
            continue
        try:
            st = os.lstat(child)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or int(st.st_size) <= max_bytes:
            continue
        orig = int(st.st_size)
        if not dry_run:
            try:
                flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
                fd = os.open(str(child), flags)
                with os.fdopen(fd, "r+b") as fh:
                    fh.seek(max(0, orig - keep_bytes))
                    tail = fh.read()
                    # Align to next newline when possible for clean log lines.
                    nl = tail.find(b"\n")
                    if 0 <= nl < min(4096, len(tail) - 1):
                        tail = tail[nl + 1 :]
                    fh.seek(0)
                    fh.write(tail)
                    fh.truncate(len(tail))
                    new_sz = len(tail)
            except OSError:
                continue
        else:
            new_sz = keep_bytes
        rotated += 1
        reclaimed += max(0, orig - new_sz)
    return {"rotated": rotated, "reclaimed_bytes": reclaimed}


def _read_ram_stats() -> dict:
    """Best-effort cross-platform RAM & swap stats in GB."""
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            vals: dict[str, int] = {}
            for line in meminfo.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0].endswith(":") and parts[1].isdigit():
                    vals[parts[0][:-1]] = int(parts[1])
            mem_total = vals.get("MemTotal", 0) / (1024.0 * 1024.0)
            mem_avail = vals.get("MemAvailable", 0) / (1024.0 * 1024.0)
            swap_total = vals.get("SwapTotal", 0) / (1024.0 * 1024.0)
            swap_free = vals.get("SwapFree", 0) / (1024.0 * 1024.0)
            swap_used_pct = ((swap_total - swap_free) / swap_total * 100.0) if swap_total > 0 else 0.0
            return {
                "ram_total_gb": round(mem_total, 2),
                "ram_avail_gb": round(mem_avail, 2),
                "swap_total_gb": round(swap_total, 2),
                "swap_used_pct": round(swap_used_pct, 1),
            }
        except OSError:
            pass
    if sys.platform == "darwin":
        try:
            total_b = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, timeout=5).strip())
            vm = subprocess.check_output(["vm_stat"], text=True, timeout=5)
            m_ps = re.search(r"page size of (\d+) bytes", vm)
            page_sz = int(m_ps.group(1)) if m_ps else 16384
            pages = {}
            for ln in vm.splitlines():
                m = re.match(r"^\s*([^:]+):\s+(\d+)\.", ln)
                if m:
                    pages[m.group(1).strip()] = int(m.group(2))
            avail_pages = pages.get("Pages free", 0) + pages.get("Pages inactive", 0) + pages.get("Pages speculative", 0)
            return {
                "ram_total_gb": round(total_b / (1024.0 ** 3), 2),
                "ram_avail_gb": round(avail_pages * page_sz / (1024.0 ** 3), 2),
                "swap_total_gb": 0.0,
                "swap_used_pct": 0.0,
            }
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return {}


def check_host_resources(
    root: Path,
    *,
    min_disk_free_gb: float = 40.0,
    min_ram_avail_gb: float = 2.5,
    max_swap_used_pct: float = 80.0,
) -> dict:
    """Inspect local disk free space & RAM/swap pressure; emit sanitized warning summaries."""
    alerts: list[str] = []
    disk_info: dict = {}
    probe = root if root.exists() else Path.home()
    try:
        du = shutil.disk_usage(probe)
        free_gb = du.free / (1024.0 ** 3)
        total_gb = du.total / (1024.0 ** 3)
        used_pct = (du.used / du.total * 100.0) if du.total else 0.0
        disk_info = {
            "disk_free_gb": round(free_gb, 1),
            "disk_total_gb": round(total_gb, 1),
            "disk_used_pct": round(used_pct, 1),
        }
        if free_gb < _clamp_float(min_disk_free_gb, 40.0, 1.0, 5000.0):
            alerts.append(f"low_disk_free: {free_gb:.1f}GB < {min_disk_free_gb:.0f}GB")
    except OSError:
        pass

    ram_info = _read_ram_stats()
    if ram_info:
        avail_gb = float(ram_info.get("ram_avail_gb", 0.0))
        if avail_gb < _clamp_float(min_ram_avail_gb, 2.5, 0.2, 512.0):
            alerts.append(f"low_ram_avail: {avail_gb:.1f}GB < {min_ram_avail_gb:.1f}GB")
        swap_total = float(ram_info.get("swap_total_gb", 0.0))
        swap_pct = float(ram_info.get("swap_used_pct", 0.0))
        if swap_total >= 0.5 and swap_pct > _clamp_float(max_swap_used_pct, 80.0, 10.0, 99.0):
            alerts.append(f"high_swap_usage: {swap_pct:.0f}% > {max_swap_used_pct:.0f}%")

    return {"disk": disk_info, "memory": ram_info, "alerts": alerts}


def _emit_dedup_alerts(root: Path, alerts: list[str], *, now_ts: float | None = None) -> bool:
    if not alerts:
        return False
    now = time.time() if now_ts is None else now_ts
    state_path = root / "state" / "housekeeper-state.json"
    state: dict = {}
    if state_path.is_file():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                state = loaded
        except (OSError, ValueError):
            pass
    fp = hashlib.sha256("|".join(sorted(alerts)).encode("utf-8")).hexdigest()[:12]
    last_ts = float((state.get("emitted") or {}).get(fp) or 0.0)
    if (now - last_ts) < ALERT_COOLDOWN_SECONDS:
        return False

    cli = shutil.which("agent-autoloop")
    if cli:
        payload = json.dumps({"alerts": alerts}, ensure_ascii=False)
        try:
            subprocess.run(
                [cli, "emit", "housekeeper.alert", "--payload", payload],
                capture_output=True, text=True, timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False

    emitted = state.get("emitted") if isinstance(state.get("emitted"), dict) else {}
    emitted[fp] = round(now, 1)
    state["emitted"] = emitted
    state["updated_at"] = round(now, 1)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, state_path)
    return True


def run_housekeeping(
    *,
    root: Path | None = None,
    syncbox_dir: Path | None = None,
    cfg: dict | None = None,
    dry_run: bool = False,
    emit_alerts: bool = False,
    now_ts: float | None = None,
) -> dict:
    """Execute one full housekeeping pass (cleanup + resource health check)."""
    effective_cfg = dict(hub_config.housekeeper_config() if cfg is None else cfg)
    hub_root = hub_config.ROOT if root is None else Path(root)
    sb_dir = (
        Path(os.path.expanduser(str(effective_cfg.get("syncbox_dir") or "~/SyncBox")))
        if syncbox_dir is None
        else Path(syncbox_dir)
    )

    incomplete = prune_incomplete_downloads(
        sb_dir,
        ttl_hours=effective_cfg.get("incomplete_download_ttl_hours", 24),
        dry_run=dry_run,
        now_ts=now_ts,
    )
    trash = prune_syncbox_trash(
        sb_dir,
        ttl_days=effective_cfg.get("stversions_ttl_days", 7),
        dry_run=dry_run,
        now_ts=now_ts,
    )
    staging = prune_syncbox_staging(
        sb_dir,
        ttl_days=effective_cfg.get("syncbox_downloads_ttl_days", 14),
        max_mb=effective_cfg.get("syncbox_downloads_max_mb", 500),
        dry_run=dry_run,
        now_ts=now_ts,
    )
    workdirs = prune_hub_workdirs(
        hub_root,
        work_ttl_days=effective_cfg.get("work_dir_ttl_days", 3),
        orphan_ttl_days=effective_cfg.get("orphan_dir_ttl_days", 7),
        dry_run=dry_run,
        now_ts=now_ts,
    )
    backups = prune_old_backups(
        hub_root,
        keep_latest=effective_cfg.get("keep_backups", 10),
        dry_run=dry_run,
    )
    logs = rotate_large_logs(
        hub_root,
        max_mb=effective_cfg.get("log_max_mb", 20),
        keep_mb=effective_cfg.get("log_keep_mb", 2),
        dry_run=dry_run,
    )
    resources = check_host_resources(
        hub_root,
        min_disk_free_gb=float(effective_cfg.get("min_disk_free_gb", 40)),
        min_ram_avail_gb=float(effective_cfg.get("min_ram_avail_gb", 2.5)),
        max_swap_used_pct=float(effective_cfg.get("max_swap_used_pct", 80)),
    )

    total_reclaimed = (
        incomplete["reclaimed_bytes"]
        + trash["reclaimed_bytes"]
        + staging["reclaimed_bytes"]
        + workdirs["reclaimed_bytes"]
        + backups["reclaimed_bytes"]
        + logs["reclaimed_bytes"]
    )
    emitted = False
    if emit_alerts and not dry_run and resources["alerts"]:
        emitted = _emit_dedup_alerts(hub_root, resources["alerts"], now_ts=now_ts)

    return {
        "ok": True,
        "dry_run": dry_run,
        "reclaimed_mb": round(total_reclaimed / (1024.0 * 1024.0), 2),
        "incomplete_downloads": incomplete,
        "syncbox_trash": trash,
        "syncbox_staging": staging,
        "hub_workdirs": workdirs,
        "backups": backups,
        "logs": logs,
        "resources": resources,
        "alert_emitted": emitted,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Autoloop Hub storage, log & memory housekeeper.")
    ap.add_argument("--dry-run", action="store_true", help="Report what would be cleaned without deleting.")
    ap.add_argument("--emit-alerts", action="store_true", help="Emit deduplicated resource alerts if thresholds trip.")
    ap.add_argument("--json", action="store_true", help="Print compact JSON output.")
    args = ap.parse_args(argv)
    res = run_housekeeping(dry_run=args.dry_run, emit_alerts=args.emit_alerts)
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
