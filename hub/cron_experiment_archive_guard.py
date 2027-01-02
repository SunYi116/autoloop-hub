#!/usr/bin/env python3
"""Zero-token cron: detect finished local GPU experiments (*DONE* under ~/work/*/results/),
create verified read-only snapshots of JSONL/JSON outputs under ~/.agent-autoloop/backups/experiments/,
and emit a one-shot alert if an experiment finished >15 min ago without being archived."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import time

HOME = Path.home()
ROOT = Path(os.environ.get("AUTOLOOP_HUB_HOME") or (HOME / ".agent-autoloop")).expanduser()
WORK_DIR = Path(os.environ.get("AUTOLOOP_WORK_DIR") or (HOME / "work")).expanduser()
BACKUP_ROOT = ROOT / "backups" / "experiments"
STATE_PATH = ROOT / "state" / "experiment_archive_guard.json"
LOG_PATH = ROOT / "logs" / "unarchived-experiments.log"
GRACE_SECONDS = int(os.environ.get("AUTOLOOP_ARCHIVE_GRACE_SECONDS") or 900)


def resolve_cli_path() -> Path | None:
    env_bin = os.environ.get("AUTOLOOP_BIN")
    if env_bin and Path(env_bin).exists():
        return Path(env_bin)
    found = shutil.which("agent-autoloop")
    if found:
        return Path(found)
    default_cli = HOME / ".local" / "bin" / "agent-autoloop"
    return default_cli if default_cli.exists() else None


def load_state(state_path: Path = STATE_PATH) -> dict:
    if state_path.exists():
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("backed_up", {})
                data.setdefault("alerted", {})
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {"backed_up": {}, "alerted": {}}


def save_state(state: dict, state_path: Path = STATE_PATH) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(state_path)


def _atomic_readonly_copy(src: Path, dst: Path) -> None:
    """Atomically copy ``src`` to ``dst``, verify byte length, and mark read-only."""
    src_size = src.stat().st_size
    if dst.exists() and dst.stat().st_size == src_size:
        os.chmod(dst, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        return
    tmp = dst.with_name(f".{dst.name}.tmp.{os.getpid()}")
    try:
        shutil.copy2(src, tmp)
        if tmp.stat().st_size != src_size:
            raise OSError(f"incomplete snapshot copy for {src.name}")
        if dst.exists():
            os.chmod(dst, stat.S_IRUSR | stat.S_IWUSR)
        tmp.replace(dst)
        os.chmod(dst, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def run_guard(
    work_dir: Path = WORK_DIR,
    backup_root: Path = BACKUP_ROOT,
    state_path: Path = STATE_PATH,
    log_path: Path = LOG_PATH,
    cli_path: Path | None = None,
    grace_seconds: int = GRACE_SECONDS,
    dry_run: bool = False,
    now: float | None = None,
    runner=subprocess.run,
) -> dict:
    ts = time.time() if now is None else float(now)
    utc_now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
    state = load_state(state_path)
    resolved_cli = resolve_cli_path() if cli_path is None else cli_path
    found_new: list[tuple[str, int, int]] = []
    newly_alerted: list[str] = []

    if not work_dir.is_dir():
        return {"tracked": len(state["backed_up"]), "newly_backed_up": found_new, "newly_alerted": newly_alerted}

    for done_file in sorted(work_dir.glob("*/results/*DONE*")):
        if not done_file.is_file():
            continue
        age_s = ts - done_file.stat().st_mtime
        if age_s < grace_seconds:
            continue
        run_dir = done_file.parent.parent
        key = f"{run_dir.name}/{done_file.name}"
        res_dir = done_file.parent
        jsonls = sorted(res_dir.glob("*.jsonl"))
        jsons = sorted(res_dir.glob("*.json"))
        if not jsonls and not jsons:
            continue

        # 1. Create a verified, read-only per-DONE snapshot if not already backed up
        if key not in state["backed_up"]:
            dst = backup_root / f"{run_dir.name}__{done_file.stem}"
            artifacts = jsonls + jsons + [done_file]
            if not dry_run:
                dst.mkdir(parents=True, exist_ok=True)
                for f in artifacts:
                    _atomic_readonly_copy(f, dst / f.name)
            total_rows = sum(
                sum(1 for ln in f.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip())
                for f in jsonls
            )
            state["backed_up"][key] = {
                "backed_up_at_utc": utc_now,
                "jsonl_files": len(jsonls),
                "json_files": len(jsons),
                "total_rows": total_rows,
                "backup_dir": str(dst),
            }
            if not dry_run:
                save_state(state, state_path)
            found_new.append((key, len(jsonls) + len(jsons), total_rows))

        # 2. Emit one-shot reminder if not yet alerted (retry next tick if emit fails)
        if key not in state["alerted"] and not dry_run:
            info = state["backed_up"][key]
            msg = (
                f"实验已完赛并自动备份，待核对上传 PR：{key}"
                f"（{info['jsonl_files']} 个 JSONL / {info.get('json_files', 0)} 个 JSON，共 {info['total_rows']} 条记录）"
            )
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as lf:
                lf.write(f"[{utc_now}] {msg}\n")
            emit_ok = True
            if resolved_cli is not None and resolved_cli.exists():
                try:
                    res = runner(
                        [
                            str(resolved_cli),
                            "emit",
                            "experiment.unarchived",
                            "--subject",
                            key,
                            "--summary",
                            msg[:200],
                        ],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=30,
                    )
                    emit_ok = (res.returncode == 0)
                except (OSError, subprocess.TimeoutExpired):
                    emit_ok = False
            if emit_ok:
                state["alerted"][key] = utc_now
                save_state(state, state_path)
                newly_alerted.append(key)

    print(f"ARCHIVE_GUARD_OK tracked={len(state['backed_up'])} newly_backed_up={len(found_new)}")
    for k, nf, nr in found_new:
        print(f"  + {k}: {nf} result files, {nr} jsonl rows")
    return {"tracked": len(state["backed_up"]), "newly_backed_up": found_new, "newly_alerted": newly_alerted}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    dry_run = "--dry-run" in args
    run_guard(dry_run=dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
