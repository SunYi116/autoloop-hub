#!/usr/bin/env python3
"""Codex process-group timeout guard, error classifier, and automatic circuit-breaker failover.

Eliminates two production bottlenecks:
  1. Orphaned Codex/MCP child processes holding pipes open past subprocess timeout
     (fixed via POSIX process-group isolation + SIGTERM -> SIGKILL teardown).
  2. Review/delivery stalls when Codex hits proxy timeout, `out of credits`, OAuth token
     refresh errors, or missing provider `env_key` (fixed via fast-fail preflight,
     `ai_router.record_outcome` circuit-breaker tripping, and automatic failover to
     healthy heterogeneous review slots such as unlimited DeepSeek or Gemini).
"""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Callable

_SELF_DIR = Path(__file__).resolve().parent
for _cand in (_SELF_DIR, _SELF_DIR.parent / "memory"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

import hub_config  # noqa: E402

QUOTA_OR_CREDITS_RE = re.compile(
    r"rate limit|usage limit|limit reached|hit your limit|out of credits|add credits|"
    r"insufficient_quota|quota exceeded|\b429\b",
    re.I,
)
AUTH_OR_ENV_RE = re.compile(
    r"failed to refresh token|access token could not be refreshed|please log out and sign in|"
    r"missing environment variable|unauthorized|invalid_api_key|\b401\b|\b403\b",
    re.I,
)
NETWORK_RE = re.compile(
    r"timed out|connection refused|connection reset|dns|name or service not known|"
    r"temporary failure in name resolution|proxyerror|failed to connect|eof occurred",
    re.I,
)


def classify_codex_failure(
    stderr: str,
    stdout: str = "",
    *,
    timed_out: bool = False,
    returncode: int = 0,
) -> dict:
    """Classify a Codex failure into actionable circuit-breaker & failover metadata."""
    if timed_out:
        return {
            "category": "timeout",
            "is_quota": False,
            "retryable_failover": True,
            "summary": "Codex 进程超时挂起，已强制清理进程组并触发切槽",
        }
    blob = f"{stderr or ''}\n{stdout or ''}"
    if QUOTA_OR_CREDITS_RE.search(blob):
        return {
            "category": "quota_or_credits",
            "is_quota": True,
            "retryable_failover": True,
            "summary": "Codex 额度/余额不足或触发限流（out of credits / 429），已触发熔断切槽",
        }
    if AUTH_OR_ENV_RE.search(blob):
        return {
            "category": "auth",
            "is_quota": False,
            "retryable_failover": True,
            "summary": "Codex 鉴权失败或缺少 provider env_key，已跳过并切换备用审查槽位",
        }
    if NETWORK_RE.search(blob):
        return {
            "category": "network",
            "is_quota": False,
            "retryable_failover": True,
            "summary": "Codex 网络/代理连接异常，已切换备用审查槽位",
        }
    if returncode != 0:
        return {
            "category": "runtime",
            "is_quota": False,
            "retryable_failover": True,
            "summary": f"Codex 异常退出（rc={returncode}）",
        }
    return {"category": "ok", "is_quota": False, "retryable_failover": False, "summary": "ok"}


def check_codex_provider_env(env: dict[str, str] | None = None) -> tuple[bool, str]:
    """Fast-fail preflight: verify custom codex_provider `env_key` exists before spawning Codex."""
    prov = hub_config.get_codex_provider()
    if not prov:
        return True, ""
    env_key = str(prov.get("env_key") or "").strip()
    if not env_key:
        return True, ""
    check_env = os.environ if env is None else env
    if not str(check_env.get(env_key) or "").strip():
        return False, f"Missing environment variable: `{env_key}` for codex_provider `{prov.get('name', 'custom')}`"
    return True, ""


def kill_process_group(proc: subprocess.Popen, *, grace_seconds: float = 2.0) -> None:
    """Terminate a process AND all descendants in its process group (even if group leader exited early)."""
    pgid = proc.pid
    if hasattr(os, "killpg"):
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            try:
                proc.wait(timeout=3)
            except (subprocess.TimeoutExpired, OSError):
                pass
            return
        except (PermissionError, OSError):
            pass

        deadline = time.time() + max(0.2, grace_seconds)
        while time.time() < deadline:
            proc.poll()
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                break
            except (PermissionError, OSError):
                break
            time.sleep(0.1)
        else:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        try:
            proc.wait(timeout=3)
        except (subprocess.TimeoutExpired, OSError):
            pass
        return

    # Windows fallback: kill entire process tree via taskkill, then reap
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pgid)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=3)
    except (subprocess.TimeoutExpired, OSError):
        pass


