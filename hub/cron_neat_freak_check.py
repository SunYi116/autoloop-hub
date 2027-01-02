#!/usr/bin/env python3
"""周日自动 neat-freak 零 Token 巡检：检查三端规则同步、共享记忆时效/失效路径预筛、临时备份残留；仅异常发告警。"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

ROOT = Path(os.environ.get("AUTOLOOP_HUB_HOME") or (Path.home() / ".agent-autoloop"))
LOG_FILE = ROOT / "logs" / "neat-freak-check.jsonl"
# Meditate early-exit gate (inspired by poteto/brainmaxxing): skip low-noise drift summaries unless >= 3 actionable items.
MEDITATE_MIN_FINDINGS = 3
REPO_PATH_REF_RE = re.compile(
    r"`((?:hub|scripts|memory|collab|configs|docs|src|bench|tests|ops|skills)/[A-Za-z0-9._/-]+\.(?:py|ts|js|json|md|sh|yml|yaml))`"
)
BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*+]\s+|\d+\.\s+)")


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


def audit_memory_sources(sm_dir: Path, repo_roots: list[Path] | None = None) -> list[dict]:
    """Zero-token pre-audit of shared-memory markdown files (integrity, bloat, duplicate bullets, stale repo paths)."""
    findings: list[dict] = []
    if not sm_dir.is_dir():
        return findings
    valid_roots = [p for p in (repo_roots or []) if p.is_dir()]
    for md in sorted(sm_dir.glob("*.md")):
        try:
            raw = md.read_bytes()
        except OSError as exc:
            findings.append({"kind": "read_error", "severity": "critical", "file": md.name, "detail": f"无法读取共享记忆文件 {md.name}: {exc}"})
            continue
        if len(raw.strip()) == 0:
            findings.append({"kind": "empty_file", "severity": "critical", "file": md.name, "detail": f"共享记忆文件为空（0 字节）：{md.name}，请立即从备份恢复"})
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            findings.append({"kind": "encoding_error", "severity": "critical", "file": md.name, "detail": f"共享记忆文件编码损坏：{md.name}"})
            continue

        lines = text.splitlines()
        non_empty = [ln for ln in lines if ln.strip()]
        if md.name == "profile.md" and len(non_empty) > 40:
            findings.append({
                "kind": "bloat",
                "severity": "actionable",
                "file": md.name,
                "detail": f"profile.md 已达 {len(non_empty)} 行（超过 40 行建议上限），建议蒸馏合并",
            })

        seen_bullets: set[str] = set()
        for ln in non_empty:
            if not BULLET_PREFIX_RE.match(ln):
                continue
            norm = " ".join(BULLET_PREFIX_RE.sub("", ln).split()).lower()
            if len(norm) < 12:
                continue
            if norm in seen_bullets:
                findings.append({
                    "kind": "duplicate_bullet",
                    "severity": "actionable",
                    "file": md.name,
                    "detail": f"{md.name} 存在重复条目：{norm[:70]}",
                })
            else:
                seen_bullets.add(norm)

        if valid_roots:
            seen_refs: set[str] = set()
            for match in REPO_PATH_REF_RE.finditer(text):
                rel_ref = match.group(1)
                if rel_ref in seen_refs:
                    continue
                seen_refs.add(rel_ref)
                if not any((repo_root / rel_ref).exists() for repo_root in valid_roots):
                    findings.append({
                        "kind": "stale_path",
                        "severity": "actionable",
                        "file": md.name,
                        "detail": f"{md.name} 引用了已不存在的仓库路径：`{rel_ref}`",
                    })
    return findings


def _discover_verify_repos(root: Path) -> list[Path]:
    verify_dir = root / "verify-repo"
    if not verify_dir.is_dir():
        return []
    return sorted(p for p in verify_dir.iterdir() if p.is_dir() and (p / ".git").exists())


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Zero-token neat-freak & meditate memory pre-audit check.")
    ap.add_argument("--post-merge", action="store_true", help="Run only every 3rd merged PR")
    ap.add_argument("--audit-memory", action="store_true", help="Run standalone memory source audit and exit")
    ap.add_argument("--repo-root", action="append", default=[], help="Optional repository root(s) for stale-path verification")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON for --audit-memory")
    args = ap.parse_args(argv)

    if args.audit_memory:
        roots = [Path(p) for p in args.repo_root] if args.repo_root else _discover_verify_repos(ROOT)
        findings = audit_memory_sources(ROOT / "shared-memory" / "source", roots)
        actionable = [f for f in findings if f["severity"] == "actionable"]
        critical = [f for f in findings if f["severity"] == "critical"]
        payload = {
            "ok": len(critical) == 0 and len(actionable) < MEDITATE_MIN_FINDINGS,
            "meditate_recommended": len(actionable) >= MEDITATE_MIN_FINDINGS,
            "meditate_threshold": MEDITATE_MIN_FINDINGS,
            "critical_count": len(critical),
            "actionable_count": len(actionable),
            "findings": findings,
        }
        if args.as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            if not findings:
                print("[memory_audit] CLEAN (0 findings)")
            else:
                print(
                    f"[memory_audit] critical={len(critical)} actionable={len(actionable)} "
                    f"(meditate_threshold={MEDITATE_MIN_FINDINGS}, recommend={payload['meditate_recommended']})"
                )
                for item in findings:
                    print(f"  - [{item['severity']}/{item['kind']}] {item['detail']}")
        return 0 if payload["ok"] else 1

    if args.post_merge and not _should_run_post_merge():
        return 0
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    issues = []

    # 1. Check 3-model rules sync status
    sync_script = ROOT / "bin" / "sync_agent_rules.py"
    if sync_script.exists():
        r = subprocess.run([sys.executable, str(sync_script), "--check"], text=True, encoding="utf-8", errors="replace", capture_output=True)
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
    if (ROOT / "bin").is_dir():
        for p in (ROOT / "bin").glob("*.bak-*"):
            if (time.time() - p.stat().st_mtime) / 86400.0 > 14:
                old_baks.append(p.name)
    if old_baks:
        issues.append(f"bin/ 存在超过 14 天的历史备份文件：{', '.join(old_baks[:5])}")

    # 4. Check blocked tasks stuck in tasks.db
    db_path = ROOT / "tasks" / "tasks.db"
    if db_path.exists():
        import sqlite3
        conn = sqlite3.connect(str(db_path))
        blocked = conn.execute("SELECT id FROM tasks WHERE state='blocked'").fetchall()
        conn.close()
        if blocked:
            issues.append(f"tasks.db 存在 {len(blocked)} 条 blocked 任务：{', '.join(r[0] for r in blocked[:5])}")

    # 5. Zero-token meditate pre-audit of shared-memory source files
    repo_roots = [Path(p) for p in args.repo_root] if args.repo_root else _discover_verify_repos(ROOT)
    mem_findings = audit_memory_sources(ROOT / "shared-memory" / "source", repo_roots)
    for item in mem_findings:
        if item["severity"] == "critical" or item["kind"] == "bloat":
            issues.append(item["detail"])
    non_bloat_actionable = [f for f in mem_findings if f["severity"] == "actionable" and f["kind"] != "bloat"]
    if len(non_bloat_actionable) >= MEDITATE_MIN_FINDINGS:
        sample = "；".join(f["detail"] for f in non_bloat_actionable[:3])
        issues.append(f"记忆预审发现 {len(non_bloat_actionable)} 条过时/重复漂移（达 meditate 蒸馏阈值 {MEDITATE_MIN_FINDINGS}）：{sample}")

    # 6. Check stale placeholder model refs in routing_policy.json
    pol_p = ROOT / "routing_policy.json"
    if pol_p.exists() and "gemini-2.5-pro" in pol_p.read_text(encoding="utf-8", errors="ignore"):
        issues.append("routing_policy.json 仍含旧占位模型名 gemini-2.5-pro，请改为 agy-neon")

    # 7. Auto-enqueue weekly README.md docs-sync task if >= 3 new commits since last sync
    enqueued_docs_task = None
    try:
        import hub_config
        default_repo = hub_config.get_default_repo()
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
                    sys.path.insert(0, str(ROOT / "bin"))
                    import tasks
                    conn = tasks.connect()
                    safe_repo_slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", repo_name).strip("-") or "repo"
                    prefix = f"{safe_repo_slug}-weekly-docs-sync-"
                    active = conn.execute("SELECT id FROM tasks WHERE id LIKE ? AND state IN ('ready','running','review','blocked')", (prefix + "%",)).fetchone()
                    if not active:
                        tid = prefix + time.strftime("%Y%m%d")
                        if conn.execute("SELECT 1 FROM tasks WHERE id=?", (tid,)).fetchone():
                            tid = f"{tid}-{head_sha[:6]}"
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
                        try:
                            tasks.add(conn, task_obj, source="weekly-neat-freak")
                            sync_state.write_text(head_sha + "\n", encoding="utf-8")
                            enqueued_docs_task = tid
                        except ValueError as exc:
                            issues.append(f"周度文档对齐入队失败：{str(exc)[:120]}")
                    conn.close()

    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "ok": len(issues) == 0,
        "issues": issues,
        "memory_audit_count": len(mem_findings),
        "enqueued_docs_task": enqueued_docs_task,
    }
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")

    if issues:
        cli = Path("~/.local/bin/agent-autoloop").expanduser()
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
