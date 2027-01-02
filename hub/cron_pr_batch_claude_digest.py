#!/usr/bin/env python3
"""Zero-token cron: every N merged PRs (default 3), post an English batch review digest
to each configured repo's open ``agent-handoff`` Issue for periodic coordinator review.

Configuration (first match wins):
  1. Env var ``AUTOLOOP_DIGEST_REPOS`` (JSON object mapping ``"owner/repo": fallback_issue_number``)
  2. Config file ``~/.agent-autoloop/pr_batch_digest.json`` (``{"batch_size": 3, "repos": {...}}``)
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

ROOT = Path(os.environ.get("AUTOLOOP_HUB_HOME") or (Path.home() / ".agent-autoloop")).expanduser()
CONFIG_PATH = ROOT / "pr_batch_digest.json"
STATE_PATH = ROOT / "state" / "pr_batch_digest_state.json"
DEFAULT_BATCH_SIZE = 3
MAX_BATCH_SIZE = 25
PR_FETCH_LIMIT = 50

# Matches non-English/regional leaks, private IPs, local user paths, private hostnames, and tokens/webhooks.
FORBIDDEN_RE = re.compile(
    r"[\u4e00-\u9fff]|Asia/Shanghai|\+08:00|\bCST\b|Beijing|China"
    r"|\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b"
    r"|\b(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"
    r"|(?:/Users/|/home/|[A-Za-z]:\\Users\\)"
    r"|\b[a-zA-Z0-9_-]+\.(?:local|lan|internal|home\.arpa)\b"
    r"|(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-(?:ant|proj)-[A-Za-z0-9_-]{16,}"
    r"|open\.(?:feishu\.cn|larksuite\.com)/open-apis/bot/v2/hook/[A-Za-z0-9_-]+)"
)


def resolve_gh_bin() -> str:
    env_bin = os.environ.get("GH_BIN")
    if env_bin:
        return env_bin
    found = shutil.which("gh")
    if found:
        return found
    return str(Path.home() / ".local" / "bin" / "gh")


def load_config(config_path: Path = CONFIG_PATH) -> tuple[dict[str, int], int]:
    batch_size = int(os.environ.get("AUTOLOOP_DIGEST_BATCH_SIZE") or DEFAULT_BATCH_SIZE)
    env_repos = os.environ.get("AUTOLOOP_DIGEST_REPOS", "").strip()
    if env_repos:
        parsed = json.loads(env_repos)
        if isinstance(parsed, dict):
            repos = {str(k): int(v) for k, v in parsed.items() if "<your-" not in str(k)}
            return repos, max(1, min(MAX_BATCH_SIZE, batch_size))

    if config_path.exists():
        data = json.loads(config_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            if "batch_size" in data and not os.environ.get("AUTOLOOP_DIGEST_BATCH_SIZE"):
                batch_size = int(data["batch_size"])
            raw_repos = data.get("repos") or {}
            if isinstance(raw_repos, dict):
                repos = {str(k): int(v) for k, v in raw_repos.items() if "<your-" not in str(k)}
                return repos, max(1, min(MAX_BATCH_SIZE, batch_size))
    return {}, max(1, min(MAX_BATCH_SIZE, batch_size))


def load_state(state_path: Path = STATE_PATH) -> dict:
    if state_path.exists():
        return json.loads(state_path.read_text(encoding="utf-8"))
    return {}


def save_state(state: dict, state_path: Path = STATE_PATH) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    tmp.replace(state_path)


def sanitize_title(text: str) -> str:
    if FORBIDDEN_RE.search(text):
        cleaned = re.sub(r"[^\x20-\x7E]", "", text).strip()
        if not cleaned or FORBIDDEN_RE.search(cleaned):
            return "(redacted title)"
        return cleaned
    return re.sub(r"[^\x20-\x7E]", "", text).strip() or "(non-ASCII title omitted)"


def resolve_open_handoff_issue(repo: str, fallback_issue: int, gh: str, runner) -> int | None:
    """Resolve the active open ``agent-handoff`` Issue, avoiding posts to closed/replaced boards."""
    try:
        r = runner(
            [
                gh, "issue", "list", "-R", repo, "--label", "agent-handoff", "--state", "open",
                "--limit", "5", "--json", "number",
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode == 0 and r.stdout.strip():
        try:
            issues = json.loads(r.stdout)
        except ValueError:
            return None
        open_nums = [int(item["number"]) for item in issues if "number" in item]
        if open_nums:
            if fallback_issue in open_nums:
                return fallback_issue
            return open_nums[0]
    return None


def build_digest_body(repo: str, batch: list[dict], utc_now: str) -> str:
    lines = [
        f"## [Auto Batch Review] {len(batch)} Newly Merged PRs in `{repo}` ({utc_now})",
        "",
        "### Merged PRs Since Last Digest",
    ]
    for p in batch:
        sha = ((p.get("mergeCommit") or {}).get("oid") or "")[:8]
        title = sanitize_title(str(p.get("title", "")))
        lines.append(
            f"- **PR #{p['number']}** (`{sha}`, {p.get('changedFiles', '?')} files, "
            f"merged `{p.get('mergedAt', '')}`): {title}"
        )
    lines.extend([
        "",
        "### Periodic Audit Request for Coordinator",
        "1. Verify whether the merged results, guards, and README/doc claims remain mutually consistent.",
        "2. Flag any subtle protocol drift, unverified assumption, or follow-up fix needed before the next batch.",
    ])
    return "\n".join(lines) + "\n"


def run_digest(
    repos: dict[str, int] | None = None,
    batch_size: int | None = None,
    state_path: Path = STATE_PATH,
    gh_bin: str | None = None,
    dry_run: bool = False,
    runner=subprocess.run,
    utc_now: str | None = None,
) -> list[str]:
    cfg_repos, cfg_batch = load_config()
    target_repos = cfg_repos if repos is None else repos
    effective_batch = cfg_batch if batch_size is None else max(1, min(MAX_BATCH_SIZE, int(batch_size)))
    gh = gh_bin or resolve_gh_bin()
    now_str = utc_now or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    state = load_state(state_path)
    events: list[str] = []

    for repo, fallback_issue in target_repos.items():
        try:
            r = runner(
                [
                    gh, "pr", "list", "-R", repo, "--state", "merged", "--limit", str(PR_FETCH_LIMIT),
                    "--json", "number,title,mergedAt,mergeCommit,changedFiles",
                ],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if r.returncode != 0 or not r.stdout.strip():
            continue
        try:
            prs = sorted(json.loads(r.stdout), key=lambda x: (str(x.get("mergedAt") or ""), int(x["number"])))
        except (ValueError, KeyError, TypeError):
            continue
        if not prs:
            continue

        entry = state.get(repo) or {}
        if not entry:
            state[repo] = {
                "last_digested_pr": int(prs[-1]["number"]),
                "watermark_merged_at": str(prs[-1].get("mergedAt") or now_str),
                "digested_prs": [int(p["number"]) for p in prs],
                "initialized_at_utc": now_str,
            }
            if not dry_run:
                save_state(state, state_path)
            msg = f"INIT {repo} watermark=#{prs[-1]['number']}"
            print(msg)
            events.append(msg)
            continue

        digested_set = {int(n) for n in entry.get("digested_prs", [])}
        watermark_ts = str(entry.get("watermark_merged_at") or "")
        last_seen = int(entry.get("last_digested_pr", 0))
        if watermark_ts:
            new_prs = [
                p for p in prs
                if int(p["number"]) not in digested_set and str(p.get("mergedAt") or "") >= watermark_ts
            ]
        else:
            new_prs = [p for p in prs if int(p["number"]) > last_seen and int(p["number"]) not in digested_set]

        if len(new_prs) < effective_batch:
            continue

        batch = new_prs[:effective_batch]
        body = build_digest_body(repo, batch, now_str)
        if FORBIDDEN_RE.search(body):
            msg = f"GUARD_BLOCKED {repo}"
            print(msg)
            events.append(msg)
            continue

        target_issue = resolve_open_handoff_issue(repo, fallback_issue, gh, runner)
        if target_issue is None:
            msg = f"NO_OPEN_HANDOFF_ISSUE {repo}"
            print(msg)
            events.append(msg)
            continue

        if dry_run:
            msg = f"DRY_RUN would post to {repo}#{target_issue} covering PRs {[p['number'] for p in batch]}"
            print(msg)
            events.append(msg)
            continue

        post = runner(
            [gh, "issue", "comment", str(target_issue), "-R", repo, "--body", body],
            capture_output=True, text=True, timeout=25,
        )
        if post.returncode == 0:
            digested_set.update(int(p["number"]) for p in batch)
            new_wm = max(
                [watermark_ts] + [str(p.get("mergedAt") or "") for p in batch if p.get("mergedAt")]
            )
            state[repo] = {
                "last_digested_pr": max(last_seen, max(int(p["number"]) for p in batch)),
                "watermark_merged_at": new_wm,
                "digested_prs": sorted(digested_set)[-200:],
                "last_posted_utc": now_str,
                "last_issue": target_issue,
                "last_batch": [int(p["number"]) for p in batch],
            }
            save_state(state, state_path)
            msg = f"POSTED {repo}#{target_issue} batch={[p['number'] for p in batch]}"
            print(msg)
            events.append(msg)

    return events


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    dry_run = "--dry-run" in args
    run_digest(dry_run=dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
