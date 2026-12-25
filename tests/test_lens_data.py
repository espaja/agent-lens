#!/usr/bin/env python3
"""Comprehensive hermetic unit tests for the Agent Lens `lens_data` layer."""

from __future__ import annotations

import io
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from urllib.parse import quote

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.audit import main as audit_main, run_audit  # noqa: E402
from lens_data.config_scanner import scan_global_baseline, scan_workspaces  # noqa: E402
from lens_data.schema import SCHEMA_VERSION  # noqa: E402
from lens_data.server import dispatch_request, preview_file  # noqa: E402
from lens_data.session_store import SessionStore, unquote_arg  # noqa: E402


def _create_sqlite_db(db_path: pathlib.Path, rows: list[dict]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    con.execute(
        """
        CREATE TABLE conversation_summaries (
            conversation_id text PRIMARY KEY,
            title text NOT NULL DEFAULT "",
            preview text NOT NULL DEFAULT "",
            step_count integer NOT NULL DEFAULT 0,
            last_modified_time datetime NOT NULL,
            workspace_uris text NOT NULL,
            status text NOT NULL DEFAULT "",
            source text NOT NULL DEFAULT "",
            project_id text NOT NULL DEFAULT "",
            agent_name text NOT NULL DEFAULT "",
            parent_conversation_id text NOT NULL DEFAULT "",
            nesting_depth integer NOT NULL DEFAULT 0,
            killed numeric NOT NULL DEFAULT false,
            app_data_dir text NOT NULL DEFAULT "",
            raw_summary blob
        )
        """
    )
    for r in rows:
        con.execute(
            """
            INSERT INTO conversation_summaries (
                conversation_id, title, preview, step_count, last_modified_time,
                workspace_uris, status, source, project_id, agent_name,
                parent_conversation_id, nesting_depth, killed, app_data_dir, raw_summary
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                r["conversation_id"],
                r.get("title", ""),
                r.get("preview", ""),
                r.get("step_count", 0),
                r["last_modified_time"],
                r.get("workspace_uris", "[]"),
                r.get("status", "CASCADE_RUN_STATUS_IDLE"),
                r.get("source", ""),
                r.get("project_id", ""),
                r.get("agent_name", ""),
                r.get("parent_conversation_id", ""),
                r.get("nesting_depth", 0),
                r.get("killed", 0),
                r.get("app_data_dir", "antigravity"),
                r.get("raw_summary", b""),
            ),
        )
    con.commit()
    con.close()


def _build_fixture_env(root: pathlib.Path) -> dict[str, pathlib.Path]:
    home = root / "home"
    code = home / "code"
    agents = home / ".agents"
    gemini = home / ".gemini"

    (gemini / "config" / "projects").mkdir(parents=True)
    (gemini / "antigravity" / "brain").mkdir(parents=True)
    (gemini / "antigravity" / "builtin" / "skills" / "native_swarm").mkdir(parents=True)
    (gemini / "config" / "plugins" / "chrome-devtools-plugin" / "skills" / "devtools-inspect").mkdir(parents=True)
    (gemini / "antigravity" / "plugins" / "demo-plugin" / "skills" / "plugin-helper").mkdir(parents=True)
    (agents / "skills").mkdir(parents=True)

    # Builtin & plugin skills (official plugin + custom plugin)
    (gemini / "antigravity" / "builtin" / "skills" / "native_swarm" / "SKILL.md").write_text(
        "---\nname: swarm\ndescription: >-\n  Run a native swarm of parallel agents\n---\n# Swarm\n",
        encoding="utf-8",
    )
    (gemini / "config" / "plugins" / "chrome-devtools-plugin" / "skills" / "devtools-inspect" / "SKILL.md").write_text(
        "---\nname: devtools-inspect\ndescription: Official Chrome DevTools inspection skill\n---\n# DevTools\n",
        encoding="utf-8",
    )
    (gemini / "antigravity" / "plugins" / "demo-plugin" / "skills" / "plugin-helper" / "SKILL.md").write_text(
        "---\nname: plugin-helper\ndescription: Helper skill from a custom plugin\n---\n# Plugin Helper\n",
        encoding="utf-8",
    )

    # Global baseline GEMINI.md, skills.json, config.json, mcp_config.json
    (gemini / "GEMINI.md").write_text("# Global Guardrails\nLine 2\nLine 3\n", encoding="utf-8")
    (gemini / "config" / "skills.json").write_text(
        json.dumps({"entries": [{"path": "~/.agents/skills"}]}),
        encoding="utf-8",
    )

    # Create valid local files for kept permission grants
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    adk_bin = local_bin / "adk-runner"
    adk_bin.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    codex_cfg = home / ".codex" / "config.toml"
    codex_cfg.parent.mkdir(parents=True)
    codex_cfg.write_text("model = 'default'\n", encoding="utf-8")

    # Installed official plugin.json manifest for chrome-devtools-plugin (with repository slug chrome-devtools-mcp)
    (gemini / "config" / "plugins" / "chrome-devtools-plugin" / "plugin.json").write_text(
        json.dumps(
            {
                "name": "chrome-devtools-plugin",
                "repository": "https://github.com/ChromeDevTools/chrome-devtools-mcp",
            }
        ),
        encoding="utf-8",
    )

    (gemini / "config" / "config.json").write_text(
        json.dumps(
            {
                "plugins": {
                    "chrome-devtools-plugin": {
                        "installedFrom": {
                            "id": "antigravity-plugins-official/plugin/chrome-devtools-plugin",
                            "marketplace": "antigravity-plugins-official",
                            "version": "1.10.1",
                        }
                    },
                    "swarm": {"enabled": True},
                    "custom-community-plugin": {
                        "installedFrom": {
                            "id": "community/plugin/custom-community-plugin",
                            "marketplace": "community-plugins",
                            "version": "0.1.0",
                        }
                    },
                    "local-custom-plugin": {"enabled": True},
                    "disabled-plugin": {"enabled": False},
                },
                "userSettings": {
                    "globalPermissionGrants": {
                        "allow": [
                            "command(chat-cli)",
                            "command(ssh -o BatchMode=yes deploy@198.51.100.10 python3 /tmp/verify_remote.py)",
                            f"command({adk_bin})",
                            f"read_file({codex_cfg})",
                            "mcp(chrome-devtools/evaluate_script)",
                            # Universal stale entries that MUST be flagged
                            f"write_file({code}/docs-missing)",
                            "command(python3 /Users/example/.gemini/antigravity/brain/abc/scratch/fix_netrc.py)",
                            f"command({home}/.local/bin/missing-cli-binary --check)",
                            "command(rm -f /tmp/nonexistent-dir-xyz/files.txt)",
                        ]
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (gemini / "config" / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "chrome-devtools": {
                        "command": "/Users/example/.nvm/versions/node/v24/bin/node",
                        "args": ["/Users/example/.nvm/node_modules/chrome-devtools-mcp/bin.js"],
                    },
                    "external-npx-mcp": {
                        "command": "npx",
                        "args": ["-y", "@modelcontextprotocol/server-memory"],
                    },
                    "my-local-mcp": {
                        "command": "/usr/bin/python3",
                        "args": [str(code / "person" / "my-mcp" / "server.py")],
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    # skill-bank source repository (3 skills in source; only 2 symlinked into global/workspace)
    skill_bank = code / "person" / "skill-bank"
    for rel, desc in (
        ("skills/code/cross-build-verify", "Cross-target build verifier"),
        ("skills/personal/personal-article", "Personal technical article workflow"),
        ("skills/unused/unmounted-secret-skill", "Should NEVER appear as mounted"),
    ):
        d = skill_bank / rel
        d.mkdir(parents=True)
        (d / "SKILL.md").write_text(f"---\nname: {d.name}\ndescription: {desc}\n---\n# {d.name}\n", encoding="utf-8")

    # Symlink cross-build-verify into global ~/.agents/skills
    os.symlink(skill_bank / "skills/code/cross-build-verify", agents / "skills" / "cross-build-verify")
    # Also create a dangling symlink in ~/.agents/skills
    os.symlink(home / "does-not-exist-target", agents / "skills" / "broken-skill")

    # Active workspaces: agent-lens, learning, work/core/CoreLog, plus _archive/old-repo (excluded)
    ws_lens = code / "person" / "agent-lens"
    (ws_lens / ".git").mkdir(parents=True)
    (ws_lens / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (ws_lens / "AGENTS.md").write_text("# Agent Lens Rules\nRead-only lens.\n", encoding="utf-8")
    (ws_lens / ".agents" / "rules").mkdir(parents=True)
    (ws_lens / ".agents" / "rules" / "obsidian.md").write_text("# Obsidian UI\nDark theme.\n", encoding="utf-8")
    (ws_lens / ".env").write_text("SECRET_TOKEN=top-secret\n", encoding="utf-8")
    (ws_lens / ".env.local").write_text("API_KEY=nope\n", encoding="utf-8")
    (ws_lens / "id_rsa").write_text("PRIVATE KEY\n", encoding="utf-8")
    (ws_lens / "README.md").write_text("# Agent Lens\nHello world\nLine 3\n", encoding="utf-8")

    ws_learning = code / "learning"
    (ws_learning / ".agents" / "skills").mkdir(parents=True)
    os.symlink(skill_bank / "skills/personal/personal-article", ws_learning / ".agents" / "skills" / "personal-article")

    ws_phi = code / "work" / "core" / "CoreLog"
    ws_phi.mkdir(parents=True)
    (ws_phi / "GEMINI.md").write_text("# CoreLog Gemini Rule\n", encoding="utf-8")

    ws_archived = code / "_archive" / "person" / "legacy-harness"
    ws_archived.mkdir(parents=True)
    (ws_archived / "AGENTS.md").write_text("# Archived\n", encoding="utf-8")

    # Registered projects (one valid, one stale pointing to missing legacy-harness)
    (gemini / "config" / "projects" / "proj-lens.json").write_text(
        json.dumps(
            {
                "id": "proj-lens",
                "name": "agent-lens",
                "projectResources": {"resources": [{"gitFolder": {"folderUri": ws_lens.as_uri()}}]},
            }
        ),
        encoding="utf-8",
    )
    (gemini / "config" / "projects" / "proj-stale.json").write_text(
        json.dumps(
            {
                "id": "proj-stale",
                "name": "legacy-harness",
                "projectResources": {
                    "resources": [{"gitFolder": {"folderUri": (code / "person" / "legacy-harness").as_uri()}}]
                },
            }
        ),
        encoding="utf-8",
    )

    return {
        "home": home,
        "code": code,
        "agents": agents,
        "gemini": gemini,
        "ws_lens": ws_lens,
        "ws_learning": ws_learning,
        "skill_bank": skill_bank,
    }


class TestLensData(unittest.TestCase):
    def test_unquote_arg_handles_json_encoded_and_truncated_strings(self) -> None:
        self.assertEqual(unquote_arg('"/Users/example/SKILL.md"'), "/Users/example/SKILL.md")
        self.assertEqual(unquote_arg('"add"'), "add")
        self.assertEqual(unquote_arg("true"), True)
        self.assertEqual(unquote_arg("42"), 42)
        self.assertEqual(
            unquote_arg('"You are executing Step 1 with \\"quotes\\" truncated'),
            'You are executing Step 1 with "quotes" truncated',
        )

    def test_config_scanner_dynamic_discovery_excludes_archive_and_skill_bank_bulk(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = _build_fixture_env(pathlib.Path(td))
            baseline = scan_global_baseline(env["home"], env["gemini"], env["agents"], env["code"])
            self.assertEqual(baseline["permanentLines"], 3)
            kinds = {item["kind"] for item in baseline["items"]}
            self.assertEqual(kinds, {"rule", "skill", "plugin", "mcp"})
            # disabled-plugin excluded
            by_id = {item["id"]: item for item in baseline["items"]}
            self.assertNotIn("global-plugin-disabled-plugin", by_id)
            self.assertIn("global-skill-cross-build-verify", by_id)

            # Origin classification (unified 4-label model) & canonical English copy on GlobalItem
            self.assertEqual(by_id["global-gemini-rules"]["origin"], "custom")
            self.assertEqual(by_id["global-gemini-rules"]["originLabel"], "Custom")
            self.assertIn("3 lines", by_id["global-gemini-rules"]["subtitle"])
            self.assertNotIn("3L", by_id["global-gemini-rules"]["subtitle"])
            self.assertEqual(by_id["global-skill-cross-build-verify"]["origin"], "custom")
            self.assertEqual(by_id["global-skill-cross-build-verify"]["originLabel"], "Custom")
            self.assertEqual(by_id["global-plugin-chrome-devtools-plugin"]["origin"], "official")
            self.assertEqual(by_id["global-plugin-chrome-devtools-plugin"]["originLabel"], "Official Plugin")
            self.assertEqual(by_id["global-plugin-swarm"]["origin"], "official")
            self.assertEqual(by_id["global-plugin-swarm"]["originLabel"], "Official Plugin")
            self.assertEqual(by_id["global-plugin-custom-community-plugin"]["origin"], "external")
            self.assertEqual(by_id["global-plugin-custom-community-plugin"]["originLabel"], "External")
            self.assertEqual(by_id["global-plugin-local-custom-plugin"]["origin"], "custom")
            self.assertEqual(by_id["global-plugin-local-custom-plugin"]["originLabel"], "Custom")
            # MCP origin classification: official plugin cross-check vs external npx vs custom local script
            self.assertEqual(by_id["global-mcp-chrome-devtools"]["origin"], "official")
            self.assertEqual(by_id["global-mcp-chrome-devtools"]["originLabel"], "Official Plugin")
            self.assertEqual(by_id["global-mcp-external-npx-mcp"]["origin"], "external")
            self.assertEqual(by_id["global-mcp-external-npx-mcp"]["originLabel"], "External")
            self.assertEqual(by_id["global-mcp-my-local-mcp"]["origin"], "custom")
            self.assertEqual(by_id["global-mcp-my-local-mcp"]["originLabel"], "Custom")

            workspaces = scan_workspaces(env["home"], env["code"], env["gemini"])
            ws_by_id = {w["id"]: w for w in workspaces}
            self.assertIn("agent-lens", ws_by_id)
            self.assertIn("learning", ws_by_id)
            self.assertIn("corelog", ws_by_id)
            self.assertNotIn("core", ws_by_id)
            self.assertEqual(ws_by_id["corelog"]["domain"], "Engineering Repository")
            self.assertIn("skill-bank", ws_by_id)
            self.assertNotIn("legacy-harness", ws_by_id)

            # skill-bank must NEVER have its 3 source skills mounted as workspace skills
            self.assertEqual(ws_by_id["skill-bank"]["mountedCount"], 0)
            self.assertEqual(ws_by_id["skill-bank"]["summary"], "No dedicated rules or skills")

            # agent-lens has AGENTS.md + .agents/rules/obsidian.md with custom origin
            lens_mounts = {m["shortName"]: m for m in ws_by_id["agent-lens"]["mounts"]}
            self.assertEqual(set(lens_mounts.keys()), {"AGENTS.md", "obsidian.md"})
            self.assertEqual(lens_mounts["AGENTS.md"]["origin"], "custom")
            self.assertEqual(lens_mounts["AGENTS.md"]["originLabel"], "Custom")
            self.assertEqual(ws_by_id["agent-lens"]["branch"], "main")

            # learning has symlinked personal-article only
            learning_mounts = {m["shortName"]: m for m in ws_by_id["learning"]["mounts"]}
            self.assertEqual(set(learning_mounts.keys()), {"personal-article"})
            self.assertEqual(learning_mounts["personal-article"]["origin"], "custom")
            self.assertEqual(learning_mounts["personal-article"]["originLabel"], "Custom")

    def test_real_transcript_and_sqlite_swarm_parent_child_grouping(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = _build_fixture_env(pathlib.Path(td))
            root_id = "swarm-root-1111"
            child_worker_id = "swarm-child-2222"
            child_verifier_id = "swarm-child-3333"
            cli_sess_id = "cli-sess-4444"

            _create_sqlite_db(
                env["gemini"] / "antigravity" / "conversation_summaries.db",
                [
                    {
                        "conversation_id": root_id,
                        "title": "Landing Minimal Workmode",
                        "preview": "/swarm land workmode",
                        "step_count": 42,
                        "last_modified_time": "2026-11-28 12:00:00.12345+00:00",
                        "workspace_uris": json.dumps([env["ws_learning"].as_uri()]),
                        "status": "CASCADE_RUN_STATUS_IDLE",
                        "app_data_dir": "antigravity",
                    },
                    {
                        "conversation_id": child_worker_id,
                        "title": "",
                        "step_count": 25,
                        "last_modified_time": "2026-11-28 12:05:00.000000+00:00",
                        "workspace_uris": json.dumps([env["ws_learning"].as_uri()]),
                        "status": "CASCADE_RUN_STATUS_RUNNING",
                        "agent_name": "writer",
                        "parent_conversation_id": root_id,
                        "nesting_depth": 1,
                        "app_data_dir": "antigravity",
                        "raw_summary": b"Swarm Worker (writer)",
                    },
                    {
                        "conversation_id": child_verifier_id,
                        "title": "",
                        "step_count": 18,
                        "last_modified_time": "2026-11-28 12:04:00.000000+00:00",
                        "workspace_uris": json.dumps([env["ws_learning"].as_uri()]),
                        "status": "CASCADE_RUN_STATUS_IDLE",
                        "agent_name": "verifier",
                        "parent_conversation_id": root_id,
                        "nesting_depth": 1,
                        "app_data_dir": "antigravity",
                        "raw_summary": b"Swarm Worker (verifier)",
                    },
                ],
            )
            _create_sqlite_db(
                env["gemini"] / "antigravity-cli" / "conversation_summaries.db",
                [
                    {
                        "conversation_id": cli_sess_id,
                        "title": "CLI Quick Check",
                        "step_count": 3,
                        "last_modified_time": "2026-11-27 10:00:00+00:00",
                        "workspace_uris": json.dumps([env["ws_lens"].as_uri()]),
                        "status": "CASCADE_RUN_STATUS_IDLE",
                        "app_data_dir": "antigravity-cli",
                    }
                ],
            )

            # Write REAL Antigravity transcript.jsonl for root + child worker
            root_brain = env["gemini"] / "antigravity" / "brain" / root_id
            (root_brain / ".system_generated" / "logs").mkdir(parents=True)
            (root_brain / "walkthrough.md").write_text("# Swarm Delivery Report\nAll checks passed.\n", encoding="utf-8")
            (root_brain / "implementation_plan.md").write_text("# Plan\nStep 1\n", encoding="utf-8")

            pa_real_skill = env["skill_bank"] / "skills/personal/personal-article/SKILL.md"
            qnx_symlink_skill = env["agents"] / "skills/cross-build-verify/SKILL.md"
            builtin_swarm_skill = env["gemini"] / "antigravity/builtin/skills/native_swarm/SKILL.md"
            official_plugin_skill = env["gemini"] / "config/plugins/chrome-devtools-plugin/skills/devtools-inspect/SKILL.md"
            custom_plugin_skill = env["gemini"] / "antigravity/plugins/demo-plugin/skills/plugin-helper/SKILL.md"

            root_lines = [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "created_at": "2026-11-28T12:00:01Z",
                    "content": "<USER_REQUEST>\n/swarm write and verify article\nInclude full citations.\n</USER_REQUEST>",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-11-28T12:00:02Z",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 10000,
                    "cache_read_tokens": 30000,
                    "output_tokens": 500,
                    "tool_calls": [
                        {"name": "read_file", "args": {"Path": json.dumps(str(builtin_swarm_skill))}},
                        {"name": "read_file", "args": {"Path": json.dumps(str(pa_real_skill))}},
                        {"name": "read_file", "args": {"Path": json.dumps(str(official_plugin_skill))}},
                        {"name": "read_file", "args": {"Path": json.dumps(str(custom_plugin_skill))}},
                    ],
                },
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-11-28T12:00:10Z",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 2000,
                    "cache_read_tokens": 38000,
                    "output_tokens": 300,
                    "tool_calls": [
                        {"name": "swarm", "args": {"action": '"title"', "title": '"Article Swarm"'}},
                        {"name": "swarm", "args": {"action": '"add"', "name": '"writer"', "brief": '"Draft the article"'}},
                        {"name": "swarm", "args": {"action": '"add"', "name": '"verifier"', "brief": '"Verify facts"'}},
                        {"name": "write_file", "args": {"Path": json.dumps(str(root_brain / "implementation_plan.md"))}},
                        {"name": "post_message", "args": {"text": '"@writer Please start drafting now"'}},
                    ],
                },
                {
                    "step_index": 3,
                    "type": "USER_INPUT",
                    "created_at": "2026-11-28T12:06:00Z",
                    "content": "<USER_REQUEST>\n请补充最终交付报告\n</USER_REQUEST>",
                },
                {
                    "step_index": 4,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-11-28T12:06:15Z",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 0,
                    "cache_read_tokens": 0,
                    "output_tokens": 0,
                    "tool_calls": [
                        {"name": "write_file", "args": {"Path": json.dumps(str(root_brain / "walkthrough.md"))}},
                    ],
                },
            ]
            (root_brain / ".system_generated" / "logs" / "transcript.jsonl").write_text(
                "\n".join(json.dumps(x) for x in root_lines) + "\n",
                encoding="utf-8",
            )

            # Child worker transcript reads global symlinked skill cross-build-verify & posts message
            child_brain = env["gemini"] / "antigravity" / "brain" / child_worker_id
            (child_brain / ".system_generated" / "logs").mkdir(parents=True)
            child_lines = [
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-11-28T12:03:00Z",
                    "model": "gemini-4-hydrogen",
                    "input_tokens": 3000,
                    "cache_read_tokens": 12000,
                    "output_tokens": 200,
                    "tool_calls": [
                        {"name": "read_file", "args": {"Path": json.dumps(str(qnx_symlink_skill))}},
                        {"name": "post_message", "args": {"text": '"@coordinator [done] Draft completed cleanly"'}},
                    ],
                }
            ]
            (child_brain / ".system_generated" / "logs" / "transcript.jsonl").write_text(
                "\n".join(json.dumps(x) for x in child_lines) + "\n",
                encoding="utf-8",
            )

            store = SessionStore(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
            )
            snap = store.get_snapshot(limit=40)
            self.assertEqual(snap["schemaVersion"], SCHEMA_VERSION)
            self.assertTrue(snap["dataSource"]["dbConnected"])
            # 2 root sessions total (child_worker & child_verifier grouped under root_id, NOT flat orphans!)
            self.assertEqual(snap["dataSource"]["sessionTotal"], 2)
            self.assertEqual(snap["dataSource"]["runningCount"], 1)  # bubbled up from running child
            session_ids = [s["id"] for s in snap["sessions"]]
            self.assertEqual(session_ids, [root_id, cli_sess_id])
            root_sum = snap["sessions"][0]
            self.assertEqual(root_sum["mode"], "swarm")
            self.assertEqual(root_sum["childCount"], 2)
            self.assertEqual(root_sum["status"], "running")
            self.assertEqual(root_sum["statusLabel"], "Running")

            cli_sum = snap["sessions"][1]
            self.assertEqual(cli_sum["status"], "idle")
            self.assertEqual(cli_sum["statusLabel"], "Idle")

            # Tier 2 lazy detail check
            detail = store.get_session_detail(root_id)
            self.assertIsNotNone(detail)
            assert detail is not None
            self.assertEqual(detail["schemaVersion"], SCHEMA_VERSION)
            self.assertEqual(detail["primaryModel"], "gemini-4-neon-high")
            self.assertIn("gemini-4-hydrogen", detail["modelsUsed"])
            self.assertEqual(detail["tokenStats"]["inputTokens"], 15000)
            self.assertEqual(detail["tokenStats"]["cacheReadTokens"], 80000)
            self.assertEqual(detail["tokenStats"]["outputTokens"], 1000)
            self.assertAlmostEqual(detail["tokenStats"]["cacheHitRate"], round(80000 / 95000, 4))

            # Skill scope, origin, and triggerKind classification across all scopes
            by_name = {a["name"]: a for a in detail["awakened"]}
            self.assertEqual(by_name["Global Rules (GEMINI.md)"]["triggerKind"], "auto_injected")
            self.assertEqual(by_name["Global Rules (GEMINI.md)"]["triggerLabel"], "Auto-injected")
            self.assertEqual(by_name["Global Rules (GEMINI.md)"]["origin"], "custom")
            self.assertEqual(by_name["Global Rules (GEMINI.md)"]["originLabel"], "Custom")

            self.assertTrue(by_name["personal-article"]["triggered"])
            self.assertEqual(by_name["personal-article"]["scope"], "workspace")
            self.assertEqual(by_name["personal-article"]["triggerKind"], "invoked")
            self.assertEqual(by_name["personal-article"]["triggerLabel"], "Called in run")
            self.assertEqual(by_name["personal-article"]["origin"], "custom")
            self.assertEqual(by_name["personal-article"]["originLabel"], "Custom")

            self.assertTrue(by_name["cross-build-verify"]["triggered"])
            self.assertEqual(by_name["cross-build-verify"]["scope"], "global")
            self.assertEqual(by_name["cross-build-verify"]["triggerKind"], "invoked")
            self.assertEqual(by_name["cross-build-verify"]["origin"], "custom")

            self.assertTrue(by_name["native_swarm"]["triggered"])
            self.assertEqual(by_name["native_swarm"]["scope"], "builtin")
            self.assertEqual(by_name["native_swarm"]["triggerKind"], "invoked")
            self.assertEqual(by_name["native_swarm"]["origin"], "official")
            self.assertEqual(by_name["native_swarm"]["originLabel"], "Built-in")

            self.assertTrue(by_name["devtools-inspect"]["triggered"])
            self.assertEqual(by_name["devtools-inspect"]["scope"], "plugin")
            self.assertEqual(by_name["devtools-inspect"]["origin"], "official")
            self.assertEqual(by_name["devtools-inspect"]["originLabel"], "Official Plugin")

            self.assertTrue(by_name["plugin-helper"]["triggered"])
            self.assertEqual(by_name["plugin-helper"]["scope"], "plugin")
            self.assertEqual(by_name["plugin-helper"]["origin"], "external")
            self.assertEqual(by_name["plugin-helper"]["originLabel"], "External")

            # Turn-by-Turn Flow verification (including child worker skill attribution to Turn 1)
            turns = detail["turns"]
            self.assertEqual(len(turns), 2)
            t1, t2 = turns[0], turns[1]
            self.assertEqual(t1["id"], "turn-1")
            self.assertEqual(t1["turnIndex"], 1)
            self.assertEqual(t1["slashCommand"], "/swarm")
            self.assertEqual(t1["userPrompt"], "/swarm write and verify article")
            self.assertIn("Include full citations.", t1["fullPrompt"])
            self.assertEqual(t1["stepRange"], "Steps 0-2")
            self.assertEqual(t1["toolCallCount"], 9)
            self.assertEqual(t1["artifactsTouched"], ["implementation_plan.md"])
            t1_skill_names = {s["name"]: s for s in t1["triggeredSkills"]}
            # Includes root reads + child @writer's cross-build-verify read attributed to Turn 1
            self.assertIn("native_swarm", t1_skill_names)
            self.assertEqual(t1_skill_names["native_swarm"]["origin"], "official")
            self.assertEqual(t1_skill_names["native_swarm"]["originLabel"], "Built-in")
            self.assertIn("personal-article", t1_skill_names)
            self.assertEqual(t1_skill_names["personal-article"]["origin"], "custom")
            self.assertIn("cross-build-verify", t1_skill_names)
            self.assertIn("devtools-inspect", t1_skill_names)
            self.assertEqual(t1_skill_names["devtools-inspect"]["originLabel"], "Official Plugin")

            self.assertEqual(t2["id"], "turn-2")
            self.assertEqual(t2["turnIndex"], 2)
            self.assertEqual(t2["slashCommand"], "")
            self.assertEqual(t2["userPrompt"], "请补充最终交付报告")
            self.assertEqual(t2["stepRange"], "Steps 3-4")
            self.assertEqual(t2["artifactsTouched"], ["walkthrough.md"])
            self.assertEqual(t2["triggeredSkills"], [])

            # Also verify dormant triggerKind & idle statusLabel on a non-running session
            cli_detail = store.get_session_detail(cli_sess_id)
            assert cli_detail is not None
            self.assertEqual(cli_detail["status"], "idle")
            self.assertEqual(cli_detail["statusLabel"], "Idle")
            self.assertEqual(cli_detail["roster"][0]["status"], "Idle")
            cli_by_name = {a["name"]: a for a in cli_detail["awakened"]}
            self.assertEqual(cli_by_name["AGENTS.md"]["triggerKind"], "auto_injected")
            self.assertEqual(cli_by_name["cross-build-verify"]["triggerKind"], "dormant")
            self.assertEqual(cli_by_name["cross-build-verify"]["triggerLabel"], "Dormant")
            self.assertNotIn("0 上下文", cli_by_name["cross-build-verify"]["reason"])

            # Roster includes coordinator + writer (with real model & brief) + verifier (isVerifier=True)
            roster_by_handle = {r["handle"]: r for r in detail["roster"]}
            self.assertIn("@coordinator", roster_by_handle)
            self.assertIn("@writer", roster_by_handle)
            self.assertIn("@verifier", roster_by_handle)
            self.assertEqual(roster_by_handle["@writer"]["model"], "gemini-4-hydrogen")
            self.assertEqual(roster_by_handle["@writer"]["brief"], "Draft the article")
            self.assertTrue(roster_by_handle["@verifier"]["isVerifier"])

            # Board posts include both coordinator and worker post_message
            actors = [p["actor"] for p in detail["boardPosts"]]
            self.assertIn("@coordinator", actors)
            self.assertIn("@writer", actors)

            # Artifacts scanned
            art_titles = [a["title"] for a in detail["artifacts"]]
            self.assertEqual(art_titles, ["walkthrough.md", "implementation_plan.md"])

    def test_audit_detects_all_five_universal_categories_and_fix_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            env = _build_fixture_env(pathlib.Path(td))
            # Create a skill shadow conflict: global cross-build-verify vs workspace copy pointing elsewhere
            shadow_target = env["ws_lens"] / ".agents" / "skills" / "cross-build-verify"
            shadow_target.mkdir(parents=True)
            (shadow_target / "SKILL.md").write_text("---\nname: cross-build-verify\ndescription: Shadowed copy\n---\n# Shadow\n", encoding="utf-8")

            findings = run_audit(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
            )
            cats = [f["category"] for f in findings]
            self.assertIn("dangling_symlink", cats)
            self.assertIn("stale_project", cats)
            self.assertIn("stale_permission", cats)
            self.assertIn("broken_mcp", cats)
            self.assertIn("skill_shadow_conflict", cats)
            # Deleted legacy_hint must NEVER appear
            self.assertNotIn("legacy_hint", cats)

            # Verify fixable / fixAction / fixPayload metadata across all 5 categories
            by_cat = {}
            for f in findings:
                by_cat.setdefault(f["category"], []).append(f)

            self.assertTrue(by_cat["dangling_symlink"][0]["fixable"])
            self.assertEqual(by_cat["dangling_symlink"][0]["fixAction"], "remove_dangling_symlink")
            self.assertIn("path", by_cat["dangling_symlink"][0]["fixPayload"])

            self.assertTrue(by_cat["stale_project"][0]["fixable"])
            self.assertEqual(by_cat["stale_project"][0]["fixAction"], "remove_stale_project")

            self.assertFalse(by_cat["broken_mcp"][0]["fixable"])
            self.assertFalse(by_cat["skill_shadow_conflict"][0]["fixable"])
            self.assertIn("cross-build-verify", by_cat["skill_shadow_conflict"][0]["title"])

            # Exactly 4 universal stale permission grants should be flagged, preserving the 5 valid ones
            stale_perms = by_cat["stale_permission"]
            self.assertEqual(len(stale_perms), 4)
            for sp in stale_perms:
                self.assertTrue(sp["fixable"])
                self.assertEqual(sp["fixAction"], "remove_stale_permission")
                self.assertIn("grantEntry", sp["fixPayload"])
                self.assertNotIn("chat-cli", sp["detail"])
                self.assertNotIn("verify_service.py", sp["detail"])
                self.assertNotIn("adk-runner", sp["detail"])
                self.assertNotIn("config.toml", sp["detail"])
                self.assertNotIn("evaluate_script", sp["detail"])

            # CLI exit 0 and outputs valid JSON
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = audit_main(["--json", "--home", str(env["home"])])
            self.assertEqual(rc, 0)
            cli_data = json.loads(buf.getvalue())
            self.assertTrue(cli_data["ok"])
            self.assertEqual(cli_data["count"], len(findings))

    def test_preview_allowlist_and_http_server_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            env = _build_fixture_env(root)
            store = SessionStore(
                home_dir=env["home"],
                code_root=env["code"],
                global_agents_dir=env["agents"],
                gemini_dir=env["gemini"],
            )

            # 1. Allowed workspace file preview
            status, body = preview_file(str(env["ws_lens"] / "README.md"), store, max_lines=2)
            self.assertEqual(status, 200)
            self.assertTrue(body["ok"])
            self.assertEqual(body["totalLines"], 3)
            self.assertTrue(body["truncated"])
            self.assertEqual(body["content"], "# Agent Lens\nHello world")

            # 2. Allowed symlinked skill resolving into skill-bank (discovered workspace)
            status_sk, body_sk = preview_file(str(env["agents"] / "skills/cross-build-verify/SKILL.md"), store, max_lines=50)
            self.assertEqual(status_sk, 200)
            self.assertTrue(body_sk["ok"])

            # 3. Blocked secret files INSIDE allowed workspace
            for secret_name in (".env", ".env.local", "id_rsa"):
                st, bd = preview_file(str(env["ws_lens"] / secret_name), store)
                self.assertEqual(st, 403, f"{secret_name} must be blocked")
                self.assertFalse(bd["ok"])

            # 4. Blocked traversal escaping workspace
            outside_secret = root / "outside.txt"
            outside_secret.write_text("do not read\n", encoding="utf-8")
            traversal_path = str(env["ws_lens"]) + "/../../../outside.txt"
            st_trav, bd_trav = preview_file(traversal_path, store)
            self.assertEqual(st_trav, 403)
            self.assertFalse(bd_trav["ok"])

            # 5. HTTP dispatch router tests (100% sandbox-safe, zero socket dependency) + CORS & SPA fallback
            static_dir = root / "dist"
            static_dir.mkdir()
            (static_dir / "index.html").write_text("<html><body>SPA</body></html>", encoding="utf-8")

            # Seed one session so /api/sessions/<id> can be tested
            sdir = env["gemini"] / "antigravity" / "brain" / "http-sess-001"
            (sdir / ".system_generated" / "logs").mkdir(parents=True)
            (sdir / "task.md").write_text("# HTTP Session Task\n- Done\n", encoding="utf-8")

            st, hdrs, body_bytes = dispatch_request("OPTIONS", "/api/snapshot", store, static_dir, origin="http://localhost:5173")
            self.assertEqual(st, 204)
            self.assertEqual(hdrs["Access-Control-Allow-Origin"], "http://localhost:5173")

            st, _hdrs, body_bytes = dispatch_request("GET", "/api/health", store, static_dir)
            self.assertEqual(st, 200)
            health = json.loads(body_bytes.decode("utf-8"))
            self.assertTrue(health["ok"])
            self.assertEqual(health["schemaVersion"], SCHEMA_VERSION)

            st, _hdrs, body_bytes = dispatch_request("GET", "/api/snapshot", store, static_dir)
            self.assertEqual(st, 200)
            snap = json.loads(body_bytes.decode("utf-8"))
            self.assertEqual(snap["schemaVersion"], SCHEMA_VERSION)
            self.assertIn("globalBaseline", snap)
            self.assertIn("workspaces", snap)
            self.assertIn("auditFindings", snap)

            st, _hdrs, body_bytes = dispatch_request("GET", "/api/sessions/http-sess-001", store, static_dir)
            self.assertEqual(st, 200)
            sdetail = json.loads(body_bytes.decode("utf-8"))
            self.assertEqual(sdetail["id"], "http-sess-001")
            self.assertEqual(sdetail["schemaVersion"], SCHEMA_VERSION)
            self.assertEqual(sdetail["title"], "HTTP Session Task")

            st, _hdrs, _body_bytes = dispatch_request("GET", "/api/sessions/does-not-exist-999", store, static_dir)
            self.assertEqual(st, 404)

            q_path = quote(str(env["ws_lens"] / "AGENTS.md"), safe="")
            st, _hdrs, body_bytes = dispatch_request("GET", f"/api/preview?path={q_path}&lines=20", store, static_dir)
            self.assertEqual(st, 200)
            prev = json.loads(body_bytes.decode("utf-8"))
            self.assertTrue(prev["ok"])
            self.assertIn("Read-only lens", prev["content"])

            q_gemini = quote(str(env["gemini"] / "GEMINI.md"), safe="")
            st, _hdrs, body_bytes = dispatch_request("GET", f"/api/preview?path={q_gemini}&lines=20", store, static_dir)
            self.assertEqual(st, 200)
            prev_g = json.loads(body_bytes.decode("utf-8"))
            self.assertTrue(prev_g["ok"])
            self.assertIn("Global Guardrails", prev_g["content"])

            q_env = quote(str(env["ws_lens"] / ".env"), safe="")
            st, _hdrs, _body_bytes = dispatch_request("GET", f"/api/preview?path={q_env}", store, static_dir)
            self.assertEqual(st, 403)

            # SPA fallback for non-/api route
            st, hdrs, body_bytes = dispatch_request("GET", "/sessions/abc", store, static_dir)
            self.assertEqual(st, 200)
            self.assertIn("text/html", hdrs["Content-Type"])
            self.assertIn("SPA", body_bytes.decode("utf-8"))

    def test_live_wal_reads_bounty_outcome_join_and_zero_cjk_payloads(self) -> None:
        import re
        from lens_data.bounty.ledger import BountyLedger
        from lens_data.bounty.models import compute_repo_hash

        cjk_re = re.compile(r"[\u4e00-\u9fff]")
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            env = _build_fixture_env(root)
            lens_home = root / "lens-home"
            repo = env["ws_lens"]
            wt = lens_home / "worktrees" / compute_repo_hash(repo) / "dlv-join-01"
            wt.mkdir(parents=True)

            # Seed ledger with a GATE_BLOCKED bounty + 2 strikes (--continue reuse)
            ledger = BountyLedger(lens_home)
            rhash = compute_repo_hash(repo)
            ledger.create_bounty(
                repo_hash=rhash,
                repo_path=str(repo),
                bounty_id="dlv-join-01",
                bounty_file=str(repo / ".bounties" / "dlv-join-01.bounty.md"),
                title="Fix WAL reader",
                mode="deliver",
                status="GATE_BLOCKED",
                strikes=1,
                max_strikes=3,
                worktree_path=str(wt),
                objective="Fix WAL reader in session_store",
                hard_invariants=(),
            )
            ledger.record_gate_run(
                repo_hash=rhash,
                bounty_id="dlv-join-01",
                strike=0,
                stage="unit_tests",
                command="./.harness/merge_gate.sh",
                exit_code=1,
                passed=False,
                reason="Unit test failed",
                duration_ms=1200,
                diagnostics="",
                raw_stdout="",
                raw_stderr="",
                stack_trace="",
                transcript="[strike 0/3] failed",
                report_json="{}",
                started_at="2026-12-05T12:00:00Z",
                created_at="2026-12-05T12:01:00Z",
            )
            ledger.record_gate_run(
                repo_hash=rhash,
                bounty_id="dlv-join-01",
                strike=1,
                stage="ast_grep",
                command="./.harness/merge_gate.sh",
                exit_code=1,
                passed=False,
                reason="ast-grep violation",
                duration_ms=800,
                diagnostics="",
                raw_stdout="",
                raw_stderr="",
                stack_trace="",
                transcript="[strike 1/3] failed",
                report_json="{}",
                started_at="2026-12-05T12:01:30Z",
                created_at="2026-12-05T12:02:00Z",
            )

            # Open conversation_summaries.db in WAL mode and keep an uncheckpointed write live
            db_path = env["gemini"] / "antigravity" / "conversation_summaries.db"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            writer = sqlite3.connect(str(db_path))
            try:
                writer.execute("PRAGMA journal_mode=WAL;")
                writer.execute("PRAGMA wal_autocheckpoint=0;")
                writer.execute(
                    """
                    CREATE TABLE conversation_summaries (
                        conversation_id TEXT PRIMARY KEY,
                        title TEXT, preview TEXT, step_count INTEGER,
                        last_modified_time TEXT, workspace_uris TEXT, status TEXT,
                        source TEXT, project_id TEXT, agent_name TEXT,
                        parent_conversation_id TEXT, nesting_depth INTEGER,
                        killed BOOLEAN, app_data_dir TEXT, tags TEXT, raw_summary BLOB
                    )
                    """
                )
                writer.commit()
                # Insert two rows into WAL (uncheckpointed): one bounty_exec linked, one human running
                writer.execute(
                    """
                    INSERT INTO conversation_summaries VALUES (
                        'bounty-sess-wal', 'Bounty exec session', 'Execute bounty', 8,
                        '2026-12-05T12:01:50Z', ?, 'CASCADE_RUN_STATUS_IDLE',
                        'cli', '', '', '', 0, 0, 'antigravity', '[]', NULL
                    )
                    """,
                    (json.dumps([wt.as_uri()]),),
                )
                writer.execute(
                    """
                    INSERT INTO conversation_summaries VALUES (
                        'human-sess-wal', 'Human live session', 'Inspect logs', 4,
                        '2026-12-05T12:05:00Z', ?, 'CASCADE_RUN_STATUS_RUNNING',
                        'desktop', '', '', '', 0, 0, 'antigravity', '[]', NULL
                    )
                    """,
                    (json.dumps([repo.as_uri()]),),
                )
                writer.commit()

                store = SessionStore(
                    home_dir=env["home"],
                    code_root=env["code"],
                    global_agents_dir=env["agents"],
                    gemini_dir=env["gemini"],
                )
                snap = store.get_snapshot(include_system=True, repo_path=repo, agent_lens_home=lens_home)
                by_id = {s["id"]: s for s in snap["sessions"]}
                # Live WAL rows must be visible immediately (mode=ro, not immutable=1)
                self.assertIn("human-sess-wal", by_id)
                self.assertEqual(by_id["human-sess-wal"]["outcome"]["kind"], "running")
                self.assertIn("bounty-sess-wal", by_id)
                b_out = by_id["bounty-sess-wal"]["outcome"]
                self.assertEqual(b_out["kind"], "blocked")
                self.assertEqual(b_out["stage"], "ast_grep")
                self.assertEqual(b_out["strike"], 1)
                self.assertEqual(b_out["bountyId"], "dlv-join-01")

                # Contract check: ZERO CJK characters in /api/snapshot & /api/sessions/<id> payloads
                snap_text = json.dumps(snap, ensure_ascii=False)
                self.assertIsNone(cjk_re.search(snap_text), f"CJK leaked in snapshot payload: {cjk_re.findall(snap_text)[:10]}")

                det = store.get_session_detail("bounty-sess-wal", repo_path=repo, agent_lens_home=lens_home)
                self.assertIsNotNone(det)
                assert det is not None
                self.assertEqual(det["outcome"]["kind"], "blocked")
                det_text = json.dumps(det, ensure_ascii=False)
                self.assertIsNone(cjk_re.search(det_text), f"CJK leaked in session detail payload: {cjk_re.findall(det_text)[:10]}")
            finally:
                writer.close()

    def test_bounty_session_strike_attribution_excludes_verify_and_back_to_back_overlap(self) -> None:
        from lens_data.bounty.ledger import BountyLedger
        from lens_data.bounty.models import compute_repo_hash
        from lens_data.schema import parse_iso_timestamp
        from lens_data.session_store import _build_bounty_outcome, _join_session_to_ledger

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            env = _build_fixture_env(root)
            lens_home = root / "lens-home"
            repo = env["ws_lens"]
            rhash = compute_repo_hash(repo)
            wt = lens_home / "worktrees" / rhash / "dlv-swarm-live"
            wt.mkdir(parents=True)

            ledger = BountyLedger(lens_home)
            brow = ledger.create_bounty(
                repo_hash=rhash,
                repo_path=str(repo),
                bounty_id="dlv-swarm-live",
                bounty_file=str(repo / ".bounties" / "dlv-swarm-live.bounty.md"),
                title="Swarm strike attribution",
                mode="deliver",
                status="MERGED",
                strikes=5,
                max_strikes=5,
                worktree_path=str(wt),
                objective="Verify exact strike attribution",
                hard_invariants=(),
            )
            ledger.update_bounty(rhash, "dlv-swarm-live", session_id="08a77415")
            brow = ledger.get_bounty(rhash, "dlv-swarm-live")
            assert brow is not None

            # Strike 3 (0-based): 13:35:00Z -> 13:37:00Z
            ledger.record_gate_run(
                repo_hash=rhash,
                bounty_id="dlv-swarm-live",
                strike=3,
                stage="unit_tests",
                command="./.harness/merge_gate.sh",
                exit_code=1,
                passed=False,
                reason="failed",
                duration_ms=1000,
                diagnostics="",
                raw_stdout="",
                raw_stderr="",
                stack_trace="",
                transcript="[strike 3/5] failed",
                report_json="{}",
                started_at="2026-12-05T13:35:00Z",
                created_at="2026-12-05T13:37:00Z",
            )
            # Back-to-back Strike 4 (0-based): starts 2.77s later at 13:37:02.77Z -> 13:39:00Z
            ledger.record_gate_run(
                repo_hash=rhash,
                bounty_id="dlv-swarm-live",
                strike=4,
                stage="merge_gate",
                command="./.harness/merge_gate.sh",
                exit_code=0,
                passed=True,
                reason="passed",
                duration_ms=1000,
                diagnostics="",
                raw_stdout="",
                raw_stderr="",
                stack_trace="",
                transcript="[strike 4/5] passed",
                report_json="{}",
                started_at="2026-12-05T13:37:02.77Z",
                created_at="2026-12-05T13:39:00Z",
            )
            # Manual verify & merge rebase gate rows carry strike=5 (brow["strikes"])
            ledger.record_gate_run(
                repo_hash=rhash,
                bounty_id="dlv-swarm-live",
                strike=5,
                stage="merge_gate",
                command="./.harness/merge_gate.sh",
                exit_code=0,
                passed=True,
                reason="manual verify passed",
                duration_ms=500,
                diagnostics="",
                raw_stdout="",
                raw_stderr="",
                stack_trace="",
                transcript="[manual_verify] passed",
                report_json="{}",
                started_at="2026-12-05T13:40:00Z",
                created_at="2026-12-05T13:40:10Z",
            )
            ledger.record_gate_run(
                repo_hash=rhash,
                bounty_id="dlv-swarm-live",
                strike=5,
                stage="merge_rebase_gate",
                command="./.harness/merge_gate.sh",
                exit_code=0,
                passed=True,
                reason="rebase passed",
                duration_ms=500,
                diagnostics="",
                raw_stdout="",
                raw_stderr="",
                stack_trace="",
                transcript="[merge_rebase_gate] passed",
                report_json="{}",
                started_at="2026-12-05T13:41:00Z",
                created_at="2026-12-05T13:41:10Z",
            )

            # Session 15c7ca86 (13:35:10Z..13:37:00Z) must NOT bleed into back-to-back strike 4
            s_a_start = parse_iso_timestamp("2026-12-05T13:35:10Z")
            s_a_end = parse_iso_timestamp("2026-12-05T13:37:00Z")
            join_a = _join_session_to_ledger(
                {"id": "15c7ca86", "status": "idle"},
                [str(wt)],
                s_a_start,
                s_a_end,
                [brow],
                lens_home,
            )
            self.assertIsNotNone(join_a)
            assert join_a is not None
            out_a = _build_bounty_outcome(join_a[0], join_a[1])
            self.assertEqual(out_a["strike"], 3)
            self.assertEqual(out_a["maxStrikes"], 5)

            # Session 08a77415 (explicit_sid, 13:37:05Z..13:38:55Z) must get strike=4 (never strike=5 -> Strike 6/5!)
            s_b_start = parse_iso_timestamp("2026-12-05T13:37:05Z")
            s_b_end = parse_iso_timestamp("2026-12-05T13:38:55Z")
            join_b = _join_session_to_ledger(
                {"id": "08a77415", "status": "idle"},
                [str(wt)],
                s_b_start,
                s_b_end,
                [brow],
                lens_home,
            )
            self.assertIsNotNone(join_b)
            assert join_b is not None
            out_b = _build_bounty_outcome(join_b[0], join_b[1])
            self.assertEqual(out_b["strike"], 4)
            self.assertEqual(out_b["maxStrikes"], 5)

            # Fallback clamping when no exec runs exist: strike=5 with maxStrikes=5 clamps to 4 (Strike 5/5)
            clamped = _build_bounty_outcome(brow, [])
            self.assertEqual(clamped["strike"], 4)

    def test_snapshot_batches_ledger_reads_caps_realpath_calls_and_preserves_parity(self) -> None:
        from unittest import mock

        from lens_data import session_store as ss
        from lens_data.bounty.ledger import BountyLedger
        from lens_data.bounty.models import compute_repo_hash

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            env = _build_fixture_env(root)
            lens_home = root / "lens-home"
            repo = env["ws_lens"]
            rhash = compute_repo_hash(repo)
            wt_root = lens_home / "worktrees" / rhash
            wt_root.mkdir(parents=True, exist_ok=True)

            ledger = BountyLedger(lens_home)
            num_bounties = 50
            num_sessions = 40
            wt_paths = []
            for i in range(num_bounties):
                bid = f"bty-{i:03d}"
                wt = wt_root / bid
                wt.mkdir(parents=True, exist_ok=True)
                wt_paths.append(wt)
                ledger.create_bounty(
                    repo_hash=rhash,
                    repo_path=str(repo),
                    bounty_id=bid,
                    bounty_file=str(repo / ".bounties" / f"{bid}.bounty.md"),
                    title=f"Bounty {bid}",
                    mode="deliver",
                    status="READY_TO_MERGE" if i % 2 == 0 else "GATE_BLOCKED",
                    strikes=2,
                    max_strikes=3,
                    worktree_path=str(wt),
                    base_commit="deadbeef",
                    head_commit="deadbeef",
                    objective=f"Deliver {bid}",
                    hard_invariants=(),
                )
                if i < num_sessions:
                    ledger.update_bounty(rhash, bid, session_id=f"sess-{i:03d}")
                # Leave bounty 49 with 0 gate_runs to ensure empty-runs bounties do not fallback to per-bounty SQLite reads
                if i < num_bounties - 1:
                    for r in range(4):
                        passed = (r == 3) and (i % 2 == 0)
                        ledger.record_gate_run(
                            repo_hash=rhash,
                            bounty_id=bid,
                            strike=r,
                            stage="merge_gate" if passed else "unit_tests",
                            command="./.harness/merge_gate.sh",
                            exit_code=0 if passed else 1,
                            passed=passed,
                            reason="passed" if passed else "failed",
                            duration_ms=250 + r * 50,
                            diagnostics="",
                            raw_stdout="",
                            raw_stderr="",
                            stack_trace="",
                            transcript=f"[strike {r}/3]",
                            report_json="{}",
                            started_at=f"2026-12-05T10:{r:02d}:00Z",
                            created_at=f"2026-12-05T10:{r:02d}:30Z",
                        )

            brain_root = env["gemini"] / "antigravity" / "brain"
            now_ts = time.time() + 60.0
            for i in range(num_sessions):
                sid = f"sess-{i:03d}"
                logs_dir = brain_root / sid / ".system_generated" / "logs"
                logs_dir.mkdir(parents=True, exist_ok=True)
                wt = wt_paths[i]
                tp = logs_dir / "transcript.jsonl"
                tp.write_text(
                    json.dumps({
                        "step_index": 0,
                        "timestamp": "2026-12-05T10:03:10Z",
                        "type": "user_input",
                        "content": f"Work on bty-{i:03d}",
                        "workspace_uris": [wt.as_uri(), wt.as_uri()],
                    }) + "\n",
                    encoding="utf-8",
                )
                os.utime(tp, (now_ts + i, now_ts + i))
                os.utime(brain_root / sid, (now_ts + i, now_ts + i))

            store = SessionStore(
                home_dir=env["home"],
                code_root=env["code"],
                gemini_dir=env["gemini"],
                global_agents_dir=env["agents"],
            )

            with ss._WORKTREE_DIFF_CACHE_LOCK:
                ss._WORKTREE_DIFF_CACHE.clear()
            with ss._STORE_CACHE_LOCK:
                ss._SNAPSHOT_CACHE.clear()
                ss._PARSED_TRANSCRIPT_CACHE.clear()
                ss._FS_BRAIN_ROW_CACHE.clear()
            ss._TRANSCRIPT_SIGNAL_CACHE.clear()

            orig_connect = sqlite3.connect
            orig_realpath = os.path.realpath
            orig_subproc_run = subprocess.run
            counts = {"ledger_connects": 0, "realpath_calls": 0, "git_diffs": 0}

            def counted_connect(database, *args, **kwargs):
                if "ledger.db" in str(database):
                    counts["ledger_connects"] += 1
                return orig_connect(database, *args, **kwargs)

            def counted_realpath(path, *args, **kwargs):
                counts["realpath_calls"] += 1
                return orig_realpath(path, *args, **kwargs)

            def fake_git_diff(cmd, *args, **kwargs):
                if isinstance(cmd, (list, tuple)) and "diff" in cmd and "--numstat" in cmd:
                    counts["git_diffs"] += 1
                    return subprocess.CompletedProcess(cmd, 0, stdout="3\t1\tREADME.md\n", stderr="")
                return orig_subproc_run(cmd, *args, **kwargs)

            with (
                mock.patch("lens_data.session_store.sqlite3.connect", side_effect=counted_connect),
                mock.patch("lens_data.session_store.os.path.realpath", side_effect=counted_realpath),
                mock.patch("lens_data.session_store.subprocess.run", side_effect=fake_git_diff),
            ):
                snap = store.get_snapshot(
                    limit=50,
                    include_system=True,
                    repo_path=repo,
                    agent_lens_home=lens_home,
                )

            self.assertLessEqual(
                counts["ledger_connects"],
                2,
                f"Expected <= 2 read-only connections to ledger.db, got {counts['ledger_connects']}",
            )
            self.assertLess(
                counts["realpath_calls"],
                600,
                f"Expected < 600 os.path.realpath calls (O(S+B), not O(S*B)), got {counts['realpath_calls']}",
            )
            self.assertEqual(counts["git_diffs"], num_bounties)

            # Verify indexed/batched outcome & worktreeDiffSummary parity against direct unindexed lookup
            bounties = ss._read_all_ledger_bounties_ro(lens_home)
            bounty_index = ss._build_ledger_bounty_index(bounties, {})
            gate_runs_by_key = ss._read_ledger_gate_runs_batch_ro(
                lens_home, [(str(b["repo_hash"]), str(b["id"])) for b in bounties]
            )
            # Missing ledger.db returns empty lists for each key without raising
            missing_batch = ss._read_ledger_gate_runs_batch_ro(root / "nonexistent-home", [(rhash, "bty-000")])
            self.assertEqual(missing_batch, {(rhash, "bty-000"): []})

            with mock.patch("lens_data.session_store.subprocess.run", side_effect=fake_git_diff):
                for idx in (0, 1, 15, 39):
                    base_target = {
                        "id": f"sess-{idx:03d}",
                        "status": "idle",
                        "anomalySeverity": "none",
                        "lastModifiedIso": "2026-12-05T10:03:20Z",
                    }
                    t_direct = dict(base_target)
                    t_indexed = dict(base_target)
                    wt_str = str(wt_paths[idx])
                    ss._apply_ledger_outcome(
                        t_direct,
                        row_meta={"workspace_uris": [wt_paths[idx].as_uri()]},
                        ws_hints=[wt_str],
                        matched_ws=None,
                        start_ts=None,
                        ledger_bounties=bounties,
                        eff_home=lens_home,
                        direct_edits=1,
                        subagent_edits=0,
                        last_turn_err=False,
                        unres_cat="none",
                    )
                    ss._apply_ledger_outcome(
                        t_indexed,
                        row_meta={"workspace_uris": [wt_paths[idx].as_uri()]},
                        ws_hints=[wt_str],
                        matched_ws=None,
                        start_ts=None,
                        ledger_bounties=bounties,
                        eff_home=lens_home,
                        direct_edits=1,
                        subagent_edits=0,
                        last_turn_err=False,
                        unres_cat="none",
                        bounty_index=bounty_index,
                        gate_runs_by_key=gate_runs_by_key,
                        realpath_cache={},
                    )
                    self.assertEqual(t_indexed, t_direct)
                    self.assertEqual(t_indexed["linkedCardId"], f"bty-{idx:03d}")
                    self.assertEqual(t_indexed["worktreeDiffSummary"]["filesChanged"], 1)

            # Verify snapshot sessions contain expected linkedCardId, outcome, and worktreeDiffSummary
            snap_by_id = {s["id"]: s for s in snap["sessions"]}
            self.assertIn("sess-000", snap_by_id)
            self.assertEqual(snap_by_id["sess-000"]["linkedCardId"], "bty-000")
            self.assertEqual(snap_by_id["sess-000"]["outcome"]["bountyId"], "bty-000")
            self.assertEqual(snap_by_id["sess-000"]["worktreeDiffSummary"]["filesChanged"], 1)

    def test_worktree_diff_cache_thread_safety_and_size_cap(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        from unittest import mock

        from lens_data import session_store as ss

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            brows = []
            for i in range(12):
                repo_dir = root / f"repo-{i:02d}"
                repo_dir.mkdir(parents=True)
                brows.append({
                    "id": f"bty-{i:02d}",
                    "base_commit": "abc123",
                    "head_commit": "def456",
                    "repo_path": str(repo_dir),
                })

            def fake_diff(cmd, *args, **kwargs):
                time.sleep(0.002)
                return subprocess.CompletedProcess(cmd, 0, stdout="2\t1\ta.py\n", stderr="")

            with ss._WORKTREE_DIFF_CACHE_LOCK:
                ss._WORKTREE_DIFF_CACHE.clear()

            with (
                mock.patch.object(ss, "_MAX_WORKTREE_DIFF_CACHE", 4),
                mock.patch("lens_data.session_store.subprocess.run", side_effect=fake_diff),
            ):
                with ThreadPoolExecutor(max_workers=8) as pool:
                    futs = [pool.submit(ss._compute_worktree_diff_summary_ro, brow) for brow in brows * 3]
                    results = [f.result() for f in futs]

                for res in results:
                    self.assertIsNotNone(res)
                    assert res is not None
                    self.assertEqual(res["filesChanged"], 1)
                    self.assertEqual(res["totalAdditions"], 2)
                    self.assertEqual(res["totalDeletions"], 1)

                with ss._WORKTREE_DIFF_CACHE_LOCK:
                    self.assertLessEqual(len(ss._WORKTREE_DIFF_CACHE), 4)
                    self.assertGreater(len(ss._WORKTREE_DIFF_CACHE), 0)

    def test_worktree_diff_cache_preserves_bounty_id_and_skips_error_caching(self) -> None:
        from unittest import mock
        from lens_data import session_store as ss

        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = pathlib.Path(tmp) / "repo"
            repo_dir.mkdir()
            with ss._WORKTREE_DIFF_CACHE_LOCK:
                ss._WORKTREE_DIFF_CACHE.clear()

            brow_a = {"id": "bounty-alpha", "repo_path": str(repo_dir), "base_commit": "aaa111", "head_commit": "bbb222"}
            brow_b = {"id": "bounty-beta", "repo_path": str(repo_dir), "base_commit": "aaa111", "head_commit": "bbb222"}

            # Transient git failure must NOT be cached as None; immutable commit range caches pure stats
            fail_proc = mock.Mock(returncode=1, stdout="", stderr="fatal: transient")
            ok_proc = mock.Mock(returncode=0, stdout="4\t2\tsrc/app.py\n", stderr="")
            with mock.patch.object(ss.subprocess, "run", side_effect=[fail_proc, ok_proc]) as run_mock:
                self.assertIsNone(ss._compute_worktree_diff_summary_ro(brow_a))
                res_a = ss._compute_worktree_diff_summary_ro(brow_a)
                res_b = ss._compute_worktree_diff_summary_ro(brow_b)

            self.assertEqual(run_mock.call_count, 2)
            assert res_a is not None and res_b is not None
            self.assertEqual(res_a["bountyId"], "bounty-alpha")
            self.assertEqual(res_b["bountyId"], "bounty-beta")
            self.assertEqual(res_a["filesChanged"], 1)
            self.assertEqual(res_a["totalAdditions"], 4)
            self.assertEqual(res_a["totalDeletions"], 2)

            # Live worktree diffs must NOT be stale-cached across calls even when root dir mtime is unchanged
            wt_dir = pathlib.Path(tmp) / "live-wt"
            wt_dir.mkdir()
            brow_wt = {"id": "bounty-live", "worktree_path": str(wt_dir), "base_commit": "aaa111", "head_commit": ""}
            p1 = mock.Mock(returncode=0, stdout="1\t0\ta.py\n", stderr="")
            p2 = mock.Mock(returncode=0, stdout="5\t1\ta.py\n", stderr="")
            with mock.patch.object(ss.subprocess, "run", side_effect=[p1, p2]) as wt_mock:
                r1 = ss._compute_worktree_diff_summary_ro(brow_wt)
                r2 = ss._compute_worktree_diff_summary_ro(brow_wt)
            self.assertEqual(wt_mock.call_count, 2)
            assert r1 is not None and r2 is not None
            self.assertEqual(r1["totalAdditions"], 1)
            self.assertEqual(r2["totalAdditions"], 5)

            # invalidate_session_store_caches clears _WORKTREE_DIFF_CACHE
            ss.invalidate_session_store_caches()
            with ss._WORKTREE_DIFF_CACHE_LOCK:
                self.assertEqual(len(ss._WORKTREE_DIFF_CACHE), 0)

    def test_cross_repo_same_bounty_id_produces_unique_synthetic_session_ids_and_legacy_gate_runs_fallback(self) -> None:
        from lens_data import session_store as ss
        from lens_data.bounty.ledger import BountyLedger

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / "home"
            lens_home = root / "lens-home"
            code_root = home / "code"
            repo_a = code_root / "alpha"
            repo_b = code_root / "beta"
            for r in (repo_a, repo_b):
                (r / ".git").mkdir(parents=True, exist_ok=True)
            ledger = BountyLedger(lens_home)
            rh_a, rh_b = "aaaa1111aaaa1111", "bbbb2222bbbb2222"
            now = "2026-12-20T12:00:00Z"
            for rh, rp, obj in ((rh_a, repo_a, "Alpha task"), (rh_b, repo_b, "Beta task")):
                ledger.create_bounty(
                    repo_hash=rh,
                    repo_path=str(rp),
                    bounty_id="shared-id",
                    bounty_file=".bounties/shared-id.bounty.md",
                    title=obj,
                    mode="deliver",
                    status="READY_TO_MERGE",
                    max_strikes=2,
                    objective=obj,
                    hard_invariants=(),
                    strikes=0,
                    branch_name="bounty/deliver/shared-id",
                    worktree_path=str(lens_home / "worktrees" / rh / "shared-id"),
                )

            store = SessionStore(home_dir=home, code_root=code_root, gemini_dir=home / ".gemini", global_agents_dir=home / ".agents")
            ss.invalidate_session_store_caches()
            snap = store.get_snapshot(include_system=True, agent_lens_home=lens_home)
            syn = [s for s in snap["sessions"] if s.get("linkedCardId") == "shared-id"]
            self.assertEqual(len(syn), 2)
            syn_ids = [s["id"] for s in syn]
            self.assertEqual(len(set(syn_ids)), 2, f"Duplicate synthetic session IDs: {syn_ids}")
            self.assertIn(f"bounty-run-{rh_a[:8]}-shared-id", syn_ids)
            self.assertIn(f"bounty-run-{rh_b[:8]}-shared-id", syn_ids)

            # Detail lookup resolves each scoped synthetic session ID to the right repo's bounty
            det_a = store.get_session_detail(f"bounty-run-{rh_a[:8]}-shared-id", agent_lens_home=lens_home)
            det_b = store.get_session_detail(f"bounty-run-{rh_b[:8]}-shared-id", agent_lens_home=lens_home)
            assert det_a is not None and det_b is not None
            self.assertEqual(det_a["bountyObjective"], "Alpha task")
            self.assertEqual(det_b["bountyObjective"], "Beta task")

            # Legacy gate_runs schema (missing timeout_kind & transcript_entry_json) falls back cleanly
            legacy_home = root / "legacy-home"
            legacy_home.mkdir()
            with sqlite3.connect(legacy_home / "ledger.db") as con:
                con.execute(
                    "CREATE TABLE gate_runs ("
                    "run_id INTEGER PRIMARY KEY, repo_hash TEXT, bounty_id TEXT, strike INTEGER, "
                    "stage TEXT, passed INTEGER, duration_ms INTEGER, created_at TEXT, transcript TEXT)"
                )
                con.execute(
                    "INSERT INTO gate_runs VALUES (1, 'rh1', 'b1', 0, 'unit_tests', 1, 500, ?, '')",
                    (now,),
                )
                con.commit()
            batch_res = ss._read_ledger_gate_runs_summary_batch_ro(legacy_home, [("rh1", "b1")])
            self.assertIsNotNone(batch_res)
            assert batch_res is not None
            self.assertEqual(len(batch_res[("rh1", "b1")]), 1)
            single_res = ss._read_ledger_gate_runs_summary_ro(legacy_home, "rh1", "b1")
            self.assertEqual(len(single_res), 1)

    def test_mock_conversations_endpoint_and_sync_readonly_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = SessionStore(home_dir=root, code_root=root / "code")
            st_list, _, raw_list = dispatch_request(
                "GET",
                "/api/conversations?q=cherry-pick",
                store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                mock_only=True,
            )
            self.assertEqual(st_list, 200)
            payload = json.loads(raw_list.decode("utf-8"))
            self.assertTrue(payload["ready"])
            self.assertGreaterEqual(payload["total"], 1)
            self.assertEqual(payload["items"][0]["id"], "sess-dlv-ready-001")

            st_thread, _, raw_thread = dispatch_request(
                "GET",
                "/api/conversations?id=sess-dlv-ready-001&turn=1",
                store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                mock_only=True,
            )
            self.assertEqual(st_thread, 200)
            thread = json.loads(raw_thread.decode("utf-8"))
            self.assertEqual(thread["item"]["id"], "sess-dlv-ready-001")
            self.assertGreaterEqual(len(thread["messages"]), 2)

            st_sync, _, _ = dispatch_request(
                "POST",
                "/api/conversations/sync",
                store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                mock_only=True,
            )
            self.assertEqual(st_sync, 403)


if __name__ == "__main__":
    unittest.main()
