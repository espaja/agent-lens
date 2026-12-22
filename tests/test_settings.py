#!/usr/bin/env python3
"""Hermetic unit tests for `lens_data.settings` and settings-wired backend behavior."""

from __future__ import annotations

import base64
import json
import os
import pathlib
import re
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.audit import run_audit  # noqa: E402
from lens_data.config_scanner import scan_configured_hooks, scan_global_baseline, scan_workspaces  # noqa: E402
from lens_data.server import dispatch_request, preview_file  # noqa: E402
from lens_data.session_store import SessionStore  # noqa: E402
from lens_data.settings import clear_settings_cache, display_home_path, load_settings  # noqa: E402
from lens_data.skill_manager import SkillManager  # noqa: E402


class TestSettings(unittest.TestCase):
    def setUp(self) -> None:
        clear_settings_cache()

    def test_precedence_cli_env_file_defaults_and_display_home_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            home.mkdir(parents=True)

            # 1. Pure defaults (isolated environ)
            s_def = load_settings(home_dir=home, environ={})
            self.assertEqual(s_def.code_root, home / "code")
            self.assertEqual(s_def.store_dir, home / ".local" / "share" / "agent-lens" / "skill-store")
            self.assertEqual(s_def.backup_root, home / ".tmp" / "agent-lens-backups")
            self.assertEqual(s_def.host, "127.0.0.1")
            self.assertEqual(s_def.port, 4318)
            self.assertEqual(s_def.web_port, 5173)
            self.assertEqual(s_def.github_api_base, "https://api.github.com")
            self.assertEqual(s_def.github_timeout_sec, 15)
            self.assertEqual(s_def.github_token, "")
            self.assertEqual(s_def.snapshot_sessions, 40)
            self.assertEqual(s_def.max_snapshot_sessions, 500)
            self.assertEqual(s_def.preview_lines, 100)
            self.assertEqual(s_def.max_preview_lines, 500)
            self.assertEqual(s_def.git_timeout_sec, 5)
            self.assertEqual(display_home_path(home, home), "~")
            self.assertEqual(display_home_path(s_def.backup_root, home), "~/.tmp/agent-lens-backups")
            self.assertEqual(display_home_path("/opt/external/dir", home), "/opt/external/dir")

            # 2. settings.json overrides defaults (deep-merged; omitted sections keep defaults)
            settings_file = home / ".config" / "agent-lens" / "settings.json"
            settings_file.parent.mkdir(parents=True, exist_ok=True)
            settings_file.write_text(
                json.dumps(
                    {
                        "paths": {
                            "codeRoot": "~/projects",
                            "storeDir": "~/custom-store",
                            "backupRoot": "~/custom-backups",
                        },
                        "server": {
                            "host": "127.0.0.2",
                            "port": 4400,
                            "webPort": 5200,
                        },
                        "github": {"apiBase": "https://ghe.example.com/api/v3/", "timeoutSec": 25},
                        "limits": {"snapshotSessions": 25, "previewLines": 60, "gitTimeoutSec": 9},
                    }
                ),
                encoding="utf-8",
            )
            s_file = load_settings(home_dir=home, environ={})
            self.assertEqual(s_file.code_root, home / "projects")
            self.assertEqual(s_file.store_dir, home / "custom-store")
            self.assertEqual(s_file.backup_root, home / "custom-backups")
            self.assertEqual(s_file.host, "127.0.0.2")
            self.assertEqual(s_file.port, 4400)
            self.assertEqual(s_file.web_port, 5200)
            self.assertEqual(s_file.github_api_base, "https://ghe.example.com/api/v3")
            self.assertEqual(s_file.github_timeout_sec, 25)
            self.assertEqual(s_file.snapshot_sessions, 25)
            self.assertEqual(s_file.max_snapshot_sessions, 500)  # deep-merged default preserved
            self.assertEqual(s_file.preview_lines, 60)
            self.assertEqual(s_file.git_timeout_sec, 9)

            # 3. Environment variables beat settings.json
            env_map = {
                "AGENT_LENS_CODE_ROOT": "~/env-code",
                "AGENT_LENS_STORE_DIR": "~/env-store",
                "AGENT_LENS_BACKUP_ROOT": "~/env-backups",
                "AGENT_LENS_HOST": "127.0.0.3",
                "AGENT_LENS_PORT": "4500",
                "AGENT_LENS_WEB_PORT": "5300",
                "GITHUB_TOKEN": "ghp_testtoken123",
            }
            s_env = load_settings(home_dir=home, environ=env_map)
            self.assertEqual(s_env.code_root, home / "env-code")
            self.assertEqual(s_env.store_dir, home / "env-store")
            self.assertEqual(s_env.backup_root, home / "env-backups")
            self.assertEqual(s_env.host, "127.0.0.3")
            self.assertEqual(s_env.port, 4500)
            self.assertEqual(s_env.web_port, 5300)
            self.assertEqual(s_env.github_token, "ghp_testtoken123")

            # 4. CLI overrides beat Env vars
            s_cli = load_settings(
                home_dir=home,
                environ=env_map,
                cli_overrides={
                    "code_root": home / "cli-code",
                    "store_dir": home / "cli-store",
                    "backup_root": home / "cli-backups",
                    "host": "127.0.0.4",
                    "port": 4600,
                    "web_port": 5400,
                },
            )
            self.assertEqual(s_cli.code_root, home / "cli-code")
            self.assertEqual(s_cli.store_dir, home / "cli-store")
            self.assertEqual(s_cli.backup_root, home / "cli-backups")
            self.assertEqual(s_cli.host, "127.0.0.4")
            self.assertEqual(s_cli.port, 4600)
            self.assertEqual(s_cli.web_port, 5400)

    def test_mtime_cache_reloads_on_settings_file_change(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            settings_file = home / ".config" / "agent-lens" / "settings.json"
            settings_file.parent.mkdir(parents=True, exist_ok=True)
            settings_file.write_text(json.dumps({"server": {"port": 4319}}), encoding="utf-8")

            s1 = load_settings(home_dir=home, environ={})
            self.assertEqual(s1.port, 4319)

            # Rewrite with different content & bump mtime explicitly (guarantee cross-FS detection)
            settings_file.write_text(json.dumps({"server": {"port": 4399}, "limits": {"previewLines": 77}}), encoding="utf-8")
            st = settings_file.stat()
            os.utime(settings_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

            s2 = load_settings(home_dir=home, environ={})
            self.assertEqual(s2.port, 4399)
            self.assertEqual(s2.preview_lines, 77)

    def test_legacy_local_skill_roots_compatibility(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            code = home / "code"
            gemini = home / ".gemini"
            agents = home / ".agents"
            custom_root = home / "my-skill-bank"
            (custom_root / "alpha-skill").mkdir(parents=True)
            (custom_root / "alpha-skill" / "SKILL.md").write_text("---\nname: alpha-skill\n---\n# Alpha\n", encoding="utf-8")
            (gemini / "config").mkdir(parents=True)
            (agents / "skills").mkdir(parents=True)

            # Legacy top-level localSkillRoots only (no paths/workspaces/server sections)
            settings_file = home / ".config" / "agent-lens" / "settings.json"
            settings_file.parent.mkdir(parents=True, exist_ok=True)
            settings_file.write_text(json.dumps({"localSkillRoots": ["~/my-skill-bank"]}), encoding="utf-8")

            cfg = load_settings(home_dir=home, environ={})
            self.assertEqual(cfg.local_skill_roots, ("~/my-skill-bank",))
            self.assertEqual(cfg.port, 4318)  # defaults untouched

            mgr = SkillManager(home_dir=home, code_root=code, global_agents_dir=agents, gemini_dir=gemini)
            discovered = mgr._discover_local_skill_roots([])
            self.assertIn(pathlib.Path(os.path.realpath(str(custom_root))), discovered)

    def test_generic_scan_dirs_custom_domain_rules_and_archived_dir_names(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            code = home / "code"
            gemini = home / ".gemini"
            agents = home / ".agents"
            (gemini / "config").mkdir(parents=True)
            (agents / "skills").mkdir(parents=True)

            # Nested org container `work/team-x/AppOne` (team-x has NO workspace markers -> must NOT become workspace)
            app_one = code / "work" / "team-x" / "AppOne"
            app_one.mkdir(parents=True)
            (app_one / "AGENTS.md").write_text("# AppOne\n", encoding="utf-8")

            # Direct repo `work/DirectRepo` (HAS .git -> becomes workspace; its subdir `src` must NOT become workspace)
            direct_repo = code / "work" / "DirectRepo"
            (direct_repo / ".git").mkdir(parents=True)
            (direct_repo / "src").mkdir(parents=True)

            # Custom archived directory name `legacy_vault`
            vault_ws = code / "person" / "legacy_vault"
            vault_ws.mkdir(parents=True)
            (vault_ws / "AGENTS.md").write_text("# Old\n", encoding="utf-8")

            custom_ws = code / "person" / "lab-alpha"
            custom_ws.mkdir(parents=True)
            (custom_ws / "AGENTS.md").write_text("# Lab\n", encoding="utf-8")

            # Retired legacy-dotfiles fallback must NOT be read when GEMINI.md is absent
            retired_shared = code / "person" / "legacy-dotfiles" / "rules" / "shared.md"
            retired_shared.parent.mkdir(parents=True)
            retired_shared.write_text("# Retired shared.md\n", encoding="utf-8")

            settings_file = home / ".config" / "agent-lens" / "settings.json"
            settings_file.parent.mkdir(parents=True, exist_ok=True)
            settings_file.write_text(
                json.dumps(
                    {
                        "workspaces": {
                            "domainRules": [
                                {"match": "lab-*", "label": "自定义实验空间"},
                                {"match": "work/*", "label": "核心工程仓"},
                            ],
                            "archivedDirNames": ["_archive", "legacy_vault"],
                        },
                        "audit": {
                            "extraDotfileLinks": ["~/.custom-dotrc"],
                            "localPathPrefixes": ["/Users/", "/Volumes/", "/mnt/"],
                        },
                    }
                ),
                encoding="utf-8",
            )

            # Verify legacy-dotfiles fallback is retired
            baseline = scan_global_baseline(home, gemini, agents, code)
            self.assertEqual(baseline["permanentLines"], 0)
            self.assertNotIn("Retired shared.md", baseline["items"][0]["excerpt"])

            workspaces = scan_workspaces(home, code, gemini)
            ws_by_id = {w["id"]: w for w in workspaces}
            self.assertIn("appone", ws_by_id)
            self.assertNotIn("team-x", ws_by_id)
            self.assertIn("directrepo", ws_by_id)
            self.assertNotIn("src", ws_by_id)
            self.assertIn("lab-alpha", ws_by_id)
            self.assertNotIn("legacy_vault", ws_by_id)
            self.assertEqual(ws_by_id["lab-alpha"]["domain"], "自定义实验空间")
            self.assertEqual(ws_by_id["appone"]["domain"], "核心工程仓")

            # Audit respects extraDotfileLinks, custom archivedDirNames, and localPathPrefixes (/Volumes/, /mnt/)
            custom_link = home / ".custom-dotrc"
            os.symlink(str(home / "nonexistent-dotrc-target"), str(custom_link))
            archived_existing = code / "person" / "legacy_vault" / "run.sh"
            archived_existing.write_text("#!/bin/sh\n", encoding="utf-8")
            (gemini / "config" / "config.json").write_text(
                json.dumps(
                    {
                        "userSettings": {
                            "globalPermissionGrants": {
                                "allow": [
                                    f"write_file({archived_existing})",
                                    "command(python3 /Volumes/MissingDrive/tool.py)",
                                    "command(cat /mnt/missing-disk/a.txt)",
                                ]
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )

            findings = run_audit(home_dir=home, code_root=code, global_agents_dir=agents, gemini_dir=gemini, workspaces=workspaces)
            dangling_paths = [f["path"] for f in findings if f["category"] == "dangling_symlink"]
            self.assertIn(str(custom_link), dangling_paths)

            stale_perms = [f for f in findings if f["category"] == "stale_permission"]
            self.assertEqual(len(stale_perms), 3)
            self.assertTrue(any("archived directory" in f["detail"].lower() for f in stale_perms))
            self.assertTrue(any("/Volumes/MissingDrive/tool.py" in f["detail"] for f in stale_perms))
            self.assertTrue(any("/mnt/missing-disk/a.txt" in f["detail"] for f in stale_perms))

            # SkillManager fix allowlist also permits removing configured extraDotfileLinks
            mgr = SkillManager(home_dir=home, code_root=code, global_agents_dir=agents, gemini_dir=gemini)
            st_fix, res_fix = mgr.fix_audit_finding("remove_dangling_symlink", {"path": str(custom_link)}, workspaces)
            self.assertEqual(st_fix, 200)
            self.assertTrue(res_fix["ok"])
            self.assertFalse(custom_link.is_symlink())

    def test_github_token_header_injected_only_for_api_host_and_config_info(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            code = home / "code"
            gemini = home / ".gemini"
            agents = home / ".agents"
            custom_store = home / "my-store"
            custom_backup = home / "my-backups"
            (gemini / "config").mkdir(parents=True)
            (agents / "skills").mkdir(parents=True)
            (code / "person" / "demo-ws").mkdir(parents=True)

            settings_file = home / ".config" / "agent-lens" / "settings.json"
            settings_file.parent.mkdir(parents=True, exist_ok=True)
            settings_file.write_text(
                json.dumps(
                    {
                        "paths": {
                            "storeDir": "~/my-store",
                            "backupRoot": "~/my-backups",
                        },
                        "github": {"apiBase": "https://api.github.com"},
                        "limits": {"previewLines": 2, "maxPreviewLines": 3},
                    }
                ),
                encoding="utf-8",
            )

            seen_requests: list[tuple[str, dict[str, str]]] = []
            skill_md = "---\nname: tok-skill\ndescription: Token test skill\n---\n# Tok\n"
            skill_b64 = base64.b64encode(skill_md.encode("utf-8")).decode("ascii")

            def fake_fetcher(url: str, headers: dict[str, str]) -> tuple[int, bytes, dict[str, str]]:
                seen_requests.append((url, dict(headers)))
                if url.startswith("https://api.github.com/repos/acme/skills/contents"):
                    payload = [
                        {
                            "type": "file",
                            "path": "tok-skill/SKILL.md",
                            "size": len(skill_md),
                            "encoding": "base64",
                            "content": skill_b64,
                            "download_url": "https://raw.githubusercontent.com/acme/skills/main/tok-skill/SKILL.md",
                        },
                        {
                            "type": "file",
                            "path": "tok-skill/helper.txt",
                            "size": 5,
                            "download_url": "https://raw.githubusercontent.com/acme/skills/main/tok-skill/helper.txt",
                        },
                    ]
                    return 200, json.dumps(payload).encode("utf-8"), {}
                if url.startswith("https://api.github.com/repos/acme/skills/commits"):
                    payload = [{"sha": "abc123456", "commit": {"message": "init", "committer": {"date": "2026-11-30T00:00:00Z"}}}]
                    return 200, json.dumps(payload).encode("utf-8"), {}
                if url.startswith("https://raw.githubusercontent.com/"):
                    return 200, b"hello", {}
                return 404, b"", {}

            with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "ghp_secret_unit_test_token"}, clear=False):
                mgr = SkillManager(
                    home_dir=home,
                    code_root=code,
                    global_agents_dir=agents,
                    gemini_dir=gemini,
                    http_fetcher=fake_fetcher,
                )
                self.assertEqual(mgr.store_dir, custom_store)
                self.assertEqual(mgr.backup_root, custom_backup)

                res = mgr.install_skill(
                    raw_source="https://github.com/acme/skills/tree/main/tok-skill",
                    scopes={"global": False, "workspaceIds": [], "subdirs": []},
                    agents=["antigravity"],
                    workspaces=[],
                )
                self.assertTrue(res["ok"], res)

                # Verify Authorization header ONLY sent to api.github.com and NEVER to raw.githubusercontent.com
                api_calls = [hdrs for u, hdrs in seen_requests if "api.github.com" in u]
                raw_calls = [hdrs for u, hdrs in seen_requests if "raw.githubusercontent.com" in u]
                self.assertGreaterEqual(len(api_calls), 2)
                self.assertGreaterEqual(len(raw_calls), 1)
                for hdrs in api_calls:
                    self.assertEqual(hdrs.get("Authorization"), "Bearer ghp_secret_unit_test_token")
                for hdrs in raw_calls:
                    self.assertNotIn("Authorization", hdrs)

                # Verify configInfo in get_manage_inventory and GET /api/manage/inventory
                inv = mgr.get_manage_inventory([], {}, [])
                self.assertIn("configInfo", inv)
                self.assertEqual(
                    inv["configInfo"],
                    {
                        "settingsPath": "~/.config/agent-lens/settings.json",
                        "backupDisplayPath": "~/my-backups",
                        "storeDisplayPath": "~/my-store",
                        "codeRootDisplayPath": "~/code",
                    },
                )

                store = SessionStore(home_dir=home, code_root=code, global_agents_dir=agents, gemini_dir=gemini)
                st, _h, raw_body = dispatch_request("GET", "/api/manage/inventory", store, skill_manager=mgr)
                self.assertEqual(st, 200)
                api_inv = json.loads(raw_body.decode("utf-8"))
                self.assertEqual(api_inv["configInfo"]["backupDisplayPath"], "~/my-backups")
                self.assertEqual(api_inv["configInfo"]["storeDisplayPath"], "~/my-store")

                # Verify server preview_file honors settings.json previewLines / maxPreviewLines
                sample_doc = code / "person" / "demo-ws" / "notes.md"
                sample_doc.write_text("L1\nL2\nL3\nL4\nL5\n", encoding="utf-8")
                st_p, body_p = preview_file(str(sample_doc), store, skill_manager=mgr)
                self.assertEqual(st_p, 200)
                self.assertEqual(body_p["content"], "L1\nL2")
                st_cap, body_cap = preview_file(str(sample_doc), store, max_lines=50, skill_manager=mgr)
                self.assertEqual(st_cap, 200)
                self.assertEqual(body_cap["content"], "L1\nL2\nL3")

    def test_default_domain_rules_and_scanner_labels_are_canonical_english(self) -> None:
        cjk_re = re.compile(r"[\u4e00-\u9fff]")
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            code = home / "code"
            gemini = home / ".gemini"
            agents = home / ".agents"
            (gemini / "config").mkdir(parents=True)
            (agents / "skills").mkdir(parents=True)
            ws = code / "work" / "repo-a"
            ws.mkdir(parents=True)
            (ws / ".git").mkdir(parents=True)
            (ws / ".agents").mkdir(parents=True)
            (ws / ".agents" / "hooks.json").write_text(
                json.dumps({"guard": {"PreToolUse": [{"name": "pre-guard", "command": "echo ok"}]}}),
                encoding="utf-8",
            )
            (agents / "hooks.json").write_text(
                json.dumps({"global": {"Stop": [{"name": "stop-hook", "command": "echo done"}]}}),
                encoding="utf-8",
            )

            cfg = load_settings(home_dir=home, environ={})
            for _pat, label in cfg.domain_rules:
                self.assertIsNone(cjk_re.search(label), f"CJK in default domain rule: {label}")

            workspaces = scan_workspaces(home, code, gemini, settings=cfg)
            self.assertEqual(len(workspaces), 1)
            self.assertEqual(workspaces[0]["domain"], "Engineering Repository")
            self.assertEqual(workspaces[0]["summary"], "No dedicated rules or skills")

            hooks = scan_configured_hooks(home, gemini, ws_path=ws)
            scopes = {h["name"]: h["scopeLabel"] for h in hooks}
            self.assertEqual(scopes.get("stop-hook"), "Global")
            self.assertEqual(scopes.get("pre-guard"), "Workspace")


if __name__ == "__main__":
    unittest.main()
