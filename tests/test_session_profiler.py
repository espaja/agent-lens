#!/usr/bin/env python3
"""Unit tests for deterministic local Antigravity session & context-tax profiler."""

from __future__ import annotations

import io
import json
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from typing import Any, Dict, List, Sequence, Tuple
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import os  # noqa: E402

from lens_data.bounty.engine import cli_main  # noqa: E402
from lens_data.config_scanner import invalidate_config_scanner_cache, scan_workspaces  # noqa: E402
from lens_data.profiler import format_profile_report, profile_sessions, split_skill_tokens  # noqa: E402
from lens_data import session_store as session_store_mod  # noqa: E402
from lens_data.session_store import SessionStore, clear_transcript_signal_cache, invalidate_session_store_caches  # noqa: E402
from lens_data.settings import clear_settings_cache  # noqa: E402


def _write_skill(skill_dir: pathlib.Path, name: str, desc: str, body_lines: int = 80) -> pathlib.Path:
    skill_dir.mkdir(parents=True, exist_ok=True)
    body = "\n".join(f"Step {i}: deterministic workflow instruction line for {name}." for i in range(body_lines))
    md = f"---\nname: {name}\ndescription: >-\n  {desc}\n---\n\n# {name}\n\n{body}\n"
    sk_md = skill_dir / "SKILL.md"
    sk_md.write_text(md, encoding="utf-8")
    return sk_md


def _write_transcript(brain_root: pathlib.Path, conv_id: str, events: Sequence[Dict[str, Any]]) -> pathlib.Path:
    logs_dir = brain_root / conv_id / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    tp = logs_dir / "transcript.jsonl"
    tp.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in events) + "\n", encoding="utf-8")
    return tp


