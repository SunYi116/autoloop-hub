#!/usr/bin/env python3
"""Unit tests for hub/cron_watchdog.py (transient delivery retry + silent-stall alerting)."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import cron_watchdog
import tasks


class WatchdogTests(unittest.TestCase):
    def test_transient_matcher_distinguishes_hiccups_from_review_checklists(self):
        self.assertTrue(cron_watchdog.is_transient_delivery_failure("审查没有完成：unexpected EOF"))
        self.assertTrue(cron_watchdog.is_transient_delivery_failure("Command failed: gh api repos/a/b/contents/ops/delivery.json"))
        self.assertTrue(cron_watchdog.is_transient_delivery_failure("Failed to connect to github.com port 443: timed out"))
        self.assertFalse(cron_watchdog.is_transient_delivery_failure("审查清单第 1、2 条还没有写处理决定。"))

    def test_build_emit_command_uses_named_flags(self):
        bin_path = Path("/usr/local/bin/agent-autoloop")
        cmd = cron_watchdog.build_emit_command(
            bin_path,
            {"type": "pull_request.synchronize", "id": "w-1", "subject": "o/r#9", "summary": "retry", "detail": "{}", "link": "https://example.com"},
        )
        self.assertEqual(cmd[:3], [str(bin_path), "emit", "pull_request.synchronize"])
        self.assertIn("--subject", cmd)
        self.assertIn("o/r#9", cmd)
        self.assertIn("--id", cmd)

    def test_build_delivery_run_command_targets_repo_rule_and_subject(self):
        bin_path = Path("/usr/local/bin/agent-autoloop")
        cmd = cron_watchdog.build_delivery_run_command(bin_path, "org/demo-repo", 97, "transient retry")
        self.assertEqual(cmd, [str(bin_path), "run", "交付 · demo-repo", "--subject", "org/demo-repo#97", "--reason", "transient retry"])
        custom = cron_watchdog.build_delivery_run_command(bin_path, "org/demo-repo", 97, "r", rule_name="Custom Rule")
        self.assertEqual(custom[2], "Custom Rule")

    def test_trigger_delivery_retry_reads_repo_policy_and_calls_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_cli = Path(tmp) / "agent-autoloop"
            fake_cli.write_text("#!/bin/sh\n", encoding="utf-8")
            seen = []
            def fake_sub(cmd, **_kw):
                seen.append(cmd)
                return type("R", (), {"returncode": 0})()
            with patch.object(cron_watchdog.hub_config, "resolve_cmd", return_value=str(fake_cli)), \
                 patch.object(cron_watchdog.hub_config, "get_repo_policy", return_value={"delivery_rule": "Deliver Demo"}), \
                 patch.object(cron_watchdog.subprocess, "run", side_effect=fake_sub):
                ok = cron_watchdog.trigger_delivery_retry("org/demo", 12, "transient")
            self.assertTrue(ok)
            self.assertEqual(seen[0], [str(fake_cli), "run", "Deliver Demo", "--subject", "org/demo#12", "--reason", "transient"])

    def test_sync_codex_models_updates_stale_toml_and_rules_without_touching_claude(self):
        with tempfile.TemporaryDirectory() as tmp:
            codex_home = Path(tmp) / ".codex"
            codex_home.mkdir()
            (codex_home / "models_cache.json").write_text(json.dumps({
                "models": [
                    {"slug": "gpt-hidden", "priority": 1, "visibility": "hide"},
                    {"slug": "gpt-next-gen", "priority": 2, "visibility": "list"},
                    {"slug": "gpt-prev-gen", "priority": 3, "visibility": "list"},
                ]
            }), encoding="utf-8")
            cfg = codex_home / "config.toml"
            cfg.write_text('model = "gpt-retired"\nmodel_reasoning_effort = "medium"\n', encoding="utf-8")
            rules = Path(tmp) / "rules.json"
            rules.write_text(json.dumps({
                "agents": {
                    "codex": {"use": "codex", "model": "gpt-retired"},
                    "codex-ok": {"use": "codex", "model": "gpt-prev-gen"},
                    "claude": {"use": "claude", "model": "claude-opus-5-5"},
                }
            }), encoding="utf-8")
            with patch.object(cron_watchdog.hub_config, "get_codex_provider", return_value=None):
                changes = cron_watchdog.sync_codex_models(codex_home=codex_home, rules_path=rules)
            self.assertEqual(changes, [
                "config.toml:gpt-retired->gpt-next-gen",
                "rules.json:codex:gpt-retired->gpt-next-gen",
            ])
            self.assertIn('model = "gpt-next-gen"', cfg.read_text(encoding="utf-8"))
            updated_rules = json.loads(rules.read_text(encoding="utf-8"))
            self.assertEqual(updated_rules["agents"]["codex"]["model"], "gpt-next-gen")
            self.assertEqual(updated_rules["agents"]["codex-ok"]["model"], "gpt-prev-gen")
            self.assertEqual(updated_rules["agents"]["claude"]["model"], "claude-opus-5-5")

    def test_transient_delivery_failure_retries_up_to_cap_then_alerts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            alert_log = root / "alerts.log"
            state = {"retries": {}, "alerts": {}}
            retried_calls = []
            emitted = []
            now = 1_800_000_000.0
            head = "a" * 40
            prs = [{"number": 97, "title": "test", "headRefOid": head, "labels": [{"name": "deliver"}]}]

            def fake_list(_repo, _gh):
                return prs

            def fake_status(_repo, _head, _gh):
                return "failure", "审查没有完成：transient reset", now - 3600

            def fake_retry(repo, number, reason):
                retried_calls.append((repo, number, reason))
                return True

            def fake_emit(payload):
                emitted.append(payload)
                return True

            # 3 retries spaced by cooldown
            for i in range(cron_watchdog.MAX_RETRIES):
                t = now + i * (cron_watchdog.RETRY_COOLDOWN_S + 5)
                res = cron_watchdog.check_prs(
                    ["org/repo"], state, now=t, gh_bin="gh",
                    list_prs_fn=fake_list, status_fn=fake_status, retry_fn=fake_retry, emitter=fake_emit, alert_log=alert_log,
                )
                self.assertEqual(res["retried"], [f"org/repo#97@{head[:12]}"])
                self.assertEqual(res["alerted"], [])
            self.assertEqual(len(retried_calls), cron_watchdog.MAX_RETRIES)

            # 4th pass exhausts retries and emits exactly one deduplicated stall alert
            t4 = now + 4 * (cron_watchdog.RETRY_COOLDOWN_S + 5)
            res4 = cron_watchdog.check_prs(
                ["org/repo"], state, now=t4, gh_bin="gh",
                list_prs_fn=fake_list, status_fn=fake_status, retry_fn=fake_retry, emitter=fake_emit, alert_log=alert_log,
            )
            self.assertEqual(res4["retried"], [])
            self.assertEqual(res4["alerted"], ["org/repo#97"])
            self.assertTrue(alert_log.exists())

            # 5th pass does not duplicate the alert
            res5 = cron_watchdog.check_prs(
                ["org/repo"], state, now=t4 + 600, gh_bin="gh",
                list_prs_fn=fake_list, status_fn=fake_status, retry_fn=fake_retry, emitter=fake_emit, alert_log=alert_log,
            )
            self.assertEqual(res5["alerted"], [])

    def test_stalled_blocked_and_review_tasks_alert_once_after_threshold(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(tasks, "ROOT", root):
                db = tasks.connect()
            try:
                old_ts = (datetime.now(timezone.utc) - timedelta(minutes=45)).isoformat()
                fresh_ts = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
                db.execute(
                    "INSERT INTO tasks (id, title, goal, acceptance, priority, dependencies, kind, state, created, updated, result, error, attempts, repo, spec, not_before) "
                    "VALUES (?, ?, ?, ?, 0, '[]', ?, ?, ?, ?, '{}', ?, 1, 'org/repo', '{}', NULL)",
                    ("exp-stalled", "t", "g", "a", "experiment", "blocked", old_ts, old_ts, "missing matplotlib"),
                )
                db.execute(
                    "INSERT INTO tasks (id, title, goal, acceptance, priority, dependencies, kind, state, created, updated, result, error, attempts, repo, spec, not_before) "
                    "VALUES (?, ?, ?, ?, 0, '[]', ?, ?, ?, ?, '{}', '', 1, 'org/repo', '{}', NULL)",
                    ("exp-fresh", "t", "g", "a", "experiment", "blocked", fresh_ts, fresh_ts),
                )
                db.commit()
                state = {"retries": {}, "alerts": {}}
                emitted = []
                now = datetime.now(timezone.utc).timestamp()
                alerted = cron_watchdog.check_tasks(
                    db, state, now=now, emitter=lambda p: (emitted.append(p) or True), alert_log=root / "a.log",
                )
                self.assertEqual(alerted, ["exp-stalled"])
                self.assertEqual(len(emitted), 1)
                self.assertEqual(emitted[0]["type"], "watchdog.stalled")
                # Deduplicated on second check
                self.assertEqual(
                    cron_watchdog.check_tasks(
                        db, state, now=now + 60, emitter=lambda p: (emitted.append(p) or True), alert_log=root / "a.log",
                    ),
                    [],
                )
            finally:
                db.close()

    def test_delivery_dynamic_model_patcher_is_idempotent(self):
        import sys as _sys
        scripts_dir = str(Path(__file__).resolve().parent.parent / "scripts")
        if scripts_dir not in _sys.path:
            _sys.path.insert(0, scripts_dir)
        import patch_delivery_dynamic_model as pdm

        sample_policy = (
            'import { createHash } from "node:crypto";\n'
            'const DEFAULT_MODEL = "gpt-6.2-sol";\n'
            'export function reviewCovers(r, reviewers, e) { return reviewers.every(({ command, model = DEFAULT_MODEL }) => !!model); }\n'
            'export function reviewSignature(reviewers) { const model = DEFAULT_MODEL; return model; }\n'
        )
        p1 = pdm.patch_review_policy_text(sample_policy)
        self.assertIn("export function resolveDefaultCodexModel(", p1)
        self.assertNotIn('DEFAULT_MODEL = "gpt-6.2-sol"', p1)
        self.assertEqual(pdm.patch_review_policy_text(p1), p1)

        sample_review = (
            'import { reviewCovers, reviewSignature, selectReview, type SharedPolicy } from "./review-policy.ts";\n'
            'export function codexCommand(output: string, effort: string,\n'
            '  model = "gpt-6.2-sol",\n'
            '  options: { ephemeral?: boolean; resume?: string } = {},\n'
            ') {\n'
            '  const common = [\n'
            '    "--ignore-user-config",\n'
            '  ];\n'
            '}\n'
            'const SESSION_GONE_RE = /session/i;\n'
            '  const { command, model = "gpt-6.2-sol" } = reviewer;\n'
            '  const makeArgv = (resume?: string) =>\n'
            '    command ?? [\n'
            '      findProgram("codex", inTheApp),\n'
            '      ...codexCommand(output, effort, model, { ephemeral: !session.persist, resume }),\n'
            '    ];\n'
            '    if (!activeResume || command || !SESSION_GONE_RE.test(errText)) throw error;\n'
            '    if (session.repo && session.prNumber !== undefined) {\n'
            '      clearReviewSlot(session.repo, session.prNumber, session.slot, session.sessionDir);\n'
            '    }\n'
            '    activeResume = undefined;\n'
            '    result = await execReviewerProcess(makeArgv(undefined), snapshotDir, changesFile, input.prompt);\n'
            '  const reviewers = selectReview(config, agent, required, policy);\n'
            '    const model = reviewer.model ?? "gpt-6.2-sol";\n'
        )
        r1 = pdm.patch_review_text(sample_review)
        self.assertIn("MODEL_UNSUPPORTED_RE", r1)
        self.assertIn("...codexProviderArgs(),", r1)
        self.assertIn("resolveDefaultCodexModel(reviewer.model)", r1)
        self.assertEqual(pdm.patch_review_text(r1), r1)


if __name__ == "__main__":
    unittest.main()
