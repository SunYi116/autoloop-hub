#!/usr/bin/env python3
"""Deterministic fast-lane vs strict-lane classifier for Autoloop PR delivery.

Never trusts model self-classification: lane selection is computed strictly from
committed file paths and repo policy (high_risk_paths, blocked_paths, pinned_files,
forbidden_files, and fast_lane opt-in allowlists).
"""
from __future__ import annotations

import hub_config

DEFAULT_FAST_LANE_PATHS = (
    "docs/**",
    "*.md",
    "tests/**",
    "hub/test_*.py",
    "configs/*.example.*",
    "skills/**",
)
DEFAULT_FAST_LANE_MAX_FILES = 6
DEFAULT_FAST_LANE_LABELS = ("deliver", "autofix", "fast-lane")


def _norm_rel(path: str) -> str:
    s = str(path).replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    return s


def classify_lane(repo: str, changed_files: list[str], policy: dict | None = None) -> dict:
    """Classify a candidate change into 'fast' or 'strict' delivery lane."""
    pol = dict(policy) if isinstance(policy, dict) else hub_config.get_repo_policy(repo)
    files = [_norm_rel(f) for f in (changed_files or []) if str(f).strip()]
    base_labels = list(pol.get("auto_deliver_labels") or hub_config.auto_deliver_labels(repo))

    fast_cfg = pol.get("fast_lane") if isinstance(pol.get("fast_lane"), dict) else {}
    if not fast_cfg.get("enabled", False):
        return {
            "lane": "strict",
            "reasons": ["fast_lane not enabled for repository"],
            "labels": base_labels,
        }

    if not files:
        return {
            "lane": "strict",
            "reasons": ["no changed files provided"],
            "labels": base_labels,
        }

    raw_max = fast_cfg.get("max_files")
    max_files = DEFAULT_FAST_LANE_MAX_FILES if raw_max is None else int(raw_max)
    if max_files <= 0 or len(files) > max_files:
        return {
            "lane": "strict",
            "reasons": [f"changed file count ({len(files)}) exceeds fast_lane max_files ({max_files})"],
            "labels": base_labels,
        }

    high_risk = list(pol.get("high_risk_paths") or [])
    blocked = list(pol.get("blocked_paths") or [])
    forbidden = list(pol.get("forbidden_files") or [])
    pinned = list((pol.get("pinned_files") or {}).keys())
    strict_patterns = high_risk + blocked + forbidden + pinned

    for fp in files:
        for pat in strict_patterns:
            if hub_config.path_matches(fp, pat):
                return {
                    "lane": "strict",
                    "reasons": [f"protected/high-risk path touched: {fp}"],
                    "labels": base_labels,
                }

    allowed_fast = list(fast_cfg.get("allowed_paths") or DEFAULT_FAST_LANE_PATHS)
    non_fast = [fp for fp in files if not any(hub_config.path_matches(fp, pat) for pat in allowed_fast)]
    if non_fast:
        return {
            "lane": "strict",
            "reasons": [f"path outside fast_lane allowlist: {', '.join(non_fast[:3])}"],
            "labels": base_labels,
        }

    fast_labels = list(fast_cfg.get("labels") or DEFAULT_FAST_LANE_LABELS)
    return {
        "lane": "fast",
        "reasons": [f"all {len(files)} file(s) match fast_lane allowlist with zero high-risk hits"],
        "labels": fast_labels,
    }
