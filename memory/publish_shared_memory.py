#!/usr/bin/env python3
"""Validate the shared-memory source, install locally, and optionally broadcast to enrolled nodes.

Cross-platform (Windows / macOS / Linux):
- Single-machine mode (default when ~/.agent-autoloop/nodes.json is absent or empty):
  validates and installs shared memory locally without requiring agent-autoloop Hub or SSH.
- Multi-machine mode: reads remote worker topology from ~/.agent-autoloop/nodes.json
  (see configs/nodes.example.json) and publishes via agent-autoloop Hub.
"""
from __future__ import annotations
import argparse
import base64
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

import shared_memory as memory

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None

HUB = Path(os.environ.get("AUTOLOOP_BIN") or shutil.which("agent-autoloop") or (memory.HOME / ".local/bin/agent-autoloop"))
SOURCE = memory.ROOT / "shared-memory/source"
RULES = memory.ROOT / "rules.json"
NODES_CONFIG = memory.ROOT / "nodes.json"


def load_nodes() -> dict:
    if not NODES_CONFIG.exists():
        return {}
    data = json.loads(NODES_CONFIG.read_text(encoding="utf-8"))
    return data.get("nodes", {}) if isinstance(data, dict) else {}


def build_node_command(node_cfg: dict, body: bytes, payload: str, section: str) -> list[str]:
    node_os = (node_cfg.get("os") or "").lower()
    if node_os == "windows":
        windows = Path(__file__).with_name("shared-memory-windows.ps1").read_text(encoding="utf-8")
        compressed = base64.b64encode(gzip.compress(body, mtime=0)).decode()
        windows = (
            windows.replace("__BUNDLE__", compressed)
            .replace("__HASH__", hashlib.sha256(body).hexdigest())
            .replace("__SECTION__", section)
        )
        script = base64.b64encode(gzip.compress(windows.encode("utf-8"), mtime=0)).decode()
        loader = (
            "$ErrorActionPreference='Stop';"
            "$stream=[IO.MemoryStream]::new([Convert]::FromBase64String('" + script + "'));"
            "$gzip=[IO.Compression.GZipStream]::new($stream,[IO.Compression.CompressionMode]::Decompress);"
            "$reader=[IO.StreamReader]::new($gzip,[Text.Encoding]::UTF8);"
            "try{$script=$reader.ReadToEnd()}finally{$reader.Dispose();$gzip.Dispose();$stream.Dispose()};"
            "& ([ScriptBlock]::Create($script))"
        )
        if len(loader) > 30000:
            raise ValueError("Shared memory is too large for the Windows worker")
        return ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", loader]

    python_bin = node_cfg.get("python_bin") or "python3"
    # Keep '~' unexpanded on the publisher side so each remote host expands its own $HOME!
    installer = node_cfg.get("installer") or "~/.agent-autoloop/bin/shared_memory.py"
    if installer.startswith("~/"):
        rel = installer[2:]
        return [
            python_bin,
            "-c",
            f"import os,runpy,sys;p=os.path.join(os.path.expanduser('~'),{rel!r});sys.argv=[p,'install',sys.argv[1]];runpy.run_path(p,run_name='__main__')",
            payload,
        ]
    return [python_bin, installer, "install", payload]


def add_routes(rules: dict, bundle: dict, nodes: dict) -> dict:
    body = memory.encode(bundle)
    payload = base64.b64encode(body).decode()
    section = base64.b64encode(memory.section(bundle).encode()).decode()

    managed_ids = {f"shared-memory-{name}" for name in nodes}
    rules["rules"] = [r for r in rules.get("rules", []) if r.get("to") not in managed_ids]

    for node_name, cfg in nodes.items():
        agent_id = f"shared-memory-{node_name}"
        worker = cfg["worker"]
        anchor = cfg["anchor"]
        label = cfg.get("label") or f"同步共享记忆 · {node_name}"
        cwd = next((r["cwd"] for r in rules["rules"] if r.get("to") == anchor), str(memory.HOME))
        rules.setdefault("agents", {})[agent_id] = {
            "name": f"{label} · {bundle['revision']}",
            "worker": worker,
            "use": "command",
            "command": build_node_command(cfg, body, payload, section),
            "timeout": int(cfg.get("timeout", 3)),
        }
        rules["rules"].append({
            "name": label,
            "when": {"source": "local", "types": [f"internal.memory.sync.{node_name}"]},
            "to": agent_id,
            "cwd": cwd,
            "parallel": 1,
            "tell": "never",
        })
    return rules


