# Small-Project Multi-Model Co-Dev & Mutual Review (Single-Machine & Multi-Machine)

For small projects, prototypes, scripts, or standalone tools that do not need a full task ledger or GitHub webhook pipeline, use `agy-ask` and `codex-worker` directly for **parallel planning, scoped co-development, and mutual code review**.

## 1. Single-Machine Mode (Default — Zero SSH / Zero SyncBox Required)

If Claude / Gemini (`agy`) / Codex (`codex`) are installed on the **same machine**, omit `--ssh` and `AUTOLOOP_REMOTE_SSH`. Both CLIs execute locally:

```bash
# Parallel independent planning (feed a neutral brief so models do not anchor each other)
agy-ask      --plan --file brief.md > gemini-plan.md
codex-worker --mode plan --file brief.md > codex-plan.md

# Scoped backend implementation by Codex, then mutual review
codex-worker --mode dev    --cwd ./my-tool "Implement parser.py and unit tests per spec.md"
codex-worker --mode review --cwd ./my-tool --xhigh "Review parser.py for edge cases and data leaks"
agy-ask      --review      --file ./my-tool/README.md "Check UX clarity and documentation accuracy"
```

## 2. Multi-Machine Mode (Optional — SSH + SyncBox or Git)

When your primary interactive agent (e.g. Claude on Windows or macOS) runs on Machine A, while Gemini (`agy`) and/or Codex (`codex`) run on Machine B (e.g. an always-on Linux workstation with SSH alias `hub`), enable cross-host execution via `--ssh <host>` or `export AUTOLOOP_REMOTE_SSH=<host>`:

```bash
# Install remote_ask.py on Machine B via `python3 scripts/setup.py`
# Then call Machine B synchronously from Machine A:
agy-ask      --ssh hub --plan --file brief.md
codex-worker --ssh hub --mode review --cwd '~/projects/my-tool' "Review the latest diff"
# Quote remote '~' paths so the local shell does not expand them to your local home directory.
# Pass --local to force local execution even when AUTOLOOP_REMOTE_SSH is set.
```

### Sharing a Small Project Directory Across Machines

| Project Type | Recommended Sync | Example `--cwd` on Remote Host |
| --- | --- | --- |
| **Versioned code repository** | Git + GitHub (`git push` / `git pull`) | `--cwd '~/projects/my-repo'` |
| **Lightweight non-Git prototype / scratchpad / docs** | Optional [SyncBox](../optional/syncbox/README.md) (Syncthing real-time sync) | `--cwd '~/SyncBox/prototypes/my-demo'` |

> **Important**: Never place a `.git/` repository inside `SyncBox/` (`optional/syncbox/init_syncbox.py` excludes `.git` in `.stignore` by default). For lightweight non-Git prototypes in `SyncBox/prototypes/<name>`, Machine A and Machine B see edits within seconds, allowing agents on both machines to co-edit and review the same folder synchronously.

## 3. Execution Feedback & Re-plan Gate (Closed-Loop L0 / L1 / L2)

To avoid open-loop drift when execution/experiment results invalidate earlier plan assumptions, execution reports can emit a 1-line trailer:

```text
PLAN_IMPACT: none | minor | major | <1-sentence verifiable reason>
```

- **L0 (`none`)**: Results match expectations -> proceed directly with downstream tasks.
- **L1 (`minor`)**: Minor interface/boundary tweak -> coordinator adjusts the next queued task directly without a full dual-model re-plan.
- **L2 (`major`)**: Experiment gate failed/exceeded expectations, core assumption invalidated, or protected contracts impacted -> `hub/tasks.py` automatically pauses dependent `ready` downstream tasks (`blocked`) so they do not run on stale assumptions. Generate a neutral **Delta Brief** and trigger parallel re-planning:

```bash
python3 hub/tasks.py replan-brief <task-id> > delta-brief.md
agy-ask --plan --file delta-brief.md   # parallel with Claude coordinator
```

