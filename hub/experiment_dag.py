#!/usr/bin/env python3
"""Declarative post-train Experiment DAG pipeline (`train -> val-eval -> compare -> draft results PR`).

Automates routine within-contract GPU experiment follow-ups while enforcing hard Python redline
guardrails: held-out / `test` / `final` / frozen evaluations are NEVER auto-unlocked or auto-accepted
without explicit owner authorization.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sys

_SELF_DIR = Path(__file__).resolve().parent
for _cand in (_SELF_DIR, _SELF_DIR.parent / "memory"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

import brain_index  # noqa: E402
import hub_config  # noqa: E402
import tasks  # noqa: E402

ROOT = hub_config.ROOT
REDLINE_EXP_RE = re.compile(
    r"(?:(?<![A-Za-z0-9])(?:held[-_ ]?out|final|blind|frozen|test[-_ ]?split)(?![A-Za-z0-9])|scale_up_v[12]|test\s*初态|封存|终测|盲测|改主对照|非劣界)",
    re.I,
)
HOLD_NOT_BEFORE = "2099-01-01T00:00:00+00:00"
MIN_VERDICT_EPISODES = 30


def _safe_print_json(payload: dict) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    try:
        print(text)
    except UnicodeEncodeError:
        print(json.dumps(payload, ensure_ascii=True, indent=2))


def is_redline_experiment_stage(stage: dict) -> bool:
    """Return True if a stage touches held-out/test/final/frozen evaluations or redline keywords."""
    if not isinstance(stage, dict):
        return False
    spec = stage.get("spec") if isinstance(stage.get("spec"), dict) else {}
    split = str(spec.get("split") or spec.get("eval_split") or stage.get("split") or "").strip().lower()
    if split in ("test", "heldout", "held-out", "final", "blind"):
        return True
    blob = "\n".join(
        str(x or "")
        for x in (
            stage.get("id"),
            stage.get("title"),
            stage.get("goal"),
            stage.get("acceptance"),
            json.dumps(spec, ensure_ascii=False, sort_keys=True),
        )
    )
    return bool(REDLINE_EXP_RE.search(blob))


def enqueue_experiment_pipeline(
    db,
    pipeline: dict,
    *,
    gate_redline: bool = False,
    source: str = "experiment-dag",
) -> dict:
    """Enqueue a declarative `train -> val-eval -> draft results PR` DAG into `tasks.db`.

    Redline safety:
      - Any stage matching `is_redline_experiment_stage()` raises `ValueError` by default.
      - With `gate_redline=True`, the redline stage is enqueued ONLY with `not_before=2099-...`
        and `auto_accept=False` so it requires explicit owner decision before running.
    """
    pid = str(pipeline.get("pipeline_id") or "").strip()
    repo = str(pipeline.get("repo") or "").strip()
    runner = str(pipeline.get("runner") or "").strip()
    if not pid or not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", pid):
        raise ValueError("Invalid pipeline_id")
    if not repo or repo not in tasks.REPOSITORIES:
        raise ValueError(f"Repository is not enabled for tasks: {repo}")

    train_defs = pipeline.get("train_tasks") or []
    if not isinstance(train_defs, list):
        raise ValueError("train_tasks must be a list")

    notify_feishu = bool(pipeline.get("notify_feishu", True))
    staged_payloads: list[tuple[str, dict]] = []
    train_ids: list[str] = []
    for idx, tdef in enumerate(train_defs):
        if not isinstance(tdef, dict):
            raise ValueError("Each train task must be a dict")
        tid = str(tdef.get("id") or f"{pid}-train-{idx + 1}").strip()
        tspec = dict(tdef.get("spec") or {})
        if runner and "runner" not in tspec:
            tspec["runner"] = runner
        tspec.setdefault("mode", "train")
        tspec["pipeline_id"] = pid
        tspec["pipeline_stage"] = "train"
        tspec["notify_feishu"] = notify_feishu
        redline = is_redline_experiment_stage({**tdef, "id": tid, "spec": tspec})
        if redline and not gate_redline:
            raise ValueError(f"Refusing to auto-enqueue redline train stage: {tid}")
        tspec["auto_accept"] = False if redline else bool(tspec.get("auto_accept", True))
        deps = list(tdef.get("dependencies") or [])
        if idx > 0 and tdef.get("chain_prev", False):
            deps = list(dict.fromkeys(deps + [train_ids[-1]]))
        staged_payloads.append((
            "train",
            {
                "id": tid,
                "repo": repo,
                "kind": "experiment",
                "title": str(tdef.get("title") or f"{pid} train #{idx + 1}")[:120],
                "goal": str(tdef.get("goal") or f"Run training stage {tid} for pipeline {pid}."),
                "acceptance": str(tdef.get("acceptance") or "Training finishes with status=ok receipt and saved checkpoint."),
                "priority": int(tdef.get("priority", 1)),
                "dependencies": deps,
                "spec": tspec,
                "not_before": HOLD_NOT_BEFORE if redline else tdef.get("not_before"),
            },
        ))
        train_ids.append(tid)

    eval_id: str | None = None
    eval_def = pipeline.get("val_eval")
    if isinstance(eval_def, dict):
        eid = str(eval_def.get("id") or f"{pid}-val-eval").strip()
        espec = dict(eval_def.get("spec") or {})
        if runner and "runner" not in espec:
            espec["runner"] = runner
        espec.setdefault("mode", "eval_arms")
        espec.setdefault("split", "val")
        espec["pipeline_id"] = pid
        espec["pipeline_stage"] = "val_eval"
        espec["notify_feishu"] = notify_feishu
        redline = is_redline_experiment_stage({**eval_def, "id": eid, "spec": espec})
        if redline and not gate_redline:
            raise ValueError(f"Refusing to auto-enqueue redline eval stage: {eid}")
        espec["auto_accept"] = False if redline else bool(espec.get("auto_accept", True))
        deps = list(dict.fromkeys(list(eval_def.get("dependencies") or []) + train_ids))
        staged_payloads.append((
            "eval",
            {
                "id": eid,
                "repo": repo,
                "kind": "experiment",
                "title": str(eval_def.get("title") or f"{pid} val closed-loop evaluation")[:120],
                "goal": str(eval_def.get("goal") or f"Run within-contract val evaluation for pipeline {pid}."),
                "acceptance": str(eval_def.get("acceptance") or "All val arms complete with zero disconnects and receipt saved."),
                "priority": int(eval_def.get("priority", 1)),
                "dependencies": deps,
                "spec": espec,
                "not_before": HOLD_NOT_BEFORE if redline else eval_def.get("not_before"),
            },
        ))
        eval_id = eid

    archive_id: str | None = None
    arch_def = pipeline.get("archive_pr")
    if isinstance(arch_def, dict):
        aid = str(arch_def.get("id") or f"{pid}-archive-results").strip()
        upstream = [eval_id] if eval_id else list(train_ids)
        deps = list(dict.fromkeys(list(arch_def.get("dependencies") or []) + upstream))
        arch_redline = is_redline_experiment_stage({**arch_def, "id": aid})
        if arch_redline and not gate_redline:
            raise ValueError(f"Refusing to auto-enqueue redline archive stage: {aid}")
        staged_payloads.append((
            "archive",
            {
                "id": aid,
                "repo": repo,
                "kind": str(arch_def.get("kind") or "develop"),
                "title": str(arch_def.get("title") or f"Archive {pid} val comparison results & draft PR")[:120],
                "goal": str(
                    arch_def.get("goal")
                    or f"Summarize completed pipeline `{pid}` val receipts into comparison table and open a draft results PR (results/ and docs/ only; never modify model code)."
                ),
                "acceptance": str(
                    arch_def.get("acceptance")
                    or "1. Summary numbers match raw receipts; 2. Repo checks pass; 3. Draft results PR opened cleanly."
                ),
                "priority": int(arch_def.get("priority", 2)),
                "dependencies": deps,
                "not_before": HOLD_NOT_BEFORE if arch_redline else arch_def.get("not_before"),
            },
        ))
        archive_id = aid

    # Commit only after ALL stages pass redline and schema validation (no partial DB writes on rejection).
    created_trains: list[str] = []
    created_eval: str | None = None
    created_archive: str | None = None
    for role, payload in staged_payloads:
        created = tasks.add(db, payload, source=source)
        if role == "train":
            created_trains.append(created)
        elif role == "eval":
            created_eval = created
        elif role == "archive":
            created_archive = created

    task_ids = list(created_trains)
    if created_eval:
        task_ids.append(created_eval)
    if created_archive:
        task_ids.append(created_archive)
    return {
        "ok": True,
        "pipeline_id": pid,
        "train_ids": created_trains,
        "eval_id": created_eval,
        "archive_id": created_archive,
        "task_ids": task_ids,
    }


def render_experiment_comparison_md(db, pipeline_id: str, *, triggered_task_id: str = "") -> str:
    """Render concise Chinese comparison summary strictly from real `tasks.db` receipts."""
    rows = db.execute(
        "SELECT id, repo, kind, state, title, spec, result, updated FROM tasks WHERE kind='experiment' ORDER BY created, id"
    ).fetchall()
    matched: list[dict] = []
    for r in rows:
        try:
            sp = json.loads(r["spec"] or "{}")
        except json.JSONDecodeError:
            sp = {}
        if str(sp.get("pipeline_id") or "") == pipeline_id or (triggered_task_id and r["id"] == triggered_task_id):
            try:
                res = json.loads(r["result"] or "{}")
            except json.JSONDecodeError:
                res = {}
            matched.append({"row": r, "spec": sp, "result": res})
    if not matched:
        return ""

    lines = [f"### 实验流水线进展：`{brain_index.sanitize_brain_text(pipeline_id)}`"]
    low_sample_warn = False
    arm_rows: list[str] = []
    for item in matched:
        r = item["row"]
        res = item["result"]
        wall_s = res.get("wall_s")
        wall_txt = f"{wall_s}s" if isinstance(wall_s, (int, float)) else "-"
        out_name = brain_index.sanitize_brain_text(str(res.get("output_name") or ""))
        extra = f" | 产物 `{out_name}`" if out_name else ""
        lines.append(f"- `{r['id']}`：**{r['state']}**（耗时 {wall_txt}{extra}）")
        arms = res.get("arms") if isinstance(res.get("arms"), dict) else {}
        for arm_name, metrics in sorted(arms.items()):
            if not isinstance(metrics, dict):
                continue
            sr = metrics.get("sr", metrics.get("success_rate"))
            eps = metrics.get("episodes", metrics.get("n"))
            disc = metrics.get("disconnected", 0)
            if isinstance(eps, (int, float)) and eps < MIN_VERDICT_EPISODES:
                low_sample_warn = True
            sr_txt = f"{sr:.3f}" if isinstance(sr, (int, float)) else str(sr if sr is not None else "-")
            arm_rows.append(f"| `{r['id']}` | `{brain_index.sanitize_brain_text(str(arm_name))}` | {sr_txt} | {eps if eps is not None else '-'} | {disc} |")

    if arm_rows:
        lines.extend([
            "",
            "| 任务 | Arm | 成功率 | 回合数 | 断连 |",
            "| :--- | :--- | :---: | :---: | :---: |",
            *arm_rows,
        ])
    if low_sample_warn:
        lines.append("\n> 注：含 `<30` 回合的小样本组，仅报实测数，不下胜负结论。")
    return "\n".join(lines).strip()


def on_experiment_accepted(
    db,
    task: dict,
    spec: dict,
    receipt: dict,
    *,
    root: Path | None = None,
    runner=None,
) -> dict:
    """Post-accept hook called by `gpu_worker.py` after `tasks.accept(db, identity)`.

    1. Safely enqueues any `spec.on_done_enqueue` follow-ups (strictly redline-guarded).
    2. Renders real-receipt comparison Markdown to `state/exp_pipeline_<pid>.md`.
    3. If `spec.notify_feishu` is true and `feishu_chat.enabled=true`, pushes a deduplicated
       conclusion card to domestic Feishu DM.
    """
    if root is not None:
        resolved_root = Path(root)
    else:
        resolved_root = tasks.ROOT.parent if tasks.ROOT.name == "tasks" else hub_config.ROOT
    root = resolved_root
    pid = str(spec.get("pipeline_id") or task.get("id") or "exp").strip()
    enqueued_followups: list[str] = []

    raw_followups = spec.get("on_done_enqueue")
    if isinstance(raw_followups, list):
        for idx, fdef in enumerate(raw_followups[:4]):
            if not isinstance(fdef, dict):
                continue
            fid = str(fdef.get("id") or f"{task['id']}-next-{idx + 1}").strip()
            fkind = str(fdef.get("kind") or "experiment").strip()
            fspec = dict(fdef.get("spec") or {}) if fkind == "experiment" else {}
            redline = is_redline_experiment_stage({**fdef, "id": fid, "spec": fspec})
            if redline and fkind == "experiment":
                fspec["auto_accept"] = False
            if fkind == "experiment":
                fspec.setdefault("pipeline_id", pid)
            payload = {
                "id": fid,
                "repo": str(fdef.get("repo") or task.get("repo") or hub_config.get_default_repo()),
                "kind": fkind,
                "title": str(fdef.get("title") or f"Follow-up {fid}")[:120],
                "goal": str(fdef.get("goal") or f"Follow-up stage triggered after {task['id']}."),
                "acceptance": str(fdef.get("acceptance") or "Completes cleanly with verified receipt."),
                "priority": int(fdef.get("priority", 1)),
                "dependencies": list(dict.fromkeys(list(fdef.get("dependencies") or []) + [task["id"]])),
                "not_before": HOLD_NOT_BEFORE if redline else fdef.get("not_before"),
            }
            if fkind == "experiment":
                payload["spec"] = fspec
            try:
                created = tasks.add(db, payload, source=f"experiment-dag:{task['id']}")
                enqueued_followups.append(created)
            except ValueError:
                continue

    summary_md = render_experiment_comparison_md(db, pid, triggered_task_id=str(task.get("id") or ""))
    out_path = None
    if summary_md:
        safe_pid = re.sub(r"[^A-Za-z0-9._-]+", "_", pid)[:64] or "exp"
        out_path = root / "state" / f"exp_pipeline_{safe_pid}.md"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_suffix(".md.tmp")
        tmp.write_text(summary_md + "\n", encoding="utf-8")
        tmp.replace(out_path)

    feishu_res = {"sent": False, "reason": "notify_disabled"}
    if summary_md and bool(spec.get("notify_feishu", False)):
        import scheduler_worker  # noqa: E402

        feishu_res = scheduler_worker.push_digest_to_feishu(
            root,
            summary_md,
            {"items": []},
            force_push=False,
            hash_filename="last_exp_pipeline_hash.txt",
            idempotency_prefix="autoloop-exp",
            runner=runner,
        )

    return {
        "ok": True,
        "pipeline_id": pid,
        "enqueued_followups": enqueued_followups,
        "summary_path": str(out_path) if out_path else "",
        "feishu_push": feishu_res,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Declarative Experiment DAG pipeline helper for Autoloop Hub.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_enq = sub.add_parser("enqueue-pipeline", help="Enqueue a train -> val-eval -> archive PR pipeline JSON")
    p_enq.add_argument("--file", required=True, help="Path to pipeline JSON file")
    p_enq.add_argument("--gate-redline", action="store_true", help="Gate redline stages with not_before instead of rejecting")
    p_sum = sub.add_parser("summarize", help="Render comparison Markdown for a pipeline_id")
    p_sum.add_argument("pipeline_id")
    args = ap.parse_args(argv)

    with closing(tasks.connect()) as db:
        if args.cmd == "enqueue-pipeline":
            spec = json.loads(Path(args.file).read_text(encoding="utf-8"))
            res = enqueue_experiment_pipeline(db, spec, gate_redline=args.gate_redline)
            _safe_print_json(res)
            return 0
        md = render_experiment_comparison_md(db, args.pipeline_id)
        try:
            print(md)
        except UnicodeEncodeError:
            print(md.encode("ascii", "replace").decode("ascii"))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
