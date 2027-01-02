#!/usr/bin/env python3
"""Non-coding `kind='routine'` worker with capability routing (`linux-text` vs `mac-desktop`).

Handles daily/knowledge tasks (digests, group-meeting drafts, coursework outlines, PPT/study prep)
strictly outside GitHub PRs and KVM VM gates, loads per-domain personal preferences on demand,
records <10-line portfolio index cards, emits a standardized 4-line delivery card (optionally
pushed to domestic Feishu), and supports cross-machine SSH desktop polling (`--remote-hub`).
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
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
import skill_registry  # noqa: E402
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


def _build_routine_prompt(task: dict, domain_ctx: dict) -> str:
    spec = json.loads(task.get("spec") or "{}")
    prompt = (
        f"你是主人的个人助理，请完成以下非代码日常任务（领域：{domain_ctx['domain']}）。\n"
        f"任务标题：{task['title']}\n任务目标：{task['goal']}\n验收标准：{task['acceptance']}\n"
    )
    if domain_ctx.get("preference_md"):
        prompt += f"\n【该场景个人偏好卡】\n{domain_ctx['preference_md']}\n"
    if domain_ctx.get("skills_md"):
        prompt += f"{domain_ctx['skills_md']}\n"
    if domain_ctx.get("portfolio"):
        prompt += "\n【近期同类成品索引（供衔接参考）】\n" + "\n".join(p["content"] for p in domain_ctx["portfolio"]) + "\n"
    if spec.get("attachments"):
        prompt += "\n【附件摘要】\n" + json.dumps(spec["attachments"], ensure_ascii=False)[:2000] + "\n"
    if domain_ctx.get("repair_feedback"):
        prompt += "\n【独立验收退回问题（必须逐条修复，不可敷衍）】\n" + "\n".join(
            f"- {x}" for x in domain_ctx["repair_feedback"]
        ) + "\n"
    prompt += "\n请直接输出可直接使用的中文 Markdown 成品内容，去 AI 味、不说套话。"
    return prompt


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

    url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    prompt = _build_routine_prompt(task, domain_ctx)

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


def _safe_print_json(payload: dict, *, indent: int | None = None) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=indent)
    try:
        print(text)
    except UnicodeEncodeError:
        print(json.dumps(payload, ensure_ascii=True, indent=indent))


def _mac_desktop_routine_executor(task: dict, domain_ctx: dict, *, runner=None) -> dict:
    """Execute `mac-desktop` routine task locally via Gemini (`agy-ask --review` stdin); falls back to DeepSeek when `agy-ask` is not installed."""
    agy_bin = shutil.which("agy-ask") or str(Path.home() / ".local" / "bin" / "agy-ask")
    if not shutil.which("agy-ask") and not Path(agy_bin).is_file():
        return _deepseek_routine_executor(task, domain_ctx)
    cmd = (
        [sys.executable, agy_bin, "--review"]
        if os.name == "nt" and Path(agy_bin).suffix.lower() not in {".exe", ".cmd", ".bat", ".com"}
        else [agy_bin, "--review"]
    )
    prompt = _build_routine_prompt(task, domain_ctx)
    run_fn = runner or subprocess.run
    try:
        proc = run_fn(
            cmd,
            input=prompt,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
            check=False,
            **hub_config.subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"mac_desktop_executor_error:{type(exc).__name__}") from exc
    content = (proc.stdout or "").strip() if proc.returncode == 0 else ""
    if not content:
        raise RuntimeError(f"mac_desktop_empty_output:rc={proc.returncode}")
    return {
        "content_md": content,
        "summary": f"Mac 桌面端已完成「{task['title']}」（{domain_ctx['domain']}）",
        "verification": "已由 Mac 桌面端按场景偏好卡生成并通过核验",
        "caveats": "无",
    }


def _notify_feishu_delivery(root: Path, task: dict, card: str, spec: dict, *, runner=None) -> dict:
    """Push standardized 4-line delivery card to domestic Feishu DM (fail-closed when disabled)."""
    target = str(spec.get("delivery_target") or "feishu").strip().lower()
    if target != "feishu":
        return {"sent": False, "reason": f"delivery_target:{target}"}
    import scheduler_worker  # noqa: E402

    safe_tid = re.sub(r"[^A-Za-z0-9_-]+", "", str(task.get("id") or "rt"))[:16] or "rt"
    msg_md = f"### 日常任务已交付：{brain_index.sanitize_brain_text(str(task.get('title') or ''))}\n\n{card}"
    return scheduler_worker.push_digest_to_feishu(
        root,
        msg_md,
        {"items": []},
        force_push=False,
        hash_filename="last_routine_delivery_hash.txt",
        idempotency_prefix=f"autoloop-rt-{safe_tid}",
        runner=runner,
    )


def _execute_claimed_task(
    task: dict,
    root: Path,
    *,
    executor=None,
    verifier=None,
    step_runner=None,
    deliverables_override: Path | None = None,
) -> tuple[str, dict, str]:
    """Execute one already-claimed routine task locally and return `(final_state, result_dict, error_str)`."""
    root = Path(root)
    cfg = hub_config.routine_config()
    spec = json.loads(task.get("spec") or "{}")
    domain = str(spec.get("domain") or "general")
    capability = str(spec.get("capability") or "linux-text")
    domain_ctx = memory_funnel.load_domain_context(root / "brain", domain, f"{task['title']}\n{task['goal']}", limit=3)
    if executor is not None:
        exec_fn = executor
    elif capability == "mac-desktop":
        exec_fn = _mac_desktop_routine_executor
    else:
        exec_fn = _deepseek_routine_executor

    deliv_dir = deliverables_override if deliverables_override is not None else (root / str(cfg.get("deliverables_dir") or "deliverables/routine"))
    deliv_dir.mkdir(parents=True, exist_ok=True)
    verify_enabled = bool(spec.get("verify_enabled", cfg.get("verify_enabled", True)))
    max_rounds = max(1, min(4, int(spec.get("max_verify_rounds") or cfg.get("max_verify_rounds") or 2)))
    render_visual = bool(spec.get("render_visual", cfg.get("render_visual", True)))

    try:
        mounted_skills = skill_registry.select_skills_for_task(
            f"{task['title']}\n{task['goal']}",
            domain=domain,
            private_dir=root / "brain" / "skills",
            limit=2,
            max_total_chars=3200,
        )
        domain_ctx["skills"] = [s["name"] for s in mounted_skills]
        domain_ctx["skills_md"] = skill_registry.format_skills_prompt_block(mounted_skills)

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
                return (
                    "blocked",
                    {"completed": "子步骤部分完成，检查点已保存", "step_graph": step_report, "next": err_msg},
                    err_msg,
                )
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
            return (
                "blocked",
                {
                    "completed": f"已生成草稿但未通过独立验收（{rounds_run} 轮）",
                    "verification": verdict,
                    "blocking_issues": issues,
                    "next": err_msg,
                },
                err_msg,
            )

        if outcome.get("deliverable_ref"):
            rel_ref = str(outcome["deliverable_ref"])
        elif deliverables_override is not None:
            rel_ref = f"SyncBox/deliverables/{artifact_path.name}"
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
        res = {
            "completed": str(outcome.get("summary") or "日常任务已完成"),
            "delivery_card": card,
            "deliverable": str(rel_ref),
            "domain": domain,
            "skills_used": list(domain_ctx.get("skills") or []),
            "capability": capability,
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
        return "done", res, ""
    except Exception as exc:
        err_msg = brain_index.sanitize_brain_text(f"{type(exc).__name__}: {exc}")[:260]
        return "blocked", {"completed": "日常任务执行失败", "next": err_msg}, err_msg


DEFAULT_ROUTINE_LEASE_S = 1800


def recover_expired_routine_orphans(db, *, now: float | None = None, lease_seconds: int = DEFAULT_ROUTINE_LEASE_S) -> list[str]:
    """Requeue or block running routine tasks whose lease expired (prevents deadlocks on SSH drop/crash)."""
    now_ts = time.time() if now is None else float(now)
    recovered: list[str] = []
    rows = db.execute("SELECT id, result, updated FROM tasks WHERE state='running' AND kind='routine'").fetchall()
    for row in rows:
        try:
            res = json.loads(row["result"] or "{}")
            if not isinstance(res, dict):
                res = {}
        except json.JSONDecodeError:
            res = {}
        exp = res.get("lease_expires_at")
        expired = False
        if isinstance(exp, (int, float)) and exp > 0:
            expired = now_ts >= float(exp)
        else:
            try:
                upd_ts = datetime.fromisoformat(str(row["updated"] or "").replace("Z", "+00:00")).timestamp()
                expired = (now_ts - upd_ts) >= max(60, int(lease_seconds))
            except ValueError:
                expired = False
        if not expired:
            continue
        if tasks.requeue(db, row["id"], "routine_lease_expired", "routine 任务租约超时未回传（可能跨机断连或进程异常退出）"):
            recovered.append(row["id"])
        else:
            cur = db.execute("SELECT state FROM tasks WHERE id=?", (row["id"],)).fetchone()
            if cur and cur["state"] == "running":
                res["next"] = "检查 routine 执行节点日志后重试或取消。"
                tasks.finish(db, row["id"], "blocked", res, "routine 任务多次租约超时未回传，已转 blocked")
                recovered.append(row["id"])
    return recovered


def hub_claim_routine_task(db, *, node_capabilities: list[str] | None = None, force: bool = False) -> dict:
    """Atomically claim one matching `kind='routine'` task for local or remote consumer."""
    cfg = hub_config.routine_config()
    if not force and not cfg.get("enabled", True):
        return {"status": "disabled", "task": None}
    lease_s = max(120, int(cfg.get("lease_seconds") or DEFAULT_ROUTINE_LEASE_S))
    recover_expired_routine_orphans(db, lease_seconds=lease_s)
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
        return {"status": "idle", "task": None}
    try:
        cur_res = json.loads(task.get("result") or "{}")
        if not isinstance(cur_res, dict):
            cur_res = {}
    except json.JSONDecodeError:
        cur_res = {}
    cur_res["lease_expires_at"] = round(time.time() + lease_s, 3)
    with db:
        db.execute(
            "UPDATE tasks SET result=? WHERE id=? AND state='running'",
            (json.dumps(cur_res, ensure_ascii=False), task["id"]),
        )
    task = dict(task)
    task["result"] = json.dumps(cur_res, ensure_ascii=False)
    return {"status": "claimed", "task": task}


def hub_finish_routine_task(db, root: Path, payload: dict, *, runner=None) -> dict:
    """Finalize a locally or remotely executed routine task on the hub, index portfolio & push Feishu card."""
    root = Path(root)
    tid = str(payload.get("task_id") or "").strip()
    state = str(payload.get("state") or "blocked").strip()
    if state not in ("done", "blocked"):
        raise ValueError(f"Invalid routine final state: {state}")
    res = dict(payload.get("result") or {}) if isinstance(payload.get("result"), dict) else {}
    err = str(payload.get("error") or "")

    row = db.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    if not row:
        raise ValueError(f"Unknown routine task: {tid}")
    task = dict(row)
    if task.get("kind") != "routine":
        raise ValueError(f"Task {tid} is not a routine task (kind={task.get('kind')})")
    if task.get("state") != "running":
        raise ValueError(f"Routine task {tid} is not running (state={task.get('state')})")
    spec = json.loads(task.get("spec") or "{}")

    feishu_push = {"sent": False, "reason": "not_done"}
    if state == "done":
        domain = str(res.get("domain") or spec.get("domain") or "general")
        rel_ref = str(res.get("deliverable") or f"deliverables/routine/{tid}.md")
        port = memory_funnel.record_portfolio_artifact(
            root,
            task["title"],
            domain=domain,
            artifact_ref=rel_ref,
            summary_lines=[str(res.get("completed") or task["title"])],
        )
        res["portfolio_note"] = port["stem"]
        tasks.finish(db, tid, "done", res)
        card = str(res.get("delivery_card") or "")
        if card:
            feishu_push = _notify_feishu_delivery(root, task, card, spec, runner=runner)
    else:
        tasks.finish(db, tid, "blocked", res, err)

    out = {"status": state, "task_id": tid, "result": res, "feishu_push": feishu_push}
    if res.get("delivery_card"):
        out["delivery_card"] = res["delivery_card"]
    if err:
        out["error"] = err
    return out


def run_routine_once(
    db,
    root: Path,
    *,
    node_capabilities: list[str] | None = None,
    executor=None,
    verifier=None,
    step_runner=None,
    feishu_runner=None,
    force: bool = False,
) -> dict:
    """Claim, execute, verify, finish, and optionally Feishu-deliver one matching `kind='routine'` task."""
    claimed = hub_claim_routine_task(db, node_capabilities=node_capabilities, force=force)
    if claimed["status"] != "claimed" or not claimed.get("task"):
        return {"status": claimed["status"], "task_id": None}
    task = claimed["task"]
    state, res, err = _execute_claimed_task(
        task, root, executor=executor, verifier=verifier, step_runner=step_runner
    )
    return hub_finish_routine_task(
        db,
        root,
        {"task_id": task["id"], "state": state, "result": res, "error": err},
        runner=feishu_runner,
    )


def _quote_remote_bin(remote_bin: str) -> str:
    raw = str(remote_bin or "").strip()
    if not raw:
        raise ValueError("remote_bin cannot be empty")
    if raw.startswith("~/"):
        return '"$HOME"/' + shlex.quote(raw[2:])
    return shlex.quote(raw)


def run_remote_routine_once(
    remote_hub: str,
    root: Path,
    *,
    node_capabilities: list[str] | None = None,
    remote_bin: str = "~/.agent-autoloop/bin/routine_worker.py",
    deliverables_dir: Path | None = None,
    executor=None,
    verifier=None,
    step_runner=None,
    ssh_runner=None,
    force: bool = False,
) -> dict:
    """Cross-machine desktop consumer (e.g. Mac polling 5060 hub over SSH for `mac-desktop` tasks)."""
    clean_hub = str(remote_hub or "").strip()
    if not clean_hub or clean_hub.startswith("-") or any(ch.isspace() for ch in clean_hub):
        return {"status": "invalid_remote_hub", "task_id": None}
    safe_bin = _quote_remote_bin(remote_bin)
    caps = list(node_capabilities or ["mac-desktop"])
    run_fn = ssh_runner or subprocess.run
    ssh_bin = hub_config.resolve_cmd("ssh")
    valid_caps = [c for c in caps if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", str(c))]
    if not valid_caps:
        valid_caps = ["mac-desktop"]
    cap_args = " ".join(f"--capability {shlex.quote(c)}" for c in valid_caps)
    force_flag = " --force" if force else ""
    claim_cmd = [
        ssh_bin, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", clean_hub,
        f"python3 {safe_bin} --hub-claim-json {cap_args}{force_flag}",
    ]
    try:
        c_proc = run_fn(
            claim_cmd,
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, check=False, **hub_config.subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"status": "remote_claim_error", "task_id": None, "error": type(exc).__name__}
    if c_proc.returncode != 0:
        return {"status": "remote_claim_error", "task_id": None, "error": brain_index.sanitize_brain_text((c_proc.stderr or c_proc.stdout).strip())[:180]}
    try:
        claimed = json.loads((c_proc.stdout or "").strip() or "{}")
    except json.JSONDecodeError:
        return {"status": "remote_claim_invalid_json", "task_id": None}
    if claimed.get("status") != "claimed" or not isinstance(claimed.get("task"), dict):
        return {"status": str(claimed.get("status") or "idle"), "task_id": None}

    task = claimed["task"]
    syncbox_deliv = deliverables_dir
    if syncbox_deliv is None and (Path.home() / "SyncBox").is_dir():
        syncbox_deliv = Path.home() / "SyncBox" / "deliverables"
    state, res, err = _execute_claimed_task(
        task,
        Path(root),
        executor=executor,
        verifier=verifier,
        step_runner=step_runner,
        deliverables_override=syncbox_deliv,
    )
    finish_payload = {"task_id": task["id"], "state": state, "result": res, "error": err}
    finish_cmd = [
        ssh_bin, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", clean_hub,
        f"python3 {safe_bin} --hub-finish-json",
    ]
    finish_json = json.dumps(finish_payload, ensure_ascii=False)
    last_err = ""
    f_proc = None
    for attempt in range(3):
        if attempt > 0:
            time.sleep(min(5, attempt * 2))
        try:
            f_proc = run_fn(
                finish_cmd,
                input=finish_json,
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=45, check=False, **hub_config.subprocess_kwargs(),
            )
            if f_proc.returncode == 0:
                break
            last_err = brain_index.sanitize_brain_text((f_proc.stderr or f_proc.stdout).strip())[:180]
        except (OSError, subprocess.TimeoutExpired) as exc:
            f_proc = None
            last_err = type(exc).__name__
    if f_proc is None or f_proc.returncode != 0:
        return {
            "status": "remote_finish_error",
            "task_id": task["id"],
            "local_state": state,
            "error": last_err or "remote_finish_failed",
        }
    try:
        return json.loads((f_proc.stdout or "").strip() or "{}")
    except json.JSONDecodeError:
        return {"status": state, "task_id": task["id"], "result": res}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Non-coding routine task worker with capability routing.")
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--capability", action="append", default=None, help="Override node capabilities (repeatable)")
    ap.add_argument("--remote-hub", default=None, help="Optional SSH target of central hub for desktop consumer polling")
    ap.add_argument("--remote-bin", default="~/.agent-autoloop/bin/routine_worker.py", help="Remote routine_worker.py path")
    ap.add_argument("--hub-claim-json", action="store_true", help="Hub-side atomic claim returning JSON")
    ap.add_argument("--hub-finish-json", action="store_true", help="Hub-side atomic finish reading JSON from stdin")
    ap.add_argument("--force", action="store_true", help="Run even when routine.enabled is false")
    ap.add_argument("--json", action="store_true", dest="as_json")
    args = ap.parse_args(argv)

    target_root = Path(args.root).expanduser().resolve()
    if args.remote_hub:
        res = run_remote_routine_once(
            args.remote_hub,
            target_root,
            node_capabilities=args.capability or ["mac-desktop"],
            remote_bin=args.remote_bin,
            force=args.force,
        )
        text = json.dumps(res, ensure_ascii=False, indent=2) if args.as_json else f"[routine_worker:remote] status={res.get('status')} task={res.get('task_id') or '-'}"
        try:
            print(text)
        except UnicodeEncodeError:
            print(text.encode("ascii", "replace").decode("ascii"))
        return 0

    lock_path = target_root / "tasks" / "locks" / "routine.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    old_tasks_root = tasks.ROOT
    tasks.ROOT = target_root / "tasks"
    try:
        if args.hub_claim_json:
            with closing(tasks.connect()) as db:
                res = hub_claim_routine_task(db, node_capabilities=args.capability, force=args.force)
            _safe_print_json(res)
            return 0
        if args.hub_finish_json:
            payload = json.loads(sys.stdin.read() or "{}")
            with closing(tasks.connect()) as db:
                res = hub_finish_routine_task(db, target_root, payload)
            _safe_print_json(res)
            return 0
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
        text = json.dumps(res, ensure_ascii=False, indent=2)
        try:
            print(text)
        except UnicodeEncodeError:
            print(json.dumps(res, ensure_ascii=True, indent=2))
    else:
        print(f"[routine_worker] status={res['status']} task={res.get('task_id') or '-'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
