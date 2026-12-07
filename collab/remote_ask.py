#!/usr/bin/env python3
"""Unified runner for agy-ask and codex-worker (works locally or via SSH on a remote host)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

DENY_TOOLS = [
    "read_file(*)",
    "write_file(*)",
    "command(*)",
    "mcp(*)",
    "read_url(*)",
    "execute_url(*)",
    "download_url(*)",
]


def configure_stdio() -> None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def resolve_cli(explicit: str | None, env_key: str, default_name: str) -> str:
    raw = explicit or os.environ.get(env_key) or default_name
    expanded = os.path.expanduser(os.path.expandvars(raw))
    if os.path.sep in expanded or (os.path.altsep and os.path.altsep in expanded):
        if Path(expanded).is_file():
            return expanded
        raise FileNotFoundError(f"CLI binary not found at: {expanded}")
    found = shutil.which(expanded)
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / default_name
    if fallback.is_file():
        return str(fallback)
    raise FileNotFoundError(f"`{default_name}` not found in PATH or ~/.local/bin")


def build_gemini_cmd(req: dict, agy_bin: str) -> list[str]:
    wait = max(30, min(900, int(req.get("timeout", 600))))
    settings = json.dumps({"useG1Credits": False, "permissions": {"deny": DENY_TOOLS}})
    cmd = [
        agy_bin,
        "--settings", settings,
        "--sandbox",
        "--disable-slash-commands",
        "-p", req["prompt"],
        "--output-format", "json",
        "--print-timeout", f"{wait}s",
    ]
    if req.get("model"):
        cmd.extend(["--model", str(req["model"])])
    return cmd


def build_codex_cmd(req: dict, codex_bin: str, out_path: Path) -> list[str]:
    mode = req.get("mode", "review")
    model = req.get("model") or os.environ.get("AUTOLOOP_CODEX_MODEL") or "gpt-6.2-sol"
    effort = req.get("effort", "high")
    sandbox = "workspace-write" if mode == "dev" else "read-only"
    return [
        codex_bin,
        "exec",
        "--ignore-user-config",
        "--disable", "memories",
        "--skip-git-repo-check",
        "--sandbox", sandbox,
        "-m", str(model),
        "-c", f'model_reasoning_effort="{effort}"',
        "-c", 'approval_policy="never"',
        "-o", str(out_path),
        "-",
    ]


def run_gemini(req: dict) -> dict:
    wait = max(30, min(900, int(req.get("timeout", 600))))
    try:
        agy_bin = resolve_cli(req.get("bin"), "AGY_BIN", "agy")
    except FileNotFoundError as exc:
        return {"ok": False, "error": str(exc)}
    cmd = build_gemini_cmd(req, agy_bin)
    if req.get("dry_run"):
        return {"ok": True, "dry_run": True, "cmd": cmd}
    with tempfile.TemporaryDirectory(prefix="autoloop-gemini-") as workdir:
        try:
            res = subprocess.run(
                cmd,
                cwd=workdir,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=wait + 15,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"timeout after {wait}s"}
        except OSError as exc:
            return {"ok": False, "error": f"failed to launch agy: {exc}"}
    try:
        data = json.loads(res.stdout)
    except ValueError:
        data = {}
    if res.returncode == 0 and data.get("status") == "SUCCESS":
        return {"ok": True, "response": data.get("response", ""), "duration": data.get("duration_seconds")}
    msg = (res.stderr + " " + str(data.get("error", ""))).strip()
    return {"ok": False, "error": msg or f"agy exited {res.returncode}"}


def run_codex(req: dict) -> dict:
    wait = max(30, min(900, int(req.get("timeout", 600))))
    try:
        codex_bin = resolve_cli(req.get("bin"), "CODEX_BIN", "codex")
    except FileNotFoundError as exc:
        return {"ok": False, "error": str(exc)}
    cwd = os.path.expanduser(req.get("cwd") or ".")
    if not Path(cwd).is_dir():
        return {"ok": False, "error": f"working directory not found: {cwd}"}
    with tempfile.NamedTemporaryFile(prefix="autoloop-codex-out-", suffix=".md", delete=False) as tf:
        out_path = Path(tf.name)
    try:
        cmd = build_codex_cmd(req, codex_bin, out_path)
        if req.get("dry_run"):
            return {"ok": True, "dry_run": True, "cwd": cwd, "cmd": cmd}
        res = subprocess.run(
            cmd,
            input=req["prompt"],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=wait,
        )
        reply = out_path.read_text(encoding="utf-8").strip() if out_path.exists() else ""
        if res.returncode == 0 and reply:
            return {"ok": True, "response": reply}
        err = (res.stderr or res.stdout or f"codex exited {res.returncode}").strip()
        return {"ok": False, "error": err[-1200:]}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"timeout after {wait}s"}
    finally:
        out_path.unlink(missing_ok=True)


def execute_request(req: dict) -> dict:
    target = req.get("target")
    if target == "gemini":
        return run_gemini(req)
    if target == "codex":
        return run_codex(req)
    return {"ok": False, "error": f"unknown target: {target}"}


def resolve_ssh_bin(name: str = "ssh") -> str:
    env_key = "AUTOLOOP_SSH_BIN" if name == "ssh" else "AUTOLOOP_SCP_BIN"
    if os.environ.get(env_key):
        return os.environ[env_key]
    if os.name == "nt":
        git_bin = shutil.which("git")
        if git_bin:
            cand = Path(git_bin).resolve().parent.parent / "usr" / "bin" / f"{name}.exe"
            if cand.is_file():
                return str(cand)
    return name


def dispatch(req: dict, ssh_host: str | None = None, remote_runner: str = "~/.agent-autoloop/bin/remote_ask.py") -> dict:
    """Run locally when ssh_host is unset, or forward over SSH to remote_ask.py."""
    if not ssh_host:
        return execute_request(req)
    if req.get("dry_run"):
        return {
            "ok": True,
            "dry_run": True,
            "transport": "ssh",
            "ssh_host": ssh_host,
            "remote_cmd": f"python3 {remote_runner}",
            "request": req,
        }
    import base64, uuid
    timeout = max(30, min(900, int(req.get("timeout", 600))))
    raw_json = json.dumps(req, ensure_ascii=False).encode("utf-8")
    b64 = base64.b64encode(raw_json).decode("ascii")
    tmp_local = None
    remote_tmp = None
    try:
        if len(b64) <= 5000:
            remote_cmd = f"python3 {remote_runner} --b64 {b64}"
        else:
            remote_tmp = f"/tmp/autoloop-req-{uuid.uuid4().hex}.json"
            with tempfile.NamedTemporaryFile("wb", suffix=".json", delete=False) as tf:
                tmp_local = Path(tf.name)
                tf.write(raw_json)
            scp_res = subprocess.run(
                [resolve_ssh_bin("scp"), "-O", "-q", "-o", "BatchMode=yes", str(tmp_local), f"{ssh_host}:{remote_tmp}"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            if scp_res.returncode != 0:
                return {"ok": False, "error": f"scp upload failed: {(scp_res.stderr or scp_res.stdout).strip()}"}
            remote_cmd = f"python3 {remote_runner} --file {remote_tmp}"
        res = subprocess.run(
            [resolve_ssh_bin("ssh"), "-n", "-o", "BatchMode=yes", ssh_host, remote_cmd],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout + 30,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"ssh transport timeout after {timeout + 30}s"}
    finally:
        if tmp_local is not None:
            tmp_local.unlink(missing_ok=True)
    raw_out = res.stdout.strip()
    if raw_out:
        try:
            return json.loads(raw_out)
        except ValueError:
            lines = [line for line in raw_out.split("\n") if line.strip()]
            if lines:
                try:
                    return json.loads(lines[-1])
                except ValueError:
                    pass
    return {"ok": False, "error": (res.stderr or res.stdout or f"ssh exited {res.returncode}").strip()}


def main() -> int:
    import base64
    configure_stdio()
    if len(sys.argv) == 3 and sys.argv[1] == "--b64":
        req = json.loads(base64.b64decode(sys.argv[2]).decode("utf-8"))
    elif len(sys.argv) == 3 and sys.argv[1] == "--file":
        fp = Path(sys.argv[2])
        try:
            req = json.loads(fp.read_text(encoding="utf-8"))
        finally:
            fp.unlink(missing_ok=True)
    else:
        req = json.loads(sys.stdin.read())
    out = execute_request(req)
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
