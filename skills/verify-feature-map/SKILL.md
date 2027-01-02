---
name: verify-feature-map
description: "Lightweight doctor + per-surface Feature Map verification template for UI, CLI, or experiment pipelines. Ensures agents test fresh builds in isolated contexts and collect empirical proof. Use on demand via /verify-feature-map."
disable-model-invocation: true
---

# Verify Feature Map

Before claiming a feature, dashboard, or pipeline works, prove it empirically against a fresh build:

1. **Doctor first**: Verify git HEAD / deployed SHA, running process/port ownership, and build freshness (`STALE BUILD` must be cleared before testing).
2. **Isolate checkouts**: Distinguish isolated worktrees (`test -f .git`) from the primary checkout; never mutate or connect to the owner's live desktop session or production DB without an explicit flag.
3. **Feature map coverage**: Keep one compact markdown file per user-facing surface under `docs/feature-map/<surface>.md` listing: entry points, stable selectors/commands, expected observable end states, and what evidence counts (rendered screenshot, JSON receipt, test command output).
4. **Evidence over claims**: Report exact commands run, artifacts captured, and any skipped surface with its concrete reason — never claim "verified" from static code reading alone.
