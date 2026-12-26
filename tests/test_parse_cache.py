"""Tests for persistent parse_cache, lite_telemetry transcript parsing, and read_messages pre-filtering."""

from __future__ import annotations

import json
import os
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from collections import Counter
from typing import Any, Dict, List, Tuple
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from lens_data import parse_cache, session_archive, session_store  # noqa: E402
from lens_data.parse_cache import cache_get, cache_put, file_stat_sig, is_path_under_home  # noqa: E402
from lens_data.schema import scrub_sensitive_text  # noqa: E402
from lens_data.session_archive import Source, codex_input, message_text, read_messages  # noqa: E402
from lens_data.session_store import SessionStore, clear_transcript_signal_cache, parse_transcript_file  # noqa: E402


def _reference_read_messages_no_prefilter(source: Source) -> Tuple[List[Tuple[int, str, str, str]], bool, int]:
    """Independent un-prefiltered reference implementation of session_archive.read_messages()."""
    messages = list(source.inline)
    posts: List[Tuple[str, str, str]] = []
    fallback: List[Tuple[str, str, str]] = []
    malformed = 0
    system = source.system
    pending_final = False
    raw_lines = () if source.inline else source.path.read_bytes().splitlines(keepends=True)
    for line in raw_lines:
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except (ValueError, UnicodeError):
            malformed += 1
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("type")
        stamp = str(event.get("timestamp") or event.get("created_at") or "")
        role, body = "", ""
        target = messages
        if source.app == "Codex":
            data = event.get("payload") or {}
            if not isinstance(data, dict):
                continue
            if kind == "compacted" and pending_final and messages:
                last = messages[-1]
                if last[0] == "assistant" and last[1][:96] in str(data.get("message") or ""):
                    messages.pop()
                    if fallback and fallback[-1][:2] == last[:2]:
                        fallback.pop()
            if kind != "token_usage_record" and data.get("type") != "token_count":
                pending_final = False
            if kind == "message":
                role = str(event.get("role") or "")
                body = message_text(event.get("content"))
            elif kind == "session_meta":
                system |= "subagent" in str(data.get("source"))
            elif kind == "response_item" and data.get("type") == "message":
                role = str(data.get("role") or "")
                body = message_text(data.get("content"))
                pending_final = bool(role == "assistant" and body and data.get("phase") == "final_answer")
            elif kind == "event_msg" and data.get("type") in ("user_message", "agent_message"):
                role = "user" if data["type"] == "user_message" else "assistant"
                body = message_text(data.get("message"))
                target = fallback
        elif source.app in ("Claude", "Pi"):
            if kind not in ("user", "assistant", "message"):
                continue
            data = event.get("message")
            if not isinstance(data, dict):
                continue
            role = str(data.get("role", kind) or "")
            body = message_text(data.get("content"))
        elif kind == "USER_INPUT":
            role = "user"
            body = message_text(event.get("content"))
            if "<USER_REQUEST>" in body:
                body = body.split("<USER_REQUEST>", 1)[1].split("</USER_REQUEST>", 1)[0].strip()
        elif kind == "PLANNER_RESPONSE":
            role = "assistant"
            body = message_text(event.get("content"))
            for call in event.get("tool_calls") or ():
                if (
                    isinstance(call, dict)
                    and call.get("name") == "post_message"
                    and isinstance(call.get("args"), dict)
                ):
                    text = message_text(call["args"].get("text"))
                    if text.startswith('"') and text.endswith('"'):
                        try:
                            text = json.loads(text)
                        except ValueError:
                            text = text.strip('"')
                    if text:
                        posts.append(("assistant", text, stamp))
        if role not in ("user", "assistant") or not body:
            continue
        if role == "user" and source.app == "Codex":
            role, body = codex_input(body)
            if not body:
                continue
        if role == "assistant" and source.app == "Codex":
            if body.endswith("</oai-mem-citation>"):
                body = body.rpartition("<oai-mem-citation>")[0].rstrip() or body
            if body.startswith("<heartbeat>"):
                if "<decision>NOTIFY</decision>" not in body:
                    continue
                body = body.partition("<message>")[2].partition("</message>")[0].strip()
            if body.startswith("<proposed_plan>") and body.endswith("</proposed_plan>"):
                body = body.removeprefix("<proposed_plan>").removesuffix("</proposed_plan>").strip()
            if not body:
                continue
        if role == "user" and (
            session_archive._is_noise_user_text(body)
            or body.startswith(
                (
                    "<environment_",
                    "<turn_aborted",
                    "<subagent_notification",
                    "<SYSTEM_MESSAGE>",
                    "<local-command",
                    "<task-notification>",
                )
            )
        ):
            continue
        target.append((role, body, stamp))
    if fallback:
        available = Counter((r, b) for r, b, _ in messages)
        for role, body, stamp in fallback:
            if available[role, body]:
                available[role, body] -= 1
            else:
                messages.append((role, body, stamp))
        messages.sort(key=lambda m: m[2])
    if source.system and posts:
        messages.extend(posts)
        messages.sort(key=lambda m: m[2])
    turn = 0
    result: List[Tuple[int, str, str, str]] = []
    for role, body, stamp in messages:
        if (
            role not in ("user", "assistant", "skill", "command", "attachment")
            or not isinstance(body, str)
            or not body.strip()
        ):
            continue
        if role != "assistant":
            turn += 1
        result.append((max(1, turn), role, scrub_sensitive_text(body), stamp))
    first = next((body.lower() for _, role, body, _ in result if role == "user"), "")
    automated = first.startswith(
        (
            "automation:",
            "<heartbeat>",
            "a previous agent produced",
            "reply with exact",
            "you are the agent lens flywheel",
            "you are executing agent lens flywheel",
        )
    )
    return result, (system or automated or not turn), malformed


