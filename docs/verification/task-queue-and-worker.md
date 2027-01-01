# Task Queue, Workers, Ops Scheduler & Personal Brain

## Sub-features
- SQLite 任务台账与状态转移（`hub/tasks.py`：`claim` / `finish` / `requeue` / `not-before` / `replan-brief`，含非代码 `kind='routine'`）
- 多仓并发开发、独立规划与沙箱自测（`hub/worker.py`、`hub/plan_worker.py`：原子 `worker_pid` 并发槽位、`plan.lock` 独立锁、无网/清凭据白名单自测、dirty resume）
- 独立 GPU 实验车道与租约锁（`hub/gpu_worker.py`：preflight 预检、auto-accept 与终测 review 分流）
- 值班主管、统一收件箱与日常/对话车道（`hub/scheduler_worker.py`、`hub/ops_inbox.py`、`hub/routine_worker.py`、`hub/feishu_ops_chat.py`：5 动作白名单、聚合批复与 `state_digest`/红线免批、飞书白名单 fail-closed 与附件落盘）
- 自进化反思与温层脑库同步（`hub/reflect_worker.py`、`hub/brain_index.py`、`hub/brain_sync.py`、`hub/memory_funnel.py`：`repo+path` 硬过滤检索、`lint-backlog` 升级守卫与剪枝、白名单 Git 同步）

## How to trigger
- 队列/执行器：`worker.py` / `plan_worker.py` / `gpu_worker.py` / `routine_worker.py` 领取 `tasks.db` 中的 `ready` 任务，或由 `tasks.py` / `ops_inbox.py` CLI 驱动。
- 主管与反思：运行 `scheduler_worker.py --deterministic --dry-run`、`reflect_worker.py`、`brain_index.py --check`、`brain_sync.py --no-push` 或 `feishu_ops_chat.py --once-json ...`。

## Verification commands & side effects
```bash
PYTHONPATH=hub:memory AUTOLOOP_GITHUB_OWNER="<your-github>" AUTOLOOP_DEFAULT_REPO="<your-github>/<your-repo>" \
  python3 -m unittest -v hub/test_tasks.py hub/test_worker_improvements.py hub/test_automation_flow.py hub/test_gpu_worker.py hub/test_autonomous_loop.py hub/test_phase2_personal_hub.py
python3 scripts/sanitize_check.py
```
- 必须确认的副作用：`tasks.db` 状态原子迁移、并发槽位互不串台、`experiment`/`routine` 不被 `develop`/`plan` 误领、飞书空 `owner_open_ids` fail-closed 拒收、`brain_sync` 仅暂存白名单纯文本并忽略 `brain/index.md`。

## Gotchas
- `autofix.py` 在模块导入期解析 `sys.argv[1]`，请用 CI 同款 `python3 -m unittest -v hub/test_*.py`（不要裸跑 `unittest discover` 以免把 `discover` 当成 repo 参数）。
- `tasks.py` 的 `not_before` 拒绝无时区 naive 时间，所有测试时间必须带 UTC offset。
- `brain_sync.enabled` 与 `feishu_chat.enabled` 默认关闭（`routine.enabled` 默认开启），且 `feishu_ops_chat.py` 必须配置非空 `owner_open_ids` 才会受理消息。
- 修改 `worker.py` 的交付/修复 prompt 时，需保持 `build_develop_discipline()` 与 `review_candidate()` 静态举证要求同步。
