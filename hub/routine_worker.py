#!/usr/bin/env python3
"""Non-coding `kind='routine'` worker with capability routing (`linux-text` vs `mac-desktop`).

Handles daily/knowledge tasks (digests, group-meeting drafts, coursework outlines, PPT/study prep)
strictly outside GitHub PRs and KVM VM gates, loads per-domain personal preferences on demand,
records <10-line portfolio index cards, and emits a standardized 4-line delivery card.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sys
import time
import urllib.error
import urllib.request

_SELF_DIR = Path(__file__).resolve().parent
for _cand in (_SELF_DIR, _SELF_DIR.parent / "memory"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

import brain_index  # noqa: E402
import hub_config  # noqa: E402
import memory_funnel  # noqa: E402
import routine_verifier  # noqa: E402
import step_graph  # noqa: E402
import tasks  # noqa: E402

ROOT = hub_config.ROOT


def render_delivery_card(task: dict, *, summary: str, verification: str, deliverable_ref: str, caveats: str = "无") -> str:
    """Render standardized 4-line Chinese delivery card (zero log-digging for the owner)."""
    clean_sum = " ".join(brain_index.sanitize_brain_text(summary).split())[:180]
    clean_ver = " ".join(brain_index.sanitize_brain_text(verification).split())[:160]
    clean_ref = brain_index.sanitize_brain_text(deliverable_ref).strip()[:200]
    clean_cav = " ".join(brain_index.sanitize_brain_text(caveats or "无").split())[:160]
    return "\n".join([
        f"1. **做了什么**：{clean_sum or task.get('title', '')}",
        f"2. **怎么验过**：{clean_ver or '已完成结构与脱敏核验'}",
        f"3. **成品直达**：{clean_ref or '见任务台账交付报告'}",
        f"4. **遗留/待确认**：{clean_cav}",
    ])


def _deepseek_routine_executor(task: dict, domain_ctx: dict) -> dict:
    """Execute pure-text routine task via unlimited DeepSeek endpoint."""
    cfg = hub_config.scheduler_config()
    ds = cfg.get("deepseek") if isinstance(cfg.get("deepseek"), dict) else {}
    base_url = (os.environ.get("DEEPSEEK_BASE_URL") or str(ds.get("base_url") or "")).strip().rstrip("/")
    env_key = str(ds.get("env_key") or "DEEPSEEK_API_KEY").strip() or "DEEPSEEK_API_KEY"
    api_key = (os.environ.get(env_key) or "").strip()
    model = (os.environ.get("DEEPSEEK_MODEL") or str(ds.get("model") or "deepseek-chat")).strip()
    if not base_url or not api_key:
        raise RuntimeError("deepseek_unconfigured")

    spec = json.loads(task.get("spec") or "{}")
    url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    prompt = (
        f"你是主人的个人助理，请完成以下非代码日常任务（领域：{domain_ctx['domain']}）。\n"
        f"任务标题：{task['title']}\n任务目标：{task['goal']}\n验收标准：{task['acceptance']}\n"
    )
    if domain_ctx.get("preference_md"):
        prompt += f"\n【该场景个人偏好卡】\n{domain_ctx['preference_md']}\n"
    if domain_ctx.get("portfolio"):
        prompt += "\n【近期同类成品索引（供衔接参考）】\n" + "\n".join(p["content"] for p in domain_ctx["portfolio"]) + "\n"
    if spec.get("attachments"):
        prompt += "\n【附件摘要】\n" + json.dumps(spec["attachments"], ensure_ascii=False)[:2000] + "\n"
    if domain_ctx.get("repair_feedback"):
        prompt += "\n【独立验收退回问题（必须逐条修复，不可敷衍）】\n" + "\n".join(
            f"- {x}" for x in domain_ctx["repair_feedback"]
        ) + "\n"
    prompt += "\n请直接输出可直接使用的中文 Markdown 成品内容，去 AI 味、不说套话。"

    body = json.dumps({
        "model": model,
        "temperature": 0.3,
        "messages": [
            {"role": "system", "content": "Output concise, clean, ready-to-use Chinese Markdown deliverables."},
            {"role": "user", "content": prompt},
        ],
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    content = str((((data.get("choices") or [{}])[0]).get("message") or {}).get("content") or "").strip()
    if not content:
        raise RuntimeError("empty_routine_response")
    return {
        "content_md": content,
        "summary": f"已完成「{task['title']}」（{domain_ctx['domain']}）",
        "verification": "已按场景偏好卡生成并完成脱敏校验",
        "caveats": "无",
    }


def run_routine_once(
    db,
    root: Path,
    *,
    node_capabilities: list[str] | None = None,
    executor=None,
    verifier=None,
    step_runner=None,
    force: bool = False,
) -> dict:
    """Claim and execute at most one capability-matching `kind='routine'` task.

    Enforces independent Verification + auto-repair loop (up to `max_verify_rounds`) before
    marking `done`, and supports checkpointed intra-task Step-DAG execution when `spec.steps`
    or `spec.pipeline` is declared.
    """
    root = Path(root)
    cfg = hub_config.routine_config()
    if not force and not cfg.get("enabled", True):
        return {"status": "disabled", "task_id": None}
    caps = set(node_capabilities if node_capabilities is not None else (cfg.get("node_capabilities") or ["linux-text"]))

    def _cap_accept(row) -> bool:
        try:
            spec = json.loads(row["spec"] or "{}")
        except json.JSONDecodeError:
            spec = {}
        needed = str(spec.get("capability") or "linux-text").strip()
        return needed in caps

    task = tasks.claim(
        db,
        kind="routine",
        accept=_cap_accept,
        max_running=int(cfg.get("max_concurrent") or 2),
        worker_pid=os.getpid(),
    )
    if not task:
        return {"status": "idle", "task_id": None}

    try:
        spec = json.loads(task.get("spec") or "{}")
        if not isinstance(spec, dict):
            spec = {}
        domain = str(spec.get("domain") or "general")
        domain_ctx = memory_funnel.load_domain_context(root / "brain", domain, f"{task['title']}\n{task['goal']}", limit=3)
        exec_fn = executor or _deepseek_routine_executor
        deliv_dir = root / str(cfg.get("deliverables_dir") or "deliverables/routine")
        deliv_dir.mkdir(parents=True, exist_ok=True)
        verify_enabled = bool(spec.get("verify_enabled", cfg.get("verify_enabled", True)))
        max_rounds = max(1, min(4, int(spec.get("max_verify_rounds") or cfg.get("max_verify_rounds") or 2)))
        render_visual = bool(spec.get("render_visual", cfg.get("render_visual", True)))

        # Optional intra-task checkpointed Step-DAG mode (local step retry without re-running completed upstream steps)
        step_report = None
        if (spec.get("steps") or spec.get("pipeline")) and callable(step_runner):
            raw_steps = spec.get("steps") or spec.get("pipeline")
            ckpt_dir = root / "state" / "checkpoints"
            step_report = step_graph.run_step_graph(
                task["id"],
                raw_steps,
                step_runner,
                checkpoint_dir=ckpt_dir,
                work_dir=deliv_dir,
                invalidate_from=spec.get("invalidate_from"),
                max_parallel=int(spec.get("step_max_parallel") or 2),
                fail_fast=bool(spec.get("step_fail_fast", False)),
            )
            if not step_report["ok"]:
                err_items = [f"{k}: {v}" for k, v in step_report["failed"].items()]
                err_msg = brain_index.sanitize_brain_text("步骤图执行失败（已保存上游检查点，重试将只重跑失败格）：" + "; ".join(err_items))[:260]
                tasks.finish(
                    db,
                    task["id"],
                    "blocked",
                    {"completed": "子步骤部分完成，检查点已保存", "step_graph": step_report, "next": err_msg},
                    err_msg,
                )
                return {"status": "blocked", "task_id": task["id"], "error": err_msg, "step_graph": step_report}
            domain_ctx["step_outputs"] = step_report["steps"]

        outcome: dict = {}
        verdict: dict = {"verdict": "APPROVE", "approved": True, "blocking_issues": [], "evidence_summary": "跳过独立验收"}
        out_file = deliv_dir / f"{task['id']}.md"
        artifact_path: Path = out_file
        rounds_run = 0
        repair_feedback: list[str] = []

        for round_idx in range(1, max_rounds + 1):
            rounds_run = round_idx
            round_ctx = dict(domain_ctx)
            if repair_feedback:
                round_ctx["repair_feedback"] = list(repair_feedback)
                round_ctx["repair_round"] = round_idx
            outcome = exec_fn(task, round_ctx)
            content_md = str(outcome.get("content_md") or "").strip()
            if outcome.get("artifact_path"):
                artifact_path = Path(str(outcome["artifact_path"]))
                if not artifact_path.is_absolute():
                    artifact_path = (root / artifact_path).resolve()
            else:
                out_file.write_text(content_md + "\n", encoding="utf-8")
                artifact_path = out_file

            if not verify_enabled:
                break
            if callable(verifier):
                verdict = verifier(task, artifact_path, content_md, spec)
            else:
                verdict = routine_verifier.verify_deliverable(
                    task,
                    artifact_path,
                    content_md=content_md,
                    spec=spec,
                    render_visual=render_visual,
                )
            if verdict.get("approved"):
                break
            repair_feedback = list(verdict.get("blocking_issues") or ["独立验收未通过"])

        if verify_enabled and not verdict.get("approved"):
            issues = list(verdict.get("blocking_issues") or ["独立验收未通过"])
            err_msg = brain_index.sanitize_brain_text(
                f"独立验收经 {rounds_run} 轮自修仍未通过：" + "；".join(issues[:3])
            )[:260]
            tasks.finish(
                db,
                task["id"],
                "blocked",
                {
                    "completed": f"已生成草稿但未通过独立验收（{rounds_run} 轮）",
                    "verification": verdict,
                    "blocking_issues": issues,
                    "next": err_msg,
                },
                err_msg,
            )
            return {"status": "blocked", "task_id": task["id"], "error": err_msg, "verification": verdict}

        if outcome.get("deliverable_ref"):
            rel_ref = str(outcome["deliverable_ref"])
        elif outcome.get("artifact_path"):
            try:
                rel_ref = artifact_path.resolve().relative_to(root.resolve()).as_posix()
            except ValueError:
                rel_ref = artifact_path.name
        else:
            rel_ref = f"{cfg.get('deliverables_dir', 'deliverables/routine')}/{task['id']}.md"
        ver_evidence = (
            f"独立验收通过（第 {rounds_run} 轮）：{verdict.get('evidence_summary', '机械与复审通过')}"
            if verify_enabled
            else str(outcome.get("verification") or "已完成生成与基础校验")
        )
        card = render_delivery_card(
            task,
            summary=str(outcome.get("summary") or task["title"]),
            verification=ver_evidence,
            deliverable_ref=str(rel_ref),
            caveats=str(outcome.get("caveats") or "无"),
        )
        port = memory_funnel.record_portfolio_artifact(
            root,
            task["title"],
            domain=domain,
            artifact_ref=str(rel_ref),
            summary_lines=[str(outcome.get("summary") or task["title"])],
        )
        res = {
            "completed": str(outcome.get("summary") or "日常任务已完成"),
            "delivery_card": card,
            "deliverable": str(rel_ref),
            "portfolio_note": port["stem"],
            "capability": str(spec.get("capability") or "linux-text"),
            "verification": {
                "verdict": verdict.get("verdict", "APPROVE"),
                "rounds": rounds_run,
                "evidence_summary": verdict.get("evidence_summary", ""),
                "suggestions": verdict.get("suggestions", []),
            },
            "next": "查看成品；如有修改偏好可直接回复，将进入夜间记忆漏斗。",
        }
        if step_report is not None:
            res["step_graph"] = {
                "completed": step_report["completed"],
                "skipped_cached": step_report["skipped_cached"],
                "checkpoint_path": step_report["checkpoint_path"],
            }
        tasks.finish(db, task["id"], "done", res)
        return {"status": "done", "task_id": task["id"], "delivery_card": card, "result": res}
    except Exception as exc:
        err_msg = brain_index.sanitize_brain_text(f"{type(exc).__name__}: {exc}")[:260]
        tasks.finish(db, task["id"], "blocked", {"completed": "日常任务执行失败", "next": err_msg}, err_msg)
        return {"status": "blocked", "task_id": task["id"], "error": err_msg}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Non-coding routine task worker with capability routing.")
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--capability", action="append", default=None, help="Override node capabilities (repeatable)")
    ap.add_argument("--force", action="store_true", help="Run even when routine.enabled is false")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)

    target_root = Path(args.root).expanduser().resolve()
    lock_path = target_root / "tasks" / "locks" / "routine.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    old_tasks_root = tasks.ROOT
    tasks.ROOT = target_root / "tasks"
    try:
        with lock_path.open("a+b") as lock:
            try:
                hub_config.acquire_lock(lock, blocking=False)
            except BlockingIOError:
                print("[routine_worker] busy")
                return 0
            try:
                with closing(tasks.connect()) as db:
                    res = run_routine_once(db, target_root, node_capabilities=args.capability, force=args.force)
            finally:
                hub_config.release_lock(lock)
    finally:
        tasks.ROOT = old_tasks_root
    if args.as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"[routine_worker] status={res['status']} task={res.get('task_id') or '-'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
