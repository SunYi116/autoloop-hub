#!/usr/bin/env python3
"""Unified runner for agy-ask and codex-worker (works locally or via SSH on a remote host)."""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:
    tomllib = None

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


def _strip_toml_comment(line: str) -> str:
    in_dq = False
    in_sq = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_dq:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_dq = False
            continue
        if in_sq:
            if ch == "'":
                in_sq = False
            continue
        if ch == '"':
            in_dq = True
        elif ch == "'":
            in_sq = True
        elif ch == "#":
            return line[:idx]
    return line


def _split_toml_path(raw: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    in_dq = False
    in_sq = False
    escaped = False
    for ch in raw:
        if escaped:
            cur.append(ch)
            escaped = False
            continue
        if in_dq:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_dq = False
            else:
                cur.append(ch)
            continue
        if in_sq:
            if ch == "'":
                in_sq = False
            else:
                cur.append(ch)
            continue
        if ch == '"':
            in_dq = True
        elif ch == "'":
            in_sq = True
        elif ch == ".":
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if cur or parts:
        parts.append("".join(cur).strip())
    return [p for p in parts if p]


def _parse_toml_scalar(raw: str):
    val = raw.strip()
    if not val:
        return None
    if val == "true":
        return True
    if val == "false":
        return False
    if val.startswith('"') and val.endswith('"'):
        try:
            return json.loads(val)
        except ValueError:
            return val[1:-1]
    if val.startswith("'") and val.endswith("'"):
        return val[1:-1]
    if val.startswith("[") and val.endswith("]"):
        try:
            return json.loads(val)
        except ValueError:
            try:
                return ast.literal_eval(val)
            except (SyntaxError, ValueError):
                return None
    if val.startswith("{") and val.endswith("}"):
        inner = val[1:-1].strip()
        if not inner:
            return {}
        out = {}
        for item in inner.split(","):
            if "=" not in item:
                continue
            k, v = item.split("=", 1)
            k_parts = _split_toml_path(k.strip())
            parsed_v = _parse_toml_scalar(v)
            if k_parts and parsed_v is not None:
                out[k_parts[-1]] = parsed_v
        return out
    try:
        return int(val)
    except ValueError:
        pass
    try:
        return float(val)
    except ValueError:
        return None


def _parse_codex_provider_config(text: str) -> tuple[str | None, dict]:
    if tomllib is not None:
        try:
            data = tomllib.loads(text)
            provider = data.get("model_provider")
            providers = data.get("model_providers")
            return (
                provider if isinstance(provider, str) else None,
                providers if isinstance(providers, dict) else {},
            )
        except Exception:
            pass

    provider: str | None = None
    providers: dict = {}
    section: list[str] = []
    for raw_line in text.splitlines():
        line = _strip_toml_comment(raw_line).strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]") and not line.startswith("[["):
            section = _split_toml_path(line[1:-1].strip())
            continue
        if "=" not in line:
            continue
        key_raw, val_raw = line.split("=", 1)
        key_parts = _split_toml_path(key_raw.strip())
        if not key_parts:
            continue
        parsed = _parse_toml_scalar(val_raw)
        if parsed is None:
            continue
        if not section and key_parts == ["model_provider"] and isinstance(parsed, str):
            provider = parsed
        elif len(section) >= 2 and section[0] == "model_providers":
            target = providers
            for seg in section[1:] + key_parts[:-1]:
                nxt = target.get(seg)
                if not isinstance(nxt, dict):
                    nxt = {}
                    target[seg] = nxt
                target = nxt
            target[key_parts[-1]] = parsed
    return provider, providers


def _toml_key(seg: str) -> str:
    return seg if re.fullmatch(r"[A-Za-z0-9_-]+", seg) else json.dumps(seg, ensure_ascii=False)


def _toml_value(val) -> str | None:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (int, float)):
        return str(val)
    if isinstance(val, str):
        return json.dumps(val, ensure_ascii=False)
    if isinstance(val, list):
        items = [_toml_value(x) for x in val]
        if any(x is None for x in items):
            return None
        return "[" + ", ".join(items) + "]"  # type: ignore[arg-type]
    return None


def _flatten_toml_overrides(prefix: list[str], mapping: dict, out: list[str]) -> None:
    for key, val in mapping.items():
        path = prefix + [_toml_key(str(key))]
        if isinstance(val, dict):
            _flatten_toml_overrides(path, val, out)
        else:
            rendered = _toml_value(val)
            if rendered is not None:
                out.extend(["-c", f"{'.'.join(path)}={rendered}"])


def codex_provider_overrides() -> list[str]:
    """Forward custom model_provider settings from $CODEX_HOME/config.toml when using --ignore-user-config."""
    codex_home = Path(os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex"))
    cfg_path = codex_home / "config.toml"
    if not cfg_path.is_file():
        return []
    try:
        text = cfg_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    provider, providers = _parse_codex_provider_config(text)
    if not provider:
        return []
    provider_cfg = providers.get(provider)
    if provider == "openai" and not isinstance(provider_cfg, dict):
        return []
    flags = ["-c", f"model_provider={json.dumps(provider, ensure_ascii=False)}"]
    if isinstance(provider_cfg, dict):
        _flatten_toml_overrides(["model_providers", _toml_key(provider)], provider_cfg, flags)
    return flags


def build_codex_cmd(req: dict, codex_bin: str, out_path: Path) -> list[str]:
    mode = req.get("mode", "review")
    model = req.get("model") or os.environ.get("AUTOLOOP_CODEX_MODEL") or "gpt-6.2-sol"
    effort = req.get("effort", "high")
    sandbox = "workspace-write" if mode == "dev" else "read-only"
    return [
        codex_bin,
        "exec",
        "--ignore-user-config",
        *codex_provider_overrides(),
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
