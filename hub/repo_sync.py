#!/usr/bin/env python3
"""Zero-token automatic GitHub repository discovery & unified multi-repo onboarding.

Discovers repositories under the configured GitHub account via `gh repo list`, registers
newly discovered repositories into `hub-config.json` with safe default boundaries (never
overwriting existing custom repo policies), classifies new repos into `proposal_only` by
default until promoted, and writes a unified portfolio inventory (`state/repos-inventory.json`)
consumed by `scheduler_worker.py` (`ops-state.json`).
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

_SELF_DIR = Path(__file__).resolve().parent
for _cand in (_SELF_DIR, _SELF_DIR.parent / "memory"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

import hub_config  # noqa: E402

OWNER_SEG_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
REPO_SEG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}$")


def _is_safe_repo_name(name: str) -> bool:
    parts = str(name or "").split("/")
    if len(parts) != 2:
        return False
    owner, repo = parts
    if not OWNER_SEG_RE.match(owner) or not REPO_SEG_RE.match(repo):
        return False
    if repo in (".", "..") or ".." in repo:
        return False
    return True


def _chmod_0600(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _chmod_0600(tmp)
    tmp.replace(path)
    _chmod_0600(path)


def discover_github_repos(owner: str, *, limit: int = 200, runner=None) -> list[dict]:
    """List repositories under `owner` using `gh repo list`."""
    owner = str(owner or "").strip()
    if not owner or owner.startswith("<") or not OWNER_SEG_RE.match(owner):
        raise ValueError("hub-config.json owner must be a valid GitHub login before running repo_sync")
    gh_bin = hub_config.resolve_cmd("gh")
    cmd = [
        gh_bin,
        "repo",
        "list",
        owner,
        "--limit",
        str(max(1, min(500, int(limit)))),
        "--json",
        "nameWithOwner,isArchived,isFork,isPrivate,defaultBranchRef,pushedAt,description",
    ]
    run_fn = runner or subprocess.run
    proc = run_fn(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
        check=False,
        **hub_config.subprocess_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gh repo list failed ({proc.returncode}): {(proc.stderr or proc.stdout).strip()[:240]}")
    raw = json.loads(proc.stdout or "[]")
    if not isinstance(raw, list):
        raise RuntimeError("gh repo list returned non-list JSON")
    return [item for item in raw if isinstance(item, dict)]


def _normalize_repo_meta(item: dict) -> dict | None:
    name = str(item.get("nameWithOwner") or "").strip()
    if not _is_safe_repo_name(name):
        return None
    branch_ref = item.get("defaultBranchRef")
    default_branch = str(branch_ref.get("name") if isinstance(branch_ref, dict) else (branch_ref or "main")).strip() or "main"
    return {
        "repo": name,
        "archived": bool(item.get("isArchived")),
        "fork": bool(item.get("isFork")),
        "private": bool(item.get("isPrivate")),
        "default_branch": default_branch,
        "pushed_at": str(item.get("pushedAt") or "")[:32],
        "description": str(item.get("description") or "").strip()[:180],
    }


def sync_repos_into_config(
    config_path: Path,
    discovered: list[dict],
    *,
    policy: dict | None = None,
    inventory_path: Path | None = None,
    dry_run: bool = False,
) -> dict:
    """Safely onboard discovered repositories into `hub-config.json` without altering existing repo policies."""
    cfg_path = Path(config_path)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
    if not isinstance(cfg, dict):
        cfg = {}

    eff_policy = dict(hub_config.repo_sync_config())
    if isinstance(cfg.get("repo_sync"), dict):
        eff_policy.update(cfg["repo_sync"])
    if isinstance(policy, dict):
        eff_policy.update(policy)

    include_private = bool(eff_policy.get("include_private", True))
    include_forks = bool(eff_policy.get("include_forks", False))
    include_archived = bool(eff_policy.get("include_archived", False))
    exclude_set = {str(r).strip().lower() for r in (eff_policy.get("exclude_repos") or []) if str(r).strip()}
    default_tier = str(eff_policy.get("default_tier") or "proposal_only").strip().lower()
    if default_tier not in ("proposal_only", "active"):
        default_tier = "proposal_only"
    default_allowed = list(eff_policy.get("default_allowed_paths") or ["src/**", "tests/**", "docs/**", "scripts/**", "configs/**", "README.md"])
    default_blocked = list(
        eff_policy.get("default_blocked_paths")
        or [".env", ".env.*", "**/.env", "**/.env.*", "*.pem", "*.key", "*.pt", "*.ckpt", "*.safetensors"]
    )
    raw_auto_deliver = eff_policy.get("auto_deliver_labels", [])
    if isinstance(raw_auto_deliver, list):
        default_auto_deliver = [str(x).strip() for x in raw_auto_deliver if str(x).strip()]
    elif raw_auto_deliver is True:
        default_auto_deliver = ["deliver", "autofix"]
    else:
        default_auto_deliver = []

    repos_map = cfg.get("repos")
    if not isinstance(repos_map, dict):
        repos_map = {}
        cfg["repos"] = repos_map

    sched_cfg = cfg.get("scheduler")
    if not isinstance(sched_cfg, dict):
        sched_cfg = {}
        cfg["scheduler"] = sched_cfg
    prop_list = list(sched_cfg.get("proposal_only_repos") or [])
    prop_lower = {str(r).lower() for r in prop_list}
    auto_lower = {str(r).lower() for r in (sched_cfg.get("auto_enqueue_repos") or [])}

    existing_lower = {str(k).lower(): k for k in repos_map}
    discovered_meta: dict[str, dict] = {}
    skipped: list[dict] = []
    newly_added: list[str] = []

    for raw_item in discovered:
        meta = _normalize_repo_meta(raw_item)
        if not meta:
            continue
        name = meta["repo"]
        low = name.lower()
        discovered_meta[low] = meta
        if low in exclude_set:
            skipped.append({"repo": name, "reason": "excluded"})
            continue
        if meta["archived"] and not include_archived:
            skipped.append({"repo": name, "reason": "archived"})
            continue
        if meta["fork"] and not include_forks:
            skipped.append({"repo": name, "reason": "fork"})
            continue
        if meta["private"] and not include_private:
            skipped.append({"repo": name, "reason": "private"})
            continue

        if low not in existing_lower:
            repos_map[name] = {
                "allowed_paths": list(default_allowed),
                "blocked_paths": list(default_blocked),
                "auto_deliver_labels": default_auto_deliver,
                "auto_onboarded": True,
                "managed_tier": default_tier,
                "default_branch": meta["default_branch"],
                "private": meta["private"],
            }
            existing_lower[low] = name
            newly_added.append(name)
            if default_tier == "proposal_only" and low not in prop_lower and low not in auto_lower:
                prop_list.append(name)
                prop_lower.add(low)

    if newly_added and default_tier == "proposal_only":
        sched_cfg["proposal_only_repos"] = prop_list

    inventory_entries: list[dict] = []
    active_count = 0
    proposal_count = 0
    archived_or_missing: list[str] = []

    for repo_name in sorted(repos_map.keys(), key=str.lower):
        entry = repos_map[repo_name] if isinstance(repos_map[repo_name], dict) else {}
        low = repo_name.lower()
        meta = discovered_meta.get(low)
        is_archived = bool(meta["archived"]) if meta else False
        missing_remote = bool(discovered) and (meta is None)
        if is_archived or missing_remote:
            archived_or_missing.append(repo_name)
        if low in auto_lower:
            tier = "active"
        elif low in prop_lower or entry.get("managed_tier") == "proposal_only":
            tier = "proposal_only"
        else:
            tier = "active"
        if tier == "proposal_only":
            proposal_count += 1
        else:
            active_count += 1
        inventory_entries.append({
            "repo": repo_name,
            "tier": tier,
            "auto_onboarded": bool(entry.get("auto_onboarded", False)),
            "private": bool(meta["private"]) if meta else bool(entry.get("private", False)),
            "default_branch": (meta["default_branch"] if meta else str(entry.get("default_branch") or "main")),
            "pushed_at": (meta["pushed_at"] if meta else ""),
            "archived": is_archived,
            "missing_remote": missing_remote,
        })

    inventory = {
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "total": len(inventory_entries),
        "active_count": active_count,
        "proposal_only_count": proposal_count,
        "newly_added": newly_added,
        "archived_or_missing": archived_or_missing,
        "skipped_count": len(skipped),
        "repos": inventory_entries,
    }

    config_changed = bool(newly_added)
    if not dry_run:
        with hub_config.file_lock(cfg_path.with_suffix(".lock"), blocking=True):
            if config_changed:
                if cfg_path.is_file():
                    bak = cfg_path.with_suffix(".json.bak-repo-sync")
                    bak.write_text(cfg_path.read_text(encoding="utf-8"), encoding="utf-8")
                    _chmod_0600(bak)
                _write_json_atomic(cfg_path, cfg)
            if inventory_path is not None:
                _write_json_atomic(Path(inventory_path), inventory)

    return {
        "ok": True,
        "dry_run": dry_run,
        "config_changed": config_changed,
        "newly_added": newly_added,
        "total_managed": len(inventory_entries),
        "active_count": active_count,
        "proposal_only_count": proposal_count,
        "skipped": skipped,
        "archived_or_missing": archived_or_missing,
        "inventory": inventory,
    }


def load_repos_inventory(root: Path | None = None) -> dict:
    """Read compact unified repository inventory for `scheduler_worker` / dashboard."""
    base = Path(root) if root is not None else hub_config.ROOT
    rel = str(hub_config.repo_sync_config().get("inventory_path") or "state/repos-inventory.json")
    p = Path(os.path.expanduser(rel))
    if not p.is_absolute():
        p = base / p
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Auto-discover & onboard all account GitHub repos into Autoloop hub.")
    ap.add_argument("--owner", default="", help="Override GitHub owner (default from hub-config.json)")
    ap.add_argument("--config", default="", help="Override hub-config.json path")
    ap.add_argument("--limit", type=int, default=200, help="Max repos to fetch from GitHub")
    ap.add_argument("--force", action="store_true", help="Run even when repo_sync.enabled is false")
    ap.add_argument("--dry-run", action="store_true", help="Compute diff without modifying hub-config.json or inventory")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)

    cfg_path = Path(args.config).expanduser().resolve() if args.config else hub_config.HUB_CONFIG_PATH
    file_cfg = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                file_cfg = loaded
        except (OSError, json.JSONDecodeError):
            file_cfg = {}

    rs_cfg = dict(hub_config.repo_sync_config())
    if isinstance(file_cfg.get("repo_sync"), dict):
        rs_cfg.update(file_cfg["repo_sync"])

    if not args.force and not rs_cfg.get("enabled", False):
        out = {"ok": True, "status": "disabled", "hint": "set repo_sync.enabled=true or pass --force"}
        print(json.dumps(out, ensure_ascii=True, indent=2) if args.as_json else "[repo_sync] disabled (set repo_sync.enabled=true or --force)")
        return 0

    owner = (args.owner or str(file_cfg.get("owner") or "") or hub_config.get_owner()).strip()
    inv_rel = str(rs_cfg.get("inventory_path") or "state/repos-inventory.json")
    inv_path = Path(os.path.expanduser(inv_rel))
    if not inv_path.is_absolute():
        inv_path = (cfg_path.parent if args.config else hub_config.ROOT) / inv_path

    discovered = discover_github_repos(owner, limit=args.limit)
    res = sync_repos_into_config(cfg_path, discovered, policy=None, inventory_path=inv_path, dry_run=args.dry_run)
    if args.as_json:
        text = json.dumps(res, ensure_ascii=False, indent=2)
    else:
        text = (
            f"[repo_sync] total={res['total_managed']} active={res['active_count']} "
            f"proposal_only={res['proposal_only_count']} newly_added={len(res['newly_added'])}"
        )
    try:
        print(text)
    except UnicodeEncodeError:
        print(json.dumps(res, ensure_ascii=True, indent=2) if args.as_json else text.encode("ascii", "replace").decode("ascii"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