def _write_rich_synthetic_transcript(root: pathlib.Path, *, extra_full_skill: str = "hydrated-skill") -> Tuple[pathlib.Path, pathlib.Path]:
    logs_dir = root / ".gemini" / "antigravity" / "brain" / "sess-rich-001" / ".system_generated" / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    ws_a = root / "code" / "alpha-repo"
    ws_b = root / "code" / "beta-repo"
    skill_md = root / ".agents" / "skills" / "deploy-guard" / "SKILL.md"
    custom_doc = root / "code" / "alpha-repo" / "docs" / "playbook.md"
    brain_art = root / ".gemini" / "antigravity" / "brain" / "sess-rich-001" / "walkthrough.md"
    brain_scratch = root / ".gemini" / "antigravity" / "brain" / "sess-rich-001" / "scratch" / "draft.py"

    events: List[Dict[str, Any]] = [
        {
            "step_index": 0,
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-12-20T10:00:00Z",
            "workspacePaths": [str(ws_a)],
            "content": (
                f"User connected the following local folders: ['{ws_a}', '{ws_b}']\n"
                "<preactivated_skills>\nname: alpha-pre\n- system:computer-use\n</preactivated_skills>"
            ),
        },
        {
            "type": "SYSTEM_MESSAGE",
            "created_at": "2026-12-20T10:00:01Z",
            "content": "<user_selected_skills>\n- user:beta-selected\n</user_selected_skills>",
        },
        {
            "step_index": 1,
            "type": "USER_INPUT",
            "created_at": "2026-12-20T10:00:05Z",
            "content": (
                "<SYSTEM_MESSAGE>background ping</SYSTEM_MESSAGE>\n"
                "<USER_REQUEST>\nPlease run @deploy-guard and /quick-lint on alpha-repo with @computer-use\n</USER_REQUEST>"
            ),
        },
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-20T10:00:10Z",
            "model": "gemini-3.1-pro",
            "input_tokens": 1200,
            "cache_read_tokens": 800,
            "output_tokens": 250,
            "tool_calls": [
                {"name": "default_api:read_file", "args": {"Path": json.dumps(str(skill_md))}},
                {"name": "view_file", "args": {"AbsolutePath": json.dumps(str(custom_doc)), "IsSkillFile": "true"}},
                {"name": "lookup_skills", "args": {"skill_names": json.dumps(["system:guide", "user:release-notes"])}},
                {"name": "get_skill_resources", "args": {"name": json.dumps("perf-audit")}},
                {"name": "mcp__github__list_issues", "args": {"repo": json.dumps("org/alpha")}},
                {"name": "mcp_linear_get_issue", "args": {"id": json.dumps("ENG-42")}},
                {"name": "execute_mcp", "args": {"ServerName": json.dumps("Figma"), "tool": json.dumps("inspect")}},
                {"name": "customsrv:run_check", "args": {"DirectoryPath": json.dumps(str(ws_a / "src"))}},
                {"name": "client:grep_search", "args": {"Query": json.dumps("TODO"), "SearchPath": json.dumps(str(ws_a / "pkg"))}},
                {"name": "read_file", "args": {"Path": json.dumps(str(root / ".agents" / "skills" / "ignored" / "SKILL.md"))}},
                {
                    "name": "edit_file",
                    "args": {
                        "Path": json.dumps(str(ws_a / "src" / "app.py")),
                        "Target": json.dumps("x = 1"),
                        "Replacement": json.dumps("x = 2\ny = 3"),
                    },
                },
                {
                    "name": "write_file",
                    "args": {
                        "Path": json.dumps(str(brain_art)),
                        "Content": json.dumps("# Walkthrough\nDone."),
                    },
                },
                {
                    "name": "write_file",
                    "args": {
                        "Path": json.dumps(str(brain_scratch)),
                        "Content": json.dumps("print('scratch')\n"),
                    },
                },
                {
                    "name": "run_command",
                    "args": {
                        "CommandLine": json.dumps("API_KEY=sk-1234567890abcdef1234567890abcdef pytest -q"),
                        "Cwd": json.dumps(str(ws_b)),
                        "RequiresNetworkAccess": "true",
                    },
                },
                {
                    "name": "swarm",
                    "args": {"action": json.dumps("add"), "name": json.dumps("worker-a"), "brief": json.dumps("Audit API")},
                },
                {
                    "name": "post_message",
                    "args": {"text": json.dumps("@worker-a please start")},
                },
            ],
        },
        {
            "step_index": 3,
            "type": "GENERIC",
            "created_at": "2026-12-20T10:00:14Z",
            "exit_code": 1,
            "content": "Command exited with code 1\nAssertionError: token sk-1234567890abcdef1234567890abcdef mismatch",
        },
        {
            "step_index": 4,
            "type": "USER_INPUT",
            "created_at": "2026-12-20T10:01:00Z",
            "content": "<SYSTEM_MESSAGE>pure system notification without user request</SYSTEM_MESSAGE>",
        },
        {
            "step_index": 5,
            "type": "USER_INPUT",
            "created_at": "2026-12-20T10:02:00Z",
            "content": "<USER_REQUEST>\nNow patch @beta-helper and update beta-repo\n</USER_REQUEST>",
        },
        {
            "step_index": 6,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-20T10:02:10Z",
            "model": "gemini-3.1-pro",
            "truncated_fields": ["tool_calls"],
            "tool_calls": [],
        },
        {
            "step_index": 7,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-20T10:02:20Z",
            "model": "gemini-3.1-pro",
            "cwd": str(ws_a / "sub"),
            "toolCall": {
                "name": "replace_file_content",
                "args": {
                    "TargetFile": json.dumps(str(ws_b / "lib.py")),
                    "TargetContent": json.dumps("old"),
                    "ReplacementContent": json.dumps("new"),
                },
            },
        },
        {
            "step_index": 8,
            "type": "GENERIC",
            "created_at": "2026-12-20T10:02:25Z",
            "lastUserInput": "Follow up with @extra-fallback",
            "content": "Updated lib.py",
        },
    ]

    full_events: List[Dict[str, Any]] = [
        {
            "step_index": 0,
            "type": "SYSTEM_MESSAGE",
            "content": "non-tool line skipped by byte precheck",
        },
        {
            "step_index": 2,
            "type": "PLANNER_RESPONSE",
            "tool_calls": [{"name": "read_file", "args": {"Path": json.dumps("/ignored/not-needed")}}],
        },
        {
            "step_index": 6,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-20T10:02:10Z",
            "tool_calls": [
                {
                    "name": "read_file",
                    "args": {"Path": json.dumps(str(root / ".agents" / "skills" / extra_full_skill / "SKILL.md"))},
                },
                {
                    "name": "mcp__slack__post_note",
                    "args": {"channel": json.dumps("ops")},
                },
                {
                    "name": "write_file",
                    "args": {
                        "Path": json.dumps(str(ws_b / "hydrated.py")),
                        "Content": json.dumps("def hydrated():\n    return True\n"),
                    },
                },
            ],
        },
    ]

    tp = logs_dir / "transcript.jsonl"
    fp = logs_dir / "transcript_full.jsonl"
    tp.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    fp.write_text("\n".join(json.dumps(e) for e in full_events) + "\n", encoding="utf-8")
    return tp, fp


