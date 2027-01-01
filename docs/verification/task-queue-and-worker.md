# Task Queue, Worker & GPU Lane

## Sub-features
- SQLite 任务台账与状态转移（`hub/tasks.py`：`claim` / `finish` / `requeue` / `not-before` / `replan-brief`）
- 开发/规划执行器与隔离恢复（`hub/worker.py`、`hub/plan_worker.py`：worktree 复用、dirty resume、transient 自动退避）
- 独立 GPU 实验车道与租约锁（`hub/gpu_worker.py`：preflight 预检、auto-accept 与终测 review 分流）

## How to trigger
- 队列变更或调度逻辑改动：由 `worker.py` / `plan_worker.py` / `gpu_worker.py` 领取 `tasks.db` 中的 `ready` 任务，或通过 `tasks.py` CLI 驱动。

## Verification commands & side effects
```bash
PYTHONPATH=hub:memory AUTOLOOP_GITHUB_OWNER="<your-github>" AUTOLOOP_DEFAULT_REPO="<your-github>/<your-repo>" \
  python3 -m unittest -v hub/test_tasks.py hub/test_worker_improvements.py hub/test_automation_flow.py hub/test_gpu_worker.py
python3 scripts/sanitize_check.py
```
- 必须确认的副作用：`tasks.db` 状态原子迁移、失败退避后保留 `auto_resume` 预算、受保护路径越界被拒绝、实验任务绝不被 `develop`/`plan` worker 误领。

## Gotchas
- `autofix.py` 在模块导入期解析 `sys.argv[1]`，请用 CI 同款 `python3 -m unittest -v hub/test_*.py`（不要裸跑 `unittest discover` 以免把 `discover` 当成 repo 参数）。
- `tasks.py` 的 `not_before` 拒绝无时区 naive 时间，所有测试时间必须带 UTC offset。
- 修改 `worker.py` 的交付/修复 prompt 时，需保持 `build_develop_discipline()` 与 `review_candidate()` 静态举证要求同步。
