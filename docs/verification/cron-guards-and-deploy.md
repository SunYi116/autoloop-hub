# Cron Guards, Review Rumination & Canary Deploy

## Sub-features
- 三级自愈看门狗与合入后验证（`hub/cron_watchdog.py`、`hub/post_merge_verify.py`：扫描 `SELFHEAL_LOG_GLOBS` 白名单日志、blocked 任务的 `tasks.error` 与 `delivery-autofix.ts` Node/TS 异常堆栈 + 24h 去重自动建修复 PR）
- 每日体检探针与跨平台存储/日志/内存清道夫（`hub/cron_doctor.py`、`hub/housekeeper.py`、`hub/browser_session_watch.py`）
- 批量摘要与实验归档守卫（`hub/cron_pr_batch_claude_digest.py`、`hub/cron_experiment_archive_guard.py`）
- 记忆失效路径预筛与审查退回挖矿（`hub/cron_neat_freak_check.py`、`hub/ruminate_reviews.py`）
- 5 点金丝雀安全热更新与一键回滚（`scripts/safe_deploy_hub.py`）

## How to trigger
- 定时任务按 `crontab` 零 Token 运行；手工排障可运行 `cron_neat_freak_check.py --audit-memory`、`ruminate_reviews.py --days 30`、`cron_watchdog.py --dry-run` 或 `scripts/safe_deploy_hub.py --dry-run`。

## Verification commands & side effects
```bash
PYTHONPATH=hub:memory AUTOLOOP_GITHUB_OWNER="<your-github>" AUTOLOOP_DEFAULT_REPO="<your-github>/<your-repo>" \
  python3 -m unittest -v hub/test_cron_guards.py hub/test_cron_doctor.py hub/test_housekeeper.py hub/test_watchdog.py hub/test_selfheal.py hub/test_ai_router.py hub/test_phase2_personal_hub.py
python3 hub/cron_neat_freak_check.py --audit-memory --json
python3 hub/housekeeper.py --dry-run --json
python3 hub/ruminate_reviews.py --days 30 --json
python3 scripts/sanitize_check.py
```
- 必须确认的副作用：记忆审计在 `< 3` 条可操作漂移时早退不误报、遇到 0 字节/损坏文件立即告警；`cron_watchdog.py` 能从 `SELFHEAL_LOG_GLOBS` 日志/blocked `tasks.error`/TS 堆栈提炼指纹建修复单且严格脱敏（新增 cron 日志名须同步加入 `SELFHEAL_LOG_GLOBS`）；`ruminate_reviews.py` 输出无 IP/本机路径；金丝雀失败时按快照恢复并清理新增文件。

## Gotchas
- `safe_deploy_hub.py` 仅将 `hub/`、`scripts/`、`configs/`、`docs/`、`README.md`、`AGENTS.md` 纳入热部署范围；辅助目录（`collab/`、`skills/`、`dashboard/`、`optional/`、`apps/`）在混合提交中会被显式忽略并记录，若整次提交仅改辅助目录则返回 `skipped_non_hub_only`（不改 `deployed_sha.txt`，提示通过 `scripts/setup.py` 同步），而 `.github/`、`ops/` 等高危目录仍严格阻断。
- `cron_neat_freak_check.py` 和 `ruminate_reviews.py` 均须保持 Python 3.9 兼容（顶部 `from __future__ import annotations`）。
