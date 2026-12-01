#!/usr/bin/env python3
"""PR 合入 main 后自动发布（同步 Linux Hub 验证镜像）& 线上核实（零 Token 巡检，仅失败发飞书告警）。"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path.home() / ".agent-autoloop"
STATE_FILE = ROOT / "state" / "last_verified_main_sha.txt"
LOG_FILE = ROOT / "logs" / "post-merge-verify.jsonl"
MIRROR = ROOT / "verify-repo" / "example-repo"
GH = os.path.expanduser("~/.local/bin/gh")
REPO = "<your-github>/<your-repo>"


def run(cmd, cwd=None, timeout=300):
    return subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, timeout=timeout)


def notify_feishu_failure(sha: str, summary: str):
    """仅失败时通过中台事件投递告警（或记录到告警日志）。"""
    alert_file = ROOT / "logs" / "post-merge-alerts.log"
    alert_file.parent.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y-%m-%dT%H:%M:%S+08:00")
    with alert_file.open("a", encoding="utf-8") as f:
        f.write(f"[{ts}] POST-MERGE VERIFY FAILED sha={sha[:12]}: {summary}\n")
    # Trigger agent-autoloop event if CLI available
    cli = Path.home() / ".local/bin/agent-autoloop"
    if cli.exists():
        payload = json.dumps({
            "source": "post-merge-verify",
            "type": "verify.failed",
            "subject": f"{REPO}@{sha[:12]}",
            "summary": f"main 合入后自动核实失败 ({sha[:12]}): {summary[:200]}",
        }, ensure_ascii=False)
        subprocess.run([str(cli), "emit", "--json", payload], capture_output=True, text=True)


def main():
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

    # 1. Zero-token check of remote main HEAD SHA
    r = run([GH, "api", f"repos/{REPO}/git/ref/heads/main", "--jq", ".object.sha"], timeout=20)
    if r.returncode != 0:
        return 0  # transient network glitch; retry on next 5-min tick without noise
    head_sha = r.stdout.strip()
    if not head_sha:
        return 0

    last_sha = STATE_FILE.read_text(encoding="utf-8").strip() if STATE_FILE.exists() else ""
    if head_sha == last_sha and "--force" not in sys.argv:
        return 0  # Unchanged -> zero-token silent exit

    # 2. Sync isolated verification mirror on Linux Hub (auto-publish to local verification repo)
    MIRROR.parent.mkdir(parents=True, exist_ok=True)
    if not (MIRROR / ".git").exists():
        c = run(["git", "clone", "--depth", "20", f"https://github.com/{REPO}.git", str(MIRROR)], timeout=120)
        if c.returncode != 0:
            notify_feishu_failure(head_sha, f"git clone failed: {c.stderr.strip()[:200]}")
            return 1
    else:
        f1 = run(["git", "fetch", "origin", "main"], cwd=MIRROR, timeout=60)
        f2 = run(["git", "reset", "--hard", "origin/main"], cwd=MIRROR, timeout=30)
        if f1.returncode != 0 or f2.returncode != 0:
            notify_feishu_failure(head_sha, f"git sync failed: {(f1.stderr + f2.stderr).strip()[:200]}")
            return 1

    # 3. Run full post-merge verification checks
    failures = []
    # 3a. Redline guard: scale_up_v2.json must not exist until 3-model approval
    if (MIRROR / "configs" / "scale_up_v2.json").exists():
        failures.append("红线违例：main 中出现未批准的 configs/main_contract.json")

    # 3b. Branch protection enforce_admins check
    bp = run([GH, "api", f"repos/{REPO}/branches/main/protection/enforce_admins", "--jq", ".enabled"], timeout=20)
    if bp.returncode == 0 and bp.stdout.strip() != "true":
        failures.append(f"分支保护告警：enforce_admins.enabled={bp.stdout.strip()}")

    # 3c. Full CPU contract & summary checks
    chk = run(["python3", "scripts/check.py"], cwd=MIRROR, timeout=240)
    if chk.returncode != 0:
        failures.append("scripts/check.py failed: " + (chk.stdout + chk.stderr).strip()[-300:])

    sm = run(["python3", "scripts/summarize.py", "--check"], cwd=MIRROR, timeout=60)
    if sm.returncode != 0:
        failures.append("scripts/summarize.py --check failed: " + (sm.stdout + sm.stderr).strip()[-200:])

    ok = len(failures) == 0
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
        "sha": head_sha,
        "ok": ok,
        "failures": failures,
    }
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")

    if ok:
        STATE_FILE.write_text(head_sha + "\n", encoding="utf-8")
        # 自动刷新共享记忆 example-repo.md 并同步三机 current.json
        try:
            recent = run(["git", "log", "-n", "3", "--pretty=format:%h %s"], cwd=MIRROR, timeout=15).stdout.strip()
            recent_one = " ; ".join(ln.strip() for ln in recent.splitlines() if ln.strip())[:240]
            vla_doc = ROOT / "shared-memory" / "source" / "example-repo.md"
            if vla_doc.exists():
                txt = vla_doc.read_text(encoding="utf-8")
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
                    vla_doc.write_text(pre + block + post, encoding="utf-8")
                else:
                    vla_doc.write_text(txt.rstrip() + "\n\n" + block + "\n", encoding="utf-8")
                run(["python3", str(ROOT / "bin" / "publish_shared_memory.py")], timeout=60)
        except Exception as exc:
            print(f"[post_merge_verify] WARN shared-memory publish failed: {exc}", file=sys.stderr)
        print(f"[post_merge_verify] OK sha={head_sha[:12]}")
        return 0
    else:
        summary = " | ".join(failures)
        notify_feishu_failure(head_sha, summary)
        print(f"[post_merge_verify] FAILED sha={head_sha[:12]}: {summary}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
