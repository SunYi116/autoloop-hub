#!/usr/bin/env python3
"""Zero-token cron: every N merged PRs (default 3), post an English batch review digest
to each configured repo's agent-handoff Issue for periodic coordinator review.

Configuration (first match wins):
  1. Env var ``AUTOLOOP_DIGEST_REPOS`` (JSON object mapping ``"owner/repo": issue_number``)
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
FORBIDDEN_RE = re.compile(
    r"[\u4e00-\u9fff]|Asia/Shanghai|\+08:00|\bCST\b|Beijing|China|100\.\d+\.\d+\.\d+|/Users/|/home/"
)


def resolve_gh_bin() -> str:
    env_bin = os.environ.get("GH_BIN")
    if env_bin:
        return env_bin
    found = shutil.which("gh")
    if found:
        return found
    local = Path.home() / ".local" / "bin" / "gh"
    return str(local)


def load_config(config_path: Path = CONFIG_PATH) -> tuple[dict[str, int], int]:
    batch_size = int(os.environ.get("AUTOLOOP_DIGEST_BATCH_SIZE") or DEFAULT_BATCH_SIZE)
    env_repos = os.environ.get("AUTOLOOP_DIGEST_REPOS", "").strip()
    if env_repos:
        parsed = json.loads(env_repos)
        if isinstance(parsed, dict):
            return {str(k): int(v) for k, v in parsed.items() if "<your-" not in str(k)}, max(1, batch_size)

    if config_path.exists():
        data = json.loads(config_path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            if "batch_size" in data and not os.environ.get("AUTOLOOP_DIGEST_BATCH_SIZE"):
                batch_size = max(1, int(data["batch_size"]))
            raw_repos = data.get("repos") or {}
            if isinstance(raw_repos, dict):
                repos = {str(k): int(v) for k, v in raw_repos.items() if "<your-" not in str(k)}
                return repos, batch_size
    return {}, max(1, batch_size)


def load_state(state_path: Path = STATE_PATH) -> dict:
    if state_path.exists():
        return json.loads(state_path.read_text(encoding="utf-8"))
    return {}


def save_state(state: dict, state_path: Path = STATE_PATH) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    tmp.replace(state_path)


def sanitize_ascii(text: str) -> str:
    return re.sub(r"[^\x20-\x7E]", "", text).strip() or "(non-ASCII title omitted)"


def build_digest_body(repo: str, batch: list[dict], utc_now: str) -> str:
    lines = [
        f"## [Auto Batch Review] {len(batch)} Newly Merged PRs in `{repo}` ({utc_now})",
        "",
        "### Merged PRs Since Last Digest",
    ]
    for p in batch:
        sha = ((p.get("mergeCommit") or {}).get("oid") or "")[:8]
        title = sanitize_ascii(str(p.get("title", "")))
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
    effective_batch = cfg_batch if batch_size is None else max(1, int(batch_size))
    gh = gh_bin or resolve_gh_bin()
    now_str = utc_now or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    state = load_state(state_path)
    events: list[str] = []

    for repo, issue_num in target_repos.items():
        r = runner(
            [
                gh, "pr", "list", "-R", repo, "--state", "merged", "--limit", "15",
                "--json", "number,title,mergedAt,mergeCommit,changedFiles",
            ],
            capture_output=True, text=True, timeout=25,
        )
        if r.returncode != 0 or not r.stdout.strip():
            continue
        prs = sorted(json.loads(r.stdout), key=lambda x: int(x["number"]))
        if not prs:
            continue

        last_seen = int(state.get(repo, {}).get("last_digested_pr", 0))
        if last_seen == 0:
            state[repo] = {"last_digested_pr": int(prs[-1]["number"]), "initialized_at_utc": now_str}
            msg = f"INIT {repo} watermark=#{prs[-1]['number']}"
            print(msg)
            events.append(msg)
            continue

        new_prs = [p for p in prs if int(p["number"]) > last_seen]
        if len(new_prs) < effective_batch:
            continue

        batch = new_prs[:effective_batch]
        body = build_digest_body(repo, batch, now_str)
        if FORBIDDEN_RE.search(body):
            msg = f"GUARD_BLOCKED {repo}"
            print(msg)
            events.append(msg)
            continue

        if dry_run:
            msg = f"DRY_RUN would post to {repo}#{issue_num} covering PRs {[p['number'] for p in batch]}"
            print(msg)
            events.append(msg)
            continue

        post = runner(
            [gh, "issue", "comment", str(issue_num), "-R", repo, "--body", body],
            capture_output=True, text=True, timeout=25,
        )
        if post.returncode == 0:
            state[repo] = {
                "last_digested_pr": int(batch[-1]["number"]),
                "last_posted_utc": now_str,
                "last_batch": [int(p["number"]) for p in batch],
            }
            msg = f"POSTED {repo}#{issue_num} batch={[p['number'] for p in batch]}"
            print(msg)
            events.append(msg)

    if not dry_run:
        save_state(state, state_path)
    return events


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    dry_run = "--dry-run" in args
    run_digest(dry_run=dry_run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
