#!/usr/bin/env python3
"""多端规则（CLAUDE.md / AGENTS.md & CODEX.md / GEMINI.md）统一同步与一致性校验脚本。

环境解耦设计：
- 共有规则默认读取 `~/.agent-autoloop/shared-rules.md`（若不存在则回退到内置通用模板），
  不把个人项目名、机器名或操作系统写死在代码里。
- 默认仅同步本机已存在配置目录的 Agent（也可用 `--all` 强制同步全部或 `--targets` 指定）。
"""
from __future__ import annotations
import argparse
import os
from pathlib import Path

START_MARKER = "<!-- autoloop-synced-rules:start -->"
END_MARKER = "<!-- autoloop-synced-rules:end -->"
DEFAULT_SOURCE = Path(os.environ.get("AUTOLOOP_HUB_HOME") or (Path.home() / ".agent-autoloop")).expanduser() / "shared-rules.md"

FALLBACK_SHARED_RULES = """# 多端共有规则（自动同步源，勿单端手改）

## 沟通与身份
- 全程使用简明中文，面向人的汇报只写「发生了什么、有什么影响、需要拍板什么」。
- 严禁在仓库提交、PR 正文、文档或外部工具中暴露内网 IP、私有主机名、凭据或本机绝对路径。

## 先问清单（仅以下动作需先请示，清单之外直接推进并核实结果）
- 删数据、停服、花钱、对外发消息（含同事沟通与外部公开评论）、改产品或实验主线方向、新建或轮换密钥、修改权限。

## 工程质量与错误机械化拦截（防“屎山”）
- 动手改代码前先全局检索相关代码、文档、配置与测试一并改齐，交付前实测核实结果。
- 每次被用户纠正或代码审查/CI 退回，优先在当次 PR 内固化为单元测试或静态守卫检查（报错写清改法），严禁通过删测试或放松断言过关。
- 规则只写做什么/不做什么，不堆砌事故流水账；已被自动检查完全守住的文字规则应及时清理。

## 主动动态记忆维护
- 对话中出现明确的新长期偏好、旧偏好推翻或跨会话有效结论时，主动调用 `remember`（`profile` / `project` / `update` / `delete`）就地维护共享记忆，并在回复末附一句简短提示方便纠偏。
"""

ROLE_EXTRA = {
    "claude": """## Claude（主控 / 前端与架构）专属约束
- 大方案规划并行调用 `agy-ask` 让 Gemini 独立出方案（不喂己方草稿）后再逐条对比合成。
- 接口已定死的独立后端/算法模块派给 `codex-worker` 执行，自己负责拆解、验收 diff 与跑测试。
- 严禁未实测就报完成；改完必须核对端到端结果。
""",
    "codex": """## Codex（硬核后端 / 审查与排障）专属约束
- 审查严格分级：仅算错指标、数据泄漏、崩溃、越权、违反硬合同且能说清触发路径的问题标为挡上线，其余记为建议。
- 普通文件默认 `high` 推理，涉及红线/防泄漏/合同文件升档 `xhigh`。
- 禁止擅自修改提交历史或修改超出任务范围的文件。
""",
    "gemini": """## Gemini（独立方案军师 / 文案与跨模型仲裁）专属约束
- 独立出方案与跨模型仲裁时必须基于可验证代码/日志事实，严禁脑补不存在的接口、文件或功能承诺。
- 仲裁 PR 审查僵局时严格区分「真实阻断缺陷（`MUST_FIX`）」与「边缘细节吹毛求疵（`OVERRIDE_OK`）」，减少对主人的不必要打扰。
""",
}

ALL_TARGETS = [
    ("claude", Path.home() / ".claude" / "CLAUDE.md"),
    ("codex", Path.home() / ".codex" / "AGENTS.md"),
    ("codex", Path.home() / ".codex" / "CODEX.md"),
    ("gemini", Path.home() / ".gemini" / "GEMINI.md"),
]


def load_shared_rules(source: Path) -> str:
    if source.exists():
        return source.read_text(encoding="utf-8").strip()
    return FALLBACK_SHARED_RULES.strip()


def render_block(role: str, shared_rules: str) -> str:
    return f"{START_MARKER}\n{shared_rules}\n\n{ROLE_EXTRA[role].strip()}\n{END_MARKER}\n"


def merge_content(existing: str, block: str) -> str:
    if START_MARKER in existing and END_MARKER in existing:
        pre = existing.split(START_MARKER, 1)[0].strip()
        post = existing.split(END_MARKER, 1)[1].strip()
        parts = [p for p in (pre, block.strip(), post) if p]
        return "\n\n".join(parts) + "\n"
    existing = existing.strip()
    return (existing + "\n\n" + block.strip() + "\n") if existing else (block.strip() + "\n")


def select_targets(targets_arg: str | None, force_all: bool) -> list[tuple[str, Path]]:
    if targets_arg:
        wanted = {t.strip().lower() for t in targets_arg.split(",") if t.strip()}
        return [(role, path) for role, path in ALL_TARGETS if role in wanted]
    if force_all:
        return list(ALL_TARGETS)
    return [(role, path) for role, path in ALL_TARGETS if path.parent.exists()]


def main() -> int:
    parser = argparse.ArgumentParser(description="同步多端 Agent 规则文件（支持按本机已安装工具自动筛选）。")
    parser.add_argument("--check", action="store_true", help="仅校验是否一致，不写入")
    parser.add_argument("--source", default=str(DEFAULT_SOURCE), help="共有规则 Markdown 路径（默认 ~/.agent-autoloop/shared-rules.md）")
    parser.add_argument("--targets", default=None, help="逗号分隔指定目标，如 claude,codex,gemini")
    parser.add_argument("--all", action="store_true", help="强制同步全部 3 端目录（即使尚未安装对应工具）")
    args = parser.parse_args()

    shared_rules = load_shared_rules(Path(args.source).expanduser())
    targets = select_targets(args.targets, args.all)
    if not targets:
        print("NO_AGENT_DIRS_DETECTED: 未检测到 ~/.claude / ~/.codex / ~/.gemini 目录；如需强制创建请加 --all 或 --targets。")
        return 0

    drifts = []
    for role, path in targets:
        block = render_block(role, shared_rules)
        existing = path.read_text(encoding="utf-8") if path.exists() else ""
        expected = merge_content(existing, block)
        if existing != expected:
            if args.check:
                drifts.append(str(path))
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(expected, encoding="utf-8")
                print(f"SYNCED: {path}")
        else:
            if not args.check:
                print(f"UP-TO-DATE: {path}")

    if args.check:
        if drifts:
            print("DRIFT:", ", ".join(drifts))
            return 1
        print("ALL_SYNCED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
