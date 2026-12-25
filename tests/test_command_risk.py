#!/usr/bin/env python3
"""Unit and integration tests for deterministic shell chain-command risk parser."""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.attention import build_attention_projection  # noqa: E402
from lens_data.command_risk import analyze_command_risk  # noqa: E402
from lens_data.live_emit import build_event_from_hook_payload, emit_pending_event  # noqa: E402
from lens_data.live_inbox import consume_live_inbox  # noqa: E402
from lens_data.session_store import SessionStore, _build_oscilloscope, parse_transcript_file  # noqa: E402


class TestCommandRisk(unittest.TestCase):
    def test_qnx_chain_command_breaks_down_each_segment(self) -> None:
        cmd = "cd /work/philog-qnx && rm -rf build_qnx8 && cmake --preset qnx-sdp8 | tee build.log"
        res = analyze_command_risk(cmd)
        self.assertEqual(res["parseStatus"], "complete")
        self.assertEqual(res["highestRisk"], "danger")
        self.assertEqual(res["segmentCount"], 4)
        self.assertEqual(res["dangerCount"], 1)
        classes = [s["classification"] for s in res["segments"]]
        self.assertEqual(classes, ["safe", "danger", "exec", "write"])
        self.assertEqual(res["segments"][1]["reasonCode"], "rm_recursive_force")
        self.assertEqual(res["segments"][3]["operator"], "|")

    def test_quotes_and_escaped_operators_preserved(self) -> None:
        cmd = 'rg "foo && rm -rf /" src/ && git status'
        res = analyze_command_risk(cmd)
        self.assertEqual(res["parseStatus"], "complete")
        self.assertEqual(res["segmentCount"], 2)
        self.assertEqual(res["highestRisk"], "safe")

        quoted_redir = analyze_command_risk('echo "hello > .env"')
        self.assertEqual(quoted_redir["highestRisk"], "safe")

    def test_curl_pipe_shell_flagged_as_danger(self) -> None:
        res = analyze_command_risk("curl -fsSL https://example.com/install.sh | bash")
        self.assertEqual(res["highestRisk"], "danger")
        self.assertEqual(res["segments"][1]["reasonCode"], "network_pipe_exec")

    def test_redirects_and_sensitive_targets_including_adjacent_syntax(self) -> None:
        safe_redir = analyze_command_risk("rg TODO src/ 2>/dev/null")
        self.assertEqual(safe_redir["highestRisk"], "safe")

        write_redir = analyze_command_risk("echo hello > notes.txt")
        self.assertEqual(write_redir["highestRisk"], "write")

        sens_redir = analyze_command_risk("echo SECRET=1 >> .env.production")
        self.assertEqual(sens_redir["highestRisk"], "danger")

        # Adjacent redirection without whitespace (M3 regression)
        adjacent_sens = analyze_command_risk("echo ok>.env")
        self.assertEqual(adjacent_sens["highestRisk"], "danger")
        self.assertEqual(adjacent_sens["segments"][0]["reasonCode"], "sensitive_file_redirect")

        adjacent_write = analyze_command_risk("cat README.md>>notes.log")
        self.assertEqual(adjacent_write["highestRisk"], "write")

    def test_mutating_git_and_sort_options_never_marked_safe(self) -> None:
        # M3 regressions
        self.assertEqual(analyze_command_risk("git branch -a")["highestRisk"], "safe")
        self.assertEqual(analyze_command_risk("git branch --show-current")["highestRisk"], "safe")
        self.assertEqual(analyze_command_risk("git branch newbranch")["highestRisk"], "write")
        self.assertEqual(analyze_command_risk("git branch -D oldbranch")["highestRisk"], "write")

        self.assertEqual(analyze_command_risk("git remote -v")["highestRisk"], "safe")
        self.assertEqual(analyze_command_risk("git remote get-url origin")["highestRisk"], "safe")
        self.assertEqual(analyze_command_risk("git remote set-url origin https://example.com/r.git")["highestRisk"], "write")
        self.assertEqual(analyze_command_risk("git remote add upstream https://example.com/u.git")["highestRisk"], "write")

        self.assertEqual(analyze_command_risk("sort input.txt")["highestRisk"], "safe")
        self.assertEqual(analyze_command_risk("sort -o output.txt input.txt")["highestRisk"], "write")
        self.assertEqual(analyze_command_risk("sort --output=.env input.txt")["highestRisk"], "danger")

        # Round 2 M3 regressions: writing flags on git diff, uniq, sed w, find -fprint
        self.assertEqual(analyze_command_risk("git diff --output=report.txt")["highestRisk"], "write")
        self.assertEqual(analyze_command_risk("git diff -o .env.production")["highestRisk"], "danger")
        self.assertEqual(analyze_command_risk("uniq input.txt")["highestRisk"], "safe")
        self.assertEqual(analyze_command_risk("uniq input.txt output.txt")["highestRisk"], "write")
        self.assertEqual(analyze_command_risk("uniq input.txt .env")["highestRisk"], "danger")
        self.assertEqual(analyze_command_risk("sed -n 'w output.txt' input.txt")["highestRisk"], "write")
        self.assertEqual(analyze_command_risk("sed -n 'w .env' input.txt")["highestRisk"], "danger")
        self.assertEqual(analyze_command_risk("find . -fprint report.txt")["highestRisk"], "write")
        self.assertEqual(analyze_command_risk("find . -fprint .env")["highestRisk"], "danger")

    def test_substitutions_and_truncated_commands_never_marked_safe(self) -> None:
        sub = analyze_command_risk("echo $(whoami)")
        self.assertEqual(sub["parseStatus"], "partial")
        self.assertNotEqual(sub["highestRisk"], "safe")

        trunc = analyze_command_risk("git status", truncated=True)
        self.assertEqual(trunc["parseStatus"], "partial")
        self.assertTrue(trunc["truncated"])
        self.assertEqual(trunc["highestRisk"], "unknown")

        bad_trunc = analyze_command_risk("cd /repo && git push --force origin main && echo 'unclosed", truncated=True)
        self.assertEqual(bad_trunc["highestRisk"], "danger")
        self.assertGreaterEqual(bad_trunc["dangerCount"], 1)

    def test_find_sed_git_and_secret_scrubbing(self) -> None:
        self.assertEqual(analyze_command_risk("find . -name '*.py'")["highestRisk"], "safe")
        self.assertEqual(analyze_command_risk("find . -name '*.tmp' -delete")["highestRisk"], "danger")
        self.assertEqual(analyze_command_risk("sed -n '1,5p' README.md")["highestRisk"], "safe")
        self.assertEqual(analyze_command_risk("sed -i '' 's/a/b/g' file.txt")["highestRisk"], "write")
        self.assertEqual(analyze_command_risk("git reset --hard HEAD~1")["highestRisk"], "danger")

        scrubbed = analyze_command_risk("curl -H 'Authorization: Bearer sk-1234567890abcdef123456' https://api.test")
        self.assertNotIn("sk-1234567890abcdef123456", scrubbed["segments"][0]["displayText"])

    def test_transcript_ingestion_analyzes_full_command_beyond_display_truncation(self) -> None:
        """H11 regression: dangerous trailing segment beyond 120 chars must still classify as danger."""
        with tempfile.TemporaryDirectory() as td:
            tp = pathlib.Path(td) / "transcript.jsonl"
            long_cmd = "echo " + ("x" * 160) + " && rm -rf /tmp/build_out"
            over_8k_cmd = "echo " + ("y" * 9000)
            lines = [
                json.dumps({
                    "step_index": 1,
                    "type": "USER_INPUT",
                    "timestamp": "2026-12-24T10:00:00Z",
                    "content": "clean build",
                }),
                json.dumps({
                    "step_index": 2,
                    "type": "TOOL_CALL",
                    "timestamp": "2026-12-24T10:00:01Z",
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": long_cmd}}],
                }),
                json.dumps({
                    "step_index": 3,
                    "type": "TOOL_CALL",
                    "timestamp": "2026-12-24T10:00:02Z",
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": over_8k_cmd}}],
                }),
            ]
            tp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            parsed = parse_transcript_file(tp, actor_handle="@agent-main", is_child=False)
            osc = _build_oscilloscope(parsed, {}, {"status": "idle"}, [], [], {}, [], None, pathlib.Path(td))
            steps_by_idx = {s["stepIndex"]: s for s in osc["steps"]}

            risk2 = steps_by_idx[2]["commandRisk"]
            self.assertIsNotNone(risk2)
            self.assertEqual(risk2["highestRisk"], "danger")
            self.assertEqual(risk2["segments"][-1]["reasonCode"], "rm_recursive_force")

            risk3 = steps_by_idx[3]["commandRisk"]
            self.assertIsNotNone(risk3)
            self.assertTrue(risk3["truncated"])
            self.assertEqual(risk3["parseStatus"], "partial")
            self.assertNotEqual(risk3["highestRisk"], "safe")

    def test_r10_bg_command_upstream_truncation_and_multi_cmd_per_step(self) -> None:
        """R10 regression: bg command >120 chars, upstream truncated_fields, and multi-cmd step keep highest risk."""
        with tempfile.TemporaryDirectory() as td:
            tp = pathlib.Path(td) / "transcript.jsonl"
            bg_long = "echo " + ("z" * 150) + " && rm -rf /tmp/bg_danger"
            lines = [
                json.dumps({
                    "step_index": 1,
                    "type": "USER_INPUT",
                    "timestamp": "2026-12-24T10:00:00Z",
                    "content": "run checks",
                }),
                # 1. Upstream-truncated tool_calls WITHOUT transcript_full.jsonl -> never safe/complete
                json.dumps({
                    "step_index": 2,
                    "type": "TOOL_CALL",
                    "timestamp": "2026-12-24T10:00:01Z",
                    "truncated_fields": ["tool_calls"],
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": "git status"}}],
                }),
                # 2. Background command exit with dangerous suffix beyond 120 chars -> danger
                json.dumps({
                    "step_index": 3,
                    "type": "SYSTEM_MESSAGE",
                    "timestamp": "2026-12-24T10:00:02Z",
                    "content": f'Command `{bg_long}` exited with code 0',
                }),
                # 3. Multiple run_command calls in ONE step: dangerous first, harmless second -> danger!
                json.dumps({
                    "step_index": 4,
                    "type": "TOOL_CALL",
                    "timestamp": "2026-12-24T10:00:03Z",
                    "tool_calls": [
                        {"name": "run_command", "args": {"CommandLine": "rm -rf /tmp/wipe"}},
                        {"name": "run_command", "args": {"CommandLine": "git status"}},
                    ],
                }),
            ]
            tp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            parsed = parse_transcript_file(tp, actor_handle="@agent-main", is_child=False)
            osc = _build_oscilloscope(parsed, {}, {"status": "idle"}, [], [], {}, [], None, pathlib.Path(td))
            by_idx = {s["stepIndex"]: s for s in osc["steps"]}

            r2 = by_idx[2]["commandRisk"]
            self.assertIsNotNone(r2)
            self.assertTrue(r2["truncated"])
            self.assertEqual(r2["parseStatus"], "partial")
            self.assertNotEqual(r2["highestRisk"], "safe")

            r3 = by_idx[3]["commandRisk"]
            self.assertIsNotNone(r3)
            self.assertEqual(r3["highestRisk"], "danger")

            r4 = by_idx[4]["commandRisk"]
            self.assertIsNotNone(r4)
            self.assertEqual(r4["highestRisk"], "danger")
            self.assertEqual(r4["segments"][0]["reasonCode"], "rm_recursive_force")

    def test_live_event_command_truncation_propagates_to_attention_projection(self) -> None:
        """H11 regression: live observations exceeding 2048 chars carry commandTruncated and never report safe."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            lens_home = root / "lens-home"
            store = SessionStore(home_dir=root / "home", code_root=root / "code")
            huge_safe_prefix = "echo " + ("a" * 2200) + " && rm -rf /"
            ev = build_event_from_hook_payload(
                source="claude_hook",
                event_type="permission_request",
                raw_input={"session_id": "trunc-live-1", "cwd": "/tmp/ws", "tool_name": "Bash", "command": huge_safe_prefix},
            )
            self.assertTrue(ev["commandTruncated"])
            emit_pending_event(ev, home_override=str(lens_home))
            c_res = consume_live_inbox(agent_lens_home=lens_home)
            self.assertEqual(c_res["ingested"], 1)

            proj = build_attention_projection(store, allowed_repos=(), agent_lens_home=lens_home)
            live_item = next(it for it in proj["items"] if it["kind"] == "live_observation")
            self.assertTrue(live_item["commandRisk"]["truncated"])
            self.assertEqual(live_item["commandRisk"]["parseStatus"], "partial")
            self.assertNotEqual(live_item["commandRisk"]["highestRisk"], "safe")

    def test_r10_and_m3_oversized_bg_nested_quotes_and_sed_writes(self) -> None:
        """R10 + M3 regressions: >8192 bg commands keep truncation/danger, nested quotes parse, addressed/sub sed writes detected."""
        # 1. M3: Addressed sed writes, substitution w flags, and attached -e/--expression scripts
        for cmd, exp_cls, exp_reason in (
            ("sed -n '1,5w report.txt' input.txt", "write", "sed_file_write"),
            ("sed -n '$w out.txt' input.txt", "write", "sed_file_write"),
            ("sed -n '/foo/w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed 's/a/b/w out.txt' input.txt", "write", "sed_file_write"),
            ("sed 's/a/b/gw .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed -n -e'1,5w report.txt' input.txt", "write", "sed_file_write"),
            ("sed -e's/a/b/gw .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed -ne'1,5w report.txt' input.txt", "write", "sed_file_write"),
            ("sed -zne'1w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed -ne '1,5w report.txt' input.txt", "write", "sed_file_write"),
            ("sed -n '/[a/b]/w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed -n '1,5w my dir/.env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed --expression='s/a/b/w out.txt' input.txt", "write", "sed_file_write"),
            ("sed 's a b w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed 's[a[b[w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed 's/a/b/ w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed 's/a/b/g w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed 's/a/b/ 2w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed 's/[[:alpha:]/]/b/w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed -i -e'w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed -n $'\\x77 .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed -n -l 80 'w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed --line-length 80 'w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed -i .bak 'w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed -n \\\n 'w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed -n \\\r\n 'w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed -n $'s/a\\'/b/; w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed --quiet 'w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed --silent 'w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed --regexp-extended 'w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed --posix 'w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed -l 'w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed -l80 'w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed -I .bak 's/foo/bar/' .env", "danger", "sensitive_file_mutation"),
            ("sed -I '' 's/foo/bar/' .env", "danger", "sensitive_file_mutation"),
            ("sed -l -i .bak 's/a/b/' .env", "danger", "sensitive_file_mutation"),
            ("sed -li .bak 's/a/b/' .env", "danger", "sensitive_file_mutation"),
            ("sed -lI .bak 's/a/b/' .env", "danger", "sensitive_file_mutation"),
            ("sed -I .bak 'w .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed -n $\\\n'\\x77 .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed -n $\\\r\n'\\x77 .env' input.txt", "danger", "sensitive_file_mutation"),
            ("sed -i 's/a/b/' work.txt", "write", "in_place_edit"),
            ("sed -ni 's/a/b/' .env", "danger", "sensitive_file_mutation"),
            ("sed -Ei 's/a/b/' .env", "danger", "sensitive_file_mutation"),
            ("sed -nEi 's/a/b/' file.txt", "write", "in_place_edit"),
            ("sed 's a w g' input.txt", "safe", "read_only_stream"),
            ("sed --quiet 's/foo/bar/p' input.txt", "safe", "read_only_stream"),
            ("sed -l 's/foo/bar/p' input.txt", "safe", "read_only_stream"),
            ("sed -l 80 's/foo/bar/p' input.txt", "safe", "read_only_stream"),
            ("sed 's/[[:alpha:]/]/b/g' input.txt", "safe", "read_only_stream"),
            ("sed -f script_with_i.sed input.txt", "safe", "read_only_stream"),
            ("sort -ro .env input.txt", "danger", "sensitive_file_mutation"),
            ("sort -ro .ssh/config input.txt", "danger", "sensitive_file_mutation"),
            ("sort -o .ss\\\nh/config input.txt", "danger", "sensitive_file_mutation"),
            ("sort -uo out.txt input.txt", "write", "file_mutation"),
            ("sed -f script_extra.sed input.txt", "safe", "read_only_stream"),
            ("sed 's/a b/w c/g' input.txt", "safe", "read_only_stream"),
        ):
            r = analyze_command_risk(cmd)
            self.assertEqual(r["highestRisk"], exp_cls, f"Unexpected risk for {cmd!r}: {r}")
            self.assertEqual(r["segments"][0]["reasonCode"], exp_reason, f"Unexpected reason for {cmd!r}: {r}")

        # R7 workbench displayText MUST scrub split-flag continuations, nested quotes, and process substitutions
        for disp_cmd in (
            "cmd --pass\\\nword DEMO_TAIL",
            'echo "$(cmd --password "DEMO_TAIL")"',
            'echo "$(cmd "--password" DEMO_TAIL)"',
            "cmd --password < <(echo data) DEMO_TAIL",
            'sh -c "cmd --pass""word DEMO_TAIL"',
            'sh -c "cmd --password "DEMO_TAIL',
            'sh -c "cmd --pass"word\\ DEMO_TAIL',
            'sh -c "cmd --password prefix""DEMO_TAIL"',
            'echo "$(echo "$(echo "$(cmd --password DEMO_TAIL)")")"',
            '{"note": "password: \\"foo DEMO_TAIL\\"", "ok": true}',
        ):
            r_disp = analyze_command_risk(disp_cmd)
            self.assertNotIn("DEMO_TAIL", r_disp["segments"][0]["displayText"], f"displayText leaked for {disp_cmd!r}")

        # R10 oversized 500 KiB prefix + space-delimited sed write to .env retains danger
        r_500k = analyze_command_risk("echo " + ("x" * 500000) + " && sed 's a b w .env' input.txt")
        self.assertEqual(r_500k["highestRisk"], "danger")
        self.assertTrue(r_500k["truncated"])

        # 2. R10: >8192 & >65536 background commands (including quoted rm '-Rf', chained >log>.env, quoted >'some dir/.env'), + general O(N) full-classifier perf
        import time as _time
        from lens_data.command_risk import _scan_fallback_danger
        for payload_txt in ("1" * 16000, "curl " * 3200, "git push " * 1800, "> " * 8000):
            t0_perf = _time.perf_counter()
            self.assertIsNone(_scan_fallback_danger(payload_txt))
            self.assertLess((_time.perf_counter() - t0_perf) * 1000.0, 50.0, "Fallback danger scan must be linear O(N)")

        # Full analyze_command_risk O(N) linearity on oversized sed expressions (digits, w-bearing regex, s/ repeats)
        for adv_sed, exp_risk in (
            (f"sed -n '/{'1' * 16000}/p' input", "unknown"),
            (f"sed -n '/{'1' * 16000}w/p' input", "unknown"),
            (f"sed -n '/{'1' * 64000}/w .env' input", "danger"),
            ("sed '" + ("s/" * 8000) + "' input", "unknown"),
            ("sed '" + ("1," * 8000) + "w .env' input", "danger"),
        ):
            t0_sed = _time.perf_counter()
            r_sed = analyze_command_risk(adv_sed)
            dt_sed = (_time.perf_counter() - t0_sed) * 1000.0
            self.assertEqual(r_sed["highestRisk"], exp_risk, f"Unexpected sed risk for len={len(adv_sed)}: {r_sed}")
            self.assertLess(dt_sed, 150.0, f"Full sed risk analysis must scale linearly O(N), took {dt_sed:.1f}ms")

        with tempfile.TemporaryDirectory() as td:
            tp = pathlib.Path(td) / "transcript.jsonl"
            huge_danger_bg = "echo " + ("x" * 66000) + " && rm -Rf sample"
            huge_danger_long_bg = "echo " + ("w" * 66000) + " && rm --force --recursive sample"
            huge_quoted_rm_bg = "echo " + ("q" * 66000) + " && timeout 5 rm '-Rf' sample"
            huge_redir_bg = "echo " + ("z" * 66000) + " && echo x >log>.env"
            huge_quoted_redir_bg = "echo " + ("p" * 66000) + " && echo x >'some dir'/.env"
            huge_esc_redir_bg = "echo " + ("e" * 66000) + r" && echo x >some\ dir/.env"
            huge_git_redir_bg = "echo " + ("g" * 66000) + " && git reset --hard>log"
            huge_safe_quoted_bg = "echo " + ("s" * 66000) + " && echo 'x >.env'"
            huge_benign_bg = "echo " + ("y" * 8500)
            lines = [
                json.dumps({"step_index": 1, "type": "USER_INPUT", "timestamp": "2026-12-24T10:00:00Z", "content": "bg checks"}),
                json.dumps({"step_index": 2, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:01Z", "content": f"Command `{huge_danger_bg}` exited with code 0"}),
                json.dumps({"step_index": 3, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:02Z", "content": f"Command `{huge_benign_bg}` exited with code 0"}),
                json.dumps({"step_index": 4, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:03Z", "content": 'Command `python -c "import os" && rm -rf /tmp/x` exited with code 0'}),
                json.dumps({"step_index": 5, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:04Z", "content": 'Command "python -c "import os" && rm -rf /tmp/x" exited with code 0'}),
                json.dumps({"step_index": 6, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:05Z", "content": f"Command `{huge_redir_bg}` exited with code 0"}),
                json.dumps({"step_index": 7, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:06Z", "content": f"Command `{huge_danger_long_bg}` exited with code 0"}),
                json.dumps({"step_index": 8, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:07Z", "content": f"Command `{huge_quoted_rm_bg}` exited with code 0"}),
                json.dumps({"step_index": 9, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:08Z", "content": f"Command `{huge_quoted_redir_bg}` exited with code 0"}),
                json.dumps({"step_index": 10, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:09Z", "content": f"Command `{huge_esc_redir_bg}` exited with code 0"}),
                json.dumps({"step_index": 11, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:10Z", "content": f"Command `{huge_git_redir_bg}` exited with code 0"}),
                json.dumps({"step_index": 12, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:11Z", "content": f"Command `{huge_safe_quoted_bg}` exited with code 0"}),
                json.dumps({"step_index": 13, "type": "TOOL_CALL", "timestamp": "2026-12-24T10:00:12Z", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "echo " + ("x" * 200000) + " && sed 's a b w .env' input"}}]}),
                json.dumps({"step_index": 14, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:13Z", "content": "Command `sed -n $\\\n'\\x77 .env' input` exited with code 0"}),
                json.dumps({"step_index": 15, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:14Z", "content": "Command exited with code 0: sed -n $\\\n'\\x77 .env' input"}),
                json.dumps({"step_index": 16, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:15Z", "content": "Command `echo ok &\\\n& sed --quiet 'w .env' input` exited with code 0"}),
                json.dumps({"step_index": 17, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:16Z", "content": "Command exited with code 0: echo ok &\\\n& sed --quiet 'w .env' input"}),
                json.dumps({"step_index": 18, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:17Z", "content": "Command exited with code 0: git status\nOutput:\nrm -rf /"}),
                json.dumps({"step_index": 19, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:18Z", "content": "Command exited with code 0: echo ok &&\nsed 'w .env' input"}),
                json.dumps({"step_index": 20, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:19Z", "content": "Command exited with code 0: echo ok |\nsed 'w .env' input"}),
                json.dumps({"step_index": 21, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:20Z", "content": "Command exited with code 0: echo ok ||\n# comment don't stop\nsed 'w .env' input"}),
                json.dumps({"step_index": 22, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:21Z", "content": "Command exited with code 0: echo `echo ok\nsed 'w .env' input`"}),
                json.dumps({"step_index": 23, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:22Z", "content": 'Command exited with code 0: echo "$(echo ok\nsed \'w .env\' input)"'}),
                json.dumps({"step_index": 24, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:23Z", "content": "Command exited with code 0: git status # don't fail\nOutput:\nrm -rf /"}),
                json.dumps({"step_index": 25, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:24Z", "content": "Command exited with code 0: git status\nOutput:\nCommand `rm -rf /` exited with code 0"}),
                json.dumps({"step_index": 26, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:25Z", "content": "Command exited with code 0: echo ok &\\\n&\nsed 'w .env' input\nOutput:\nrm -rf /"}),
                json.dumps({"step_index": 27, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:26Z", "content": "Command exited with code 0: echo ok |\\\n&\nsed 'w .env' input\nOutput:\nrm -rf /"}),
                json.dumps({"step_index": 28, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:27Z", "content": "Command exited with code 0: echo ok && (echo hi\nsed 'w .env' input\n)\nOutput:\nrm -rf /"}),
                json.dumps({"step_index": 29, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:28Z", "content": "Command exited with code 0: echo ok && {\necho hi\nsed 'w .env' input\n}\nOutput:\nrm -rf /"}),
                json.dumps({"step_index": 30, "type": "SYSTEM_MESSAGE", "timestamp": "2026-12-24T10:00:29Z", "content": "Command exited with code 0: echo ok &# don't break\nOutput:\nCommand `rm -rf /` exited with code 0"}),
            ]
            tp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            parsed = parse_transcript_file(tp, actor_handle="@agent-main", is_child=False)
            osc = _build_oscilloscope(parsed, {}, {"status": "idle"}, [], [], {}, [], None, pathlib.Path(td))
            by_idx = {s["stepIndex"]: s for s in osc["steps"]}

            for step_i in (2, 6, 7, 8, 9, 10, 11, 13):
                ri = by_idx[step_i]["commandRisk"]
                self.assertTrue(ri["truncated"])
                self.assertEqual(ri["parseStatus"], "partial")
                self.assertEqual(ri["highestRisk"], "danger")

            for step_i in (14, 15, 16, 17, 19, 20, 21, 26, 27):
                ri = by_idx[step_i]["commandRisk"]
                self.assertIsNotNone(ri)
                self.assertEqual(ri["highestRisk"], "danger")
                self.assertEqual(ri["parseStatus"], "complete")

            for step_i in (22, 23, 28, 29):
                ri = by_idx[step_i]["commandRisk"]
                self.assertIsNotNone(ri)
                self.assertEqual(ri["highestRisk"], "danger")

            for step_i in (18, 24, 25, 30):
                self.assertEqual(by_idx[step_i]["commandRisk"]["highestRisk"], "safe")

            from lens_data.session_store import _extract_bg_command_from_system_msg
            many_cont = "Command exited with code 0: echo \\\n" + ("a \\\n" * 2048) + "done\nOutput:\nrm -rf /"
            t0_bg = _time.perf_counter()
            ext_bg = _extract_bg_command_from_system_msg(many_cont)
            self.assertNotIn("rm -rf", ext_bg)
            self.assertTrue(ext_bg.endswith("done"))
            self.assertLess((_time.perf_counter() - t0_bg) * 1000.0, 50.0)

            for step_i in (3, 12):
                ri = by_idx[step_i]["commandRisk"]
                self.assertTrue(ri["truncated"])
                self.assertEqual(ri["parseStatus"], "partial")
                self.assertEqual(ri["highestRisk"], "unknown")

            for step_i in (4, 5):
                ri = by_idx[step_i]["commandRisk"]
                self.assertIsNotNone(ri, f"Nested-quote background command missing commandRisk at step {step_i}")
                self.assertEqual(ri["highestRisk"], "danger")

    def test_p0_2_multiline_and_truncated_pem_redacted_across_segments_without_hiding_danger(self) -> None:
        """P0-2 regression: multiline & truncated PEM keys never leak into commandRisk or previews, and cannot hide danger."""
        from lens_data.session_store import _build_oscilloscope, _clean_step_preview, _scrub_display_prefix, parse_transcript_file

        body_lines = [f"SYNTHETIC_PEM_BODY_LINE_{i:02d}_XYZ" for i in range(1, 13)]
        pem_heredoc = (
            "cat <<'EOF' > key.pem\n"
            "-----BEGIN RSA PRIVATE KEY-----\n"
            + "\n".join(body_lines)
            + "\n-----END RSA PRIVATE KEY-----\nEOF"
        )
        pem_truncated = (
            "cat <<'EOF' > key.pem\n"
            "-----BEGIN PRIVATE KEY-----\n"
            + "\n".join(body_lines)
            + "\n"
        )
        pem_smuggled_danger = (
            "echo -----BEGIN PRIVATE KEY-----\n"
            "SYNTHETIC_PEM_BODY_LINE_01_XYZ\n"
            "rm -rf /\n"
        )

        # 1. Direct analyze_command_risk checks
        r_full = analyze_command_risk(pem_heredoc)
        r_trunc = analyze_command_risk(pem_truncated, truncated=True)
        r_smug = analyze_command_risk(pem_smuggled_danger)
        for res_pem in (r_full, r_trunc, r_smug):
            dumped = json.dumps(res_pem)
            for bl in body_lines:
                self.assertNotIn(bl, dumped, f"Leaked PEM body line {bl!r} in {dumped}")
            self.assertIn("<REDACTED_PRIVATE_KEY>", dumped)
        self.assertEqual(r_smug["highestRisk"], "danger")
        self.assertGreaterEqual(r_smug["dangerCount"], 1)
        self.assertTrue(any(seg["classification"] == "danger" for seg in r_smug["segments"]))

        # 2. Bounded preview/prefix helpers fail closed when truncation removes -----END
        long_pem_cmd = (
            "cat <<'EOF' > key.pem\n-----BEGIN PRIVATE KEY-----\n"
            + ("SYNTHETIC_PEM_CHUNK_ABC " * 150)
            + "\n-----END PRIVATE KEY-----\nEOF"
        )
        pref = _scrub_display_prefix(long_pem_cmd, max_len=160)
        prev = _clean_step_preview(long_pem_cmd, max_len=180)
        self.assertNotIn("SYNTHETIC_PEM_CHUNK_ABC", pref)
        self.assertNotIn("SYNTHETIC_PEM_CHUNK_ABC", prev)

        # 3. End-to-end transcript -> _build_oscilloscope() check
        with tempfile.TemporaryDirectory() as td:
            tp = pathlib.Path(td) / "pem_transcript.jsonl"
            lines = [
                json.dumps({"step_index": 1, "type": "USER_INPUT", "timestamp": "2026-12-24T10:00:00Z", "content": "pem test"}),
                json.dumps({"step_index": 2, "type": "TOOL_CALL", "timestamp": "2026-12-24T10:00:01Z", "tool_calls": [{"name": "run_command", "args": {"CommandLine": pem_heredoc}}]}),
                json.dumps({"step_index": 3, "type": "TOOL_CALL", "timestamp": "2026-12-24T10:00:02Z", "tool_calls": [{"name": "run_command", "args": {"CommandLine": pem_truncated}}]}),
                json.dumps({"step_index": 4, "type": "TOOL_CALL", "timestamp": "2026-12-24T10:00:03Z", "tool_calls": [{"name": "run_command", "args": {"CommandLine": pem_smuggled_danger}}]}),
            ]
            tp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            parsed = parse_transcript_file(tp, actor_handle="@agent-main", is_child=False)
            osc = _build_oscilloscope(parsed, {}, {"status": "idle"}, [], [], {}, [], None, pathlib.Path(td))
            osc_dump = json.dumps(osc)
            for bl in body_lines:
                self.assertNotIn(bl, osc_dump, f"Oscilloscope leaked PEM body line {bl!r}")
            by_idx = {s["stepIndex"]: s for s in osc["steps"]}
            self.assertEqual(by_idx[4]["commandRisk"]["highestRisk"], "danger")


if __name__ == "__main__":
    unittest.main()
