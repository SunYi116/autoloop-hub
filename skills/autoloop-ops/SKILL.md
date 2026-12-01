---
name: autoloop-ops
description: >-
  Operate, debug, and unblock the user's Autoloop v1.10.0 hub (Linux <linux-user>@<linux-host>,
  tasks.db, http://127.0.0.1:13351), PR delivery/review loops (example-repo, second-repo),
  and safe GitHub branch-protection closeouts. Use when checking or advancing Autoloop tasks,
  diagnosing stuck PR reviews/autofix/Gemini plan failures, or unblocking develop DAGs.
---

# Autoloop 中台运维与 PR 交付排障手册

## 1. 关键入口与环境事实
- **Linux 主控机**：`ssh -o BatchMode=yes <linux-user>@<linux-host>`（本机 `$HOME/.local/bin/agy` 已登录并通过 `gemini_arbiter.py` 实测连通，脱离 Mac 可全自动仲裁）
- **中台脚本**：`$HOME/.agent-autoloop/bin/`（`tasks.py`、`worker.py`、`plan_worker.py`、`delivery-autofix.ts`、`autofix.py`、`gemini_bridge.py`、`gemini_arbiter.py`、`vm-ci-poll.py`、`sync_agent_rules.py`、`post_merge_verify.py`、`cron_quota_resume.py`、`cron_neat_freak_check.py`）
- **Linux 内置 Node 24**（检验 `.ts` 入口用此路径，系统默认 `node` 为 v18）：
  `$HOME/.local/share/agent-autoloop-runtime/node-v24.22.2-linux-x64/bin/node --disable-warning=ExperimentalWarning`
- **台账库**：`$HOME/.agent-autoloop/tasks/tasks.db`
- **健康与状态检查**：`~/.local/bin/agent-autoloop doctor`、`status`、`runs`。查看看板 UI（`http://127.0.0.1:13351`）须走 `browser` subagent，不用 `curl`/端口探测绕过浏览器。
- **已上线核心加固（2026-11-27 核实）**：
  - `worker.py`：`MODEL_TIMEOUT=900s` / `MODEL_RETRY_TIMEOUT=600s`；对 `<your-github>/<your-repo>` 跳过建 PR 前重复审查、隔离 VM 失败自动定向修 1 轮（VM 锁争抢等待扩容至 `12×20s=240s`）、过检后直接建 **Ready PR** 并自动挂载 `deliver` + `autofix` 标签、自动清洗 PR 正文本机绝对路径。
  - `delivery-autofix.ts`：注入 `TRUSTED_OWNER_IDS=[0]`（`<your-github>`）与审查推理深度分级（普通文件 `high`，红线/防泄漏/合同文件 `xhigh`）；连续 2 轮审查仍有挡上线时自动调用 `gemini_arbiter.py`（`OVERRIDE_OK` 直接放行合并，`MUST_FIX` 退回续修，仅 `UNAVAILABLE` 时兜底发飞书卡）。
  - `autofix.py`：提交作者统一为 `<your-name> <<your-id>+<your-github>@users.noreply.github.com>`；强制注入【守卫测试铁律】并加机械卡点（改源码未补 `tests/` 或 `scripts/check.py` 自动拦截回喂）；修复未产生改动时自动请 `gemini_arbiter.py` 仲裁。
  - **零 Token 定时守卫（Linux Hub `crontab`）**：`*/5` `post_merge_verify.py`（合入 `main` 自动同步核实，仅失败告警）、`*/5` `cron_quota_resume.py`（同账号限额到点自动续跑）、周日 `09:00` `cron_neat_freak_check.py`（规则/记忆/任务漂移巡检）。
  - **三端规则同步**：`sync_agent_rules.py` 统一同步 Mac 与 Linux Hub 的 `CLAUDE.md` / `CODEX.md` & `AGENTS.md` / `GEMINI.md`。

## 2. PR 审查收敛、人工放行与安全合入（v1.10.0）
- **单口分级审查（`example-repo`）**：开 PR 后统一由 `delivery-autofix.ts` 走 v1.10.0 原生 `reviewDelivery`（`挡上线` vs `建议` + 普通 `high`/红线 `xhigh` + 第 2 轮增量核对 + 超 2 轮自动 Gemini 仲裁兜底）。`second-repo` 仍保留建 PR 前 `review_candidate()`。
- **人工放行必须同时满足两项**（缺一会被 `review.ts` 弹回）：
  1. 填满 PR 正文 `## Codex 审查` 中所有空的 `   处理：` 行（`review-ledger.ts` 计算轮次摘要时会剥离 `处理：` 后内容，不破坏 digest）。
  2. 在当前 `head` 上写入可信 `delivery-owner/<PR>` 成功状态，时间戳晚于最新轮次证明。
- **历史 commit 敏感信息**：无法靠追加 commit 消除；须 Squash & Merge 并删除远端源分支。
- **安全切换 `enforce_admins`**（仅在用户明确授权人工合入时使用，须在同一 shell 内无条件恢复并锁 `--match-head-commit`）：
  ```bash
  gh api -X DELETE repos/<OWNER>/<REPO>/branches/main/protection/enforce_admins
  merge_rc=0
  gh pr merge <PR> --repo <OWNER>/<REPO> --squash --admin --delete-branch \
    --match-head-commit <40位SHA> --subject "<标题>" || merge_rc=$?
  gh api -X POST repos/<OWNER>/<REPO>/branches/main/protection/enforce_admins
  exit $merge_rc
  ```
  合并后必验：`PR state == MERGED`、`enforce_admins.enabled == true` 且 `required_status_checks.contexts` 未变、远端源分支 404、`main` 新提交父节点为旧 `main`。

## 3. `tasks.db` 运维与排障捷径
- **修改下游任务 + 解锁上游依赖**：必须在同一个 SQLite `BEGIN IMMEDIATE` 事务内**先更新下游 `goal`/`acceptance`，再将上游置为 `done`**（防 2 分钟轮询抢跑旧任务书），并调用 `tasks.write_handoff(db, task_id)`。
- **解封 `worker.py` 的 `review_failed` 候选**：保留 `tasks/work/<id>/repo` 已有候选 commit，写入 `result['review_repair'] = {'policy': 'codex-develop', 'head': <sha>, 'remaining': 1}` 并将 `state` 置回 `ready`。
- **排查 Gemini 规划 `format` 失败**：先读 Mac 本地 `~/.agent-autoloop/logs/gemini-format-last.json` 查看精确 `reason`、长度与首尾片段。
