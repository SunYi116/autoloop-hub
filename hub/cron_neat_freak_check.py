#!/usr/bin/env python3
"""周日自动 neat-freak 零 Token 巡检：检查三端规则同步、共享记忆时效、临时备份残留；仅异常发告警。"""
import json
import subprocess
import time
from pathlib import Path

ROOT = Path.home() / ".agent-autoloop"
LOG_FILE = ROOT / "logs" / "neat-freak-check.jsonl"


def _should_run_post_merge() -> bool:
    counter_p = ROOT / "logs" / "neat-freak-merge-counter.json"
    counter_p.parent.mkdir(parents=True, exist_ok=True)
    cnt = 0
    if counter_p.exists():
        try:
            cnt = int(json.loads(counter_p.read_text(encoding="utf-8")).get("merged", 0))
        except Exception:
            cnt = 0
    cnt += 1
    counter_p.write_text(json.dumps({"merged": cnt, "updated_at": time.time()}) + "\n", encoding="utf-8")
    return (cnt % 3) == 0


def main():
    import sys as _sys
    if "--post-merge" in _sys.argv and not _should_run_post_merge():
        return
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    issues = []

    # 1. Check 3-model rules sync status
    sync_script = ROOT / "bin" / "sync_agent_rules.py"
    if sync_script.exists():
        r = subprocess.run(["python3", str(sync_script), "--check"], text=True, capture_output=True)
        if r.returncode != 0:
            issues.append("三端规则失同步：" + (r.stdout + r.stderr).strip()[:200])

    # 2. Check shared memory freshness (> 10 days stale)
    mem_file = ROOT / "memory" / "current.json"
    if mem_file.exists():
        age_days = (time.time() - mem_file.stat().st_mtime) / 86400.0
        if age_days > 10:
            issues.append(f"共享记忆 current.json 已 {age_days:.1f} 天未更新，建议运行 publish_shared_memory.py")

    # 3. Check stale *.bak-* files older than 14 days in bin/
    old_baks = []
    for p in (ROOT / "bin").glob("*.bak-*"):
        if (time.time() - p.stat().st_mtime) / 86400.0 > 14:
            old_baks.append(p.name)
    if old_baks:
        issues.append(f"bin/ 存在超过 14 天的历史备份文件：{', '.join(old_baks[:5])}")

    # 4. Check blocked tasks stuck > 24h in tasks.db
    db_path = ROOT / "tasks" / "tasks.db"
    if db_path.exists():
        import sqlite3
        conn = sqlite3.connect(str(db_path))
        blocked = conn.execute("SELECT id FROM tasks WHERE state='blocked'").fetchall()
        conn.close()
        if blocked:
            issues.append(f"tasks.db 存在 {len(blocked)} 条 blocked 任务：{', '.join(r[0] for r in blocked[:5])}")

    # 5. Check profile.md size (keep concise <= 40 non-empty lines)
    prof_path = ROOT / "shared-memory" / "source" / "profile.md"
    if prof_path.exists():
        non_empty = [ln for ln in prof_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if len(non_empty) > 40:
            issues.append(f"profile.md 已达 {len(non_empty)} 行（超过 40 行建议上限），建议蒸馏合并")

    # 6. Auto-enqueue weekly README.md docs-sync task if >= 3 new commits since last sync
    enqueued_docs_task = None
    try:
        import hub_config
        default_repo = hub_config.default_repo()
    except Exception:
        default_repo = os.environ.get("AUTOLOOP_DEFAULT_REPO", "")
    repo_name = default_repo.split("/")[-1] if "/" in default_repo and "<your-" not in default_repo else ""
    mirror = ROOT / "verify-repo" / repo_name if repo_name else Path("/nonexistent")
    sync_state = ROOT / "state" / "last_docs_sync_sha.txt"
    if repo_name and (mirror / ".git").exists() and db_path.exists():
        head_r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=mirror, text=True, capture_output=True)
        head_sha = head_r.stdout.strip()
        if head_sha:
            if not sync_state.exists():
                sync_state.parent.mkdir(parents=True, exist_ok=True)
                sync_state.write_text(head_sha + "\n", encoding="utf-8")
            else:
                last_sync = sync_state.read_text(encoding="utf-8").strip()
                cnt_r = subprocess.run(["git", "rev-list", "--count", f"{last_sync}..{head_sha}"], cwd=mirror, text=True, capture_output=True)
                new_commits = int(cnt_r.stdout.strip()) if cnt_r.returncode == 0 and cnt_r.stdout.strip().isdigit() else 0
                if new_commits >= 3:
                    import sqlite3, sys
                    sys.path.insert(0, str(ROOT / "bin"))
                    import tasks
                    conn = sqlite3.connect(str(db_path))
                    prefix = f"{repo_name}-weekly-docs-sync-"
                    active = conn.execute("SELECT id FROM tasks WHERE id LIKE ? AND state IN ('ready','running','review','blocked')", (prefix + "%",)).fetchone()
                    if not active:
                        tid = prefix + time.strftime("%Y%m%d")
                        task_obj = {
                            "id": tid,
                            "title": f"{repo_name}｜周度文档对齐（README 与项目文档，{new_commits} 项新合入）",
                            "repo": default_repo,
                            "kind": "develop",
                            "priority": 3,
                            "dependencies": [],
                            "goal": (
                                f"自上次文档同步（{last_sync[:10]}）以来 main 新增了 {new_commits} 个提交（至 {head_sha[:10]}）。"
                                "请按 neat-freak 原则，以当前 main 代码与已合入功能为准，就地更新 README.md 与项目文档中的过期状态与命令入口，删去已完成中间态，避免冗长追加。"
                                "严格禁止修改代码逻辑或受保护文件，严禁暴露内网 IP、私有主机名或本机绝对路径。"
                            ),
                            "acceptance": "1. 仓库校验命令全绿；2. 仅改动文档文件（*.md），且所有提及脚本/路径在仓库真实存在；3. 无敏感信息或红线违例。",
                        }
                        tasks.add(conn, task_obj, source="weekly-neat-freak")
                        sync_state.write_text(head_sha + "\n", encoding="utf-8")
                        enqueued_docs_task = tid
                    conn.close()

    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "ok": len(issues) == 0,
        "issues": issues,
        "enqueued_docs_task": enqueued_docs_task,
    }
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


    # 5. Check 0-byte or corrupted UTF-8 shared-memory source files
    sm_dir = ROOT / "shared-memory" / "source"
    if sm_dir.exists():
        for md in sorted(sm_dir.glob("*.md")):
            try:
                raw = md.read_bytes()
                if len(raw.strip()) == 0:
                    issues.append(f"共享记忆文件为空（0 字节）：{md.name}，请立即从备份恢复")
                else:
                    raw.decode("utf-8")
            except UnicodeDecodeError:
                issues.append(f"共享记忆文件编码损坏：{md.name}")

    # 6. Check stale placeholder model refs in routing_policy.json
    pol_p = ROOT / "routing_policy.json"
    if pol_p.exists() and "gemini-2.5-pro" in pol_p.read_text(encoding="utf-8", errors="ignore"):
        issues.append("routing_policy.json 仍含旧占位模型名 gemini-2.5-pro，请改为 agy-neon")

    if issues:
        cli = Path("~/.local/bin/agent-autoloop")
        summary = "；".join(issues)
        if cli.exists():
            payload = json.dumps({
                "source": "weekly-neat-freak",
                "type": "neat_freak.drift",
                "subject": "weekly-neat-freak",
                "summary": f"周日 neat-freak 巡检发现 {len(issues)} 项漂移：{summary[:220]}",
            }, ensure_ascii=False)
            subprocess.run([str(cli), "emit", "--json", payload], capture_output=True, text=True)
        print("[neat_freak_check] DRIFT:", summary)
        return 1

    print("[neat_freak_check] CLEAN (0 issues)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
