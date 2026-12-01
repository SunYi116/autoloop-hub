---
name: multi-model-collab
description: >-
  Orchestrate the user's local 3-model CLI toolkit (`collab-dispatch`, `agy-ask`,
  `codex-worker`, `~/.agent-autoloop/collab-config.json`) for parallel dual-model
  planning, proposal/PPT/report copywriting, rigorous Codex code review/debugging,
  and coordinator switching (Gemini / Antigravity Opus / future Claude Code).
  Use when the user asks for multi-model planning, copy/PPT/proposal polishing,
  or invoking local Codex/Gemini collaboration tools.
---

# 三模型动态协同 CLI 使用手册

## 1. 配置文件与角色路由
- **配置源**：`$HOME/.agent-autoloop/collab-config.json`（查看状态：`collab-dispatch status`）。
- **角色与一键切换大管家**：
  - `coordinator`：默认 `agy_gemini`（`gemini-4-neon-high`）；随时可切 `collab-dispatch switch-coordinator agy_opus`（Antigravity 内置 Claude Opus 5.5）；订阅 Claude 后运行 `collab-dispatch switch-coordinator claude_cli` 一键接入。
  - `strategist_copy`：`agy_gemini`（独立规划、项目书、PPT、汇报润色）。
  - `rigorous_executor`：`codex_local`（`gpt-6.2-sol`，后端/算法开发、排错与分级 Code Review）。

## 2. 常用命令
```bash
# 双模型并行规划 + 大管家交叉合稿（Gemini 架构 + Codex 严谨排雷 → Coordinator 合并）
collab-dispatch plan --file <context.md> --cwd <repo> --save-dir <out_dir> "<需求>"

# 文案 / PPT / 项目书 / 汇报保真润色（生成后须核对关键数字、SHA 与实验边界未被改写）
collab-dispatch copy --file <draft.md> "<受众与风格要求>"
collab-dispatch ppt --file <results.md> "<页数与答辩场景>"
collab-dispatch proposal --file <notes.md> "<立项/里程碑目标>"

# 严谨后端开发 / 排错 / 分级代码审查
collab-dispatch work --cwd <repo> "<边界清晰的实现任务>"
collab-dispatch review --cwd <repo> [--xhigh] "<审查目标>"
codex-worker --mode debug --cwd <repo> "<排错目标>"
```

## 3. 维护提醒
- 维护 `~/.agent-autoloop/bin/collab/` 下脚本时请保留 `from __future__ import annotations`，确保兼容 Python 3.9+（macOS / Linux / Windows）。
