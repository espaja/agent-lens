#!/usr/bin/env python3
"""Unit tests for read-only ADK, SSH, legacy config, and work-repo drift checks in lens_data.audit."""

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
from lens_data.settings import clear_settings_cache  # noqa: E402


def _make_ws(ws_path: pathlib.Path, ws_id: str = "ws-demo", label: str = "demo-repo") -> dict:
    return {
        "id": ws_id,
        "label": label,
        "relPath": label,
        "fullPath": str(ws_path),
    }


class TestRuntimeDriftAudit(unittest.TestCase):
    def setUp(self) -> None:
        clear_settings_cache()
        invalidate_config_scanner_cache()

    def test_legacy_retired_configs_clean_and_detected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            home.mkdir(parents=True)

            # Clean state: none of the retired paths exist
            self.assertEqual(_check_legacy_retired_configs(home), [])

            # Create all four retired paths
            (home / ".config" / "work-env").mkdir(parents=True)
            (home / ".config" / "agent-dev-kit").mkdir(parents=True)
            (home / ".config" / "agent-skills").mkdir(parents=True)
            (home / ".config" / "adk").mkdir(parents=True)
            (home / ".config" / "adk" / "ci.token").write_text("placeholder\n", encoding="utf-8")

            findings = _check_legacy_retired_configs(home)
            self.assertEqual(len(findings), 4)
            self.assertTrue(all(f["category"] == "legacy_config_drift" for f in findings))
            self.assertTrue(all(f["fixable"] is False for f in findings))
            paths = {pathlib.Path(f["path"]).relative_to(home).as_posix() for f in findings}
            self.assertEqual(
                paths,
                {
                    ".config/work-env",
                    ".config/agent-dev-kit",
                    ".config/agent-skills",
                    ".config/adk/ci.token",
                },
            )

    def test_adk_ssh_alias_drift_missing_config_and_clean_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            home.mkdir(parents=True)

            # Missing ~/.config/adk/config.json -> gracefully skipped
            self.assertEqual(_check_adk_ssh_alias_drift(home), [])

            # Valid named aliases without ~/.ssh/config -> undefined-alias check skipped
            adk_dir = home / ".config" / "adk"
            adk_dir.mkdir(parents=True)
            cfg_path = adk_dir / "config.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "schema_version": "adk.config.v2",
                        "host": {
                            "id": "workstation",
                            "connections": {
                                "local-exec": {"transport": "local", "host_id": "workstation"},
                                "builder-a": {"transport": "ssh", "ssh_alias": "team-builder-a"},
                                "builder-b": {"transport": "ssh", "ssh_alias": "alice@team-builder-b"},
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(_check_adk_ssh_alias_drift(home), [])

            # Define aliases across ~/.ssh/config and ~/.ssh/config.d/*.conf -> still clean
            ssh_conf_d = home / ".ssh" / "config.d"
            ssh_conf_d.mkdir(parents=True)
            (home / ".ssh" / "config").write_text(
                "Include config.d/*.conf\n\nHost team-builder-a\n  HostName builder-a.example.invalid\n\nHost *\n  ServerAliveInterval 60\n",
                encoding="utf-8",
            )
            (ssh_conf_d / "team.conf").write_text(
                "Host team-builder-b\n  HostName builder-b.example.invalid\n",
                encoding="utf-8",
            )
            self.assertEqual(_check_adk_ssh_alias_drift(home), [])

    def test_adk_ssh_alias_drift_detects_raw_ipv4_and_undefined_alias(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            adk_dir = home / ".config" / "adk"
            ssh_dir = home / ".ssh"
            adk_dir.mkdir(parents=True)
            ssh_dir.mkdir(parents=True)

            # Use RFC 5737 documentation TEST-NET IPv4 addresses (no private/internal IPs)
            (adk_dir / "config.json").write_text(
                json.dumps(
                    {
                        "schema_version": "adk.config.v2",
                        "host": {
                            "id": "workstation",
                            "connections": {
                                "raw-direct": {"transport": "ssh", "ssh_alias": "198.51.100.42"},
                                "raw-with-user": {"transport": "ssh", "ssh_alias": "alice@203.0.113.10"},
                                "ghost-alias": {"transport": "ssh", "ssh_alias": "missing-build-box"},
                                "good-alias": {"transport": "ssh", "ssh_alias": "known-build-box"},
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            (ssh_dir / "config").write_text(
                "Host known-build-box\n  HostName build.example.invalid\n\nHost *\n  ForwardAgent no\n",
                encoding="utf-8",
            )

            findings = _check_adk_ssh_alias_drift(home)
            self.assertEqual(len(findings), 3)
            self.assertTrue(all(f["category"] == "adk_ssh_alias_drift" for f in findings))
            self.assertTrue(all(f["fixable"] is False for f in findings))
            ids = {f["id"] for f in findings}
            self.assertIn("audit-adk-ssh-raw-ip-raw-direct", ids)
            self.assertIn("audit-adk-ssh-raw-ip-raw-with-user", ids)
            self.assertIn("audit-adk-ssh-missing-ghost-alias", ids)

    def test_work_repo_adk_version_drift_and_clean_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "home"
            ws_old = home / "code" / "work" / "repo-old"
            ws_ok = home / "code" / "work" / "repo-ok"
            (ws_old / "docs" / "agents").mkdir(parents=True)
            (ws_ok / "docs" / "agents").mkdir(parents=True)

            (ws_old / "docs" / "agents" / "adk-integration.md").write_text(
                "# ADK Integration\n\nPin ADK version: `agent-dev-kit==0.2.0` (`~/.local/share/adk/0.2.0`).\n",
                encoding="utf-8",
            )
            (ws_ok / "docs" / "agents" / "adk-integration.md").write_text(
                "# ADK Integration\n\nCurrent ADK version: `adk 0.3.0` (upgraded from 0.2.0).\n",
                encoding="utf-8",
            )

            workspaces = [
                _make_ws(ws_old, "ws-old", "repo-old"),
                _make_ws(ws_ok, "ws-ok", "repo-ok"),
            ]

            # Without ~/.local/share/adk/ installed -> gracefully skipped
            self.assertEqual(_check_work_repo_adk_drift(home, workspaces), [])

            # Install ADK 0.3.0 in ~/.local/share/adk/
            (home / ".local" / "share" / "adk" / "0.2.0").mkdir(parents=True)
            (home / ".local" / "share" / "adk" / "0.3.0").mkdir(parents=True)

            findings = _check_work_repo_adk_drift(home, workspaces)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0]["category"], "work_repo_adk_drift")
            self.assertEqual(findings[0]["id"], "audit-work-adk-ver-ws-old")
            self.assertIn("0.2.0", findings[0]["detail"])
            self.assertIn("0.3.0", findings[0]["detail"])
            self.assertFalse(findings[0]["fixable"])

    def test_work_repo_missing_agents_md_advisory(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            ws_missing = home / "code" / "work" / "build-repo"
            ws_complete = home / "code" / "work" / "complete-repo"
            ws_unrelated = home / "code" / "work" / "docs-repo"
            for d in (ws_missing, ws_complete, ws_unrelated):
                d.mkdir(parents=True)

            (ws_missing / "CLAUDE.md").write_text(
                "# Build Instructions\nRun `ci/build_script/build.sh` on the team builder.\n",
                encoding="utf-8",
            )
            (ws_complete / "CLAUDE.md").write_text(
                "# Build Instructions\nRun `ci/build_script/build.sh`.\n",
                encoding="utf-8",
            )
            (ws_complete / "AGENTS.md").write_text("# Agents Entry\n", encoding="utf-8")
            (ws_unrelated / "CLAUDE.md").write_text("# General Notes\nNo build scripts here.\n", encoding="utf-8")

            workspaces = [
                _make_ws(ws_missing, "ws-missing", "build-repo"),
                _make_ws(ws_complete, "ws-complete", "complete-repo"),
                _make_ws(ws_unrelated, "ws-unrelated", "docs-repo"),
            ]

            findings = _check_work_repo_adk_drift(home, workspaces)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0]["category"], "work_repo_adk_drift")
            self.assertEqual(findings[0]["id"], "audit-work-missing-agents-ws-missing")
            self.assertIn("ci/build_script/", findings[0]["detail"])
            self.assertFalse(findings[0]["fixable"])

    def test_run_audit_integrates_all_runtime_drift_checks_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            code = home / "code"
            gemini = home / ".gemini"
            agents = home / ".agents"
            ws = code / "work" / "service-a"
            for d in (ws / "docs" / "agents", gemini / "config", agents):
                d.mkdir(parents=True)

            # Clean baseline via run_audit
            clean_findings = run_audit(
                home_dir=home,
                code_root=code,
                global_agents_dir=agents,
                gemini_dir=gemini,
                workspaces=[_make_ws(ws, "ws-service-a", "service-a")],
            )
            drift_cats = {"legacy_config_drift", "adk_ssh_alias_drift", "work_repo_adk_drift"}
            self.assertEqual([f for f in clean_findings if f["category"] in drift_cats], [])

            # Introduce one issue from each category
            (home / ".config" / "work-env").mkdir(parents=True)
            (home / ".config" / "adk").mkdir(parents=True)
            adk_cfg = home / ".config" / "adk" / "config.json"
            adk_cfg_raw = json.dumps(
                {"host": {"id": "host1", "connections": {"c1": {"transport": "ssh", "ssh_alias": "198.51.100.7"}}}}
            )
            adk_cfg.write_text(adk_cfg_raw, encoding="utf-8")
            (home / ".local" / "share" / "adk" / "0.3.1").mkdir(parents=True)
            (ws / "docs" / "agents" / "adk-integration.md").write_text("Use ADK 0.2.0\n", encoding="utf-8")
            (ws / "CLAUDE.md").write_text("Build via ci/build_script/run.sh\n", encoding="utf-8")

            findings = run_audit(
                home_dir=home,
                code_root=code,
                global_agents_dir=agents,
                gemini_dir=gemini,
                workspaces=[_make_ws(ws, "ws-service-a", "service-a")],
            )
            drift_findings = [f for f in findings if f["category"] in drift_cats]
            self.assertEqual(len(drift_findings), 4)
            self.assertEqual({f["category"] for f in drift_findings}, drift_cats)
            # Strictly read-only: config file untouched
            self.assertEqual(adk_cfg.read_text(encoding="utf-8"), adk_cfg_raw)


if __name__ == "__main__":
    unittest.main()
