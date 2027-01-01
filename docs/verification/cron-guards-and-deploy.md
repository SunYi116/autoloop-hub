# Cron Guards, Review Rumination & Canary Deploy

## Sub-features
- 三级自愈看门狗与合入后验证（`hub/cron_watchdog.py`、`hub/post_merge_verify.py`）
- 批量摘要与实验归档守卫（`hub/cron_pr_batch_claude_digest.py`、`hub/cron_experiment_archive_guard.py`）
- 记忆失效路径预筛与审查退回挖矿（`hub/cron_neat_freak_check.py`、`hub/ruminate_reviews.py`）
- 5 点金丝雀安全热更新与一键回滚（`scripts/safe_deploy_hub.py`）

## How to trigger
- 定时任务按 `crontab` 零 Token 运行；手工排障可运行 `cron_neat_freak_check.py --audit-memory`、`ruminate_reviews.py --days 30`、`cron_watchdog.py --dry-run` 或 `scripts/safe_deploy_hub.py --dry-run`。

## Verification commands & side effects
```bash
PYTHONPATH=hub:memory AUTOLOOP_GITHUB_OWNER="<your-github>" AUTOLOOP_DEFAULT_REPO="<your-github>/<your-repo>" \
  python3 -m unittest -v hub/test_cron_guards.py hub/test_watchdog.py hub/test_selfheal.py hub/test_ai_router.py
python3 hub/cron_neat_freak_check.py --audit-memory --json
python3 hub/ruminate_reviews.py --days 30 --json
python3 scripts/sanitize_check.py
```
- 必须确认的副作用：记忆审计在 `< 3` 条可操作漂移时早退不误报、遇到 0 字节/损坏文件立即告警；`ruminate_reviews.py` 输出严格脱敏无 IP/本机路径；金丝雀失败时按快照恢复并清理新增文件。

## Gotchas
- `safe_deploy_hub.py` 的 `SAFE_DEPLOY_PREFIXES` 仅放行 `hub/`、`scripts/`、`configs/`、`docs/`、`README.md`、`AGENTS.md`；改动 `collab/` 或 `skills/` 需通过本机 `scripts/setup.py` 更新。
- `cron_neat_freak_check.py` 和 `ruminate_reviews.py` 均须保持 Python 3.9 兼容（顶部 `from __future__ import annotations`）。
