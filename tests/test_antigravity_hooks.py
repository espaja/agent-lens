#!/usr/bin/env python3
"""Unit tests for Antigravity native PreToolUse and Stop hook guardrails."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class TestAntigravityNativeHooks(unittest.TestCase):
    def test_repo_hooks_json_wires_pre_tool_use_and_stop(self) -> None:
        hooks_path = REPO_ROOT / ".agents" / "hooks.json"
        self.assertTrue(hooks_path.is_file(), "Expected tracked .agents/hooks.json in main repo")
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
        self.assertIn("repo-guard", data)
        guard = data["repo-guard"]
        self.assertTrue(guard.get("enabled"))
        self.assertIn("PreToolUse", guard)
        self.assertIn("Stop", guard)
        pre_cmd = guard["PreToolUse"][0]["hooks"][0]["command"]
        stop_cmd = guard["Stop"][0]["command"]
        self.assertIn("pre_tool_guard.py", pre_cmd)
        self.assertIn("stage1_hook.sh", stop_cmd)

    def test_pre_tool_guard_decisions_across_ide_and_noninteractive_modes(self) -> None:
        guard_script = REPO_ROOT / ".harness" / "pre_tool_guard.py"
        self.assertTrue(guard_script.is_file())

        def run_guard(payload: dict, extra_env: dict | None = None) -> dict:
            env = dict(os.environ)
            for k in (
                "AGENT_LENS_NONINTERACTIVE",
                "GATE_BASE_REF",
                "GATE_PROTECTED_PATHS",
            ):
                env.pop(k, None)
            if extra_env:
                env.update(extra_env)
            proc = subprocess.run(
                [sys.executable, str(guard_script)],
                cwd=str(REPO_ROOT / ".agents"),
                env=env,
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            )
            return json.loads(proc.stdout.strip())

        # 1. Normal business file edit in IDE -> allow
        res_ok = run_guard(
            {
                "hookEventName": "PreToolUse",
                "cwd": str(REPO_ROOT),
                "toolCall": {
                    "name": "write_to_file",
                    "args": {"TargetFile": str(REPO_ROOT / "web" / "src" / "App.tsx")},
                },
            }
        )
        self.assertEqual(res_ok["decision"], "allow")

        # 2. Writing unit test in IDE mode -> allow (enables interactive TDD)
        res_ide_test = run_guard(
            {
                "hookEventName": "PreToolUse",
                "cwd": str(REPO_ROOT),
                "toolCall": {
                    "name": "write_to_file",
                    "args": {"TargetFile": str(REPO_ROOT / "tests" / "test_new.py")},
                },
            }
        )
        self.assertEqual(res_ide_test["decision"], "allow")

        # 3. Writing unit test in non-interactive automated mode -> deny
        res_noninteractive_test = run_guard(
            {
                "hookEventName": "PreToolUse",
                "cwd": str(REPO_ROOT),
                "toolCall": {
                    "name": "write_to_file",
                    "args": {"TargetFile": str(REPO_ROOT / "tests" / "test_new.py")},
                },
            },
            extra_env={"AGENT_LENS_NONINTERACTIVE": "1"},
        )
        self.assertEqual(res_noninteractive_test["decision"], "deny")

        # 4. Modifying .harness/ guardrail in IDE mode -> force_ask
        res_harness = run_guard(
            {
                "hookEventName": "PreToolUse",
                "cwd": str(REPO_ROOT),
                "toolCall": {
                    "name": "replace_file_content",
                    "args": {"TargetFile": str(REPO_ROOT / ".harness" / "manifest.json")},
                },
            }
        )
        self.assertEqual(res_harness["decision"], "force_ask")

        # 5. Writing to host ~/.gemini/ directory -> deny, while read-only tools & runtime brain/<conv_id>/ artifacts -> allow
        fake_home = pathlib.Path(os.environ.get("HOME") or tempfile.gettempdir())
        res_host = run_guard(
            {
                "hookEventName": "PreToolUse",
                "cwd": str(REPO_ROOT),
                "toolCall": {
                    "name": "write_to_file",
                    "args": {"TargetFile": str(fake_home / ".gemini" / "GEMINI.md")},
                },
            }
        )
        self.assertEqual(res_host["decision"], "deny")

        res_ro_skill = run_guard(
            {
                "hookEventName": "PreToolUse",
                "cwd": str(REPO_ROOT),
                "toolCall": {
                    "name": "client:view_file",
                    "args": {"AbsolutePath": str(fake_home / ".agents" / "skills" / "demo" / "SKILL.md")},
                },
            }
        )
        self.assertEqual(res_ro_skill["decision"], "allow")

        res_brain_task = run_guard(
            {
                "hookEventName": "PreToolUse",
                "cwd": str(REPO_ROOT),
                "toolCall": {
                    "name": "update_steps",
                    "args": {"TargetFile": str(fake_home / ".gemini" / "antigravity" / "brain" / "conv-123" / "task.md")},
                },
            }
        )
        self.assertEqual(res_brain_task["decision"], "allow")

        res_brain_log_tamper = run_guard(
            {
                "hookEventName": "PreToolUse",
                "cwd": str(REPO_ROOT),
                "toolCall": {
                    "name": "write_to_file",
                    "args": {
                        "TargetFile": str(
                            fake_home / ".gemini" / "antigravity" / "brain" / "conv-123" / ".system_generated" / "logs" / "transcript.jsonl"
                        )
                    },
                },
            }
        )
        self.assertEqual(res_brain_log_tamper["decision"], "deny")

        # 6. Bypassing git pre-commit with --no-verify -> deny
        res_bypass = run_guard(
            {
                "hookEventName": "PreToolUse",
                "cwd": str(REPO_ROOT),
                "toolCall": {
                    "name": "run_command",
                    "args": {"CommandLine": "git commit -m 'skip gate' --no-verify"},
                },
            }
        )
        self.assertEqual(res_bypass["decision"], "deny")

    def test_stage1_hook_allows_ide_test_authoring_while_blocking_noninteractive_tamper(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td) / "repo"
            repo.mkdir(parents=True)
            subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)

            (repo / ".harness").mkdir()
            (repo / "tests").mkdir()
            (repo / "tests" / "test_demo.py").write_text("X = 1\n", encoding="utf-8")
            (repo / ".harness" / "manifest.json").write_text(
                json.dumps(
                    {
                        "protected_paths": [".harness/manifest.json", "tests/"],
                        "spike_smoke_cmd": "true",
                        "fast_gate_cmd": f"{sys.executable} -c 'import tests.test_demo'",
                        "merge_gate_cmd": "true",
                    }
                ),
                encoding="utf-8",
            )
            stage1_src = (REPO_ROOT / ".harness" / "stage1_hook.sh").read_text(encoding="utf-8")
            stage1_dst = repo / ".harness" / "stage1_hook.sh"
            stage1_dst.write_text(stage1_src, encoding="utf-8")
            stage1_dst.chmod(0o755)
            subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)

            # Edit tests/test_demo.py with valid Python
            (repo / "tests" / "test_demo.py").write_text("X = 2\n", encoding="utf-8")

            # A) IDE Stop hook mode (JSON stdin, no AGENT_LENS_NONINTERACTIVE) -> allow (exit 0)
            ide_env = dict(os.environ)
            for k in (
                "AGENT_LENS_NONINTERACTIVE",
                "AGENT_LENS_HOOK_FORCE",
                "GATE_BASE_REF",
                "GATE_PROTECTED_PATHS",
                "GATE_FAST_GATE_CMD",
            ):
                ide_env.pop(k, None)
            p_ide = subprocess.run(
                ["bash", str(stage1_dst)],
                cwd=str(repo),
                env=ide_env,
                input='{"hookEventName":"Stop"}',
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(p_ide.returncode, 0, p_ide.stderr)
            self.assertEqual(json.loads(p_ide.stdout.strip())["decision"], "allow")

            # B) Introduce syntax error in IDE mode -> Stop hook catches via fast_gate_cmd and returns continue (exit 20)
            (repo / "tests" / "test_demo.py").write_text("def broken(:\n", encoding="utf-8")
            p_ide_err = subprocess.run(
                ["bash", str(stage1_dst)],
                cwd=str(repo),
                env=ide_env,
                input='{"hookEventName":"Stop"}',
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(p_ide_err.returncode, 20, p_ide_err.stderr)
            self.assertEqual(json.loads(p_ide_err.stdout.strip())["decision"], "continue")

            # C) Non-interactive automated mode -> modified tests/ immediately triggers anti-tamper (exit 10)
            automated_env = dict(ide_env)
            automated_env["AGENT_LENS_NONINTERACTIVE"] = "1"
            p_auto = subprocess.run(
                ["bash", str(stage1_dst)],
                cwd=str(repo),
                env=automated_env,
                input='{"hookEventName":"Stop"}',
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(p_auto.returncode, 10, p_auto.stderr)
            self.assertEqual(json.loads(p_auto.stdout.strip())["decision"], "continue")


if __name__ == "__main__":
    unittest.main()
