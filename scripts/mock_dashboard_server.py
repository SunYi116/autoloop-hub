#!/usr/bin/env python3
"""Isolated local mock server for Bombadil exploratory fuzzing of dashboard/monitor.html.

Serves static files from `dashboard/` with in-memory synthetic topology state.
Zero network, zero SSH, zero GitHub, zero access to live ~/.agent-autoloop data.
"""
from __future__ import annotations

import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
import time

REPO_ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_DIR = REPO_ROOT / "dashboard"
PORT = 18432
CSRF_TOKEN = "mock-bombadil-csrf-token"

LOCK = threading.Lock()


def initial_state() -> dict:
    now = int(time.time())
    return {
        "now": now,
        "coverage": now - 86400 * 5,
        "model_options": ["gpt-6.3-astra", "gpt-6.2-sol", "agy-neon", "claude-opus-5-5"],
        "effort_options": ["low", "medium", "high", "xhigh"],
        "forced_routes": {},
        "role_profiles": {
            "plan": {"model": "agy-neon", "effort": "high"},
            "develop": {"model": "gpt-6.3-astra", "effort": "medium"},
            "review": {"model": "gpt-6.3-astra", "effort": "high"},
            "arbiter": {"model": "agy-neon", "effort": "high"},
        },
        "routes": {
            "plan": {"selected": "mac:gemini", "is_failover": False, "forced": False},
            "develop": {"selected": "linux:codex", "is_failover": False, "forced": False},
            "review": {"selected": "win:claude", "is_failover": False, "forced": False},
            "arbiter": {"selected": "mac:gemini", "is_failover": False, "forced": False},
        },
        "machines": [
            {
                "id": "linux-hub",
                "label": "Linux Hub (Mock)",
                "role_badge": "主控节点",
                "accent": "blue",
                "online": True,
                "slots": [
                    {
                        "id": "linux:codex",
                        "label": "Codex Main",
                        "account_pool": "pool-a",
                        "account_label": "Pool A",
                        "status": "healthy",
                        "maintenance": False,
                        "reason": "正常可用",
                        "quota_pct": 42,
                        "quota_resets": now + 3600,
                        "cooldown_until": None,
                        "usage": {
                            "today": {"rounds": 12, "tokens": 185000, "cost": 0},
                            "week": {"rounds": 84, "tokens": 1420000, "cost": 0},
                        },
                    },
                    {
                        "id": "linux:gemini",
                        "label": "Gemini Arbiter",
                        "account_pool": "pool-g",
                        "account_label": "Pool G",
                        "status": "cooldown",
                        "maintenance": False,
                        "reason": "限额冷却中",
                        "quota_pct": 92,
                        "quota_resets": now + 1800,
                        "cooldown_until": now + 900,
                        "usage": {
                            "today": {"rounds": 6, "tokens": 94000, "cost": 0},
                            "week": {"rounds": 31, "tokens": 510000, "cost": 0},
                        },
                    },
                ],
            },
            {
                "id": "mac-main",
                "label": "Mac Node (Mock)",
                "role_badge": "军师节点",
                "accent": "purple",
                "online": True,
                "slots": [
                    {
                        "id": "mac:gemini",
                        "label": "Gemini Strategist",
                        "account_pool": "pool-g",
                        "account_label": "Pool G",
                        "status": "healthy",
                        "maintenance": False,
                        "reason": "正常可用",
                        "quota_pct": 28,
                        "quota_resets": now + 7200,
                        "cooldown_until": None,
                        "usage": {
                            "today": {"rounds": 9, "tokens": 128000, "cost": 0},
                            "week": {"rounds": 44, "tokens": 620000, "cost": 0},
                        },
                    }
                ],
            },
            {
                "id": "windows-main",
                "label": "Windows Node (Mock)",
                "role_badge": "大管家节点",
                "accent": "emerald",
                "online": True,
                "slots": [
                    {
                        "id": "win:claude",
                        "label": "Claude Coordinator",
                        "account_pool": "pool-c",
                        "account_label": "Pool C",
                        "status": "healthy",
                        "maintenance": False,
                        "reason": "正常可用",
                        "quota_pct": 35,
                        "quota_resets": now + 5400,
                        "cooldown_until": None,
                        "usage": {
                            "today": {"rounds": 15, "tokens": 240000, "cost": 0},
                            "week": {"rounds": 95, "tokens": 1820000, "cost": 0},
                        },
                    }
                ],
            },
        ],
        "projects": [
            {
                "id": "org/repo-alpha",
                "label": "repo-alpha",
                "stage_idx": 1,
                "stage_label": "代码开发",
                "active_slot": "linux:codex",
                "is_failover": False,
                "failover_reason": "",
                "counts": {"running": 1, "blocked": 1, "review": 1, "ready": 2, "done": 5},
                "active_task": {
                    "id": "alpha-task-01",
                    "title": "Add mock telemetry regression tests",
                    "state": "running",
                    "attempts": 1,
                    "diagnosis": "",
                    "pr": "",
                },
            },
            {
                "id": "org/repo-beta",
                "label": "repo-beta",
                "stage_idx": 3,
                "stage_label": "独立异构审查",
                "active_slot": "win:claude",
                "is_failover": True,
                "failover_reason": "主槽冷却自动切流",
                "counts": {"running": 0, "blocked": 1, "review": 1, "ready": 1, "done": 3},
                "active_task": {
                    "id": "beta-task-02",
                    "title": "Harden scheduler backpressure guard",
                    "state": "blocked",
                    "attempts": 2,
                    "diagnosis": "等待人工确认高危路径改动",
                    "pr": "",
                },
            },
        ],
        "tasks": [
            {
                "id": "alpha-task-01",
                "repo": "org/repo-alpha",
                "title": "Add mock telemetry regression tests",
                "state": "running",
                "block_kind": "",
                "logged_models": ["gpt-6.3-astra"],
                "diagnosis": "",
                "pr": "",
            },
            {
                "id": "beta-task-02",
                "repo": "org/repo-beta",
                "title": "Harden scheduler backpressure guard",
                "state": "blocked",
                "block_kind": "owner_decision",
                "logged_models": ["claude-opus-5-5"],
                "diagnosis": "需要确认是否放宽并发上限",
                "pr": "",
            },
            {
                "id": "alpha-task-03",
                "repo": "org/repo-alpha",
                "title": "Retry transient review timeout",
                "state": "blocked",
                "block_kind": "ai_blocked",
                "logged_models": ["agy-neon"],
                "diagnosis": "自动退避等待中",
                "pr": "",
            },
            {
                "id": "alpha-task-04",
                "repo": "org/repo-alpha",
                "title": "Sync verification feature maps",
                "state": "done",
                "block_kind": "",
                "logged_models": ["gpt-6.3-astra"],
                "diagnosis": "",
                "pr": "",
            },
        ],
        "events": [
            {"at": now - 180, "kind": "failover", "message": "linux:gemini 冷却中，自动切流至 mac:gemini"},
        ],
    }


