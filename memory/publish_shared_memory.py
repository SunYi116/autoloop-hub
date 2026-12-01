#!/usr/bin/env python3
"""Validate the shared-memory source, install locally, and optionally broadcast to enrolled nodes.

Environment decoupling:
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
import tempfile
import time

import shared_memory as memory

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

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
    installer = node_cfg.get("installer") or "~/.agent-autoloop/bin/shared_memory.py"
    return [python_bin, os.path.expanduser(installer), "install", payload]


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


def _publish_inner(check_only: bool) -> None:
    bundle = memory.compile_source(SOURCE)
    nodes = load_nodes()

    # Single-machine mode (no remote nodes configured or no hub rules.json)
    if not nodes or not RULES.exists() or not HUB.exists():
        if check_only:
            print(f"LOCAL_ONLY {bundle['revision']}")
            return
        memory.install(bundle)
        print(f"Local {bundle['revision']}", flush=True)
        return

    original = RULES.read_bytes()
    new_rules = add_routes(json.loads(original), bundle, nodes)
    with tempfile.NamedTemporaryFile(dir=RULES.parent, suffix=".json") as stage:
        stage.write(json.dumps(new_rules, ensure_ascii=False, indent=2).encode() + b"\n")
        stage.flush()
        subprocess.run([str(HUB), "check", stage.name], check=True)
        if check_only:
            print(bundle["revision"])
            return
        if RULES.read_bytes() != original:
            raise RuntimeError("Autoloop rules changed while preparing memory")
        memory.install(bundle)
        if RULES.read_bytes() != original:
            raise RuntimeError("Autoloop rules changed while installing memory")
        memory.atomic(RULES, Path(stage.name).read_bytes())

    print("Hub " + bundle["revision"], flush=True)
    expected = {
        f"shared-memory-{node_name}": f"{(cfg.get('label') or f'同步共享记忆 · {node_name}')} · {bundle['revision']}"
        for node_name, cfg in nodes.items()
    }
    deadline = time.monotonic() + 25
    while True:
        state = json.loads(subprocess.check_output([str(HUB), "status", "--json"], timeout=8))
        names = {agent["id"]: agent["name"] for agent in state.get("agents", [])}
        if all(names.get(key) == value for key, value in expected.items()):
            break
        if time.monotonic() >= deadline:
            raise RuntimeError("Waiting for the hub to reload the new memory revision")
        time.sleep(1)

    for node_name, cfg in nodes.items():
        label = cfg.get("label") or f"同步共享记忆 · {node_name}"
        subprocess.run(
            [str(HUB), "run", label, "--subject", f"memory-{bundle['revision']}", "--reason", f"同步共享记忆 {bundle['revision']}"],
            check=True,
        )


def publish(check_only: bool) -> None:
    lock_path = memory.ROOT / "shared-memory/publish.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        if fcntl is not None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        _publish_inner(check_only)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    publish(parser.parse_args().check)
