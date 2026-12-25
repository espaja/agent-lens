#!/usr/bin/env python3
"""Unit tests for Antigravity native hooks, bounty_runner.sh CLI tiering, and dual-mode recovery."""

from __future__ import annotations

import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.bounty.engine import (  # noqa: E402
    create_and_run_bounty,
    inspect_bounty,
    merge_bounty,
    open_bounty_in_antigravity,
    verify_bounty,
)
from lens_data.bounty.ledger import BountyLedger  # noqa: E402
from lens_data.bounty.models import BountyError, compute_repo_hash, is_valid_status_transition  # noqa: E402
from lens_data.server import dispatch_request  # noqa: E402
from lens_data.session_store import SessionStore  # noqa: E402


def _init_dual_mode_repo(repo: pathlib.Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)

    (repo / "app.py").write_text("def compute(x: int) -> int:\n    return x - 1\n", encoding="utf-8")
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "test_app.py").write_text(
        "import unittest\n"
        "from app import compute\n\n"
        "class TestApp(unittest.TestCase):\n"
        "    def test_compute(self):\n"
        "        self.assertEqual(compute(2), 3)\n\n"
        "if __name__ == '__main__':\n"
        "    unittest.main()\n",
        encoding="utf-8",
    )
    (repo / ".harness").mkdir(parents=True, exist_ok=True)
    (repo / ".harness" / "manifest.json").write_text(
        json.dumps(
            {
                "protected_paths": [".harness/", "tests/test_app.py"],
                "spike_smoke_cmd": f"{sys.executable} -c 'print(1)'",
                "fast_gate_cmd": f"{sys.executable} -m unittest tests/test_app.py",
                "merge_gate_cmd": f"{sys.executable} -m unittest tests/test_app.py",
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (repo / ".harness" / "stage1_hook.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (repo / ".harness" / "stage1_hook.sh").chmod(0o755)
    (repo / "web").mkdir(parents=True, exist_ok=True)
    (repo / "web" / "README.md").write_text("web\n", encoding="utf-8")

    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial commit"], cwd=str(repo), check=True)

    nm_pkg = repo / "web" / "node_modules" / "demo-pkg"
    nm_pkg.mkdir(parents=True, exist_ok=True)
    (nm_pkg / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")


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

    def test_pre_tool_guard_decisions_across_ide_and_bounty_modes(self) -> None:
        guard_script = REPO_ROOT / ".harness" / "pre_tool_guard.py"
        self.assertTrue(guard_script.is_file())

        def run_guard(payload: dict, extra_env: dict | None = None) -> dict:
            env = dict(os.environ)
            for k in (
                "BOUNTY_FILE",
                "BOUNTY_ID",
                "BOUNTY_MODE",
                "BOUNTY_STRIKE",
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

        # 3. Writing unit test in Bounty deliver mode -> deny
        res_bounty_test = run_guard(
            {
                "hookEventName": "PreToolUse",
                "cwd": str(REPO_ROOT),
                "toolCall": {
                    "name": "write_to_file",
                    "args": {"TargetFile": str(REPO_ROOT / "tests" / "test_new.py")},
                },
            },
            extra_env={"BOUNTY_FILE": ".bounties/dlv-1.bounty.md", "BOUNTY_MODE": "deliver"},
        )
        self.assertEqual(res_bounty_test["decision"], "deny")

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

    def test_stage1_hook_allows_ide_test_authoring_while_blocking_bounty_tamper(self) -> None:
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

            # A) IDE Stop hook mode (JSON stdin, no BOUNTY_FILE / AGENT_LENS_NONINTERACTIVE) -> allow (exit 0)
            ide_env = dict(os.environ)
            for k in (
                "BOUNTY_FILE",
                "BOUNTY_ID",
                "BOUNTY_MODE",
                "BOUNTY_STRIKE",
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

            # C) Bounty / non-interactive mode -> modified tests/ immediately triggers anti-tamper (exit 10)
            bounty_env = dict(ide_env)
            bounty_env["AGENT_LENS_NONINTERACTIVE"] = "1"
            p_bounty = subprocess.run(
                ["bash", str(stage1_dst)],
                cwd=str(repo),
                env=bounty_env,
                input='{"hookEventName":"Stop"}',
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(p_bounty.returncode, 10, p_bounty.stderr)
            self.assertEqual(json.loads(p_bounty.stdout.strip())["decision"], "continue")

    def test_bounty_runner_agy_priority_and_strike_resume_tiering(self) -> None:
        runner_sh = REPO_ROOT / "scripts" / "bounty_runner.sh"
        self.assertTrue(runner_sh.is_file())

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_bin = root / "bin"
            fake_bin.mkdir(parents=True)

            for cli_name in ("agy", "claude", "codex", "gemini"):
                stub = fake_bin / cli_name
                stub.write_text(
                    f"#!{sys.executable}\n"
                    "import json, sys\n"
                    f"print(json.dumps({{'cli': {cli_name!r}, 'argv': sys.argv[1:]}}))\n",
                    encoding="utf-8",
                )
                stub.chmod(0o755)

            bounty_file = root / "dlv-cache-1.bounty.md"
            bounty_file.write_text(
                "---\nid: dlv-cache-1\nmode: deliver\nmax_strikes: 3\n---\n\n"
                "## Objective\nImplement scan_configured_hooks() cleanly.\n",
                encoding="utf-8",
            )
            diag_file = root / "gate_diagnostics.txt"
            diag_file.write_text("AssertionError: expected 2 hooks, got 0\n", encoding="utf-8")

            def invoke_runner(extra_env: dict[str, str]) -> dict:
                env = {
                    "PATH": f"{fake_bin}:/usr/bin:/bin",
                    "BOUNTY_FILE": str(bounty_file),
                    "GATE_DIAGNOSTICS_FILE": str(diag_file),
                }
                env.update(extra_env)
                proc = subprocess.run(
                    ["/bin/bash", str(runner_sh)],
                    cwd=str(root),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                return json.loads(proc.stdout.strip())

            # 1. Strike 0 auto-detects `agy` first and runs fresh session (no --continue)
            s0 = invoke_runner({"BOUNTY_STRIKE": "0"})
            self.assertEqual(s0["cli"], "agy")
            self.assertNotIn("--continue", s0["argv"])
            self.assertIn("-p", s0["argv"])
            self.assertIn("--dangerously-skip-permissions", s0["argv"])
            s0_prompt = s0["argv"][s0["argv"].index("-p") + 1]
            self.assertIn("## Objective", s0_prompt)
            self.assertNotIn("Previous gate check failed", s0_prompt)

            # 2. Strike 1 uses `--continue` with concise delta prompt to hit Turn 1 KV cache
            s1 = invoke_runner({"BOUNTY_STRIKE": "1"})
            self.assertEqual(s1["cli"], "agy")
            self.assertIn("--continue", s1["argv"])
            s1_prompt = s1["argv"][s1["argv"].index("-p") + 1]
            self.assertIn("Previous gate check failed on strike 1", s1_prompt)
            self.assertIn("AssertionError: expected 2 hooks", s1_prompt)
            self.assertNotIn("## Objective\nImplement scan_configured_hooks()", s1_prompt)

            # 3. Strike 2 resets to a fresh session (no --continue) with full spec + diagnostics
            s2 = invoke_runner({"BOUNTY_STRIKE": "2"})
            self.assertEqual(s2["cli"], "agy")
            self.assertNotIn("--continue", s2["argv"])
            s2_prompt = s2["argv"][s2["argv"].index("-p") + 1]
            self.assertIn("## Objective", s2_prompt)
            self.assertIn("Previous gate check failed on strike 2", s2_prompt)

            # 4. Empty AGENT_LENS_AGY_FLAGS="" works cleanly under Bash 3.2 set -u, and AGENT_LENS_NO_RESUME=1 skips --continue
            s1_custom = invoke_runner(
                {"BOUNTY_STRIKE": "1", "AGENT_LENS_AGY_FLAGS": "", "AGENT_LENS_NO_RESUME": "1"}
            )
            self.assertEqual(s1_custom["cli"], "agy")
            self.assertNotIn("--continue", s1_custom["argv"])
            self.assertNotIn("--dangerously-skip-permissions", s1_custom["argv"])

            # 5. Strike 1 resume flags across claude, codex, and gemini CLIs
            s1_claude = invoke_runner({"BOUNTY_STRIKE": "1", "AGENT_LENS_CLI": "claude"})
            self.assertEqual(s1_claude["cli"], "claude")
            self.assertIn("-c", s1_claude["argv"])

            s1_codex = invoke_runner({"BOUNTY_STRIKE": "1", "AGENT_LENS_CLI": "codex"})
            self.assertEqual(s1_codex["cli"], "codex")
            self.assertEqual(s1_codex["argv"][:3], ["exec", "resume", "--last"])

            s1_gemini = invoke_runner({"BOUNTY_STRIKE": "1", "AGENT_LENS_CLI": "gemini"})
            self.assertEqual(s1_gemini["cli"], "gemini")
            self.assertEqual(s1_gemini["argv"][:2], ["--resume", "latest"])

    def test_dual_mode_open_in_antigravity_and_verify_gate_recovery(self) -> None:
        # FSM invariant: direct jump GATE_BLOCKED -> READY_TO_MERGE remains forbidden; must pass via RUNNING
        self.assertFalse(is_valid_status_transition("GATE_BLOCKED", "READY_TO_MERGE"))
        self.assertTrue(is_valid_status_transition("GATE_BLOCKED", "RUNNING"))
        self.assertTrue(is_valid_status_transition("READY_TO_MERGE", "RUNNING"))
        self.assertTrue(is_valid_status_transition("AWAITING_TRIAGE", "RUNNING"))

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            lens_home = root / "lens_home"
            fake_home = root / "fake_home"
            fake_home.mkdir(parents=True, exist_ok=True)
            _init_dual_mode_repo(repo)
            store = SessionStore(
                home_dir=fake_home,
                code_root=fake_home / "code",
                global_agents_dir=fake_home / ".agents",
                gemini_dir=fake_home / ".gemini",
            )
            repo_hash = compute_repo_hash(repo)

            # 1. Headless run fails after 1 strike -> lands in GATE_BLOCKED with isolated worktree preserved
            broken_runner = root / "broken_runner.py"
            broken_runner.write_text(
                "import pathlib\n"
                "pathlib.Path('app.py').write_text('def compute(x: int) -> int:\\n    return x + 99\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            created = create_and_run_bounty(
                repo,
                mode="deliver",
                objective="Recover blocked bounty via interactive Antigravity edit and Verify Gate",
                bounty_id="dlv-dual-1",
                max_strikes=1,
                run_sync=True,
                agent_lens_home=lens_home,
                runner_cmd=f"{sys.executable} {broken_runner}",
            )
            self.assertFalse(created["ok"])
            self.assertEqual(created["bounty"]["status"], "GATE_BLOCKED")

            wt_path = lens_home / "worktrees" / repo_hash / "dlv-dual-1"
            self.assertTrue(wt_path.is_dir())

            # 2. Direct open_bounty_in_antigravity with opener_fn verifies path, hooks, symlink, and read-only lock
            opened_calls: list[tuple[pathlib.Path, str]] = []
            open_direct = open_bounty_in_antigravity(
                repo,
                "dlv-dual-1",
                app_name="Antigravity",
                agent_lens_home=lens_home,
                opener_fn=lambda p, app: opened_calls.append((p, app)),
            )
            self.assertTrue(open_direct["ok"])
            self.assertEqual(len(opened_calls), 1)
            self.assertEqual(opened_calls[0][0].resolve(), wt_path.resolve())
            self.assertEqual(opened_calls[0][1], "Antigravity")
            self.assertTrue((wt_path / ".agents" / "hooks.json").is_file())
            self.assertTrue((wt_path / "web" / "node_modules").is_symlink())
            self.assertFalse(os.access(wt_path / "tests" / "test_app.py", os.W_OK))

            # 3. HTTP /api/bounties/<id>/verify while still broken -> HTTP 200, ok=False, passed=False, stays GATE_BLOCKED
            st_v1, _h, body_v1 = dispatch_request(
                "POST",
                "/api/bounties/dlv-dual-1/verify",
                store=store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                body=b"{}",
                repo_path=repo,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_v1, 200, body_v1.decode("utf-8"))
            v1_data = json.loads(body_v1.decode("utf-8"))
            self.assertFalse(v1_data["ok"])
            self.assertFalse(v1_data["passed"])
            self.assertEqual(v1_data["bounty"]["status"], "GATE_BLOCKED")

            # 4. Interactive edit in worktree fixes app.py -> HTTP /verify transitions -> READY_TO_MERGE -> Merge
            (wt_path / "app.py").write_text("def compute(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
            st_v2, _h, body_v2 = dispatch_request(
                "POST",
                "/api/bounties/dlv-dual-1/verify",
                store=store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                body=b"{}",
                repo_path=repo,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_v2, 200, body_v2.decode("utf-8"))
            v2_data = json.loads(body_v2.decode("utf-8"))
            self.assertTrue(v2_data["ok"], v2_data)
            self.assertTrue(v2_data["passed"])
            self.assertEqual(v2_data["bounty"]["status"], "READY_TO_MERGE")
            self.assertTrue((wt_path / "web" / "node_modules").is_symlink())
            self.assertFalse(os.access(wt_path / "tests" / "test_app.py", os.W_OK))

            insp = inspect_bounty(repo, "dlv-dual-1", agent_lens_home=lens_home)
            self.assertTrue(insp["lastGateReport"]["passed"])
            self.assertIn("[manual_verify]", insp["transcript"])

            merged = merge_bounty(repo, "dlv-dual-1", agent_lens_home=lens_home)
            self.assertTrue(merged["ok"])
            self.assertEqual(merged["bounty"]["status"], "MERGED")
            self.assertIn("return x + 1", (repo / "app.py").read_text(encoding="utf-8"))

            # 5. Closed MERGED bounty rejects /open and /verify with 409, and spoofed worktree outside sandbox fails
            st_closed_open, _h, _b = dispatch_request(
                "POST",
                "/api/bounties/dlv-dual-1/open",
                store=store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                body=b"{}",
                repo_path=repo,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_closed_open, 409)

            st_closed_verify, _h, _b = dispatch_request(
                "POST",
                "/api/bounties/dlv-dual-1/verify",
                store=store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                body=b"{}",
                repo_path=repo,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_closed_verify, 409)

            ledger = BountyLedger(lens_home)
            outside_dir = root / "outside_wt"
            outside_dir.mkdir(parents=True, exist_ok=True)
            ledger.create_bounty(
                repo_hash=repo_hash,
                repo_path=str(repo),
                bounty_id="dlv-spoof-wt",
                bounty_file=str(repo / ".bounties" / "dlv-spoof-wt.bounty.md"),
                title="Spoofed path test",
                mode="deliver",
                status="GATE_BLOCKED",
                max_strikes=1,
                objective="Must reject worktree outside sandbox root",
                hard_invariants=(),
                worktree_path=str(outside_dir),
            )
            with self.assertRaises(BountyError) as spoof_open_err:
                open_bounty_in_antigravity(
                    repo,
                    "dlv-spoof-wt",
                    agent_lens_home=lens_home,
                    opener_fn=lambda p, app: opened_calls.append((p, app)),
                )
            self.assertEqual(spoof_open_err.exception.code, "worktree_missing")
            with self.assertRaises(BountyError) as spoof_verify_err:
                verify_bounty(repo, "dlv-spoof-wt", agent_lens_home=lens_home)
            self.assertEqual(spoof_verify_err.exception.code, "worktree_missing")

    def test_handoff_markdown_session_discovery_and_open_response(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            lens_home = root / "lens_home"
            fake_home = root / "fake_home"
            fake_gemini = fake_home / ".gemini"
            cli_dir = fake_gemini / "antigravity-cli"
            cli_dir.mkdir(parents=True, exist_ok=True)
            _init_dual_mode_repo(repo)
            store = SessionStore(
                home_dir=fake_home,
                code_root=fake_home / "code",
                global_agents_dir=fake_home / ".agents",
                gemini_dir=fake_gemini,
            )
            repo_hash = compute_repo_hash(repo)
            expected_wt = lens_home / "worktrees" / repo_hash / "dlv-handoff-1"

            # Seed a read-only Antigravity CLI conversation_summaries.db matching the worktree path
            db_path = cli_dir / "conversation_summaries.db"
            con = sqlite3.connect(str(db_path))
            try:
                con.execute(
                    """
                    CREATE TABLE conversation_summaries (
                        conversation_id TEXT PRIMARY KEY,
                        workspace_uris TEXT,
                        last_modified_time TEXT,
                        parent_conversation_id TEXT
                    )
                    """
                )
                con.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?)",
                    (
                        "conv-cli-98765",
                        json.dumps([f"file://{expected_wt}"]),
                        "2026-12-04T09:00:00Z",
                        "",
                    ),
                )
                con.commit()
            finally:
                con.close()

            broken_runner = root / "broken_runner.py"
            broken_runner.write_text(
                "import pathlib\n"
                "pathlib.Path('app.py').write_text('def compute(x: int) -> int:\\n    return x - 42\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )

            prev_gemini = os.environ.get("AGENT_LENS_GEMINI_DIR")
            os.environ["AGENT_LENS_GEMINI_DIR"] = str(fake_gemini)
            try:
                res = create_and_run_bounty(
                    repo,
                    bounty_id="dlv-handoff-1",
                    mode="deliver",
                    objective="Verify HANDOFF.md and CLI resume bridge on GATE_BLOCKED",
                    hard_invariants=("Do not touch tests/test_app.py",),
                    max_strikes=1,
                    run_sync=True,
                    agent_lens_home=lens_home,
                    runner_cmd=f"{sys.executable} {broken_runner}",
                )
                self.assertFalse(res["ok"])
                self.assertEqual(res["bounty"]["status"], "GATE_BLOCKED")

                handoff_md = expected_wt / ".gate_artifacts" / "HANDOFF.md"
                self.assertTrue(handoff_md.is_file(), "HANDOFF.md must be auto-generated on GATE_BLOCKED")
                md_text = handoff_md.read_text(encoding="utf-8")
                self.assertIn("dlv-handoff-1", md_text)
                self.assertIn("Verify HANDOFF.md and CLI resume bridge", md_text)
                self.assertIn("Do not touch tests/test_app.py", md_text)
                self.assertIn("agy --resume conv-cli-98765", md_text)

                insp = inspect_bounty(repo, "dlv-handoff-1", agent_lens_home=lens_home)
                handoff = insp["handoff"]
                self.assertTrue(handoff["available"])
                self.assertEqual(handoff["handoffPath"], str(handoff_md.resolve()))
                self.assertEqual(handoff["sessionId"], "conv-cli-98765")
                self.assertIn("agy --resume conv-cli-98765", handoff["cliResumeCommand"])
                self.assertIn(".gate_artifacts/HANDOFF.md", handoff["handoffPrompt"])

                # Verify open_bounty_in_antigravity returns handoff fields directly
                opened = open_bounty_in_antigravity(
                    repo,
                    "dlv-handoff-1",
                    agent_lens_home=lens_home,
                    opener_fn=lambda _p, _app: None,
                )
                self.assertTrue(opened["ok"])
                self.assertEqual(opened["handoffPath"], str(handoff_md.resolve()))
                self.assertEqual(opened["sessionId"], "conv-cli-98765")
                self.assertIn("agy --resume conv-cli-98765", opened["cliResumeCommand"])
                self.assertIn(".gate_artifacts/HANDOFF.md", opened["handoffPrompt"])

                # Verify HTTP POST /api/bounties/<id>/open returns handoff fields
                prev_ed = os.environ.get("AGENT_LENS_EDITOR_CMD")
                os.environ["AGENT_LENS_EDITOR_CMD"] = "true"
                try:
                    st_open, _h, body_open = dispatch_request(
                        "POST",
                        "/api/bounties/dlv-handoff-1/open",
                        store=store,
                        host="127.0.0.1:4318",
                        origin="http://127.0.0.1:4318",
                        body=b"{}",
                        repo_path=repo,
                        agent_lens_home=lens_home,
                    )
                    self.assertEqual(st_open, 200, body_open.decode("utf-8"))
                    open_json = json.loads(body_open.decode("utf-8"))
                    self.assertEqual(open_json["handoffPath"], str(handoff_md.resolve()))
                    self.assertEqual(open_json["sessionId"], "conv-cli-98765")
                    self.assertIn("agy --resume conv-cli-98765", open_json["cliResumeCommand"])
                    self.assertIn(".gate_artifacts/HANDOFF.md", open_json["handoffPrompt"])
                finally:
                    if prev_ed is None:
                        os.environ.pop("AGENT_LENS_EDITOR_CMD", None)
                    else:
                        os.environ["AGENT_LENS_EDITOR_CMD"] = prev_ed
            finally:
                if prev_gemini is None:
                    os.environ.pop("AGENT_LENS_GEMINI_DIR", None)
                else:
                    os.environ["AGENT_LENS_GEMINI_DIR"] = prev_gemini


if __name__ == "__main__":
    unittest.main()
