#!/usr/bin/env python3
"""Checkpointed intra-task Step-DAG execution engine (`hub/step_graph.py`).

Allows a single complex task (e.g. research `collect -> train -> eval -> report` or
routine `research -> draft -> render -> verify`) to persist per-step checkpoints and
rerun ONLY failed or invalidated steps and their downstream dependents while skipping
already-completed valid upstream/parallel steps.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import Callable

_SELF_DIR = Path(__file__).resolve().parent
for _cand in (_SELF_DIR, _SELF_DIR.parent / "memory"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

import harvest_collector  # noqa: E402
import hub_config  # noqa: E402

BUILTIN_TEMPLATES: dict[str, list[dict]] = {
    "research_pipeline": [
        {"id": "collect", "name": "采集/准备数据", "depends_on": [], "kind": "collect"},
        {"id": "train", "name": "训练模型", "depends_on": ["collect"], "kind": "train"},
        {"id": "eval", "name": "闭环评测", "depends_on": ["train"], "kind": "eval"},
        {"id": "report", "name": "汇总报表与图表", "depends_on": ["eval"], "kind": "report"},
    ],
    "routine_deliverable": [
        {"id": "research", "name": "整理资料与上下文", "depends_on": [], "kind": "research"},
        {"id": "draft", "name": "撰写初稿内容", "depends_on": ["research"], "kind": "draft"},
        {"id": "render", "name": "渲染排版成品", "depends_on": ["draft"], "kind": "render"},
        {"id": "verify", "name": "独立验收与复核", "depends_on": ["render"], "kind": "verify"},
    ],
}


def normalize_steps(raw_steps: list[dict] | str) -> list[dict]:
    """Normalize either a built-in template name or a custom list of step dicts."""
    if isinstance(raw_steps, str):
        key = raw_steps.strip()
        if key not in BUILTIN_TEMPLATES:
            raise ValueError(f"unknown step_graph template: {key}")
        raw_steps = BUILTIN_TEMPLATES[key]
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError("steps must be a non-empty list")

    norm: list[dict] = []
    for item in raw_steps:
        if not isinstance(item, dict):
            raise ValueError("each step must be a dict")
        sid = str(item.get("id") or "").strip()
        if not sid:
            raise ValueError("step missing non-empty `id`")
        deps = [str(d).strip() for d in (item.get("depends_on") or []) if str(d).strip()]
        outs = [str(o).strip() for o in (item.get("outputs") or []) if str(o).strip()]
        norm.append({
            "id": sid,
            "name": str(item.get("name") or sid).strip(),
            "depends_on": deps,
            "kind": str(item.get("kind") or "step").strip(),
            "config": dict(item.get("config") or {}) if isinstance(item.get("config"), dict) else {},
            "outputs": outs,
        })
    validate_graph(norm)
    return norm


def validate_graph(steps: list[dict]) -> list[str]:
    """Validate uniqueness, dependency existence, and acyclicity; return topological order."""
    by_id: dict[str, dict] = {}
    for st in steps:
        sid = st["id"]
        if sid in by_id:
            raise ValueError(f"duplicate step id: {sid}")
        by_id[sid] = st

    in_deg: dict[str, int] = {sid: 0 for sid in by_id}
    children: dict[str, list[str]] = {sid: [] for sid in by_id}
    for sid, st in by_id.items():
        for dep in st.get("depends_on") or []:
            if dep not in by_id:
                raise ValueError(f"step `{sid}` depends on unknown step `{dep}`")
            if dep == sid:
                raise ValueError(f"step `{sid}` cannot depend on itself")
            children[dep].append(sid)
            in_deg[sid] += 1

    queue = [sid for sid, deg in in_deg.items() if deg == 0]
    order: list[str] = []
    while queue:
        cur = queue.pop(0)
        order.append(cur)
        for ch in children[cur]:
            in_deg[ch] -= 1
            if in_deg[ch] == 0:
                queue.append(ch)
    if len(order) != len(by_id):
        raise ValueError("cycle detected in step_graph")
    return order


def invalidate_downstream(steps: list[dict], target_ids: list[str]) -> set[str]:
    """Return target_ids plus all transitive downstream dependents in the DAG."""
    by_id = {st["id"]: st for st in steps}
    children: dict[str, list[str]] = {sid: [] for sid in by_id}
    for sid, st in by_id.items():
        for dep in st.get("depends_on") or []:
            if dep in children:
                children[dep].append(sid)

    dirty: set[str] = set()
    stack = [tid for tid in target_ids if tid in by_id]
    while stack:
        cur = stack.pop()
        if cur in dirty:
            continue
        dirty.add(cur)
        stack.extend(children.get(cur, []))
    return dirty


def _file_fingerprint(path: Path) -> str:
    try:
        st = path.stat()
    except OSError:
        return "missing"
    if st.st_size <= 1_048_576 and path.is_file():
        try:
            h = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
            return f"sha:{h}:{st.st_size}"
        except OSError:
            pass
    return f"stat:{int(st.st_mtime_ns)}:{st.st_size}"


def compute_inputs_sha(step: dict, upstream_records: dict[str, dict]) -> str:
    """Deterministic digest of step definition/config plus upstream outputs."""
    up_sig = {}
    for dep in sorted(step.get("depends_on") or []):
        rec = upstream_records.get(dep) or {}
        up_sig[dep] = {
            "inputs_sha": rec.get("inputs_sha", ""),
            "result_hash": rec.get("result_hash", ""),
            "output_files": rec.get("output_files", []),
        }
    payload = {
        "id": step["id"],
        "kind": step.get("kind", "step"),
        "config": step.get("config") or {},
        "outputs": step.get("outputs") or [],
        "upstream": up_sig,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _resolve_output_path(rel: str, *, work_dir: Path | None = None) -> Path:
    p = Path(rel)
    if work_dir is not None:
        base = Path(work_dir).resolve()
        resolved = p.resolve() if p.is_absolute() else (base / p).resolve()
        if not resolved.is_relative_to(base):
            raise ValueError(f"step output path escapes work_dir: {rel}")
        return resolved
    return p


def _outputs_present(output_files: list[str], *, work_dir: Path | None = None, expected_sigs: dict[str, str] | None = None) -> bool:
    for rel in output_files:
        try:
            p = _resolve_output_path(rel, work_dir=work_dir)
        except ValueError:
            return False
        if not p.exists():
            return False
        if expected_sigs and rel in expected_sigs:
            if _file_fingerprint(p) != expected_sigs[rel]:
                return False
    return True


def checkpoint_path_for(checkpoint_dir: Path, task_id: str) -> Path:
    safe_id = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in str(task_id or "task"))[:80]
    return Path(checkpoint_dir) / f"{safe_id}.json"


def load_checkpoint(path: Path) -> dict:
    if not path.is_file():
        return {"steps": {}, "updated_at": 0.0}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("steps"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"steps": {}, "updated_at": 0.0}


def save_checkpoint(path: Path, state: dict) -> None:
    state["updated_at"] = round(time.time(), 3)
    harvest_collector.write_private_text(path, json.dumps(state, ensure_ascii=False, indent=2, default=str) + "\n")


def run_step_graph(
    task_id: str,
    raw_steps: list[dict] | str,
    runner: Callable[[dict, dict[str, dict]], dict],
    *,
    checkpoint_dir: Path,
    work_dir: Path | None = None,
    invalidate_from: list[str] | None = None,
    max_parallel: int = 2,
    fail_fast: bool = False,
    force_all: bool = False,
) -> dict:
    """Execute a Step-DAG with per-step checkpoints and localized retry/invalidation.

    `runner(step, upstream_results)` must return a dict optionally containing:
      - `output_files`: list[str] of files produced by this step
      - `summary`: short human-readable summary
      - `data`: arbitrary JSON-serializable payload passed to downstream steps
    """
    steps = normalize_steps(raw_steps)
    by_id = {st["id"]: st for st in steps}
    ckpt_path = checkpoint_path_for(checkpoint_dir, task_id)
    state = load_checkpoint(ckpt_path)
    state["task_id"] = task_id
    records: dict[str, dict] = dict(state.get("steps") or {})

    dirty_ids: set[str] = set(by_id.keys()) if force_all else set()
    if invalidate_from:
        inv_list = [invalidate_from] if isinstance(invalidate_from, str) else list(invalidate_from)
        dirty_ids |= invalidate_downstream(steps, [str(x).strip() for x in inv_list if str(x).strip()])
    for did in dirty_ids:
        if did in records:
            records[did]["status"] = "invalidated"

    lock = threading.Lock()
    state["steps"] = records
    save_checkpoint(ckpt_path, state)

    completed: list[str] = []
    skipped_cached: list[str] = []
    failed: dict[str, str] = {}
    blocked_upstream: list[str] = []
    remaining = set(by_id.keys())

    def _exec_one(st: dict, in_sha: str, upstream_map: dict[str, dict]) -> tuple[str, bool, dict | str]:
        sid = st["id"]
        started = round(time.time(), 3)
        with lock:
            prev = dict(records.get(sid) or {})
            attempts = int(prev.get("attempts") or 0) + 1
            records[sid] = {
                **prev,
                "status": "running",
                "inputs_sha": in_sha,
                "attempts": attempts,
                "started_at": started,
            }
            save_checkpoint(ckpt_path, state)
        try:
            out = runner(st, upstream_map)
            if not isinstance(out, dict):
                out = {"data": out}
            out_files = [str(x) for x in (out.get("output_files") or st.get("outputs") or []) if str(x).strip()]
            if out_files and not _outputs_present(out_files, work_dir=work_dir):
                raise FileNotFoundError(f"step `{sid}` declared missing or invalid output files: {out_files}")
            file_sigs = {
                f: _file_fingerprint(_resolve_output_path(f, work_dir=work_dir))
                for f in out_files
            }
            safe_data = json.loads(json.dumps(out.get("data"), ensure_ascii=False, default=str))
            res_hash = hashlib.sha256(
                json.dumps({"data": safe_data, "files": file_sigs}, sort_keys=True, ensure_ascii=False).encode("utf-8")
            ).hexdigest()[:16]
            finished = round(time.time(), 3)
            rec = {
                "status": "done",
                "inputs_sha": in_sha,
                "result_hash": res_hash,
                "output_files": out_files,
                "output_sigs": file_sigs,
                "summary": harvest_collector.sanitize_private_text(str(out.get("summary") or st["name"]))[:240],
                "data": safe_data,
                "attempts": attempts,
                "started_at": started,
                "finished_at": finished,
                "error": "",
            }
            with lock:
                records[sid] = rec
                save_checkpoint(ckpt_path, state)
            return sid, True, rec
        except Exception as exc:
            err = harvest_collector.sanitize_private_text(f"{type(exc).__name__}: {exc}")[:260]
            finished = round(time.time(), 3)
            with lock:
                prev_safe = dict(records.get(sid) or {})
                records[sid] = {
                    "status": "failed",
                    "inputs_sha": in_sha,
                    "attempts": attempts,
                    "started_at": started,
                    "finished_at": finished,
                    "output_files": prev_safe.get("output_files") or [],
                    "error": err,
                }
                save_checkpoint(ckpt_path, state)
            return sid, False, err

    workers = max(1, int(max_parallel))
    while remaining:
        # Mark steps whose upstream failed/blocked as blocked_upstream immediately
        progress = False
        for sid in list(remaining):
            deps = by_id[sid]["depends_on"]
            if any(d in failed or d in blocked_upstream for d in deps):
                blocked_upstream.append(sid)
                remaining.remove(sid)
                progress = True

        ready = [
            sid for sid in sorted(remaining)
            if all(d in completed or d in skipped_cached for d in by_id[sid]["depends_on"])
        ]
        if not ready:
            if progress:
                continue
            break

        # Fast-path cache check before dispatching wave
        to_run: list[tuple[dict, str, dict[str, dict]]] = []
        for sid in ready:
            st = by_id[sid]
            upstream_map = {d: dict(records.get(d) or {}) for d in st["depends_on"]}
            in_sha = compute_inputs_sha(st, upstream_map)
            prev = records.get(sid) or {}
            prev_files = list(prev.get("output_files") or st.get("outputs") or [])
            prev_sigs = prev.get("output_sigs") if isinstance(prev.get("output_sigs"), dict) else None
            if (
                sid not in dirty_ids
                and prev.get("status") == "done"
                and prev.get("inputs_sha") == in_sha
                and _outputs_present(prev_files, work_dir=work_dir, expected_sigs=prev_sigs)
            ):
                skipped_cached.append(sid)
                remaining.remove(sid)
            else:
                to_run.append((st, in_sha, upstream_map))

        if not to_run:
            continue

        if workers == 1 or len(to_run) == 1:
            for st, in_sha, up_map in to_run:
                sid, ok, payload = _exec_one(st, in_sha, up_map)
                remaining.remove(sid)
                if ok:
                    completed.append(sid)
                else:
                    failed[sid] = str(payload)
                    if fail_fast:
                        break
        else:
            with ThreadPoolExecutor(max_workers=min(workers, len(to_run))) as pool:
                futs = {pool.submit(_exec_one, st, in_sha, up_map): st["id"] for st, in_sha, up_map in to_run}
                for fut in as_completed(futs):
                    sid, ok, payload = fut.result()
                    remaining.remove(sid)
                    if ok:
                        completed.append(sid)
                    else:
                        failed[sid] = str(payload)

        if failed and fail_fast:
            for sid in sorted(remaining):
                blocked_upstream.append(sid)
            remaining.clear()
            break

    return {
        "ok": not failed and not blocked_upstream and not remaining,
        "task_id": task_id,
        "completed": completed,
        "skipped_cached": skipped_cached,
        "failed": failed,
        "blocked_upstream": blocked_upstream,
        "checkpoint_path": str(ckpt_path),
        "steps": {sid: records.get(sid, {}) for sid in by_id},
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Inspect or invalidate intra-task Step-DAG checkpoints.")
    ap.add_argument("--checkpoint-dir", default=str(hub_config.ROOT / "state" / "checkpoints"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("templates", help="List built-in Step-DAG templates")
    p_st = sub.add_parser("status", help="Show checkpoint status for a task_id")
    p_st.add_argument("task_id")
    p_inv = sub.add_parser("invalidate", help="Invalidate one or more steps (and downstream if --template given)")
    p_inv.add_argument("task_id")
    p_inv.add_argument("step_ids", nargs="+")
    p_inv.add_argument("--template", default="")
    args = ap.parse_args(argv)

    if args.cmd == "templates":
        print(json.dumps(BUILTIN_TEMPLATES, ensure_ascii=False, indent=2))
        return 0
    cdir = Path(args.checkpoint_dir).expanduser().resolve()
    cp = checkpoint_path_for(cdir, args.task_id)
    st = load_checkpoint(cp)
    if args.cmd == "status":
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return 0
    targets = set(args.step_ids)
    if args.template:
        steps = normalize_steps(args.template)
        targets |= invalidate_downstream(steps, list(args.step_ids))
    for sid in targets:
        if sid in st.get("steps", {}):
            st["steps"][sid]["status"] = "invalidated"
    save_checkpoint(cp, st)
    print(json.dumps({"ok": True, "invalidated": sorted(targets), "checkpoint_path": str(cp)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
