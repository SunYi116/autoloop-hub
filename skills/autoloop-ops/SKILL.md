---
name: autoloop-ops
description: >-
  Operate, debug, and unblock a cross-platform Autoloop Hub (Windows / macOS / Linux,
  tasks.db, local dashboard), PR delivery/review loops, and safe GitHub branch-protection
  closeouts. Use when checking or advancing Autoloop tasks, diagnosing stuck PR reviews/autofix,
  or managing multi-model hub policies via ~/.agent-autoloop/hub-config.json.
---

# Autoloop Hub Operations (Windows / macOS / Linux)

## Core Topology & Configuration
- **全平台中台（Windows / macOS / Linux 均可）**：中台核心配置位于 `~/.agent-autoloop/hub-config.json`（模板见 `configs/hub-config.example.json`），所有仓库白名单、高危审查路径、红线文件、合入校验命令均在此文件声明，与代码完全解耦。
- **单机 vs 多机**：单机模式直接在本机运行；多机模式设置 `AUTOLOOP_HUB_SSH=<user>@<hub-host>` 并配置 `~/.agent-autoloop/nodes.json`。
- **健康检查**：运行 `agent-autoloop doctor`、`status`、`runs`；查看本地看板 UI（默认 `http://127.0.0.1:13351`）请直接在浏览器打开。

## 核心自动化闭环
1. **分级代码审查**：普通文件默认 `high` 推理，命中 `hub-config.json` 中 `high_risk_paths` 的高危文件自动升档 `xhigh`。
2. **自动修复与跨模型仲裁**：PR 审查退回时由 `autofix.py` 有界修复；僵局时由 `gemini_arbiter.py` 做跨模型仲裁（严格区分 `MUST_FIX` 与 `OVERRIDE_OK`）。
3. **零 Token 定时守卫**（Windows 任务计划程序 / macOS `launchd` / Linux `cron` 均可调度）：
   - `post_merge_verify.py`：合入 `main` 后自动同步验证镜像并运行 `hub-config.json` 中的红线/测试检查，仅失败告警；
   - `cron_quota_resume.py`：限额恢复后自动续跑挂起任务；
   - `cron_neat_freak_check.py`：定期巡检规则、记忆与任务台账漂移；
   - `cron_doctor.py` / `housekeeper.py` / `browser_session_watch.py`：每日全链路体检、6 小时跨机存储/日志/内存清理与只读持久 Chrome 会话巡检；
   - `cron_pr_batch_claude_digest.py`：每合入 N 个 PR 自动向当前开放的 `agent-handoff` Issue 发送脱敏英文批量审计摘要（运行时读取 `~/.agent-autoloop/pr_batch_digest.json`，模板见 `configs/pr-batch-digest.example.json`，可用 `AUTOLOOP_DIGEST_REPOS` / `AUTOLOOP_DIGEST_BATCH_SIZE` 覆盖）；
   - `cron_experiment_archive_guard.py`：定期扫描已完赛实验（`*DONE*`，支持 JSONL/JSON）并创建只读校验快照，超期未归档时发一次性提醒（可用 `AUTOLOOP_WORK_DIR` / `AUTOLOOP_ARCHIVE_GRACE_SECONDS` / `AUTOLOOP_BIN` 覆盖）。
4. **多端规则同步**：编辑 `~/.agent-autoloop/shared-rules.md` 后运行 `python3 ~/.agent-autoloop/bin/sync_agent_rules.py`，自动同步到本机已安装的 Agent 配置文件。

## 常见排障
- **排查调度/CLI 路径问题**：先运行 `python3 scripts/setup.py --check` 和 `collab-dispatch status`。
- **排查锁占用**：跨平台文件锁（POSIX `fcntl` / Windows `msvcrt`）按车道分放：`tasks/worker.lock`（单槽）或 `tasks/locks/worker-slot-*.lock`（多槽）、`tasks/locks/plan.lock`、`tasks/locks/routine.lock` 及 `locks/gpu.lock`，确认无活跃对应进程后再重试。
- **严禁提交敏感信息**：改动脚本或配置后务必运行 `python3 scripts/sanitize_check.py` 自检。
