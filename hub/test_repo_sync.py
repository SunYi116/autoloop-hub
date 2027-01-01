#!/usr/bin/env python3
"""Regression tests for `hub/repo_sync.py` unified GitHub repository auto-onboarding."""
from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
for _p in (ROOT / "hub", ROOT / "memory"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import hub_config  # noqa: E402
import repo_sync  # noqa: E402
import scheduler_worker  # noqa: E402
import tasks  # noqa: E402


class TestRepoSync(unittest.TestCase):
    def test_auto_onboards_new_repos_safely_preserves_existing_and_filters_forks_archived(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_path = root / "hub-config.json"
            inv_path = root / "state" / "repos-inventory.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "owner": "example-user",
                        "default_repo": "example-user/core-research",
                        "repo_sync": {
                            "enabled": True,
                            "include_private": True,
                            "include_forks": False,
                            "include_archived": False,
                            "exclude_repos": ["example-user/ignore-me"],
                            "default_tier": "proposal_only",
                        },
                        "scheduler": {
                            "auto_enqueue_repos": ["example-user/core-research"],
                            "proposal_only_repos": [],
                        },
                        "repos": {
                            "example-user/core-research": {
                                "allowed_paths": ["src/**"],
                                "high_risk_paths": ["configs/frozen.json"],
                                "auto_deliver_labels": True,
                            }
                        },
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

            discovered = [
                {"nameWithOwner": "example-user/core-research", "isArchived": False, "isFork": False, "isPrivate": True, "defaultBranchRef": {"name": "main"}},
                {"nameWithOwner": "example-user/new-side-project", "isArchived": False, "isFork": False, "isPrivate": True, "defaultBranchRef": {"name": "master"}},
                {"nameWithOwner": "example-user/some-fork", "isArchived": False, "isFork": True, "isPrivate": False},
                {"nameWithOwner": "example-user/old-archive", "isArchived": True, "isFork": False, "isPrivate": False},
                {"nameWithOwner": "example-user/ignore-me", "isArchived": False, "isFork": False, "isPrivate": False},
                {"nameWithOwner": "../evil/traversal", "isArchived": False, "isFork": False, "isPrivate": False},
                {"nameWithOwner": "../evil", "isArchived": False, "isFork": False, "isPrivate": False},
                {"nameWithOwner": "owner/..", "isArchived": False, "isFork": False, "isPrivate": False},
                {"nameWithOwner": "-evil/-repo", "isArchived": False, "isFork": False, "isPrivate": False},
            ]

            res1 = repo_sync.sync_repos_into_config(cfg_path, discovered, inventory_path=inv_path)
            self.assertTrue(res1["config_changed"])
            self.assertEqual(res1["newly_added"], ["example-user/new-side-project"])
            self.assertEqual(res1["total_managed"], 2)
            self.assertEqual(res1["active_count"], 1)
            self.assertEqual(res1["proposal_only_count"], 1)

            updated = json.loads(cfg_path.read_text(encoding="utf-8"))
            # Existing custom policy MUST remain untouched
            self.assertEqual(updated["repos"]["example-user/core-research"]["allowed_paths"], ["src/**"])
            self.assertEqual(updated["repos"]["example-user/core-research"]["high_risk_paths"], ["configs/frozen.json"])
            self.assertTrue(updated["repos"]["example-user/core-research"]["auto_deliver_labels"])
            # New repo onboarded safely as proposal_only with auto_deliver_labels=False
            new_pol = updated["repos"]["example-user/new-side-project"]
            self.assertTrue(new_pol["auto_onboarded"])
            self.assertFalse(new_pol["auto_deliver_labels"])
            self.assertEqual(new_pol["default_branch"], "master")
            self.assertIn("example-user/new-side-project", updated["scheduler"]["proposal_only_repos"])
            self.assertNotIn("example-user/some-fork", updated["repos"])
            self.assertNotIn("example-user/old-archive", updated["repos"])
            self.assertNotIn("example-user/ignore-me", updated["repos"])

            # Second run is idempotent (config_changed=False)
            res2 = repo_sync.sync_repos_into_config(cfg_path, discovered, inventory_path=inv_path)
            self.assertFalse(res2["config_changed"])
            self.assertEqual(res2["newly_added"], [])

            # Inventory readable by scheduler_worker.build_mise()
            import os
            self.assertTrue(inv_path.is_file())
            with patch.object(tasks, "ROOT", root), \
                 patch.object(hub_config, "ROOT", root), \
                 patch.object(hub_config, "HUB_CONFIG_PATH", cfg_path), \
                 patch.dict(os.environ, {"AUTOLOOP_DEFAULT_REPO": ""}, clear=False):
                db = tasks.connect()
                try:
                    mise = scheduler_worker.build_mise(db, root, backlog_files=[])
                finally:
                    db.close()
                self.assertIn("managed_repos", mise)
                self.assertEqual(mise["managed_repos"]["total"], 2)
                self.assertIn("example-user/new-side-project", mise["managed_repos"]["repos"])

    def test_cli_disabled_by_default_and_cp1252_safe(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "hub-config.json"
            cfg_path.write_text(json.dumps({"owner": "example-user", "repos": {}}), encoding="utf-8")
            with patch.object(hub_config, "HUB_CONFIG_PATH", cfg_path):
                cp1252 = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
                with patch.object(sys, "stdout", cp1252):
                    rc = repo_sync.main(["--json"])
                self.assertEqual(rc, 0)

    def test_cli_custom_config_preserves_target_repo_sync_policy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            custom_cfg = Path(td) / "custom-hub.json"
            custom_cfg.write_text(
                json.dumps(
                    {
                        "owner": "custom-owner",
                        "repo_sync": {
                            "enabled": True,
                            "exclude_repos": ["custom-owner/skip-this"],
                            "inventory_path": "inv.json",
                        },
                        "repos": {},
                    }
                ),
                encoding="utf-8",
            )
            fake_repos = [
                {"nameWithOwner": "custom-owner/keep-this", "isArchived": False, "isFork": False, "isPrivate": True},
                {"nameWithOwner": "custom-owner/skip-this", "isArchived": False, "isFork": False, "isPrivate": False},
            ]
            with patch.object(repo_sync, "discover_github_repos", return_value=fake_repos) as mock_disc:
                rc = repo_sync.main(["--config", str(custom_cfg), "--json"])
            self.assertEqual(rc, 0)
            mock_disc.assert_called_once_with("custom-owner", limit=200)
            saved = json.loads(custom_cfg.read_text(encoding="utf-8"))
            self.assertIn("custom-owner/keep-this", saved["repos"])
            self.assertNotIn("custom-owner/skip-this", saved["repos"])
            self.assertTrue((Path(td) / "inv.json").is_file())


if __name__ == "__main__":
    unittest.main()
