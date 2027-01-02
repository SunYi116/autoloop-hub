# Autoloop Hub Core Feature Map (Doctor + Verification Surface)

Compact behavior-level verification map for cold-start agents verifying `autoloop-hub` changes.

## 1. Doctor Preconditions (Always Run Before Testing)
- Verify working tree & isolation: `test -f .git && echo "worktree" || echo "primary"` (never mutate live `~/.agent-autoloop` during unit tests; always set `AUTOLOOP_HUB_HOME=/tmp/ci-clean-hub`).
- Verify sanitize & syntax gate: `python3 scripts/sanitize_check.py`.
- Verify deployed SHA freshness on hub host: compare `cat ~/.agent-autoloop/bin/deployed_sha.txt` against `git rev-parse origin/main`.

## 2. Core Surfaces & Required Empirical Proof

| Surface | Entry / Driver | Observable End State (Evidence That Counts) |
| :--- | :--- | :--- |
| **Task Queue & Parallel Slots** | `python3 -m unittest -v hub/test_tasks.py hub/test_automation_flow.py` | Zero errors; cross-repo claims succeed, same-repo claims serialize. |
| **Codex Failover & Watchdog** | `python3 -m unittest -v hub/test_selfheal.py hub/test_watchdog.py` + `cron_watchdog.py --dry-run` | Process-group timeout kills descendants cleanly; `rollback=0` on live hub. |
| **Routine Verification & Step-DAG** | `python3 -m unittest -v hub/test_phase2_personal_hub.py` | Mechanical/VLM reject loops auto-repair; Step-DAG retry skips cached upstream steps. |
| **Mobile Intake & VLM OCR** | `python3 -m unittest -v hub/test_phase3_v3_personal_partner.py` | Unauth returns `401`; `image_ocr` never writes raw image bytes and redacts secrets. |
| **Skill Registry & Living Evolution** | `python3 hub/skill_registry.py list` / `audit` | Private overrides public cleanly; manifest `<3 KB`; idle `on_demand` skills cost 0 tokens. |
| **Persistent Chrome & Downloads Bridge** | `python3 -m unittest hub/test_phase2_personal_hub.py` + `python3 hub/browser_session_watch.py` | Loopback-only CDP (proxy/redirect blocked); read-only login/change watch; downloads TTL/cap pruned. |
| **Housekeeper & GPU RAM/Chrome Yield** | `python3 -m unittest -v hub/test_housekeeper.py hub/test_gpu_worker.py` + `housekeeper.py --dry-run` | Preserves active tasks & `repairs/*/*.json`; fails closed on missing/corrupt DB; GPU run pauses/restores Chrome. |
