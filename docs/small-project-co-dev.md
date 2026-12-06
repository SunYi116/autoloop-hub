# Small-Project Multi-Model Co-Dev & Mutual Review (Single-Machine & Multi-Machine)

For small projects, prototypes, scripts, or standalone tools that do not need a full task ledger or GitHub webhook pipeline, use `ask-gemini` and `ask-codex` directly for **parallel planning, scoped co-development, and mutual code review**.

## 1. Single-Machine Mode (Default — Zero SSH / Zero SyncBox Required)

If Claude / Gemini (`agy`) / Codex (`codex`) are installed on the **same machine**, omit `--ssh` and `AUTOLOOP_REMOTE_SSH`. Both CLIs execute locally:

```bash
# Parallel independent planning (feed a neutral brief so models do not anchor each other)
ask-gemini --mode plan --file brief.md > gemini-plan.md
ask-codex  --mode plan --file brief.md > codex-plan.md

# Scoped backend implementation by Codex, then mutual review
ask-codex  --mode dev --cwd ./my-tool "Implement parser.py and unit tests per spec.md"
ask-codex  --mode review --cwd ./my-tool --effort xhigh "Review parser.py for edge cases and data leaks"
ask-gemini --mode review --file ./my-tool/README.md "Check UX clarity and documentation accuracy"
```

## 2. Multi-Machine Mode (Optional — SSH + SyncBox or Git)

When your primary interactive agent (e.g. Claude on Windows or macOS) runs on Machine A, while Gemini (`agy`) and/or Codex (`codex`) run on Machine B (e.g. an always-on Linux workstation with SSH alias `hub`), enable cross-host execution via `--ssh <host>` or `export AUTOLOOP_REMOTE_SSH=<host>`:

```bash
# Install remote_ask.py on Machine B via `python3 scripts/setup.py`
# Then call Machine B synchronously from Machine A:
ask-gemini --ssh hub --mode plan --file brief.md
ask-codex  --ssh hub --mode review --cwd ~/projects/my-tool "Review the latest diff"
```

### Sharing a Small Project Directory Across Machines

Choose the sync mechanism by whether the project uses Git:

| Project Type | Recommended Sync | Example `--cwd` on Remote Host |
| --- | --- | --- |
| **Versioned code repository** | Git + GitHub (`git push` / `git pull`) | `--cwd ~/projects/my-repo` |
| **Lightweight non-Git prototype / scratchpad / docs** | Optional [SyncBox](../optional/syncbox/README.md) (Syncthing real-time sync) | `--cwd ~/SyncBox/prototypes/my-demo` |

> **Important**: Never place a `.git/` repository inside `SyncBox/` (concurrent Syncthing writes can corrupt Git index/pack files; `optional/syncbox/init_syncbox.py` excludes `.git` in `.stignore` by default). For lightweight non-Git prototypes in `SyncBox/prototypes/<name>`, Machine A and Machine B see file edits within seconds, allowing Claude on Machine A and Codex/Gemini on Machine B to co-edit and review the same folder synchronously.
