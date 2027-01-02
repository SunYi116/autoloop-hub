#!/usr/bin/env python3
"""跨平台共享记忆管理工具（增 / 查 / 改 / 删 + 单机/多机自适应发布，支持 Windows / macOS / Linux）。

用法：
  remember list [profile|project|resources|workflow]
  remember profile "新偏好/习惯"
  remember project "新需求/项目信息" [--doc project]
  remember update <doc> <行号或旧关键词> "新内容"
  remember delete <doc> <行号或旧关键词>
  remember sync
"""
from __future__ import annotations
import argparse
from contextlib import contextmanager
import datetime as dt
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        TZ = ZoneInfo("Asia/Shanghai")
    except ZoneInfoNotFoundError:
        TZ = dt.timezone(dt.timedelta(hours=8))
except Exception:
    TZ = dt.timezone(dt.timedelta(hours=8))

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None

ROOT = Path(os.environ.get("AUTOLOOP_HUB_HOME") or (Path.home() / ".agent-autoloop")).expanduser()
SOURCE = ROOT / "shared-memory" / "source"
PUBLISH = ROOT / "bin" / "publish_shared_memory.py"
SYNC_RULES = ROOT / "bin" / "sync_agent_rules.py"
LOCK_FILE = ROOT / "shared-memory" / "memory.lock"

DEFAULT_DOCS = {
    "profile": "# 个人偏好与沟通习惯\n",
    "resources": "# 常用资源与环境约定\n",
    "project": "# 项目背景与长期结论\n",
    "workflow": "# 工作流与决策记录\n",
}

SECRET_PATTERNS = [
    ("GitHub Token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{16,}|github_pat_[A-Za-z0-9_]{16,})\b")),
    ("API Key / Secret", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,})\b")),
    ("Private Key Header", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("Shared Memory Marker", re.compile(r"<!--\s*autoloop-shared-memory:(?:start|end)\s*-->", re.I)),
    ("Bearer Token", re.compile(r"Bearer\s+[A-Za-z0-9._-]{16,}", re.I)),
    ("Feishu/Lark Webhook", re.compile(r"open\.(?:feishu\.cn|larksuite\.com)/open-apis/bot/v2/hook/[A-Za-z0-9_-]+", re.I)),
    ("Private/Tailscale IP", re.compile(
        r"\b(?:192\.168\.\d{1,3}\.\d{1,3}|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}"
        r"|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"
    )),
    ("Local Absolute Path", re.compile(r"(?:/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/|[A-Za-z]:\\Users\\[A-Za-z0-9._-]+\\)")),
]


@contextmanager
def memory_lock():
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOCK_FILE.open("a+b") as fp:
        if fcntl is not None:
            fcntl.flock(fp, fcntl.LOCK_EX)
        elif msvcrt is not None:
            fp.seek(0)
            msvcrt.locking(fp.fileno(), msvcrt.LK_LOCK, 1)
        try:
            yield
        finally:
            if fcntl is not None:
                try:
                    fcntl.flock(fp, fcntl.LOCK_UN)
                except OSError:
                    pass
            elif msvcrt is not None:
                try:
                    fp.seek(0)
                    msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass


def ensure_default_docs() -> None:
    SOURCE.mkdir(parents=True, exist_ok=True)
    for stem, header in DEFAULT_DOCS.items():
        doc = SOURCE / f"{stem}.md"
        if not doc.exists():
            doc.write_text(header, encoding="utf-8")


def check_no_secrets(text: str) -> None:
    hits = [label for label, pat in SECRET_PATTERNS if pat.search(text)]
    if hits:
        raise ValueError(f"拒绝写入共享记忆（命中敏感信息拦截：{', '.join(hits)}），请脱敏后重试")


def resolve_doc(name: str, *, allow_create: bool = False) -> Path:
    ensure_default_docs()
    stem = (name[:-3] if name.endswith(".md") else name).lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", stem):
        raise ValueError(f"非法记忆文档名 '{name}'（仅允许小写字母/数字开头，含字母、数字、点、下划线与连字符）")
    path = (SOURCE / f"{stem}.md").resolve()
    if path.parent != SOURCE.resolve():
        raise ValueError("拒绝访问记忆源目录之外的路径")
    if not path.exists():
        if allow_create:
            path.write_text(f"# {stem}\n", encoding="utf-8")
        else:
            avail = ", ".join(sorted(p.stem for p in SOURCE.glob("*.md")))
            raise FileNotFoundError(f"未找到记忆文档 '{stem}'（可用：{avail}）")
    return path


