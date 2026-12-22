#!/usr/bin/env python3
"""Hermetic unit & HTTP API tests for TP-LENS Tactile Instrument real telemetry (Track 3)."""

from __future__ import annotations

import json
import os
import pathlib
import re
import sqlite3
import sys
import tempfile
import unittest
from typing import Any, Dict, List

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.config_scanner import scan_configured_hooks  # noqa: E402
from lens_data.server import dispatch_request  # noqa: E402
from lens_data.session_store import SessionStore  # noqa: E402
from lens_data.settings import clear_settings_cache  # noqa: E402


_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _create_summaries_db(db_path: pathlib.Path, rows: List[Dict[str, Any]]) -> None:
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


def _write_transcript(brain_dir: pathlib.Path, events: List[Dict[str, Any]]) -> pathlib.Path:
    log_path = brain_dir / ".system_generated" / "logs" / "transcript.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("\n".join(json.dumps(ev) for ev in events) + "\n", encoding="utf-8")
    return log_path


class TestTactileInstrumentData(unittest.TestCase):
    def setUp(self) -> None:
        clear_settings_cache()

    def test_cardiogram_64_bars_spikes_swimlanes_and_live_tail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "home"
            code = home / "code"
            gemini = home / ".gemini"
            agents = home / ".agents"
            ws_dir = code / "person" / "demo-app"
            for d in (ws_dir, gemini / "config", gemini / "antigravity" / "brain", agents / "skills"):
                d.mkdir(parents=True, exist_ok=True)
            (ws_dir / "AGENTS.md").write_text("# Demo\n", encoding="utf-8")

            root_sid = "sess-cardio-running"
            idle_sid = "sess-cardio-idle"
            ws_uri = json.dumps([ws_dir.as_uri()])

            # Build 40 steps with 5 distinct error/latency spikes (including 2 close ones that should merge
            # and enough spread-out spikes to test the max-4 cap and >=5 bin spacing)
            events: List[Dict[str, Any]] = [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "created_at": "2026-12-01T10:00:00Z",
                    "content": "<USER_REQUEST>Run build and fix all regressions</USER_REQUEST>",
                }
            ]
            # Spread steps across 10:00:05Z .. 10:10:00Z
            minute = 0
            second = 5
            for s in range(1, 38):
                # Inject a large 95s latency gap at step 28
                if s == 28:
                    minute += 1
                    second += 35
                else:
                    second += 6
                while second >= 60:
                    second -= 60
                    minute += 1
                ts = f"2026-12-01T10:{minute:02d}:{second:02d}Z"

                if s in (3, 4, 12, 20, 34):
                    cmd = "npm --prefix web run build" if s in (3, 4) else f"pytest tests/test_mod_{s}.py"
                    code_num = 127 if s in (3, 4) else 1
                    events.append(
                        {
                            "step_index": s,
                            "type": "PLANNER_RESPONSE",
                            "created_at": ts,
                            "model": "gemini-2.5-pro",
                            "output_tokens": 500,
                            "tool_calls": [{"name": "run_command", "args": {"CommandLine": json.dumps(cmd)}}],
                        }
                    )
                    events.append(
                        {
                            "step_index": s,
                            "type": "GENERIC",
                            "status": "ERROR",
                            "created_at": ts,
                            "content": f"Command exited with code {code_num}\nFailure in step {s} at 198.51.100.42",
                        }
                    )
                else:
                    events.append(
                        {
                            "step_index": s,
                            "type": "PLANNER_RESPONSE",
                            "created_at": ts,
                            "model": "gemini-2.5-pro",
                            "output_tokens": 300 + (s % 4) * 200,
                            "tool_calls": [{"name": "read_file", "args": {"Path": json.dumps(str(ws_dir / "AGENTS.md"))}}],
                        }
                    )

            _write_transcript(gemini / "antigravity" / "brain" / root_sid, events)

            # Create 5 child worker transcripts so total tracks = 6 -> 4 swimlanes + 2 overflowTracks
            db_rows: List[Dict[str, Any]] = [
                {
                    "conversation_id": root_sid,
                    "title": "Run build and fix all regressions",
                    "preview": "Run build and fix all regressions",
                    "step_count": 38,
                    "last_modified_time": "2026-12-01T10:10:00Z",
                    "workspace_uris": ws_uri,
                    "status": "CASCADE_RUN_STATUS_RUNNING",
                },
                {
                    "conversation_id": idle_sid,
                    "title": "Clean read-only inspection",
                    "preview": "Read AGENTS.md",
                    "step_count": 2,
                    "last_modified_time": "2026-12-01T09:00:00Z",
                    "workspace_uris": ws_uri,
                    "status": "CASCADE_RUN_STATUS_IDLE",
                },
            ]
            for i in range(1, 6):
                cid = f"child-worker-{i}"
                db_rows.append(
                    {
                        "conversation_id": cid,
                        "title": f"Worker {i}",
                        "preview": f"Worker {i}",
                        "step_count": 3,
                        "last_modified_time": f"2026-12-01T10:0{i}:00Z",
                        "workspace_uris": ws_uri,
                        "status": "CASCADE_RUN_STATUS_RUNNING" if i == 1 else "CASCADE_RUN_STATUS_IDLE",
                        "agent_name": f"worker-{i}",
                        "parent_conversation_id": root_sid,
                        "nesting_depth": 1,
                    }
                )
                _write_transcript(
                    gemini / "antigravity" / "brain" / cid,
                    [
                        {
                            "step_index": 0,
                            "type": "PLANNER_RESPONSE",
                            "created_at": f"2026-12-01T10:0{i}:00Z",
                            "model": "gemini-2.5-pro",
                            "tool_calls": [{"name": "read_file", "args": {"Path": json.dumps(str(ws_dir / "AGENTS.md"))}}],
                        },
                        {
                            "step_index": 1,
                            "type": "GENERIC",
                            "status": "ERROR" if i == 2 else "DONE",
                            "created_at": f"2026-12-01T10:0{i}:30Z",
                            "content": "Command exited with code 1\nchild fail" if i == 2 else "Command exited with code 0\nok",
                        },
                    ],
                )

            _write_transcript(
                gemini / "antigravity" / "brain" / idle_sid,
                [
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "created_at": "2026-12-01T09:00:00Z",
                        "content": "<USER_REQUEST>Read AGENTS.md</USER_REQUEST>",
                    },
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-01T09:00:05Z",
                        "model": "gemini-2.5-pro",
                        "output_tokens": 120,
                        "tool_calls": [{"name": "read_file", "args": {"Path": json.dumps(str(ws_dir / "AGENTS.md"))}}],
                    },
                ],
            )

            _create_summaries_db(gemini / "antigravity" / "conversation_summaries.db", db_rows)
            store = SessionStore(home_dir=home, code_root=code, global_agents_dir=agents, gemini_dir=gemini)

            # 1. Running multi-track session with spikes
            detail = store.get_session_detail(root_sid)
            self.assertIsNotNone(detail)
            assert detail is not None
            cg = detail["cardiogram"]

            self.assertEqual(len(cg["bars"]), 64)
            self.assertTrue(all(isinstance(b, int) and 12 <= b <= 100 for b in cg["bars"]))
            self.assertTrue(cg["orangeBins"])
            self.assertEqual(cg["orangeBins"], sorted(set(cg["orangeBins"])))
            self.assertTrue(all(0 <= b < 64 for b in cg["orangeBins"]))

            spikes = cg["spikes"]
            self.assertGreaterEqual(len(spikes), 2)
            self.assertLessEqual(len(spikes), 4)
            # Non-overlapping spacing (>= 5 bins between consecutive spike anchors)
            anchors = [sp["binIndex"] for sp in spikes]
            self.assertEqual(anchors, sorted(anchors))
            for a, b in zip(anchors, anchors[1:]):
                self.assertGreaterEqual(b - a, 5, f"Spikes too close: {anchors}")
            for sp in spikes:
                self.assertTrue(sp["label"])
                self.assertIsNone(_CJK_RE.search(sp["label"]), f"Non-English spike label: {sp['label']!r}")
                self.assertIsNone(_CJK_RE.search(sp.get("summary", "")), f"Non-English spike summary: {sp!r}")
                self.assertTrue(
                    sp["label"].startswith(("Exit ", "Retry ", "Slow ", "Tool Error")),
                    f"Unexpected English spike label format: {sp['label']!r}",
                )
                self.assertIsInstance(sp["barIndices"], list)
                self.assertTrue(sp["barIndices"])
                self.assertNotIn("198.51.100.42", sp.get("summary", "") + sp.get("cmd", ""))
                self.assertGreaterEqual(sp["turnIndex"], 1)

            # 4 parallel swimlanes of 32 segments each + overflowTracks == 2
            lanes = cg["swimlanes"]
            self.assertEqual(len(lanes), 4)
            self.assertEqual([lane["trackLabel"] for lane in lanes], ["LANE 01", "LANE 02", "LANE 03", "LANE 04"])
            self.assertEqual(cg["overflowTracks"], 2)
            for lane in lanes:
                self.assertIsNone(_CJK_RE.search(lane["trackLabel"]))
                self.assertIsNone(_CJK_RE.search(lane["role"]), f"Non-English lane role: {lane['role']!r}")
                self.assertEqual(len(lane["segments"]), 32)
                self.assertTrue(all(seg in (0, 1, 2, 3) for seg in lane["segments"]))
                self.assertTrue(any(seg > 0 for seg in lane["segments"]))

            # liveTailStart set when running
            self.assertIsInstance(cg["liveTailStart"], int)
            self.assertGreaterEqual(cg["liveTailStart"], 0)
            self.assertLess(cg["liveTailStart"], 64)

            # 2. Idle clean session -> no spikes, liveTailStart is None, 1 swimlane, 0 overflow
            idle_detail = store.get_session_detail(idle_sid)
            self.assertIsNotNone(idle_detail)
            assert idle_detail is not None
            idle_cg = idle_detail["cardiogram"]
            self.assertEqual(len(idle_cg["bars"]), 64)
            self.assertEqual(idle_cg["orangeBins"], [])
            self.assertEqual(idle_cg["spikes"], [])
            self.assertIsNone(idle_cg["liveTailStart"])
            self.assertEqual(len(idle_cg["swimlanes"]), 1)
            self.assertEqual(idle_cg["swimlanes"][0]["trackLabel"], "LANE 01")
            self.assertEqual(len(idle_cg["swimlanes"][0]["segments"]), 32)
            self.assertEqual(idle_cg["overflowTracks"], 0)

    def test_equipment_matrix_classification_ordering_hooks_and_audit_fixes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "home"
            code = home / "code"
            gemini = home / ".gemini"
            agents = home / ".agents"
            skill_store = home / ".local" / "share" / "agent-lens" / "skill-store"
            ws_dir = code / "person" / "demo-ws"
            for d in (
                ws_dir / ".agents" / "skills" / "invoked-skill",
                ws_dir / ".agents" / "skills" / "idle-skill",
                ws_dir / ".agents" / "skills" / "dual-skill",
                ws_dir / ".claude",
                skill_store / "dual-skill",
                skill_store / "symlink-source",
                gemini / "config",
                gemini / "antigravity" / "brain",
                agents / "skills",
                home / ".claude",
            ):
                d.mkdir(parents=True, exist_ok=True)

            # Global & workspace rules
            (gemini / "GEMINI.md").write_text("# Global Rule\nLine 2\n", encoding="utf-8")
            (ws_dir / "AGENTS.md").write_text("# Workspace Rule\nLine 2\n", encoding="utf-8")

            # Skills: invoked, idle, dual-mounted, and symlink-ignored (fixable audit finding)
            (ws_dir / ".agents" / "skills" / "invoked-skill" / "SKILL.md").write_text(
                "---\nname: invoked-skill\n---\n# Invoked\n", encoding="utf-8"
            )
            (ws_dir / ".agents" / "skills" / "idle-skill" / "SKILL.md").write_text(
                "---\nname: idle-skill\n---\n# Idle\n", encoding="utf-8"
            )
            dual_md = "---\nname: dual-skill\n---\n# Dual\n"
            (skill_store / "dual-skill" / "SKILL.md").write_text(dual_md, encoding="utf-8")
            (ws_dir / ".agents" / "skills" / "dual-skill" / "SKILL.md").write_text(dual_md, encoding="utf-8")
            (ws_dir / ".agents" / "skills" / "dual-skill" / ".agent-lens-managed.json").write_text(
                json.dumps({"slug": "dual-skill", "sourcePath": str(skill_store / "dual-skill")}),
                encoding="utf-8",
            )
            (gemini / "config" / "skills.json").write_text(
                json.dumps({"entries": [{"path": str(skill_store), "include_only": ["dual-skill"]}]}),
                encoding="utf-8",
            )
            (skill_store / "symlink-source" / "SKILL.md").write_text(
                "---\nname: symlink-bad-skill\n---\n# Symlink\n", encoding="utf-8"
            )
            os.symlink(
                str(skill_store / "symlink-source"),
                str(ws_dir / ".agents" / "skills" / "symlink-bad-skill"),
            )

            # MCP servers: active (invoked), idle (healthy), anomaly (broken command)
            (gemini / "antigravity" / "mcp_config.json").write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "chrome-devtools": {"command": "/bin/sh", "args": ["-c", "true"]},
                            "idle-mcp": {"command": "/bin/sh", "args": ["-c", "true"]},
                            "broken-mcp": {"command": "/nonexistent/missing-mcp-binary", "args": []},
                        }
                    }
                ),
                encoding="utf-8",
            )

            # Before adding hooks, scan_configured_hooks returns []
            self.assertEqual(scan_configured_hooks(home, gemini, ws_dir), [])

            # Configure real hooks in ~/.gemini/config/config.json & workspace .claude/settings.json
            (gemini / "config" / "config.json").write_text(
                json.dumps(
                    {
                        "hooks": {
                            "PreToolUse": [{"command": "python3 scripts/check.py"}],
                        }
                    }
                ),
                encoding="utf-8",
            )
            (ws_dir / ".claude" / "settings.json").write_text(
                json.dumps(
                    {
                        "hooks": {
                            "PostToolUse": [{"matcher": "Edit", "hooks": [{"type": "command", "command": "echo ok"}]}],
                        }
                    }
                ),
                encoding="utf-8",
            )

            hooks = scan_configured_hooks(home, gemini, ws_dir)
            self.assertGreaterEqual(len(hooks), 2)
            hook_names = {h["name"] for h in hooks}
            self.assertIn("PreToolUse", hook_names)
            self.assertIn("PostToolUse", hook_names)

            sid = "sess-equip-1"
            _write_transcript(
                gemini / "antigravity" / "brain" / sid,
                [
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "created_at": "2026-12-01T10:00:00Z",
                        "content": "<USER_REQUEST>Inspect page with devtools</USER_REQUEST>",
                    },
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-01T10:00:05Z",
                        "model": "gemini-2.5-pro",
                        "tool_calls": [
                            {
                                "name": "read_file",
                                "args": {"Path": json.dumps(str(ws_dir / ".agents" / "skills" / "invoked-skill" / "SKILL.md"))},
                            },
                            {
                                "name": "mcp_chrome-devtools_evaluate_script",
                                "args": {"function": '"() => 1"'},
                            },
                        ],
                    },
                ],
            )
            _create_summaries_db(
                gemini / "antigravity" / "conversation_summaries.db",
                [
                    {
                        "conversation_id": sid,
                        "title": "Inspect page with devtools",
                        "preview": "Inspect page with devtools",
                        "step_count": 2,
                        "last_modified_time": "2026-12-01T10:00:05Z",
                        "workspace_uris": json.dumps([ws_dir.as_uri()]),
                    }
                ],
            )

            store = SessionStore(home_dir=home, code_root=code, global_agents_dir=agents, gemini_dir=gemini)
            detail = store.get_session_detail(sid)
            self.assertIsNotNone(detail)
            assert detail is not None

            equipment = detail["equipment"]
            counts = detail["equipmentCounts"]
            kinds = {e["kind"] for e in equipment}
            self.assertEqual(kinds, {"RULE", "SKILL", "HOOK", "MCP"})

            # Strict state ordering: anomaly -> active -> idle
            state_ranks = [0 if e["state"] == "anomaly" else (1 if e["state"] == "active" else 2) for e in equipment]
            self.assertEqual(state_ranks, sorted(state_ranks), f"Equipment not ordered anomaly->active->idle: {equipment}")

            # equipmentCounts matches exact list counts
            self.assertEqual(counts["anomaly"], sum(1 for e in equipment if e["state"] == "anomaly"))
            self.assertEqual(counts["active"], sum(1 for e in equipment if e["state"] == "active"))
            self.assertEqual(counts["idle"], sum(1 for e in equipment if e["state"] == "idle"))
            self.assertGreaterEqual(counts["anomaly"], 2)
            self.assertGreaterEqual(counts["active"], 4)
            self.assertGreaterEqual(counts["idle"], 2)

            by_name = {e["name"]: e for e in equipment}
            for chip in equipment:
                self.assertIsNone(_CJK_RE.search(chip.get("badge", "")), f"Non-English badge: {chip!r}")
                self.assertIsNone(_CJK_RE.search(chip.get("scopeLabel", "")), f"Non-English scopeLabel: {chip!r}")
                self.assertIsNone(_CJK_RE.search(chip.get("meta", "")), f"Non-English meta: {chip!r}")

            self.assertEqual(by_name["AGENTS.md"]["kind"], "RULE")
            self.assertEqual(by_name["AGENTS.md"]["state"], "active")
            self.assertEqual(by_name["AGENTS.md"]["badge"], "ALWAYS")
            self.assertEqual(by_name["AGENTS.md"]["scopeLabel"], "Workspace")
            self.assertEqual(by_name["invoked-skill"]["state"], "active")
            self.assertEqual(by_name["invoked-skill"]["badge"], "CALLED")
            self.assertEqual(by_name["idle-skill"]["state"], "idle")
            self.assertEqual(by_name["idle-skill"]["badge"], "IDLE")
            self.assertEqual(by_name["dual-skill"]["state"], "anomaly")
            self.assertEqual(by_name["dual-skill"]["badge"], "DUP ×2")
            self.assertEqual(by_name["chrome-devtools"]["kind"], "MCP")
            self.assertEqual(by_name["chrome-devtools"]["state"], "active")
            self.assertEqual(by_name["chrome-devtools"]["badge"], "CALLED")
            self.assertEqual(by_name["idle-mcp"]["state"], "idle")
            self.assertEqual(by_name["idle-mcp"]["badge"], "IDLE")
            self.assertEqual(by_name["broken-mcp"]["state"], "anomaly")
            self.assertEqual(by_name["broken-mcp"]["badge"], "BROKEN")
            self.assertEqual(by_name["PreToolUse"]["kind"], "HOOK")
            self.assertEqual(by_name["PreToolUse"]["badge"], "HOOKED")

            # Fixable audit anomaly chip carries findingId, fixable, fixAction, fixPayload
            sym_chip = by_name["symlink-bad-skill"]
            self.assertEqual(sym_chip["state"], "anomaly")
            self.assertEqual(sym_chip["badge"], "SYMLINK")
            self.assertTrue(sym_chip.get("findingId"))
            self.assertTrue(sym_chip.get("fixable"))
            self.assertEqual(sym_chip.get("fixAction"), "migrate_skill_symlink_to_manifest")
            self.assertIsInstance(sym_chip.get("fixPayload"), dict)

    def test_deliverables_sequence_matcher_deltas_fallback_and_tmp_folding(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "home"
            code = home / "code"
            gemini = home / ".gemini"
            agents = home / ".agents"
            ws_dir = code / "person" / "demo-repo"
            for d in (ws_dir / "src", ws_dir / ".tmp", gemini / "config", gemini / "antigravity" / "brain", agents / "skills"):
                d.mkdir(parents=True, exist_ok=True)
            (ws_dir / "AGENTS.md").write_text("# Demo\n", encoding="utf-8")

            sid = "sess-deliv-1"
            brain_dir = gemini / "antigravity" / "brain" / sid
            (brain_dir / "scratch").mkdir(parents=True, exist_ok=True)

            core_py = ws_dir / "src" / "core.py"
            new_mod_py = ws_dir / "src" / "new_mod.py"
            trunc_py = ws_dir / "src" / "truncated.py"
            tmp_plan = ws_dir / ".tmp" / "draft-plan.md"
            scratch_py = brain_dir / "scratch" / "helper.py"
            walkthrough_md = brain_dir / "walkthrough.md"

            core_py.write_text("line1\nnew2\nnew3\nnew4\nnew5\n", encoding="utf-8")
            new_mod_py.write_text("\n".join(f"x{i} = {i}" for i in range(7)) + "\n", encoding="utf-8")
            trunc_py.write_text("a = 1\nb = 2\n", encoding="utf-8")
            tmp_plan.write_text("# Draft\n", encoding="utf-8")
            scratch_py.write_text("print(1)\n", encoding="utf-8")
            walkthrough_md.write_text("# Walkthrough\nL2\nL3\nL4\n", encoding="utf-8")

            events = [
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "created_at": "2026-12-01T11:00:00Z",
                    "content": "<USER_REQUEST>Implement module and drafts</USER_REQUEST>",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-01T11:00:10Z",
                    "model": "gemini-2.5-pro",
                    "tool_calls": [
                        {
                            "name": "edit_file",
                            "args": {
                                "Path": json.dumps(str(core_py)),
                                "Target": json.dumps("line1\nold2\nold3"),
                                "Replacement": json.dumps("line1\nnew2\nnew3\nnew4\nnew5"),
                            },
                        },
                        {
                            "name": "write_file",
                            "args": {
                                "Path": json.dumps(str(new_mod_py)),
                                "Content": json.dumps("\n".join(f"x{i} = {i}" for i in range(7))),
                            },
                        },
                        {
                            "name": "edit_file",
                            "args": {
                                "Path": json.dumps(str(trunc_py)),
                                "Target": '""',
                                "Replacement": '""',
                            },
                        },
                        {
                            "name": "write_file",
                            "args": {"Path": json.dumps(str(tmp_plan)), "Content": '"# Draft"'},
                        },
                        {
                            "name": "write_file",
                            "args": {"Path": json.dumps(str(scratch_py)), "Content": '"print(1)"'},
                        },
                        {
                            "name": "write_file",
                            "args": {"Path": json.dumps(str(walkthrough_md)), "Content": '"# Walkthrough\\nL2\\nL3\\nL4"'},
                        },
                    ],
                },
            ]
            _write_transcript(brain_dir, events)
            _create_summaries_db(
                gemini / "antigravity" / "conversation_summaries.db",
                [
                    {
                        "conversation_id": sid,
                        "title": "Implement module and drafts",
                        "preview": "Implement module and drafts",
                        "step_count": 2,
                        "last_modified_time": "2026-12-01T11:00:10Z",
                        "workspace_uris": json.dumps([ws_dir.as_uri()]),
                        "status": "CASCADE_RUN_STATUS_RUNNING",
                    }
                ],
            )

            store = SessionStore(home_dir=home, code_root=code, global_agents_dir=agents, gemini_dir=gemini)
            detail = store.get_session_detail(sid)
            self.assertIsNotNone(detail)
            assert detail is not None

            delivs = detail["deliverables"]
            tmps = detail["tmpFiles"]

            # .tmp/* and /scratch/* folded into tmpFiles, excluded from deliverables
            tmp_basenames = {t["basename"] for t in tmps}
            self.assertEqual(tmp_basenames, {"draft-plan.md", "helper.py"})
            deliv_basenames = [d["basename"] for d in delivs]
            self.assertNotIn("draft-plan.md", deliv_basenames)
            self.assertNotIn("helper.py", deliv_basenames)

            by_base = {d["basename"]: d for d in delivs}
            self.assertIn("core.py", by_base)
            self.assertIn("new_mod.py", by_base)
            self.assertIn("truncated.py", by_base)
            self.assertIn("walkthrough.md", by_base)

            # Real SequenceMatcher delta: 1 unchanged, 2 deleted -> 4 added
            self.assertEqual(by_base["core.py"]["addLines"], 4)
            self.assertEqual(by_base["core.py"]["delLines"], 2)
            self.assertFalse(by_base["core.py"]["isArtifact"])
            self.assertTrue(by_base["core.py"]["live"])

            # write_file delta: 7 added, 0 deleted
            self.assertEqual(by_base["new_mod.py"]["addLines"], 7)
            self.assertEqual(by_base["new_mod.py"]["delLines"], 0)

            # Truncated args fallback -> positive non-zero magnitude
            self.assertGreater(by_base["truncated.py"]["addLines"], 0)

            # Brain artifact ordered AFTER repo code deliverables
            self.assertTrue(by_base["walkthrough.md"]["isArtifact"])
            self.assertGreater(
                deliv_basenames.index("walkthrough.md"),
                max(deliv_basenames.index("core.py"), deliv_basenames.index("new_mod.py")),
            )

            # HTTP API backward compatibility & new fields present
            st_snap, _h1, raw_snap = dispatch_request("GET", "/api/snapshot", store)
            self.assertEqual(st_snap, 200)
            snap_json = json.loads(raw_snap.decode("utf-8"))
            self.assertIn("sessions", snap_json)
            self.assertIn("workspaces", snap_json)

            st_det, _h2, raw_det = dispatch_request("GET", f"/api/sessions/{sid}", store)
            self.assertEqual(st_det, 200)
            det_json = json.loads(raw_det.decode("utf-8"))
            for key in ("cardiogram", "equipment", "equipmentCounts", "deliverables", "tmpFiles", "turns", "awakened", "filesModified", "anomalies"):
                self.assertIn(key, det_json)

    def test_full_transcript_hydration_by_step_index_and_approx_fallback(self) -> None:
        def _dump_jsonl(path: pathlib.Path, rows: List[Dict[str, Any]]) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "home"
            code = home / "code"
            gemini = home / ".gemini"
            agents = home / ".agents"
            ws = code / "person" / "hydrate-repo"
            ws.mkdir(parents=True)
            (ws / "AGENTS.md").write_text("# Hydrate Repo\n", encoding="utf-8")
            (gemini / "GEMINI.md").parent.mkdir(parents=True, exist_ok=True)
            (gemini / "GEMINI.md").write_text("# Global\n", encoding="utf-8")

            # Case 1: compact step_index=12 on line 3 joins transcript_full step_index=12 on line 1 (misaligned!)
            sid_ok = "sess-hydrate-ok"
            logs_ok = gemini / "antigravity" / "brain" / sid_ok / ".system_generated" / "logs"
            logs_ok.mkdir(parents=True)
            target_file = str(ws / "src" / "hydrated.py")
            _dump_jsonl(
                logs_ok / "transcript.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-05T10:00:00Z", "content": "<USER_REQUEST>Edit hydrated.py</USER_REQUEST>", "workspacePaths": [str(ws)]},
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-05T10:00:05Z", "model": "gemini-3-pro", "content": "Reading file"},
                    {
                        "step_index": 12,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-05T10:00:10Z",
                        "model": "gemini-3-pro",
                        "truncated_fields": ["tool_calls"],
                        "tool_calls": [{"name": "write_file", "args": {"Path": json.dumps(target_file), "Content": '"truncated...'}}],
                    },
                ],
            )
            full_content = "\n".join(f"line_{i} = {i}" for i in range(1, 16)) + "\n"
            _dump_jsonl(
                logs_ok / "transcript_full.jsonl",
                [
                    {
                        "step_index": 12,
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [{"name": "write_file", "args": {"Path": json.dumps(target_file), "Content": json.dumps(full_content)}}],
                    },
                    {"step_index": 0, "type": "USER_INPUT", "content": "padding"},
                ],
            )

            # Case 2: missing transcript_full.jsonl sets approx=True on deliverable and summary
            sid_approx = "sess-hydrate-approx"
            logs_approx = gemini / "antigravity" / "brain" / sid_approx / ".system_generated" / "logs"
            logs_approx.mkdir(parents=True)
            approx_file = str(ws / "src" / "partial.py")
            _dump_jsonl(
                logs_approx / "transcript.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-05T10:05:00Z", "content": "<USER_REQUEST>Edit partial.py</USER_REQUEST>", "workspacePaths": [str(ws)]},
                    {
                        "step_index": 5,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-05T10:05:10Z",
                        "model": "gemini-3-pro",
                        "truncated_fields": ["tool_calls"],
                        "tool_calls": [{"name": "write_file", "args": {"Path": json.dumps(approx_file), "Content": '"line1\\nline2'}}],
                    },
                ],
            )

            store = SessionStore(home_dir=home, code_root=code, global_agents_dir=agents, gemini_dir=gemini)
            det_ok = store.get_session_detail(sid_ok)
            self.assertIsNotNone(det_ok)
            assert det_ok is not None
            self.assertFalse(det_ok.get("approx", False))
            deliv_ok = {d["basename"]: d for d in det_ok["deliverables"]}
            self.assertEqual(deliv_ok["hydrated.py"]["addLines"], 15)
            self.assertFalse(deliv_ok["hydrated.py"].get("approx", False))

            det_approx = store.get_session_detail(sid_approx)
            self.assertIsNotNone(det_approx)
            assert det_approx is not None
            self.assertTrue(det_approx.get("approx"))
            deliv_approx = {d["basename"]: d for d in det_approx["deliverables"]}
            self.assertTrue(deliv_approx["partial.py"].get("approx"))

    def test_fifo_run_command_queue_system_message_and_honest_cardiogram_and_hooked_flag(self) -> None:
        def _dump_jsonl(path: pathlib.Path, rows: List[Dict[str, Any]]) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "home"
            code = home / "code"
            gemini = home / ".gemini"
            agents = home / ".agents"
            ws = code / "person" / "fifo-repo"
            ws.mkdir(parents=True)
            (ws / "AGENTS.md").write_text("# FIFO Repo\n", encoding="utf-8")
            (gemini / "GEMINI.md").parent.mkdir(parents=True, exist_ok=True)
            (gemini / "GEMINI.md").write_text("# Global\n", encoding="utf-8")
            # Configure a real hook on disk so HOOKED state & usedInRun=False are verified
            (gemini / "config").mkdir(parents=True, exist_ok=True)
            (gemini / "config" / "config.json").write_text(
                json.dumps({"hooks": {"PreToolUse": [{"command": "echo guard"}]}}),
                encoding="utf-8",
            )

            sid = "sess-fifo-001"
            logs = gemini / "antigravity" / "brain" / sid / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            _dump_jsonl(
                logs / "transcript.jsonl",
                [
                    {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-05T11:00:00Z", "content": "<USER_REQUEST>Run two commands</USER_REQUEST>", "workspacePaths": [str(ws)]},
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-05T11:00:02Z",
                        "model": "gemini-3-pro",
                        "tool_calls": [
                            {"name": "run_command", "args": {"CommandLine": '"pytest -q"'}},
                            {"name": "run_command", "args": {"CommandLine": '"npm run build"'}},
                        ],
                    },
                    {"step_index": 2, "type": "GENERIC", "created_at": "2026-12-05T11:00:05Z", "content": "Command exited with code 0.\nAll tests passed"},
                    {"step_index": 3, "type": "GENERIC", "created_at": "2026-12-05T11:00:08Z", "content": "Command exited with code 2.\nError: Vite build failed"},
                    {"step_index": 4, "type": "SYSTEM_MESSAGE", "created_at": "2026-12-05T11:00:12Z", "content": "Command exited with code 1\nBackground watcher stopped"},
                ],
            )

            store = SessionStore(home_dir=home, code_root=code, global_agents_dir=agents, gemini_dir=gemini)
            det = store.get_session_detail(sid)
            self.assertIsNotNone(det)
            assert det is not None

            # FIFO popped pytest for step 2 and npm run build for step 3; step 4 SYSTEM_MESSAGE got "background task" (never literal "command")
            spikes = det["cardiogram"]["spikes"]
            self.assertGreaterEqual(len(spikes), 2)
            cmds = [sp["cmd"] for sp in spikes]
            self.assertIn("npm run build", cmds)
            self.assertIn("background task", cmds)
            self.assertNotIn("command", cmds)

            # Honest Cardiogram with <32 steps has zero synthetic jitter (bins mapping to the same step index have identical bar height!)
            bars = det["cardiogram"]["bars"]
            self.assertEqual(len(bars), 64)
            self.assertEqual(bars[0], bars[1])
            self.assertEqual(bars[1], bars[2])

            # HOOKED hook is distinct from active items: state=idle, badge=HOOKED, usedInRun=False
            eq_by_name = {c["name"]: c for c in det["equipment"]}
            self.assertEqual(eq_by_name["PreToolUse"]["badge"], "HOOKED")
            self.assertEqual(eq_by_name["PreToolUse"]["state"], "idle")
            self.assertFalse(eq_by_name["PreToolUse"]["usedInRun"])
            self.assertTrue(eq_by_name["AGENTS.md"]["usedInRun"])

    def test_oscilloscope_active_clock_pin_spacing_preload_budget_and_brain_artifact_tag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "home"
            code = home / "code"
            gemini = home / ".gemini"
            agents = home / ".agents"
            ws = code / "person" / "demo-repo"
            (ws / ".git").mkdir(parents=True)
            (ws / "AGENTS.md").write_text("# Demo Rules\n" * 10, encoding="utf-8")
            (gemini / "config").mkdir(parents=True)
            (gemini / "GEMINI.md").write_text("# Global Rules\n" * 5, encoding="utf-8")

            # Huge dormant skill (20,000 chars ~ 5,000 body tok) must contribute only frontmatter preload (~25 tok)
            dormant_dir = agents / "skills" / "huge-dormant-skill"
            dormant_dir.mkdir(parents=True)
            (dormant_dir / "SKILL.md").write_text(
                "---\nname: huge-dormant-skill\ndescription: Dormant giant skill\n---\n" + ("# Giant body line\n" * 1200),
                encoding="utf-8",
            )

            sid = "sess-active-osc-01"
            brain = gemini / "antigravity" / "brain" / sid
            (brain / ".system_generated" / "logs").mkdir(parents=True)
            brain_note = brain / "learning_proposal.md"
            brain_note.write_text("# Proposal\nLine 2\n", encoding="utf-8")
            repo_file = ws / "src" / "main.py"

            # Turn 1: 30s active with 3 clustered errors; then 6-hour inter-turn pause; Turn 2: 20s active writing repo + brain note
            rows_jsonl = [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-10T10:00:00Z", "content": "<USER_REQUEST>\nRun checks\n</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": "2026-12-10T10:00:05Z", "model": "gemini-4-neon", "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"cmd1"'}}]},
                {"step_index": 2, "type": "GENERIC", "created_at": "2026-12-10T10:00:08Z", "exit_code": 1, "content": "cmd1 failed"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": "2026-12-10T10:00:12Z", "model": "gemini-4-neon", "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"cmd2"'}}]},
                {"step_index": 4, "type": "GENERIC", "created_at": "2026-12-10T10:00:15Z", "exit_code": 2, "content": "cmd2 failed"},
                {"step_index": 5, "type": "PLANNER_RESPONSE", "created_at": "2026-12-10T10:00:25Z", "model": "gemini-4-neon", "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"cmd3"'}}]},
                {"step_index": 6, "type": "GENERIC", "created_at": "2026-12-10T10:00:30Z", "exit_code": 3, "content": "cmd3 failed"},
                {"step_index": 7, "type": "USER_INPUT", "created_at": "2026-12-10T16:00:00Z", "content": "<USER_REQUEST>\nApply fix\n</USER_REQUEST>"},
                {
                    "step_index": 8,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-10T16:00:20Z",
                    "model": "gemini-4-neon",
                    "tool_calls": [
                        {"name": "write_file", "args": {"Path": json.dumps(str(repo_file)), "Content": '"print(1)\\n"'}},
                        {"name": "write_file", "args": {"Path": json.dumps(str(brain_note)), "Content": '"# Proposal\\nLine 2\\n"'}},
                    ],
                },
            ]
            (brain / ".system_generated" / "logs" / "transcript.jsonl").write_text(
                "\n".join(json.dumps(r) for r in rows_jsonl) + "\n",
                encoding="utf-8",
            )
            _create_summaries_db(
                gemini / "antigravity" / "conversation_summaries.db",
                [
                    {
                        "conversation_id": sid,
                        "title": "Oscilloscope Calibration",
                        "step_count": 9,
                        "last_modified_time": "2026-12-10T16:00:20Z",
                        "workspace_uris": json.dumps([ws.as_uri()]),
                        "status": "IDLE",
                    }
                ],
            )

            store = SessionStore(home_dir=home, code_root=code, global_agents_dir=agents, gemini_dir=gemini)
            det = store.get_session_detail(sid)
            self.assertIsNotNone(det)
            assert det is not None

            # 1. Oscilloscope folds 6-hour inter-turn pause down to active duration (50.0s, not 21620s)
            self.assertEqual(det["durationSec"], 50.0)
            self.assertEqual(det["oscilloscope"]["durationSec"], 50.0)

            # 2. Adjacent pins on the main lane maintain >= 3.5% separation
            evs = det["oscilloscope"]["lanes"][0]["events"]
            self.assertGreaterEqual(len(evs), 3)
            for idx_e in range(1, len(evs)):
                self.assertGreaterEqual(evs[idx_e]["pct"] - evs[idx_e - 1]["pct"], 3.5)

            # 3. Dormant 5,000-token skill only charges frontmatter preload (< 200 tok total skillsTokens)
            self.assertLess(det["tokenBudget"]["skillsTokens"], 200)
            self.assertLess(det["tokenBudget"]["totalPct"], 5.0)

            # 4. Transcript write into ~/.gemini/.../brain/<sid>/learning_proposal.md is tagged isArtifact=True after repo deliverables
            delivs = det["deliverables"]
            self.assertEqual([d["basename"] for d in delivs], ["main.py", "learning_proposal.md"])
            self.assertFalse(delivs[0]["isArtifact"])
            self.assertTrue(delivs[1]["isArtifact"])

    def test_session_footprint_model_tool_and_files_read_telemetry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "home"
            code = home / "code"
            gemini = home / ".gemini"
            agents = home / ".agents"
            ws = code / "person" / "demo-repo"
            (ws / ".git").mkdir(parents=True)
            (ws / "src").mkdir(parents=True)
            (ws / "AGENTS.md").write_text("# Demo Rules\n", encoding="utf-8")
            (ws / "src" / "engine.cc").write_text("int main() { return 0; }\n", encoding="utf-8")
            (ws / "src" / "logger.h").write_text("#pragma once\n", encoding="utf-8")
            (gemini / "config").mkdir(parents=True)
            (gemini / "GEMINI.md").write_text("# Global Rules\n", encoding="utf-8")

            sk_dir = agents / "skills" / "doc-sync"
            sk_dir.mkdir(parents=True)
            (sk_dir / "SKILL.md").write_text("---\nname: doc-sync\ndescription: Sync docs\n---\n# Sync\n", encoding="utf-8")

            sid = "sess-footprint-01"
            brain = gemini / "antigravity" / "brain" / sid
            (brain / ".system_generated" / "logs").mkdir(parents=True)
            brain_draft = brain / "plan_notes.md"
            brain_draft.write_text("# Notes\n", encoding="utf-8")

            rows_jsonl = [
                {"step_index": 0, "type": "USER_INPUT", "created_at": "2026-12-11T09:00:00Z", "content": "<USER_REQUEST>\nAudit engine and logger\n</USER_REQUEST>"},
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-11T09:00:04Z",
                    "model": "claude-opus-4-6",
                    "tool_calls": [
                        {"name": "read_file", "args": {"Path": json.dumps(str(sk_dir / "SKILL.md")), "IsSkillFile": True}},
                        {"name": "view_file", "args": {"AbsolutePath": json.dumps(str(ws / "src" / "engine.cc"))}},
                        {"name": "read_file", "args": {"Path": json.dumps(str(ws / "src" / "logger.h"))}},
                    ],
                },
                {
                    "step_index": 2,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-11T09:00:10Z",
                    "model": "gemini-2.5-pro",
                    "tool_calls": [
                        {"name": "view_file", "args": {"AbsolutePath": json.dumps(str(ws / "src" / "engine.cc"))}},
                        {"name": "view_file", "args": {"AbsolutePath": json.dumps(str(brain_draft))}},
                        {"name": "run_command", "args": {"CommandLine": '"ctest --output-on-failure"'}},
                    ],
                },
            ]
            _write_transcript(brain, rows_jsonl)
            _create_summaries_db(
                gemini / "antigravity" / "conversation_summaries.db",
                [
                    {
                        "conversation_id": sid,
                        "title": "Audit engine and logger",
                        "step_count": 3,
                        "last_modified_time": "2026-12-11T09:00:10Z",
                        "workspace_uris": json.dumps([ws.as_uri()]),
                        "status": "IDLE",
                    }
                ],
            )

            store = SessionStore(home_dir=home, code_root=code, global_agents_dir=agents, gemini_dir=gemini)
            det = store.get_session_detail(sid)
            self.assertIsNotNone(det)
            assert det is not None

            # 1. modelUsage captures exact step counts per model
            m_map = {m["model"]: m["steps"] for m in det["modelUsage"]}
            self.assertEqual(m_map, {"claude-opus-4-6": 1, "gemini-2.5-pro": 1})

            # 2. toolUsage aggregates all tool calls sorted by frequency
            t_map = {t["name"]: t["count"] for t in det["toolUsage"]}
            self.assertEqual(t_map, {"view_file": 3, "read_file": 2, "run_command": 1})

            # 3. filesRead excludes mounted SKILL.md, normalizes repo paths, and orders brain drafts after repo reads
            reads = det["filesRead"]
            self.assertEqual([r["relPath"] for r in reads], ["src/engine.cc", "src/logger.h", "plan_notes.md"])
            self.assertEqual(reads[0]["readCount"], 2)
            self.assertFalse(reads[0]["isArtifact"])
            self.assertTrue(reads[2]["isArtifact"])

            # 4. Oscilloscope steps expose model and readFiles
            step_by_idx = {s["stepIndex"]: s for s in det["oscilloscope"]["steps"]}
            self.assertEqual(step_by_idx[1]["model"], "claude-opus-4-6")
            self.assertEqual(step_by_idx[1]["readFiles"], ["src/engine.cc", "src/logger.h"])
            self.assertEqual(step_by_idx[2]["model"], "gemini-2.5-pro")


if __name__ == "__main__":
    unittest.main()
