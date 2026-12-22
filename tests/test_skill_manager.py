#!/usr/bin/env python3
"""Comprehensive hermetic unit tests for `lens_data.skill_manager` and management HTTP APIs."""

from __future__ import annotations

import base64
import io
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.agents_registry import detect_agent_capabilities  # noqa: E402
from lens_data.audit import run_audit  # noqa: E402
from lens_data.config_scanner import iter_skills_from_manifest, scan_global_baseline, scan_workspaces  # noqa: E402
from lens_data.server import dispatch_request, preview_file  # noqa: E402
from lens_data.session_store import SessionStore  # noqa: E402
from lens_data.skill_manager import (  # noqa: E402
    SkillManager,
    clear_git_ignore_cache,
    compute_dir_sha256,
    parse_skill_source,
)


def _setup_env(root: pathlib.Path) -> dict[str, pathlib.Path]:
    home = root / "home"
    code = home / "code"
    agents = home / ".agents"
    gemini = home / ".gemini"
    store_dir = home / ".local" / "share" / "agent-lens" / "skill-store"
    backup_root = home / ".tmp" / "agent-lens-backups"

    (gemini / "config").mkdir(parents=True)
    (agents / "skills").mkdir(parents=True)
    (home / ".claude").mkdir(parents=True)
    # Real-world bridge: ~/.claude/skills -> ../.agents/skills
    os.symlink("../.agents/skills", home / ".claude" / "skills")

    # Read-only 0444 GEMINI.md to test atomic save on read-only rule files
    gemini_md = gemini / "GEMINI.md"
    gemini_md.write_text("# Global Rules\nRule 1\n", encoding="utf-8")
    os.chmod(gemini_md, 0o444)

    # Workspaces: agent-lens (with subdir `web`), learning, and skill-bank source repo
    ws_lens = code / "person" / "agent-lens"
    (ws_lens / "web").mkdir(parents=True)
    (ws_lens / "AGENTS.md").write_text("# Agent Lens Rules\n", encoding="utf-8")
    (ws_lens / "README.md").write_text("# Not a rule file\n", encoding="utf-8")

    ws_learning = code / "learning"
    ws_learning.mkdir(parents=True)

    # Local skill repo with `.git` and an existing symlinked skill so dynamic root discovery finds it!
    local_skills_repo = code / "person" / "my-skills-repo"
    (local_skills_repo / ".git").mkdir(parents=True)
    linked_custom = local_skills_repo / "skills" / "custom-helper"
    linked_custom.mkdir(parents=True)
    (linked_custom / "SKILL.md").write_text(
        "---\nname: custom-helper\ndescription: Personal repo skill\n---\n# Helper\n",
        encoding="utf-8",
    )
    os.symlink(str(linked_custom), str(agents / "skills" / "custom-helper"))

    es_fe = local_skills_repo / "third-party" / "gemini-frontend-design"
    (es_fe / "references").mkdir(parents=True)
    (es_fe / "SKILL.md").write_text(
        "---\nname: gemini-frontend-design\ndescription: Frontend UI craft guidelines\n---\n# Frontend Design\nBody\n",
        encoding="utf-8",
    )
    (es_fe / "references" / "tokens.md").write_text("# Tokens\n", encoding="utf-8")

    return {
        "home": home,
        "code": code,
        "agents": agents,
        "gemini": gemini,
        "store_dir": store_dir,
        "backup_root": backup_root,
        "ws_lens": ws_lens,
        "ws_learning": ws_learning,
        "es_fe": es_fe,
    }


