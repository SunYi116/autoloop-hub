#!/usr/bin/env python3
"""PR 合入 main 后自动发布（同步本机验证镜像）& 线上核实（零 Token 巡检，支持 Windows / macOS / Linux）。"""
from __future__ import annotations
import hashlib
import json
import shlex
import subprocess
import sys
import time
from pathlib import Path

import hub_config

ROOT = hub_config.ROOT
REPO = hub_config.get_default_repo()
POLICY = hub_config.get_repo_policy(REPO)
REPO_SLUG = REPO.replace("/", "__")
STATE_FILE = ROOT / "state" / f"last_verified_main_sha_{REPO_SLUG}.txt"
LOG_FILE = ROOT / "logs" / "post-merge-verify.jsonl"
ALERT_STATE = ROOT / "state" / f"last_alerted_main_{REPO_SLUG}.json"
MIRROR = ROOT / "verify-repo" / REPO_SLUG
GH = hub_config.resolve_cmd("gh", fallback="~/.local/bin/gh")
GIT = hub_config.resolve_cmd("git")
AUTOLOOP = hub_config.resolve_cmd("agent-autoloop", env_var="AUTOLOOP_BIN", fallback="~/.local/bin/agent-autoloop")


def run(cmd, cwd=None, timeout=300):
    return subprocess.run(cmd, cwd=cwd, text=True, encoding="utf-8", capture_output=True, timeout=timeout, **hub_config.subprocess_kwargs())


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def redline_failures(mirror: Path, policy: dict) -> list[str]:
    """Redline guards for a checked-out main.

    forbidden_files: must never exist on main (supports both literal paths and globs).
    pinned_files: {path: sha256} of owner-approved files. Presence alone is fine; only a content change
    away from the approved hash (or the approved file disappearing) is a redline breach. Without the pin an
    approved file alerts on every later main commit, which hides real post-merge failures.
    """
    failures = []
    forbidden_rules = [str(x).strip() for x in (policy.get("forbidden_files") or []) if str(x).strip()]
    if forbidden_rules:
        tracked: list[str] = []
        if (mirror / ".git").exists():
            r_ls = run([GIT, "ls-files"], cwd=mirror, timeout=30)
            if r_ls.returncode == 0:
                tracked = [ln.strip() for ln in r_ls.stdout.splitlines() if ln.strip()]
        if not tracked and mirror.is_dir():
            tracked = [
                p.relative_to(mirror).as_posix()
                for p in mirror.rglob("*")
                if p.is_file() and ".git" not in p.relative_to(mirror).parts
            ]
        for forbidden in forbidden_rules:
            matched = [rel for rel in tracked if hub_config.path_matches(rel, forbidden)]
            if matched:
                failures.append(f"红线违例：main 中出现禁止提交文件 {matched[0]}（命中规则 {forbidden}）")
            elif (mirror / forbidden).exists():
                failures.append(f"红线违例：main 中出现禁止提交文件 {forbidden}")
    for pinned, approved in (policy.get("pinned_files") or {}).items():
        target = mirror / pinned
        if not target.is_file():
            failures.append(f"红线告警：已批准文件 {pinned} 在 main 中缺失")
            continue
        actual = file_sha256(target)
        if actual != str(approved).lower():
            failures.append(f"红线违例：{pinned} 与已批准哈希不一致（main {actual[:12]}，批准 {str(approved)[:12]}）")
    return failures


def should_alert(state: Path, sha: str, summary: str) -> bool:
    """Alert once per (main SHA, failure summary); a cron retry of the same failure stays quiet."""
    key = {"sha": sha, "summary": summary}
    try:
        if json.loads(state.read_text(encoding="utf-8")) == key:
            return False
    except (OSError, ValueError):
        pass
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps(key, ensure_ascii=False), encoding="utf-8")
    return True


def notify_failure(sha: str, summary: str):
    """仅失败时通过中台事件投递告警（或记录到告警日志）；同一提交的同一失败只告警一次。"""
    if not should_alert(ALERT_STATE, sha, summary):
        print(f"[post_merge_verify] same failure already alerted for {sha[:12]}", file=sys.stderr)
        return
    alert_file = ROOT / "logs" / "post-merge-alerts.log"
    alert_file.parent.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with alert_file.open("a", encoding="utf-8") as f:
        f.write(f"[{ts}] POST-MERGE VERIFY FAILED repo={REPO} sha={sha[:12]}: {summary}\n")
    if Path(AUTOLOOP).exists() or hub_config.resolve_cmd("agent-autoloop") != "agent-autoloop":
        payload = json.dumps({
            "source": "post-merge-verify",
            "type": "verify.failed",
            "subject": f"{REPO}@{sha[:12]}",
            "summary": f"main 合入后自动核实失败 ({sha[:12]}): {summary[:200]}",
        }, ensure_ascii=False)
        subprocess.run([AUTOLOOP, "emit", "--json", payload], capture_output=True, text=True)


