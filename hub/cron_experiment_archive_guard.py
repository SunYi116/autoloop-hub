#!/usr/bin/env python3
"""Zero-token cron: detect finished local GPU experiments (*DONE* under ~/work/*/results/),
snapshot JSONL/JSON outputs to ~/.agent-autoloop/backups/experiments/ so results are never lost,
and emit a one-shot alert if an experiment finished >15 min ago without being archived."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

HOME = Path.home()
ROOT = Path(os.environ.get("AUTOLOOP_HUB_HOME") or (HOME / ".agent-autoloop")).expanduser()
WORK_DIR = Path(os.environ.get("AUTOLOOP_WORK_DIR") or (HOME / "work")).expanduser()
BACKUP_ROOT = ROOT / "backups" / "experiments"
STATE_PATH = ROOT / "state" / "experiment_archive_guard.json"
LOG_PATH = ROOT / "logs" / "unarchived-experiments.log"
CLI = HOME / ".local" / "bin" / "agent-autoloop"
GRACE_SECONDS = int(os.environ.get("AUTOLOOP_ARCHIVE_GRACE_SECONDS") or 900)


def load_state(state_path: Path = STATE_PATH) -> dict:
    if state_path.exists():
        return json.loads(state_path.read_text(encoding="utf-8"))
    return {"backed_up": {}, "alerted": {}}


def save_state(state: dict, state_path: Path = STATE_PATH) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(state_path)


def run_guard(
    work_dir: Path = WORK_DIR,
    backup_root: Path = BACKUP_ROOT,
    state_path: Path = STATE_PATH,
    log_path: Path = LOG_PATH,
    cli_path: Path = CLI,
    grace_seconds: int = GRACE_SECONDS,
    dry_run: bool = False,
    now: float | None = None,
    runner=subprocess.run,
) -> dict:
    ts = time.time() if now is None else float(now)
    utc_now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
    state = load_state(state_path)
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
        if not jsonls:
            continue

        # 1. Create an immutable local backup snapshot if not already backed up
        if key not in state["backed_up"]:
            dst = backup_root / run_dir.name
            if not dry_run:
                dst.mkdir(parents=True, exist_ok=True)
                for f in list(res_dir.glob("*.jsonl")) + list(res_dir.glob("*.json")) + [done_file]:
                    target = dst / f.name
                    if not target.exists():
                        shutil.copy2(f, target)
            total_rows = sum(
                sum(1 for ln in f.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip())
                for f in jsonls
            )
            state["backed_up"][key] = {
                "backed_up_at_utc": utc_now,
                "jsonl_files": len(jsonls),
                "total_rows": total_rows,
                "backup_dir": str(dst),
            }
            found_new.append((key, len(jsonls), total_rows))

        # 2. Emit one-shot reminder if not yet alerted
        if key not in state["alerted"] and not dry_run:
            info = state["backed_up"][key]
            msg = f"实验已完赛并自动备份，待核对上传 PR：{key}（{info['jsonl_files']} 个 JSONL，共 {info['total_rows']} 条记录）"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as lf:
                lf.write(f"[{utc_now}] {msg}\n")
            if cli_path.exists():
                payload = json.dumps(
                    {
                        "source": "experiment-archive-guard",
                        "type": "experiment.unarchived",
                        "subject": key,
                        "summary": msg,
                    },
                    ensure_ascii=False,
                )
                runner([str(cli_path), "emit", "--json", payload], capture_output=True, text=True)
            state["alerted"][key] = utc_now
            newly_alerted.append(key)

    if not dry_run:
        save_state(state, state_path)
    print(f"ARCHIVE_GUARD_OK tracked={len(state['backed_up'])} newly_backed_up={len(found_new)}")
    for k, nf, nr in found_new:
        print(f"  + {k}: {nf} jsonl, {nr} rows")
    return {"tracked": len(state["backed_up"]), "newly_backed_up": found_new, "newly_alerted": newly_alerted}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    dry_run = "--dry-run" in args
    run_guard(dry_run=dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