def _create_summaries_db(db_path: pathlib.Path, rows: Sequence[Dict[str, Any]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path))
    try:
        con.execute(
            """
            CREATE TABLE conversation_summaries (
                conversation_id TEXT PRIMARY KEY,
                title TEXT,
                preview TEXT,
                step_count INTEGER,
                last_modified_time TEXT,
                workspace_uris TEXT,
                status TEXT,
                source TEXT,
                project_id TEXT,
                agent_name TEXT,
                parent_conversation_id TEXT,
                nesting_depth INTEGER,
                killed INTEGER,
                app_data_dir TEXT,
                tags TEXT,
                raw_summary BLOB
            )
            """
        )
        for r in rows:
            con.execute(
                """
                INSERT INTO conversation_summaries (
                    conversation_id, title, preview, step_count, last_modified_time,
                    workspace_uris, status, source, project_id, agent_name,
                    parent_conversation_id, nesting_depth, killed, app_data_dir, tags, raw_summary
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    r["conversation_id"],
                    r.get("title", ""),
                    r.get("preview", ""),
                    int(r.get("step_count", 4)),
                    r.get("last_modified_time", "2026-12-12T12:00:00Z"),
                    json.dumps(r.get("workspace_uris", [])),
                    r.get("status", "CASCADE_RUN_STATUS_IDLE"),
                    r.get("source", "chat"),
                    r.get("project_id", ""),
                    r.get("agent_name", ""),
                    r.get("parent_conversation_id", ""),
                    int(r.get("nesting_depth", 0)),
                    int(r.get("killed", 0)),
                    r.get("app_data_dir", "antigravity"),
                    json.dumps(r.get("tags", [])),
                    r.get("raw_summary", b""),
                ),
            )
        con.commit()
    finally:
        con.close()


class TestSessionProfiler(unittest.TestCase):
    def setUp(self) -> None:
        invalidate_config_scanner_cache()
        clear_transcript_signal_cache()
        invalidate_session_store_caches()

    def test_split_skill_tokens_separates_frontmatter_preload_from_body(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sk_md = _write_skill(
                pathlib.Path(td) / "demo-skill",
                "demo-skill",
                "Short catalog summary loaded in system prompt on turn 1.",
                body_lines=120,
            )
            preload_tok, body_tok = split_skill_tokens(sk_md)
            self.assertGreaterEqual(preload_tok, 20)
            self.assertLess(preload_tok, 100)
            self.assertGreater(body_tok, 1200)

    def test_profile_sessions_denoises_gateway_eof_and_idle_gaps_and_expands_all_zombies(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            code_root = home / "code"
            repo = code_root / "person" / "alpha"
            other_repo = code_root / "person" / "beta"
            gemini_dir = home / ".gemini"
            agents_dir = home / ".agents"
            brain_root = gemini_dir / "antigravity" / "brain"

            for rdir in (repo, other_repo):
                rdir.mkdir(parents=True, exist_ok=True)
                subprocess.run(["git", "init", "-q"], cwd=str(rdir), check=True)

            gemini_dir.mkdir(parents=True, exist_ok=True)
            (gemini_dir / "GEMINI.md").write_text("# Global Rules\n" + ("Keep builds deterministic.\n" * 30), encoding="utf-8")
            (repo / "AGENTS.md").write_text("# Repo Rules\n" + ("Run unit tests before commit.\n" * 240), encoding="utf-8")

            # 5 unused global skills + 1 unused plugin skill + 1 unused MCP = 7 zombies (>5 to verify no [:5] truncation)
            for z_idx in range(1, 6):
                _write_skill(
                    agents_dir / "skills" / f"zombie-global-{z_idx}",
                    f"zombie-global-{z_idx}",
                    f"Unused global skill {z_idx}.",
                    body_lines=50,
                )
            plugin_dir = gemini_dir / "plugins" / "world-plugin"
            _write_skill(plugin_dir / "skills" / "genie-world", "genie-world", "Unused plugin skill.", body_lines=70)
            (gemini_dir / "config").mkdir(parents=True, exist_ok=True)
            (gemini_dir / "config" / "config.json").write_text(
                json.dumps({"plugins": {"world-plugin": {"enabled": True, "path": str(plugin_dir)}}}),
                encoding="utf-8",
            )

            _write_skill(agents_dir / "skills" / "dup-skill", "dup-skill", "Mounted globally and in workspace.", body_lines=40)
            _write_skill(repo / ".agents" / "skills" / "dup-skill", "dup-skill", "Mounted globally and in workspace.", body_lines=40)
            active_ws_md = _write_skill(repo / ".agents" / "skills" / "active-skill", "active-skill", "Used in repo sessions.", body_lines=60)

            (gemini_dir / "config" / "mcp_config.json").write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "unused-mcp": {"command": "npx", "args": ["-y", "unused-mcp"]},
                            "active-mcp": {"command": "npx", "args": ["-y", "active-mcp"]},
                        }
                    }
                ),
                encoding="utf-8",
            )

            now_ts = 1797076800.0  # 2026-12-13T12:00:00Z
            db_rows: List[Dict[str, Any]] = []

            # Session 1: active-skill + active-mcp, benign grep exit 1, spin loop (3 pytest fails), active heavy turn (240s), file churn (5 edits)
            s1_events: List[Dict[str, Any]] = [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "created_at": "2026-12-12T10:00:00Z",
                    "workspacePaths": [str(repo)],
                    "content": "<USER_REQUEST>Refactor parser and run checks</USER_REQUEST>",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-12T10:00:10Z",
                    "input_tokens": 2000,
                    "cache_read_tokens": 8000,
                    "output_tokens": 400,
                    "tool_calls": [
                        {"name": "client:view_file", "args": {"AbsolutePath": str(active_ws_md)}},
                        {"name": "mcp__active-mcp__query", "args": {"q": "status"}},
                        {"name": "client:run_command", "args": {"CommandLine": "grep -q missing_symbol src/app.py"}},
                    ],
                },
                {
                    "step_index": 2,
                    "type": "GENERIC",
                    "created_at": "2026-12-12T10:00:12Z",
                    "exit_code": 1,
                    "content": "Command exited with code 1",
                },
            ]
            target_py = str(repo / "src" / "engine.py")
            for edit_i in range(5):
                s1_events.append(
                    {
                        "step_index": 3 + edit_i,
                        "type": "PLANNER_RESPONSE",
                        "created_at": f"2026-12-12T10:01:{10 + edit_i:02d}Z",
                        "tool_calls": [
                            {
                                "name": "client:replace_file_content",
                                "args": {"TargetFile": target_py, "TargetContent": "old = 1", "ReplacementContent": "new = 2\nextra = 3"},
                            },
                            {"name": "client:write_to_file", "args": {"TargetFile": "/tmp/ephemeral_scratch.txt", "Content": "ignore"}},
                        ],
                    }
                )
            for fail_i in range(3):
                s1_events.append(
                    {
                        "step_index": 10 + fail_i * 2,
                        "type": "PLANNER_RESPONSE",
                        "created_at": f"2026-12-12T10:02:{10 + fail_i * 5:02d}Z",
                        "tool_calls": [{"name": "client:run_command", "args": {"CommandLine": "pytest tests/test_core.py"}}],
                    }
                )
                s1_events.append(
                    {
                        "step_index": 11 + fail_i * 2,
                        "type": "GENERIC",
                        "created_at": f"2026-12-12T10:02:{12 + fail_i * 5:02d}Z",
                        "exit_code": 1,
                        "content": "AssertionError: expected status 200\nCommand exited with code 1",
                    }
                )
            s1_events.append({"step_index": 20, "type": "PLANNER_RESPONSE", "created_at": "2026-12-12T10:04:00Z", "content": "Done"})
            _write_transcript(brain_root, "sess-human-01", s1_events)
            db_rows.append({"conversation_id": "sess-human-01", "title": "Refactor parser", "last_modified_time": "2026-12-12T10:04:00Z", "workspace_uris": [repo.as_uri()]})

            # Sessions 2..5:
            # - Session 2 invokes @dup-skill, has recurring pytest failure
            # - Session 3 invokes `schedule` tool followed by 2 upstream streamGenerateContent EOF retries AND a 2-hour human overnight gap (7200s) with only 15s active work!
            for idx in range(2, 6):
                sid = f"sess-human-0{idx}"
                prompt = "Use @dup-skill to check bundle" if idx == 2 else f"Routine task {idx}"
                evs: List[Dict[str, Any]] = [
                    {"step_index": 0, "type": "USER_INPUT", "created_at": f"2026-12-11T0{idx}:00:00Z", "workspacePaths": [str(repo)], "content": f"<USER_REQUEST>{prompt}</USER_REQUEST>"},
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": f"2026-12-11T0{idx}:00:15Z",
                        "input_tokens": 1000,
                        "cache_read_tokens": 4000,
                        "output_tokens": 200,
                        "tool_calls": (
                            [{"name": "client:run_command", "args": {"CommandLine": "pytest tests/test_core.py"}}]
                            if idx == 2
                            else ([{"name": "schedule", "args": {"task": "check"}}] if idx == 3 else [])
                        ),
                    },
                ]
                if idx == 2:
                    evs.append({"step_index": 2, "type": "GENERIC", "created_at": "2026-12-11T02:00:20Z", "exit_code": 1, "content": "AssertionError: expected status 200\nCommand exited with code 1"})
                elif idx == 3:
                    evs.extend(
                        [
                            {
                                "step_index": 2,
                                "type": "ERROR_MESSAGE",
                                "status": "ERROR",
                                "created_at": "2026-12-11T03:00:16Z",
                                "content": 'API error (attempt 1): request failed: Post "https://daily-cloudcode-pa.googleapis.com/v1internal:streamGenerateContent?alt=sse": EOF',
                            },
                            {
                                "step_index": 3,
                                "type": "ERROR_MESSAGE",
                                "status": "ERROR",
                                "created_at": "2026-12-11T03:00:18Z",
                                "content": 'API error (attempt 2): request failed: Post "https://oauth2.googleapis.com/token": EOF',
                            },
                            # 2-hour human idle gap (03:00:18 -> 05:00:18 = 7200s >= 1800s) -> must NOT count as active slow turn!
                            {
                                "step_index": 4,
                                "type": "PLANNER_RESPONSE",
                                "created_at": "2026-12-11T05:00:18Z",
                                "content": "Resumed after human break",
                            },
                        ]
                    )
                _write_transcript(brain_root, sid, evs)
                db_rows.append({"conversation_id": sid, "title": f"Human Session {idx}", "last_modified_time": f"2026-12-11T0{idx}:10:00Z", "workspace_uris": [repo.as_uri()]})

            # Child swarm worker attached to sess-human-05 (unrecycled, zero-write, with permission error)
            _write_transcript(
                brain_root,
                "sess-child-w1",
                [
                    {"step_index": 0, "type": "PLANNER_RESPONSE", "created_at": "2026-12-11T05:00:10Z", "tool_calls": [{"name": "client:run_command", "args": {"CommandLine": "rm -rf /System/foo"}}]},
                    {"step_index": 1, "type": "GENERIC", "created_at": "2026-12-11T05:00:12Z", "exit_code": 1, "content": "Operation not permitted: blocked by hook"},
                ],
            )
            db_rows.append(
                {
                    "conversation_id": "sess-child-w1",
                    "title": "Worker 1",
                    "last_modified_time": "2026-12-11T05:00:15Z",
                    "workspace_uris": [repo.as_uri()],
                    "parent_conversation_id": "sess-human-05",
                    "agent_name": "worker-1",
                    "killed": 0,
                    "raw_summary": b"Swarm Worker",
                }
            )

            db_rows.extend(
                [
                    {"conversation_id": "sess-probe-01", "title": "Reply with exact string OK", "last_modified_time": "2026-12-12T11:00:00Z", "workspace_uris": [repo.as_uri()]},
                    {"conversation_id": "sess-bounty-01", "title": "[dlv-fix-01] Fix lint", "tags": ["bounty:dlv-fix-01"], "last_modified_time": "2026-12-12T11:30:00Z", "workspace_uris": [repo.as_uri()]},
                    {"conversation_id": "sess-other-01", "title": "Beta repo work", "last_modified_time": "2026-12-12T11:45:00Z", "workspace_uris": [other_repo.as_uri()]},
                ]
            )
            _create_summaries_db(gemini_dir / "antigravity" / "conversation_summaries.db", db_rows)

            before_files = sorted(str(p.relative_to(home)) for p in home.rglob("*"))

            rep = profile_sessions(
                repo_path=repo,
                days=14.0,
                min_sessions_for_zombie=5,
                home_dir=home,
                code_root=code_root,
                global_agents_dir=agents_dir,
                gemini_dir=gemini_dir,
                now_ts=now_ts,
            )

            after_files = sorted(str(p.relative_to(home)) for p in home.rglob("*"))
            self.assertEqual(before_files, after_files, "Profiler must remain strictly read-only on host directories")

            self.assertEqual(rep["window"]["matchedSessions"], 5)
            self.assertEqual(rep["window"]["upstreamTransportRetries"], {"count": 2, "affectedSessions": 1})
            self.assertEqual(rep["window"]["turnMetrics"]["humanIdlePauses"], 1)
            self.assertAlmostEqual(rep["window"]["turnMetrics"]["humanIdleWaitSec"], 7200.0)
            # Max active turn duration must be 240s (Session 1), NOT 7218s (Session 3 overnight pause)!
            self.assertEqual(rep["window"]["turnMetrics"]["durationSecMax"], 240.0)
            self.assertEqual([h["sessionId"] for h in rep["heavyTurns"]], ["sess-hum"])

            # All 7 zombies confirmed & none truncated in formatted output, with plugin source attribution
            self.assertEqual(len(rep["zombieMounts"]), 7)
            fail_cmds = [f["sampleCmd"] for f in rep["topFailingSignatures"]]
            self.assertFalse(any("grep" in c or "schedule" in c for c in fail_cmds))
            self.assertEqual(rep["topFailingSignatures"][0]["sampleCmd"], "pytest tests/test_core.py")

            rendered = format_profile_report(rep)
            for z_idx in range(1, 6):
                self.assertIn(f"zombie-global-{z_idx}", rendered)
            self.assertIn("genie-world [plugin]", rendered)
            self.assertIn("plugin 'world-plugin'", rendered)
            self.assertIn("unused-mcp [global]", rendered)
            self.assertIn("[UPSTREAM_GATEWAY] 2 transient EOF/OAuth retry event(s)", rendered)
            self.assertIn("Human/Idle Pauses (>=30m): 1 gap(s) totaling 2.0h", rendered)

            # CLI dispatch (--json) + --include-bounties
            buf_json = io.StringIO()
            with redirect_stdout(buf_json):
                rc_j = cli_main(
                    [
                        "profile",
                        "--repo",
                        str(repo),
                        "--home",
                        str(home),
                        "--code-root",
                        str(code_root),
                        "--agents-dir",
                        str(agents_dir),
                        "--gemini-dir",
                        str(gemini_dir),
                        "--days",
                        "0",
                        "--include-bounties",
                        "--json",
                    ]
                )
            self.assertEqual(rc_j, 0)
            cli_payload = json.loads(buf_json.getvalue())
            self.assertEqual(cli_payload["window"]["matchedSessions"], 6)
            self.assertEqual(cli_payload["window"]["bountySessions"], 1)

            # --all-workspaces must exclude workspace-only skills from global zombie pool while preserving duplicate detection
            all_ws_rep = profile_sessions(
                all_workspaces=True,
                days=14.0,
                min_sessions_for_zombie=5,
                home_dir=home,
                code_root=code_root,
                global_agents_dir=agents_dir,
                gemini_dir=gemini_dir,
                now_ts=now_ts,
            )
            all_ws_mount_keys = {m["key"] for m in all_ws_rep["mountUsage"]}
            self.assertNotIn("active-skill", all_ws_mount_keys)
            self.assertEqual(len(all_ws_rep["contextTax"]["duplicateMounts"]), 1)
            self.assertEqual(all_ws_rep["contextTax"]["duplicateMounts"][0]["key"], "dup-skill")

    def test_bare_skill_source_repo_reads_excluded_from_usage_and_profiler(self) -> None:
        clear_settings_cache()
        invalidate_config_scanner_cache()
        invalidate_session_store_caches()
        clear_transcript_signal_cache()
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            code_root = home / "code"
            agents_dir = home / ".agents"
            gemini_dir = home / ".gemini"
            brain_root = gemini_dir / "antigravity" / "brain"
            store_dir = home / ".local" / "share" / "agent-lens" / "skill-store"

            settings_file = home / ".config" / "agent-lens" / "settings.json"
            settings_file.parent.mkdir(parents=True, exist_ok=True)
            settings_file.write_text(
                json.dumps({"localSkillRoots": ["~/code/person/skill-bank"]}, indent=2),
                encoding="utf-8",
            )

            (gemini_dir / "config").mkdir(parents=True, exist_ok=True)
            (gemini_dir / "GEMINI.md").write_text("# Global Rules\n", encoding="utf-8")
            (agents_dir / "skills").mkdir(parents=True, exist_ok=True)

            skill_bank = code_root / "person" / "skill-bank"
            (skill_bank / ".git").mkdir(parents=True, exist_ok=True)
            qnx_src_md = _write_skill(skill_bank / "skills" / "code" / "cross-build-verify", "cross-build-verify", "Cross-target build verifier")
            zomb_src_md = _write_skill(skill_bank / "skills" / "code" / "zombie-global", "zombie-global", "Unused global skill")
            cua_src_dir = skill_bank / "skills" / "code" / "cua-driver"
            _write_skill(cua_src_dir, "cua-driver", "Computer use driver")

            # Unmounted store skill with local sidecar pointing to skill-bank
            _write_skill(store_dir / "cross-build-verify", "cross-build-verify", "Cross-target build verifier")
            (store_dir / "cross-build-verify" / ".agent-lens-source.json").write_text(
                json.dumps({"kind": "local", "source": str(skill_bank / "skills" / "code" / "cross-build-verify")}),
                encoding="utf-8",
            )
            # Mounted global skills: cua-driver (symlinked to skill-bank) and zombie-global (copied)
            os.symlink(str(cua_src_dir), str(agents_dir / "skills" / "cua-driver"))
            _write_skill(agents_dir / "skills" / "zombie-global", "zombie-global", "Unused global skill")

            ws_lens = code_root / "person" / "agent-lens"
            (ws_lens / ".git").mkdir(parents=True, exist_ok=True)
            (ws_lens / "AGENTS.md").write_text("# Agent Lens\n", encoding="utf-8")

            now_ts = 1_800_000_000.0
            db_rows: List[Dict[str, Any]] = []
            for idx in range(1, 6):
                cid = f"sess-src-audit-{idx}"
                db_rows.append(
                    {
                        "conversation_id": cid,
                        "title": f"Audit session {idx}",
                        "preview": "Audit skills",
                        "step_count": 4,
                        "last_modified_time": "2027-01-14T12:00:00Z",
                        "workspace_uris": [ws_lens.as_uri()],
                        "status": "IDLE",
                    }
                )
                if idx == 1:
                    _write_transcript(
                        brain_root,
                        cid,
                        [
                            {
                                "step_index": 0,
                                "type": "USER_INPUT",
                                "created_at": "2027-01-14T11:50:00Z",
                                "content": "<USER_REQUEST>\nReview ~/code/person/skill-bank/cross-build-verify/SKILL.md and /zombie-global/SKILL.md\n</USER_REQUEST>",
                            },
                            {
                                "step_index": 1,
                                "type": "PLANNER_RESPONSE",
                                "created_at": "2027-01-14T11:50:05Z",
                                "model": "gemini-3.1-pro",
                                "input_tokens": 1200,
                                "cache_read_tokens": 4000,
                                "output_tokens": 200,
                                "tool_calls": [
                                    {"name": "read_file", "args": {"Path": json.dumps(str(qnx_src_md))}},
                                    {"name": "view_file", "args": {"AbsolutePath": json.dumps(str(zomb_src_md))}},
                                    {"name": "read_file", "args": {"Path": json.dumps(str(agents_dir / "skills" / "cua-driver" / "SKILL.md"))}},
                                ],
                            },
                        ],
                    )
                elif idx == 2:
                    _write_transcript(
                        brain_root,
                        cid,
                        [
                            {
                                "step_index": 0,
                                "type": "USER_INPUT",
                                "created_at": "2027-01-14T11:55:00Z",
                                "content": "<USER_REQUEST>\nRun UI check\n</USER_REQUEST>",
                            },
                            {
                                "step_index": 1,
                                "type": "PLANNER_RESPONSE",
                                "created_at": "2027-01-14T11:55:05Z",
                                "model": "gemini-3.1-pro",
                                "input_tokens": 1000,
                                "cache_read_tokens": 3000,
                                "output_tokens": 150,
                                "tool_calls": [
                                    {"name": "lookup_skills", "args": {"skill_names": json.dumps(["user:cua-driver"])}},
                                    {"name": "view_file", "args": {"AbsolutePath": json.dumps(str(qnx_src_md)), "IsSkillFile": "true"}},
                                ],
                            },
                        ],
                    )
                else:
                    _write_transcript(
                        brain_root,
                        cid,
                        [
                            {
                                "step_index": 0,
                                "type": "USER_INPUT",
                                "created_at": "2027-01-14T11:58:00Z",
                                "content": "<USER_REQUEST>\nRoutine check\n</USER_REQUEST>",
                            },
                            {
                                "step_index": 1,
                                "type": "PLANNER_RESPONSE",
                                "created_at": "2027-01-14T11:58:05Z",
                                "model": "gemini-3.1-pro",
                                "input_tokens": 900,
                                "cache_read_tokens": 2500,
                                "output_tokens": 100,
                                "tool_calls": [],
                            },
                        ],
                    )

            _create_summaries_db(gemini_dir / "antigravity" / "conversation_summaries.db", db_rows)
            for idx in range(1, 6):
                tp = brain_root / f"sess-src-audit-{idx}" / ".system_generated" / "logs" / "transcript.jsonl"
                os.utime(tp, (now_ts - 60, now_ts - 60))

            workspaces = scan_workspaces(home, code_root, gemini_dir)
            store = SessionStore(home_dir=home, code_root=code_root, global_agents_dir=agents_dir, gemini_dir=gemini_dir)
            telem = store.get_config_usage_telemetry(
                workspaces,
                known_skill_slugs=["cross-build-verify", "zombie-global", "cua-driver"],
            )
            self.assertNotIn("zombie-global", telem["skills"])
            # Session 1 bare read on qnx_src_md is excluded; Session 2 explicit IsSkillFile=true counts as 1 real invocation
            self.assertEqual(telem["skills"]["cross-build-verify"]["globalSessions"], 1)
            self.assertEqual(telem["skills"]["cross-build-verify"]["globalCalls"], 1)
            self.assertEqual(telem["skills"]["cua-driver"]["globalSessions"], 2)
            self.assertEqual(telem["skills"]["cua-driver"]["globalCalls"], 2)

            det1 = store.get_session_detail("sess-src-audit-1", repo_path=ws_lens)
            self.assertIsNotNone(det1)
            assert det1 is not None
            trig_aw = {a["name"] for a in det1["awakened"] if a["triggerKind"] == "invoked"}
            self.assertIn("cua-driver", trig_aw)
            self.assertNotIn("cross-build-verify", trig_aw)
            self.assertNotIn("zombie-global", trig_aw)
            turn_trigs = {t["name"] for t in det1["turns"][0]["triggeredSkills"]}
            self.assertEqual(turn_trigs, {"cua-driver"})
            wake_labels = {
                ev["label"]
                for lane in det1["oscilloscope"]["lanes"]
                for ev in lane["events"]
                if ev["kind"] == "wake"
            }
            self.assertEqual(wake_labels, {"cua-driver"})

            rep = profile_sessions(
                repo_path=ws_lens,
                days=14.0,
                min_sessions_for_zombie=5,
                home_dir=home,
                code_root=code_root,
                global_agents_dir=agents_dir,
                gemini_dir=gemini_dir,
                now_ts=now_ts,
            )
            by_key = {m["key"]: m for m in rep["mountUsage"]}
            self.assertEqual(by_key["zombie-global"]["hitSessions"], 0)
            self.assertEqual(by_key["zombie-global"]["totalCalls"], 0)
            self.assertTrue(by_key["zombie-global"]["isZombie"])
            self.assertEqual(by_key["cua-driver"]["hitSessions"], 2)
            self.assertEqual(by_key["cua-driver"]["totalCalls"], 2)
            self.assertFalse(by_key["cua-driver"]["isZombie"])
        clear_settings_cache()

    def test_telemetry_hoists_manifest_lookups_and_caches_transcript_summaries_across_wal_writes(self) -> None:
        clear_transcript_signal_cache()
        invalidate_session_store_caches()
        invalidate_config_scanner_cache()
        clear_settings_cache()

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "home"
            code_root = home / "code"
            gemini_dir = home / ".gemini"
            agents_dir = home / ".agents"
            brain_root = gemini_dir / "antigravity" / "brain"
            db_path = gemini_dir / "antigravity" / "conversation_summaries.db"

            workspaces_paths: List[pathlib.Path] = []
            for wi in range(5):
                wp = code_root / "person" / f"ws-{wi}"
                (wp / ".git").mkdir(parents=True, exist_ok=True)
                (wp / "AGENTS.md").write_text(f"# ws-{wi}\n", encoding="utf-8")
                _write_skill(wp / ".agents" / "skills" / f"ws-skill-{wi}", f"ws-skill-{wi}", f"Skill for ws {wi}", body_lines=8)
                workspaces_paths.append(wp)

            _write_skill(agents_dir / "skills" / "shared-skill", "shared-skill", "Shared global skill", body_lines=8)

            db_rows: List[Dict[str, Any]] = []
            base_ts = "2027-02-01T10:00:00Z"
            for idx in range(200):
                wi = idx % 5
                ws_uri = workspaces_paths[wi].as_uri()
                rid = f"sess-bench-{idx:03d}"
                cid = f"child-bench-{idx:03d}"
                db_rows.append(
                    {
                        "conversation_id": rid,
                        "title": f"Session {idx}",
                        "preview": f"Work on ws-{wi}",
                        "step_count": 4,
                        "last_modified_time": base_ts,
                        "workspace_uris": [ws_uri],
                        "status": "CASCADE_RUN_STATUS_IDLE",
                    }
                )
                db_rows.append(
                    {
                        "conversation_id": cid,
                        "title": f"Child {idx}",
                        "preview": "Subagent task",
                        "step_count": 2,
                        "last_modified_time": base_ts,
                        "workspace_uris": [ws_uri],
                        "status": "CASCADE_RUN_STATUS_IDLE",
                        "agent_name": "worker",
                        "parent_conversation_id": rid,
                        "nesting_depth": 1,
                    }
                )
                _write_transcript(
                    brain_root,
                    rid,
                    [
                        {
                            "step_index": 0,
                            "type": "USER_INPUT",
                            "created_at": base_ts,
                            "content": "<USER_REQUEST>\nCheck @shared-skill\n</USER_REQUEST>",
                        },
                        {
                            "step_index": 1,
                            "type": "PLANNER_RESPONSE",
                            "created_at": base_ts,
                            "model": "gemini-3.1-pro",
                            "tool_calls": [
                                {"name": "lookup_skills", "args": {"skill_names": json.dumps([f"user:ws-skill-{wi}"])}},
                                {"name": "mcp_github_list_issues", "args": {}},
                            ],
                        },
                    ],
                )
                _write_transcript(
                    brain_root,
                    cid,
                    [
                        {
                            "step_index": 0,
                            "type": "PLANNER_RESPONSE",
                            "created_at": base_ts,
                            "model": "gemini-3.1-pro",
                            "tool_calls": [
                                {"name": "mcp_linear_get_issue", "args": {}},
                            ],
                        },
                    ],
                )

            _create_summaries_db(db_path, db_rows)
            workspaces = scan_workspaces(home, code_root, gemini_dir)
            self.assertEqual(len(workspaces), 5)
            store = SessionStore(home_dir=home, code_root=code_root, global_agents_dir=agents_dir, gemini_dir=gemini_dir)
            known_slugs = ["shared-skill", *(f"ws-skill-{wi}" for wi in range(5))]
            mcp_aliases = {"github": "github", "linear": "linear"}

            with mock.patch.object(
                session_store_mod,
                "collect_manifest_skill_entrypoints",
                wraps=session_store_mod.collect_manifest_skill_entrypoints,
            ) as mock_manifest, mock.patch.object(
                session_store_mod,
                "parse_transcript_file",
                wraps=session_store_mod.parse_transcript_file,
            ) as mock_parse:
                telem_cold = store.get_config_usage_telemetry(
                    workspaces,
                    known_skill_slugs=known_slugs,
                    mcp_server_aliases=mcp_aliases,
                )
                # At most 1 global call + 1 call per unique workspace (6 total, never 201)
                self.assertLessEqual(mock_manifest.call_count, 1 + len(workspaces))
                self.assertEqual(mock_parse.call_count, 400)

            self.assertEqual(telem_cold["totalSessions"], 200)
            self.assertEqual(telem_cold["runningSessions"], 0)
            self.assertEqual(telem_cold["skills"]["shared-skill"]["globalSessions"], 200)
            self.assertEqual(telem_cold["mcp"]["github"]["globalCalls"], 200)
            self.assertEqual(telem_cold["mcp"]["linear"]["globalCalls"], 200)
            self.assertEqual(len(session_store_mod._TRANSCRIPT_TELEMETRY_CACHE), 400)

            # Simulate FIFO eviction of _PARSED_TRANSCRIPT_CACHE while keeping _TRANSCRIPT_TELEMETRY_CACHE intact
            with session_store_mod._STORE_CACHE_LOCK:
                session_store_mod._PARSED_TRANSCRIPT_CACHE.clear()

            # Simulate a SQLite WAL write on one active session + transcript edits only for that session and its child
            updated_ts = "2027-02-01T11:30:00Z"
            con = sqlite3.connect(str(db_path))
            try:
                con.execute("PRAGMA journal_mode=WAL;")
                con.execute(
                    "UPDATE conversation_summaries SET status = ?, last_modified_time = ? WHERE conversation_id = ?",
                    ("CASCADE_RUN_STATUS_RUNNING", updated_ts, "sess-bench-000"),
                )
                con.commit()
            finally:
                con.close()

            tp_root_0 = _write_transcript(
                brain_root,
                "sess-bench-000",
                [
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "created_at": updated_ts,
                        "content": "<USER_REQUEST>\nCheck @shared-skill\n</USER_REQUEST>",
                    },
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": updated_ts,
                        "model": "gemini-3.1-pro",
                        "tool_calls": [
                            {"name": "lookup_skills", "args": {"skill_names": json.dumps(["user:ws-skill-0"])}},
                            {"name": "mcp_github_list_issues", "args": {}},
                            {"name": "mcp_github_get_issue", "args": {}},
                        ],
                    },
                ],
            )
            tp_child_0 = _write_transcript(
                brain_root,
                "child-bench-000",
                [
                    {
                        "step_index": 0,
                        "type": "PLANNER_RESPONSE",
                        "created_at": updated_ts,
                        "model": "gemini-3.1-pro",
                        "tool_calls": [
                            {"name": "mcp_linear_get_issue", "args": {}},
                            {"name": "mcp_linear_list_issues", "args": {}},
                        ],
                    },
                ],
            )
            # Ensure stat mtime_ns advances deterministically even on coarse filesystem timers
            for tp_mod in (tp_root_0, tp_child_0):
                st = os.stat(tp_mod)
                os.utime(tp_mod, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

            with mock.patch.object(
                session_store_mod,
                "collect_manifest_skill_entrypoints",
                wraps=session_store_mod.collect_manifest_skill_entrypoints,
            ) as mock_manifest2, mock.patch.object(
                session_store_mod,
                "parse_transcript_file",
                wraps=session_store_mod.parse_transcript_file,
            ) as mock_parse2:
                telem_after_wal = store.get_config_usage_telemetry(
                    workspaces,
                    known_skill_slugs=known_slugs,
                    mcp_server_aliases=mcp_aliases,
                )
                self.assertLessEqual(mock_manifest2.call_count, 1 + len(workspaces))
                # Only the 1 modified root transcript and 1 modified child transcript should be re-parsed
                self.assertEqual(mock_parse2.call_count, 2)
                parsed_paths = {pathlib.Path(call.args[0]).resolve() for call in mock_parse2.call_args_list}
                self.assertEqual(parsed_paths, {tp_root_0.resolve(), tp_child_0.resolve()})

            self.assertEqual(telem_after_wal["totalSessions"], 200)
            self.assertEqual(telem_after_wal["runningSessions"], 1)
            self.assertEqual(telem_after_wal["mcp"]["github"]["globalCalls"], 201)
            self.assertEqual(telem_after_wal["mcp"]["linear"]["globalCalls"], 201)

            # Verify invalidate_session_store_caches clears _TRANSCRIPT_TELEMETRY_CACHE
            invalidate_session_store_caches()
            self.assertEqual(len(session_store_mod._TRANSCRIPT_TELEMETRY_CACHE), 0)

            # Verify exact parity against a full cold rebuild
            clear_transcript_signal_cache()
            telem_cold_parity = store.get_config_usage_telemetry(
                workspaces,
                known_skill_slugs=known_slugs,
                mcp_server_aliases=mcp_aliases,
            )
            self.assertEqual(telem_after_wal, telem_cold_parity)
            self.assertEqual(len(session_store_mod._TRANSCRIPT_TELEMETRY_CACHE), 400)

            # Verify clear_transcript_signal_cache clears _TRANSCRIPT_TELEMETRY_CACHE
            clear_transcript_signal_cache()
            self.assertEqual(len(session_store_mod._TRANSCRIPT_TELEMETRY_CACHE), 0)
        clear_settings_cache()

    def test_config_usage_telemetry_scans_global_and_matched_workspace_manifests_once(self) -> None:
        from unittest import mock
        from lens_data import session_store as ss

        clear_settings_cache()
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            home = root / "home"
            code_root = home / "code"
            gemini_dir = home / ".gemini"
            agents_dir = home / ".agents"
            ws_a = code_root / "repo-a"
            ws_b = code_root / "repo-b"
            ws_unused = code_root / "repo-unused"
            for d in (ws_a / ".git", ws_b / ".git", ws_unused / ".git", gemini_dir / "antigravity" / "brain"):
                d.mkdir(parents=True, exist_ok=True)

            # Create 4 sessions across ws_a (3 sessions) and ws_b (1 session); ws_unused has 0 sessions
            brain_root = gemini_dir / "antigravity" / "brain"
            for idx, (sid, ws) in enumerate([
                ("sess-a-1", ws_a),
                ("sess-a-2", ws_a),
                ("sess-a-3", ws_a),
                ("sess-b-1", ws_b),
            ]):
                _write_transcript(
                    brain_root,
                    sid,
                    [
                        {
                            "step_index": 0,
                            "type": "USER_INPUT",
                            "created_at": f"2026-12-20T00:0{idx}:00Z",
                            "content": f"<USER_REQUEST>\nwork in {ws}\n</USER_REQUEST>",
                        },
                        {
                            "step_index": 1,
                            "type": "PLANNER_RESPONSE",
                            "created_at": f"2026-12-20T00:0{idx}:05Z",
                            "model": "gemini-3.1-pro",
                            "input_tokens": 500,
                            "cache_read_tokens": 0,
                            "output_tokens": 100,
                            "tool_calls": [
                                {"name": "read_file", "args": {"Path": json.dumps(str(ws / "README.md"))}},
                            ],
                        },
                    ],
                )

            workspaces = [
                {"id": "ws-a", "name": "repo-a", "fullPath": str(ws_a)},
                {"id": "ws-b", "name": "repo-b", "fullPath": str(ws_b)},
                {"id": "ws-u", "name": "repo-unused", "fullPath": str(ws_unused)},
            ]
            store = ss.SessionStore(
                home_dir=home,
                code_root=code_root,
                gemini_dir=gemini_dir,
                global_agents_dir=agents_dir,
            )
            ss.invalidate_session_store_caches()

            calls: List[Tuple[bool, Tuple[str, ...]]] = []
            real_collect = ss.collect_manifest_skill_entrypoints

            def _wrapped_collect(*args, **kwargs):
                include_global = kwargs.get("include_global", True)
                sws = kwargs.get("session_workspaces") if "session_workspaces" in kwargs else (args[3] if len(args) > 3 else ())
                calls.append((bool(include_global), tuple(str(w.get("fullPath") or "") for w in sws)))
                return real_collect(*args, **kwargs)

            with mock.patch.object(ss, "collect_manifest_skill_entrypoints", side_effect=_wrapped_collect):
                res = store.get_config_usage_telemetry(workspaces, known_skill_slugs=[])

            self.assertEqual(res["totalSessions"], 4)
            global_calls = [c for c in calls if c[0]]
            ws_calls = [c for c in calls if not c[0]]
            self.assertEqual(len(global_calls), 1, f"Expected exactly 1 global manifest scan, got {calls}")
            self.assertEqual(len(ws_calls), 2, f"Expected 1 scan per matched workspace (ws_a, ws_b), got {calls}")
            scanned_ws_paths = {p for _, paths in ws_calls for p in paths}
            self.assertEqual(scanned_ws_paths, {str(ws_a), str(ws_b)})
        clear_settings_cache()


if __name__ == "__main__":
    unittest.main()
