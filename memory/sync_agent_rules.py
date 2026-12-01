#!/usr/bin/env python3
"""三端规则（CLAUDE.md / CODEX.md & AGENTS.md / GEMINI.md）统一同步与一致性校验脚本。"""
import argparse
from pathlib import Path

START_MARKER = "<!-- autoloop-synced-rules:start -->"
END_MARKER = "<!-- autoloop-synced-rules:end -->"

SHARED_RULES = """# 三端共有规则（自动同步源，勿单端手改）

## 沟通与身份
- 全程使用简明中文，时间统一用 `Asia/Shanghai`。
- GitHub 提交署名统一使用本人身份 `<your-name> <<your-id>+<your-github>@users.noreply.github.com>`。
- 严禁在仓库提交、PR 正文、文档或 Notion 中暴露内网 IP、私有主机名、凭据或本机绝对路径。

## 先问清单（仅以下动作需先请示，其余在授权范围内直接推进并核实结果）
- 删数据、停服、花钱、对外发消息（含同事沟通与外部公开评论）、改产品/实验主线方向、新建或轮换密钥、修改权限、合入未三模型定稿的 `configs/main_contract.json`、触碰永久封存的 `your_benchmark` `sealed test split`。

## 工程质量与错误机械化拦截（防“屎山”）
- 动手改代码前先全局检索相关代码、文档、配置与测试一并改齐，交付前实测核实结果。
- **审查退回固化铁律**：每次被用户纠正或代码审查/CI 退回，必须在当次 PR 内尽量将问题固化为对应的单元测试或静态守卫检查（报错写清改法），严禁通过删测试或放松合同来通过检查。
- 规则只写做什么/不做什么，不堆砌事故流水账；已被自动检查完全守住的文字规则应及时清理。

## 主动动态记忆维护（非硬规则，可随时增改删）
- 对话中出现用户明确的新长期偏好、对旧偏好的推翻、跨会话仍有效的新需求或关键项目结论时，**无需等用户点名**，主动调用 `~/.agent-autoloop/bin/remember`（Mac）或 `python3 $HOME/.agent-autoloop/bin/remember.py`（Linux Hub）执行 `profile` / `project` / `update` / `delete` 就地维护并同步三机，并在回复末附一句简短提示（如“已更新共享记忆：…”）方便随时纠偏。
- 与旧记忆冲突时优先 `update` 覆盖、过期项用 `delete` 清理；不记录临时调试流水、一次性闲聊、未定稿猜测或任何敏感信息/路径。
"""

ROLE_EXTRA = {
    "claude": """## Claude（主控 / 前端与架构）专属约束
- 大方案规划须并行调用 `agy-ask` 让 Gemini 独立出方案（不喂己方草稿）后再逐条对比合成。
- 接口已定死的独立后端/算法模块派给 `codex-worker` 执行，自己负责拆解、验收 diff 与跑测试。
- 严禁未实测就报完成；改完必须核对端到端结果。
""",
    "codex": """## Codex（硬核后端 / 审查与排障）专属约束
- 审查严格分级：仅算错指标、数据泄漏、崩溃、越权、违反硬合同且能说清触发路径的问题标为挡上线，其余记为建议。
- 普通文件默认 `high` 推理，涉及红线/防泄漏/合同文件升档 `xhigh`。
- 禁止擅自修改提交历史、禁止在未授权时触碰 `sealed test split` 或新增 `configs/main_contract.json`。
""",
    "gemini": """## Gemini（独立方案军师 / 文案与跨模型仲裁）专属约束
- 独立出方案与跨模型仲裁时必须基于可验证代码/日志事实，严禁脑补不存在的接口、文件或功能承诺。
- 仲裁 PR 审查僵局时严格区分“真实阻断缺陷（`MUST_FIX`）”与“边缘细节吹毛求疵（`OVERRIDE_OK`）”，尽量减少对主人的不必要打扰。
""",
}

TARGETS = [
    ("claude", Path.home() / ".claude" / "CLAUDE.md"),
    ("codex", Path.home() / ".codex" / "AGENTS.md"),
    ("codex", Path.home() / ".codex" / "CODEX.md"),
    ("gemini", Path.home() / ".gemini" / "GEMINI.md"),
]


def render_block(role: str) -> str:
    return f"{START_MARKER}\n{SHARED_RULES.strip()}\n\n{ROLE_EXTRA[role].strip()}\n{END_MARKER}\n"


def merge_content(existing: str, block: str) -> str:
    if START_MARKER in existing and END_MARKER in existing:
        pre = existing.split(START_MARKER, 1)[0].strip()
        post = existing.split(END_MARKER, 1)[1].strip()
        parts = [p for p in (pre, block.strip(), post) if p]
        return "\n\n".join(parts) + "\n"
    existing = existing.strip()
    return (existing + "\n\n" + block.strip() + "\n") if existing else (block.strip() + "\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="仅校验是否一致，不写入")
    args = parser.parse_args()

    drifts = []
    for role, path in TARGETS:
        block = render_block(role)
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
