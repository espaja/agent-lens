#!/usr/bin/env python3
"""Hermetic unit & HTTP API tests for Dark Cockpit signal distillation (Track 3)."""

from __future__ import annotations

import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from typing import Any, Dict, List

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.audit import run_audit  # noqa: E402
from lens_data.config_scanner import scan_workspaces  # noqa: E402
from lens_data.server import dispatch_request  # noqa: E402
from lens_data.session_store import SessionStore  # noqa: E402
from lens_data.settings import clear_settings_cache  # noqa: E402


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


def _init_git_repo(repo: pathlib.Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    subprocess.run(["git", "config", "user.email", "test@localhost"], cwd=str(repo), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=str(repo), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _write_transcript(brain_dir: pathlib.Path, events: List[Dict[str, Any]]) -> pathlib.Path:
    log_path = brain_dir / ".system_generated" / "logs" / "transcript.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("\n".join(json.dumps(ev) for ev in events) + "\n", encoding="utf-8")
    return log_path


class TestDarkCockpitSignals(unittest.TestCase):
    def setUp(self) -> None:
        clear_settings_cache()

    def test_three_way_session_partitioning_and_include_system_query(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "home"
            code = home / "code"
            gemini = home / ".gemini"
            agents = home / ".agents"
            ws_dir = code / "person" / "demo-app"
            for d in (ws_dir, gemini / "config", gemini / "antigravity" / "brain", agents / "skills"):
                d.mkdir(parents=True, exist_ok=True)
            (ws_dir / "AGENTS.md").write_text("# Demo App\n", encoding="utf-8")

            ws_uri = json.dumps([ws_dir.as_uri()])
            wt_uri = json.dumps([f"file://{home}/.agent-lens/worktrees/deadbeef0001/dlv-20261201-007"])
            doctor_uri = json.dumps(["file:///tmp/agent-lens-doctor-probe123"])

            _create_summaries_db(
                gemini / "antigravity" / "conversation_summaries.db",
                [
                    {
                        "conversation_id": "sess-probe-ok",
                        "title": "Reply with exact string OK",
                        "preview": "Reply with exact string OK",
                        "step_count": 2,
                        "last_modified_time": "2026-12-01T10:06:00Z",
                        "workspace_uris": ws_uri,
                    },
                    {
                        "conversation_id": "sess-probe-doctor-dir",
                        "title": "Doctor Check",
                        "preview": "OK",
                        "step_count": 2,
                        "last_modified_time": "2026-12-01T10:05:00Z",
                        "workspace_uris": doctor_uri,
                    },
                    {
                        "conversation_id": "sess-bounty-exec",
                        "title": "Execute bounty dlv-20261201-007",
                        "preview": "Fix parser bug",
                        "step_count": 12,
                        "last_modified_time": "2026-12-01T10:03:00Z",
                        "workspace_uris": wt_uri,
                    },
                    {
                        "conversation_id": "sess-human-ide",
                        "title": "Refactor parser error path",
                        "preview": "Let us simplify error handling",
                        "step_count": 8,
                        "last_modified_time": "2026-12-01T10:02:00Z",
                        "workspace_uris": ws_uri,
                    },
                ],
            )
            _create_summaries_db(
                gemini / "antigravity-cli" / "conversation_summaries.db",
                [
                    {
                        "conversation_id": "sess-human-cli",
                        "title": "CLI Quick Check",
                        "preview": "Check status of repo",
                        "step_count": 3,
                        "last_modified_time": "2026-12-01T10:01:00Z",
                        "workspace_uris": ws_uri,
                        "app_data_dir": "antigravity-cli",
                    }
                ],
            )

            store = SessionStore(home_dir=home, code_root=code, global_agents_dir=agents, gemini_dir=gemini)

            # 1. Default GET /api/snapshot hides probes & bounty_exec, preserves human IDE & CLI sessions
            st_def, _h, raw_def = dispatch_request("GET", "/api/snapshot", store)
            self.assertEqual(st_def, 200)
            snap_def = json.loads(raw_def.decode("utf-8"))
            visible_ids = [s["id"] for s in snap_def["sessions"]]
            self.assertEqual(visible_ids, ["sess-human-ide", "sess-human-cli"])
            for s in snap_def["sessions"]:
                self.assertEqual(s["sessionKind"], "human")
                self.assertEqual(s["linkedCardId"], "")
            self.assertEqual(snap_def["dataSource"]["hiddenSystemCount"], 3)

            # Workspace sessionCount only counts human sessions (not probes or bounty worktrees)
            ws_map = {w["id"]: w for w in snap_def["workspaces"]}
            self.assertEqual(ws_map["demo-app"]["sessionCount"], 2)

            # 2. GET /api/snapshot?includeSystem=1 returns all 5 sessions with accurate sessionKind & linkedCardId
            st_all, _h, raw_all = dispatch_request("GET", "/api/snapshot?includeSystem=1", store)
            self.assertEqual(st_all, 200)
            snap_all = json.loads(raw_all.decode("utf-8"))
            by_id = {s["id"]: s for s in snap_all["sessions"]}
            self.assertEqual(len(by_id), 5)
            self.assertEqual(by_id["sess-probe-ok"]["sessionKind"], "probe")
            self.assertEqual(by_id["sess-probe-doctor-dir"]["sessionKind"], "probe")
            self.assertEqual(by_id["sess-bounty-exec"]["sessionKind"], "bounty_exec")
            self.assertEqual(by_id["sess-bounty-exec"]["linkedCardId"], "dlv-20261201-007")
            self.assertEqual(by_id["sess-human-ide"]["sessionKind"], "human")
            self.assertEqual(by_id["sess-human-cli"]["sessionKind"], "human")

            # 3. GET /api/sessions/{id} always resolves hidden bounty_exec sessions directly
            st_bounty, _h, raw_bounty = dispatch_request("GET", "/api/sessions/sess-bounty-exec", store)
            self.assertEqual(st_bounty, 200)
            bounty_detail = json.loads(raw_bounty.decode("utf-8"))
            self.assertEqual(bounty_detail["id"], "sess-bounty-exec")
            self.assertEqual(bounty_detail["sessionKind"], "bounty_exec")
            self.assertEqual(bounty_detail["linkedCardId"], "dlv-20261201-007")

    def test_outcomes_duration_and_five_anomaly_detectors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "home"
            code = home / "code"
            gemini = home / ".gemini"
            agents = home / ".agents"
            skill_store = home / ".local" / "share" / "agent-lens" / "skill-store"
            ws_dir = code / "person" / "demo-app"
            for d in (
                ws_dir / "src",
                ws_dir / "tests",
                ws_dir / ".agents" / "skills" / "shared-skill",
                skill_store / "shared-skill",
                gemini / "config",
                gemini / "antigravity" / "brain",
                agents / "skills",
            ):
                d.mkdir(parents=True, exist_ok=True)
            (ws_dir / "AGENTS.md").write_text("# Demo App\n", encoding="utf-8")

            # Mount `shared-skill` BOTH globally via ~/.gemini/config/skills.json AND as synced workspace copy
            skill_md = "---\nname: shared-skill\ndescription: Shared test skill\n---\n# Shared\n"
            (skill_store / "shared-skill" / "SKILL.md").write_text(skill_md, encoding="utf-8")
            (ws_dir / ".agents" / "skills" / "shared-skill" / "SKILL.md").write_text(skill_md, encoding="utf-8")
            (ws_dir / ".agents" / "skills" / "shared-skill" / ".agent-lens-managed.json").write_text(
                json.dumps({"slug": "shared-skill", "sourcePath": str(skill_store / "shared-skill")}),
                encoding="utf-8",
            )
            (gemini / "config" / "skills.json").write_text(
                json.dumps(
                    {
                        "entries": [
                            {
                                "path": str(skill_store),
                                "include_only": ["shared-skill"],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            # Create a workspace-scoped audit finding (dangling symlink inside demo-app) -> workspace_misconfig
            os.symlink(str(ws_dir / "missing-target"), str(ws_dir / ".agents" / "skills" / "broken-skill-link"))

            sid = "sess-forensics-1"
            brain_dir = gemini / "antigravity" / "brain" / sid
            brain_dir.mkdir(parents=True, exist_ok=True)
            (brain_dir / "walkthrough.md").write_text("# Walkthrough\nDone.\n", encoding="utf-8")

            parser_file = ws_dir / "src" / "parser.py"
            test_file = ws_dir / "tests" / "test_parser.py"
            parser_file.write_text("def parse(): pass\n", encoding="utf-8")
            test_file.write_text("def test_parse(): pass\n", encoding="utf-8")
            ws_skill_md = ws_dir / ".agents" / "skills" / "shared-skill" / "SKILL.md"

            events = [
                # Turn 1: 240s duration (>= 180s -> latency_spike), edits parser.py + test_parser.py + brain/walkthrough.md,
                # fails pytest twice then passes (-> retry_thrash), plus SSE EOF noise (must be ignored)
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "created_at": "2026-12-01T09:00:00Z",
                    "content": "<USER_REQUEST>Fix parser and add unit tests</USER_REQUEST>",
                },
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-01T09:00:30Z",
                    "model": "gemini-2.5-pro",
                    "tool_calls": [
                        {"name": "edit_file", "args": {"Path": json.dumps(str(parser_file))}},
                        {"name": "write_file", "args": {"Path": json.dumps(str(test_file))}},
                        {"name": "write_file", "args": {"Path": json.dumps(str(brain_dir / "walkthrough.md"))}},
                    ],
                },
                {
                    "step_index": 2,
                    "type": "ERROR_MESSAGE",
                    "status": "ERROR",
                    "created_at": "2026-12-01T09:01:00Z",
                    "content": "stream reading error: unexpected EOF",
                },
                {
                    "step_index": 3,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-01T09:01:30Z",
                    "model": "gemini-2.5-pro",
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"pytest tests/test_parser.py"'}}],
                },
                {
                    "step_index": 4,
                    "type": "GENERIC",
                    "status": "ERROR",
                    "created_at": "2026-12-01T09:02:00Z",
                    "content": "Command exited with code 1\nAssertionError: expected 1",
                },
                {
                    "step_index": 5,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-01T09:02:30Z",
                    "model": "gemini-2.5-pro",
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"pytest tests/test_parser.py"'}}],
                },
                {
                    "step_index": 6,
                    "type": "GENERIC",
                    "status": "ERROR",
                    "created_at": "2026-12-01T09:03:00Z",
                    "content": "Command exited with code 1\nAssertionError: expected 2",
                },
                {
                    "step_index": 7,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-01T09:03:30Z",
                    "model": "gemini-2.5-pro",
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": '"pytest tests/test_parser.py"'}}],
                },
                {
                    "step_index": 8,
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": "2026-12-01T09:04:00Z",
                    "content": "Command exited with code 0\n1 passed",
                },
                # Turn 2: 20s duration, edits parser.py a second time, wakes shared-skill, fails typecheck unresolved
                {
                    "step_index": 9,
                    "type": "USER_INPUT",
                    "created_at": "2026-12-01T09:05:00Z",
                    "content": "<USER_REQUEST>Run frontend typecheck</USER_REQUEST>",
                },
                {
                    "step_index": 10,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-01T09:05:10Z",
                    "model": "gemini-2.5-pro",
                    "tool_calls": [
                        {"name": "read_file", "args": {"Path": json.dumps(str(ws_skill_md))}},
                        {"name": "edit_file", "args": {"Path": json.dumps(str(parser_file))}},
                        {"name": "run_command", "args": {"CommandLine": '"npm --prefix web run typecheck"'}},
                    ],
                },
                {
                    "step_index": 11,
                    "type": "GENERIC",
                    "status": "ERROR",
                    "created_at": "2026-12-01T09:05:20Z",
                    "content": "Command exited with code 2\nTS2322: Type string is not assignable to number",
                },
            ]
            _write_transcript(brain_dir, events)

            _create_summaries_db(
                gemini / "antigravity" / "conversation_summaries.db",
                [
                    {
                        "conversation_id": sid,
                        "title": "Fix parser and typecheck",
                        "preview": "Fix parser and add unit tests",
                        "step_count": 12,
                        "last_modified_time": "2026-12-01T09:05:20Z",
                        "workspace_uris": json.dumps([ws_dir.as_uri()]),
                    }
                ],
            )

            store = SessionStore(home_dir=home, code_root=code, global_agents_dir=agents, gemini_dir=gemini)

            # Check SessionDetailResponse
            detail = store.get_session_detail(sid)
            self.assertIsNotNone(detail)
            assert detail is not None

            # 1. filesModified excludes brain/*.md artifacts & deduplicates repo writes
            mod_by_rel = {f["relPath"]: f for f in detail["filesModified"]}
            self.assertEqual(set(mod_by_rel.keys()), {"src/parser.py", "tests/test_parser.py"})
            self.assertEqual(mod_by_rel["src/parser.py"]["editCount"], 2)
            self.assertEqual(mod_by_rel["src/parser.py"]["turnIndices"], [1, 2])
            self.assertEqual(mod_by_rel["tests/test_parser.py"]["editCount"], 1)
            self.assertTrue(any(a.get("subtitle") == "walkthrough.md" or a.get("path", "").endswith("walkthrough.md") for a in detail["artifacts"]))

            # 2. Per-turn durationSec & turn-level forensics
            self.assertEqual(len(detail["turns"]), 2)
            t1, t2 = detail["turns"]
            self.assertEqual(t1["durationSec"], 240.0)
            self.assertEqual(t2["durationSec"], 20.0)
            self.assertEqual(detail["durationSec"], 260.0)
            self.assertIn("src/parser.py", t1["filesModified"])
            self.assertIn("tests/test_parser.py", t1["filesModified"])
            self.assertTrue(t1["hasAnomaly"])
            self.assertEqual(t1["severity"], "warn")
            self.assertGreaterEqual(t2["errorCount"], 1)
            self.assertTrue(t2["errorSummaries"])
            self.assertTrue(t2["hasAnomaly"])
            self.assertEqual(t2["severity"], "danger")

            # 3. All 5 deviation/anomaly detectors present
            anomalies = detail["anomalies"]
            kinds = {a["kind"] for a in anomalies}
            self.assertIn("unresolved_error", kinds)
            self.assertIn("retry_thrash", kinds)
            self.assertIn("latency_spike", kinds)
            self.assertIn("duplicate_skill_mount", kinds)
            self.assertIn("workspace_misconfig", kinds)

            unres = next(a for a in anomalies if a["kind"] == "unresolved_error")
            self.assertEqual(unres["severity"], "danger")
            self.assertIn("TS2322", unres["detail"] + unres["title"])
            self.assertFalse(any("unexpected EOF" in (a.get("detail", "") + a.get("title", "")) for a in anomalies))

            thrash = next(a for a in anomalies if a["kind"] == "retry_thrash")
            self.assertEqual(thrash["severity"], "warn")

            spike = next(a for a in anomalies if a["kind"] == "latency_spike")
            self.assertEqual(spike["severity"], "warn")
            self.assertEqual(spike["turnIndex"], 1)

            dup = next(a for a in anomalies if a["kind"] == "duplicate_skill_mount")
            self.assertEqual(dup["severity"], "warn")
            self.assertEqual(dup["targetSkillSlug"], "shared-skill")

            mis = next(a for a in anomalies if a["kind"] == "workspace_misconfig")
            self.assertEqual(mis["severity"], "warn")
            self.assertTrue(mis.get("targetFindingId"))

            # 4. awakened[] deduplicates shared-skill to a single entry with dual-mount label
            shared_awakened = [a for a in detail["awakened"] if a["name"] == "shared-skill"]
            self.assertEqual(len(shared_awakened), 1)
            self.assertEqual(shared_awakened[0]["scopeLabel"], "Workspace + Global Duplicate")

            # 5. Snapshot summary carries enriched mtime-cached signals
            snap = store.get_snapshot()
            self.assertEqual(len(snap["sessions"]), 1)
            s_sum = snap["sessions"][0]
            self.assertEqual(s_sum["durationSec"], 260.0)
            self.assertEqual(s_sum["modifiedFileCount"], 2)
            self.assertGreaterEqual(s_sum["anomalyCount"], 5)
            self.assertEqual(s_sum["anomalySeverity"], "danger")

    def test_audit_skills_json_shadow_conflict_vs_synced_managed_copy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "home"
            code = home / "code"
            gemini = home / ".gemini"
            agents = home / ".agents"
            skill_store = home / ".local" / "share" / "agent-lens" / "skill-store"
            ws_dir = code / "person" / "demo-ws"

            for slug in ("synced-skill", "drifted-skill", "unmanaged-skill"):
                (skill_store / slug).mkdir(parents=True, exist_ok=True)
                (skill_store / slug / "SKILL.md").write_text(
                    f"---\nname: {slug}\n---\n# {slug} v1\n",
                    encoding="utf-8",
                )
                (ws_dir / ".agents" / "skills" / slug).mkdir(parents=True, exist_ok=True)

            (ws_dir / "AGENTS.md").write_text("# Demo WS\n", encoding="utf-8")
            (gemini / "config").mkdir(parents=True, exist_ok=True)
            (agents / "skills").mkdir(parents=True, exist_ok=True)

            # Register all 3 in ~/.gemini/config/skills.json
            (gemini / "config" / "skills.json").write_text(
                json.dumps(
                    {
                        "entries": [
                            {
                                "path": str(skill_store),
                                "include_only": ["synced-skill", "drifted-skill", "unmanaged-skill"],
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            # 1. synced-skill: identical SKILL.md + valid .agent-lens-managed.json -> EXEMPT from skill_shadow_conflict
            (ws_dir / ".agents" / "skills" / "synced-skill" / "SKILL.md").write_text(
                "---\nname: synced-skill\n---\n# synced-skill v1\n",
                encoding="utf-8",
            )
            (ws_dir / ".agents" / "skills" / "synced-skill" / ".agent-lens-managed.json").write_text(
                json.dumps({"slug": "synced-skill", "sourcePath": str(skill_store / "synced-skill")}),
                encoding="utf-8",
            )

            # 2. drifted-skill: .agent-lens-managed.json present, but SKILL.md locally drifted -> MUST flag
            (ws_dir / ".agents" / "skills" / "drifted-skill" / "SKILL.md").write_text(
                "---\nname: drifted-skill\n---\n# drifted-skill LOCAL EDIT\n",
                encoding="utf-8",
            )
            (ws_dir / ".agents" / "skills" / "drifted-skill" / ".agent-lens-managed.json").write_text(
                json.dumps({"slug": "drifted-skill", "sourcePath": str(skill_store / "drifted-skill")}),
                encoding="utf-8",
            )

            # 3. unmanaged-skill: no .agent-lens-managed.json -> MUST flag
            (ws_dir / ".agents" / "skills" / "unmanaged-skill" / "SKILL.md").write_text(
                "---\nname: unmanaged-skill\n---\n# unmanaged-skill v1\n",
                encoding="utf-8",
            )

            workspaces = scan_workspaces(home, code, gemini)
            findings = run_audit(
                home_dir=home,
                code_root=code,
                global_agents_dir=agents,
                gemini_dir=gemini,
                workspaces=workspaces,
            )
            shadows = [f for f in findings if f["category"] == "skill_shadow_conflict"]
            shadow_paths = [f["path"] for f in shadows]

            self.assertFalse(any("synced-skill" in p for p in shadow_paths), shadows)
            self.assertTrue(any("drifted-skill" in p for p in shadow_paths), shadows)
            self.assertTrue(any("unmanaged-skill" in p for p in shadow_paths), shadows)
            for f in shadows:
                self.assertEqual(f["severity"], "warn")


if __name__ == "__main__":
    unittest.main()