def run_subprocess_safe(
    cmd: list[str],
    *,
    input_text: str | None = None,
    cwd: str | Path | None = None,
    env: dict[str, str] | None = None,
    stdout_path: Path | None = None,
    stderr_path: Path | None = None,
    timeout: float = 180,
) -> dict:
    """Run a command inside its own process group with guaranteed teardown and leak-free FD cleanup."""
    popen_kw: dict = {
        "cwd": str(cwd) if cwd is not None else None,
        "env": env,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "stdin": subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
    }
    if os.name != "nt":
        popen_kw["start_new_session"] = True

    out_fh = None
    err_fh = None
    proc: subprocess.Popen | None = None
    t0 = time.time()
    try:
        if stdout_path is not None:
            out_fh = Path(stdout_path).open("w", encoding="utf-8")
        if stderr_path is not None:
            err_fh = Path(stderr_path).open("w", encoding="utf-8")
        popen_kw["stdout"] = out_fh if out_fh is not None else subprocess.PIPE
        popen_kw["stderr"] = err_fh if err_fh is not None else subprocess.PIPE

        proc = subprocess.Popen([str(x) for x in cmd], **popen_kw)
        stdout_s, stderr_s = proc.communicate(input=input_text, timeout=timeout)
        elapsed = round(time.time() - t0, 3)
        return {
            "returncode": proc.returncode,
            "timed_out": False,
            "elapsed": elapsed,
            "stdout": stdout_s or "",
            "stderr": stderr_s or "",
        }
    except subprocess.TimeoutExpired:
        if proc is not None:
            kill_process_group(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        elapsed = round(time.time() - t0, 3)
        return {
            "returncode": -1,
            "timed_out": True,
            "elapsed": elapsed,
            "stdout": "",
            "stderr": f"timeout after {timeout}s (process group terminated)",
        }
    finally:
        if out_fh is not None:
            out_fh.close()
        if err_fh is not None:
            err_fh.close()


def record_router_outcome(
    slot_id: str,
    ok: bool,
    *,
    reason: str = "",
    is_quota: bool = False,
) -> bool:
    """Best-effort circuit-breaker hook into `ai_router.record_outcome`."""
    try:
        import ai_router  # noqa: E402

        if not ai_router.POLICY_PATH.is_file():
            return False
        ai_router.record_outcome(slot_id, ok, reason=reason[:160], is_quota=is_quota)
        return True
    except Exception:
        return False


def select_review_chain(
    *,
    author_provider: str | None = None,
    default_chain: list[str] | None = None,
) -> list[str]:
    """Return ordered review slot IDs honoring `ai_router` health/cooldown state."""
    fallback = list(default_chain or ["linux:codex", "linux:dsh"])
    try:
        import ai_router  # noqa: E402

        if not ai_router.POLICY_PATH.is_file():
            return fallback
        sel = ai_router.select_slot("review", author_provider=author_provider)
        primary = sel.get("selected")
        skipped_ids = {str(item.get("slot") or "") for item in (sel.get("skipped") or []) if isinstance(item, dict)}
        policy = ai_router._load_policy()
        raw_chain = list((policy.get("routes") or {}).get("review") or [])
        if primary:
            healthy_tail = [s for s in raw_chain if s != primary and s not in skipped_ids]
            skipped_tail = [s for s in raw_chain if s != primary and s in skipped_ids]
            return [primary] + healthy_tail + skipped_tail
        return raw_chain or fallback
    except Exception:
        return fallback


def _parse_review_json(raw: str) -> dict | None:
    s = str(raw or "").strip()
    if s.startswith("```"):
        s = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", s)
        s = re.sub(r"\s*```$", "", s)
    try:
        data = json.loads(s)
    except ValueError:
        m = re.search(r"\{.*\}", s, re.S)
        if not m:
            return None
        try:
            data = json.loads(m.group(0))
        except ValueError:
            return None
    if not isinstance(data, dict):
        return None
    findings = data.get("findings")
    suggestions = data.get("suggestions")
    if not isinstance(findings, list) or not all(isinstance(x, str) for x in findings):
        return None
    if suggestions is None:
        suggestions = []
    if not isinstance(suggestions, list) or not all(isinstance(x, str) for x in suggestions):
        return None
    return {
        "findings": [x.strip() for x in findings if x.strip()],
        "suggestions": [x.strip() for x in suggestions if x.strip()],
    }


def run_deepseek_review_fallback(
    prompt: str,
    *,
    cfg: dict | None = None,
    timeout: int = 90,
) -> dict | None:
    """Independent OpenAI-compatible JSON code reviewer fallback (e.g. unlimited USTC DeepSeek)."""
    ds = dict(cfg) if isinstance(cfg, dict) else (hub_config.scheduler_config().get("deepseek") or {})
    base_url = (os.environ.get("DEEPSEEK_BASE_URL") or str(ds.get("base_url") or "")).strip().rstrip("/")
    env_key = str(ds.get("env_key") or "DEEPSEEK_API_KEY").strip() or "DEEPSEEK_API_KEY"
    api_key = (os.environ.get(env_key) or "").strip()
    model = (os.environ.get("DEEPSEEK_MODEL") or str(ds.get("model") or "deepseek-chat")).strip()
    if not base_url or not api_key or not base_url.lower().startswith(("https://", "http://")):
        return None
    url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    body = json.dumps({
        "model": model,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "messages": [
            {
                "role": "system",
                "content": (
                    "You are a strict independent code reviewer. Return ONLY a JSON object with exact keys "
                    "`findings` (list of release-blocking defect strings citing file:line and trigger) and "
                    "`suggestions` (list of non-blocking suggestion strings)."
                ),
            },
            {"role": "user", "content": prompt[:28000]},
        ],
    }, ensure_ascii=False).encode("utf-8")
    try:
        req = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=max(10, min(180, int(timeout)))) as resp:
            data = json.loads(resp.read(1048576).decode("utf-8", errors="replace"))
        choices = data.get("choices") if isinstance(data, dict) else None
        first = choices[0] if isinstance(choices, list) and choices else None
        msg = first.get("message") if isinstance(first, dict) else None
        content = str(msg.get("content") or "") if isinstance(msg, dict) else ""
        return _parse_review_json(content)
    except (urllib.error.URLError, http.client.HTTPException, OSError, json.JSONDecodeError, ValueError):
        return None


