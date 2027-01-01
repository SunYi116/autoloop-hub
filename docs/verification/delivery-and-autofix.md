# PR Delivery, Autofix & Review Ledger

## Sub-features
- PR 交付门禁、快慢车道分流与超轮次 Gemini 仲裁（`hub/delivery-autofix.ts` 独立实现 `isFastLaneFilesSafe()`、`hub/delivery-entry.py`；开发 worker 侧由 `hub/lane_policy.py` 判定候选分流）
- 隔离 checkout 自动修复与守卫测试卡点（`hub/autofix.py`、`build_autofix_discipline`）
- 多仓 `/autoloop revise` 审查轮询与自定义 Codex provider 透传（`hub/reviews.py`、`collab/codex-worker`、`collab/remote_ask.py`）

## How to trigger
- PR 挂载 `deliver` + `autofix` 标签触发 `delivery-autofix.ts`（其内置 `isFastLaneFilesSafe()` 判定快车道跳过 VM 并在合并前实时复核变更文件；`worker.py` 侧由 `lane_policy.py` 同步判定，修改任一侧快车道规则时须两端同步），审查未通过或 VM 失败派发 `delivery.repair` 事件给 `autofix.py`；交互端用 `collab/codex-worker --mode review|debug`。

## Verification commands & side effects
```bash
PYTHONPATH=hub:memory AUTOLOOP_GITHUB_OWNER="<your-github>" AUTOLOOP_DEFAULT_REPO="<your-github>/<your-repo>" \
  python3 -m unittest -v hub/test_delivery_gates.py hub/test_reviews_multi_repo.py hub/test_worker_improvements.py hub/test_autonomous_loop.py
python3 collab/codex-worker --mode review --dry-run "smoke check"
python3 scripts/sanitize_check.py
```
- 必须确认的副作用：`KEPT_OVERRIDE_PREFIX` 匹配上游 `KEPT_HANDLING` 正则；多仓同号 PR 的 `repairs/<repo>/<pr>` 互不串线；快车道仅放行纯匹配路径且合并前二次校验；`remote_ask.py` 在 `--ignore-user-config` 下透传自定义 `model_provider`；第 2 轮 autofix 注入前提证伪指令且修改源码未补单测会被拦截。

## Gotchas
- `delivery-autofix.ts` 中禁止私自改动 `不改，原因：` 前缀，否则上游 `review-ledger.ts` 判定未闭环并死锁。
- `autofix.py` 必须支持无 `PYTHONPATH` 独立脚本加载（由 `test_autofix_imports_standalone_without_pythonpath` 守卫）。
- 涉及 `hub/delivery-autofix.ts` 时如本机有 Node 24，可用 `node --experimental-strip-types --check` 或核对 `test_delivery_gates.py` 静态契约。
