# Verification Feature Map（按模块精准验收指南）

> 借鉴 `poteto/verification-skill-example` 的 Feature Map 契约：拒绝几百行大百科 Wiki，按模块拆成 `<50` 行的单主题文件。**Agent 修改哪个模块，只读对应的 1 个文件并执行其中命令。**

## 模块索引
- [task-queue-and-worker.md](task-queue-and-worker.md) — 任务台账（`tasks.py`）、并发开发/独立规划/日常车道执行器（`worker.py` / `plan_worker.py` / `routine_worker.py` / `gpu_worker.py`）、DeepSeek 排班主管与飞书对话（`scheduler_worker.py` / `ops_inbox.py` / `feishu_ops_chat.py`）及反思脑库（`reflect_worker.py` / `brain_index.py` / `brain_sync.py` / `memory_funnel.py`）
- [delivery-and-autofix.md](delivery-and-autofix.md) — PR 交付守门与快慢车道分流（`delivery-autofix.ts` 的 `isFastLaneFilesSafe()` / `delivery-entry.py` 与 `worker.py` 侧 `lane_policy.py`）、自动修复（`autofix.py`）与多仓审查/透传（`reviews.py` / `collab/remote_ask.py`）
- [cron-guards-and-deploy.md](cron-guards-and-deploy.md) — 零 Token 定时守卫、`SELFHEAL_LOG_GLOBS`/TS 三级自愈看门狗、审查退回挖矿与金丝雀热更新（`cron_*.py`、`ruminate_reviews.py`、`safe_deploy_hub.py`）
- [dashboard-ui.md](dashboard-ui.md) — 三机拓扑看板隔离 Mock 靶场（`scripts/mock_dashboard_server.py`）与 Bombadil 探索性压测（`monitor.bombadil.ts`）

## 硬性验收铁律（防伪覆盖）
1. **统一基线**：任何改动提交前必须全绿通过 `python3 scripts/sanitize_check.py` 与对应模块 `unittest`。
2. **禁止假覆盖**：Mock 仅允许挡外部不可用依赖（GitHub API / SSH / LLM CLI），**不得绕过被测模块本身的状态转移、锁、路径白名单或隐私脱敏逻辑**。
3. **验证副作用**：断言必须检查落盘文件/SQLite 状态/返回事件载荷，不得仅凭“退出码为 0”或“函数未抛异常”宣称通过。
4. **变异校验**：新增静态守卫或回归测试时，至少确认一次“故意引入同类缺陷会触发失败”。
5. **同 PR 维护**：模块入口、测试文件或命令变化时，在同一 PR 内更新对应 Feature Map 文件。

## 每篇 Feature Map 固定 4 节
所有模块文件严格保持统一标题：`## Sub-features` / `## How to trigger` / `## Verification commands & side effects` / `## Gotchas`。
