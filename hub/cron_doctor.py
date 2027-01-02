#!/usr/bin/env python3
"""Synthetic full-chain health doctor for Autoloop Hub (models, vm-ci profiles, memory/brain, repo drift).

Designed to catch silent operational breakages (retired model aliases, missing vm-ci profiles,
broken CLI imports, git drift, or brain merge conflicts) BEFORE scheduled tasks fail.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request

_SELF_DIR = Path(__file__).resolve().parent
for _cand in (_SELF_DIR, _SELF_DIR.parent / "memory"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

import brain_index  # noqa: E402
import hub_config  # noqa: E402

ROOT = hub_config.ROOT
AVAILABLE_MODELS_RE = re.compile(r"Available models:\s*\n((?:\s+\S[^\n]*\n?)+)")
VM_CHECKS_KEY_RE = re.compile(r"['\"]([A-Za-z0-9_.-]+)['\"]\s*:")


def _safe_print_json(payload: dict) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        print(text)
    except UnicodeEncodeError:
        print(json.dumps(payload, ensure_ascii=True, indent=2))


def _build_script_cmd(bin_path: str, args: list[str]) -> list[str]:
    if os.name == "nt" and Path(bin_path).suffix.lower() not in {".exe", ".cmd", ".bat", ".com"}:
        return [sys.executable, bin_path, *args]
    return [bin_path, *args]


def check_vm_ci_profiles(
    vm_ci_path: Path | None = None,
    *,
    required_repos: list[str] | None = None,
) -> dict:
    """Verify every auto-enqueue / selfheal repo has a registered profile in ~/agent-ci/bin/vm-ci.py."""
    path = vm_ci_path if vm_ci_path is not None else (Path.home() / "agent-ci" / "bin" / "vm-ci.py")
    if not path.is_file():
        return {"ok": True, "status": "skipped_no_vm_ci", "missing": [], "profiles": []}

    raw = path.read_text(encoding="utf-8", errors="replace")
    m = re.search(r"CHECKS\s*=\s*\{([\s\S]*?)\n\}", raw)
    profiles = sorted(set(VM_CHECKS_KEY_RE.findall(m.group(1)))) if m else []

    if required_repos is None:
        scfg = hub_config.scheduler_config()
        repos = list(scfg.get("auto_enqueue_repos") or [])
        hcfg = hub_config.load_hub_config()
        sh_repo = str(hcfg.get("selfheal_repo") or "").strip()
        if sh_repo:
            repos.append(sh_repo)
        # Also include default repo if enabled and not placeholder
        drepo = hub_config.get_default_repo()
        if drepo and "<your-" not in drepo:
            repos.append(drepo)
        required_repos = sorted(set(r for r in repos if r and "<your-" not in r))

    missing: list[dict] = []
    for repo in required_repos:
        prof = hub_config.vm_profile(repo)
        if prof not in profiles:
            missing.append({"repo": repo, "profile": prof})

    return {
        "ok": len(missing) == 0,
        "status": "ok" if not missing else "missing_profiles",
        "profiles": profiles,
        "missing": missing,
    }


def check_model_channels(
    *,
    root: Path | None = None,
    skip_llm: bool = False,
    runner=None,
    http_probe=None,
    mac_gemini_probe=None,
) -> dict:
    """Probe DeepSeek endpoint, agy-ask (Gemini), and codex-worker availability & model validity."""
    rdir = Path(root) if root is not None else hub_config.ROOT
    run_fn = runner or subprocess.run
    checks: dict[str, dict] = {}

    # 1. DeepSeek endpoint reachability / key check
    scfg = hub_config.scheduler_config()
    ds = scfg.get("deepseek") if isinstance(scfg.get("deepseek"), dict) else {}
    base_url = (os.environ.get("DEEPSEEK_BASE_URL") or str(ds.get("base_url") or "")).strip().rstrip("/")
    env_key = str(ds.get("env_key") or "DEEPSEEK_API_KEY").strip() or "DEEPSEEK_API_KEY"
    api_key = (os.environ.get(env_key) or "").strip()
    ds_model = (os.environ.get("DEEPSEEK_MODEL") or str(ds.get("model") or "deepseek-chat")).strip()
    if skip_llm:
        checks["deepseek"] = {"ok": True, "status": "skipped", "model": ds_model}
    elif not base_url or not api_key:
        checks["deepseek"] = {"ok": False, "status": "unconfigured", "env_key": env_key}
    else:
        url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
        if callable(http_probe):
            checks["deepseek"] = http_probe(url, ds_model, api_key)
        else:
            import http.client  # noqa: E402
            body = json.dumps({
                "model": ds_model,
                "max_tokens": 8,
                "temperature": 0.0,
                "messages": [{"role": "user", "content": "Reply OK"}],
            }).encode("utf-8")
            try:
                req = urllib.request.Request(
                    url,
                    data=body,
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=25) as resp:
                    ok_status = 200 <= getattr(resp, "status", 200) < 300
                checks["deepseek"] = {"ok": ok_status, "status": "ok" if ok_status else "http_error", "model": ds_model}
            except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
                checks["deepseek"] = {
                    "ok": False,
                    "status": "error",
                    "model": ds_model,
                    "error": brain_index.sanitize_brain_text(str(exc))[:160],
                }

    # 2. Gemini (`agy-ask`) live probe with automatic Available models extraction on drift
    agy_bin = shutil.which("agy-ask") or str(Path.home() / ".local" / "bin" / "agy-ask")
    agy_exists = bool(shutil.which("agy-ask") or Path(agy_bin).is_file())
    if skip_llm:
        checks["gemini_agy"] = {"ok": True, "status": "skipped", "installed": agy_exists}
    elif not agy_exists:
        checks["gemini_agy"] = {"ok": False, "status": "not_installed"}
    else:
        import channel_failover  # noqa: E402
        health_path = rdir / "state" / "channel_health.json"
        err_blob = ""
        probe_ok = False
        try:
            proc = run_fn(
                _build_script_cmd(agy_bin, ["--review", "--timeout", "45"]),
                input="Reply strictly with OK.",
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                check=False,
                **hub_config.subprocess_kwargs(),
            )
            if proc.returncode == 0 and (proc.stdout or "").strip():
                probe_ok = True
            else:
                err_blob = f"{proc.stderr or ''}\n{proc.stdout or ''}"
        except (OSError, subprocess.TimeoutExpired) as exc:
            err_blob = type(exc).__name__

        if probe_ok:
            rec_info = channel_failover.mark_slot_healthy("gemini", "local-agy", state_path=health_path)
            checks["gemini_agy"] = {
                "ok": True,
                "status": "recovered" if rec_info.get("recovered") else "ok",
            }
        else:
            m_avail = AVAILABLE_MODELS_RE.search(err_blob)
            avail = [ln.strip() for ln in m_avail.group(1).splitlines() if ln.strip()] if m_avail else []
            channel_failover.mark_slot_failed("gemini", "local-agy", err_blob, state_path=health_path)
            mac_ok = False
            mac_err = ""
            probed_mac = False
            if callable(mac_gemini_probe):
                probed_mac = True
                mac_ok, _, mac_err = mac_gemini_probe("Reply strictly with OK.")
            elif (rdir / "config.json").is_file() and (rdir / "rules.json").is_file():
                probed_mac = True
                mac_ok, _, mac_err = channel_failover._run_mac_hub_gemini(
                    "Reply strictly with OK.", root=rdir, timeout=90
                )
            if probed_mac:
                if mac_ok:
                    channel_failover.mark_slot_healthy("gemini", "mac-main-agy", state_path=health_path)
                else:
                    channel_failover.mark_slot_failed("gemini", "mac-main-agy", mac_err or "mac_probe_failed", state_path=health_path)
            if mac_ok and not avail:
                checks["gemini_agy"] = {
                    "ok": True,
                    "status": "failover_mac_active",
                    "primary_error": brain_index.sanitize_brain_text(err_blob.strip())[:200],
                }
            else:
                checks["gemini_agy"] = {
                    "ok": False,
                    "status": "invalid_model" if avail else "failed",
                    "error": brain_index.sanitize_brain_text(err_blob.strip())[:200],
                    "available_models": avail[:10],
                }

    # 3. Codex (`codex-worker`) dry-run config resolution probe
    codex_bin = shutil.which("codex-worker") or str(Path.home() / ".local" / "bin" / "codex-worker")
    codex_exists = bool(shutil.which("codex-worker") or Path(codex_bin).is_file())
    if not codex_exists:
        checks["codex_worker"] = {"ok": False, "status": "not_installed"}
    else:
        try:
            proc = run_fn(
                _build_script_cmd(codex_bin, ["--mode", "review", "--dry-run", "ping"]),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
                check=False,
                **hub_config.subprocess_kwargs(),
            )
            checks["codex_worker"] = {
                "ok": proc.returncode == 0,
                "status": "ok" if proc.returncode == 0 else "failed",
                "error": "" if proc.returncode == 0 else brain_index.sanitize_brain_text((proc.stderr or proc.stdout).strip())[:160],
            }
        except (OSError, subprocess.TimeoutExpired) as exc:
            checks["codex_worker"] = {"ok": False, "status": "error", "error": type(exc).__name__}

    overall_ok = all(bool(v.get("ok")) for v in checks.values())
    return {"ok": overall_ok, "channels": checks}


def check_memory_and_brain(
    root: Path = ROOT,
    *,
    brain_dir: Path | None = None,
    runner=None,
) -> dict:
    """Verify publish_shared_memory CLI syntax/check and private brain git has zero merge conflicts."""
    run_fn = runner or subprocess.run
    root = Path(root)
    res: dict[str, dict] = {}

    pub_script = root / "bin" / "publish_shared_memory.py"
    if not pub_script.is_file():
        pub_script = _SELF_DIR.parent / "memory" / "publish_shared_memory.py"
    if pub_script.is_file():
        try:
            proc = run_fn(
                [sys.executable, str(pub_script), "--help"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
                **hub_config.subprocess_kwargs(),
            )
            res["publish_shared_memory"] = {
                "ok": proc.returncode == 0,
                "status": "ok" if proc.returncode == 0 else "cli_error",
                "error": "" if proc.returncode == 0 else brain_index.sanitize_brain_text((proc.stderr or proc.stdout).strip())[:160],
            }
        except (OSError, subprocess.TimeoutExpired) as exc:
            res["publish_shared_memory"] = {"ok": False, "status": "error", "error": type(exc).__name__}
    else:
        res["publish_shared_memory"] = {"ok": True, "status": "not_present"}

    bcfg = hub_config.brain_sync_config()
    if brain_dir is not None:
        bdir = Path(brain_dir)
    else:
        raw_bdir = os.path.expanduser(str(bcfg.get("repo_dir") or "brain"))
        bdir = Path(raw_bdir)
        if not bdir.is_absolute():
            bdir = root / bdir
    if (bdir / ".git").exists():
        try:
            st = run_fn(
                ["git", "-C", str(bdir), "status", "--porcelain"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
                **hub_config.subprocess_kwargs(),
            )
            conflicts = [
                ln for ln in (st.stdout or "").splitlines()
                if len(ln) >= 2 and ln[:2] in ("UU", "AA", "DD", "AU", "UA", "DU", "UD")
            ]
            res["brain_git"] = {
                "ok": st.returncode == 0 and not conflicts,
                "status": "conflict" if conflicts else ("ok" if st.returncode == 0 else "git_error"),
                "conflict_count": len(conflicts),
            }
        except (OSError, subprocess.TimeoutExpired) as exc:
            res["brain_git"] = {"ok": False, "status": "error", "error": type(exc).__name__}
    else:
        res["brain_git"] = {"ok": True, "status": "not_git_vault"}

    return {"ok": all(v.get("ok") for v in res.values()), "components": res}


def check_repo_drift(
    repo_dir: Path | None,
    *,
    auto_ff: bool = False,
    runner=None,
) -> dict:
    """Check if local autoloop-hub checkout is behind origin/main; optionally fast-forward cleanly."""
    if repo_dir is None or not (Path(repo_dir) / ".git").exists():
        return {"ok": True, "status": "skipped_no_repo", "behind": 0}
    run_fn = runner or subprocess.run
    rdir = Path(repo_dir)
    git_bin = hub_config.resolve_cmd("git")
    sp_kw = {"capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace", "check": False, **hub_config.subprocess_kwargs()}
    try:
        run_fn([git_bin, "-C", str(rdir), "fetch", "origin", "main", "--quiet"], timeout=30, **sp_kw)
        branch = (run_fn([git_bin, "-C", str(rdir), "branch", "--show-current"], timeout=10, **sp_kw).stdout or "").strip()
        dirty = bool((run_fn([git_bin, "-C", str(rdir), "status", "--porcelain"], timeout=10, **sp_kw).stdout or "").strip())
        cnt_p = run_fn([git_bin, "-C", str(rdir), "rev-list", "--count", "HEAD..origin/main"], timeout=10, **sp_kw)
        behind = int((cnt_p.stdout or "0").strip()) if cnt_p.returncode == 0 and (cnt_p.stdout or "").strip().isdigit() else 0
        updated = False
        if auto_ff and behind > 0 and branch == "main" and not dirty:
            ff = run_fn([git_bin, "-C", str(rdir), "merge", "--ff-only", "origin/main"], timeout=30, **sp_kw)
            if ff.returncode == 0:
                updated = True
                behind = 0
        return {
            "ok": behind == 0,
            "status": "fast_forwarded" if updated else ("ok" if behind == 0 else "behind_origin_main"),
            "branch": branch,
            "dirty": dirty,
            "behind": behind,
            "updated": updated,
        }
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "status": "error", "error": type(exc).__name__, "behind": 0}


def run_doctor(
    root: Path = ROOT,
    *,
    vm_ci_path: Path | None = None,
    brain_dir: Path | None = None,
    repo_dir: Path | None = None,
    skip_llm: bool = False,
    auto_ff: bool = False,
    emit_alert: bool = False,
    runner=None,
    http_probe=None,
) -> dict:
    """Run all synthetic checks and optionally emit ONE deduplicated domestic Feishu alert on failures."""
    root = Path(root)
    vm_res = check_vm_ci_profiles(vm_ci_path=vm_ci_path)
    model_res = check_model_channels(root=root, skip_llm=skip_llm, runner=runner, http_probe=http_probe)
    mem_res = check_memory_and_brain(root=root, brain_dir=brain_dir, runner=runner)
    drift_res = check_repo_drift(repo_dir, auto_ff=auto_ff, runner=runner)

    failures: list[str] = []
    if not vm_res["ok"]:
        miss_txt = ", ".join(f"{m['repo']}({m['profile']})" for m in vm_res.get("missing") or [])
        failures.append(f"vm-ci.py 缺少隔离检查档位：{miss_txt}")
    for name, st in (model_res.get("channels") or {}).items():
        if not st.get("ok"):
            extra = f"；可用模型: {', '.join(st['available_models'][:4])}" if st.get("available_models") else ""
            failures.append(f"模型通道 `{name}` 异常（{st.get('status')}）：{st.get('error', '')}{extra}")
    for name, st in (mem_res.get("components") or {}).items():
        if not st.get("ok"):
            failures.append(f"记忆/脑库组件 `{name}` 异常（{st.get('status')}）：{st.get('error', '')}")
    if not drift_res["ok"]:
        failures.append(f"本地仓库落后 origin/main {drift_res.get('behind', 0)} 个提交（branch={drift_res.get('branch')}, dirty={drift_res.get('dirty')}）")

    report = {
        "ok": len(failures) == 0,
        "failures": failures,
        "checks": {
            "vm_profiles": vm_res,
            "models": model_res,
            "memory_and_brain": mem_res,
            "repo_drift": drift_res,
        },
    }

    if emit_alert and failures:
        import scheduler_worker  # noqa: E402

        alert_md = "### Autoloop 全链路体检告警\n" + "\n".join(f"- {brain_index.sanitize_brain_text(f)}" for f in failures)
        push_res = scheduler_worker.push_digest_to_feishu(
            root,
            alert_md,
            {"items": []},
            force_push=False,
            hash_filename="last_doctor_alert_hash.txt",
            idempotency_prefix="autoloop-doctor",
            runner=runner,
        )
        if not push_res.get("sent") and push_res.get("reason") == "duplicate_digest":
            push_res = {**push_res, "reason": "duplicate_alert"}
        report["feishu_alert"] = push_res
    elif emit_alert and not failures:
        # Clear dedup hash on recovery so a future recurrence of the same failure alerts immediately.
        (root / "state" / "last_doctor_alert_hash.txt").unlink(missing_ok=True)
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Synthetic full-chain health doctor for Autoloop Hub.")
    ap.add_argument("--root", default=str(ROOT), help="Hub root directory")
    ap.add_argument("--vm-ci", default=None, help="Optional path to vm-ci.py")
    ap.add_argument("--brain-dir", default=None, help="Optional path to private brain git dir")
    ap.add_argument("--repo-dir", default=None, help="Optional local autoloop-hub checkout for drift check")
    ap.add_argument("--skip-llm", action="store_true", help="Skip live LLM calls")
    ap.add_argument("--auto-ff", action="store_true", help="Auto fast-forward clean main checkout when behind")
    ap.add_argument("--emit-alert", action="store_true", help="Push deduplicated domestic Feishu alert on failures")
    ap.add_argument("--json", action="store_true", help="Output JSON summary")
    args = ap.parse_args(argv)

    rep = run_doctor(
        Path(os.path.expanduser(args.root)),
        vm_ci_path=Path(os.path.expanduser(args.vm_ci)) if args.vm_ci else None,
        brain_dir=Path(os.path.expanduser(args.brain_dir)) if args.brain_dir else None,
        repo_dir=Path(os.path.expanduser(args.repo_dir)) if args.repo_dir else None,
        skip_llm=args.skip_llm,
        auto_ff=args.auto_ff,
        emit_alert=args.emit_alert,
    )
    _safe_print_json(rep)
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