def _safe_print(*args, file=None) -> None:
    stream = sys.stdout if file is None else file
    msg = " ".join(str(a) for a in args)
    try:
        print(msg, file=stream)
    except UnicodeEncodeError:
        enc = getattr(stream, "encoding", None) or "ascii"
        safe = msg.encode(enc, errors="replace").decode(enc, errors="replace")
        print(safe, file=stream)


def run_publish(sync_rules: bool = False) -> int:
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable, str(PUBLISH)], text=True, encoding="utf-8", errors="replace", capture_output=True, env=env)
    if r.returncode != 0:
        _safe_print("PUBLISH_FAILED:", r.stdout, r.stderr, file=sys.stderr)
        return r.returncode
    _safe_print("PUBLISHED_SHARED_MEMORY:", (r.stdout or "OK").strip())
    if sync_rules and SYNC_RULES.exists():
        subprocess.run([sys.executable, str(SYNC_RULES)], check=False)
    return 0


def cmd_list(doc_name: str) -> int:
    path = resolve_doc(doc_name)
    for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        _safe_print(f"{idx:2d}: {line}")
    return 0


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _publish_or_rollback(path: Path, prev_text: str | None, sync_rules: bool) -> int:
    rc = run_publish(sync_rules=sync_rules)
    if rc != 0:
        try:
            if prev_text is None:
                if path.exists():
                    path.unlink()
            else:
                _atomic_write_text(path, prev_text)
            _safe_print(f"ROLLED_BACK {path.name} after publish failure (rc={rc})", file=sys.stderr)
        except OSError as exc:
            _safe_print(f"ROLLBACK_FAILED {path.name}: {exc}", file=sys.stderr)
    return rc


def append_dedup(path: Path, entry: str, max_lines: int | None = None) -> bool:
    entry = " ".join(entry.strip().split())
    if not entry:
        raise ValueError("记忆条目不能为空")
    check_no_secrets(entry)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    if entry in text:
        _safe_print(f"ALREADY_EXISTS in {path.name}: {entry}")
        return False
    date_tag = dt.datetime.now(TZ).strftime("%Y-%m-%d")
    bullet = f"- [{date_tag}] {entry}"
    marker = "<!-- auto-main-status:start -->"
    if marker in text:
        pre, post = text.split(marker, 1)
        new_text = pre.rstrip() + "\n" + bullet + "\n\n" + marker + post
    else:
        new_text = text.rstrip() + "\n" + bullet + "\n"
    _atomic_write_text(path, new_text)
    lines = [ln for ln in new_text.splitlines() if ln.strip()]
    if max_lines and len(lines) > max_lines:
        _safe_print(f"WARNING: {path.name} 当前共 {len(lines)} 行（建议 ≤{max_lines} 行，可用 update/delete 精简）")
    _safe_print(f"ADDED to {path.name}: {bullet}")
    return True


def find_target_index(lines: list[str], selector: str) -> int:
    if selector.isdigit():
        idx = int(selector) - 1
        if 0 <= idx < len(lines):
            return idx
        raise ValueError(f"行号越界：{selector}（共 {len(lines)} 行）")
    matches = [i for i, ln in enumerate(lines) if selector in ln]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ValueError(f"未匹配到包含 '{selector}' 的条目")
    raise ValueError(f"关键词 '{selector}' 命中了多行（{[i + 1 for i in matches]}），请改用精确行号")


def cmd_update(doc_name: str, selector: str, new_text: str, sync_rules: bool) -> int:
    with memory_lock():
        path = resolve_doc(doc_name)
        prev_text = path.read_text(encoding="utf-8")
        lines = prev_text.splitlines()
        idx = find_target_index(lines, selector)
        old_line = lines[idx]
        cleaned = " ".join(new_text.strip().split())
        if not cleaned:
            raise ValueError("新内容不能为空；如需删除请用 delete")
        check_no_secrets(cleaned)
        date_tag = dt.datetime.now(TZ).strftime("%Y-%m-%d")
        lines[idx] = cleaned if cleaned.startswith(("-", "#")) else f"- [{date_tag}] {cleaned}"
        _atomic_write_text(path, "\n".join(lines) + "\n")
        _safe_print(f"UPDATED {path.name} L{idx + 1}:\n  OLD: {old_line}\n  NEW: {lines[idx]}")
        return _publish_or_rollback(path, prev_text, sync_rules=sync_rules)