class TestSkillManager(unittest.TestCase):
    def test_parse_skill_source_variants(self) -> None:
        gh_tree = parse_skill_source("https://github.com/google-gemini/demolab/tree/main/skills/gemini-frontend-design")
        self.assertEqual(gh_tree["kind"], "github")
        self.assertEqual(gh_tree["owner"], "google-gemini")
        self.assertEqual(gh_tree["repo"], "demolab")
        self.assertEqual(gh_tree["ref"], "main")
        self.assertEqual(gh_tree["subpath"], "skills/gemini-frontend-design")
        self.assertEqual(gh_tree["suggestedSlug"], "gemini-frontend-design")

        gh_blob = parse_skill_source(
            "https://github.com/google-gemini/demolab/blob/main/skills/gemini-frontend-design/SKILL.md"
        )
        self.assertEqual(gh_blob["kind"], "github")
        self.assertEqual(gh_blob["subpath"], "skills/gemini-frontend-design")
        self.assertEqual(gh_blob["suggestedSlug"], "gemini-frontend-design")

        gh_root = parse_skill_source("https://github.com/acme/my-skill.git")
        self.assertEqual(gh_root["kind"], "github")
        self.assertEqual(gh_root["repo"], "my-skill")
        self.assertEqual(gh_root["subpath"], "")
        self.assertEqual(gh_root["suggestedSlug"], "my-skill")

        with self.assertRaises(ValueError):
            parse_skill_source("https://example.com/not-github/skill")
        with self.assertRaises(ValueError):
            parse_skill_source("")

    def test_github_inspect_install_and_rate_limit_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = _setup_env(pathlib.Path(td))
            skill_md_bytes = (
                "---\nname: gemini-frontend-design\ndescription: High-craft frontend skill\n---\n"
                "# Gemini Frontend Design\nLine 2\n"
            ).encode("utf-8")
            ref_bytes = b"# Companion Reference\n"

            def mock_fetcher(url: str, _headers: dict[str, str]):
                if "api.github.com/repos/google-gemini/demolab/contents/skills/gemini-frontend-design?" in url:
                    return (
                        200,
                        json.dumps(
                            [
                                {
                                    "type": "file",
                                    "name": "SKILL.md",
                                    "path": "skills/gemini-frontend-design/SKILL.md",
                                    "size": len(skill_md_bytes),
                                    "download_url": "https://raw.githubusercontent.com/google-gemini/demolab/main/skills/gemini-frontend-design/SKILL.md",
                                },
                                {
                                    "type": "dir",
                                    "name": "refs",
                                    "path": "skills/gemini-frontend-design/refs",
                                },
                            ]
                        ).encode("utf-8"),
                        {},
                    )
                if "api.github.com/repos/google-gemini/demolab/contents/skills/gemini-frontend-design/refs?" in url:
                    return (
                        200,
                        json.dumps(
                            [
                                {
                                    "type": "file",
                                    "name": "guide.md",
                                    "path": "skills/gemini-frontend-design/refs/guide.md",
                                    "size": len(ref_bytes),
                                    "download_url": "https://raw.githubusercontent.com/google-gemini/demolab/main/skills/gemini-frontend-design/refs/guide.md",
                                }
                            ]
                        ).encode("utf-8"),
                        {},
                    )
                if url.endswith("/SKILL.md"):
                    return 200, skill_md_bytes, {}
                if url.endswith("/guide.md"):
                    return 200, ref_bytes, {}
                return 404, b"{}", {}

            mgr = SkillManager(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
                store_dir=env["store_dir"],
                backup_root=env["backup_root"],
                http_fetcher=mock_fetcher,
            )
            workspaces = scan_workspaces(env["home"], env["code"], env["gemini"])

            gh_url = "https://github.com/google-gemini/demolab/tree/main/skills/gemini-frontend-design"
            insp = mgr.inspect_skill_source(gh_url, workspaces)
            self.assertTrue(insp["ok"])
            self.assertEqual(insp["slug"], "gemini-frontend-design")
            self.assertEqual(insp["sourceKind"], "github")
            self.assertEqual(len(insp["files"]), 2)
            # Detects dynamically discovered local repo duplicate hint with exact line count & matchReason
            dups_by_loc = {d["location"]: d for d in insp["duplicates"]}
            self.assertIn("local-repo", dups_by_loc)
            self.assertEqual(dups_by_loc["local-repo"]["lines"], 6)
            self.assertIn("gemini-frontend-design", dups_by_loc["local-repo"]["matchReason"])
            self.assertFalse((env["store_dir"] / "gemini-frontend-design").exists())

            # Install into isolated store + global (antigravity + claude bridge + codex) + workspace + subdir
            res = mgr.install_skill(
                raw_source=gh_url,
                scopes={
                    "global": True,
                    "workspaceIds": ["agent-lens"],
                    "subdirs": [{"workspaceId": "agent-lens", "relDir": "web"}],
                },
                agents=["antigravity", "claude", "codex"],
                workspaces=workspaces,
                overwrite=False,
            )
            self.assertTrue(res["ok"], res)
            store_path = pathlib.Path(res["storePath"])
            self.assertTrue((store_path / "SKILL.md").is_file())
            self.assertTrue((store_path / "refs" / "guide.md").is_file())
            self.assertTrue((store_path / ".agent-lens-source.json").is_file())

            # Verify ~/.claude/skills bridge symlink remained intact!
            self.assertTrue((env["home"] / ".claude" / "skills").is_symlink())
            self.assertEqual(os.readlink(env["home"] / ".claude" / "skills"), "../.agents/skills")
            self.assertTrue(any("bridge" in n.lower() or "shares" in n.lower() for n in res["skippedNotes"]))

            # Verify Global Antigravity wrote absolute-path skills.json manifest, while Workspace & Subdir materialized managed copies!
            g_manifest = json.loads((env["gemini"] / "config" / "skills.json").read_text(encoding="utf-8"))
            self.assertEqual(g_manifest["entries"][0]["include_only"], ["gemini-frontend-design"])
            self.assertFalse(g_manifest["entries"][0]["path"].startswith("~"))
            self.assertFalse((env["ws_lens"] / ".agents" / "skills.json").exists())

            ws_copy = env["ws_lens"] / ".agents" / "skills" / "gemini-frontend-design"
            sub_copy = env["ws_lens"] / "web" / ".agents" / "skills" / "gemini-frontend-design"
            self.assertTrue(ws_copy.is_dir() and not ws_copy.is_symlink())
            self.assertTrue((ws_copy / ".agent-lens-managed.json").is_file())
            self.assertTrue((ws_copy / "SKILL.md").is_file())
            self.assertTrue(sub_copy.is_dir() and not sub_copy.is_symlink())
            self.assertTrue((sub_copy / ".agent-lens-managed.json").is_file())

            # Verify Claude (via global bridge & workspace .claude/skills) + global Codex symlinks exist
            self.assertTrue((env["agents"] / "skills" / "gemini-frontend-design").is_symlink())
            self.assertTrue((env["home"] / ".codex" / "skills" / "gemini-frontend-design").is_symlink())
            self.assertTrue((env["ws_lens"] / ".claude" / "skills" / "gemini-frontend-design").is_symlink())

            # Previewing canonical skill inside isolated store is allowed
            store = SessionStore(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
            )
            st_prev, bd_prev = preview_file(str(store_path / "SKILL.md"), store, skill_manager=mgr)
            self.assertEqual(st_prev, 200)
            self.assertTrue(bd_prev["ok"])

            # Second install without overwrite fails cleanly; with overwrite creates backup
            res_dup = mgr.install_skill(gh_url, {"global": True}, ["antigravity"], workspaces, overwrite=False)
            self.assertFalse(res_dup["ok"])
            res_ow = mgr.install_skill(gh_url, {"global": True}, ["antigravity"], workspaces, overwrite=True)
            self.assertTrue(res_ow["ok"])
            self.assertTrue(pathlib.Path(res_ow["backupDir"]).is_dir())

            # Rate-limit (403) fallback to raw.githubusercontent.com
            def rate_limit_fetcher(url: str, _headers: dict[str, str]):
                if "api.github.com" in url:
                    return 403, b'{"message":"rate limit"}', {}
                if "raw.githubusercontent.com" in url and url.endswith("/SKILL.md"):
                    return 200, skill_md_bytes, {}
                return 404, b"", {}

            mgr_rl = SkillManager(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
                store_dir=env["store_dir"],
                backup_root=env["backup_root"],
                http_fetcher=rate_limit_fetcher,
            )
            insp_rl = mgr_rl.inspect_skill_source(gh_url, workspaces)
            self.assertTrue(insp_rl["ok"])
            self.assertEqual(insp_rl["slug"], "gemini-frontend-design")

    def test_local_install_toggle_mounts_and_uninstall_preserve_external_repos(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = _setup_env(pathlib.Path(td))
            mgr = SkillManager(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
                store_dir=env["store_dir"],
                backup_root=env["backup_root"],
            )
            workspaces = scan_workspaces(env["home"], env["code"], env["gemini"])

            # Local install: global -> skills.json (absolute path), workspace -> managed copy inside learning/.agents/skills/<slug>
            res = mgr.install_skill(
                raw_source=str(env["es_fe"]),
                scopes={"global": True, "workspaceIds": ["learning"], "subdirs": []},
                agents=["antigravity"],
                workspaces=workspaces,
            )
            self.assertTrue(res["ok"], res)
            canon = res["storePath"]
            g_manifest_p = env["gemini"] / "config" / "skills.json"
            l_copy_dir = env["ws_learning"] / ".agents" / "skills" / "gemini-frontend-design"
            self.assertTrue(g_manifest_p.is_file())
            self.assertTrue(l_copy_dir.is_dir() and not l_copy_dir.is_symlink())
            self.assertTrue((l_copy_dir / ".agent-lens-managed.json").is_file())
            self.assertFalse((env["agents"] / "skills" / "gemini-frontend-design").exists())

            # Toggle OFF all mounts -> global manifest entry & managed workspace copy removed, store intact
            upd = mgr.update_skill_mounts(
                canonical_path=canon,
                slug="gemini-frontend-design",
                scopes={"global": False, "workspaceIds": [], "subdirs": []},
                agents=["antigravity"],
                workspaces=workspaces,
            )
            self.assertTrue(upd["ok"])
            self.assertEqual(len(upd["removedMounts"]), 2)
            self.assertFalse(l_copy_dir.exists())
            self.assertEqual(json.loads(g_manifest_p.read_text(encoding="utf-8"))["entries"], [])
            self.assertTrue((pathlib.Path(canon) / "SKILL.md").is_file())

            baseline = scan_global_baseline(env["home"], env["gemini"], env["agents"], env["code"])
            inv = mgr.get_manage_inventory(workspaces, baseline, [])
            inv_skills = {s["slug"]: s for s in inv["skills"]}
            self.assertIn("gemini-frontend-design", inv_skills)
            self.assertTrue(inv_skills["gemini-frontend-design"]["storeManaged"])
            self.assertEqual(inv_skills["gemini-frontend-design"]["mounts"], [])

            # Uninstall with remove_store=True moves store dir to backup
            uninst = mgr.uninstall_skill(canon, "gemini-frontend-design", remove_store=True, workspaces=workspaces)
            self.assertTrue(uninst["ok"])
            self.assertFalse(pathlib.Path(canon).exists())
            self.assertTrue((pathlib.Path(uninst["backupDir"]) / "uninstalled-gemini-frontend-design" / "SKILL.md").is_file())

            # Uninstall on an external repo skill removes symlinks but NEVER deletes the source repo!
            (env["ws_learning"] / ".agents" / "skills").mkdir(parents=True, exist_ok=True)
            os.symlink(str(env["es_fe"]), str(env["ws_learning"] / ".agents" / "skills" / "gemini-frontend-design"))
            uninst_ext = mgr.uninstall_skill(
                str(env["es_fe"]), "gemini-frontend-design", remove_store=True, workspaces=workspaces
            )
            self.assertTrue(uninst_ext["ok"])
            self.assertFalse((env["ws_learning"] / ".agents" / "skills" / "gemini-frontend-design").exists())
            self.assertTrue((env["es_fe"] / "SKILL.md").is_file())

            # Subdir path traversal rejected
            bad_sub = mgr.install_skill(
                raw_source=str(env["es_fe"]),
                scopes={"global": False, "workspaceIds": [], "subdirs": [{"workspaceId": "agent-lens", "relDir": "../../etc"}]},
                agents=["antigravity"],
                workspaces=workspaces,
            )
            self.assertFalse(bad_sub["ok"])

    def test_rule_save_allowlist_backup_readonly_and_csrf_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = _setup_env(pathlib.Path(td))
            store = SessionStore(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
            )
            mgr = SkillManager(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
                store_dir=env["store_dir"],
                backup_root=env["backup_root"],
            )

            # 1. GET /api/manage/inventory
            st, _hdrs, raw = dispatch_request("GET", "/api/manage/inventory", store, skill_manager=mgr)
            self.assertEqual(st, 200)
            inv = json.loads(raw.decode("utf-8"))
            self.assertEqual(inv["storeDir"], str(env["store_dir"]))
            rule_paths = {r["path"]: r for r in inv["rules"]}
            self.assertIn(str(env["gemini"] / "GEMINI.md"), rule_paths)
            self.assertTrue(rule_paths[str(env["gemini"] / "GEMINI.md")]["readOnlyOnDisk"])
            self.assertIn(str(env["ws_lens"] / "AGENTS.md"), rule_paths)

            # 2. CSRF blocks non-localhost Origin & Host on POST
            for bad_origin, bad_host in (
                ("https://evil.example.com", "127.0.0.1:4318"),
                ("http://localhost.evil.com", "127.0.0.1:4318"),
                ("http://127.0.0.1:5173", "evil.example.com:4318"),
            ):
                st_csrf, _h, b_csrf = dispatch_request(
                    "POST",
                    "/api/rules/save",
                    store,
                    origin=bad_origin,
                    host=bad_host,
                    body=json.dumps({"path": str(env["gemini"] / "GEMINI.md"), "content": "hacked"}).encode("utf-8"),
                    skill_manager=mgr,
                )
                self.assertEqual(st_csrf, 403)
                self.assertEqual(json.loads(b_csrf.decode("utf-8"))["error"], "csrf_origin_forbidden")

            # 3. Allowlisted save on 0444 GEMINI.md succeeds with backup + 0644 permissions
            new_content = "# Global Rules Updated\nRule 1\nRule 2\n"
            st_save, _h, b_save = dispatch_request(
                "POST",
                "/api/rules/save",
                store,
                origin="http://localhost:5173",
                host="127.0.0.1:4318",
                body=json.dumps({"path": str(env["gemini"] / "GEMINI.md"), "content": new_content}).encode("utf-8"),
                skill_manager=mgr,
            )
            self.assertEqual(st_save, 200)
            save_res = json.loads(b_save.decode("utf-8"))
            self.assertTrue(save_res["ok"])
            self.assertEqual(save_res["lines"], 3)
            self.assertTrue(pathlib.Path(save_res["backupPath"]).is_file())
            self.assertEqual((env["gemini"] / "GEMINI.md").read_text(encoding="utf-8"), new_content)
            self.assertEqual(stat.S_IMODE((env["gemini"] / "GEMINI.md").stat().st_mode), 0o644)

            # 4. Non-allowlisted files (README.md, /etc/hosts, traversal) blocked with 403
            for blocked_path in (
                str(env["ws_lens"] / "README.md"),
                "/etc/hosts",
                str(env["ws_lens"]) + "/../outside.md",
            ):
                st_blk, _h, _b = dispatch_request(
                    "POST",
                    "/api/rules/save",
                    store,
                    origin="http://127.0.0.1:4318",
                    host="127.0.0.1:4318",
                    body=json.dumps({"path": blocked_path, "content": "nope"}).encode("utf-8"),
                    skill_manager=mgr,
                )
                self.assertEqual(st_blk, 403, f"Expected 403 for {blocked_path}")

    def test_update_detection_and_atomic_upgrade_for_github_and_local_skills(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = _setup_env(pathlib.Path(td))

            # 1. compute_dir_sha256 ignores sidecar & dotfiles, changes on content edits
            d_hash = env["ws_learning"] / "hash-test"
            d_hash.mkdir()
            (d_hash / "SKILL.md").write_text("# v1\n", encoding="utf-8")
            sha1 = compute_dir_sha256(d_hash)
            (d_hash / ".agent-lens-source.json").write_text('{"source":"x"}\n', encoding="utf-8")
            (d_hash / ".DS_Store").write_bytes(b"\x00\x01")
            self.assertEqual(compute_dir_sha256(d_hash), sha1)
            (d_hash / "SKILL.md").write_text("# v2\n", encoding="utf-8")
            self.assertNotEqual(compute_dir_sha256(d_hash), sha1)

            # 2. Mock GitHub state that advances from v1 -> v2
            state = {
                "sha": "aaa1111222233334444",
                "date": "2026-11-28T10:00:00Z",
                "msg": "Initial frontend skill v1",
                "content": "---\nname: gemini-frontend-design\ndescription: v1\n---\n# v1\nLine 5\n",
            }

            def dynamic_fetcher(url: str, _headers: dict[str, str]):
                if "/commits?" in url:
                    return (
                        200,
                        json.dumps(
                            [
                                {
                                    "sha": state["sha"],
                                    "commit": {
                                        "committer": {"date": state["date"]},
                                        "message": state["msg"],
                                    },
                                }
                            ]
                        ).encode("utf-8"),
                        {},
                    )
                if "/contents/skills/gemini-frontend-design" in url:
                    raw_b = state["content"].encode("utf-8")
                    return (
                        200,
                        json.dumps(
                            [
                                {
                                    "type": "file",
                                    "name": "SKILL.md",
                                    "path": "skills/gemini-frontend-design/SKILL.md",
                                    "size": len(raw_b),
                                    "download_url": "https://raw.githubusercontent.com/google-gemini/demolab/main/skills/gemini-frontend-design/SKILL.md",
                                }
                            ]
                        ).encode("utf-8"),
                        {},
                    )
                if url.endswith("/SKILL.md"):
                    return 200, state["content"].encode("utf-8"), {}
                return 404, b"{}", {}

            store = SessionStore(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
            )
            mgr = SkillManager(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
                store_dir=env["store_dir"],
                backup_root=env["backup_root"],
                http_fetcher=dynamic_fetcher,
            )
            workspaces = scan_workspaces(env["home"], env["code"], env["gemini"])
            gh_url = "https://github.com/google-gemini/demolab/tree/main/skills/gemini-frontend-design"

            # Install v1 + mount into agent-lens via managed workspace copy
            inst = mgr.install_skill(
                raw_source=gh_url,
                scopes={"global": False, "workspaceIds": ["agent-lens"], "subdirs": []},
                agents=["antigravity"],
                workspaces=workspaces,
            )
            self.assertTrue(inst["ok"], inst)
            canon = inst["storePath"]
            ws_copy = env["ws_lens"] / ".agents" / "skills" / "gemini-frontend-design"
            self.assertTrue(ws_copy.is_dir() and not ws_copy.is_symlink())
            self.assertTrue((ws_copy / ".agent-lens-managed.json").is_file())
            self.assertIn("# v1", (ws_copy / "SKILL.md").read_text(encoding="utf-8"))

            # Inventory exposes version fingerprint metadata, unified external origin & canCheckUpdate=True
            baseline = scan_global_baseline(env["home"], env["gemini"], env["agents"], env["code"])
            inv = mgr.get_manage_inventory(workspaces, baseline, [])
            sk_meta = {s["slug"]: s for s in inv["skills"]}["gemini-frontend-design"]
            self.assertEqual(sk_meta["origin"], "external")
            self.assertEqual(sk_meta["originLabel"], "External")
            self.assertEqual(sk_meta["sourceKind"], "github")
            self.assertEqual(sk_meta["remoteCommitSha"], "aaa1111222233334444")
            self.assertTrue(sk_meta["canCheckUpdate"])
            self.assertTrue(bool(sk_meta["contentSha256"]))
            orig_installed_at = sk_meta["installedAt"]

            # Workspace scan ALSO classifies the mounted GitHub skill as external / 外部安装
            ws_after = {w["id"]: w for w in scan_workspaces(env["home"], env["code"], env["gemini"])}
            fe_mount = {m["shortName"]: m for m in ws_after["agent-lens"]["mounts"]}["gemini-frontend-design"]
            self.assertEqual(fe_mount["origin"], "external")
            self.assertEqual(fe_mount["originLabel"], "External")

            # Frontmatter metadata.author / third-party skill also classifies as external / 外部安装
            authored_sk = env["ws_learning"] / ".agents" / "skills" / "authored-ext"
            authored_sk.mkdir(parents=True)
            (authored_sk / "SKILL.md").write_text(
                "---\nname: authored-ext\ndescription: Ext\nmetadata:\n  author: Google\n---\n# Body\n",
                encoding="utf-8",
            )
            ws_after2 = {w["id"]: w for w in scan_workspaces(env["home"], env["code"], env["gemini"])}
            auth_mount = {m["shortName"]: m for m in ws_after2["learning"]["mounts"]}["authored-ext"]
            self.assertEqual(auth_mount["origin"], "external")
            self.assertEqual(auth_mount["originLabel"], "External")

            # Check update while still at v1 -> up_to_date
            st_chk1, _h, raw_chk1 = dispatch_request(
                "POST",
                "/api/skills/check-update",
                store,
                origin="http://localhost:5173",
                host="127.0.0.1:4318",
                body=json.dumps({"checkAll": True}).encode("utf-8"),
                skill_manager=mgr,
            )
            self.assertEqual(st_chk1, 200)
            chk1 = json.loads(raw_chk1.decode("utf-8"))
            self.assertEqual(chk1["results"][0]["status"], "up_to_date")

            # Advance upstream GitHub commit to v2 (more lines)
            state["sha"] = "bbb9999888877776666"
            state["date"] = "2026-11-29T00:50:00Z"
            state["msg"] = "Expand frontend design craft rules to v2"
            state["content"] = (
                "---\nname: gemini-frontend-design\ndescription: v2 expanded\n---\n"
                "# v2\nRule A\nRule B\nRule C\nRule D\n"
            )

            st_chk2, _h, raw_chk2 = dispatch_request(
                "POST",
                "/api/skills/check-update",
                store,
                origin="http://127.0.0.1:4318",
                host="127.0.0.1:4318",
                body=json.dumps({"canonicalPath": canon, "slug": "gemini-frontend-design"}).encode("utf-8"),
                skill_manager=mgr,
            )
            self.assertEqual(st_chk2, 200)
            r2 = json.loads(raw_chk2.decode("utf-8"))["results"][0]
            self.assertEqual(r2["status"], "update_available")
            self.assertEqual(r2["localLines"], 6)
            self.assertEqual(r2["remoteLines"], 9)
            self.assertEqual(r2["remoteCommitSha"], "bbb9999888877776666")
            self.assertIn("Expand frontend design", r2["remoteCommitMessage"])

            # 1-click atomic upgrade via POST /api/skills/update
            st_upd, _h, raw_upd = dispatch_request(
                "POST",
                "/api/skills/update",
                store,
                origin="http://localhost:5173",
                host="127.0.0.1:4318",
                body=json.dumps({"canonicalPath": canon, "slug": "gemini-frontend-design"}).encode("utf-8"),
                skill_manager=mgr,
            )
            self.assertEqual(st_upd, 200)
            upd = json.loads(raw_upd.decode("utf-8"))
            self.assertTrue(upd["ok"])
            self.assertEqual(upd["oldLines"], 6)
            self.assertEqual(upd["newLines"], 9)
            self.assertEqual(upd["remoteCommitSha"], "bbb9999888877776666")
            self.assertTrue((pathlib.Path(upd["backupDir"]) / "update-gemini-frontend-design" / "SKILL.md").is_file())

            # Managed workspace copy was AUTOMATICALLY re-synced to v2 by update_installed_skill!
            self.assertIn(str(ws_copy), upd.get("syncedCopies") or [])
            self.assertIn("# v2", (ws_copy / "SKILL.md").read_text(encoding="utf-8"))
            self.assertIn("# v2", (pathlib.Path(canon) / "SKILL.md").read_text(encoding="utf-8"))

            # Sidecar preserved installedAt and updated commit SHA
            sidecar_after = json.loads((pathlib.Path(canon) / ".agent-lens-source.json").read_text(encoding="utf-8"))
            self.assertEqual(sidecar_after["installedAt"], orig_installed_at)
            self.assertEqual(sidecar_after["remoteCommitSha"], "bbb9999888877776666")

            # Re-checking now reports up_to_date
            chk3 = mgr.check_skill_updates(workspaces, canonical_path=canon, slug="gemini-frontend-design")
            self.assertEqual(chk3["results"][0]["status"], "up_to_date")

            # 3. Local-source check-update & upgrade
            local_src = env["code"] / "person" / "skill-bank" / "third-party" / "local-demo"
            local_src.mkdir(parents=True)
            (local_src / "SKILL.md").write_text("---\nname: local-demo\ndescription: local v1\n---\n# L1\n", encoding="utf-8")
            inst_loc = mgr.install_skill(str(local_src), {"global": False, "workspaceIds": [], "subdirs": []}, ["antigravity"], workspaces)
            self.assertTrue(inst_loc["ok"])
            loc_canon = inst_loc["storePath"]
            self.assertEqual(mgr.check_skill_updates(workspaces, canonical_path=loc_canon)["results"][0]["status"], "up_to_date")
            (local_src / "SKILL.md").write_text("---\nname: local-demo\ndescription: local v2\n---\n# L2\nExtra\n", encoding="utf-8")
            chk_loc = mgr.check_skill_updates(workspaces, canonical_path=loc_canon)["results"][0]
            self.assertEqual(chk_loc["status"], "update_available")
            self.assertEqual(chk_loc["remoteLines"], 6)
            upd_loc = mgr.update_installed_skill(loc_canon, "local-demo", workspaces)
            self.assertTrue(upd_loc["ok"])
            self.assertEqual(mgr.check_skill_updates(workspaces, canonical_path=loc_canon)["results"][0]["status"], "up_to_date")

            # 4. Security: refuse updating non-store external repo & CSRF block
            bad_upd = mgr.update_installed_skill(str(env["es_fe"]), "gemini-frontend-design", workspaces)
            self.assertFalse(bad_upd["ok"])
            st_bad_csrf, _h, _b = dispatch_request(
                "POST",
                "/api/skills/update",
                store,
                origin="https://attacker.example",
                host="127.0.0.1:4318",
                body=json.dumps({"canonicalPath": canon, "slug": "gemini-frontend-design"}).encode("utf-8"),
                skill_manager=mgr,
            )
            self.assertEqual(st_bad_csrf, 403)

    def test_health_fix_all_three_actions_and_security_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = _setup_env(pathlib.Path(td))
            store = SessionStore(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
            )
            mgr = SkillManager(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
                store_dir=env["store_dir"],
                backup_root=env["backup_root"],
            )

            # Seed 3 fixable issues: dangling symlink, stale project JSON, stale permission grant
            dangling = env["agents"] / "skills" / "broken-link"
            os.symlink(str(env["home"] / "missing-target"), str(dangling))

            projects_dir = env["gemini"] / "config" / "projects"
            projects_dir.mkdir(parents=True, exist_ok=True)
            stale_proj = projects_dir / "old-proj.json"
            stale_proj.write_text(
                json.dumps(
                    {
                        "id": "old-proj",
                        "name": "missing-repo",
                        "projectResources": {"resources": [{"folderUri": (env["code"] / "person" / "missing-repo").as_uri()}]},
                    }
                ),
                encoding="utf-8",
            )
            live_proj = projects_dir / "live-proj.json"
            live_proj.write_text(
                json.dumps(
                    {
                        "id": "live-proj",
                        "name": "agent-lens",
                        "projectResources": {"resources": [{"folderUri": env["ws_lens"].as_uri()}]},
                    }
                ),
                encoding="utf-8",
            )

            stale_grant = f"write_file({env['code']}/does-not-exist)"
            kept_grant = "command(chat-cli)"
            cfg_path = env["gemini"] / "config" / "config.json"
            cfg_path.write_text(
                json.dumps({"userSettings": {"globalPermissionGrants": {"allow": [kept_grant, stale_grant]}}}),
                encoding="utf-8",
            )

            # 1. Fix dangling symlink via POST /api/health/fix
            st1, _h, raw1 = dispatch_request(
                "POST",
                "/api/health/fix",
                store,
                origin="http://localhost:5173",
                host="127.0.0.1:4318",
                body=json.dumps({"fixAction": "remove_dangling_symlink", "fixPayload": {"path": str(dangling)}}).encode("utf-8"),
                skill_manager=mgr,
            )
            self.assertEqual(st1, 200)
            res1 = json.loads(raw1.decode("utf-8"))
            self.assertTrue(res1["ok"])
            self.assertFalse(dangling.is_symlink())
            self.assertTrue(pathlib.Path(res1["backupPath"]).is_file())

            # 2. Fix stale project JSON
            st2, _h, raw2 = dispatch_request(
                "POST",
                "/api/health/fix",
                store,
                origin="http://127.0.0.1:4318",
                host="127.0.0.1:4318",
                body=json.dumps({"fixAction": "remove_stale_project", "fixPayload": {"path": str(stale_proj)}}).encode("utf-8"),
                skill_manager=mgr,
            )
            self.assertEqual(st2, 200)
            res2 = json.loads(raw2.decode("utf-8"))
            self.assertTrue(res2["ok"])
            self.assertFalse(stale_proj.exists())
            self.assertTrue(pathlib.Path(res2["backupPath"]).is_file())

            # Refuse to remove a LIVE project!
            st_live, _h, _raw_live = dispatch_request(
                "POST",
                "/api/health/fix",
                store,
                origin="http://127.0.0.1:4318",
                host="127.0.0.1:4318",
                body=json.dumps({"fixAction": "remove_stale_project", "fixPayload": {"path": str(live_proj)}}).encode("utf-8"),
                skill_manager=mgr,
            )
            self.assertEqual(st_live, 400)
            self.assertTrue(live_proj.exists())

            # 3. Fix stale permission grant
            st3, _h, raw3 = dispatch_request(
                "POST",
                "/api/health/fix",
                store,
                origin="http://127.0.0.1:4318",
                host="127.0.0.1:4318",
                body=json.dumps(
                    {
                        "fixAction": "remove_stale_permission",
                        "fixPayload": {"path": str(cfg_path), "grantEntry": stale_grant},
                    }
                ).encode("utf-8"),
                skill_manager=mgr,
            )
            self.assertEqual(st3, 200)
            res3 = json.loads(raw3.decode("utf-8"))
            self.assertTrue(res3["ok"])
            self.assertTrue(pathlib.Path(res3["backupPath"]).is_file())
            updated_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(updated_cfg["userSettings"]["globalPermissionGrants"]["allow"], [kept_grant])

            # 4. Security blocks: arbitrary path + bad CSRF origin
            st_arb, _h, _b = dispatch_request(
                "POST",
                "/api/health/fix",
                store,
                origin="http://127.0.0.1:4318",
                host="127.0.0.1:4318",
                body=json.dumps({"fixAction": "remove_dangling_symlink", "fixPayload": {"path": "/etc/passwd"}}).encode("utf-8"),
                skill_manager=mgr,
            )
            self.assertEqual(st_arb, 403)

            st_csrf, _h, _b = dispatch_request(
                "POST",
                "/api/health/fix",
                store,
                origin="https://evil.example",
                host="127.0.0.1:4318",
                body=json.dumps({"fixAction": "remove_dangling_symlink", "fixPayload": {"path": str(dangling)}}).encode("utf-8"),
                skill_manager=mgr,
            )
            self.assertEqual(st_csrf, 403)

    def test_portable_bundle_export_and_import_across_machines(self) -> None:
        with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2:
            env1 = _setup_env(pathlib.Path(td1))
            env2 = _setup_env(pathlib.Path(td2))
            # Machine 2 does NOT have `learning` cloned (to test graceful skippedWorkspaces!)
            import shutil as _shutil
            _shutil.rmtree(env2["ws_learning"])

            skill_md_bytes = (
                "---\nname: gemini-frontend-design\ndescription: Portable GitHub skill\n---\n# Portable\n"
            ).encode("utf-8")

            def mock_fetcher(url: str, _headers: dict[str, str]):
                if "/commits?" in url:
                    return 200, json.dumps([{"sha": "cafebabe1234", "commit": {"committer": {"date": "2026-11-29T00:00:00Z"}, "message": "init"}}]).encode("utf-8"), {}
                if "/contents/skills/gemini-frontend-design" in url:
                    return (
                        200,
                        json.dumps(
                            [
                                {
                                    "type": "file",
                                    "name": "SKILL.md",
                                    "path": "skills/gemini-frontend-design/SKILL.md",
                                    "size": len(skill_md_bytes),
                                    "download_url": "https://raw.githubusercontent.com/google-gemini/demolab/main/skills/gemini-frontend-design/SKILL.md",
                                }
                            ]
                        ).encode("utf-8"),
                        {},
                    )
                if url.endswith("/SKILL.md"):
                    return 200, skill_md_bytes, {}
                return 404, b"{}", {}

            store1 = SessionStore(home_dir=env1["home"], code_root=env1["code"], global_agents_dir=env1["agents"], gemini_dir=env1["gemini"])
            mgr1 = SkillManager(
                home_dir=env1["home"],
                code_root=env1["code"],
                global_agents_dir=env1["agents"],
                gemini_dir=env1["gemini"],
                store_dir=env1["store_dir"],
                backup_root=env1["backup_root"],
                http_fetcher=mock_fetcher,
            )
            ws1 = scan_workspaces(env1["home"], env1["code"], env1["gemini"])
            gh_url = "https://github.com/google-gemini/demolab/tree/main/skills/gemini-frontend-design"

            # Install portable GitHub skill on Machine 1 across agent-lens + learning + subdir web
            res_inst = mgr1.install_skill(
                raw_source=gh_url,
                scopes={
                    "global": False,
                    "workspaceIds": ["agent-lens", "learning"],
                    "subdirs": [{"workspaceId": "agent-lens", "relDir": "web"}],
                },
                agents=["antigravity"],
                workspaces=ws1,
            )
            self.assertTrue(res_inst["ok"], res_inst)

            # Export bundle via GET /api/bundle/export
            st_exp, _h, raw_exp = dispatch_request("GET", "/api/bundle/export", store1, skill_manager=mgr1)
            self.assertEqual(st_exp, 200)
            exp = json.loads(raw_exp.decode("utf-8"))
            self.assertTrue(exp["ok"])
            self.assertEqual(exp["filename"], "agent-lens-bundle.json")
            self.assertEqual(exp["portableCount"], 1)
            self.assertGreaterEqual(exp["linkedCount"], 1)
            bundle = exp["bundle"]
            self.assertEqual(bundle["kind"], "agent-lens-bundle")
            self.assertEqual(bundle["schemaVersion"], 1)
            # Zero machine-specific home paths in portable skills[]
            self.assertNotIn(str(env1["home"]), json.dumps(bundle["skills"]))

            # Import onto Machine 2 (dryRun=True first)
            store2 = SessionStore(home_dir=env2["home"], code_root=env2["code"], global_agents_dir=env2["agents"], gemini_dir=env2["gemini"])
            mgr2 = SkillManager(
                home_dir=env2["home"],
                code_root=env2["code"],
                global_agents_dir=env2["agents"],
                gemini_dir=env2["gemini"],
                store_dir=env2["store_dir"],
                backup_root=env2["backup_root"],
                http_fetcher=mock_fetcher,
            )

            st_dry, _h, raw_dry = dispatch_request(
                "POST",
                "/api/bundle/import",
                store2,
                origin="http://localhost:5173",
                host="127.0.0.1:4318",
                body=json.dumps({"bundle": bundle, "dryRun": True}).encode("utf-8"),
                skill_manager=mgr2,
            )
            self.assertEqual(st_dry, 200)
            dry = json.loads(raw_dry.decode("utf-8"))
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["dryRun"])
            self.assertEqual(dry["plan"][0]["status"], "will_install")
            self.assertIn("agent-lens", dry["plan"][0]["matchedWorkspaces"])
            self.assertIn("learning", dry["skippedWorkspaces"])
            self.assertFalse((env2["store_dir"] / "gemini-frontend-design").exists())

            # Real import (dryRun=False) on Machine 2
            st_imp, _h, raw_imp = dispatch_request(
                "POST",
                "/api/bundle/import",
                store2,
                origin="http://127.0.0.1:4318",
                host="127.0.0.1:4318",
                body=json.dumps({"bundle": bundle, "dryRun": False}).encode("utf-8"),
                skill_manager=mgr2,
            )
            self.assertEqual(st_imp, 200)
            imp = json.loads(raw_imp.decode("utf-8"))
            self.assertTrue(imp["ok"])
            self.assertEqual(imp["installed"], ["gemini-frontend-design"])
            self.assertIn("learning", imp["skippedWorkspaces"])
            self.assertTrue((env2["store_dir"] / "gemini-frontend-design" / "SKILL.md").is_file())
            ws2_copy = env2["ws_lens"] / ".agents" / "skills" / "gemini-frontend-design"
            sub2_copy = env2["ws_lens"] / "web" / ".agents" / "skills" / "gemini-frontend-design"
            self.assertTrue(ws2_copy.is_dir() and not ws2_copy.is_symlink())
            self.assertTrue((ws2_copy / ".agent-lens-managed.json").is_file())
            self.assertTrue(sub2_copy.is_dir() and not sub2_copy.is_symlink())
            self.assertTrue((sub2_copy / ".agent-lens-managed.json").is_file())

            # Second import without overwrite skips store reinstall cleanly
            st_imp2, _h, raw_imp2 = dispatch_request(
                "POST",
                "/api/bundle/import",
                store2,
                origin="http://127.0.0.1:4318",
                host="127.0.0.1:4318",
                body=json.dumps({"bundle": bundle, "dryRun": False, "overwrite": False}).encode("utf-8"),
                skill_manager=mgr2,
            )
            self.assertEqual(st_imp2, 200)
            imp2 = json.loads(raw_imp2.decode("utf-8"))
            self.assertEqual(imp2["skipped"], ["gemini-frontend-design"])

    def test_skills_json_manifest_filtering_and_symlink_migration_fix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = _setup_env(pathlib.Path(td))
            store = SessionStore(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
            )
            mgr = SkillManager(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
                store_dir=env["store_dir"],
                backup_root=env["backup_root"],
            )

            # 1. Populate isolated store with 3 skills; enable ONLY 1 via include_only and test exclude
            for name in ("alpha-skill", "beta-skill", "gamma-skip"):
                d = env["store_dir"] / name
                d.mkdir(parents=True)
                (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {name}\n---\n# {name}\n", encoding="utf-8")

            ws_manifest = env["ws_lens"] / ".agents" / "skills.json"
            ws_manifest.parent.mkdir(parents=True, exist_ok=True)
            ws_manifest.write_text(
                json.dumps(
                    {
                        "entries": [
                            {
                                "path": str(env["store_dir"]),
                                "include_only": ["alpha-skill", "gamma-.*"],
                                "exclude": ["gamma-skip"],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            found = iter_skills_from_manifest(ws_manifest, ws_manifest.parent, env["home"])
            self.assertEqual([slug for slug, _p, _m in found], ["alpha-skill"])

            ws_map = {w["id"]: w for w in scan_workspaces(env["home"], env["code"], env["gemini"])}
            ws_skill_names = [m["shortName"] for m in ws_map["agent-lens"]["mounts"] if m["kind"] == "skill"]
            self.assertEqual(ws_skill_names, ["alpha-skill"])

            # 2. Seed a legacy workspace symlink (ignored by Antigravity) & verify audit detects BOTH workspace + global symlinks
            legacy_ws_sym = env["ws_learning"] / ".agents" / "skills" / "beta-skill"
            legacy_ws_sym.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(str(env["store_dir"] / "beta-skill"), str(legacy_ws_sym))

            findings = run_audit(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
            )
            sym_findings = [f for f in findings if f["category"] == "symlink_skill_ignored"]
            self.assertEqual(len(sym_findings), 2)  # custom-helper (global) + beta-skill (learning)

            # 3. Verify finding["path"] points to SKILL.md (HTTP 200 on /api/preview!) then run 1-click fix on BOTH findings
            for sf in sym_findings:
                self.assertTrue(sf["path"].endswith("/SKILL.md"))
                st_prev, bd_prev = preview_file(sf["path"], store, skill_manager=mgr)
                self.assertEqual(st_prev, 200, bd_prev)
                self.assertTrue(bd_prev["ok"])
                self.assertTrue(sf["fixable"])
                self.assertEqual(sf["fixAction"], "migrate_skill_symlink_to_manifest")
                st, _h, raw = dispatch_request(
                    "POST",
                    "/api/health/fix",
                    store,
                    origin="http://127.0.0.1:4318",
                    host="127.0.0.1:4318",
                    body=json.dumps({"fixAction": sf["fixAction"], "fixPayload": sf["fixPayload"]}).encode("utf-8"),
                    skill_manager=mgr,
                )
                self.assertEqual(st, 200, raw.decode("utf-8"))
                self.assertTrue(json.loads(raw.decode("utf-8"))["ok"])

            # Workspace symlink was converted into a managed copy inside learning/.agents/skills/beta-skill!
            self.assertTrue(legacy_ws_sym.is_dir() and not legacy_ws_sym.is_symlink())
            self.assertTrue((legacy_ws_sym / ".agent-lens-managed.json").is_file())
            self.assertTrue((legacy_ws_sym / "SKILL.md").is_file())

            # Global symlink stayed intact because ~/.claude/skills bridges to ~/.agents/skills, AND global skills.json now declares it!
            self.assertTrue((env["agents"] / "skills" / "custom-helper").is_symlink())
            g_manifest = json.loads((env["gemini"] / "config" / "skills.json").read_text(encoding="utf-8"))
            self.assertTrue(any("custom-helper" in (e.get("include_only") or []) for e in g_manifest["entries"] if isinstance(e, dict)))

            # Re-running audit reports ZERO symlink_skill_ignored findings!
            findings_after = run_audit(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
            )
            self.assertEqual([f for f in findings_after if f["category"] == "symlink_skill_ignored"], [])

            # Inventory merges managed copy back to canonical store skill with viaCopy=True (zero duplicate rows!)
            ws_final = scan_workspaces(env["home"], env["code"], env["gemini"])
            inv = mgr.get_manage_inventory(ws_final, {}, findings_after)
            beta_matches = [s for s in inv["skills"] if s["slug"] == "beta-skill"]
            self.assertEqual(len(beta_matches), 1)
            self.assertTrue(any(m.get("viaCopy") and m.get("agent") == "antigravity" for m in beta_matches[0]["mounts"]))

            # 4. Test manifest_path_error detection:
            # (a) Global skills.json with `~` path -> fixable 1-click fix_manifest_tilde_path
            # (b) Workspace skills.json escaping workspace root -> non-fixable warn
            g_manifest_p = env["gemini"] / "config" / "skills.json"
            g_manifest_p.write_text(json.dumps({"entries": [{"path": "~/.agents/skills"}]}), encoding="utf-8")
            findings_m = run_audit(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
            )
            m_errs = [f for f in findings_m if f["category"] == "manifest_path_error"]
            self.assertEqual(len(m_errs), 2)  # 1 global tilde + 1 escaping agent-lens/.agents/skills.json
            tilde_err = [f for f in m_errs if f["fixable"]][0]
            escape_err = [f for f in m_errs if not f["fixable"]][0]
            self.assertEqual(tilde_err["fixAction"], "fix_manifest_tilde_path")
            self.assertIn("escapes workspace root", escape_err["detail"])

            st_fix, _h, raw_fix = dispatch_request(
                "POST",
                "/api/health/fix",
                store,
                origin="http://127.0.0.1:4318",
                host="127.0.0.1:4318",
                body=json.dumps({"fixAction": tilde_err["fixAction"], "fixPayload": tilde_err["fixPayload"]}).encode("utf-8"),
                skill_manager=mgr,
            )
            self.assertEqual(st_fix, 200, raw_fix.decode("utf-8"))
            fix_res = json.loads(raw_fix.decode("utf-8"))
            self.assertTrue(fix_res["ok"])
            self.assertTrue(pathlib.Path(fix_res["backupPath"]).is_file())
            g_fixed = json.loads(g_manifest_p.read_text(encoding="utf-8"))
            self.assertEqual(g_fixed["entries"][0]["path"], str(env["home"] / ".agents" / "skills"))

    def test_managed_copy_drift_detection_sync_and_git_info_exclude(self) -> None:
        old_git_global = os.environ.get("GIT_CONFIG_GLOBAL")
        old_git_nosys = os.environ.get("GIT_CONFIG_NOSYSTEM")
        os.environ["GIT_CONFIG_GLOBAL"] = "/dev/null"
        os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
        try:
            with tempfile.TemporaryDirectory() as td:
                env = _setup_env(pathlib.Path(td))
                store = SessionStore(
                    home_dir=env["home"],
                    code_root=env["code"],
                    global_agents_dir=env["agents"],
                    gemini_dir=env["gemini"],
                )
                mgr = SkillManager(
                    home_dir=env["home"],
                    code_root=env["code"],
                    global_agents_dir=env["agents"],
                    gemini_dir=env["gemini"],
                )

                # Initialize a real git repo in learning with a tracked sibling skill under .agents/skills/
                ws_learning = env["ws_learning"]
                subprocess.run(["git", "-C", str(ws_learning), "init", "-q"], check=True)
                subprocess.run(["git", "-C", str(ws_learning), "config", "user.email", "test@example.com"], check=True)
                subprocess.run(["git", "-C", str(ws_learning), "config", "user.name", "Tester"], check=True)
                tracked_sk = ws_learning / ".agents" / "skills" / "tracked-team-skill"
                tracked_sk.mkdir(parents=True)
                (tracked_sk / "SKILL.md").write_text("# team skill\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(ws_learning), "add", ".agents/skills/tracked-team-skill/SKILL.md"], check=True)
                subprocess.run(["git", "-C", str(ws_learning), "commit", "-q", "-m", "init"], check=True)

                # Create a local multi-file skill source with SKILL.md + scripts/helper.py
                local_src = env["code"] / "person" / "skill-bank" / "skills" / "generic" / "cloud-doc-sync"
                (local_src / "scripts").mkdir(parents=True)
                (local_src / "SKILL.md").write_text("---\nname: cloud-doc-sync\ndescription: sync docs\n---\n# v1\n", encoding="utf-8")
                (local_src / "scripts" / "helper.py").write_text("print('v1')\n", encoding="utf-8")

                workspaces = scan_workspaces(env["home"], env["code"], env["gemini"])

                # 1. Inventory reports learning as Git repo with agentsIgnored=False
                inv0 = mgr.get_manage_inventory(workspaces, {}, [])
                ws_ref = next(w for w in inv0["workspaces"] if w["id"] == "learning")
                self.assertTrue(ws_ref["isGitRepo"])
                self.assertFalse(ws_ref["agentsIgnored"])

                # 2. Install without excludeInGitInfo -> warns about unignored mount
                inst = mgr.install_skill(
                    raw_source=str(local_src),
                    scopes={"global": False, "workspaceIds": ["learning"], "subdirs": []},
                    agents=["antigravity"],
                    workspaces=workspaces,
                    exclude_in_git_info=False,
                )
                self.assertTrue(inst["ok"], inst)
                self.assertEqual(inst["gitExcludeApplied"], [])
                self.assertEqual(len(inst["gitUnignoredWarnings"]), 1)
                self.assertEqual(inst["gitUnignoredWarnings"][0]["workspaceId"], "learning")

                # 3. Export bundle uses local-directory managed wording without leaking local paths
                exp = mgr.export_bundle(workspaces)
                linked = next(x for x in exp["bundle"]["linkedLocalSkills"] if x["slug"] == "cloud-doc-sync")
                self.assertIn("Imported from a local directory", linked["note"])
                self.assertNotIn("/Users/", linked["note"])
                self.assertNotIn("skill-bank", linked["note"])

                # 4. Locally modify workspace copy -> detected as local_modified AND NOT clobbered by excludeInGitInfo mount update!
                ws_helper = ws_learning / ".agents" / "skills" / "cloud-doc-sync" / "scripts" / "helper.py"
                ws_helper.write_text("print('local-edit')\n", encoding="utf-8")
                inv_loc = mgr.get_manage_inventory(workspaces, {}, [])
                sk_loc = next(s for s in inv_loc["skills"] if s["slug"] == "cloud-doc-sync")
                self.assertEqual(sk_loc["driftedCopyCount"], 1)
                self.assertEqual(sk_loc["localModifiedCopyCount"], 1)
                self.assertTrue(any(m.get("copyDriftKind") == "local_modified" for m in sk_loc["mounts"]))

                upd_m = mgr.update_skill_mounts(
                    canonical_path=inst["storePath"],
                    slug="cloud-doc-sync",
                    scopes={"global": False, "workspaceIds": ["learning"], "subdirs": []},
                    agents=["antigravity"],
                    workspaces=workspaces,
                    exclude_in_git_info=True,
                )
                self.assertTrue(upd_m["ok"], upd_m)
                self.assertEqual(upd_m["gitExcludeApplied"], ["learning"])
                self.assertEqual(upd_m["gitUnignoredWarnings"], [])
                self.assertTrue(any("Preserved locally modified workspace copy" in n for n in upd_m["skippedNotes"]))
                # Local edit was preserved (not clobbered when applying git exclude!)
                self.assertEqual(ws_helper.read_text(encoding="utf-8"), "print('local-edit')\n")
                self.assertFalse((ws_learning / ".gitignore").exists())
                # Exact root-anchored rule written (NOT blanket .agents/), so sibling tracked/new team skills remain trackable
                excl_text = (ws_learning / ".git" / "info" / "exclude").read_text(encoding="utf-8")
                self.assertIn("/.agents/skills/cloud-doc-sync/", excl_text)
                self.assertNotIn("\n.agents/\n", excl_text)
                chk_sibling = subprocess.run(
                    ["git", "-C", str(ws_learning), "check-ignore", "-q", ".agents/skills/tracked-team-skill/NEW.md"],
                    check=False,
                )
                self.assertNotEqual(chk_sibling.returncode, 0)

                # 5. Direct edit in skill-store + POST /api/skills/sync-copies -> backs up old local copy & syncs cleanly without clobbering updatedAt
                store_dir = pathlib.Path(inst["storePath"])
                old_updated_at = json.loads((store_dir / ".agent-lens-source.json").read_text(encoding="utf-8"))["updatedAt"]
                (store_dir / "scripts" / "helper.py").write_text("print('v2-store')\n", encoding="utf-8")

                st_sync, _h, raw_sync = dispatch_request(
                    "POST",
                    "/api/skills/sync-copies",
                    store,
                    origin="http://127.0.0.1:4318",
                    host="127.0.0.1:4318",
                    body=json.dumps({"canonicalPath": inst["storePath"], "slug": "cloud-doc-sync"}).encode("utf-8"),
                    skill_manager=mgr,
                )
                self.assertEqual(st_sync, 200, raw_sync.decode("utf-8"))
                sync_res = json.loads(raw_sync.decode("utf-8"))
                self.assertTrue(sync_res["ok"])
                self.assertEqual(len(sync_res["syncedCopies"]), 1)
                self.assertTrue(sync_res["backupDir"] and pathlib.Path(sync_res["backupDir"]).is_dir())
                # Backup contains the preserved local edit!
                backed_helpers = list(pathlib.Path(sync_res["backupDir"]).rglob("helper.py"))
                self.assertEqual(len(backed_helpers), 1)
                self.assertEqual(backed_helpers[0].read_text(encoding="utf-8"), "print('local-edit')\n")
                # Workspace copy updated to store version & upstream updatedAt untouched
                self.assertEqual(ws_helper.read_text(encoding="utf-8"), "print('v2-store')\n")
                new_updated_at = json.loads((store_dir / ".agent-lens-source.json").read_text(encoding="utf-8"))["updatedAt"]
                self.assertEqual(new_updated_at, old_updated_at)

                inv_clean = mgr.get_manage_inventory(workspaces, {}, [])
                sk_clean = next(s for s in inv_clean["skills"] if s["slug"] == "cloud-doc-sync")
                self.assertEqual(sk_clean["driftedCopyCount"], 0)
                self.assertEqual(sk_clean["localModifiedCopyCount"], 0)
        finally:
            if old_git_global is None:
                os.environ.pop("GIT_CONFIG_GLOBAL", None)
            else:
                os.environ["GIT_CONFIG_GLOBAL"] = old_git_global
            if old_git_nosys is None:
                os.environ.pop("GIT_CONFIG_NOSYSTEM", None)
            else:
                os.environ["GIT_CONFIG_NOSYSTEM"] = old_git_nosys

    def test_universal_source_parsing_shorthand_urls_and_errors(self) -> None:
        # 1. GitHub shorthand owner/repo and owner/repo@ref
        sh1 = parse_skill_source("acme-org/awesome-skills")
        self.assertEqual(sh1["kind"], "github")
        self.assertEqual(sh1["owner"], "acme-org")
        self.assertEqual(sh1["repo"], "awesome-skills")
        self.assertEqual(sh1["ref"], "")
        self.assertEqual(sh1["normalizedSource"], "https://github.com/acme-org/awesome-skills")

        sh2 = parse_skill_source("acme-org/awesome-skills@release/v2.1")
        self.assertEqual(sh2["kind"], "github")
        self.assertEqual(sh2["ref"], "release/v2.1")
        self.assertEqual(sh2["normalizedSource"], "https://github.com/acme-org/awesome-skills/tree/release/v2.1")

        # 2. GitHub blob SKILL.markdown strips filename to parent dir
        gh_md = parse_skill_source("https://www.github.com/acme/repo/blob/main/skills/writer/SKILL.markdown")
        self.assertEqual(gh_md["kind"], "github")
        self.assertEqual(gh_md["subpath"], "skills/writer")
        self.assertEqual(gh_md["suggestedSlug"], "writer")

        # 3. GitHub archive & release .zip URLs route as remote zip URL
        gh_arch = parse_skill_source("https://github.com/acme/repo/archive/refs/heads/main.zip")
        self.assertEqual(gh_arch["kind"], "url")
        self.assertEqual(gh_arch["urlType"], "zip")
        gh_rel = parse_skill_source("https://github.com/acme/repo/releases/download/v1.0/my-pack.ZIP?dl=1")
        self.assertEqual(gh_rel["kind"], "url")
        self.assertEqual(gh_rel["urlType"], "zip")
        self.assertEqual(gh_rel["suggestedSlug"], "my-pack")

        # 4. Generic direct markdown & zip URLs
        raw_md = parse_skill_source("https://raw.githubusercontent.com/acme/repo/main/skills/helper/SKILL.md")
        self.assertEqual(raw_md["kind"], "url")
        self.assertEqual(raw_md["urlType"], "markdown")
        self.assertEqual(raw_md["suggestedSlug"], "helper")

        gl_md = parse_skill_source("https://gitlab.com/team/proj/-/raw/main/my-tool.markdown")
        self.assertEqual(gl_md["kind"], "url")
        self.assertEqual(gl_md["urlType"], "markdown")
        self.assertEqual(gl_md["suggestedSlug"], "my-tool")

        # 5. Reject non-http(s) URL schemes
        for bad_scheme in ("file:///etc/passwd", "ftp://example.com/skill.zip", "javascript:alert(1)"):
            with self.assertRaises(ValueError):
                parse_skill_source(bad_scheme)

        # 6. Excluded prefixes never match GitHub shorthand; bare unknown string gives exact friendly English hint
        for bad_local in ("./acme/repo", "../acme/repo", "~/acme/repo", "/acme/repo", "unknown-bare-skill"):
            with self.assertRaises(ValueError) as ctx:
                parse_skill_source(bad_local)
            self.assertIn(f"Local path not found: {bad_local}", str(ctx.exception))
            self.assertIn("Paste a GitHub URL, owner/repo, direct URL (.md/.markdown/.zip), local path, or upload/drop a file.", str(ctx.exception))

        # 7. Existing local path matching owner/repo shape takes precedence over GitHub shorthand
        with tempfile.TemporaryDirectory() as td:
            old_cwd = os.getcwd()
            try:
                os.chdir(td)
                local_dir = pathlib.Path(td) / "localorg" / "localrepo"
                local_dir.mkdir(parents=True)
                (local_dir / "SKILL.md").write_text("# Local\n", encoding="utf-8")
                parsed_local = parse_skill_source("localorg/localrepo")
                self.assertEqual(parsed_local["kind"], "local")
                self.assertEqual(parsed_local["localKind"], "dir")
            finally:
                os.chdir(old_cwd)

    def test_github_trees_api_multi_skill_auto_locate_and_markdown_normalization(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = _setup_env(pathlib.Path(td))
            workspaces = scan_workspaces(env["home"], env["code"], env["gemini"])

            # A) Single nested skill auto-located via Git Trees API + SKILL.markdown normalized to SKILL.md
            single_md = b"---\nname: solo-writer\ndescription: Solo nested skill\n---\n# Solo\nBody\n"
            helper_py = b"print('ok')\n"

            def single_nested_fetcher(url: str, _headers: dict[str, str]):
                if "/git/trees/HEAD?recursive=1" in url:
                    return (
                        200,
                        json.dumps(
                            {
                                "tree": [
                                    {"type": "blob", "path": "README.md", "size": 10},
                                    {"type": "blob", "path": "skills/solo-writer/SKILL.markdown", "size": len(single_md)},
                                    {"type": "blob", "path": "skills/solo-writer/scripts/run.py", "size": len(helper_py)},
                                ]
                            }
                        ).encode("utf-8"),
                        {},
                    )
                if url.endswith("/repos/acme/solo-repo"):
                    return 200, json.dumps({"default_branch": "main"}).encode("utf-8"), {}
                if "raw.githubusercontent.com/acme/solo-repo/" in url and url.endswith("/skills/solo-writer/SKILL.markdown"):
                    return 200, single_md, {}
                if "raw.githubusercontent.com/acme/solo-repo/" in url and url.endswith("/skills/solo-writer/scripts/run.py"):
                    return 200, helper_py, {}
                if "/commits?" in url:
                    return 200, json.dumps([{"sha": "deadbeef01", "commit": {"committer": {"date": "2026-11-30T00:00:00Z"}, "message": "solo"}}]).encode("utf-8"), {}
                return 404, b"{}", {}

            mgr_solo = SkillManager(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
                store_dir=env["store_dir"],
                backup_root=env["backup_root"],
                http_fetcher=single_nested_fetcher,
            )
            insp_solo = mgr_solo.inspect_skill_source("acme/solo-repo", workspaces)
            self.assertTrue(insp_solo["ok"], insp_solo)
            self.assertEqual(insp_solo["mode"], "single")
            self.assertEqual(insp_solo["slug"], "solo-writer")
            self.assertEqual(insp_solo["selectedSubpath"], "skills/solo-writer")
            self.assertEqual(insp_solo["normalizedSource"], "https://github.com/acme/solo-repo/tree/main/skills/solo-writer")
            self.assertIn("skills/solo-writer", insp_solo.get("hint", ""))
            self.assertIn("SKILL.md", [f["path"] for f in insp_solo["files"]])

            inst_solo = mgr_solo.install_skill("acme/solo-repo", {"global": True}, ["antigravity"], workspaces)
            self.assertTrue(inst_solo["ok"], inst_solo)
            solo_dir = pathlib.Path(inst_solo["storePath"])
            self.assertTrue((solo_dir / "SKILL.md").is_file())
            self.assertFalse((solo_dir / "SKILL.markdown").exists())
            self.assertTrue((solo_dir / "scripts" / "run.py").is_file())
            solo_sc = json.loads((solo_dir / ".agent-lens-source.json").read_text(encoding="utf-8"))
            self.assertEqual(solo_sc["kind"], "github")
            self.assertEqual(solo_sc["owner"], "acme")
            self.assertEqual(solo_sc["repo"], "solo-repo")
            self.assertEqual(solo_sc["subpath"], "skills/solo-writer")
            self.assertEqual(solo_sc["source"], "https://github.com/acme/solo-repo/tree/main/skills/solo-writer")

            # B) Multi-skill repo with 6 skills -> collection mode, defaultSelectAll=False; <= 5 -> True
            skill_bodies = {
                f"skills/sk-{i}/SKILL.md": f"---\nname: sk-{i}\ndescription: Skill {i} desc\n---\n# Skill {i}\n".encode("utf-8")
                for i in range(1, 7)
            }

            def multi_gh_fetcher(url: str, _headers: dict[str, str]):
                if "/git/trees/v2?recursive=1" in url:
                    return (
                        200,
                        json.dumps(
                            {
                                "tree": [
                                    {"type": "blob", "path": p, "size": len(b)}
                                    for p, b in skill_bodies.items()
                                ]
                                + [{"type": "blob", "path": "a/b/c/d/too-deep/SKILL.md", "size": 10}]
                            }
                        ).encode("utf-8"),
                        {},
                    )
                for p, b in skill_bodies.items():
                    if url.endswith("/" + p):
                        return 200, b, {}
                if "/commits?" in url:
                    return 200, json.dumps([{"sha": "feedface99", "commit": {"committer": {"date": "2026-11-30T01:00:00Z"}, "message": "batch"}}]).encode("utf-8"), {}
                return 404, b"{}", {}

            mgr_multi = SkillManager(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
                store_dir=env["store_dir"],
                backup_root=env["backup_root"],
                http_fetcher=multi_gh_fetcher,
            )
            insp_multi = mgr_multi.inspect_skill_source("acme/pack@v2", workspaces)
            self.assertTrue(insp_multi["ok"], insp_multi)
            self.assertEqual(insp_multi["mode"], "collection")
            self.assertEqual(len(insp_multi["candidates"]), 6)
            self.assertFalse(insp_multi["defaultSelectAll"])
            self.assertEqual(
                insp_multi["candidates"][0]["installSource"],
                "https://github.com/acme/pack/tree/v2/skills/sk-1",
            )

            # Batch install 2 selected subpaths from collection
            batch_res = mgr_multi.install_skill(
                raw_source="acme/pack@v2",
                scopes={"global": True, "workspaceIds": [], "subdirs": []},
                agents=["antigravity"],
                workspaces=workspaces,
                selected_subpaths=["skills/sk-1", "skills/sk-3"],
            )
            self.assertTrue(batch_res["ok"], batch_res)
            self.assertTrue(batch_res["batch"])
            self.assertEqual(batch_res["installedSlugs"], ["sk-1", "sk-3"])
            self.assertEqual(len(batch_res["results"]), 2)
            self.assertEqual(batch_res["errors"], [])
            sc1 = json.loads((env["store_dir"] / "sk-1" / ".agent-lens-source.json").read_text(encoding="utf-8"))
            self.assertEqual(sc1["kind"], "github")
            self.assertEqual(sc1["ref"], "v2")
            self.assertEqual(sc1["subpath"], "skills/sk-1")
            self.assertEqual(sc1["source"], "https://github.com/acme/pack/tree/v2/skills/sk-1")

    def test_direct_urls_auth_errors_and_remote_zip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = _setup_env(pathlib.Path(td))
            workspaces = scan_workspaces(env["home"], env["code"], env["gemini"])

            # Build an in-memory remote .zip with wrapper dir & 2 skills
            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w") as zf:
                zf.writestr("bundle-main/skills/alpha/SKILL.md", "---\nname: alpha\ndescription: Alpha remote\n---\n# Alpha\n")
                zf.writestr("bundle-main/skills/beta/SKILL.markdown", "# Beta Heading\nFirst body line for beta.\n")
            remote_zip_bytes = zbuf.getvalue()
            raw_md_bytes = b"# Quick Note Helper\nHelps organize daily notes cleanly.\n"

            def url_fetcher(url: str, _headers: dict[str, str]):
                if url == "https://cdn.example.com/private/SKILL.md":
                    return 401, b"Unauthorized", {}
                if url == "https://cdn.example.com/forbidden/pack.zip":
                    return 403, b"Forbidden", {}
                if url == "https://raw.githubusercontent.com/org/repo/main/docs/note-helper.markdown":
                    return 200, raw_md_bytes, {}
                if url == "https://github.com/org/repo/archive/refs/heads/main.zip":
                    return 200, remote_zip_bytes, {}
                return 404, b"Not Found", {}

            mgr = SkillManager(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
                store_dir=env["store_dir"],
                backup_root=env["backup_root"],
                http_fetcher=url_fetcher,
            )

            # 401 / 403 return friendly English upload hint
            for auth_url in ("https://cdn.example.com/private/SKILL.md", "https://cdn.example.com/forbidden/pack.zip"):
                err_insp = mgr.inspect_skill_source(auth_url, workspaces)
                self.assertFalse(err_insp["ok"])
                self.assertIn("HTTP 401/403", err_insp["error"])
                self.assertIn("choose the file", err_insp["error"])

            # Standalone remote markdown without frontmatter derives heading/desc/slug and normalizes to SKILL.md
            md_url = "https://raw.githubusercontent.com/org/repo/main/docs/note-helper.markdown"
            md_insp = mgr.inspect_skill_source(md_url, workspaces)
            self.assertTrue(md_insp["ok"], md_insp)
            self.assertEqual(md_insp["mode"], "single")
            self.assertEqual(md_insp["sourceKind"], "url")
            self.assertEqual(md_insp["slug"], "note-helper")
            self.assertEqual(md_insp["name"], "Quick Note Helper")
            self.assertIn("Helps organize daily notes", md_insp["description"])
            self.assertEqual(md_insp["files"][0]["path"], "SKILL.md")

            md_inst = mgr.install_skill(md_url, {"global": False, "workspaceIds": [], "subdirs": []}, ["antigravity"], workspaces)
            self.assertTrue(md_inst["ok"], md_inst)
            self.assertTrue((env["store_dir"] / "note-helper" / "SKILL.md").is_file())
            sc_url = json.loads((env["store_dir"] / "note-helper" / ".agent-lens-source.json").read_text(encoding="utf-8"))
            self.assertEqual(sc_url["kind"], "url")
            self.assertEqual(sc_url["source"], md_url)

            # Remote GitHub archive .zip -> collection mode (defaultSelectAll=True for 2 skills) + batch install
            zip_url = "https://github.com/org/repo/archive/refs/heads/main.zip"
            z_insp = mgr.inspect_skill_source(zip_url, workspaces)
            self.assertTrue(z_insp["ok"], z_insp)
            self.assertEqual(z_insp["mode"], "collection")
            self.assertEqual(z_insp["sourceKind"], "url")
            self.assertTrue(z_insp["defaultSelectAll"])
            self.assertEqual([c["slug"] for c in z_insp["candidates"]], ["alpha", "beta"])

            z_inst = mgr.install_skill(
                zip_url,
                {"global": False, "workspaceIds": [], "subdirs": []},
                ["antigravity"],
                workspaces,
                selected_subpaths=["skills/beta"],
            )
            self.assertTrue(z_inst["ok"], z_inst)
            self.assertTrue(z_inst["batch"])
            self.assertEqual(z_inst["installedSlugs"], ["beta"])
            self.assertTrue((env["store_dir"] / "beta" / "SKILL.md").is_file())
            self.assertFalse((env["store_dir"] / "beta" / "SKILL.markdown").exists())

            # Export bundle handles single direct URL as portable and multi-skill zip URL cleanly in linkedLocalSkills
            exp = mgr.export_bundle(workspaces)
            portable_slugs = {s["slug"]: s for s in exp["bundle"]["skills"]}
            linked_slugs = {s["slug"]: s for s in exp["bundle"]["linkedLocalSkills"]}
            self.assertIn("note-helper", portable_slugs)
            self.assertEqual(portable_slugs["note-helper"]["sourceKind"], "url")
            self.assertIn("beta", linked_slugs)

    def test_local_zip_guardrails_local_markdown_and_upload_token_batch_flow(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = _setup_env(pathlib.Path(td))
            store = SessionStore(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
            )
            mgr = SkillManager(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
                store_dir=env["store_dir"],
                backup_root=env["backup_root"],
            )
            workspaces = scan_workspaces(env["home"], env["code"], env["gemini"])

            # 1. Local SKILL.markdown inside dir preserves sibling scripts/ and normalizes to SKILL.md
            md_dir = env["home"] / "local-markdown-skill"
            (md_dir / "scripts").mkdir(parents=True)
            (md_dir / "SKILL.markdown").write_text("---\nname: md-norm\ndescription: Markdown entry\n---\n# MD\n", encoding="utf-8")
            (md_dir / "scripts" / "tool.py").write_text("print(1)\n", encoding="utf-8")
            insp_md_dir = mgr.inspect_skill_source(str(md_dir / "SKILL.markdown"), workspaces)
            self.assertTrue(insp_md_dir["ok"], insp_md_dir)
            self.assertEqual(insp_md_dir["slug"], "local-markdown-skill")
            self.assertEqual({f["path"] for f in insp_md_dir["files"]}, {"SKILL.md", "scripts/tool.py"})

            # 2. Standalone named local markdown file packages into <slug>/SKILL.md
            standalone_md = env["home"] / "my-standalone.markdown"
            standalone_md.write_text("# Standalone Helper\nUseful standalone workflow.\n", encoding="utf-8")
            insp_sa = mgr.inspect_skill_source(str(standalone_md), workspaces)
            self.assertTrue(insp_sa["ok"], insp_sa)
            self.assertEqual(insp_sa["slug"], "my-standalone")
            self.assertEqual(insp_sa["files"][0]["path"], "SKILL.md")
            inst_sa = mgr.install_skill(str(standalone_md), {"global": False, "workspaceIds": [], "subdirs": []}, ["antigravity"], workspaces)
            self.assertTrue(inst_sa["ok"], inst_sa)

            # 3. Local ZIP with __MACOSX + .DS_Store + wrapper dir -> cleanly stripped
            mac_zip = env["home"] / "mac-single.zip"
            with zipfile.ZipFile(mac_zip, "w") as zf:
                zf.writestr("__MACOSX/cool-skill/._SKILL.md", b"\x00\x05\x16\x07")
                zf.writestr("cool-skill/.DS_Store", b"\x00\x00")
                zf.writestr("cool-skill/SKILL.md", "---\nname: cool-skill\ndescription: Finder zip\n---\n# Cool\n")
                zf.writestr("cool-skill/refs/notes.md", "# Notes\n")
            insp_mac = mgr.inspect_skill_source(str(mac_zip), workspaces)
            self.assertTrue(insp_mac["ok"], insp_mac)
            self.assertEqual(insp_mac["mode"], "single")
            self.assertEqual(insp_mac["slug"], "cool-skill")
            self.assertEqual({f["path"] for f in insp_mac["files"]}, {"SKILL.md", "refs/notes.md"})
            inst_mac = mgr.install_skill(str(mac_zip), {"global": False, "workspaceIds": [], "subdirs": []}, ["antigravity"], workspaces)
            self.assertTrue(inst_mac["ok"], inst_mac)

            # Local .zip and standalone .markdown skills have canCheckUpdate=False and status="unsupported"
            inv_local_files = {s["slug"]: s for s in mgr.get_manage_inventory(workspaces, {}, [])["skills"]}
            self.assertFalse(inv_local_files["my-standalone"]["canCheckUpdate"])
            self.assertFalse(inv_local_files["cool-skill"]["canCheckUpdate"])
            chk_zip = mgr.check_skill_updates(workspaces, slug="cool-skill")["results"][0]
            self.assertEqual(chk_zip["status"], "unsupported")
            chk_sa = mgr.check_skill_updates(workspaces, slug="my-standalone")["results"][0]
            self.assertEqual(chk_sa["status"], "unsupported")

            # 4. Zip Slip rejected
            slip_zip = env["home"] / "evil-slip.zip"
            with zipfile.ZipFile(slip_zip, "w") as zf:
                zf.writestr("../escape.txt", "pwned")
                zf.writestr("SKILL.md", "# Evil\n")
            insp_slip = mgr.inspect_skill_source(str(slip_zip), workspaces)
            self.assertFalse(insp_slip["ok"])
            self.assertIn("path traversal", insp_slip["error"])

            # 5. Symlink entry in ZIP rejected
            sym_zip = env["home"] / "evil-sym.zip"
            with zipfile.ZipFile(sym_zip, "w") as zf:
                zi = zipfile.ZipInfo("evil-link")
                zi.external_attr = (0o120777 << 16)
                zf.writestr(zi, "/etc/passwd")
                zf.writestr("SKILL.md", "# Evil\n")
            insp_sym = mgr.inspect_skill_source(str(sym_zip), workspaces)
            self.assertFalse(insp_sym["ok"])
            self.assertIn("symlink", insp_sym["error"])

            # 6. Browser upload via POST /api/skills/inspect (>1 MB payload works on inspect, rejected on other POSTs)
            up_buf = io.BytesIO()
            with zipfile.ZipFile(up_buf, "w") as zf:
                zf.writestr("pack/one/SKILL.md", "---\nname: up-one\ndescription: Uploaded one\n---\n# One\n")
                zf.writestr("pack/one/assets/pad.txt", "A" * (900 * 1024))
                zf.writestr("pack/two/SKILL.markdown", "---\nname: up-two\ndescription: Uploaded two\n---\n# Two\n")
            up_b64 = base64.b64encode(up_buf.getvalue()).decode("ascii")

            inspect_body = json.dumps({"upload": {"filename": "team-pack.zip", "contentBase64": up_b64}}).encode("utf-8")
            st_up, _h, raw_up = dispatch_request(
                "POST",
                "/api/skills/inspect",
                store,
                origin="http://127.0.0.1:4318",
                host="127.0.0.1:4318",
                body=inspect_body,
                skill_manager=mgr,
            )
            self.assertEqual(st_up, 200, raw_up.decode("utf-8"))
            up_insp = json.loads(raw_up.decode("utf-8"))
            self.assertTrue(up_insp["ok"])
            self.assertEqual(up_insp["mode"], "collection")
            self.assertEqual(up_insp["sourceKind"], "upload")
            self.assertEqual(up_insp["uploadFilename"], "team-pack.zip")
            self.assertTrue(bool(up_insp.get("uploadToken")))
            self.assertTrue(up_insp["defaultSelectAll"])
            self.assertEqual([c["subpath"] for c in up_insp["candidates"]], ["one", "two"])

            # Other endpoints still enforce 1 MB POST body limit
            big_other = b"{" + b" " * (1024 * 1024 + 32) + b"}"
            st_big, _h, raw_big = dispatch_request(
                "POST",
                "/api/skills/install",
                store,
                origin="http://127.0.0.1:4318",
                host="127.0.0.1:4318",
                body=big_other,
                skill_manager=mgr,
            )
            self.assertEqual(st_big, 413)
            self.assertEqual(json.loads(raw_big.decode("utf-8"))["error"], "request_body_too_large")

            # Batch install via uploadToken + selectedSubpaths
            st_inst, _h, raw_inst = dispatch_request(
                "POST",
                "/api/skills/install",
                store,
                origin="http://127.0.0.1:4318",
                host="127.0.0.1:4318",
                body=json.dumps(
                    {
                        "uploadToken": up_insp["uploadToken"],
                        "selectedSubpaths": ["one", "two"],
                        "scopes": {"global": True, "workspaceIds": [], "subdirs": []},
                        "agents": ["antigravity"],
                        "overwrite": False,
                    }
                ).encode("utf-8"),
                skill_manager=mgr,
            )
            self.assertEqual(st_inst, 200, raw_inst.decode("utf-8"))
            up_inst = json.loads(raw_inst.decode("utf-8"))
            self.assertTrue(up_inst["ok"])
            self.assertTrue(up_inst["batch"])
            self.assertEqual(up_inst["installedSlugs"], ["one", "two"])
            self.assertTrue((env["store_dir"] / "one" / "SKILL.md").is_file())
            self.assertTrue((env["store_dir"] / "two" / "SKILL.md").is_file())
            self.assertFalse((env["store_dir"] / "two" / "SKILL.markdown").exists())

            # Inventory & bundle export reflect sourceKind="upload" cleanly
            inv = mgr.get_manage_inventory(workspaces, {}, [])
            inv_map = {s["slug"]: s for s in inv["skills"]}
            self.assertEqual(inv_map["one"]["sourceKind"], "upload")
            self.assertFalse(inv_map["one"]["canCheckUpdate"])
            exp = mgr.export_bundle(workspaces)
            linked_map = {x["slug"]: x for x in exp["bundle"]["linkedLocalSkills"]}
            self.assertIn("one", linked_map)
            self.assertIn("local upload", linked_map["one"]["note"])

            # 7. Local parent/collection dir: 1 nested skill auto-locates; >=2 nested enters collection mode & batch installs
            solo_parent = env["home"] / "local-solo-parent"
            (solo_parent / "nested" / "deep-one").mkdir(parents=True)
            (solo_parent / "nested" / "deep-one" / "SKILL.md").write_text("---\nname: deep-one\ndescription: Auto located\n---\n# Deep\n", encoding="utf-8")
            insp_sp = mgr.inspect_skill_source(str(solo_parent), workspaces)
            self.assertTrue(insp_sp["ok"], insp_sp)
            self.assertEqual(insp_sp["mode"], "single")
            self.assertEqual(insp_sp["selectedSubpath"], "nested/deep-one")
            self.assertIn("nested/deep-one", insp_sp.get("hint", ""))

            col_parent = env["home"] / "local-col-parent"
            for cname in ("col-a", "col-b"):
                cdir = col_parent / "group" / cname
                cdir.mkdir(parents=True)
                (cdir / "SKILL.md").write_text(f"---\nname: {cname}\ndescription: {cname}\n---\n# {cname}\n", encoding="utf-8")
            insp_cp = mgr.inspect_skill_source(str(col_parent), workspaces)
            self.assertTrue(insp_cp["ok"], insp_cp)
            self.assertEqual(insp_cp["mode"], "collection")
            self.assertTrue(insp_cp["defaultSelectAll"])
            self.assertEqual([c["subpath"] for c in insp_cp["candidates"]], ["group/col-a", "group/col-b"])

            inst_cp = mgr.install_skill(
                str(col_parent),
                {"global": False, "workspaceIds": [], "subdirs": []},
                ["antigravity"],
                workspaces,
                selected_subpaths=["group/col-a", "group/col-b"],
            )
            self.assertTrue(inst_cp["ok"], inst_cp)
            self.assertTrue(inst_cp["batch"])
            self.assertEqual(inst_cp["installedSlugs"], ["col-a", "col-b"])

            # Invalid uploadToken rejected cleanly
            bad_tok = mgr.install_skill("", {"global": False}, ["antigravity"], workspaces, upload_token="../etc/passwd")
            self.assertFalse(bad_tok["ok"])
            self.assertIn("Invalid upload token", bad_tok["error"])

    def test_agents_registry_detection_shared_paths_and_bridge(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            (home / ".gemini").mkdir(parents=True)
            (home / ".agents" / "skills").mkdir(parents=True)
            (home / ".claude").mkdir(parents=True)
            os.symlink("../.agents/skills", home / ".claude" / "skills")

            # Must never spawn subprocesses
            with mock.patch("subprocess.run", side_effect=AssertionError("subprocess forbidden")):
                caps = detect_agent_capabilities(home, which_fn=lambda _cmd: None)

            by_id = {c["id"]: c for c in caps}
            self.assertEqual([c["id"] for c in caps], ["antigravity", "claude", "codex"])

            # Antigravity detected via ~/.gemini
            self.assertTrue(by_id["antigravity"]["installed"])
            self.assertIsNone(by_id["antigravity"]["sharedWith"])
            self.assertEqual(by_id["antigravity"]["supportedScopes"], ["global", "workspace", "subdir"])
            self.assertEqual(by_id["antigravity"]["targetPath"]["workspace"], ".agents/skills/<slug>")

            # Claude detected via ~/.claude and symlink bridge recognized
            self.assertTrue(by_id["claude"]["installed"])
            self.assertTrue(by_id["claude"]["bridgedGlobal"])
            self.assertEqual(by_id["claude"]["sharedWith"], "antigravity")
            self.assertEqual(by_id["claude"]["sharedScopes"], ["global"])
            self.assertIn("bridged", by_id["claude"]["targetPath"]["global"])

            # Codex not installed (no ~/.codex and which returns None), still declares workspace/subdir sharing
            self.assertFalse(by_id["codex"]["installed"])
            self.assertEqual(by_id["codex"]["sharedWith"], "antigravity")
            self.assertEqual(by_id["codex"]["sharedScopes"], ["workspace", "subdir"])
            self.assertEqual(by_id["codex"]["targetPath"]["workspace"], ".agents/skills/<slug>")

            # Detecting Codex via shutil.which (without ~/.codex directory)
            caps_cli = detect_agent_capabilities(home, which_fn=lambda cmd: "/usr/local/bin/codex" if cmd == "codex" else None)
            cli_by_id = {c["id"]: c for c in caps_cli}
            self.assertTrue(cli_by_id["codex"]["installed"])

            # Removing bridge symlink clears Claude global bridge metadata
            (home / ".claude" / "skills").unlink()
            (home / ".claude" / "skills").mkdir()
            caps_unbridged = detect_agent_capabilities(home, which_fn=lambda _cmd: None)
            unbridged_claude = next(c for c in caps_unbridged if c["id"] == "claude")
            self.assertFalse(unbridged_claude["bridgedGlobal"])
            self.assertIsNone(unbridged_claude["sharedWith"])
            self.assertEqual(unbridged_claude["sharedScopes"], [])

    def test_git_ignore_memoization_and_cache_invalidation(self) -> None:
        clear_git_ignore_cache()
        with tempfile.TemporaryDirectory() as td:
            env = _setup_env(pathlib.Path(td))
            ws_git = env["code"] / "person" / "memo-repo"
            ws_git.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(ws_git)], check=True)

            mgr = SkillManager(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
                store_dir=env["store_dir"],
                backup_root=env["backup_root"],
            )

            orig_run = mgr._run_git_safe
            call_count = 0

            def counting_run(cwd: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
                nonlocal call_count
                call_count += 1
                return orig_run(cwd, *args)

            with mock.patch.object(mgr, "_run_git_safe", side_effect=counting_run):
                # 1. Cold call runs git rev-parse + check-ignore (2 calls)
                res1 = mgr._inspect_workspace_git_ignore(ws_git)
                self.assertTrue(res1["isGitRepo"])
                self.assertFalse(res1["agentsIgnored"])
                self.assertEqual(call_count, 2)

                # 2. Warm call hits memoization cache (0 additional git subprocesses)
                res2 = mgr._inspect_workspace_git_ignore(ws_git)
                self.assertEqual(res2, res1)
                self.assertEqual(call_count, 2)

                # 3. Updating .gitignore invalidates cache and refreshes agentsIgnored
                gi = ws_git / ".gitignore"
                gi.write_text(".agents/skills/\n", encoding="utf-8")
                res3 = mgr._inspect_workspace_git_ignore(ws_git)
                self.assertTrue(res3["isGitRepo"])
                self.assertTrue(res3["agentsIgnored"])
                self.assertEqual(call_count, 4)

                # 4. Warm call after .gitignore edit hits cache again
                res4 = mgr._inspect_workspace_git_ignore(ws_git)
                self.assertEqual(res4, res3)
                self.assertEqual(call_count, 4)

                # 5. Updating .git/info/exclude also invalidates cache
                gi.unlink()
                excl = ws_git / ".git" / "info" / "exclude"
                excl.parent.mkdir(parents=True, exist_ok=True)
                excl.write_text(".agents/skills/\n", encoding="utf-8")
                st = excl.stat()
                os.utime(excl, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
                res5 = mgr._inspect_workspace_git_ignore(ws_git)
                self.assertTrue(res5["agentsIgnored"])
                self.assertEqual(call_count, 6)

    def test_manage_inventory_includes_agent_capabilities_and_canonical_english(self) -> None:
        clear_git_ignore_cache()
        cjk_re = re.compile(r"[\u4e00-\u9fff]")
        with tempfile.TemporaryDirectory() as td:
            env = _setup_env(pathlib.Path(td))
            store = SessionStore(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
            )
            mgr = SkillManager(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
                store_dir=env["store_dir"],
                backup_root=env["backup_root"],
            )
            st, _hdrs, raw = dispatch_request("GET", "/api/manage/inventory", store, skill_manager=mgr)
            self.assertEqual(st, 200)
            payload = json.loads(raw.decode("utf-8"))

            self.assertIn("agentCapabilities", payload)
            cap_ids = [c["id"] for c in payload["agentCapabilities"]]
            self.assertEqual(cap_ids, ["antigravity", "claude", "codex"])
            # Zero CJK anywhere in the entire /api/manage/inventory payload!
            full_json = json.dumps(payload, ensure_ascii=False)
            self.assertIsNone(
                cjk_re.search(full_json),
                f"Unexpected CJK in /api/manage/inventory payload: {cjk_re.findall(full_json)[:10]}",
            )

    def test_copy_drift_stale_marker_and_broken_symlink_recovery(self) -> None:
        clear_git_ignore_cache()
        with tempfile.TemporaryDirectory() as td:
            env = _setup_env(pathlib.Path(td))
            ws_lens = env["ws_lens"]
            mgr = SkillManager(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
                store_dir=env["store_dir"],
                backup_root=env["backup_root"],
            )
            workspaces = scan_workspaces(env["home"], env["code"], env["gemini"])

            # Create canonical skill in store
            canon = env["store_dir"] / "resilient-skill"
            canon.mkdir(parents=True)
            (canon / "SKILL.md").write_text("---\nname: resilient-skill\ndescription: Test\n---\n# Body\n", encoding="utf-8")

            # 1. Broken symlink on parent `.claude/skills` AND broken symlink at `.agents/skills/resilient-skill`
            (ws_lens / ".claude").mkdir(parents=True, exist_ok=True)
            os.symlink(str(env["home"] / "missing-claude-dir"), ws_lens / ".claude" / "skills")
            (ws_lens / ".agents" / "skills").mkdir(parents=True, exist_ok=True)
            os.symlink(str(env["home"] / "missing-skill-slot"), ws_lens / ".agents" / "skills" / "resilient-skill")

            res = mgr.update_skill_mounts(
                canonical_path=str(canon),
                slug="resilient-skill",
                scopes={"global": False, "workspaceIds": ["agent-lens"], "subdirs": []},
                agents=["antigravity", "claude"],
                workspaces=workspaces,
            )
            self.assertTrue(res["ok"], res)
            self.assertTrue((ws_lens / ".agents" / "skills" / "resilient-skill" / "SKILL.md").is_file())
            self.assertFalse((ws_lens / ".agents" / "skills" / "resilient-skill").is_symlink())
            self.assertTrue((ws_lens / ".claude" / "skills").is_dir())
            self.assertTrue((ws_lens / ".claude" / "skills" / "resilient-skill").is_symlink())
            self.assertTrue((ws_lens / ".claude" / "skills" / "resilient-skill").exists())

            # 2. Broken symlink at target symlink slot is cleanly replaced on mount
            (ws_lens / ".claude" / "skills" / "resilient-skill").unlink()
            os.symlink(str(env["home"] / "missing-slot-again"), ws_lens / ".claude" / "skills" / "resilient-skill")
            res2 = mgr.update_skill_mounts(
                canonical_path=str(canon),
                slug="resilient-skill",
                scopes={"global": False, "workspaceIds": ["agent-lens"], "subdirs": []},
                agents=["antigravity", "claude"],
                workspaces=workspaces,
            )
            self.assertTrue(res2["ok"], res2)
            self.assertTrue((ws_lens / ".claude" / "skills" / "resilient-skill").exists())

            # 3. Byte-identical managed copy with stale/empty marker contentSha256 must NOT report drift
            marker_p = ws_lens / ".agents" / "skills" / "resilient-skill" / ".agent-lens-managed.json"
            marker = json.loads(marker_p.read_text(encoding="utf-8"))
            marker["contentSha256"] = "stale-mismatch-sha"
            marker_p.write_text(json.dumps(marker, indent=2), encoding="utf-8")

            inv = mgr.get_manage_inventory(workspaces, {}, [])
            sk = next(s for s in inv["skills"] if s["slug"] == "resilient-skill")
            self.assertEqual(sk["driftedCopyCount"], 0)
            self.assertEqual(sk["localModifiedCopyCount"], 0)

            marker["contentSha256"] = ""
            marker_p.write_text(json.dumps(marker, indent=2), encoding="utf-8")
            inv_empty = mgr.get_manage_inventory(workspaces, {}, [])
            sk_empty = next(s for s in inv_empty["skills"] if s["slug"] == "resilient-skill")
            self.assertEqual(sk_empty["driftedCopyCount"], 0)
            self.assertEqual(sk_empty["localModifiedCopyCount"], 0)

    def test_legacy_global_managed_copy_unifies_inventory_and_unmounts_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = _setup_env(pathlib.Path(td))
            qnx_src = env["code"] / "person" / "my-skills-repo" / "skills" / "cross-build-verify"
            qnx_src.mkdir(parents=True, exist_ok=True)
            sk_body = "---\nname: cross-build-verify\ndescription: Cross-target build verification\n---\n# Cross Build Verify\n"
            (qnx_src / "SKILL.md").write_text(sk_body, encoding="utf-8")

            workspaces = scan_workspaces(env["home"], env["code"], env["gemini"])
            mgr = SkillManager(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
                store_dir=env["store_dir"],
                backup_root=env["backup_root"],
            )
            inst = mgr.install_skill(
                raw_source=str(qnx_src),
                scopes={"global": False, "workspaceIds": ["agent-lens"], "subdirs": []},
                agents=["antigravity"],
                workspaces=workspaces,
            )
            self.assertTrue(inst["ok"], inst)
            store_qnx = env["store_dir"] / "cross-build-verify"
            self.assertTrue((store_qnx / "SKILL.md").is_file())

            # Simulate a legacy global managed copy in ~/.agents/skills using legacy `sourcePath`
            legacy_global_copy = env["agents"] / "skills" / "cross-build-verify"
            legacy_global_copy.mkdir(parents=True, exist_ok=True)
            (legacy_global_copy / "SKILL.md").write_text(sk_body, encoding="utf-8")
            (legacy_global_copy / ".agent-lens-managed.json").write_text(
                json.dumps(
                    {
                        "managedBy": "agent-lens",
                        "mode": "copy",
                        "slug": "cross-build-verify",
                        "sourcePath": str(store_qnx),
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

            (env["gemini"] / "config" / "skills.json").write_text(
                json.dumps({"entries": [{"path": "~/.agents/skills"}]}),
                encoding="utf-8",
            )
            (env["ws_lens"] / ".agents" / "skills.json").write_text(
                json.dumps({"entries": [{"path": ".agents/skills"}]}),
                encoding="utf-8",
            )

            gb = scan_global_baseline(env["home"], env["gemini"], env["agents"], env["code"])
            inv = mgr.get_manage_inventory(workspaces, gb, [])
            qnx_entries = [s for s in inv["skills"] if s["slug"] == "cross-build-verify"]
            self.assertEqual(len(qnx_entries), 1, qnx_entries)
            qnx_rec = qnx_entries[0]
            self.assertTrue(qnx_rec["storeManaged"])
            self.assertEqual(qnx_rec["canonicalPath"], os.path.realpath(str(store_qnx)))
            global_mounts = [m for m in qnx_rec["mounts"] if m["scope"] == "global"]
            self.assertEqual(len(global_mounts), 2, global_mounts)
            self.assertEqual({m["agent"] for m in global_mounts}, {"antigravity", "claude"})
            ag_global = next(m for m in global_mounts if m["agent"] == "antigravity")
            self.assertTrue(ag_global["viaCopy"])
            self.assertFalse(ag_global["viaManifest"])

            # Audit must not flag clean workspace managed copy against legacy global managed copy of same store skill
            findings = run_audit(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
                workspaces=scan_workspaces(env["home"], env["code"], env["gemini"]),
            )
            shadow_paths = [f["path"] for f in findings if f["category"] == "skill_shadow_conflict" and "cross-build-verify" in f["path"]]
            self.assertEqual(shadow_paths, [])

            # Unmounting all scopes removes both workspace copy and legacy global copy while preserving store & ~/.claude/skills bridge
            res_unmount = mgr.update_skill_mounts(
                canonical_path=str(store_qnx),
                slug="cross-build-verify",
                scopes={"global": False, "workspaceIds": [], "subdirs": []},
                agents=["antigravity"],
                workspaces=workspaces,
            )
            self.assertTrue(res_unmount["ok"], res_unmount)
            self.assertFalse(legacy_global_copy.exists())
            self.assertTrue((env["agents"] / "skills").is_dir())
            self.assertTrue((env["home"] / ".claude" / "skills").exists())
            self.assertFalse((env["ws_lens"] / ".agents" / "skills" / "cross-build-verify").exists())
            self.assertTrue((store_qnx / "SKILL.md").is_file())

            gb_after = scan_global_baseline(env["home"], env["gemini"], env["agents"], env["code"])
            inv_after = mgr.get_manage_inventory(workspaces, gb_after, [])
            qnx_after = [s for s in inv_after["skills"] if s["slug"] == "cross-build-verify"]
            self.assertEqual(len(qnx_after), 1)
            self.assertEqual(qnx_after[0]["mounts"], [])

            # Recreate legacy global copy and verify full uninstall removes both global orphan copy and store copy without touching source repo
            legacy_global_copy.mkdir(parents=True, exist_ok=True)
            (legacy_global_copy / "SKILL.md").write_text(sk_body, encoding="utf-8")
            (legacy_global_copy / ".agent-lens-managed.json").write_text(
                json.dumps({"managedBy": "agent-lens", "mode": "copy", "slug": "cross-build-verify", "sourcePath": str(store_qnx)}),
                encoding="utf-8",
            )
            res_uninst = mgr.uninstall_skill(
                canonical_path=str(store_qnx),
                slug="cross-build-verify",
                remove_store=True,
                workspaces=workspaces,
            )
            self.assertTrue(res_uninst["ok"], res_uninst)
            self.assertFalse(legacy_global_copy.exists())
            self.assertFalse(store_qnx.exists())
            self.assertTrue((qnx_src / "SKILL.md").is_file())


if __name__ == "__main__":
    unittest.main()