def ensure_repo_docs(source: Path, repositories: tuple[str, ...] | None = None) -> list[str]:
    """Auto-create starter <repo>.md memory files for configured repositories."""
    repos = repositories if repositories is not None else tuple(memory.PROJECTS.keys())
    created: list[str] = []
    source.mkdir(parents=True, exist_ok=True)
    for repo in repos:
        stem = memory.PROJECTS.get(repo) or repo.rsplit("/", 1)[-1].lower()
        if not memory.DOC_NAME.match(stem) or stem in memory.META_DOCUMENTS:
            continue
        target = source / f"{stem}.md"
        if not target.exists():
            starter = (
                f"# {repo}\n\n"
                f"- 仓库：`{repo}`\n"
                f"- 说明：已自动接入 Autoloop 共享记忆；可通过 `remember project --doc {stem} \"<结论>\"` 补充项目事实。\n"
            )
            memory.atomic(target, starter.encode("utf-8"))
            created.append(stem)
    return created


def _publish_inner(check_only: bool) -> None:
    ensure_repo_docs(SOURCE)
    bundle = memory.compile_source(SOURCE)
    nodes = load_nodes()

    if not nodes or not RULES.exists() or not HUB.exists():
        reason = "单机模式" if not nodes else "未检测到本地 Hub rules.json/CLI，仅更新本机"
        if check_only:
            print(f"LOCAL_ONLY {bundle['revision']} ({reason})")
            return
        memory.install(bundle)
        print(f"Local {bundle['revision']} ({reason})", flush=True)
        return

    original = RULES.read_bytes()
    new_rules = add_routes(json.loads(original.decode("utf-8")), bundle, nodes)
    # Windows-safe temp file: close before passing to subprocess or reading back
    fd, stage_name = tempfile.mkstemp(dir=str(RULES.parent), suffix=".json")
    stage_path = Path(stage_name)
    try:
        with os.fdopen(fd, "wb") as stage:
            stage.write(json.dumps(new_rules, ensure_ascii=False, indent=2).encode("utf-8") + b"\n")
        subprocess.run([str(HUB), "check", str(stage_path)], check=True)
        if check_only:
            print(bundle["revision"])
            return
        if RULES.read_bytes() != original:
            raise RuntimeError("Autoloop rules changed while preparing memory")
        memory.install(bundle)
        if RULES.read_bytes() != original:
            raise RuntimeError("Autoloop rules changed while installing memory")
        memory.atomic(RULES, stage_path.read_bytes())
    finally:
        try:
            stage_path.unlink(missing_ok=True)
        except OSError:
            pass

    print("Hub " + bundle["revision"], flush=True)
    expected = {
        f"shared-memory-{node_name}": f"{(cfg.get('label') or f'同步共享记忆 · {node_name}')} · {bundle['revision']}"
        for node_name, cfg in nodes.items()
    }
    deadline = time.monotonic() + 25
    while True:
        state = json.loads(subprocess.check_output([str(HUB), "status", "--json"], timeout=8).decode("utf-8"))
        names = {agent["id"]: agent["name"] for agent in state.get("agents", [])}
        if all(names.get(key) == value for key, value in expected.items()):
            break
        if time.monotonic() >= deadline:
            raise RuntimeError("Waiting for the hub to reload the new memory revision")
        time.sleep(1)

    node_failures: list[str] = []
    for node_name, cfg in nodes.items():
        label = cfg.get("label") or f"同步共享记忆 · {node_name}"
        res = subprocess.run(
            [str(HUB), "run", label, "--subject", f"memory-{bundle['revision']}", "--reason", f"同步共享记忆 {bundle['revision']}"],
            check=False,
        )
        if res.returncode != 0:
            node_failures.append(f"{node_name}(rc={res.returncode})")
    if node_failures:
        raise RuntimeError(f"Shared memory broadcast failed on node(s): {', '.join(node_failures)}")


def publish(check_only: bool) -> None:
    lock_path = memory.ROOT / "shared-memory/publish.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as lock:
        if fcntl is not None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        elif msvcrt is not None:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        try:
            _publish_inner(check_only)
        finally:
            if fcntl is not None:
                try:
                    fcntl.flock(lock, fcntl.LOCK_UN)
                except OSError:
                    pass
            elif msvcrt is not None:
                try:
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass


if __name__ == "__main__":
    for _stream in (sys.stdout, sys.stderr):
        _rec = getattr(_stream, "reconfigure", None)
        if callable(_rec):
            try:
                _rec(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    publish(parser.parse_args().check)
