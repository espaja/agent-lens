#!/usr/bin/env python3
"""Unit tests for Goal 04 structured subtitle metadata and Goal 06 hook commands, stale-grant line numbers, and batch cleanup."""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.audit import _check_stale_permissions, run_audit  # noqa: E402
from lens_data.config_scanner import (  # noqa: E402
    invalidate_config_scanner_cache,
    scan_configured_hooks,
    scan_global_baseline,
    scan_workspaces,
)
from lens_data.settings import clear_settings_cache  # noqa: E402
from lens_data.skill_manager import SkillManager, invalidate_manage_inventory_cache  # noqa: E402


class TestGoal04AndGoal06ConfigCleanup(unittest.TestCase):
    def setUp(self) -> None:
        clear_settings_cache()
        invalidate_config_scanner_cache()
        invalidate_manage_inventory_cache()

    def test_structured_subtitle_metadata_in_global_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "home"
            gemini = home / ".gemini"
            agents = home / ".agents"
            (gemini / "config").mkdir(parents=True)
            (agents / "skills" / "demo-skill").mkdir(parents=True)

            (gemini / "GEMINI.md").write_text("# Global\nRule 1\nRule 2\n", encoding="utf-8")
            (agents / "skills" / "demo-skill" / "SKILL.md").write_text(
                "---\nname: demo-skill\ndescription: Demo skill\n---\nLine 1\nLine 2\n",
                encoding="utf-8",
            )
            (gemini / "config" / "config.json").write_text(
                json.dumps(
                    {
                        "plugins": {
                            "my-plugin": {
                                "enabled": True,
                                "installedFrom": {"version": "1.2.3", "marketplace": "official", "id": "my-plugin"},
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            (gemini / "config" / "mcp_config.json").write_text(
                json.dumps({"mcpServers": {"demo-mcp": {"command": "/usr/bin/env", "args": ["node"]}}}),
                encoding="utf-8",
            )

            gb = scan_global_baseline(home_dir=home, gemini_dir=gemini, global_agents_dir=agents)
            by_id = {it["id"]: it for it in gb["items"]}

            rule_it = by_id["global-gemini-rules"]
            self.assertEqual(rule_it["subtitle"], "Loaded every session · 3 lines")
            self.assertEqual(rule_it["subtitleMeta"], {"kind": "loaded_every_session", "lines": 3})

            sk_it = by_id["global-skill-demo-skill"]
            self.assertEqual(sk_it["subtitle"], "On-demand · 6 lines")
            self.assertEqual(sk_it["subtitleMeta"], {"kind": "on_demand", "lines": 6})

            plug_it = by_id["global-plugin-my-plugin"]
            self.assertEqual(plug_it["subtitleMeta"], {"kind": "enabled_plugin", "version": "1.2.3"})

            mcp_it = by_id["global-mcp-demo-mcp"]
            self.assertEqual(mcp_it["subtitleMeta"], {"kind": "local_tool_server", "command": "env"})

    def test_full_untruncated_hook_command_in_scanner_and_manage_inventory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "home"
            code = home / "code"
            gemini = home / ".gemini"
            agents = home / ".agents"
            ws = code / "person" / "hook-repo"
            for d in (ws / ".agents", gemini / "config", agents):
                d.mkdir(parents=True, exist_ok=True)
            (ws / "AGENTS.md").write_text("# Hook Repo\n", encoding="utf-8")

            long_global_cmd = (
                "python3 /Users/example/scripts/pre_tool_guard.py --strict --mode=audit "
                "--allow-root=/Users/example/code/person/hook-repo --log-level=debug --flag-alpha=1 --flag-beta=2 --tail-marker=END_GLOBAL_HOOK"
            )
            long_ws_cmd = (
                "bash -lc 'set -euo pipefail; python3 ./.harness/verify_hook.py --check-all "
                "--extra-flag-one=alpha --extra-flag-two=beta --extra-flag-three=gamma --tail-marker=END_WS_HOOK'"
            )
            self.assertGreater(len(long_global_cmd), 160)
            self.assertGreater(len(long_ws_cmd), 160)

            (gemini / "config" / "config.json").write_text(
                json.dumps(
                    {
                        "hooks": {
                            "PreToolUse": [
                                {"name": "global-guard", "matcher": "run_command", "command": long_global_cmd}
                            ]
                        }
                    }
                ),
                encoding="utf-8",
            )
            (ws / ".agents" / "hooks.json").write_text(
                json.dumps(
                    {
                        "harness": {
                            "enabled": True,
                            "PreToolUse": [
                                {"name": "ws-guard", "matcher": "edit_file", "command": long_ws_cmd}
                            ],
                        }
                    }
                ),
                encoding="utf-8",
            )

            scanned = scan_configured_hooks(home, gemini, ws)
            by_name = {h["name"]: h for h in scanned}
            self.assertEqual(by_name["global-guard"]["command"], long_global_cmd)
            self.assertEqual(by_name["global-guard"]["eventName"], "PreToolUse")
            self.assertEqual(by_name["global-guard"]["matcher"], "run_command")
            self.assertLessEqual(len(by_name["global-guard"]["commandSummary"]), 120)
            self.assertEqual(by_name["ws-guard"]["command"], long_ws_cmd)
            self.assertEqual(by_name["ws-guard"]["eventName"], "PreToolUse")
            self.assertEqual(by_name["ws-guard"]["matcher"], "edit_file")
            self.assertLessEqual(len(by_name["ws-guard"]["commandSummary"]), 120)

            mgr = SkillManager(
                home_dir=home,
                code_root=code,
                global_agents_dir=agents,
                gemini_dir=gemini,
                store_dir=root / "store",
                backup_root=root / "backups",
            )
            workspaces = scan_workspaces(home, code, gemini)
            gb = scan_global_baseline(home, gemini, agents)
            inv = mgr.get_manage_inventory(workspaces, gb, [])
            inv_hooks = {h["name"]: h for h in inv["hooks"]}
            self.assertEqual(inv_hooks["global-guard"]["command"], long_global_cmd)
            self.assertEqual(inv_hooks["global-guard"]["eventName"], "PreToolUse")
            self.assertEqual(inv_hooks["global-guard"]["matcher"], "run_command")
            self.assertEqual(inv_hooks["ws-guard"]["command"], long_ws_cmd)
            self.assertEqual(inv_hooks["ws-guard"]["eventName"], "PreToolUse")
            self.assertEqual(inv_hooks["ws-guard"]["matcher"], "edit_file")

    def test_stale_permission_line_numbers_and_batch_removal_with_backup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "home"
            code = home / "code"
            gemini = home / ".gemini"
            agents = home / ".agents"
            backups = root / "backups"
            (gemini / "config").mkdir(parents=True)
            agents.mkdir(parents=True)

            live_file = home / "live-doc.md"
            live_file.write_text("ok\n", encoding="utf-8")

            valid_grant = f"read_file({live_file})"
            stale_1 = f"read_file({home / 'deleted-one.txt'})"
            stale_2 = f"command({home / '.gemini' / 'antigravity' / 'brain' / 'abc' / 'scratch' / 'tmp.py'})"
            stale_3 = f"write_file({home / 'deleted-three.txt'})"

            cfg_path = gemini / "config" / "config.json"
            cfg_obj = {
                "plugins": {},
                "userSettings": {
                    "globalPermissionGrants": {
                        "allow": [
                            valid_grant,
                            stale_1,
                            stale_2,
                            stale_3,
                        ]
                    }
                },
            }
            cfg_text = json.dumps(cfg_obj, ensure_ascii=False, indent=2) + "\n"
            cfg_path.write_text(cfg_text, encoding="utf-8")
            cfg_lines = cfg_text.splitlines()

            # 1. Verify audit emits exact 1-based line numbers on finding and fixPayload
            findings = _check_stale_permissions(home, gemini)
            self.assertEqual(len(findings), 3)
            for f in findings:
                self.assertIn("line", f)
                self.assertIn("line", f["fixPayload"])
                line_no = f["line"]
                self.assertIsInstance(line_no, int)
                assert isinstance(line_no, int)
                self.assertEqual(line_no, f["fixPayload"]["line"])
                entry = f["fixPayload"]["grantEntry"]
                self.assertIn(json.dumps(entry, ensure_ascii=False), cfg_lines[line_no - 1])

            mgr = SkillManager(
                home_dir=home,
                code_root=code,
                global_agents_dir=agents,
                gemini_dir=gemini,
                store_dir=root / "store",
                backup_root=backups,
            )

            # 2. Reject without confirmation
            st_no_conf, res_no_conf = mgr.remove_stale_permissions_batch(
                raw_path=str(cfg_path),
                grant_entries=[stale_1, stale_2],
                confirm=False,
            )
            self.assertEqual(st_no_conf, 400)
            self.assertEqual(res_no_conf["error"], "confirmation_required")

            # 3. Reject arbitrary path outside ~/.gemini/config/config.json
            st_bad_path, res_bad_path = mgr.remove_stale_permissions_batch(
                raw_path=str(home / "other.json"),
                grant_entries=[stale_1],
                confirm=True,
            )
            self.assertEqual(st_bad_path, 403)
            self.assertEqual(res_bad_path["error"], "path_outside_allowlist")

            # 4. Refuse to remove live/valid grant when requested alone
            st_valid_only, res_valid_only = mgr.remove_stale_permissions_batch(
                raw_path=str(cfg_path),
                grant_entries=[valid_grant],
                confirm=True,
            )
            self.assertEqual(st_valid_only, 400)
            self.assertEqual(res_valid_only["error"], "no_stale_grants_matched")

            # 5. Batch remove stale_1 + stale_2 while also passing valid_grant -> valid_grant MUST survive!
            st_ok, res_ok = mgr.remove_stale_permissions_batch(
                raw_path=str(cfg_path),
                grant_entries=[valid_grant, stale_1, stale_2],
                confirm=True,
            )
            self.assertEqual(st_ok, 200)
            self.assertTrue(res_ok["ok"])
            self.assertEqual(res_ok["action"], "remove_stale_permissions_batch")
            self.assertEqual(res_ok["removedCount"], 2)
            self.assertEqual(res_ok["removedEntries"], [stale_1, stale_2])
            self.assertEqual(res_ok["remainingCount"], 2)  # valid_grant + stale_3
            self.assertIn("2 stale allowlist grant", res_ok["message"])

            # Verify timestamped backup contains original config.json AND removed-grants.json
            backup_cfg = pathlib.Path(res_ok["backupPath"])
            self.assertTrue(backup_cfg.is_file())
            self.assertEqual(backup_cfg.read_text(encoding="utf-8"), cfg_text)
            removed_meta_path = backup_cfg.parent / "removed-grants.json"
            self.assertTrue(removed_meta_path.is_file())
            removed_meta = json.loads(removed_meta_path.read_text(encoding="utf-8"))
            self.assertEqual(removed_meta["removedEntries"], [stale_1, stale_2])

            # Verify updated config.json preserves valid_grant and untouched stale_3
            updated = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(updated["userSettings"]["globalPermissionGrants"]["allow"], [valid_grant, stale_3])

            # 6. Verify delegation via fix_audit_finding removes remaining stale_3
            st_fix, res_fix = mgr.fix_audit_finding(
                "remove_stale_permissions_batch",
                {"path": str(cfg_path), "grantEntries": [stale_3], "confirm": True},
                workspaces=[],
            )
            self.assertEqual(st_fix, 200)
            self.assertEqual(res_fix["removedCount"], 1)
            self.assertEqual(res_fix["remainingCount"], 1)

            # Audit now reports zero stale permissions
            remaining_audit = run_audit(
                home_dir=home,
                code_root=code,
                global_agents_dir=agents,
                gemini_dir=gemini,
                workspaces=[],
            )
            self.assertEqual([f for f in remaining_audit if f["category"] == "stale_permission"], [])


if __name__ == "__main__":
    unittest.main()
