#!/usr/bin/env python3
"""Cross-platform environment detector & installer for autoloop-hub (macOS / Linux / Windows / WSL).

Decouples personal computer environments from the toolkit:
- Detects OS, Python, PATH, and common install locations for agy / codex / claude / gh / node / agent-autoloop.
- Generates ~/.agent-autoloop/collab-config.json with real discovered paths and sensible role defaults.
- Installs collab CLI and local memory tools cleanly on macOS, Linux, and Windows.
"""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
HOME = Path.home()
AUTOLOOP_DIR = HOME / ".agent-autoloop"
LOCAL_BIN = HOME / ".local" / "bin"


def detect_os_label() -> str:
    sys_name = platform.system()
    if sys_name == "Darwin":
        return f"macOS ({platform.machine()})"
    if sys_name == "Windows":
        return f"Windows ({platform.machine()})"
    if sys_name == "Linux":
        try:
            if "microsoft" in Path("/proc/version").read_text(encoding="utf-8", errors="ignore").lower():
                return f"Linux / WSL ({platform.machine()})"
        except OSError:
            pass
        return f"Linux ({platform.machine()})"
    return f"{sys_name} ({platform.machine()})"


def candidate_paths(tool: str) -> list[Path]:
    sys_name = platform.system()
    paths: list[Path] = []
    if tool == "codex":
        if sys_name == "Darwin":
            paths.extend([
                Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"),
                Path("/opt/homebrew/bin/codex"),
                Path("/usr/local/bin/codex"),
            ])
        elif sys_name == "Windows":
            appdata = os.environ.get("APPDATA", "")
            localapp = os.environ.get("LOCALAPPDATA", "")
            if appdata:
                paths.append(Path(appdata) / "npm" / "codex.cmd")
            if localapp:
                base = Path(localapp)
                paths.append(base / "Programs" / "codex" / "codex.exe")
                for pattern in ("Programs/*/codex*.exe", "Programs/*/*/codex.exe", "Packages/OpenAI.*/LocalCache/Local/*/codex.exe"):
                    matches = sorted(base.glob(pattern), key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
                    paths.extend(matches[:3])
        paths.extend([LOCAL_BIN / "codex", HOME / ".npm-global" / "bin" / "codex"])
    elif tool == "agy":
        paths.extend([
            LOCAL_BIN / "agy",
            Path("/opt/homebrew/bin/agy"),
            Path("/usr/local/bin/agy"),
        ])
        if sys_name == "Windows":
            localapp = os.environ.get("LOCALAPPDATA", "")
            if localapp:
                paths.append(Path(localapp) / "Antigravity" / "bin" / "agy.exe")
    elif tool == "claude":
        paths.extend([
            LOCAL_BIN / "claude",
            HOME / ".claude" / "local" / "claude",
            Path("/opt/homebrew/bin/claude"),
            Path("/usr/local/bin/claude"),
        ])
        if sys_name == "Windows":
            appdata = os.environ.get("APPDATA", "")
            if appdata:
                paths.append(Path(appdata) / "npm" / "claude.cmd")
    elif tool == "agent-autoloop":
        paths.extend([LOCAL_BIN / "agent-autoloop", Path("/usr/local/bin/agent-autoloop")])
    return paths


def find_cli(tool: str) -> str | None:
    found = shutil.which(tool)
    if found:
        return found
    for p in candidate_paths(tool):
        if p.is_file():
            return str(p)
    return None


def detect_environment() -> dict:
    tools = {name: find_cli(name) for name in ("agy", "codex", "claude", "gh", "git", "node", "agent-autoloop")}
    return {
        "os": detect_os_label(),
        "python": sys.version.split()[0],
        "home": str(HOME),
        "autoloop_dir": str(AUTOLOOP_DIR),
        "local_bin": str(LOCAL_BIN),
        "in_path": str(LOCAL_BIN) in os.environ.get("PATH", "").split(os.pathsep),
        "tools": tools,
    }


def build_collab_config(env: dict) -> dict:
    template = json.loads((REPO_ROOT / "configs" / "collab-config.example.json").read_text(encoding="utf-8"))
    tools = env["tools"]

    if tools["agy"]:
        template["providers"]["agy_gemini"]["bin"] = tools["agy"]
        template["providers"]["agy_gemini"]["enabled"] = True
        template["providers"]["agy_opus"]["bin"] = tools["agy"]
        template["providers"]["agy_opus"]["enabled"] = True
    else:
        template["providers"]["agy_gemini"]["enabled"] = False
        template["providers"]["agy_opus"]["enabled"] = False

    if tools["codex"]:
        template["providers"]["codex_local"]["bin"] = tools["codex"]
        template["providers"]["codex_local"]["enabled"] = True
    else:
        template["providers"]["codex_local"]["enabled"] = False

    if tools["claude"]:
        template["providers"]["claude_cli"]["bin"] = tools["claude"]
        template["providers"]["claude_cli"]["enabled"] = True
    else:
        template["providers"]["claude_cli"]["enabled"] = False

    # Pick the best available coordinator automatically based on what the user actually has installed
    if tools["claude"]:
        template["roles"]["coordinator"] = "claude_cli"
    elif tools["agy"]:
        template["roles"]["coordinator"] = "agy_gemini"
    elif tools["codex"]:
        template["roles"]["coordinator"] = "codex_local"

    return template


def make_executable(path: Path) -> None:
    if platform.system() != "Windows":
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def install_wrapper(src: Path, dst_bin: Path, is_python: bool = True) -> None:
    dst_bin.parent.mkdir(parents=True, exist_ok=True)
    if platform.system() == "Windows":
        cmd_file = dst_bin.with_suffix(".cmd")
        if is_python:
            cmd_file.write_text(f'@echo off\r\n"{sys.executable}" "{src}" %*\r\n', encoding="utf-8")
        else:
            cmd_file.write_text(f'@echo off\r\n"{src}" %*\r\n', encoding="utf-8")
    else:
        if dst_bin.exists() or dst_bin.is_symlink():
            dst_bin.unlink()
        dst_bin.symlink_to(src)


def print_report(env: dict) -> None:
    print(f"OS        : {env['os']}")
    print(f"Python    : {env['python']}")
    print(f"InstallTo : {env['autoloop_dir']}")
    print(f"BinDir    : {env['local_bin']} ({'in PATH' if env['in_path'] else 'NOT in PATH'})")
    print("\nDetected CLIs:")
    for name, path in env["tools"].items():
        status = f"OK   -> {path}" if path else "NONE -> (未安装，可按需跳过)"
        print(f"  - {name:15s}: {status}")


def install_all(env: dict, force_config: bool) -> None:
    collab_dst = AUTOLOOP_DIR / "bin" / "collab"
    bin_dst = AUTOLOOP_DIR / "bin"
    collab_dst.mkdir(parents=True, exist_ok=True)
    bin_dst.mkdir(parents=True, exist_ok=True)
    LOCAL_BIN.mkdir(parents=True, exist_ok=True)

    for tool in ("collab-dispatch", "agy-ask", "codex-worker", "ask-gemini", "ask-codex"):
        dst = collab_dst / tool
        shutil.copy2(REPO_ROOT / "collab" / tool, dst)
        make_executable(dst)
        install_wrapper(dst, LOCAL_BIN / tool, is_python=True)
        print(f"[OK] installed {tool}")

    remote_ask_src = REPO_ROOT / "collab" / "remote_ask.py"
    for target_dir in (collab_dst, bin_dst):
        dst = target_dir / "remote_ask.py"
        shutil.copy2(remote_ask_src, dst)
        make_executable(dst)
    print("[OK] installed remote_ask.py (单机本地执行 / 可选 SSH 跨机执行通用引擎)")

    for mem_file in ("remember.py", "shared_memory.py", "publish_shared_memory.py", "sync_agent_rules.py", "shared-memory-windows.ps1"):
        dst = bin_dst / mem_file
        shutil.copy2(REPO_ROOT / "memory" / mem_file, dst)
        if mem_file.endswith(".py"):
            make_executable(dst)

    shutil.copy2(REPO_ROOT / "hub" / "hub_config.py", bin_dst / "hub_config.py")
    make_executable(bin_dst / "hub_config.py")

    # Initialize default shared-memory source files so `remember` works out-of-the-box on a fresh machine
    mem_src = AUTOLOOP_DIR / "shared-memory" / "source"
    mem_src.mkdir(parents=True, exist_ok=True)
    for stem, title in (
        ("profile", "# 个人偏好与沟通习惯\n"),
        ("resources", "# 常用资源与环境约定\n"),
        ("project", "# 项目背景与长期结论\n"),
        ("workflow", "# 工作流与决策记录\n"),
    ):
        doc_file = mem_src / f"{stem}.md"
        if not doc_file.exists():
            doc_file.write_text(title, encoding="utf-8")

    # Unified cross-platform `remember` wrapper (remember.py handles both local and AUTOLOOP_HUB_SSH)
    install_wrapper(bin_dst / "remember.py", LOCAL_BIN / "remember", is_python=True)
    print("[OK] installed remember (Windows/macOS/Linux 单机/多机自适应)")

    cfg_path = AUTOLOOP_DIR / "collab-config.json"
    if force_config or not cfg_path.exists():
        cfg = build_collab_config(env)
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[OK] generated {cfg_path} (coordinator={cfg['roles']['coordinator']})")
    else:
        print(f"[SKIP] {cfg_path} 已存在（如需按当前环境重新探测，请加 --force-config）")

    rules_path = AUTOLOOP_DIR / "shared-rules.md"
    if not rules_path.exists():
        shutil.copy2(REPO_ROOT / "configs" / "shared-rules.example.md", rules_path)
        print(f"[OK] created {rules_path} (可按个人习惯编辑后运行 sync_agent_rules.py)")

    hub_cfg_path = AUTOLOOP_DIR / "hub-config.json"
    if not hub_cfg_path.exists():
        shutil.copy2(REPO_ROOT / "configs" / "hub-config.example.json", hub_cfg_path)
        print(f"[OK] created {hub_cfg_path} (仓库白名单、高危审查路径与合入核实命令均在此配置)")

    if not env["in_path"]:
        print(f"\n[提示] 请将 {LOCAL_BIN} 加入 PATH，然后运行：collab-dispatch status")
    else:
        print("\n安装完成！运行 `collab-dispatch status` 查看本机已接入的模型。")


def configure_stdio() -> None:
    """Ensure stdout/stderr tolerate UTF-8 output on Windows CP1252/legacy consoles."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def main() -> int:
    configure_stdio()
    parser = argparse.ArgumentParser(description="跨平台环境探测与安装脚本（macOS / Linux / Windows / WSL）")
    parser.add_argument("--check", action="store_true", help="仅探测并打印本机环境，不写入文件")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出探测结果（适合 Agent 读取）")
    parser.add_argument("--force-config", action="store_true", help="覆盖重建 ~/.agent-autoloop/collab-config.json")
    args = parser.parse_args()

    env = detect_environment()
    if args.json:
        print(json.dumps(env, ensure_ascii=False, indent=2))
        return 0

    print_report(env)
    if args.check:
        return 0
    print("")
    install_all(env, force_config=args.force_config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
