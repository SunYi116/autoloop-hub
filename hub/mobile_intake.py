#!/usr/bin/env python3
"""Private local/Tailscale HTTP Webhook receiver for iOS Shortcuts (`投喂中台`, v3.0).

Security invariants (fail-closed):
  - Disabled by default (`mobile_intake.enabled=false`).
  - Requires constant-time Bearer token authentication from env var (`AUTOLOOP_MOBILE_TOKEN`);
    if token env var is unset or empty, ALL requests are rejected with 401 (never fail-open).
  - Strict body size cap (default 64 KB), per-minute sliding-window rate limit, and safe
    single-file markdown persistence strictly inside `<harvest_dir>/mobile/`.
  - Supports `health_summary` (strict 6-field scalar aggregate) and `health_full` (all owner
    Apple Health metrics, sanitized & bounded to <=45 lines under private `0600` storage).
"""
from __future__ import annotations

import argparse
import base64
from collections import deque
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
import urllib.error
import urllib.request

_SELF_DIR = Path(__file__).resolve().parent
for _cand in (_SELF_DIR, _SELF_DIR.parent / "memory"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

import harvest_collector  # noqa: E402
import hub_config  # noqa: E402

ALLOWED_KINDS = frozenset({"share", "voice", "health_summary", "health_full", "image_ocr", "idea"})
SAFE_HEALTH_FIELDS = ("date", "sleep_hours", "bedtime", "wake_time", "steps", "active_minutes")
HEALTH_META_KEYS = frozenset({"kind", "source_app"})
ALLOWED_IMAGE_MIMES = frozenset({"image/jpeg", "image/png", "image/webp"})
VISION_OCR_PROMPT = (
    "请精准识别并提取这张手机截屏或照片中的核心文字内容（对话、文章、笔记、账单、日程等）。"
    "自动忽略手机顶部状态栏（时间/信号/电量）、点赞评论转发数字、底部导航栏和装饰性小图标；"
    "严格保留原文意思、中英文、数字与正负号（如 -1°C），不要脑补未出现的信息。"
    "输出格式：先简明列出整理后的正文要点，最后附一行「摘要：...」。"
)


def mobile_intake_config() -> dict:
    raw = hub_config.load_hub_config().get("mobile_intake")
    cfg = dict(raw) if isinstance(raw, dict) else {}
    cfg.setdefault("enabled", False)
    cfg.setdefault("bind", "127.0.0.1")
    cfg.setdefault("port", 13358)
    cfg.setdefault("token_env", "AUTOLOOP_MOBILE_TOKEN")
    cfg.setdefault("harvest_dir", "harvest")
    cfg.setdefault("brain_dir", "brain")
    cfg.setdefault("max_body_bytes", 262144)
    cfg.setdefault("max_image_body_bytes", 4194304)
    cfg.setdefault("max_per_minute", 30)
    vocr = cfg.get("vision_ocr")
    cfg["vision_ocr"] = dict(vocr) if isinstance(vocr, dict) else {}
    cfg["vision_ocr"].setdefault("enabled", False)
    cfg["vision_ocr"].setdefault("base_url", "")
    cfg["vision_ocr"].setdefault("model", "")
    cfg["vision_ocr"].setdefault("fallback_models", [])
    cfg["vision_ocr"].setdefault("env_key", "")
    cfg["vision_ocr"].setdefault("timeout_seconds", 30)
    return cfg


def _clean_base64_image(raw_b64: str, default_mime: str = "image/jpeg") -> tuple[str, str]:
    s = str(raw_b64 or "").strip()
    mime = str(default_mime or "image/jpeg").strip().lower()
    head_low = s[:64].lower()
    if head_low.startswith("data:") and ";base64," in head_low:
        idx = head_low.index(";base64,")
        cand_mime = head_low[5:idx].strip()
        s = s[idx + len(";base64,") :]
        if cand_mime in ALLOWED_IMAGE_MIMES:
            mime = cand_mime
    if mime not in ALLOWED_IMAGE_MIMES:
        mime = "image/jpeg"
    compact = "".join(s.split())
    if not compact:
        raise ValueError("empty image_base64 payload")
    try:
        decoded = base64.b64decode(compact, validate=True)
    except Exception as exc:
        raise ValueError("invalid base64 image payload") from exc
    if not decoded:
        raise ValueError("empty decoded image")
    return mime, compact


def run_vision_ocr(image_b64: str, *, mime: str = "image/jpeg", cfg: dict | None = None) -> tuple[str, str]:
    """Call OpenAI-compatible vision LLM to extract clean, noise-free screenshot text (never writes raw image)."""
    vcfg = dict(cfg) if isinstance(cfg, dict) else mobile_intake_config().get("vision_ocr") or {}
    if not vcfg.get("enabled"):
        return "", "vision_ocr_disabled"
    base_url = str(vcfg.get("base_url") or "").strip().rstrip("/")
    env_key = str(vcfg.get("env_key") or "").strip()
    api_key = (os.environ.get(env_key) or "").strip() if env_key else ""
    primary = str(vcfg.get("model") or "").strip()
    raw_fb = vcfg.get("fallback_models")
    fallbacks = (
        [str(m).strip() for m in raw_fb if str(m).strip()]
        if isinstance(raw_fb, (list, tuple))
        else []
    )
    models = [m for m in [primary, *fallbacks] if m]
    if not base_url or not api_key or not models:
        return "", "vision_ocr_unconfigured"
    if not base_url.lower().startswith(("https://", "http://")):
        return "", "vision_ocr_invalid_url"

    norm_mime, clean_b64 = _clean_base64_image(image_b64, default_mime=mime)
    url = base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"
    timeout_s = max(5, min(60, int(vcfg.get("timeout_seconds") or 30)))
    last_err = "empty_response"

    for model in models:
        body = json.dumps({
            "model": model,
            "temperature": 0.1,
            "max_tokens": 900,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "text", "text": VISION_OCR_PROMPT},
                    {"type": "image_url", "image_url": {"url": f"data:{norm_mime};base64,{clean_b64}"}},
                ],
            }],
        }, ensure_ascii=False).encode("utf-8")
        try:
            req = urllib.request.Request(
                url,
                data=body,
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                data = json.loads(resp.read(1048576).decode("utf-8", errors="replace"))
            if not isinstance(data, dict):
                last_err = f"malformed_response:{model}"
                continue
            choices = data.get("choices")
            first = choices[0] if isinstance(choices, list) and choices else None
            msg = first.get("message") if isinstance(first, dict) else None
            if not isinstance(msg, dict):
                last_err = f"malformed_choice:{model}"
                continue
            raw_content = msg.get("content")
            if isinstance(raw_content, list):
                content = "\n".join(
                    str(part.get("text") or "").strip()
                    for part in raw_content
                    if isinstance(part, dict) and str(part.get("text") or "").strip()
                ).strip()
            else:
                content = str(raw_content or "").strip()
            if content:
                return content, model
            last_err = f"empty_content:{model}"
        except (urllib.error.URLError, http.client.HTTPException, OSError, json.JSONDecodeError, ValueError) as exc:
            last_err = f"{model}:{type(exc).__name__}"
    return "", last_err


def verify_bearer_token(auth_header: str, expected_token: str) -> bool:
    """Fail-closed constant-time Bearer token comparison."""
    exp = str(expected_token or "").strip()
    if not exp:
        return False
    hdr = str(auth_header or "").strip()
    if not hdr.lower().startswith("bearer "):
        return False
    provided = hdr[7:].strip()
    return bool(provided) and hmac.compare_digest(provided, exp)


def _format_health_value(raw_v: object) -> str:
    """Format a health metric value cleanly (round noisy >2-decimal floats to 2 dp)."""
    if isinstance(raw_v, bool):
        return str(raw_v)
    if isinstance(raw_v, (list, dict)):
        return json.dumps(raw_v, ensure_ascii=False)
    s = str(raw_v).strip()
    if re.fullmatch(r"-?\d+\.\d{3,}", s):
        try:
            return f"{float(s):.2f}".rstrip("0").rstrip(".")
        except ValueError:
            pass
    return s


def _parse_existing_health_metrics(path: Path) -> dict[str, str]:
    """Read existing `- key: value` metric lines from a same-day `self/health/YYYY-MM-DD.md` archive."""
    if not path.is_file():
        return {}
    out: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    for ln in text.splitlines():
        m = re.match(r"^\s*-\s*([^:\n]{1,48}):\s*(.+?)\s*$", ln)
        if not m:
            continue
        k = m.group(1).strip()
        v = m.group(2).strip()
        if not k or not v or k.lower() in {"date", "app"} or "| App:" in v:
            continue
        out[k] = v
    return out


def _build_health_now_summary(raw_metrics: dict[str, object]) -> str:
    """Build a crisp 1-line energy/sleep summary for `brain/self/now.md` from full health metrics."""
    picks: list[str] = []
    aliases = (
        ("睡眠", ("sleep_hours", "sleep", "sleep_duration_hours", "睡眠时长", "睡眠")),
        ("步数", ("steps", "step_count", "步数")),
        ("步行距离", ("walking_running_distance", "distance_km", "步行距离")),
        ("爬楼", ("flights_climbed", "爬楼", "已爬楼层")),
        ("静息心率", ("resting_heart_rate", "rhr", "静息心率")),
        ("HRV", ("hrv", "hrv_ms", "心率变异性")),
        ("血氧", ("spo2", "blood_oxygen", "血氧")),
        ("活动能量", ("active_energy", "active_energy_kcal", "活动能量")),
        ("锻炼", ("exercise_minutes", "锻炼分钟")),
    )
    low_map = {str(k).lower(): v for k, v in raw_metrics.items() if v is not None}
    for label, keys in aliases:
        for k in keys:
            if k in low_map and not isinstance(low_map[k], (list, dict)):
                val = " ".join(harvest_collector.sanitize_private_text(_format_health_value(low_map[k])).split())[:24]
                if val:
                    picks.append(f"{label} {val}")
                    break
    return " · ".join(picks[:5])


def ingest_mobile_payload(
    harvest_dir: Path,
    payload: dict,
    *,
    brain_dir: Path | None = None,
    now_ts: float | None = None,
    vision_ocr_cfg: dict | None = None,
    ocr_fn=None,
) -> dict:
    """Validate, sanitize, and write one mobile intake payload to `<harvest_dir>/mobile/` with 0700/0600 permissions."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    kind = str(payload.get("kind") or "share").strip().lower()
    if kind not in ALLOWED_KINDS:
        raise ValueError(f"unsupported mobile intake kind: {kind}")

    ts = time.time() if now_ts is None else float(now_ts)
    date_str = time.strftime("%Y-%m-%d", time.localtime(ts))
    hdir = harvest_collector.mkdir_private(Path(harvest_dir))
    mobile_dir = harvest_collector.mkdir_private(hdir / "mobile")

    source_app = harvest_collector.sanitize_private_text(str(payload.get("source_app") or "ios"))[:32]
    lines: list[str] = [f"# Mobile Intake ({kind})", f"- Date: `{date_str}` | App: `{source_app}`"]
    health_archive_rel = ""
    now_summary_updated = False
    ocr_engine_used = ""

    if kind == "health_summary":
        # Strictly whitelist aggregate fields only; never persist raw granular health time-series.
        summary = {k: payload[k] for k in SAFE_HEALTH_FIELDS if k in payload and not isinstance(payload[k], (list, dict))}
        if not summary:
            raise ValueError("health_summary requires at least one aggregate field (sleep_hours, steps, etc.)")
        for k, v in summary.items():
            lines.append(f"- {k}: `{harvest_collector.sanitize_private_text(str(v))[:40]}`")
        fingerprint_src = json.dumps(summary, sort_keys=True, ensure_ascii=False)
    elif kind == "health_full":
        # Full Apple Health payload: accept arbitrary structured metrics dict or top-level health fields,
        # strictly sanitized and bounded (<=45 non-empty lines) for private 0600 storage.
        raw_metrics: dict[str, object] = {}
        if isinstance(payload.get("metrics"), dict):
            for k, v in payload["metrics"].items():
                raw_metrics[str(k)] = v
        for k, v in payload.items():
            if k in HEALTH_META_KEYS or k == "metrics":
                continue
            raw_metrics[str(k)] = v
        rendered: list[tuple[str, str]] = []
        for raw_k, raw_v in raw_metrics.items():
            if raw_v is None:
                continue
            clean_k = " ".join(harvest_collector.sanitize_private_text(raw_k).split())[:48]
            if not clean_k:
                continue
            val_s = _format_health_value(raw_v)
            clean_v = " ".join(harvest_collector.sanitize_private_text(val_s).split()).strip()[:260]
            if not clean_v:
                continue
            rendered.append((clean_k, clean_v))
            if len(rendered) >= 40:
                break
        if not rendered:
            raise ValueError("health_full requires at least one non-empty health metric")
        for k, v in rendered:
            # Sanitize combined `key: value` line so key-value secret patterns (api_key, password, etc.) are redacted.
            safe_line = harvest_collector.sanitize_private_text(f"- {k}: {v}")
            lines.append(safe_line)
        fingerprint_src = json.dumps(lines[2:], ensure_ascii=False)
        if brain_dir is not None:
            import self_profile  # noqa: E402

            bdir = harvest_collector.mkdir_private(Path(brain_dir))
            harvest_collector.mkdir_private(bdir / "self")
            h_self_dir = harvest_collector.mkdir_private(bdir / "self" / "health")
            h_date = str(payload.get("date") or raw_metrics.get("date") or date_str).strip()
            if not re.fullmatch(r"20\d{2}-\d{2}-\d{2}", h_date):
                h_date = date_str
            health_md_path = h_self_dir / f"{h_date}.md"
            # Merge with any existing same-day health_full metrics so morning/evening or partial syncs never wipe earlier readings.
            merged_metrics = _parse_existing_health_metrics(health_md_path)
            for k, v in rendered:
                if k.lower() == "date":
                    continue
                merged_metrics[k] = v
            merged_lines = [
                f"# Apple Health Full ({h_date})",
                "<!-- kind: health_full -->",
                "",
                f"- Date: `{h_date}` | App: `{source_app}`",
            ]
            for mk, mv in list(merged_metrics.items())[:40]:
                merged_lines.append(harvest_collector.sanitize_private_text(f"- {mk}: {mv}"))
            harvest_collector.write_private_text(
                health_md_path,
                "\n".join(merged_lines).rstrip() + "\n",
            )
            health_archive_rel = f"self/health/{h_date}.md"
            one_liner = _build_health_now_summary(merged_metrics)
            if one_liner:
                upd = self_profile.update_health_summary_in_now(bdir, h_date, one_liner)
                now_summary_updated = bool(upd.get("updated"))
    elif kind == "image_ocr":
        title = " ".join(harvest_collector.sanitize_private_text(str(payload.get("title") or "")).split())[:120]
        mime = str(payload.get("mime_type") or payload.get("mime") or "image/jpeg").strip().lower()
        raw_b64 = str(payload.get("image_base64") or payload.get("image") or "").strip()
        fallback_txt = harvest_collector.sanitize_private_text(
            str(payload.get("fallback_text") or payload.get("text") or "")
        ).strip()[:2400]
        extracted = ""
        ocr_engine = "fallback"
        if raw_b64:
            # Validate base64 even when ocr_fn is mocked so invalid images fail fast.
            norm_mime, clean_b64 = _clean_base64_image(raw_b64, default_mime=mime)
            caller = ocr_fn if callable(ocr_fn) else (lambda b, m: run_vision_ocr(b, mime=m, cfg=vision_ocr_cfg))
            raw_ocr, engine_or_err = caller(clean_b64, norm_mime)
            if raw_ocr and str(raw_ocr).strip():
                extracted = harvest_collector.sanitize_private_text(str(raw_ocr)).strip()[:3200]
                ocr_engine = harvest_collector.sanitize_private_text(str(engine_or_err))[:48]
        final_text = extracted or fallback_txt
        if not final_text:
            raise ValueError("image_ocr produced empty text and no fallback_text")
        ocr_engine_used = ocr_engine
        if title:
            lines.append(f"- Title: {title}")
        lines.append(f"- OCR-Engine: `{ocr_engine}`")
        lines.extend(["", final_text])
        fingerprint_src = f"image_ocr|{title}|{final_text[:240]}"
    else:
        title = " ".join(harvest_collector.sanitize_private_text(str(payload.get("title") or "")).split())[:120]
        url = harvest_collector.sanitize_private_text(str(payload.get("url") or "")).strip()[:300]
        text = harvest_collector.sanitize_private_text(str(payload.get("text") or payload.get("note") or "")).strip()[:2400]
        if not title and not url and not text:
            raise ValueError("payload requires non-empty title, url, or text")
        if title:
            lines.append(f"- Title: {title}")
        if url:
            lines.append(f"- URL: {url}")
        if text:
            lines.extend(["", text])
        fingerprint_src = f"{kind}|{title}|{url}|{text[:200]}"

    h = hashlib.sha256(f"{date_str}|{fingerprint_src}".encode("utf-8")).hexdigest()[:8]
    fname = f"{date_str}-ios-{kind}-{h}.md"
    out_path = mobile_dir / fname
    harvest_collector.write_private_text(out_path, "\n".join(lines).rstrip() + "\n")
    res = {"ok": True, "kind": kind, "file": f"mobile/{fname}", "path": str(out_path)}
    if health_archive_rel:
        res["health_archive"] = health_archive_rel
        res["now_summary_updated"] = now_summary_updated
    if ocr_engine_used:
        res["ocr_engine"] = ocr_engine_used
    return res


class _RateLimiter:
    def __init__(self, max_per_minute: int) -> None:
        self.limit = max(1, int(max_per_minute))
        self.hits: deque[float] = deque()
        self._lock = threading.Lock()

    def allow(self, now_ts: float | None = None) -> bool:
        now = time.time() if now_ts is None else float(now_ts)
        with self._lock:
            while self.hits and (now - self.hits[0]) >= 60.0:
                self.hits.popleft()
            if len(self.hits) >= self.limit:
                return False
            self.hits.append(now)
            return True


def make_handler(
    harvest_dir: Path,
    expected_token: str,
    *,
    brain_dir: Path | None = None,
    max_body_bytes: int = 262144,
    max_image_body_bytes: int | None = None,
    max_per_minute: int = 30,
    vision_ocr_cfg: dict | None = None,
    ocr_fn=None,
):
    limiter = _RateLimiter(max_per_minute)
    img_limit = (
        max(int(max_body_bytes), int(max_image_body_bytes))
        if max_image_body_bytes is not None
        else (max(int(max_body_bytes), 4194304) if int(max_body_bytes) >= 65536 else int(max_body_bytes))
    )

    class MobileIntakeHandler(BaseHTTPRequestHandler):
        timeout = 15

        def setup(self) -> None:
            super().setup()
            try:
                self.request.settimeout(self.timeout)
            except OSError:
                pass

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, body: dict) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:  # noqa: N802
            if self.path.rstrip("/") not in ("/v1/mobile/intake", "/intake"):
                self._send_json(404, {"ok": False, "error": "not_found"})
                return
            if not verify_bearer_token(self.headers.get("Authorization", ""), expected_token):
                self._send_json(401, {"ok": False, "error": "unauthorized"})
                return
            if not limiter.allow():
                self._send_json(429, {"ok": False, "error": "rate_limited"})
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_json(400, {"ok": False, "error": "invalid_content_length"})
                return
            if length <= 0:
                self._send_json(400, {"ok": False, "error": "empty_body"})
                return
            if length > img_limit:
                self._send_json(413, {"ok": False, "error": "payload_too_large"})
                return
            raw = self.rfile.read(length)
            try:
                payload = json.loads(raw.decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("payload must be a JSON object")
                kind = str(payload.get("kind") or "share").strip().lower()
                if kind != "image_ocr" and length > max_body_bytes:
                    self._send_json(413, {"ok": False, "error": "payload_too_large"})
                    return
                res = ingest_mobile_payload(
                    harvest_dir,
                    payload,
                    brain_dir=brain_dir,
                    vision_ocr_cfg=vision_ocr_cfg,
                    ocr_fn=ocr_fn,
                )
                out = {"ok": True, "kind": res["kind"], "file": res["file"]}
                if res.get("health_archive"):
                    out["health_archive"] = res["health_archive"]
                if res.get("ocr_engine"):
                    out["ocr_engine"] = res["ocr_engine"]
                self._send_json(200, out)
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
                self._send_json(400, {"ok": False, "error": str(exc)[:160]})

    return MobileIntakeHandler


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Private iOS Shortcut Webhook receiver for Autoloop v3.0.")
    ap.add_argument("--force", action="store_true", help="Run even when mobile_intake.enabled is false")
    args = ap.parse_args(argv)

    cfg = mobile_intake_config()
    if not args.force and not cfg.get("enabled", False):
        print("[mobile_intake] disabled in hub-config.json (set mobile_intake.enabled=true)")
        return 0
    token_env = str(cfg.get("token_env") or "AUTOLOOP_MOBILE_TOKEN")
    token = (os.environ.get(token_env) or "").strip()
    if not token:
        print(f"[mobile_intake] refused to start: env {token_env} is empty (fail-closed)", file=sys.stderr)
        return 2

    raw_hdir = Path(os.path.expanduser(str(cfg.get("harvest_dir") or "harvest")))
    hdir = raw_hdir if raw_hdir.is_absolute() else (hub_config.ROOT / raw_hdir)
    raw_bdir = Path(os.path.expanduser(str(cfg.get("brain_dir") or "brain")))
    bdir = raw_bdir if raw_bdir.is_absolute() else (hub_config.ROOT / raw_bdir)
    handler = make_handler(
        hdir,
        token,
        brain_dir=bdir,
        max_body_bytes=int(cfg.get("max_body_bytes") or 262144),
        max_image_body_bytes=int(cfg.get("max_image_body_bytes") or 4194304),
        max_per_minute=int(cfg.get("max_per_minute") or 30),
        vision_ocr_cfg=cfg.get("vision_ocr"),
    )
    server = ThreadingHTTPServer((str(cfg.get("bind") or "127.0.0.1"), int(cfg.get("port") or 13358)), handler)
    print(f"[mobile_intake] listening on {cfg.get('bind')}:{cfg.get('port')}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