STATE = initial_state()


def recompute_routes(state: dict) -> None:
    slots = [s for m in state["machines"] for s in m["slots"]]
    healthy = [s["id"] for s in slots if s["status"] == "healthy" and not s["maintenance"]]
    fallback = healthy[0] if healthy else ""
    defaults = {
        "plan": "mac:gemini",
        "develop": "linux:codex",
        "review": "win:claude",
        "arbiter": "mac:gemini",
    }
    for role, default_slot in defaults.items():
        forced = state["forced_routes"].get(role)
        if forced:
            state["routes"][role] = {"selected": forced, "is_failover": False, "forced": True}
        elif default_slot in healthy:
            state["routes"][role] = {"selected": default_slot, "is_failover": False, "forced": False}
        else:
            state["routes"][role] = {"selected": fallback or "无可用", "is_failover": bool(fallback), "forced": False}
    state["now"] = int(time.time())


def apply_mutation(body: dict) -> dict:
    action = body.get("action")
    now = int(time.time())
    if action == "toggle_maintenance":
        slot_id = body.get("slot_id")
        enabled = bool(body.get("enabled"))
        for m in STATE["machines"]:
            for s in m["slots"]:
                if s["id"] == slot_id:
                    s["maintenance"] = enabled
                    s["status"] = "maintenance" if enabled else ("cooldown" if s.get("cooldown_until") else "healthy")
                    s["reason"] = "手动维护置灰" if enabled else "正常可用"
                    STATE["events"].insert(0, {"at": now, "kind": "maintenance", "message": f"{slot_id} {'维护置灰' if enabled else '恢复上线'}"})
    elif action == "clear_cooldown":
        slot_id = body.get("slot_id")
        for m in STATE["machines"]:
            for s in m["slots"]:
                if s["id"] == slot_id:
                    s["cooldown_until"] = None
                    if not s["maintenance"]:
                        s["status"] = "healthy"
                        s["reason"] = "冷却已清除"
                    STATE["events"].insert(0, {"at": now, "kind": "recovery", "message": f"{slot_id} 已清冷却"})
    elif action == "force_route":
        role = body.get("role")
        slot_id = body.get("slot_id")
        if role in STATE["routes"]:
            if slot_id:
                STATE["forced_routes"][role] = slot_id
            else:
                STATE["forced_routes"].pop(role, None)
            STATE["events"].insert(0, {"at": now, "kind": "route", "message": f"角色 {role} 路由 -> {slot_id or '自动'}"})
    elif action == "set_profile":
        role = body.get("role")
        if role in STATE["role_profiles"]:
            STATE["role_profiles"][role] = {
                "model": str(body.get("model") or STATE["role_profiles"][role]["model"]),
                "effort": str(body.get("effort") or STATE["role_profiles"][role]["effort"]),
            }
    STATE["events"] = STATE["events"][:20]
    recompute_routes(STATE)
    return copy.deepcopy(STATE)


class MockHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _send_bytes(self, code: int, content_type: str, data: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, code: int, obj: dict) -> None:
        self._send_bytes(code, "application/json; charset=utf-8", json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        if path in ("/", "/tasks", "/cards"):
            self.send_response(302)
            self.send_header("Location", "/monitor")
            self.end_headers()
            return
        if path == "/monitor":
            return self._send_bytes(200, "text/html; charset=utf-8", (DASHBOARD_DIR / "monitor.html").read_bytes())
        if path == "/styles.css":
            return self._send_bytes(200, "text/css; charset=utf-8", (DASHBOARD_DIR / "styles.css").read_bytes())
        if path == "/monitor.css":
            return self._send_bytes(200, "text/css; charset=utf-8", (DASHBOARD_DIR / "monitor.css").read_bytes())
        if path == "/monitor.js":
            return self._send_bytes(200, "application/javascript; charset=utf-8", (DASHBOARD_DIR / "monitor.js").read_bytes())
        if path == "/api/session":
            return self._send_json(200, {"csrf": CSRF_TOKEN})
        if path == "/api/topology":
            with LOCK:
                recompute_routes(STATE)
                return self._send_json(200, copy.deepcopy(STATE))
        return self._send_json(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/topology":
            import urllib.parse
            origin = (self.headers.get("Origin") or "").strip()
            if origin:
                parsed_orig = urllib.parse.urlparse(origin)
                if parsed_orig.scheme != "http" or parsed_orig.hostname not in ("127.0.0.1", "localhost"):
                    return self._send_json(403, {"error": "invalid origin"})
            if self.headers.get("X-CSRF-Token") != CSRF_TOKEN:
                return self._send_json(403, {"error": "invalid csrf"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return self._send_json(400, {"error": "invalid content-length"})
            if length < 0 or length > 65536:
                return self._send_json(413, {"error": "payload too large"})
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
                if not isinstance(body, dict):
                    raise ValueError("body must be a JSON object")
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                return self._send_json(400, {"error": "bad json"})
            with LOCK:
                return self._send_json(200, apply_mutation(body))
        return self._send_json(404, {"error": "not found"})


def main(argv: list[str] | None = None) -> int:
    global DASHBOARD_DIR, PORT
    args = sys.argv[1:] if argv is None else argv
    if len(args) >= 1 and args[0]:
        DASHBOARD_DIR = Path(args[0]).resolve()
    if len(args) >= 2 and args[1]:
        PORT = int(args[1])
    server = ThreadingHTTPServer(("127.0.0.1", PORT), MockHandler)
    print(f"MOCK_DASHBOARD_READY http://127.0.0.1:{PORT}/monitor", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