class TestParseCacheAndLiteTelemetry(unittest.TestCase):
    def setUp(self) -> None:
        clear_transcript_signal_cache()

    def tearDown(self) -> None:
        clear_transcript_signal_cache()

    def test_parse_cache_readonly_safety_when_agent_lens_dir_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp) / "clean-home"
            home.mkdir(parents=True, exist_ok=True)
            sample = home / "sample.jsonl"
            sample.write_text('{"ok":true}\n', encoding="utf-8")
            sig = file_stat_sig(sample)
            self.assertIsNotNone(sig)

            # Without <home>/.agent-lens, cache_get and cache_put must create ZERO dirs/files.
            self.assertIsNone(cache_get(home, "unit_ns", "v1", "k1", sig))
            cache_put(home, "unit_ns", "v1", "k1", sig, {"value": 123})
            self.assertIsNone(cache_get(home, "unit_ns", "v1", "k1", sig))
            self.assertFalse((home / ".agent-lens").exists())
            self.assertEqual(list(home.iterdir()), [sample])

            # SessionStore + parse_transcript_file on clean temp home also creates ZERO .agent-lens dir.
            tp, _ = _write_rich_synthetic_transcript(home)
            self.assertFalse(is_path_under_home(tp))
            parsed_explicit = parse_transcript_file(tp, lite_telemetry=True, cache_home=home)
            self.assertTrue(parsed_explicit["skillReads"])
            self.assertFalse((home / ".agent-lens").exists())

            # Direct parse_transcript_file(tp) outside real Path.home() must NEVER call parse_cache!
            clear_transcript_signal_cache()
            with (
                mock.patch.object(session_store, "parse_cache_get", wraps=parse_cache.cache_get) as m_get,
                mock.patch.object(session_store, "parse_cache_put", wraps=parse_cache.cache_put) as m_put,
            ):
                parsed_direct = parse_transcript_file(tp, lite_telemetry=False)
                self.assertTrue(parsed_direct["rawTurns"])
                self.assertEqual(m_get.call_count, 0)
                self.assertEqual(m_put.call_count, 0)

    def test_parse_cache_hit_stat_invalidation_and_env_disable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp) / "home"
            (home / ".agent-lens").mkdir(parents=True, exist_ok=True)
            target = home / "trace.jsonl"
            target.write_text('{"step":1}\n', encoding="utf-8")

            sig1 = file_stat_sig(target)
            self.assertIsNotNone(sig1)
            small_val = {"count": 1, "tags": ["a", "b"]}
            large_val = {"count": 2, "blob": "x" * 4096}

            cache_put(home, "ns_test", "v1", "small", sig1, small_val)
            cache_put(home, "ns_test", "v1", "large", sig1, large_val)
            self.assertEqual(cache_get(home, "ns_test", "v1", "small", sig1), small_val)
            self.assertEqual(cache_get(home, "ns_test", "v1", "large", sig1), large_val)
            self.assertTrue((home / ".agent-lens" / "parse_cache_v1.sqlite").is_file())

            # Version and namespace isolation
            self.assertIsNone(cache_get(home, "ns_test", "v2", "small", sig1))
            self.assertIsNone(cache_get(home, "other_ns", "v1", "small", sig1))

            # 1-byte edit invalidates immediately
            target.write_text('{"step":1} \n', encoding="utf-8")
            sig2 = file_stat_sig(target)
            self.assertNotEqual(sig1, sig2)
            self.assertIsNone(cache_get(home, "ns_test", "v1", "small", sig2))

            cache_put(home, "ns_test", "v1", "small", sig2, {"count": 3})
            self.assertEqual(cache_get(home, "ns_test", "v1", "small", sig2), {"count": 3})

            # mtime-only change (identical file size!) invalidates immediately
            st = os.stat(target)
            os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))
            sig3 = file_stat_sig(target)
            self.assertNotEqual(sig2, sig3)
            self.assertIsNone(cache_get(home, "ns_test", "v1", "small", sig3))

            # AGENT_LENS_NO_PARSE_CACHE=1 disables both reads and writes
            cache_put(home, "ns_test", "v1", "small", sig3, {"count": 4})
            with mock.patch.dict(os.environ, {"AGENT_LENS_NO_PARSE_CACHE": "1"}):
                self.assertIsNone(cache_get(home, "ns_test", "v1", "small", sig3))
                cache_put(home, "ns_test", "v1", "disabled_key", sig3, {"count": 99})
            self.assertIsNone(cache_get(home, "ns_test", "v1", "disabled_key", sig3))
            self.assertEqual(cache_get(home, "ns_test", "v1", "small", sig3), {"count": 4})

    def test_parse_cache_never_caches_errors_none_or_corrupt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp) / "home"
            (home / ".agent-lens").mkdir(parents=True, exist_ok=True)
            missing = home / "missing.jsonl"
            self.assertIsNone(file_stat_sig(missing))

            existing = home / "ok.jsonl"
            existing.write_text("{}\n", encoding="utf-8")
            sig = file_stat_sig(existing)
            self.assertIsNotNone(sig)

            # None value, None stat_sig, and non-JSON/NaN values are never persisted
            cache_put(home, "ns_err", "v1", "k_none", sig, None)
            cache_put(home, "ns_err", "v1", "k_sig_none", None, {"ok": True})
            cache_put(home, "ns_err", "v1", "k_bad_obj", sig, {"obj": object()})
            cache_put(home, "ns_err", "v1", "k_nan", sig, {"v": float("nan")})
            self.assertIsNone(cache_get(home, "ns_err", "v1", "k_none", sig))
            self.assertIsNone(cache_get(home, "ns_err", "v1", "k_bad_obj", sig))
            self.assertIsNone(cache_get(home, "ns_err", "v1", "k_nan", sig))

            # Missing transcript must not insert any cache row
            res_missing = parse_transcript_file(missing, cache_home=home)
            self.assertEqual(res_missing["stepCount"], 0)
            db_path = home / ".agent-lens" / "parse_cache_v1.sqlite"
            self.assertFalse(db_path.exists())

            # Store valid row, then corrupt its blob in SQLite -> cache_get must return None cleanly
            cache_put(home, "ns_err", "v1", "k_corrupt", sig, {"valid": True})
            self.assertEqual(cache_get(home, "ns_err", "v1", "k_corrupt", sig), {"valid": True})
            con = sqlite3.connect(str(db_path))
            try:
                con.execute(
                    "UPDATE parse_cache SET compressed = 1, payload = ? WHERE cache_key = ?",
                    (sqlite3.Binary(b"not-valid-zlib"), "k_corrupt"),
                )
                con.commit()
            finally:
                con.close()
            self.assertIsNone(cache_get(home, "ns_err", "v1", "k_corrupt", sig))

            # Unreadable transcript (OSError on open) must NEVER cache an empty result
            tp, _ = _write_rich_synthetic_transcript(home)
            with mock.patch.object(pathlib.Path, "open", side_effect=OSError("simulated read error")):
                err_res = parse_transcript_file(tp, lite_telemetry=True, cache_home=home)
            self.assertEqual(err_res["skillReads"], [])
            # Next normal call must actually parse and return real data (not a cached empty error!)
            real_res = parse_transcript_file(tp, lite_telemetry=True, cache_home=home)
            self.assertTrue(real_res["skillReads"])

    def test_parse_transcript_lite_telemetry_exact_parity_and_skips_heavy_work(self) -> None:
        telemetry_fields = (
            "workspaceHints",
            "toolPathHints",
            "skillReads",
            "promptMentions",
            "mcpCallCounts",
            "mcpInvocations",
            "toolPrefixes",
            "repoWrites",
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp) / "home"
            tp, _ = _write_rich_synthetic_transcript(root)

            for is_child in (False, True):
                clear_transcript_signal_cache()
                full_res = parse_transcript_file(tp, actor_handle="@coordinator", is_child=is_child, lite_telemetry=False)

                with (
                    mock.patch.object(session_store, "scrub_sensitive_text", wraps=session_store.scrub_sensitive_text) as m_scrub,
                    mock.patch.object(session_store, "_clean_step_preview", wraps=session_store._clean_step_preview) as m_preview,
                    mock.patch.object(session_store, "_scrub_display_prefix", wraps=session_store._scrub_display_prefix) as m_prefix,
                ):
                    lite_res = parse_transcript_file(tp, actor_handle="@coordinator", is_child=is_child, lite_telemetry=True)
                    self.assertEqual(m_scrub.call_count, 0)
                    self.assertEqual(m_preview.call_count, 0)
                    self.assertEqual(m_prefix.call_count, 0)

                for field in telemetry_fields:
                    self.assertEqual(
                        lite_res[field],
                        full_res[field],
                        f"Mismatch on field={field} (is_child={is_child})",
                    )
                self.assertEqual(set(lite_res["writeStats"].keys()), set(full_res["writeStats"].keys()))

                # Confirm rich synthetic transcript actually exercised every telemetry field
                self.assertGreaterEqual(len(lite_res["workspaceHints"]), 3)
                self.assertGreaterEqual(len(lite_res["toolPathHints"]), 2)
                self.assertGreaterEqual(len(lite_res["skillReads"]), 7)
                self.assertGreaterEqual(len(lite_res["promptMentions"]), 3)
                self.assertEqual(lite_res["mcpInvocations"], {"github", "linear", "figma", "slack"})
                self.assertEqual(dict(lite_res["mcpCallCounts"]), {"github": 1, "linear": 1, "figma": 1, "slack": 1})
                self.assertEqual(dict(lite_res["toolPrefixes"]), {"customsrv": 1})
                self.assertEqual(len(lite_res["repoWrites"]), 3)
                if not is_child:
                    # Turn 1 edit_file + Turn 2 hydrated write_file + Turn 2 replace_file_content
                    self.assertEqual([t for _, t in lite_res["repoWrites"]], [1, 2, 2])
                else:
                    self.assertEqual([t for _, t in lite_res["repoWrites"]], [1, 1, 1])

                # Confirm heavy display/timeline structures were skipped in lite_telemetry mode
                self.assertEqual(lite_res["stepSamples"], [])
                self.assertEqual(lite_res["cmdEvents"], [])
                self.assertEqual(lite_res["rawTurns"], [])
                self.assertEqual(lite_res["boardPosts"], [])
                self.assertEqual(lite_res["permEvents"], [])
                # While full mode populated them
                self.assertTrue(full_res["stepSamples"])
                self.assertTrue(full_res["cmdEvents"])
                self.assertTrue(full_res["boardPosts"])
                self.assertTrue(full_res["permEvents"])

    def test_parse_transcript_disk_cache_roundtrip_and_full_jsonl_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp) / "home"
            (home / ".agent-lens").mkdir(parents=True, exist_ok=True)
            tp, fp = _write_rich_synthetic_transcript(home, extra_full_skill="hydrated-v1")

            # 1. Populate both transcript_full and transcript_tel disk caches
            fresh_full = parse_transcript_file(tp, actor_handle="@coordinator", is_child=False, lite_telemetry=False, cache_home=home)
            fresh_tel = parse_transcript_file(tp, actor_handle="@coordinator", is_child=False, lite_telemetry=True, cache_home=home)

            # 2. Clear memory caches and verify disk-cache hit returns 100% identical structures & Python types
            clear_transcript_signal_cache()
            with mock.patch.object(pathlib.Path, "open", side_effect=AssertionError("Should hit parse_cache without reading transcript")):
                cached_full = parse_transcript_file(tp, actor_handle="@coordinator", is_child=False, lite_telemetry=False, cache_home=home)
                cached_tel = parse_transcript_file(tp, actor_handle="@coordinator", is_child=False, lite_telemetry=True, cache_home=home)

            self.assertEqual(cached_full, fresh_full)
            self.assertEqual(cached_tel, fresh_tel)
            self.assertIsInstance(cached_full["modelCounts"], Counter)
            self.assertIsInstance(cached_full["toolCounts"], Counter)
            self.assertIsInstance(cached_full["mcpInvocations"], set)
            self.assertIsInstance(cached_full["mcpCallCounts"], Counter)
            self.assertIsInstance(cached_full["toolPrefixes"], Counter)
            self.assertIsInstance(cached_full["repoWrites"][0], tuple)
            self.assertIsInstance(cached_full["promptMentions"][0], tuple)
            self.assertIsInstance(cached_full["rawTurns"][0]["toolCounts"], Counter)
            self.assertIsInstance(cached_full["rawTurns"][0]["spawnedWorkers"], set)

            # 3. Mutate ONLY transcript_full.jsonl (without modifying transcript.jsonl) -> must invalidate both caches!
            orig_tp_stat = os.stat(tp)
            updated_full_text = fp.read_text(encoding="utf-8").replace("hydrated-v1", "hydrated-v2")
            fp.write_text(updated_full_text, encoding="utf-8")
            os.utime(tp, ns=(orig_tp_stat.st_atime_ns, orig_tp_stat.st_mtime_ns))

            clear_transcript_signal_cache()
            reloaded_tel = parse_transcript_file(tp, actor_handle="@coordinator", is_child=False, lite_telemetry=True, cache_home=home)
            reloaded_full = parse_transcript_file(tp, actor_handle="@coordinator", is_child=False, lite_telemetry=False, cache_home=home)
            tel_slugs = {sr["slug"] for sr in reloaded_tel["skillReads"]}
            full_slugs = {sr["slug"] for sr in reloaded_full["skillReads"]}
            self.assertIn("hydrated-v2", tel_slugs)
            self.assertNotIn("hydrated-v1", tel_slugs)
            self.assertIn("hydrated-v2", full_slugs)
            self.assertNotIn("hydrated-v1", full_slugs)

            # 4. Mutate transcript.jsonl by appending an MCP tool call -> must invalidate immediately
            with tp.open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "step_index": 9,
                            "type": "PLANNER_RESPONSE",
                            "created_at": "2026-12-20T10:03:00Z",
                            "tool_calls": [{"name": "mcp__notion__search", "args": {"q": json.dumps("plan")}}],
                        }
                    )
                    + "\n"
                )
            clear_transcript_signal_cache()
            after_edit_tel = parse_transcript_file(tp, actor_handle="@coordinator", is_child=False, lite_telemetry=True, cache_home=home)
            self.assertIn("notion", after_edit_tel["mcpInvocations"])

            # 5. Verify SessionStore.get_config_usage_telemetry works cleanly with cache_home
            store = SessionStore(home_dir=home, code_root=home / "code", global_agents_dir=home / ".agents", gemini_dir=home / ".gemini")
            telem = store.get_config_usage_telemetry([], known_skill_slugs=["deploy-guard", "hydrated-v2"])
            self.assertIn("deploy-guard", telem["skills"])
            self.assertIn("hydrated-v2", telem["skills"])
            self.assertIn("notion", telem["mcp"])

    def test_session_archive_read_messages_prefilter_parity_and_malformed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            big_blob = "X" * 8192

            # 1. Codex transcript with giant non-dialog lines, compaction/pending_final edge cases, and truncated JSONL
            codex_path = root / "rollout-codex-1.jsonl"
            codex_lines = [
                json.dumps({"type": "session_meta", "timestamp": "2026-12-20T01:00:00Z", "payload": {"source": "cli"}}),
                json.dumps({"type": "response_item", "timestamp": "2026-12-20T01:00:01Z", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Fix the cache"}]}}),
                json.dumps({"type": "response_item", "timestamp": "2026-12-20T01:00:02Z", "payload": {"type": "reasoning", "summary": big_blob}}),
                json.dumps({"type": "response_item", "timestamp": "2026-12-20T01:00:03Z", "payload": {"type": "custom_tool_call", "name": "shell", "arguments": "{}"}}),
                json.dumps({"type": "response_item", "timestamp": "2026-12-20T01:00:04Z", "payload": {"type": "custom_tool_call_output", "output": big_blob}}),
                json.dumps({"type": "response_item", "timestamp": "2026-12-20T01:00:05Z", "payload": {"type": "function_call", "name": "read", "arguments": "{}"}}),
                json.dumps({"type": "response_item", "timestamp": "2026-12-20T01:00:06Z", "payload": {"type": "function_call_output", "output": big_blob}}),
                json.dumps({"type": "response_item", "timestamp": "2026-12-20T01:00:07Z", "payload": {"type": "item_completed", "detail": big_blob}}),
                # final_answer followed by token_usage_record + compacted -> MUST be popped!
                json.dumps({"type": "response_item", "timestamp": "2026-12-20T01:00:08Z", "payload": {"type": "message", "role": "assistant", "phase": "final_answer", "content": [{"type": "output_text", "text": "Compaction summary note to pop"}]}}),
                json.dumps({"type": "token_usage_record", "timestamp": "2026-12-20T01:00:09Z", "payload": {"tokens": 100}}),
                json.dumps({"type": "compacted", "timestamp": "2026-12-20T01:00:10Z", "payload": {"message": "Compaction summary note to pop with extra context"}}),
                # final_answer followed by custom_tool_call_output (resets pending_final=False!) + compacted -> MUST NOT be popped!
                json.dumps({"type": "response_item", "timestamp": "2026-12-20T01:00:11Z", "payload": {"type": "message", "role": "assistant", "phase": "final_answer", "content": [{"type": "output_text", "text": "Keep this real answer"}]}}),
                json.dumps({"type": "response_item", "timestamp": "2026-12-20T01:00:12Z", "payload": {"type": "custom_tool_call_output", "output": "resets pending_final"}}),
                json.dumps({"type": "compacted", "timestamp": "2026-12-20T01:00:13Z", "payload": {"message": "Keep this real answer checkpoint"}}),
                json.dumps({"type": "event_msg", "timestamp": "2026-12-20T01:00:14Z", "payload": {"type": "agent_reasoning", "text": big_blob}}),
                json.dumps({"type": "event_msg", "timestamp": "2026-12-20T01:00:15Z", "payload": {"type": "user_message", "message": "Second question"}}),
                json.dumps({"type": "event_msg", "timestamp": "2026-12-20T01:00:16Z", "payload": {"type": "agent_message", "message": "Second answer"}}),
                # Truncated and malformed JSONL lines MUST still increment malformed!
                '{"type":"response_item","payload":{"type":"custom_tool_call_output","output":"truncated without closing brace',
                "corrupted-not-json-line",
            ]
            codex_path.write_text("\n".join(codex_lines) + "\n", encoding="utf-8")

            # 2. Claude transcript with noise lines and truncated line
            claude_path = root / "claude-1.jsonl"
            claude_lines = [
                json.dumps({"type": "system", "subtype": "init", "cwd": "/tmp/repo"}),
                json.dumps({"type": "file-history-snapshot", "snapshot": {"blob": big_blob}}),
                json.dumps({"type": "progress", "data": {"output": big_blob}}),
                json.dumps({"type": "user", "timestamp": "2026-12-20T02:00:01Z", "message": {"role": "user", "content": "Review PR"}}),
                json.dumps({"type": "assistant", "timestamp": "2026-12-20T02:00:02Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "Looks good"}]}}),
                '{"type":"progress","data":{"truncated":true',
            ]
            claude_path.write_text("\n".join(claude_lines) + "\n", encoding="utf-8")

            # 3. Antigravity & Antigravity CLI transcripts with GENERIC noise and truncated line
            ag_path = root / "ag-transcript.jsonl"
            ag_lines = [
                json.dumps({"type": "SYSTEM_MESSAGE", "created_at": "2026-12-20T03:00:00Z", "content": "init"}),
                json.dumps({"type": "USER_INPUT", "created_at": "2026-12-20T03:00:01Z", "content": "<USER_REQUEST>\nSpeed up startup\n</USER_REQUEST>"}),
                json.dumps({"type": "GENERIC", "created_at": "2026-12-20T03:00:02Z", "content": big_blob}),
                json.dumps({"type": "PLANNER_RESPONSE", "created_at": "2026-12-20T03:00:03Z", "content": "Added persistent parse cache."}),
                '{"type":"GENERIC","content":"truncated line',
            ]
            ag_path.write_text("\n".join(ag_lines) + "\n", encoding="utf-8")

            # 4. Pi transcript with noise lines and truncated line
            pi_path = root / "pi-1.jsonl"
            pi_lines = [
                json.dumps({"type": "session", "id": "pi-1", "cwd": "/tmp/pi"}),
                json.dumps({"type": "model_change", "model": "claude-sonnet"}),
                json.dumps({"type": "thinking_level_change", "level": "high"}),
                json.dumps({"type": "message", "timestamp": "2026-12-20T04:00:01Z", "message": {"role": "user", "content": "Check tests"}}),
                json.dumps({"type": "message", "timestamp": "2026-12-20T04:00:02Z", "message": {"role": "assistant", "content": "All green"}}),
                '{"type":"session","truncated":1',
            ]
            pi_path.write_text("\n".join(pi_lines) + "\n", encoding="utf-8")

            cases = [
                (Source("codex:1", "Codex", codex_path), 2, ["Fix the cache", "Keep this real answer", "Second question", "Second answer"]),
                (Source("claude:1", "Claude", claude_path), 1, ["Review PR", "Looks good"]),
                (Source("ag-1", "Antigravity", ag_path), 1, ["Speed up startup", "Added persistent parse cache."]),
                (Source("ag-cli-1", "Antigravity CLI", ag_path), 1, ["Speed up startup", "Added persistent parse cache."]),
                (Source("pi:1", "Pi", pi_path), 1, ["Check tests", "All green"]),
            ]

            for src, expected_malformed, expected_bodies in cases:
                ref_out = _reference_read_messages_no_prefilter(src)
                total_nonempty = sum(1 for ln in src.path.read_bytes().splitlines() if ln.strip())
                with mock.patch.object(session_archive.json, "loads", wraps=json.loads) as m_loads:
                    actual_out = read_messages(src)
                    self.assertLess(
                        m_loads.call_count,
                        total_nonempty,
                        f"Expected byte pre-filter to skip non-dialog json.loads calls for {src.app}",
                    )
                self.assertEqual(actual_out, ref_out, f"Pre-filter diverged from un-prefiltered reference for {src.app}")
                self.assertEqual(actual_out[2], expected_malformed, f"Malformed count mismatch for {src.app}")
                self.assertEqual([row[2] for row in actual_out[0]], expected_bodies, f"Body mismatch for {src.app}")

            # Verify read_messages never persists malformed files into parse_cache, but does persist clean ones
            cache_home = root / "cache-home"
            (cache_home / ".agent-lens").mkdir(parents=True, exist_ok=True)
            _, _, bad_count = read_messages(Source("codex:bad", "Codex", codex_path), cache_home=cache_home)
            self.assertEqual(bad_count, 2)
            self.assertFalse((cache_home / ".agent-lens" / "parse_cache_v1.sqlite").exists())

            clean_ag = root / "ag-clean.jsonl"
            clean_ag.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "USER_INPUT", "created_at": "2026-12-20T03:00:01Z", "content": "<USER_REQUEST>\nClean prompt\n</USER_REQUEST>"}),
                        json.dumps({"type": "GENERIC", "created_at": "2026-12-20T03:00:02Z", "content": big_blob}),
                        json.dumps({"type": "PLANNER_RESPONSE", "created_at": "2026-12-20T03:00:03Z", "content": "Clean reply"}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            clean_src = Source("ag-clean", "Antigravity", clean_ag)
            clean_out = read_messages(clean_src, cache_home=cache_home)
            self.assertEqual(clean_out[2], 0)
            self.assertTrue((cache_home / ".agent-lens" / "parse_cache_v1.sqlite").is_file())
            with session_archive._READ_MESSAGES_CACHE_LOCK:
                session_archive._READ_MESSAGES_CACHE.clear()
            with mock.patch.object(session_archive, "lines", side_effect=AssertionError("Should hit archive_msgs parse_cache")):
                disk_out = read_messages(clean_src, cache_home=cache_home)
            self.assertEqual(disk_out, clean_out)


if __name__ == "__main__":
    unittest.main()
