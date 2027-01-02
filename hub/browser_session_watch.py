#!/usr/bin/env python3
"""Read-only persistent Chrome session health monitor, change watcher & SyncBox downloads bridge.

Security & compliance invariants:
  - Strictly loopback-only CDP probing (`127.0.0.1` / `localhost` / `::1`) bypassing HTTP proxies.
  - Strictly read-only: NEVER fills passwords, NEVER clicks login/CAPTCHA, NEVER submits forms.
    When a session expires or redirects to login, emits an actionable owner human-takeover alert.
  - Private site lists live strictly in `~/.agent-autoloop/browser-sites.json` (never in public repos).
  - Bridges `~/SyncBox/inbox/browser-downloads/` into compact text-only `brain/portfolio/` index cards
    (never commits binary downloads into Git).
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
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
DEFAULT_LOGIN_PATTERNS = ("/login", "/signin", "/auth", "accounts.google.com", "请登录", "扫码登录", "sign in")
IGNORE_DOWNLOAD_SUFFIXES = frozenset({".crdownload", ".part", ".tmp", ".download"})
INDEXABLE_DOWNLOAD_SUFFIXES = frozenset({".pdf", ".docx", ".pptx", ".xlsx", ".csv", ".md", ".txt", ".html", ".json"})


def _validate_loopback_cdp_url(cdp_url: str) -> str:
    raw = str(cdp_url or "http://127.0.0.1:9223").strip().rstrip("/")
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https") or (parsed.hostname or "").lower() not in LOOPBACK_HOSTS:
        raise ValueError(f"cdp_url must target loopback only: {raw}")
    return raw


def check_cdp_health(cdp_url: str = "http://127.0.0.1:9223", *, timeout: float = 5.0, opener=None) -> dict:
    """Verify persistent Chrome CDP is reachable on loopback and enumerate open page tabs."""
    base = _validate_loopback_cdp_url(cdp_url)
    op = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with op.open(f"{base}/json/version", timeout=timeout) as r1:
            ver = json.loads(r1.read(262144).decode("utf-8", errors="replace"))
        with op.open(f"{base}/json/list", timeout=timeout) as r2:
            raw_tabs = json.loads(r2.read(524288).decode("utf-8", errors="replace"))
        tabs = []
        if isinstance(raw_tabs, list):
            for t in raw_tabs:
                if isinstance(t, dict) and t.get("type") == "page":
                    tabs.append({
                        "title": harvest_collector.sanitize_private_text(str(t.get("title") or ""))[:140],
                        "url": harvest_collector.sanitize_private_text(str(t.get("url") or ""))[:300],
                    })
        return {
            "ok": True,
            "browser": str(ver.get("Browser") or "Chrome") if isinstance(ver, dict) else "Chrome",
            "page_tabs": len(tabs),
            "tabs": tabs,
        }
    except (urllib.error.URLError, http.client.HTTPException, OSError, json.JSONDecodeError, ValueError) as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:160], "page_tabs": 0, "tabs": []}


def _load_state(path: Path) -> dict:
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("site_hashes", {})
                data.setdefault("seen_downloads", {})
                return data
        except (OSError, ValueError):
            pass
    return {"site_hashes": {}, "seen_downloads": {}}


def _save_state(path: Path, state: dict) -> None:
    state["updated_at"] = round(time.time(), 3)
    harvest_collector.write_private_text(path, json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def _match_open_tab(target_url: str, cdp_tabs: list[dict]) -> dict | None:
    tp = urllib.parse.urlparse(target_url)
    host = (tp.hostname or "").lower()
    if not host:
        return None
    for tab in cdp_tabs:
        u = str(tab.get("url") or "")
        up = urllib.parse.urlparse(u)
        if (up.hostname or "").lower() == host:
            return {"final_url": u, "title": str(tab.get("title") or ""), "text": str(tab.get("title") or "")}
    return None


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

    for raw in sites:
        if not isinstance(raw, dict):
            continue
        sid = re.sub(r"[^a-z0-9_-]+", "-", str(raw.get("id") or raw.get("name") or "site").lower()).strip("-")[:48] or "site"
        name = harvest_collector.sanitize_private_text(str(raw.get("name") or sid))[:80]
        url = str(raw.get("url") or "").strip()
        mode = str(raw.get("mode") or "login_check").strip().lower()
        if not url.lower().startswith(("https://", "http://")):
            continue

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
        patterns = [str(p).lower() for p in (raw.get("login_redirect_patterns") or DEFAULT_LOGIN_PATTERNS) if str(p).strip()]
        blob_low = f"{final_url}\n{title}\n{body_text[:1000]}".lower()
        expected = str(raw.get("expected_text") or "").strip()

        login_hit = next((p for p in patterns if p in blob_low), None)
        missing_expected = bool(expected and expected.lower() not in blob_low)
        if login_hit or missing_expected:
            reason = f"命中登录跳转（{login_hit}）" if login_hit else f"缺少预期登录态内容（{expected[:40]}）"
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
    if not ddir.is_dir():
        return {"indexed": [], "total_seen": len(state.get("seen_downloads") or {})}
    seen = state.setdefault("seen_downloads", {})
    indexed: list[str] = []
    for fp in sorted(ddir.iterdir()):
        if fp.name.startswith(".") or fp.is_symlink() or not fp.is_file():
            continue
        ext = fp.suffix.lower()
        if ext in IGNORE_DOWNLOAD_SUFFIXES or ext not in INDEXABLE_DOWNLOAD_SUFFIXES:
            continue
        try:
            st = fp.stat()
        except OSError:
            continue
        sig = f"{st.st_size}:{int(st.st_mtime)}"
        if seen.get(fp.name) == sig:
            continue
        size_kb = max(1, round(st.st_size / 1024))
        summary = [f"从 5060 持久浏览器下载并同步至 SyncBox（{ext.lstrip('.').upper()}，约 {size_kb} KB）"]
        if ext in (".md", ".txt", ".csv", ".json") and st.st_size <= 262144:
            try:
                snippet = " ".join(harvest_collector.sanitize_private_text(fp.read_text(encoding="utf-8", errors="replace")[:300]).split())
                if snippet:
                    summary.append(f"内容预览：{snippet[:120]}")
            except OSError:
                pass
        card = memory_funnel.record_portfolio_artifact(
            root,
            f"浏览器下载：{fp.stem}",
            domain="browser-download",
            artifact_ref=f"SyncBox/inbox/browser-downloads/{fp.name}",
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
    """Auto-prune aged or over-cap downloads in SyncBox so 3-machine sync never fills SSDs.

    Keeps lightweight text-only index cards in `brain/portfolio/` while evicting stale/oldest
    already-indexed binary files (never deletes active `.crdownload`/`.part` or files <1h old).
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
        if fp.name.startswith(".") or fp.is_symlink() or not fp.is_file():
            continue
        if fp.suffix.lower() in IGNORE_DOWNLOAD_SUFFIXES:
            continue
        try:
            st = fp.stat()
        except OSError:
            continue
        entries.append((st.st_mtime, st.st_size, fp))

    removed: list[str] = []
    freed = 0
    kept: list[tuple[float, int, Path]] = []

    # Pass 1: age-based TTL eviction (only files older than retention_days)
    for mtime, sz, fp in entries:
        if mtime < cutoff:
            try:
                fp.unlink()
                seen.pop(fp.name, None)
                removed.append(fp.name)
                freed += sz
                continue
            except OSError:
                pass
        kept.append((mtime, sz, fp))

    # Pass 2: total size cap eviction (oldest first; protect files modified within last hour)
    total_sz = sum(sz for _, sz, _ in kept)
    if total_sz > max_bytes:
        kept.sort(key=lambda x: x[0])
        for mtime, sz, fp in kept:
            if total_sz <= max_bytes:
                break
            if (now - mtime) < 3600:
                continue
            try:
                fp.unlink()
                seen.pop(fp.name, None)
                removed.append(fp.name)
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
        if fp.name.startswith(".") or fp.is_symlink() or not fp.is_file():
            continue
        try:
            if fp.stat().st_mtime < cutoff:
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
    """Run one complete read-only browser health + session watch + downloads bridge tick."""
    root = Path(root)
    sp = Path(sites_path) if sites_path is not None else (root / "browser-sites.json")
    cfg: dict = {}
    if sp.is_file():
        try:
            loaded = json.loads(sp.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg = loaded
        except (OSError, ValueError):
            cfg = {}

    eff_cdp = str(cdp_url or cfg.get("cdp_url") or "http://127.0.0.1:9223")
    eff_dl = Path(downloads_dir) if downloads_dir is not None else Path(
        os.path.expanduser(str(cfg.get("downloads_dir") or "~/SyncBox/inbox/browser-downloads"))
    )
    state_path = root / "state" / "browser_watch_state.json"
    state = _load_state(state_path)

    cdp = check_cdp_health(eff_cdp, opener=cdp_opener)
    attention: list[str] = []
    if not cdp["ok"]:
        attention.append(f"5060 持久浏览器 CDP 离线（{cdp.get('error', 'unreachable')}），请检查 autoloop-chrome-hub.service")

    sites_out = inspect_watched_sites(
        cfg.get("sites") if isinstance(cfg.get("sites"), list) else [],
        state=state,
        cdp_tabs=cdp.get("tabs") or [],
        probe_fn=probe_fn,
    )
    attention.extend(sites_out["attention"])
    dl_out = scan_browser_downloads(eff_dl, root, state=state)
    dl_retention = int(cfg.get("download_retention_days") or 14)
    dl_max_mb = int(cfg.get("download_max_total_mb") or 500)
    art_retention = int(cfg.get("artifact_retention_days") or 7)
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
