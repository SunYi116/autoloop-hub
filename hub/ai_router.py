#!/usr/bin/env python3
"""Three-machine AI capability registry, failover router, and topology projection."""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        SHANGHAI = ZoneInfo("Asia/Shanghai")
    except ZoneInfoNotFoundError:
        SHANGHAI = timezone(timedelta(hours=8))
except Exception:
    SHANGHAI = timezone(timedelta(hours=8))

HOME = Path(os.environ.get("AUTOLOOP_HUB_HOME") or os.environ.get("AUTOLOOP_HOME") or (Path.home() / ".agent-autoloop"))
POLICY_PATH = HOME / "routing_policy.json"
STATE_PATH = HOME / "router_state.json"
STATE_LOCK = HOME / "router_state.lock"
_LOCK = threading.Lock()

_SELF_DIR = Path(__file__).resolve().parent
for _cand in (_SELF_DIR, HOME / "bin"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))
import hub_config  # noqa: E402
import monitor_data  # noqa: E402
import quotas  # noqa: E402



OWNER_DECISION_KEYWORDS = (
    "owner", "ask-owner", "拍板", "先问", "审批", "批准", "人工", "合入",
    "merge", "3090", "gpu", "停服", "删数据", "花钱", "budget", "agents.md",
    "规则冲突", "配额", "额度", "quota", "权限", "密钥",
)


def _classify_task_block(task: dict) -> str:
    """Split blocked tasks into owner_decision vs ai_blocked so AI-actionable noise does not alert the owner."""
    if task.get("state") != "blocked":
        return ""
    blob = " ".join(str(task.get(k) or "") for k in ("diagnosis", "finding", "next_step", "title")).lower()
    if any(kw in blob for kw in OWNER_DECISION_KEYWORDS):
        return "owner_decision"
    return "ai_blocked"


def _local_hub_machine_ids(policy: dict | None = None) -> set[str]:
    """Identify local hub machine ID(s) dynamically from routing policy or env (no hardcoded private names)."""
    explicit = (os.environ.get("AUTOLOOP_MACHINE_ID") or "").strip()
    if explicit:
        return {explicit}
    pol = policy or {}
    machines = pol.get("machines") if isinstance(pol.get("machines"), list) else []
    hub_ids = {str(m.get("id")) for m in machines if isinstance(m, dict) and (m.get("is_hub") or m.get("local"))}
    if hub_ids:
        return hub_ids
    for m in machines:
        if isinstance(m, dict) and str(m.get("id") or "").startswith("linux"):
            return {str(m["id"])}
    return {str(machines[0]["id"])} if machines and isinstance(machines[0], dict) and machines[0].get("id") else set()


def _local_hub_worker_names(policy: dict | None = None) -> set[str]:
    pol = policy or {}
    hub_ids = _local_hub_machine_ids(pol)
    names: set[str] = set()
    for m in pol.get("machines") or []:
        if isinstance(m, dict) and str(m.get("id") or "") in hub_ids and m.get("worker"):
            names.add(str(m["worker"]))
    return names


