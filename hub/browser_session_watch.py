#!/usr/bin/env python3
"""Read-only persistent Chrome session health monitor, change watcher & SyncBox downloads bridge.

Security & compliance invariants:
  - Strictly loopback-only CDP probing (`127.0.0.1` / `localhost` / `::1`) with HTTP proxies
    AND HTTP redirects disabled, rejecting userinfo/path/query/fragment in `cdp_url`.
  - Strictly read-only: NEVER fills passwords, NEVER clicks login/CAPTCHA, NEVER submits forms.
    When a session expires or redirects to login, emits an actionable owner human-takeover alert.
  - Private site lists live strictly in `~/.agent-autoloop/browser-sites.json` (never in public repos).
  - Bridges `~/SyncBox/inbox/browser-downloads/` into compact text-only `brain/portfolio/` index cards
    and auto-prunes aged/over-cap downloads (default 14d / 500 MB) and stale browser artifacts (7d)
    so 3-machine SyncBox replication never fills host SSDs.
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

_SELF_DIR = Path(__file__).resolve().parent
for _cand in (_SELF_DIR, _SELF_DIR.parent / "memory"):
    if _cand.is_dir() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

import harvest_collector  # noqa: E402
import hub_config  # noqa: E402
import memory_funnel  # noqa: E402

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
DEFAULT_LOGIN_PATTERNS = ("/login", "/signin", "/auth/", "accounts.google.com", "请登录", "扫码登录", "sign in")
IGNORE_DOWNLOAD_SUFFIXES = frozenset({".crdownload", ".part", ".tmp", ".download"})
INDEXABLE_DOWNLOAD_SUFFIXES = frozenset({".pdf", ".docx", ".pptx", ".xlsx", ".csv", ".md", ".txt", ".html", ".json"})
SAFE_PREVIEW_SUFFIXES = frozenset({".md", ".txt", ".csv"})


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Fail-closed redirect blocker so loopback CDP probes can never be redirected off-host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, D102
        raise urllib.error.HTTPError(req.full_url, code, "redirect_blocked", headers, fp)


def _safe_int(val, default: int, lo: int, hi: int) -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _sanitize_inline(val: str, limit: int = 160) -> str:
    clean = harvest_collector.sanitize_private_text(str(val or ""))
    clean = clean.replace("`", "'").replace("\r", " ").replace("\n", " ")
    return " ".join(clean.split())[:limit]


def _validate_loopback_cdp_url(cdp_url: str) -> str:
    raw = str(cdp_url or "http://127.0.0.1:9223").strip()
    parsed = urllib.parse.urlparse(raw)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or host not in LOOPBACK_HOSTS:
        raise ValueError("cdp_url must target loopback host (127.0.0.1 / localhost / ::1) over http(s)")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("cdp_url must not include userinfo credentials")
    if (parsed.path not in ("", "/")) or parsed.params or parsed.query or parsed.fragment:
        raise ValueError("cdp_url must not include path, query, or fragment")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("cdp_url contains invalid port") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("cdp_url port out of range")
    host_fmt = f"[{host}]" if ":" in host else host
    return f"{parsed.scheme}://{host_fmt}:{port}" if port is not None else f"{parsed.scheme}://{host_fmt}"


def check_cdp_health(cdp_url: str = "http://127.0.0.1:9223", *, timeout: float = 5.0, opener=None) -> dict:
    """Verify persistent Chrome CDP is reachable on loopback (no proxy, no redirect) and list open page tabs."""
    base = _validate_loopback_cdp_url(cdp_url)
    op = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
    try:
        with op.open(f"{base}/json/version", timeout=timeout) as r1:
            ver = json.loads(r1.read(262144).decode("utf-8", errors="replace"))
        with op.open(f"{base}/json/list", timeout=timeout) as r2:
            raw_tabs = json.loads(r2.read(2_097_152).decode("utf-8", errors="replace"))
        tabs = []
        if isinstance(raw_tabs, list):
            for t in raw_tabs:
                if isinstance(t, dict) and t.get("type") == "page":
                    tabs.append({
                        "title": _sanitize_inline(str(t.get("title") or ""), 140),
                        "url": _sanitize_inline(str(t.get("url") or ""), 300),
                    })
        return {
            "ok": True,
            "browser": _sanitize_inline(str(ver.get("Browser") or "Chrome"), 80) if isinstance(ver, dict) else "Chrome",
            "page_tabs": len(tabs),
            "tabs": tabs,
        }
    except (urllib.error.URLError, http.client.HTTPException, OSError, json.JSONDecodeError, ValueError) as exc:
        return {"ok": False, "error": _sanitize_inline(f"{type(exc).__name__}: {exc}", 160), "page_tabs": 0, "tabs": []}


def _load_state(path: Path) -> dict:
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if not isinstance(data.get("site_hashes"), dict):
                    data["site_hashes"] = {}
                if not isinstance(data.get("seen_downloads"), dict):
                    data["seen_downloads"] = {}
                return data
        except (OSError, ValueError):
            pass
    return {"site_hashes": {}, "seen_downloads": {}}


def _save_state(path: Path, state: dict) -> None:
    state["updated_at"] = round(time.time(), 3)
    harvest_collector.write_private_text(path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def _match_open_tab(target_url: str, cdp_tabs: list[dict]) -> dict | None:
    """Match target URL against open CDP tabs: prefer exact/path-prefix match, fallback to same-host."""
    tp = urllib.parse.urlparse(target_url)
    host = (tp.hostname or "").lower()
    tpath = (tp.path or "/").rstrip("/") or "/"
    if not host:
        return None
    same_host_fallback: dict | None = None
    for tab in cdp_tabs:
        u = str(tab.get("url") or "")
        up = urllib.parse.urlparse(u)
        if (up.hostname or "").lower() != host:
            continue
        obs = {"final_url": u, "title": str(tab.get("title") or ""), "text": str(tab.get("title") or "")}
        upath = (up.path or "/").rstrip("/") or "/"
        if upath == tpath or (tpath != "/" and upath.startswith(tpath + "/")):
            return obs
        if same_host_fallback is None:
            same_host_fallback = obs
    return same_host_fallback


def _site_id_for(raw: dict, url: str) -> str:
    base = re.sub(r"[^a-z0-9_-]+", "-", str(raw.get("id") or raw.get("name") or "").lower()).strip("-")[:48]
    if base:
        return base
    return f"site-{hashlib.sha256(url.encode('utf-8')).hexdigest()[:8]}"


def _normalize_patterns(raw_patterns) -> list[str]:
    if isinstance(raw_patterns, str):
        s = raw_patterns.strip().lower()
        return [s] if s else list(DEFAULT_LOGIN_PATTERNS)
    if isinstance(raw_patterns, (list, tuple)):
        out = [str(p).strip().lower() for p in raw_patterns if isinstance(p, str) and str(p).strip()]
        return out or list(DEFAULT_LOGIN_PATTERNS)
    return list(DEFAULT_LOGIN_PATTERNS)


def inspect_watched_sites(
    sites: list[dict],
    *,
    state: dict,
    cdp_tabs: list[dict] | None = None,
    probe_fn=None,
) -> dict:
    """Read-only inspection of watched sites for login expiry or silent page content changes."""
    tabs = list(cdp_tabs or [])
    results: list[dict] = []
    attention: list[str] = []
    site_hashes = state.setdefault("site_hashes", {})
    if not isinstance(site_hashes, dict):
        site_hashes = {}
        state["site_hashes"] = site_hashes

    for raw in sites:
        if not isinstance(raw, dict):
            continue
        url = str(raw.get("url") or "").strip()
        if not url.lower().startswith(("https://", "http://")):
            continue
        sid = _site_id_for(raw, url)
        name = _sanitize_inline(str(raw.get("name") or sid), 80)
        mode = str(raw.get("mode") or "login_check").strip().lower()

        obs = None
        if callable(probe_fn):
            try:
                obs = probe_fn(url, raw)
            except Exception as exc:
                results.append({"id": sid, "name": name, "status": "probe_error", "detail": type(exc).__name__})
                continue
        else:
            obs = _match_open_tab(url, tabs)

        if not isinstance(obs, dict):
            results.append({"id": sid, "name": name, "status": "tab_not_open", "detail": "未在持久浏览器打开该标签页"})
            continue

        final_url = str(obs.get("final_url") or url)
        title = str(obs.get("title") or "")
        body_text = str(obs.get("text") or title)
        patterns = _normalize_patterns(raw.get("login_redirect_patterns"))
        blob_low = f"{final_url}\n{title}\n{body_text[:4000]}".lower()
        expected = _sanitize_inline(str(raw.get("expected_text") or ""), 80)

        login_hit = next((p for p in patterns if p in blob_low), None)
        missing_expected = bool(expected and expected.lower() not in blob_low)
        if login_hit or missing_expected:
            reason = (
                f"命中登录跳转（{_sanitize_inline(login_hit, 40)}）"
                if login_hit
                else f"缺少预期登录态内容（{expected[:40]}）"
            )
            results.append({"id": sid, "name": name, "status": "login_expired", "detail": reason})
            attention.append(f"浏览器登录态需续登：「{name}」{reason}（请通过远程桌面在 5060 持久 Chrome 手动登录）")
            continue

        if mode == "change_watch":
            clean_body = " ".join(harvest_collector.sanitize_private_text(body_text).split())[:4000]
            digest = hashlib.sha256(clean_body.encode("utf-8")).hexdigest()[:16]
            prev = site_hashes.get(sid)
            site_hashes[sid] = digest
            if prev and prev != digest:
                excerpt = clean_body[:140]
                results.append({"id": sid, "name": name, "status": "changed", "digest": digest, "excerpt": excerpt})
                attention.append(f"关注网页有新变化：「{name}」— {excerpt}")
            else:
                results.append({"id": sid, "name": name, "status": "unchanged" if prev else "baseline_recorded", "digest": digest})
        else:
            results.append({"id": sid, "name": name, "status": "healthy"})

    return {"results": results, "attention": attention}


def scan_browser_downloads(
    downloads_dir: Path,
    root: Path,
    *,
    state: dict,
) -> dict:
    """Index newly downloaded files from SyncBox browser-downloads into compact private brain portfolio cards."""
    ddir = Path(downloads_dir).expanduser()
    seen = state.setdefault("seen_downloads", {})
    if not isinstance(seen, dict):
        seen = {}
        state["seen_downloads"] = seen
    if not ddir.is_dir():
        return {"indexed": [], "total_seen": len(seen)}
    indexed: list[str] = []
    for fp in sorted(ddir.iterdir()):
        if fp.name.startswith("."):
            continue
        try:
            st = fp.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        ext = fp.suffix.lower()
        if ext in IGNORE_DOWNLOAD_SUFFIXES or ext not in INDEXABLE_DOWNLOAD_SUFFIXES:
            continue
        sig = f"{st.st_size}:{int(st.st_mtime_ns)}"
        if seen.get(fp.name) == sig:
            continue
        size_kb = max(1, round(st.st_size / 1024))
        safe_stem = _sanitize_inline(fp.stem, 80) or "file"
        safe_name = _sanitize_inline(fp.name, 120) or "file"
        summary = [f"从 5060 持久浏览器下载并同步至 SyncBox（{ext.lstrip('.').upper()}，约 {size_kb} KB）"]
        if ext in SAFE_PREVIEW_SUFFIXES and st.st_size <= 262144:
            try:
                # Sanitize full bounded text BEFORE slicing so secrets crossing the slice boundary cannot leak.
                raw_full = fp.read_text(encoding="utf-8", errors="replace")
                sanitized_full = harvest_collector.sanitize_private_text(raw_full)
                snippet = " ".join(sanitized_full.split())
                if snippet:
                    summary.append(f"内容预览：{snippet[:120]}")
            except OSError:
                pass
        card = memory_funnel.record_portfolio_artifact(
            root,
            f"浏览器下载：{safe_stem}",
            domain="browser-download",
            artifact_ref=f"SyncBox/inbox/browser-downloads/{safe_name}",
            summary_lines=summary,
        )
        seen[fp.name] = sig
        indexed.append(card["stem"])
    return {"indexed": indexed, "total_seen": len(seen)}


def prune_old_downloads(
    downloads_dir: Path,
    *,
    seen_downloads: dict[str, str] | None = None,
    retention_days: int = 14,
    max_total_mb: int = 500,
    now_ts: float | None = None,
) -> dict:
    """Auto-prune aged or over-cap non-temporary files in SyncBox downloads so 3-machine sync never fills SSDs.

    Protects active `.crdownload`/`.part` files and any file created or modified within the last hour
    (using `max(st_mtime, st_ctime)` so fresh downloads carrying old HTTP `Last-Modified` timestamps
    are never evicted prematurely). Lightweight text cards remain safely in `brain/portfolio/`.
    """
    ddir = Path(downloads_dir).expanduser()
    if not ddir.is_dir():
        return {"removed": [], "freed_bytes": 0}
    now = time.time() if now_ts is None else float(now_ts)
    cutoff = now - max(1, int(retention_days)) * 86400
    max_bytes = max(10, int(max_total_mb)) * 1024 * 1024
    seen = seen_downloads if isinstance(seen_downloads, dict) else {}

    entries: list[tuple[float, int, Path]] = []
    for fp in sorted(ddir.iterdir()):
        if fp.name.startswith("."):
            continue
        try:
            st = fp.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if fp.suffix.lower() in IGNORE_DOWNLOAD_SUFFIXES:
            continue
        eff_ts = max(float(st.st_mtime), float(st.st_ctime))
        entries.append((eff_ts, int(st.st_size), fp))

    removed: list[str] = []
    freed = 0
    kept: list[tuple[float, int, Path]] = []

    # Pass 1: age-based TTL eviction (protecting files touched within the last hour)
    for eff_ts, sz, fp in entries:
        if eff_ts < cutoff and (now - eff_ts) >= 3600:
            try:
                fp.unlink()
                seen.pop(fp.name, None)
                removed.append(_sanitize_inline(fp.name, 120))
                freed += sz
                continue
            except OSError:
                pass
        kept.append((eff_ts, sz, fp))

    # Pass 2: total size cap eviction (oldest first; protect files touched within the last hour)
    total_sz = sum(sz for _, sz, _ in kept)
    if total_sz > max_bytes:
        kept.sort(key=lambda x: x[0])
        for eff_ts, sz, fp in kept:
            if total_sz <= max_bytes:
                break
            if (now - eff_ts) < 3600:
                continue
            try:
                fp.unlink()
                seen.pop(fp.name, None)
                removed.append(_sanitize_inline(fp.name, 120))
                freed += sz
                total_sz -= sz
            except OSError:
                pass
    return {"removed": removed, "freed_bytes": freed}


def prune_browser_artifacts(artifacts_dir: Path, *, retention_days: int = 7, now_ts: float | None = None) -> int:
    """Delete stale temporary Playwright screenshots/traces older than retention_days."""
    adir = Path(artifacts_dir).expanduser()
    if not adir.is_dir():
        return 0
    now = time.time() if now_ts is None else float(now_ts)
    cutoff = now - max(1, int(retention_days)) * 86400
    removed = 0
    for fp in sorted(adir.iterdir()):
        if fp.name.startswith("."):
            continue
        try:
            st = fp.lstat()
            if not stat.S_ISREG(st.st_mode):
                continue
            if max(float(st.st_mtime), float(st.st_ctime)) < cutoff:
                fp.unlink()
                removed += 1
        except OSError:
            pass
    return removed


def run_browser_watch_cycle(
    root: Path,
    *,
    sites_path: Path | None = None,
    downloads_dir: Path | None = None,
    cdp_url: str | None = None,
    probe_fn=None,
    cdp_opener=None,
    now_ts: float | None = None,
) -> dict:
    """Run one complete read-only browser health + session watch + downloads bridge & retention tick."""
    root = Path(root)
    sp = Path(sites_path) if sites_path is not None else (root / "browser-sites.json")
    cfg: dict = {}
    attention: list[str] = []
    if sp.is_file():
        try:
            loaded = json.loads(sp.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                cfg = loaded
            else:
                attention.append("浏览器巡检配置 `browser-sites.json` 根节点不是 JSON 对象，已忽略")
        except (OSError, ValueError) as exc:
            attention.append(f"浏览器巡检配置 `browser-sites.json` 解析失败（{type(exc).__name__}），请检查语法")

    eff_cdp = str(cdp_url or cfg.get("cdp_url") or "http://127.0.0.1:9223")
    eff_dl = Path(downloads_dir) if downloads_dir is not None else Path(
        os.path.expanduser(str(cfg.get("downloads_dir") or "~/SyncBox/inbox/browser-downloads"))
    )
    state_path = root / "state" / "browser_watch_state.json"
    state = _load_state(state_path)

    cdp = check_cdp_health(eff_cdp, opener=cdp_opener)
    if not cdp["ok"]:
        attention.append(f"5060 持久浏览器 CDP 离线（{cdp.get('error', 'unreachable')}），请检查 autoloop-chrome-hub.service")

    if cdp["ok"] or callable(probe_fn):
        sites_out = inspect_watched_sites(
            cfg.get("sites") if isinstance(cfg.get("sites"), list) else [],
            state=state,
            cdp_tabs=cdp.get("tabs") or [],
            probe_fn=probe_fn,
        )
        attention.extend(sites_out["attention"])
    else:
        sites_out = {"results": [], "attention": []}

    dl_out = scan_browser_downloads(eff_dl, root, state=state)
    dl_retention = _safe_int(cfg.get("download_retention_days"), 14, 1, 365)
    dl_max_mb = _safe_int(cfg.get("download_max_total_mb"), 500, 10, 50000)
    art_retention = _safe_int(cfg.get("artifact_retention_days"), 7, 1, 90)
    pruned_dl = prune_old_downloads(
        eff_dl,
        seen_downloads=state.get("seen_downloads"),
        retention_days=dl_retention,
        max_total_mb=dl_max_mb,
        now_ts=now_ts,
    )
    pruned_art = prune_browser_artifacts(root / "browser" / "artifacts", retention_days=art_retention, now_ts=now_ts)
    _save_state(state_path, state)

    report = {
        "ok": cdp["ok"],
        "updated_at": round(time.time(), 3),
        "cdp": {"ok": cdp["ok"], "browser": cdp.get("browser", ""), "page_tabs": cdp.get("page_tabs", 0)},
        "sites": sites_out["results"],
        "downloads_indexed": dl_out["indexed"],
        "downloads_pruned": pruned_dl["removed"],
        "downloads_freed_bytes": pruned_dl["freed_bytes"],
        "artifacts_pruned": pruned_art,
        "attention": attention,
    }
    harvest_collector.write_private_text(
        root / "state" / "latest_browser_watch.json",
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
    )
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only 5060 persistent Chrome health, session watch & SyncBox downloads bridge.")
    ap.add_argument("--root", default=str(hub_config.ROOT))
    ap.add_argument("--sites", default="", help="Optional private browser-sites.json path")
    ap.add_argument("--downloads-dir", default="", help="Optional SyncBox browser-downloads directory")
    ap.add_argument("--cdp-url", default="", help="Optional loopback CDP URL (default http://127.0.0.1:9223)")
    args = ap.parse_args(argv)

    res = run_browser_watch_cycle(
        Path(args.root).expanduser().resolve(),
        sites_path=Path(args.sites).expanduser().resolve() if args.sites else None,
        downloads_dir=Path(args.downloads_dir).expanduser().resolve() if args.downloads_dir else None,
        cdp_url=args.cdp_url or None,
    )
    try:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    except UnicodeEncodeError:
        print(json.dumps(res, ensure_ascii=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