def main():
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

    # 1. Zero-token check of remote main HEAD SHA
    r = run([GH, "api", f"repos/{REPO}/git/ref/heads/main", "--jq", ".object.sha"], timeout=20)
    if r.returncode != 0:
        return 0
    head_sha = r.stdout.strip()
    if not head_sha:
        return 0

    last_sha = STATE_FILE.read_text(encoding="utf-8").strip() if STATE_FILE.exists() else ""
    if head_sha == last_sha and "--force" not in sys.argv:
        return 0

    # 2. Sync isolated verification mirror locally and pin exact head_sha (cross-platform)
    MIRROR.parent.mkdir(parents=True, exist_ok=True)
    if not (MIRROR / ".git").exists():
        c = run([GIT, "clone", "--depth", "20", f"https://github.com/{REPO}.git", str(MIRROR)], timeout=120)
        if c.returncode != 0:
            notify_failure(head_sha, f"git clone failed: {c.stderr.strip()[:200]}")
            return 1
    f1 = run([GIT, "fetch", "--depth", "20", "origin", head_sha], cwd=MIRROR, timeout=60)
    if f1.returncode != 0:
        f1 = run([GIT, "fetch", "origin", "main"], cwd=MIRROR, timeout=60)
    f2 = run([GIT, "reset", "--hard", head_sha], cwd=MIRROR, timeout=30)
    run([GIT, "clean", "-fdx"], cwd=MIRROR, timeout=30)
    checked = run([GIT, "rev-parse", "HEAD"], cwd=MIRROR, timeout=15).stdout.strip()
    if f1.returncode != 0 or f2.returncode != 0 or checked != head_sha:
        notify_failure(head_sha, f"git pin failed (expected={head_sha[:12]} actual={checked[:12]}): {(f1.stderr + f2.stderr).strip()[:200]}")
        return 1

    # 3. Run repo-configured redline guards & verification commands (decoupled via hub-config.json)
    failures = redline_failures(MIRROR, POLICY)

    bp = run([GH, "api", f"repos/{REPO}/branches/main/protection/enforce_admins", "--jq", ".enabled"], timeout=20)
    if bp.returncode == 0 and bp.stdout.strip() == "false":
        failures.append("分支保护告警：enforce_admins.enabled=false")

    for raw_cmd in POLICY.get("verify_commands", []):
        cmd = raw_cmd if isinstance(raw_cmd, list) else shlex.split(str(raw_cmd))
        if cmd and cmd[0] == "python3":
            cmd = [sys.executable, *cmd[1:]]
        res = run(cmd, cwd=MIRROR, timeout=240)
        if res.returncode != 0:
            failures.append(f"{raw_cmd} failed: {(res.stdout + res.stderr).strip()[-300:]}")

    ok = len(failures) == 0
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "repo": REPO,
        "sha": head_sha,
        "ok": ok,
        "failures": failures,
    }
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")

    if ok:
        STATE_FILE.write_text(head_sha + "\n", encoding="utf-8")
        memory_doc_name = POLICY.get("memory_doc") or ""
        if memory_doc_name:
            try:
                recent = run([GIT, "log", "-n", "3", "--pretty=format:%h %s"], cwd=MIRROR, timeout=15).stdout.strip()
                recent_one = " ; ".join(ln.strip() for ln in recent.splitlines() if ln.strip())[:240]
                doc_path = ROOT / "shared-memory" / "source" / memory_doc_name
                if doc_path.exists():
                    txt = doc_path.read_text(encoding="utf-8")
                    s_mark = "<!-- auto-main-status:start -->"
                    e_mark = "<!-- auto-main-status:end -->"
                    block = (
                        f"{s_mark}\n"
                        f"- 最近自动核实时间：{record['ts']}\n"
                        f"- 最近自动核实 `main`：`{head_sha[:12]}`（{recent_one}）\n"
                        f"{e_mark}"
                    )
                    if s_mark in txt and e_mark in txt:
                        pre = txt.split(s_mark, 1)[0]
                        post = txt.split(e_mark, 1)[1]
                        doc_path.write_text(pre + block + post, encoding="utf-8")
                    else:
                        doc_path.write_text(txt.rstrip() + "\n\n" + block + "\n", encoding="utf-8")
                    run([sys.executable, str(ROOT / "bin" / "publish_shared_memory.py")], timeout=60)
            except Exception as exc:
                print(f"[post_merge_verify] WARN shared-memory publish failed: {exc}", file=sys.stderr)
        try:
            import reflect_worker
            reflect_worker.reflect_recent_tasks(ROOT, limit=10)
        except Exception as exc:
            print(f"[post_merge_verify] WARN reflect_worker failed: {exc}", file=sys.stderr)
        print(f"[post_merge_verify] OK repo={REPO} sha={head_sha[:12]}")
        return 0

    summary = " | ".join(failures)
    notify_failure(head_sha, summary)
    print(f"[post_merge_verify] FAILED repo={REPO} sha={head_sha[:12]}: {summary}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
