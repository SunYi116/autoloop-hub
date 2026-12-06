#!/usr/bin/env python3
"""合规的同账号 Codex 限额到点自动续跑（零 Token 巡检，绝不换号、不解封非限额故障）。"""
import os
import datetime as dt
import json
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
import hub_config

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        TZ = ZoneInfo("Asia/Shanghai")
    except ZoneInfoNotFoundError:
        TZ = dt.timezone(dt.timedelta(hours=8))
except Exception:
    TZ = dt.timezone(dt.timedelta(hours=8))

ROOT = hub_config.ROOT
DB_PATH = ROOT / "tasks" / "tasks.db"
WORK_ROOT = ROOT / "tasks" / "work"
LOG_FILE = ROOT / "logs" / "quota-resume.jsonl"
GH = hub_config.resolve_cmd("gh", fallback="~/.local/bin/gh")
REPO = hub_config.get_default_repo()

LIMIT_RE = re.compile(r"(usage limit|rate limit|用量限制|try again at)", re.I)
TIME_RE = re.compile(r"try again at\s+(\d{1,2}):(\d{2})(?:\s*(AM|PM))?", re.I)


def find_limit_evidence(task_id: str, error_text: str):
    """返回 (is_limit_error, resume_epoch_seconds, detail)。"""
    folder = WORK_ROOT / task_id
    candidates = []
    if folder.exists():
        for pattern in ("model-*.stdout", "codex-review-*.stdout", "failure-*.log"):
            candidates.extend(folder.glob(pattern))
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)

    matched_text = ""
    ref_mtime = time.time()
    for p in candidates[:4]:
        try:
            tail = p.read_text(encoding="utf-8", errors="replace")[-3000:]
        except OSError:
            continue
        if LIMIT_RE.search(tail):
            matched_text = tail
            ref_mtime = p.stat().st_mtime
            break

    if not matched_text and LIMIT_RE.search(error_text or ""):
        matched_text = error_text
        if candidates:
            ref_mtime = candidates[0].stat().st_mtime

    if not matched_text:
        return False, None, ""

    m = TIME_RE.search(matched_text)
    if m:
        hour = int(m.group(1))
        minute = int(m.group(2))
        ampm = (m.group(3) or "").upper()
        if ampm == "PM" and hour != 12:
            hour += 12
        elif ampm == "AM" and hour == 12:
            hour = 0
        ref_dt = dt.datetime.fromtimestamp(ref_mtime, tz=TZ)
        target = ref_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= ref_dt:
            target += dt.timedelta(days=1)
        # 额外加 3 分钟缓冲，避免刚到点边界再次撞限额
        resume_ts = target.timestamp() + 180
        return True, resume_ts, f"parsed reset {target.strftime('%Y-%m-%d %H:%M %Z')} +3m buffer"

    # 若未给出精确时间，默认保守等待 3 小时
    return True, ref_mtime + 3 * 3600, "fallback +3h from limit mtime"


def main():
    if not DB_PATH.exists():
        return 0
    sys.path.insert(0, str(ROOT / "bin"))
    import tasks

    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    now_ts = time.time()
    resumed_ids = []
    waiting = []

    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute("SELECT id, state, error, result FROM tasks WHERE state='blocked'").fetchall()
        for row in rows:
            tid = row["id"]
            try:
                res_meta = json.loads(row["result"] or "{}")
            except ValueError:
                res_meta = {}
            diag = res_meta.get("diagnosis") or {}
            current_reason = f"{row['error'] or ''} {diag.get('kind') or ''} {diag.get('summary') or ''}"
            if not (diag.get("kind") in ("quota", "rate_limit", "usage_limit") or LIMIT_RE.search(current_reason)):
                continue
            is_limit, resume_ts, detail = find_limit_evidence(tid, row["error"] or "")
            if not is_limit:
                continue
            if now_ts < resume_ts:
                wait_min = int((resume_ts - now_ts) / 60) + 1
                waiting.append(f"{tid}(wait ~{wait_min}m)")
                continue

            with db:
                db.execute("BEGIN IMMEDIATE")
                cur = db.execute("SELECT state, result FROM tasks WHERE id=?", (tid,)).fetchone()
                if not cur or cur["state"] != "blocked":
                    continue
                res = json.loads(cur["result"] or "{}")
                cand_path = WORK_ROOT / tid / "candidate.json"
                if cand_path.exists():
                    try:
                        res["head"] = json.loads(cand_path.read_text(encoding="utf-8")).get("sha", res.get("head"))
                    except Exception:
                        pass
                res.pop("diagnosis", None)
                db.execute(
                    "UPDATE tasks SET state=?, error=?, updated=?, result=? WHERE id=?",
                    ("ready", "", tasks.now(), json.dumps(res, ensure_ascii=False), tid),
                )
                db.execute(
                    "INSERT INTO history(task, at, state, detail) VALUES(?,?,?,?)",
                    (tid, tasks.now(), "ready", f"Codex 限额窗口已重置（{detail}），同账号自动续跑"),
                )
            tasks.write_handoff(db, tid)
            resumed_ids.append(tid)
    finally:
        db.close()

    # 若本轮有任务因限额窗口重置而自动续跑，顺带唤醒带 deliver 标签且 delivery 失败的 OPEN PR
    refreshed_prs = []
    if resumed_ids and (Path(GH).exists() or hub_config.resolve_cmd("gh") != "gh"):
        r = subprocess.run(
            [GH, "pr", "list", "--repo", REPO, "--state", "open", "--label", "deliver",
             "--json", "number,statusCheckRollup"],
            text=True, encoding="utf-8", capture_output=True, timeout=20,
        )
        if r.returncode == 0 and r.stdout.strip():
            for pr in json.loads(r.stdout):
                checks = pr.get("statusCheckRollup") or []
                deliv = [c for c in checks if (c.get("context") or c.get("name")) == "delivery"]
                if deliv and (deliv[-1].get("state") or deliv[-1].get("conclusion")) == "FAILURE":
                    num = str(pr["number"])
                    rm_r = subprocess.run([GH, "pr", "edit", num, "--repo", REPO, "--remove-label", "deliver"],
                                          capture_output=True, text=True, encoding="utf-8", timeout=20)
                    if rm_r.returncode == 0:
                        add_r = subprocess.run([GH, "pr", "edit", num, "--repo", REPO, "--add-label", "deliver"],
                                               capture_output=True, text=True, encoding="utf-8", timeout=20)
                        if add_r.returncode == 0:
                            refreshed_prs.append(int(num))
                        else:
                            print(f"[cron_quota_resume] WARN re-adding deliver label failed for PR #{num}: {add_r.stderr.strip()}", file=sys.stderr)

    if resumed_ids or waiting:
        rec = {
            "ts": dt.datetime.now(TZ).isoformat(timespec="seconds"),
            "resumed_tasks": resumed_ids,
            "refreshed_prs": refreshed_prs,
            "waiting": waiting,
        }
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        print("[quota_resume]", json.dumps(rec, ensure_ascii=False))
    else:
        print("[quota_resume] IDLE (no quota-blocked tasks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