def cmd_delete(doc_name: str, selector: str, sync_rules: bool) -> int:
    with memory_lock():
        path = resolve_doc(doc_name)
        prev_text = path.read_text(encoding="utf-8")
        lines = prev_text.splitlines()
        idx = find_target_index(lines, selector)
        removed = lines.pop(idx)
        _atomic_write_text(path, ("\n".join(lines) + "\n") if lines else "")
        _safe_print(f"DELETED {path.name} L{idx + 1}: {removed}")
        return _publish_or_rollback(path, prev_text, sync_rules=sync_rules)


def maybe_forward_remote(argv: list[str]) -> int | None:
    if "--local" in argv:
        return None
    hub_ssh = os.environ.get("AUTOLOOP_HUB_SSH") or os.environ.get("AUTOLOOP_LINUX_SSH") or ""
    if not hub_ssh:
        return None
    ssh_bin = shutil.which("ssh")
    if not ssh_bin:
        raise SystemExit("已设置 AUTOLOOP_HUB_SSH 但本机未找到 ssh 命令。")
    remote_args = " ".join(shlex.quote(a) for a in argv)
    remote_cmd = f'python3 "$HOME/.agent-autoloop/bin/remember.py" --local {remote_args}'
    return subprocess.run([ssh_bin, "-o", "BatchMode=yes", hub_ssh, remote_cmd]).returncode


def main() -> int:
    forwarded = maybe_forward_remote(sys.argv[1:])
    if forwarded is not None:
        return forwarded

    parser = argparse.ArgumentParser()
    parser.add_argument("--local", action="store_true", help="强制在当前机器本地执行，不走 AUTOLOOP_HUB_SSH 转发")
    parser.add_argument("--sync-rules", action="store_true", help="发布记忆后同时触发 sync_agent_rules.py")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="按行号查看某份记忆文档")
    p_list.add_argument("doc", nargs="?", default="profile")

    p_prof = sub.add_parser("profile", help="新增个人偏好/工作习惯")
    p_prof.add_argument("text")

    p_proj = sub.add_parser("project", help="新增需求、新信息或项目结论")
    p_proj.add_argument("text")
    p_proj.add_argument("--doc", default="project")

    p_upd = sub.add_parser("update", help="就地修改某条旧记忆（按行号或唯一关键词）并发布")
    p_upd.add_argument("doc")
    p_upd.add_argument("selector")
    p_upd.add_argument("text")

    p_del = sub.add_parser("delete", help="删除某条过期记忆（按行号或唯一关键词）并发布")
    p_del.add_argument("doc")
    p_del.add_argument("selector")

    sub.add_parser("sync", help="仅编译并发布当前共享记忆")

    args = parser.parse_args()
    if args.cmd == "list":
        return cmd_list(args.doc)
    if args.cmd == "profile":
        with memory_lock():
            path = resolve_doc("profile", allow_create=True)
            prev_text = path.read_text(encoding="utf-8") if path.exists() else None
            if not append_dedup(path, args.text, max_lines=40):
                return 0
            return _publish_or_rollback(path, prev_text, sync_rules=args.sync_rules)
    if args.cmd == "project":
        with memory_lock():
            path = resolve_doc(args.doc, allow_create=True)
            prev_text = path.read_text(encoding="utf-8") if path.exists() else None
            if not append_dedup(path, args.text, max_lines=60):
                return 0
            return _publish_or_rollback(path, prev_text, sync_rules=args.sync_rules)
    if args.cmd == "update":
        return cmd_update(args.doc, args.selector, args.text, sync_rules=args.sync_rules)
    if args.cmd == "delete":
        return cmd_delete(args.doc, args.selector, sync_rules=args.sync_rules)
    if args.cmd == "sync":
        with memory_lock():
            return run_publish(sync_rules=args.sync_rules)
    return 0


if __name__ == "__main__":
    for _stream in (sys.stdin, sys.stdout, sys.stderr):
        _rec = getattr(_stream, "reconfigure", None)
        if callable(_rec):
            try:
                _rec(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    raise SystemExit(main())
