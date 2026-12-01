#!/usr/bin/env python3
"""通用跨机记忆管理工具（增 / 查 / 改 / 删 + 自动三机发布）。

记忆是动态演进的认知（不是一成不变的硬规则），可随时新增、就地修改或删除过期条目：
  remember.py list [profile|example-repo|...]
  remember.py profile "新偏好/习惯"
  remember.py project "新需求/项目信息" [--doc example-repo]
  remember.py update <doc> <行号或旧关键词> "新内容"
  remember.py delete <doc> <行号或旧关键词>
  remember.py sync
"""
import argparse
import datetime as dt
import re
import subprocess
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
ROOT = Path.home() / ".agent-autoloop"
SOURCE = ROOT / "shared-memory" / "source"
PUBLISH = ROOT / "bin" / "publish_shared_memory.py"
SYNC_RULES = ROOT / "bin" / "sync_agent_rules.py"

SECRET_PATTERNS = [
    ("GitHub Token", re.compile(r"\b(?:gho|ghp|ghu|ghs|ghr)_[A-Za-z0-9_]{16,}\b")),
    ("API Key / Secret", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,})\b")),
    ("Bearer Token", re.compile(r"Bearer\s+[A-Za-z0-9._-]{16,}", re.I)),
    ("Private/Tailscale IP", re.compile(r"\b(?:192\.168\.\d+\.\d+|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+\.\d+|10\.\d+\.\d+\.\d+)\b")),
    ("Local Absolute Path", re.compile(r"(?:$HOME|$HOME|/home/<edge-user>)(?:/|\b)")),
]


def check_no_secrets(text: str) -> None:
    hits = [label for label, pat in SECRET_PATTERNS if pat.search(text)]
    if hits:
        raise ValueError(f"拒绝写入共享记忆（命中敏感信息拦截：{', '.join(hits)}），请脱敏后重试")


def resolve_doc(name: str) -> Path:
    stem = name[:-3] if name.endswith(".md") else name
    path = SOURCE / f"{stem}.md"
    if not path.exists():
        avail = ", ".join(sorted(p.stem for p in SOURCE.glob("*.md")))
        raise FileNotFoundError(f"未找到记忆文档 '{stem}'（可用：{avail}）")
    return path


def run_publish() -> int:
    r = subprocess.run(["python3", str(PUBLISH)], text=True, capture_output=True)
    if r.returncode != 0:
        print("PUBLISH_FAILED:", r.stdout, r.stderr, file=sys.stderr)
        return r.returncode
    print("PUBLISHED_SHARED_MEMORY:", (r.stdout or "OK").strip())
    if SYNC_RULES.exists():
        subprocess.run(["python3", str(SYNC_RULES)], check=False)
    return 0


def cmd_list(doc_name: str) -> int:
    path = resolve_doc(doc_name)
    for idx, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        print(f"{idx:2d}: {line}")
    return 0


def append_dedup(path: Path, entry: str, max_lines: int | None = None) -> bool:
    entry = " ".join(entry.strip().split())
    if not entry:
        raise ValueError("记忆条目不能为空")
    check_no_secrets(entry)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    if entry in text:
        print(f"ALREADY_EXISTS in {path.name}: {entry}")
        return False
    date_tag = dt.datetime.now(TZ).strftime("%Y-%m-%d")
    bullet = f"- [{date_tag}] {entry}"
    marker = "<!-- auto-main-status:start -->"
    if marker in text:
        pre, post = text.split(marker, 1)
        new_text = pre.rstrip() + "\n" + bullet + "\n\n" + marker + post
    else:
        new_text = text.rstrip() + "\n" + bullet + "\n"
    path.write_text(new_text, encoding="utf-8")
    lines = [ln for ln in new_text.splitlines() if ln.strip()]
    if max_lines and len(lines) > max_lines:
        print(f"WARNING: {path.name} 当前共 {len(lines)} 行（建议 ≤{max_lines} 行，可用 update/delete 精简）")
    print(f"ADDED to {path.name}: {bullet}")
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


def cmd_update(doc_name: str, selector: str, new_text: str) -> int:
    path = resolve_doc(doc_name)
    lines = path.read_text(encoding="utf-8").splitlines()
    idx = find_target_index(lines, selector)
    old_line = lines[idx]
    cleaned = " ".join(new_text.strip().split())
    if not cleaned:
        raise ValueError("新内容不能为空；如需删除请用 delete")
    check_no_secrets(cleaned)
    date_tag = dt.datetime.now(TZ).strftime("%Y-%m-%d")
    lines[idx] = cleaned if cleaned.startswith(("-", "#")) else f"- [{date_tag}] {cleaned}"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"UPDATED {path.name} L{idx + 1}:\n  OLD: {old_line}\n  NEW: {lines[idx]}")
    return run_publish()


def cmd_delete(doc_name: str, selector: str) -> int:
    path = resolve_doc(doc_name)
    lines = path.read_text(encoding="utf-8").splitlines()
    idx = find_target_index(lines, selector)
    removed = lines.pop(idx)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"DELETED {path.name} L{idx + 1}: {removed}")
    return run_publish()


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list", help="按行号查看某份记忆文档")
    p_list.add_argument("doc", nargs="?", default="profile")

    p_prof = sub.add_parser("profile", help="新增个人偏好/工作习惯")
    p_prof.add_argument("text")

    p_proj = sub.add_parser("project", help="新增需求、新信息或项目结论")
    p_proj.add_argument("text")
    p_proj.add_argument("--doc", default="example-repo")

    p_upd = sub.add_parser("update", help="就地修改某条旧记忆（按行号或唯一关键词）并同步三机")
    p_upd.add_argument("doc")
    p_upd.add_argument("selector")
    p_upd.add_argument("text")

    p_del = sub.add_parser("delete", help="删除某条过期记忆（按行号或唯一关键词）并同步三机")
    p_del.add_argument("doc")
    p_del.add_argument("selector")

    sub.add_parser("sync", help="仅编译并发布当前共享记忆到三机")

    args = parser.parse_args()
    if args.cmd == "list":
        return cmd_list(args.doc)
    if args.cmd == "profile":
        append_dedup(resolve_doc("profile"), args.text, max_lines=40)
        return run_publish()
    if args.cmd == "project":
        append_dedup(resolve_doc(args.doc), args.text, max_lines=60)
        return run_publish()
    if args.cmd == "update":
        return cmd_update(args.doc, args.selector, args.text)
    if args.cmd == "delete":
        return cmd_delete(args.doc, args.selector)
    if args.cmd == "sync":
        return run_publish()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
