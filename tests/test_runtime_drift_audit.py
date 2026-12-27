#!/usr/bin/env python3
"""Unit tests for config-driven retired-path, SSH-alias, and workspace drift checks in lens_data.audit."""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.audit import (  # noqa: E402
    _check_adk_ssh_alias_drift,
    _check_legacy_retired_configs,
    _check_work_repo_adk_drift,
    run_audit,
)
from lens_data.config_scanner import invalidate_config_scanner_cache  # noqa: E402
from lens_data.settings import clear_settings_cache, load_settings  # noqa: E402


def _make_ws(ws_path: pathlib.Path, ws_id: str = "ws-demo", label: str = "demo-repo") -> dict:
    return {
        "id": ws_id,
        "label": label,
        "relPath": label,
        "fullPath": str(ws_path),
    }


def _write_user_audit_settings(home: pathlib.Path, audit_cfg: dict) -> None:
    cfg_path = home / ".config" / "agent-lens" / "settings.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps({"audit": audit_cfg}, indent=2), encoding="utf-8")
    clear_settings_cache()


class TestRuntimeDriftAudit(unittest.TestCase):
    def setUp(self) -> None:
        clear_settings_cache()
        invalidate_config_scanner_cache()

    def test_trunk_has_no_hardcoded_personal_office_rules_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            code = home / "code"
            gemini = home / ".gemini"
            agents = home / ".agents"
            ws = code / "work" / "service-a"
            for d in (ws / "docs" / "agents", gemini / "config", agents):
                d.mkdir(parents=True)

            # Even if personal-style paths exist on disk, trunk audit emits zero findings unless configured
            (home / ".config" / "legacy-tool").mkdir(parents=True)
            (home / ".config" / "custom-ssh").mkdir(parents=True)
            (home / ".config" / "custom-ssh" / "config.json").write_text(
                json.dumps({"host": {"connections": {"c1": {"ssh_alias": "198.51.100.7"}}}}),
                encoding="utf-8",
            )
            (ws / "CLAUDE.md").write_text("Build via scripts/build.sh\n", encoding="utf-8")

            findings = run_audit(
                home_dir=home,
                code_root=code,
                global_agents_dir=agents,
                gemini_dir=gemini,
                workspaces=[_make_ws(ws, "ws-service-a", "service-a")],
            )
            drift_cats = {"legacy_config_drift", "adk_ssh_alias_drift", "work_repo_adk_drift"}
            self.assertEqual([f for f in findings if f["category"] in drift_cats], [])

    def test_retired_configs_externalized_to_user_settings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            home.mkdir(parents=True)

            _write_user_audit_settings(
                home,
                {
                    "retiredConfigTargets": [
                        {"path": ".config/old-env", "reason": "Superseded by ~/.config/tool/"},
                        {"path": ".config/old-tool/ci.token", "reason": "Plaintext token file retired"},
                    ]
                },
            )
            cfg = load_settings(home_dir=home)
            self.assertEqual(_check_legacy_retired_configs(home, settings=cfg), [])

            (home / ".config" / "old-env").mkdir(parents=True)
            (home / ".config" / "old-tool").mkdir(parents=True)
            (home / ".config" / "old-tool" / "ci.token").write_text("placeholder\n", encoding="utf-8")

            findings = _check_legacy_retired_configs(home, settings=cfg)
            self.assertEqual(len(findings), 2)
            self.assertTrue(all(f["category"] == "legacy_config_drift" for f in findings))
            self.assertTrue(all(f["fixable"] is False for f in findings))
            paths = {pathlib.Path(f["path"]).relative_to(home).as_posix() for f in findings}
            self.assertEqual(paths, {".config/old-env", ".config/old-tool/ci.token"})

    def test_ssh_alias_drift_externalized_detects_raw_ipv4_and_undefined_alias(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            tool_dir = home / ".config" / "team-tool"
            ssh_dir = home / ".ssh"
            tool_dir.mkdir(parents=True)
            ssh_dir.mkdir(parents=True)

            _write_user_audit_settings(
                home,
                {"sshAliasConfigs": [{"path": "~/.config/team-tool/config.json", "label": "TeamTool"}]},
            )
            cfg = load_settings(home_dir=home)

            # Missing file -> gracefully skipped
            self.assertEqual(_check_adk_ssh_alias_drift(home, settings=cfg), [])

            # RFC 5737 TEST-NET IPv4 addresses only (no internal IPs)
            (tool_dir / "config.json").write_text(
                json.dumps(
                    {
                        "host": {
                            "connections": {
                                "raw-direct": {"transport": "ssh", "ssh_alias": "198.51.100.42"},
                                "raw-with-user": {"transport": "ssh", "ssh_alias": "alice@203.0.113.10"},
                                "ghost-alias": {"transport": "ssh", "ssh_alias": "missing-build-box"},
                                "good-alias": {"transport": "ssh", "ssh_alias": "known-build-box"},
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            (ssh_dir / "config").write_text(
                "Host known-build-box\n  HostName build.example.invalid\n\nHost *\n  ForwardAgent no\n",
                encoding="utf-8",
            )

            findings = _check_adk_ssh_alias_drift(home, settings=cfg)
            self.assertEqual(len(findings), 3)
            self.assertTrue(all(f["category"] == "adk_ssh_alias_drift" for f in findings))
            self.assertTrue(all(f["fixable"] is False for f in findings))
            ids = {f["id"] for f in findings}
            self.assertTrue(any(fid.startswith("audit-ssh-raw-ip-teamtool-raw-direct-") for fid in ids))
            self.assertTrue(any(fid.startswith("audit-ssh-raw-ip-teamtool-raw-with-user-") for fid in ids))
            self.assertTrue(any(fid.startswith("audit-ssh-missing-teamtool-ghost-alias-") for fid in ids))

            # Two plain-path SSH configs with the same connection name MUST produce unique IDs
            cfg_b = home / ".config" / "team-tool-b" / "config.json"
            cfg_b.parent.mkdir(parents=True)
            cfg_b.write_text(
                json.dumps({"connections": {"raw-direct": {"ssh_alias": "198.51.100.99"}}}),
                encoding="utf-8",
            )
            _write_user_audit_settings(
                home,
                {"sshAliasConfigs": ["~/.config/team-tool/config.json", "~/.config/team-tool-b/config.json"]},
            )
            cfg_multi = load_settings(home_dir=home)
            multi_findings = _check_adk_ssh_alias_drift(home, settings=cfg_multi)
            multi_ids = [f["id"] for f in multi_findings]
            self.assertEqual(len(multi_ids), len(set(multi_ids)))

            # Malformed SSH config records a scan failure instead of silently disappearing
            cfg_b.write_text("{broken json", encoding="utf-8")
            failures = []
            _check_adk_ssh_alias_drift(home, settings=cfg_multi, scan_failures=failures)
            self.assertTrue(any(f.get("displayPath") == "~/.config/team-tool-b/config.json" for f in failures))

    def test_work_repo_drift_externalized_version_and_missing_agents_md(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "home"
            ws_old = home / "code" / "work" / "repo-old"
            ws_ok = home / "code" / "work" / "repo-ok"
            (ws_old / "docs" / "agents").mkdir(parents=True)
            (ws_ok / "docs" / "agents").mkdir(parents=True)

            _write_user_audit_settings(
                home,
                {
                    "workRepoDriftRules": [
                        {
                            "docPath": "docs/agents/sdk-integration.md",
                            "toolName": "TeamSDK",
                            "toolAliases": ["teamsdk", "team-sdk"],
                            "versionDirs": ["~/.local/share/team-sdk"],
                            "missingAgentsTrigger": {
                                "sourceFile": "CLAUDE.md",
                                "contains": "ci/build_helper/",
                            },
                        }
                    ]
                },
            )
            cfg = load_settings(home_dir=home)

            (ws_old / "docs" / "agents" / "sdk-integration.md").write_text(
                "Pin TeamSDK version: `team-sdk==0.2.0`.\n",
                encoding="utf-8",
            )
            (ws_ok / "docs" / "agents" / "sdk-integration.md").write_text(
                "Current TeamSDK version: `teamsdk 0.3.0`.\n",
                encoding="utf-8",
            )
            (ws_old / "CLAUDE.md").write_text("Run `ci/build_helper/build.sh`.\n", encoding="utf-8")
            (ws_ok / "CLAUDE.md").write_text("Run `ci/build_helper/build.sh`.\n", encoding="utf-8")
            (ws_ok / "AGENTS.md").write_text("# Agents Entry\n", encoding="utf-8")

            workspaces = [_make_ws(ws_old, "ws-old", "repo-old"), _make_ws(ws_ok, "ws-ok", "repo-ok")]

            (home / ".local" / "share" / "team-sdk" / "0.3.0").mkdir(parents=True)
            findings = _check_work_repo_adk_drift(home, workspaces, settings=cfg)
            self.assertEqual(len(findings), 2)
            self.assertTrue(all(f["category"] == "work_repo_adk_drift" for f in findings))
            self.assertTrue(all(f["fixable"] is False for f in findings))
            ids = {f["id"] for f in findings}
            self.assertIn("audit-work-doc-ver-0-ws-old", ids)
            self.assertIn("audit-work-missing-agents-0-ws-old", ids)

    def test_run_audit_integrates_user_configured_drift_checks_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            code = home / "code"
            gemini = home / ".gemini"
            agents = home / ".agents"
            ws = code / "work" / "service-a"
            for d in (ws / "docs" / "agents", gemini / "config", agents):
                d.mkdir(parents=True)

            _write_user_audit_settings(
                home,
                {
                    "retiredConfigTargets": [{"path": ".config/old-env", "reason": "Retired"}],
                    "sshAliasConfigs": [{"path": "~/.config/team-tool/config.json", "label": "TeamTool"}],
                    "workRepoDriftRules": [
                        {
                            "docPath": "docs/agents/sdk-integration.md",
                            "toolName": "TeamSDK",
                            "versionDirs": ["~/.local/share/team-sdk"],
                            "missingAgentsTrigger": {"sourceFile": "CLAUDE.md", "contains": "ci/build_helper/"},
                        }
                    ],
                },
            )

            (home / ".config" / "old-env").mkdir(parents=True)
            (home / ".config" / "team-tool").mkdir(parents=True)
            cfg_file = home / ".config" / "team-tool" / "config.json"
            cfg_raw = json.dumps({"host": {"connections": {"c1": {"transport": "ssh", "ssh_alias": "198.51.100.7"}}}})
            cfg_file.write_text(cfg_raw, encoding="utf-8")
            (home / ".local" / "share" / "team-sdk" / "0.3.1").mkdir(parents=True)
            (ws / "docs" / "agents" / "sdk-integration.md").write_text("Use TeamSDK 0.2.0\n", encoding="utf-8")
            (ws / "CLAUDE.md").write_text("Build via ci/build_helper/run.sh\n", encoding="utf-8")

            findings = run_audit(
                home_dir=home,
                code_root=code,
                global_agents_dir=agents,
                gemini_dir=gemini,
                workspaces=[_make_ws(ws, "ws-service-a", "service-a")],
            )
            drift_cats = {"legacy_config_drift", "adk_ssh_alias_drift", "work_repo_adk_drift"}
            drift_findings = [f for f in findings if f["category"] in drift_cats]
            self.assertEqual(len(drift_findings), 4)
            self.assertEqual({f["category"] for f in drift_findings}, drift_cats)
            self.assertEqual(cfg_file.read_text(encoding="utf-8"), cfg_raw)


if __name__ == "__main__":
    unittest.main()
