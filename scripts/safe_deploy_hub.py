#!/usr/bin/env python3
"""Tier-3 safe canary deployer for autoloop-hub with instant automatic rollback.

Workflow:
  1. Fast-forward fetch a clean local clone of `autoloop-hub` (`main`).
  2. Compare deployed SHA against `origin/main`; exit immediately if unchanged (zero work).
  3. Guard: verify every changed file is within SAFE_DEPLOY_PREFIXES (`hub/`, `scripts/`,
     `configs/`, `docs/`, `README.md`) and run `scripts/sanitize_check.py`.
  4. Snapshot live `~/.agent-autoloop/bin/` into `~/.agent-autoloop/backups/bin-<utc>-<sha>/`
     (keeping the latest 10 snapshots; never touching `hub-config.json`, `rules.json`, `tasks.db`).
  5. Copy updated `hub/*.py` + helper scripts into live `bin/`.
  6. Run 5-point canary check:
     (a) py_compile all deployed .py files
     (b) import core hub modules
     (c) `tasks.py list` read check
     (d) `cron_watchdog.py --dry-run`
     (e) core hub unit tests in repo
  7. On ANY canary failure: restore the previous `bin/` snapshot immediately, write a
     `ROLLBACK` line to `watchdog-alerts.log`, and exit non-zero.

GitHub reversibility: every merged PR on `main` is a standard Squash commit (never force-pushed),
so source history can always be reverted in one click via GitHub `Revert` or `git revert <sha>`.

Usage:
  python3 scripts/safe_deploy_hub.py [--repo-dir ~/Code/autoloop-hub] [--dry-run] [--rollback]
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import py_compile
import shutil
import subprocess
import sys
import time

HUB_ROOT = Path(os.environ.get("AUTOLOOP_HUB_HOME") or (Path.home() / ".agent-autoloop"))
SAFE_DEPLOY_PREFIXES = ("hub/", "scripts/", "configs/", "docs/", "README.md", "AGENTS.md")
# Non-hub auxiliary folders that are ignored during hub bin/ hot-deploy (never copied, never block hub/).
# High-risk directories such as `.github/` and `ops/` remain strictly blocked.
IGNORED_NON_HUB_PREFIXES = ("collab/", "skills/", "dashboard/", "optional/", "apps/")
DEPLOY_SCRIPT_NAMES = ("patch_delivery_dynamic_model.py", "safe_deploy_hub.py")
CANARY_TESTS = (
    "hub/test_watchdog.py",
    "hub/test_gpu_worker.py",
    "hub/test_worker_improvements.py",
    "hub/test_delivery_gates.py",
    "hub/test_selfheal.py",
)
MAX_BACKUPS = 10


def split_deploy_diff(changed_files: list[str]) -> tuple[list[str], list[str], list[str]]:
    """Classify changed files into (hub_deployable, ignored_non_hub, disallowed)."""
    hub_files: list[str] = []
    ignored: list[str] = []
    disallowed: list[str] = []
    for f in changed_files:
        if any(f == p or f.startswith(p) for p in SAFE_DEPLOY_PREFIXES):
            hub_files.append(f)
        elif any(f == p or f.startswith(p) for p in IGNORED_NON_HUB_PREFIXES):
            ignored.append(f)
        else:
            disallowed.append(f)
    return hub_files, ignored, disallowed


def is_safe_diff(changed_files: list[str]) -> tuple[bool, list[str]]:
    _, _, disallowed = split_deploy_diff(changed_files)
    return (len(disallowed) == 0), disallowed


def snapshot_bin(bin_dir: Path, backups_dir: Path, label: str) -> Path:
    backups_dir.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    snap = backups_dir / f"bin-{ts}-{label[:12]}"
    snap.mkdir(parents=True, exist_ok=True)
    if bin_dir.exists():
        for item in bin_dir.iterdir():
            if item.is_file() and not item.name.startswith("._") and (
                item.suffix in (".py", ".ts") or item.name in ("deployed_sha.txt", "deployed_files.json")
            ):
                shutil.copy2(item, snap / item.name)
    # Prune old snapshots beyond MAX_BACKUPS
    snaps = sorted([p for p in backups_dir.iterdir() if p.is_dir() and p.name.startswith("bin-")])
    for old in snaps[:-MAX_BACKUPS]:
        shutil.rmtree(old, ignore_errors=True)
    return snap


def restore_snapshot(snap: Path, bin_dir: Path, *, deployed_files: list[str] | None = None) -> int:
    bin_dir.mkdir(parents=True, exist_ok=True)
    snap_names = {item.name for item in snap.iterdir() if item.is_file()}
    to_prune: set[str] = set(deployed_files or [])
    manifest_file = bin_dir / "deployed_files.json"
    if manifest_file.exists():
        try:
            recorded = json.loads(manifest_file.read_text(encoding="utf-8"))
            if isinstance(recorded, list):
                to_prune.update(str(x) for x in recorded)
        except Exception:
            pass
    # Remove any newly-added candidate files that did not exist in the previous snapshot
    for name in to_prune:
        if name not in snap_names:
            (bin_dir / name).unlink(missing_ok=True)
    restored = 0
    for item in snap.iterdir():
        if item.is_file():
            shutil.copy2(item, bin_dir / item.name)
            restored += 1
    if "deployed_files.json" not in snap_names:
        manifest_file.unlink(missing_ok=True)
    return restored


def latest_snapshot(backups_dir: Path) -> Path | None:
    if not backups_dir.is_dir():
        return None
    snaps = sorted([p for p in backups_dir.iterdir() if p.is_dir() and p.name.startswith("bin-")])
    return snaps[-1] if snaps else None


def deploy_files_from_repo(repo_dir: Path, bin_dir: Path) -> list[str]:
    bin_dir.mkdir(parents=True, exist_ok=True)
    deployed: list[str] = []
    hub_dir = repo_dir / "hub"
    for src in sorted(hub_dir.glob("*.py")):
        if src.name.startswith("test_"):
            continue
        shutil.copy2(src, bin_dir / src.name)
        deployed.append(src.name)
    for ts_name in ("delivery-autofix.ts",):
        ts_src = hub_dir / ts_name
        if ts_src.exists():
            shutil.copy2(ts_src, bin_dir / ts_src.name)
            deployed.append(ts_src.name)
    scripts_dir = repo_dir / "scripts"
    for sname in DEPLOY_SCRIPT_NAMES:
        src = scripts_dir / sname
        if src.exists():
            shutil.copy2(src, bin_dir / src.name)
            deployed.append(src.name)
    return deployed


def run_canary_checks(repo_dir: Path, bin_dir: Path, *, skip_tasks_list: bool = False) -> tuple[bool, str]:
    # 1. Bytecode compile every deployed .py file (ignore macOS AppleDouble ._*.py metadata files only)
    for py_file in sorted(bin_dir.glob("*.py")):
        if py_file.name.startswith("._"):
            continue
        try:
            py_compile.compile(str(py_file), doraise=True)
        except py_compile.PyCompileError as exc:
            return False, f"py_compile failed for {py_file.name}: {exc}"

    # 2. Import core hub modules from bin_dir
    import_cmd = [
        sys.executable, "-c",
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "import hub_config, tasks, worker, gpu_worker, cron_watchdog; print('IMPORTS_OK')",
        str(bin_dir),
    ]
    r_imp = subprocess.run(import_cmd, capture_output=True, text=True, timeout=30)
    if r_imp.returncode != 0:
        return False, f"core import check failed: {(r_imp.stderr or r_imp.stdout).strip()[:240]}"

    # 3. Smoke read tasks.py list
    canary_env = dict(os.environ, AUTOLOOP_HUB_HOME=str(bin_dir.parent))
    if not skip_tasks_list and (bin_dir / "tasks.py").exists():
        r_tasks = subprocess.run([sys.executable, str(bin_dir / "tasks.py"), "list"], env=canary_env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        if r_tasks.returncode != 0:
            return False, f"tasks.py list failed: {(r_tasks.stderr or r_tasks.stdout).strip()[:240]}"

    # 4. Watchdog dry-run check
    if not skip_tasks_list and (bin_dir / "cron_watchdog.py").exists():
        r_wd = subprocess.run([sys.executable, str(bin_dir / "cron_watchdog.py"), "--dry-run"], env=canary_env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45)
        if r_wd.returncode != 0:
            return False, f"cron_watchdog --dry-run failed: {(r_wd.stderr or r_wd.stdout).strip()[:240]}"

    # 5. Core repo unit tests (isolated from host-local hub-config.json)
    import tempfile
    with tempfile.TemporaryDirectory(prefix="canary-hub-") as iso_home:
        env = dict(os.environ)
        env["PYTHONPATH"] = f"{repo_dir / 'hub'}{os.pathsep}{repo_dir / 'memory'}"
        env["AUTOLOOP_HUB_HOME"] = iso_home
        env["AUTOLOOP_GITHUB_OWNER"] = "<your-github>"
        env["AUTOLOOP_DEFAULT_REPO"] = "<your-github>/<your-repo>"
        for test_rel in CANARY_TESTS:
            tpath = repo_dir / test_rel
            if not tpath.exists():
                continue
            r_test = subprocess.run([sys.executable, str(tpath)], cwd=str(repo_dir), env=env, capture_output=True, text=True, timeout=60)
            if r_test.returncode != 0:
                return False, f"canary test {test_rel} failed: {(r_test.stderr or r_test.stdout).strip()[-240:]}"

    return True, "ALL_CANARY_CHECKS_PASSED"


def log_rollback(alert_log: Path, reason: str, snap: Path) -> None:
    alert_log.parent.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with alert_log.open("a", encoding="utf-8") as f:
        f.write(f"[{ts}] ROLLBACK restored={snap.name} reason={reason}\n")


def safe_deploy(
    repo_dir: Path,
    hub_root: Path = HUB_ROOT,
    *,
    dry_run: bool = False,
    skip_git_fetch: bool = False,
    skip_tasks_list: bool = False,
    canary_fn=run_canary_checks,
) -> dict:
    bin_dir = hub_root / "bin"
    backups_dir = hub_root / "backups"
    alert_log = hub_root / "logs" / "watchdog-alerts.log"
    sha_file = bin_dir / "deployed_sha.txt"
    prev_sha = sha_file.read_text(encoding="utf-8").strip() if sha_file.exists() else ""

    ignored_non_hub: list[str] = []
    if not skip_git_fetch:
        subprocess.run(["git", "-C", str(repo_dir), "fetch", "origin", "main", "--quiet"], check=True, timeout=60)
        target_sha = subprocess.check_output(["git", "-C", str(repo_dir), "rev-parse", "origin/main"], text=True).strip()
        if target_sha == prev_sha:
            return {"status": "noop", "sha": target_sha}
        if prev_sha:
            r_diff = subprocess.run(
                ["git", "-C", str(repo_dir), "diff", "--name-only", f"{prev_sha}..{target_sha}"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            if r_diff.returncode != 0:
                return {
                    "status": "rejected_diff_failed",
                    "prev_sha": prev_sha,
                    "sha": target_sha,
                    "detail": (r_diff.stderr or r_diff.stdout or f"git diff rc={r_diff.returncode}").strip()[:240],
                }
            changed = [ln.strip() for ln in r_diff.stdout.splitlines() if ln.strip()]
            hub_files, ignored_non_hub, bad = split_deploy_diff(changed)
            if bad:
                return {"status": "rejected_unsafe_paths", "sha": target_sha, "disallowed": bad}
            if not hub_files and ignored_non_hub:
                return {
                    "status": "skipped_non_hub_only",
                    "sha": target_sha,
                    "ignored_non_hub": ignored_non_hub,
                    "hint": "Only non-hub files changed; run scripts/setup.py to sync collab/ or skills/.",
                }
        if not dry_run:
            subprocess.run(["git", "-C", str(repo_dir), "checkout", "main", "--quiet"], check=True)
            subprocess.run(["git", "-C", str(repo_dir), "merge", "--ff-only", "origin/main", "--quiet"], check=True)
    else:
        target_sha = subprocess.check_output(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True).strip()
        if target_sha == prev_sha:
            return {"status": "noop", "sha": target_sha}

    san = repo_dir / "scripts" / "sanitize_check.py"
    if san.exists():
        r_san = subprocess.run([sys.executable, str(san)], cwd=str(repo_dir), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        if r_san.returncode != 0:
            return {"status": "rejected_sanitize", "sha": target_sha, "detail": (r_san.stderr or r_san.stdout).strip()[:240]}

    if dry_run:
        return {"status": "dry_run_ok", "prev_sha": prev_sha, "target_sha": target_sha}

    snap = snapshot_bin(bin_dir, backups_dir, prev_sha or "initial")
    deployed: list[str] = []
    try:
        deployed = deploy_files_from_repo(repo_dir, bin_dir)
        ok, detail = canary_fn(repo_dir, bin_dir, skip_tasks_list=skip_tasks_list)
    except Exception as exc:
        ok, detail = False, f"deploy/canary exception ({type(exc).__name__}): {exc}"
    if not ok:
        restored = restore_snapshot(snap, bin_dir, deployed_files=deployed or None)
        log_rollback(alert_log, detail, snap)
        return {
            "status": "rolled_back",
            "sha": target_sha,
            "restored_files": restored,
            "snapshot": str(snap),
            "reason": detail,
        }

    # Keep delivery dynamic model patch synced if delivery plugin exists on this host
    patcher_warning = ""
    delivery_dir = hub_root / "app" / "plugins" / "delivery"
    patcher = bin_dir / "patch_delivery_dynamic_model.py"
    if delivery_dir.is_dir() and patcher.exists():
        r_patch = subprocess.run(
            [sys.executable, str(patcher), "--delivery-dir", str(delivery_dir)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        if r_patch.returncode != 0:
            patcher_warning = (r_patch.stderr or r_patch.stdout or f"rc={r_patch.returncode}").strip()[:200]

    # Record current log byte offsets so Tier-3 post-deploy rollback only inspects NEW post-deploy tracebacks.
    state_dir = hub_root / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    log_offsets: dict[str, int] = {}
    ldir = hub_root / "logs"
    for fname in ("watchdog-cron.log", "gpu-lane.log"):
        fp = ldir / fname
        if fp.is_file():
            try:
                log_offsets[fname] = fp.stat().st_size
            except OSError:
                pass
    (state_dir / "deployed_log_offsets.json").write_text(
        json.dumps({"sha": target_sha, "ts": time.time(), "offsets": log_offsets}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    sha_file.write_text(target_sha + "\n", encoding="utf-8")
    (bin_dir / "deployed_files.json").write_text(json.dumps(deployed, indent=2) + "\n", encoding="utf-8")
    out = {
        "status": "deployed",
        "prev_sha": prev_sha,
        "sha": target_sha,
        "deployed_count": len(deployed),
        "ignored_non_hub": ignored_non_hub,
        "snapshot": str(snap),
    }
    if patcher_warning:
        out["patcher_warning"] = patcher_warning
    return out


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Tier-3 safe canary deployer with instant rollback.")
    ap.add_argument("--repo-dir", type=Path, default=HUB_ROOT / "autoloop-hub-mirror", help="Clean local clone of autoloop-hub")
    ap.add_argument("--hub-root", type=Path, default=HUB_ROOT, help="Target hub root directory")
    ap.add_argument("--dry-run", action="store_true", help="Check diff & sanitize gate without deploying")
    ap.add_argument("--rollback", action="store_true", help="Immediately restore the latest backup snapshot")
    ap.add_argument("--skip-fetch", action="store_true", help="Deploy from current local HEAD without git fetch")
    args = ap.parse_args(argv)

    if args.rollback:
        snap = latest_snapshot(args.hub_root / "backups")
        if snap is None:
            print("ROLLBACK_NONE no backup snapshot found")
            return 1
        restored = restore_snapshot(snap, args.hub_root / "bin")
        print(f"ROLLBACK_OK snapshot={snap.name} restored={restored}")
        return 0

    result = safe_deploy(args.repo_dir.expanduser(), args.hub_root.expanduser(), dry_run=args.dry_run, skip_git_fetch=args.skip_fetch)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] in ("noop", "deployed", "dry_run_ok", "skipped_non_hub_only") else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
