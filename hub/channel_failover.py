#!/usr/bin/env python3
"""Universal Half-Open Circuit Breaker & Auto-Recovery Router for Multi-Node AI Channels.

Solves silent outage & silent recovery across machines (e.g., 5060 local Gemini <-> Mac Gemini):
  - `healthy`: try primary slot first.
  - `open` (tripped on auth/eligibility/quota/timeout): skip primary during cooldown and fail over
    immediately to secondary slot (zero wasted latency).
  - `half_open` (once cooldown expires): send 1 live probe to primary; on success, automatically
    restore primary to `healthy` with zero manual intervention; on failure, extend cooldown and
    seamlessly serve the request via secondary slot in the same call.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

_SELF_DIR = Path(__file__).resolve().parent
for _cand in (_SELF_DIR, _SELF_DIR.parent / "memory"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

import brain_index  # noqa: E402
import hub_config  # noqa: E402

AUTH_OR_ELIGIBILITY_RE = re.compile(
    r"(?:eligib|not\s+eligible|verify\s+your\s+account|401|unauthoriz|not\s+logged|login|invalid\s+model|token_revoked)",
    re.I,
)
QUOTA_RE = re.compile(r"(?:429|quota|rate\s*limit|resource[._ ]exhausted)", re.I)

AUTH_COOLDOWN_S = 1800      # 30 min: automatically re-probes when owner logs back in silently
QUOTA_COOLDOWN_S = 1800     # 30 min
TRANSIENT_COOLDOWN_S = 300  # 5 min


def classify_cooldown_seconds(error_text: str) -> int:
    msg = str(error_text or "")
    if AUTH_OR_ELIGIBILITY_RE.search(msg):
        return AUTH_COOLDOWN_S
    if QUOTA_RE.search(msg):
        return QUOTA_COOLDOWN_S
    return TRANSIENT_COOLDOWN_S


def _load_health(state_path: Path) -> dict:
    if state_path.is_file():
        try:
            data = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("channels", {})
                return data
        except (OSError, json.JSONDecodeError):
            pass
    return {"channels": {}}


def _save_health(state_path: Path, state: dict) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_name(f"{state_path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(state_path)


def mark_slot_healthy(
    channel: str,
    slot_id: str,
    *,
    state_path: Path | None = None,
    now: float | None = None,
) -> dict:
    """Explicitly mark a slot healthy (used by cron_doctor probes when primary recovers)."""
    now_ts = time.time() if now is None else float(now)
    spath = state_path if state_path is not None else (hub_config.ROOT / "state" / "channel_health.json")
    state = _load_health(spath)
    ch = state.setdefault("channels", {}).setdefault(channel, {})
    prev = ch.get(slot_id) or {}
    was_open = prev.get("status") in ("open", "half_open")
    ch[slot_id] = {
        "status": "healthy",
        "failures": 0,
        "last_error": "",
        "cooldown_until": 0.0,
        "probed_at": now_ts,
        "recovered_at": now_ts if was_open else prev.get("recovered_at"),
    }
    _save_health(spath, state)
    return {"recovered": was_open, "slot": slot_id, "status": "healthy"}


def mark_slot_failed(
    channel: str,
    slot_id: str,
    error_text: str,
    *,
    state_path: Path | None = None,
    now: float | None = None,
) -> dict:
    """Record a failure and trip the slot into cooldown."""
    now_ts = time.time() if now is None else float(now)
    spath = state_path if state_path is not None else (hub_config.ROOT / "state" / "channel_health.json")
    state = _load_health(spath)
    ch = state.setdefault("channels", {}).setdefault(channel, {})
    prev = ch.get(slot_id) or {}
    cd = classify_cooldown_seconds(error_text)
    rec = {
        "status": "open",
        "failures": int(prev.get("failures") or 0) + 1,
        "last_error": brain_index.sanitize_brain_text(str(error_text or ""))[:200],
        "tripped_at": now_ts,
        "cooldown_until": now_ts + cd,
        "probed_at": now_ts,
        "recovered_at": prev.get("recovered_at"),
    }
    ch[slot_id] = rec
    _save_health(spath, state)
    return rec


def run_with_failover(
    channel: str,
    slots: list[tuple[str, object]],
    *,
    state_path: Path | None = None,
    now: float | None = None,
) -> dict:
    """Execute ordered `(slot_id, fn)` callables with automatic half-open probe & silent recovery.

    Each `fn()` returns `(ok: bool, output: str, error: str)`.
    """
    now_ts = time.time() if now is None else float(now)
    spath = state_path if state_path is not None else (hub_config.ROOT / "state" / "channel_health.json")
    state = _load_health(spath)
    ch = state.setdefault("channels", {}).setdefault(channel, {})

    skipped_open: list[tuple[str, object, float]] = []
    attempted: list[dict] = []

    def _try_slot(slot_id: str, fn, was_half_open: bool) -> dict | None:
        try:
            ok, out, err = fn()
        except Exception as exc:
            ok, out, err = False, "", f"{type(exc).__name__}: {exc}"
        # Reload latest on-disk state before saving so concurrent probes (e.g. cron_doctor recovering
        # another slot while this call was in-flight) are never overwritten by a stale snapshot.
        done_ts = time.time() if now is None else float(now)
        fresh = _load_health(spath)
        fresh_ch = fresh.setdefault("channels", {}).setdefault(channel, {})
        prev = fresh_ch.get(slot_id) or ch.get(slot_id) or {}
        if ok and str(out or "").strip():
            recovered = bool(was_half_open or prev.get("status") in ("open", "half_open"))
            rec = {
                "status": "healthy",
                "failures": 0,
                "last_error": "",
                "cooldown_until": 0.0,
                "probed_at": done_ts,
                "recovered_at": done_ts if recovered else prev.get("recovered_at"),
            }
            fresh_ch[slot_id] = rec
            ch[slot_id] = rec
            _save_health(spath, fresh)
            return {
                "ok": True,
                "slot": slot_id,
                "output": str(out).strip(),
                "recovered": recovered,
                "attempted": attempted + [{"slot": slot_id, "ok": True, "half_open": was_half_open}],
            }
        clean_err = brain_index.sanitize_brain_text(str(err or "empty_output"))[:200]
        cd = classify_cooldown_seconds(clean_err)
        rec = {
            "status": "open",
            "failures": int(prev.get("failures") or 0) + 1,
            "last_error": clean_err,
            "tripped_at": done_ts,
            "cooldown_until": done_ts + cd,
            "probed_at": done_ts,
            "recovered_at": prev.get("recovered_at"),
        }
        fresh_ch[slot_id] = rec
        ch[slot_id] = rec
        _save_health(spath, fresh)
        attempted.append({"slot": slot_id, "ok": False, "half_open": was_half_open, "error": clean_err})
        return None

    for slot_id, fn in slots:
        rec = ch.get(slot_id) or {}
        status = str(rec.get("status") or "healthy")
        cd_until = float(rec.get("cooldown_until") or 0.0)
        if status == "open" and now_ts < cd_until:
            skipped_open.append((slot_id, fn, cd_until))
            continue
        was_half_open = status == "open" and now_ts >= cd_until
        res = _try_slot(slot_id, fn, was_half_open)
        if res is not None:
            return res

    # Last resort: if every slot was in cooldown, try the secondary/earliest-expiring slot once.
    if not attempted and skipped_open:
        skipped_open.sort(key=lambda x: x[2])
        slot_id, fn, _ = skipped_open[0]
        res = _try_slot(slot_id, fn, True)
        if res is not None:
            return res

    return {"ok": False, "slot": "", "output": "", "recovered": False, "attempted": attempted}


def _run_local_agy(prompt: str, *, timeout: int = 120, runner=None) -> tuple[bool, str, str]:
    bin_path = shutil.which("agy-ask") or str(Path.home() / ".local" / "bin" / "agy-ask")
    if not Path(bin_path).exists() and not shutil.which("agy-ask"):
        return False, "", "agy_ask_not_installed"
    cmd = (
        [sys.executable, bin_path, "--review", "--timeout", str(max(30, min(600, int(timeout))))]
        if os.name == "nt" and Path(bin_path).suffix.lower() not in {".exe", ".cmd", ".bat", ".com"}
        else [bin_path, "--review", "--timeout", str(max(30, min(600, int(timeout))))]
    )
    run_fn = runner or subprocess.run
    try:
        proc = run_fn(
            cmd,
            input=prompt,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(35, int(timeout) + 15),
            check=False,
            **hub_config.subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, "", type(exc).__name__
    out = (proc.stdout or "").strip()
    if proc.returncode == 0 and out:
        return True, out, ""
    err = f"{proc.stderr or ''}\n{out}".strip()
    return False, "", err[:240] or f"rc={proc.returncode}"


def _run_mac_hub_gemini(prompt: str, *, root: Path | None = None, timeout: int = 120) -> tuple[bool, str, str]:
    """Failover slot on Linux hub: dispatch raw Gemini call to `mac-main` via `gemini_bridge.ask_via_mac`."""
    rdir = Path(root) if root is not None else hub_config.ROOT
    if not (rdir / "config.json").is_file() or not (rdir / "rules.json").is_file():
        return False, "", "mac_hub_bridge_unavailable"
    try:
        import gemini_bridge  # noqa: E402
        return gemini_bridge.ask_via_mac(prompt, timeout=timeout, root=rdir)
    except Exception as exc:
        return False, "", f"mac_bridge_error:{type(exc).__name__}"


def invoke_gemini_with_failover(
    prompt: str,
    *,
    root: Path | None = None,
    timeout: int = 120,
    local_runner=None,
    mac_runner=None,
    now: float | None = None,
) -> dict:
    """Invoke Gemini with automatic primary (local agy-ask) <-> secondary (Mac mac-main) failover & half-open recovery."""
    rdir = Path(root) if root is not None else hub_config.ROOT
    spath = rdir / "state" / "channel_health.json"

    def _slot_local():
        if callable(local_runner):
            return local_runner(prompt)
        return _run_local_agy(prompt, timeout=timeout)

    def _slot_mac():
        if callable(mac_runner):
            return mac_runner(prompt)
        return _run_mac_hub_gemini(prompt, root=rdir, timeout=timeout)

    slots: list[tuple[str, object]] = [("local-agy", _slot_local)]
    if mac_runner is not None or ((rdir / "config.json").is_file() and (rdir / "rules.json").is_file()):
        slots.append(("mac-main-agy", _slot_mac))

    return run_with_failover("gemini", slots, state_path=spath, now=now)