def review_with_failover(
    primary_fn: Callable[[], tuple[dict | None, dict]],
    *,
    primary_slot: str = "linux:codex",
    fallback_reviewers: list[tuple[str, Callable[[], dict | None]]] | None = None,
    record_fn: Callable[..., bool] | None = None,
) -> dict:
    """Run primary reviewer; on timeout/quota/auth/network failure, trip breaker and fail over cleanly.

    `primary_fn()` returns `(parsed_verdict_or_None, failure_meta_dict)`.
    Each item in `fallback_reviewers` is `(slot_id, callable_returning_parsed_verdict_or_None)`.
    """
    recorder = record_fn if callable(record_fn) else record_router_outcome
    try:
        parsed, meta = primary_fn()
    except Exception as exc:
        parsed = None
        meta = classify_codex_failure(f"{type(exc).__name__}: {exc}", returncode=1)
    if parsed is not None:
        recorder(primary_slot, True, reason="review_ok", is_quota=False)
        return {"ok": True, "slot": primary_slot, "failover": False, "verdict": parsed, "primary_failure": None}

    fail_info = dict(meta or {"category": "runtime", "is_quota": False, "summary": "primary_failed"})
    recorder(
        primary_slot,
        False,
        reason=str(fail_info.get("summary") or fail_info.get("category") or "review_failed"),
        is_quota=bool(fail_info.get("is_quota")),
    )

    tried: list[str] = [primary_slot]
    for fb_slot, fb_fn in (fallback_reviewers or []):
        tried.append(fb_slot)
        try:
            fb_parsed = fb_fn()
        except Exception as exc:
            recorder(fb_slot, False, reason=f"{type(exc).__name__}: {exc}"[:120], is_quota=False)
            continue
        if fb_parsed is not None:
            recorder(fb_slot, True, reason="failover_review_ok", is_quota=False)
            return {
                "ok": True,
                "slot": fb_slot,
                "failover": True,
                "verdict": fb_parsed,
                "primary_failure": fail_info,
                "tried": tried,
            }
        recorder(fb_slot, False, reason="empty_or_invalid_review", is_quota=False)

    return {
        "ok": False,
        "slot": None,
        "failover": True,
        "verdict": None,
        "primary_failure": fail_info,
        "tried": tried,
    }