def _sync_codex_model_effort(model: str, effort: str) -> None:
    """Sync live Linux Codex config.toml and rules.json when develop model/effort is updated from dashboard."""
    codex_cfg = Path.home() / ".codex" / "config.toml"
    if codex_cfg.exists() and model.startswith("gpt-"):
        try:
            txt = codex_cfg.read_text(encoding="utf-8")
            import re as _re
            txt = _re.sub(r'^model\s*=\s*"[^"]+"', f'model = "{model}"', txt, count=1, flags=_re.MULTILINE)
            txt = _re.sub(r'^model_reasoning_effort\s*=\s*"[^"]+"', f'model_reasoning_effort = "{effort}"', txt, count=1, flags=_re.MULTILINE)
            tmp_cfg = codex_cfg.with_name(f"{codex_cfg.name}.{os.getpid()}.{time.time_ns()}.tmp")
            tmp_cfg.write_text(txt, encoding="utf-8")
            os.replace(tmp_cfg, codex_cfg)
        except OSError:
            pass
    rules_path = HOME / "rules.json"
    if rules_path.exists() and model.startswith("gpt-"):
        try:
            try:
                pol = _load_policy()
            except (OSError, ValueError):
                pol = {}
            hub_workers = _local_hub_worker_names(pol)
            with hub_config.file_lock(HOME / "rules.lock", blocking=True):
                rules = json.loads(rules_path.read_text(encoding="utf-8"))
                for ag in rules.get("agents", {}).values():
                    if ag.get("use") == "codex" and (not hub_workers or ag.get("worker") in hub_workers):
                        ag["model"] = model
                        ag["effort"] = effort
                tmp = rules_path.with_name(f"{rules_path.name}.{os.getpid()}.{time.time_ns()}.tmp")
                tmp.write_text(json.dumps(rules, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                os.replace(tmp, rules_path)
        except (OSError, ValueError):
            pass

def _load_policy() -> dict:
    return json.loads(POLICY_PATH.read_text(encoding="utf-8"))


def _load_state() -> dict:
    if not STATE_PATH.exists():
        return {"slots": {}, "pools": {}, "forced_routes": {}, "role_profiles": {}, "events": []}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            data.setdefault("slots", {})
            data.setdefault("pools", {})
            data.setdefault("forced_routes", {})
            data.setdefault("role_profiles", {})
            data.setdefault("events", [])
            return data
    except (OSError, ValueError):
        pass
    return {"slots": {}, "pools": {}, "forced_routes": {}, "role_profiles": {}, "events": []}


def _save_state(state: dict) -> None:
    state["updated_at"] = time.time()
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_name(f"{STATE_PATH.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, STATE_PATH)


def _append_event(state: dict, kind: str, message: str, **extra) -> None:
    events = state.setdefault("events", [])
    events.insert(0, {"at": time.time(), "kind": kind, "message": message, **extra})
    del events[40:]


def _worker_online_map() -> dict[str, dict]:
    """Read worker online status from hub.db without blocking the hub daemon."""
    path = (HOME / "hub.db").as_uri() + "?mode=ro"
    out: dict[str, dict] = {}
    try:
        with closing(sqlite3.connect(path, uri=True, timeout=2)) as db:
            db.row_factory = sqlite3.Row
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "workers" in tables:
                for row in db.execute("SELECT * FROM workers"):
                    d = dict(row)
                    wid = d.get("id") or d.get("name") or d.get("worker")
                    if wid:
                        out[str(wid)] = d
            rules = json.loads((HOME / "rules.json").read_text(encoding="utf-8")).get("agents", {})
            cutoff = datetime.fromtimestamp(time.time() - 3600, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
            for row in db.execute(
                "SELECT agent, MAX(finished_at) AS last_at, COUNT(*) AS recent_runs FROM runs WHERE finished_at >= ? GROUP BY agent",
                (cutoff,),
            ):
                w = rules.get(row["agent"], {}).get("worker")
                if w:
                    cur = out.setdefault(w, {})
                    cur["recent_runs"] = cur.get("recent_runs", 0) + int(row["recent_runs"] or 0)
                    if not cur.get("last_at") or str(row["last_at"]) > str(cur["last_at"]):
                        cur["last_at"] = row["last_at"]
    except (OSError, sqlite3.Error, ValueError):
        pass
    return out


def _agent_usage_by_period(now: float) -> tuple[dict, dict, list]:
    local = datetime.fromtimestamp(now, SHANGHAI)
    today = local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    try:
        periods, live = monitor_data.hub_usage(now, today)
    except (OSError, ValueError, KeyError, sqlite3.Error):
        periods, live = {"today": [], "week": []}, []
    by_today = {r["agent"]: r for r in (periods or {}).get("today", [])}
    by_week = {r["agent"]: r for r in (periods or {}).get("week", [])}
    return by_today, by_week, live or []


def _compute_slot_status(slot: dict, policy: dict, state: dict, worker_info: dict, codex_q: dict | None, school_q: dict | None, now: float) -> dict:
    sid = slot["id"]
    s_state = state.get("slots", {}).get(sid, {})
    p_state = state.get("pools", {}).get(slot.get("account_pool", ""), {})

    maintenance = bool(s_state.get("maintenance", False))
    slot_cd = float(s_state.get("cooldown_until") or 0)
    pool_cd = float(p_state.get("cooldown_until") or 0)
    cooldown_until = max(slot_cd, pool_cd)
    fail_count = int(s_state.get("fail_count") or 0)

    quota_pct = None
    quota_resets = None
    quota_detail = []
    if slot.get("quota_source") == "codex" and codex_q and codex_q.get("windows"):
        for w in codex_q["windows"]:
            u = float(w.get("used") or 0)
            quota_detail.append({
                "name": w.get("name"),
                "used": round(u, 1),
                "minutes": w.get("minutes"),
                "resets": w.get("resets"),
            })
            if quota_pct is None or u > quota_pct:
                quota_pct = u
                quota_resets = w.get("resets")
    elif slot.get("quota_source") == "school" and school_q:
        req = int(school_q.get("requests") or 0)
        lim = max(1, int(school_q.get("request_limit") or 20))
        quota_pct = round(min(100.0, req * 100.0 / lim), 1)
        quota_detail.append({"name": "60s 速率", "used": quota_pct, "requests": req, "limit": lim})

    machine_id = slot["machine"]
    if machine_id in _local_hub_machine_ids(policy):
        online = True
    else:
        w = worker_info.get(slot.get("worker", ""), {})
        if "online" in w:
            online = bool(w["online"])
        elif "state" in w:
            online = str(w["state"]).lower() in ("online", "connected", "idle", "busy", "active")
        else:
            online = True

    reason = ""
    if maintenance:
        status = "maintenance"
        reason = s_state.get("maintenance_note") or "手动维护置灰"
    elif not slot.get("enabled", True):
        status = "offline"
        reason = "已禁用"
    elif not online:
        status = "offline"
        reason = "节点离线"
    elif cooldown_until > now:
        status = "cooldown"
        reason = p_state.get("reason") if pool_cd >= slot_cd else s_state.get("reason", "冷却中")
    elif quota_pct is not None and quota_pct >= 99.5:
        status = "cooldown"
        reason = "配额已耗尽"
    elif (quota_pct is not None and quota_pct >= float(policy.get("proactive_shed_pct", 85))) or fail_count > 0:
        status = "degraded"
        reason = f"高水位 {quota_pct:.0f}%" if (quota_pct is not None and quota_pct >= float(policy.get("proactive_shed_pct", 85))) else f"近期失败 {fail_count} 次"
    else:
        status = "healthy"
        reason = "可用"

    return {
        "status": status,
        "reason": reason,
        "maintenance": maintenance,
        "cooldown_until": cooldown_until if cooldown_until > now else None,
        "quota_pct": round(quota_pct, 1) if quota_pct is not None else None,
        "quota_resets": quota_resets,
        "quota_detail": quota_detail,
        "fail_count": fail_count,
    }


def select_slot(
    role: str,
    *,
    author_provider: str | None = None,
    required_caps: list[str] | None = None,
    priority: str = "normal",
) -> dict:
    """Select the best available (machine, provider) slot with account-pool & heterogeneity awareness."""
    now = time.time()
    policy = _load_policy()
    state = _load_state()
    worker_info = _worker_online_map()
    codex_q = quotas.codex()
    school_q = None
    try:
        school_q = monitor_data.snapshot().get("school")
    except Exception:
        school_q = None
    machines = {m["id"]: m for m in policy.get("machines", [])}
    slots = {s["id"]: {**s, "worker": machines[s["machine"]]["worker"]} for s in policy.get("slots", [])}
    chain = list(policy.get("routes", {}).get(role, []))
    forced = state.get("forced_routes", {}).get(role)
    if forced and forced in slots:
        chain = [forced] + [x for x in chain if x != forced]

    req_caps = set(required_caps or [])
    primary = chain[0] if chain else None
    skipped = []
    degraded_fallback = None

    for sid in chain:
        slot = slots.get(sid)
        if not slot:
            continue
        m_caps = set(machines[slot["machine"]].get("capabilities", []))
        if req_caps and not req_caps.issubset(m_caps):
            skipped.append({"slot": sid, "reason": "缺少能力标签"})
            continue
        if role == "review" and author_provider and slot["provider"] == author_provider:
            skipped.append({"slot": sid, "reason": f"异构互斥（作者={author_provider}）"})
            continue
        st = _compute_slot_status(slot, policy, state, worker_info, codex_q, school_q, now)
        if st["status"] == "healthy":
            is_failover = bool(primary and sid != primary and not forced)
            return {
                "selected": sid,
                "machine": slot["machine"],
                "provider": slot["provider"],
                "account_pool": slot["account_pool"],
                "primary": primary,
                "is_failover": is_failover,
                "forced": bool(forced == sid),
                "failover_reason": skipped[0]["reason"] if (is_failover and skipped) else "",
                "skipped": skipped,
            }
        if st["status"] == "degraded":
            if priority == "low":
                skipped.append({"slot": sid, "reason": f"低优任务提前分流（{st['reason']}）"})
                if degraded_fallback is None:
                    degraded_fallback = (sid, slot, st)
                continue
            is_failover = bool(primary and sid != primary and not forced)
            return {
                "selected": sid,
                "machine": slot["machine"],
                "provider": slot["provider"],
                "account_pool": slot["account_pool"],
                "primary": primary,
                "is_failover": is_failover,
                "forced": bool(forced == sid),
                "failover_reason": skipped[0]["reason"] if (is_failover and skipped) else st["reason"],
                "skipped": skipped,
            }
        skipped.append({"slot": sid, "reason": st["reason"]})

    if degraded_fallback is not None:
        sid, slot, st = degraded_fallback
        return {
            "selected": sid,
            "machine": slot["machine"],
            "provider": slot["provider"],
            "account_pool": slot["account_pool"],
            "primary": primary,
            "is_failover": bool(primary and sid != primary),
            "forced": bool(forced == sid),
            "failover_reason": st["reason"],
            "skipped": skipped,
        }
    return {"selected": None, "primary": primary, "is_failover": True, "skipped": skipped, "error": "无可用槽位"}


def record_outcome(slot_id: str, ok: bool, *, reason: str = "", resets_at: float | None = None, is_quota: bool = False) -> dict:
    with _LOCK, hub_config.file_lock(STATE_PATH.with_suffix(".lock"), blocking=True):
        policy = _load_policy()
        state = _load_state()
        slots = {s["id"]: s for s in policy.get("slots", [])}
        if slot_id not in slots:
            raise ValueError(f"unknown slot: {slot_id}")
        slot = slots[slot_id]
        now = time.time()
        s_entry = state["slots"].setdefault(slot_id, {})
        if ok:
            s_entry["fail_count"] = 0
            s_entry["last_ok"] = now
            if s_entry.get("cooldown_until", 0) <= now:
                s_entry.pop("cooldown_until", None)
                s_entry.pop("reason", None)
        else:
            s_entry["fail_count"] = int(s_entry.get("fail_count") or 0) + 1
            s_entry["last_fail"] = now
            s_entry["reason"] = reason or ("额度耗尽" if is_quota else "执行失败")
            cd_sec = float(policy.get("hysteresis_cooldown_sec", 300))
            until = float(resets_at) if (resets_at and resets_at > now) else (now + cd_sec)
            if is_quota:
                pool = slot["account_pool"]
                state["pools"][pool] = {"cooldown_until": until, "reason": reason or "账号额度耗尽", "at": now}
                _append_event(state, "quota_cooldown", f"{slot_id} ({pool}) 触发限额，冷却至 {datetime.fromtimestamp(until, SHANGHAI).strftime('%H:%M')}", slot=slot_id, pool=pool)
            elif s_entry["fail_count"] >= int(policy.get("fail_threshold", 2)):
                s_entry["cooldown_until"] = until
                _append_event(state, "failover", f"{slot_id} 连续失败 {s_entry['fail_count']} 次（{s_entry['reason']}），触发自动熔断切换", slot=slot_id)
        _save_state(state)
        return state


def mutate_topology(body: dict) -> dict:
    action = body.get("action")
    with _LOCK, hub_config.file_lock(STATE_PATH.with_suffix(".lock"), blocking=True):
        policy = _load_policy()
        state = _load_state()
        slot_ids = {s["id"] for s in policy.get("slots", [])}
        if action == "toggle_maintenance":
            sid = body.get("slot_id")
            if sid not in slot_ids:
                raise ValueError("invalid slot_id")
            enabled = bool(body.get("enabled"))
            note = str(body.get("note") or ("手动置灰切流" if enabled else ""))[:80]
            entry = state["slots"].setdefault(sid, {})
            entry["maintenance"] = enabled
            entry["maintenance_note"] = note
            _append_event(state, "manual", f"{sid} {'已置入维护（自动绕开）' if enabled else '已恢复上线'}", slot=sid)
            _save_state(state)
        elif action == "clear_cooldown":
            sid = body.get("slot_id")
            if sid not in slot_ids:
                raise ValueError("invalid slot_id")
            slot = next(s for s in policy["slots"] if s["id"] == sid)
            state["slots"].setdefault(sid, {}).update(fail_count=0, cooldown_until=0, reason="")
            state["pools"].pop(slot["account_pool"], None)
            _append_event(state, "recover", f"{sid} 已手动清除冷却状态", slot=sid)
            _save_state(state)
        elif action == "force_route":
            role = body.get("role")
            sid = body.get("slot_id")
            if role not in policy.get("routes", {}):
                raise ValueError("invalid role")
            if sid is None or sid == "":
                state["forced_routes"].pop(role, None)
                _append_event(state, "route", f"{role} 路由已恢复自动策略", role=role)
            else:
                if sid not in slot_ids:
                    raise ValueError("invalid slot_id")
                state["forced_routes"][role] = sid
                _append_event(state, "route", f"{role} 路由已手动锁定为 {sid}", role=role, slot=sid)
            _save_state(state)
        elif action == "set_profile":
            role = body.get("role")
            if role not in policy.get("routes", {}):
                raise ValueError("invalid role")
            model = str(body.get("model") or "").strip()
            effort = str(body.get("effort") or "").strip()
            valid_efforts = set(policy.get("effort_options") or ["low", "medium", "high", "xhigh"])
            if effort and effort not in valid_efforts:
                raise ValueError("invalid effort")
            cur = dict(policy.get("role_profiles", {}).get(role, {}))
            cur.update(state.get("role_profiles", {}).get(role, {}))
            if model:
                cur["model"] = model
            if effort:
                cur["effort"] = effort
            state.setdefault("role_profiles", {})[role] = cur
            if role == "develop" and cur.get("model", "").startswith("gpt-"):
                _sync_codex_model_effort(cur["model"], cur.get("effort", "high"))
            _append_event(state, "route", f"{role} 已切换模型为 {cur.get('model')}（思考强度: {cur.get('effort')}）", role=role)
            _save_state(state)
        else:
            raise ValueError("unknown action")
    return topology_snapshot()


def _task_pipeline_stage(task: dict) -> tuple[int, str]:
    tstate = task.get("state", "")
    steps = task.get("steps") or []
    last_stage = str(steps[-1].get("stage", "")).lower() if steps else ""
    if tstate == "done":
        return 5, "已完成合入"
    if tstate == "review":
        return 3, "待验收 / 独立审查"
    if tstate == "blocked":
        if "review" in last_stage or "arbiter" in last_stage:
            return 4, "审查阻断 · 待仲裁/决策"
        return 1, "执行受阻 · 待处理"
    if tstate == "ready":
        return 0, "规划就绪 · 等待领取"
    if any(k in last_stage for k in ("arbiter", "gemini")):
        return 4, "跨模型仲裁中"
    if any(k in last_stage for k in ("review", "audit")):
        return 3, "独立异构审查中"
    if any(k in last_stage for k in ("check", "test", "ci", "verify")):
        return 2, "本地检查 & CI 验证"
    if any(k in last_stage for k in ("plan", "brief", "prepare")):
        return 0, "规划与准备中"
    return 1, "代码开发中"


def topology_snapshot() -> dict:
    """Unified payload powering the 3-machine topology + 3-model live pipeline UI."""
    now = time.time()
    policy = _load_policy()
    state = _load_state()
    obs = monitor_data.snapshot()
    worker_info = _worker_online_map()
    by_today, by_week, live_runs = _agent_usage_by_period(now)
    codex_q = obs.get("codex")
    school_q = obs.get("school")

    hub_ids = _local_hub_machine_ids(policy)
    machines_map = {m["id"]: dict(m, slots=[], online=(m["id"] in hub_ids)) for m in policy.get("machines", [])}
    active_agents = {r.get("agent") for r in live_runs}
    tel_today = obs.get("models", {}).get("today", [])
    tel_week = obs.get("models", {}).get("week", [])

    def _agg_agents(agent_names: list[str], table: dict) -> dict:
        rounds = sum(int(table.get(a, {}).get("rounds") or 0) for a in agent_names)
        inp = sum(int(table.get(a, {}).get("input") or 0) for a in agent_names)
        out = sum(int(table.get(a, {}).get("output") or 0) for a in agent_names)
        cost = sum(float(table.get(a, {}).get("cost") or 0) for a in agent_names)
        return {"rounds": rounds, "input": inp, "output": out, "tokens": inp + out, "cost": round(cost, 4)}

    def _agg_telemetry(provider: str, rows: list[dict]) -> dict:
        calls = inp = out = throttled = 0
        for r in rows:
            m = str(r.get("model") or "").lower()
            routes = str(r.get("routes") or "").lower()
            match = (
                (provider == "codex" and ("codex" in m or "gpt" in m or "o3" in m or "o4" in m))
                or (provider == "gemini" and "gemini" in m)
                or (provider == "claude" and ("claude" in m or "opus" in m or "sonnet" in m))
                or (provider == "deepseek" and ("deepseek" in m or "school" in routes))
            )
            if match:
                calls += int(r.get("calls") or 0)
                inp += int(r.get("input") or 0)
                out += int(r.get("output") or 0)
                throttled += int(r.get("throttled") or 0)
        return {"calls": calls, "input": inp, "output": out, "tokens": inp + out, "throttled": throttled}

    for raw_slot in policy.get("slots", []):
        m = machines_map[raw_slot["machine"]]
        slot_with_w = {**raw_slot, "worker": m["worker"]}
        st = _compute_slot_status(slot_with_w, policy, state, worker_info, codex_q, school_q, now)
        if st["status"] != "offline":
            m["online"] = True
        u_today = _agg_agents(raw_slot.get("agents", []), by_today)
        u_week = _agg_agents(raw_slot.get("agents", []), by_week)
        if raw_slot["id"] in ("linux:codex", "linux:gemini", "linux:dsh"):
            t_day = _agg_telemetry(raw_slot["provider"], tel_today)
            t_wk = _agg_telemetry(raw_slot["provider"], tel_week)
            if t_day["tokens"] > u_today["tokens"]:
                u_today["tokens"] = t_day["tokens"]
                u_today["input"] = t_day["input"]
                u_today["output"] = t_day["output"]
            if t_day["calls"] > u_today["rounds"]:
                u_today["rounds"] = t_day["calls"]
            if t_wk["tokens"] > u_week["tokens"]:
                u_week["tokens"] = t_wk["tokens"]
                u_week["input"] = t_wk["input"]
                u_week["output"] = t_wk["output"]
            if t_wk["calls"] > u_week["rounds"]:
                u_week["rounds"] = t_wk["calls"]

        m["slots"].append({
            **raw_slot,
            **st,
            "busy": any(a in active_agents for a in raw_slot.get("agents", [])),
            "usage": {"today": u_today, "week": u_week},
        })

    resolved_routes = {role: select_slot(role) for role in policy.get("routes", {})}

    all_tasks = obs.get("tasks", [])
    for _t in all_tasks:
        _t["block_kind"] = _classify_task_block(_t)
    projects = []
    for proj in policy.get("projects", []):
        repo_name = proj["repo"]
        p_tasks = [t for t in all_tasks if t.get("repo") == repo_name or t.get("id", "").startswith(proj["id"])]
        active = next((t for t in p_tasks if t.get("state") == "running"), None)
        if active is None:
            active = next((t for t in p_tasks if t.get("state") in ("blocked", "review", "ready")), None)
        if active is None and p_tasks:
            active = p_tasks[0]

        stage_idx, stage_label = _task_pipeline_stage(active) if active else (0, "空闲待命")
        stage_role_map = {0: "plan", 1: "develop", 2: "develop", 3: "review", 4: "arbiter", 5: "plan"}
        active_role = stage_role_map.get(stage_idx, "develop")
        route = resolved_routes.get(active_role, {})
        live_for_proj = [r for r in live_runs if proj["id"] in str(r.get("rule", "")) or proj["id"] in str(r.get("agent", ""))]
        if live_for_proj and (not active or active.get("state") != "running"):
            stage_idx = 3
            stage_label = f"自动交付审查：{live_for_proj[0].get('rule', '')}"
            active_role = "review"
            route = resolved_routes.get("review", {})

        projects.append({
            "id": proj["id"],
            "repo": repo_name,
            "label": proj["label"],
            "active_task": {
                "id": active["id"],
                "title": active["title"],
                "state": active["state"],
                "pr": active.get("pr"),
                "attempts": active.get("attempts"),
                "diagnosis": active.get("diagnosis"),
                "finding": active.get("finding"),
                "next_step": active.get("next_step"),
                "updated": active.get("updated"),
                "steps": active.get("steps", [])[-8:],
            } if active else None,
            "stage_idx": stage_idx,
            "stage_label": stage_label,
            "active_role": active_role,
            "active_slot": route.get("selected"),
            "primary_slot": route.get("primary"),
            "is_failover": bool(route.get("is_failover")),
            "failover_reason": route.get("failover_reason", ""),
            "counts": {
                "running": sum(1 for t in p_tasks if t.get("state") == "running"),
                "ready": sum(1 for t in p_tasks if t.get("state") == "ready"),
                "review": sum(1 for t in p_tasks if t.get("state") == "review"),
                "blocked": sum(1 for t in p_tasks if t.get("state") == "blocked"),
                "done": sum(1 for t in p_tasks if t.get("state") == "done"),
            },
        })

    return {
        "now": now,
        "machines": list(machines_map.values()),
        "routes": resolved_routes,
        "forced_routes": state.get("forced_routes", {}),
        "role_profiles": {
            r: {**policy.get("role_profiles", {}).get(r, {}), **state.get("role_profiles", {}).get(r, {})}
            for r in policy.get("routes", {})
        },
        "model_options": policy.get("model_options", ["gpt-6.3-astra", "gpt-6.2-sol", "agy-neon", "claude-opus-5-5"]),
        "effort_options": policy.get("effort_options", ["low", "medium", "high", "xhigh"]),
        "projects": projects,
        "events": state.get("events", [])[:20],
        "tasks": all_tasks,
        "live": live_runs,
        "school": school_q,
        "codex": codex_q,
        "coverage": obs.get("coverage"),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Three-machine AI router CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_sel = sub.add_parser("select")
    p_sel.add_argument("--role", required=True)
    p_sel.add_argument("--author", default=None)
    p_sel.add_argument("--caps", default="")
    p_sel.add_argument("--priority", default="normal", choices=["low", "normal", "high"])
    p_rec = sub.add_parser("record")
    p_rec.add_argument("--slot", required=True)
    p_rec.add_argument("--ok", action="store_true")
    p_rec.add_argument("--fail", action="store_true")
    p_rec.add_argument("--quota", action="store_true")
    p_rec.add_argument("--reason", default="")
    p_rec.add_argument("--resets-at", type=float, default=None)
    sub.add_parser("snapshot")
    args = ap.parse_args()
    if args.cmd == "select":
        caps = [c.strip() for c in args.caps.split(",") if c.strip()]
        print(json.dumps(select_slot(args.role, author_provider=args.author, required_caps=caps, priority=args.priority), ensure_ascii=False, indent=2))
    elif args.cmd == "record":
        ok = bool(args.ok and not args.fail)
        record_outcome(args.slot, ok, reason=args.reason, resets_at=args.resets_at, is_quota=args.quota)
        print("OK")
    elif args.cmd == "snapshot":
        snap = topology_snapshot()
        print(json.dumps({
            "machines": [(m["id"], [(s["id"], s["status"], s["quota_pct"]) for s in m["slots"]]) for m in snap["machines"]],
            "routes": {k: (v.get("selected"), v.get("is_failover")) for k, v in snap["routes"].items()},
            "projects": [(p["id"], p["stage_idx"], p["stage_label"], p["active_slot"]) for p in snap["projects"]],
        }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
