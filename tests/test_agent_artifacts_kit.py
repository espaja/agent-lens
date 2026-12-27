"""Deterministic unit and end-to-end tests for the Unified Multi-Agent Artifacts Toolkit."""

from __future__ import annotations

import ast
import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest

from tools.agent_artifacts import cli as kit_cli
from tools.agent_artifacts import gate as kit_gate
from tools.agent_artifacts import host_doctor as kit_doctor
from tools.agent_artifacts import schema as kit_schema
from tools.agent_artifacts import workspace as kit_ws

REPO_ROOT = Path(__file__).resolve().parent.parent
WRAPPER_SCRIPT = REPO_ROOT / "scripts" / "agent-artifacts"


def _init_git_repo(repo_dir: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.email", "alice@example.com"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Alice Example"], cwd=str(repo_dir), check=True)
    (repo_dir / "README.md").write_text("# Sample Repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial commit"], cwd=str(repo_dir), check=True)


class TestStandaloneGateAndSchema(unittest.TestCase):
    def test_gate_py_has_zero_internal_package_imports(self) -> None:
        gate_src = (REPO_ROOT / "tools" / "agent_artifacts" / "gate.py").read_text(encoding="utf-8")
        tree = ast.parse(gate_src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(
                        alias.name.startswith(("tools", "lens_data")),
                        f"gate.py must not import {alias.name}",
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                self.assertEqual(node.level, 0, "gate.py must not use relative imports")
                self.assertFalse(
                    mod.startswith(("tools", "lens_data")),
                    f"gate.py must not import from {mod}",
                )

    def test_schema_and_gate_parity(self) -> None:
        self.assertEqual(kit_schema.CANONICAL_EVIDENCE_HASH_KEYS, kit_gate.CANONICAL_EVIDENCE_HASH_KEYS)
        self.assertEqual(len(kit_schema.CANONICAL_EVIDENCE_HASH_KEYS), 15)

        sample_record = {
            "schemaVersion": 1,
            "runId": "run-20261226T000000Z-abcd1234",
            "taskId": "sample-task",
            "ts": "2026-12-26T00:00:00.000000Z",
            "producer": "agent-artifacts/verify",
            "command": ["python3", "-c", "print('ok')"],
            "cwd": ".",
            "branch": "main",
            "headSha": "a" * 40,
            "dirtyFilesCount": 0,
            "exitCode": 0,
            "passed": True,
            "durationMs": 12,
            "stdoutTail": "ok\n",
            "stderrTail": "",
        }
        h_schema = kit_schema.compute_evidence_sha256(sample_record)
        h_gate = kit_gate.compute_evidence_sha256(sample_record)
        self.assertEqual(h_schema, h_gate)
        self.assertEqual(len(h_schema), 64)

        sample_record["outputSha256"] = h_schema
        self.assertTrue(kit_schema.verify_evidence_record(sample_record)[0])
        self.assertTrue(kit_gate.verify_evidence_record(sample_record)[0])

        # Tamper detection: changing any canonical field invalidates hash
        tampered = dict(sample_record)
        tampered["stdoutTail"] = "tampered\n"
        self.assertFalse(kit_schema.verify_evidence_record(tampered)[0])
        self.assertFalse(kit_gate.verify_evidence_record(tampered)[0])

        # Untrusted producer rejected even if hash matches
        forged = dict(sample_record)
        forged["producer"] = "agent-self-claim"
        forged["outputSha256"] = kit_schema.compute_evidence_sha256(forged)
        self.assertFalse(kit_schema.verify_evidence_record(forged)[0])
        self.assertFalse(kit_gate.verify_evidence_record(forged)[0])

    def test_linear_secret_redaction_and_parity(self) -> None:
        gh_tok = "ghp_" + "aB3dE5fG7hI9jK1lM3nO5pQ7"
        sk_tok = "sk-" + "1234567890abcdefghijkl"
        aws_key = "AKIA" + "0123456789ABCDEF"
        jwt_tok = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        pem_key = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA\n-----END RSA PRIVATE KEY-----"
        unterminated_pem = "-----BEGIN PRIVATE KEY-----\nMIIEpAIBAAKCAQEAtruncated"
        vectors = [
            f"token={gh_tok}",
            f"Authorization: Bearer {sk_tok}",
            f"Cookie: session_id=supersecretcookie123; theme=dark",
            f"https://alice:s3cr3tpass@example.com/repo.git",
            f"export AWS_ACCESS_KEY_ID={aws_key}",
            f"jwt={jwt_tok}",
            f"key={pem_key}",
            f"raw={unterminated_pem}",
            f'api_key="my_super_secret_value_42"',
            "normal clean summary with zero credentials",
        ]
        for vec in vectors:
            r_schema = kit_schema.redact_secrets(vec)
            r_gate = kit_gate.redact_secrets(vec)
            self.assertEqual(r_schema, r_gate)
            if "normal clean" in vec:
                self.assertEqual(r_schema, vec)
                self.assertFalse(kit_schema.contains_secret(vec))
            else:
                self.assertNotEqual(r_schema, vec)
                self.assertTrue(kit_schema.contains_secret(vec))
                self.assertIn("<REDACTED_", r_schema)

        # Verify strict O(N) runtime on 100 KB adversarial inputs (well under 1s)
        adversarial = [
            "a" * 100_000,
            "sk-" * 20_000,
            "-----BEGIN PRIVATE KEY-----" + "A" * 50_000,
            "https://" + "x" * 50_000,
            "password=" + "z" * 50_000,
        ]
        t0 = time.monotonic()
        for blob in adversarial:
            _ = kit_schema.redact_secrets(blob)
            _ = kit_gate.redact_secrets(blob)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.0, f"Secret redaction took too long ({elapsed:.2f}s); expected linear O(N)")


class TestInitModesAndHooks(unittest.TestCase):
    def test_init_local_exclude_and_non_destructive_merges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _init_git_repo(repo)

            # Seed pre-existing CLI configs and AGENTS.md to verify backup + non-destructive merge
            (repo / ".agents").mkdir()
            (repo / ".agents" / "hooks.json").write_text(
                json.dumps({"existing-guard": {"enabled": True, "Stop": []}}) + "\n",
                encoding="utf-8",
            )
            (repo / ".codex").mkdir()
            (repo / ".codex" / "hooks.json").write_text(
                json.dumps({"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "echo hi"}]}]}})
                + "\n",
                encoding="utf-8",
            )
            (repo / ".claude").mkdir()
            (repo / ".claude" / "settings.json").write_text(
                json.dumps({"customSetting": True}) + "\n",
                encoding="utf-8",
            )
            (repo / "AGENTS.md").write_text("# Repo Rules\n\nKeep code clean.\n", encoding="utf-8")

            # Dry-run must make zero changes
            dry = kit_ws.init_workspace(repo, dry_run=True, update_agents_md=True)
            self.assertTrue(dry["dryRun"])
            self.assertFalse((repo / ".agent-artifacts").exists())

            # Real init
            res = kit_ws.init_workspace(repo, git_mode="local-exclude", gate_mode="cli+git", update_agents_md=True)
            self.assertFalse(res["dryRun"])
            self.assertTrue(res["isGitRepo"])
            self.assertGreaterEqual(len(res["backups"]), 4)
            for bak in res["backups"]:
                self.assertTrue(Path(bak).is_file(), f"Missing backup {bak}")

            # Verify manifest.json
            manifest = json.loads((repo / ".agent-artifacts" / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["schemaVersion"], 1)
            self.assertEqual(manifest["workspaceRoot"], ".")
            self.assertEqual(manifest["artifactDir"], ".agent-artifacts")
            self.assertEqual(manifest["gitMode"], "local-exclude")
            self.assertEqual(manifest["gateMode"], "cli+git")

            # Verify local-exclude ignores .agent-artifacts/
            chk = subprocess.run(
                ["git", "check-ignore", "-q", ".agent-artifacts/manifest.json"],
                cwd=str(repo),
                check=False,
            )
            self.assertEqual(chk.returncode, 0)

            # Verify Antigravity hook merge preserved existing-guard and uses flat Stop + relative ../.agent-artifacts
            agy = json.loads((repo / ".agents" / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("existing-guard", agy)
            self.assertIn("workspace-artifact-gate", agy)
            self.assertTrue(agy["workspace-artifact-gate"]["enabled"])
            stop_list = agy["workspace-artifact-gate"]["Stop"]
            self.assertIsInstance(stop_list, list)
            self.assertEqual(stop_list[0]["type"], "command")
            self.assertIn("../.agent-artifacts/bin/gate.py --adapter antigravity-stop", stop_list[0]["command"])

            # Verify Codex hook merge preserved SessionStart and added Stop
            codex = json.loads((repo / ".codex" / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("SessionStart", codex["hooks"])
            self.assertIn("codex-stop", codex["hooks"]["Stop"][0]["hooks"][0]["command"])
            self.assertTrue(any("/hooks" in r for r in res["reminders"]))

            # Verify Claude settings merge preserved customSetting, added Stop, set default plansDirectory
            claude = json.loads((repo / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertTrue(claude["customSetting"])
            self.assertEqual(claude["plansDirectory"], ".agent-artifacts/claude-plans")
            self.assertIn("claude-stop", claude["hooks"]["Stop"][0]["hooks"][0]["command"])

            # Custom plansDirectory must NOT be overwritten on re-init
            claude["plansDirectory"] = "custom/plans"
            (repo / ".claude" / "settings.json").write_text(json.dumps(claude) + "\n", encoding="utf-8")
            kit_ws.init_workspace(repo, git_mode="local-exclude", gate_mode="cli+git", update_agents_md=True)
            claude_after = json.loads((repo / ".claude" / "settings.json").read_text(encoding="utf-8"))
            self.assertEqual(claude_after["plansDirectory"], "custom/plans")
            self.assertEqual(len(claude_after["hooks"]["Stop"]), 1)

            # Verify Pi extension uses agent_before_settle (NOT agent_end!) + loop guard
            pi_ts = (repo / ".pi" / "extensions" / "artifact-gate.ts").read_text(encoding="utf-8")
            self.assertIn("agent_before_settle", pi_ts)
            self.assertIn("continuedThisRun", pi_ts)
            self.assertIn("agent_start", pi_ts)
            self.assertIn("continue: true", pi_ts)
            self.assertIn('customType: "artifact-gate"', pi_ts)
            self.assertNotIn('pi.on("agent_end"', pi_ts)

            # Verify AGENTS.md block is compact (< 1.5 KiB) and idempotent
            agents_text = (repo / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("<!-- agent-artifacts:start -->", agents_text)
            self.assertIn("<!-- agent-artifacts:end -->", agents_text)
            self.assertEqual(agents_text.count("<!-- agent-artifacts:start -->"), 1)
            start = agents_text.index("<!-- agent-artifacts:start -->")
            end = agents_text.index("<!-- agent-artifacts:end -->") + len("<!-- agent-artifacts:end -->")
            self.assertLess(len(agents_text[start:end].encode("utf-8")), 1536)

    def test_tracked_and_hybrid_git_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Tracked mode
            repo_t = Path(tmp) / "tracked"
            repo_t.mkdir()
            _init_git_repo(repo_t)
            kit_ws.init_workspace(repo_t, git_mode="tracked", gate_mode="git-only")
            ga = (repo_t / ".gitattributes").read_text(encoding="utf-8")
            self.assertIn(".agent-artifacts/handoffs.jsonl merge=union", ga)
            chk_t = subprocess.run(
                ["git", "check-ignore", "-q", ".agent-artifacts/manifest.json"],
                cwd=str(repo_t),
                check=False,
            )
            self.assertNotEqual(chk_t.returncode, 0)
            self.assertFalse((repo_t / ".agents" / "hooks.json").exists())

            # Hybrid mode
            repo_h = Path(tmp) / "hybrid"
            repo_h.mkdir()
            _init_git_repo(repo_h)
            kit_ws.init_workspace(repo_h, git_mode="hybrid", gate_mode="cli-only")
            self.assertIn(".agent-artifacts/handoffs.jsonl merge=union", (repo_h / ".gitattributes").read_text(encoding="utf-8"))
            self.assertFalse((repo_h / ".git" / "hooks" / "pre-commit").exists())

            # Tracked in hybrid: manifest.json, handoffs.jsonl, tasks/t1/spec.md
            for tracked_rel in (
                ".agent-artifacts/manifest.json",
                ".agent-artifacts/handoffs.jsonl",
                ".agent-artifacts/tasks/t1/spec.md",
            ):
                r = subprocess.run(["git", "check-ignore", "-q", tracked_rel], cwd=str(repo_h), check=False)
                self.assertNotEqual(r.returncode, 0, f"{tracked_rel} should be tracked in hybrid mode")

            # Ignored in hybrid: deliverables/, tasks/t1/deliverables/, evidence/, bin/, claude-plans/
            for ignored_rel in (
                ".agent-artifacts/deliverables/out.html",
                ".agent-artifacts/tasks/t1/deliverables/guide.html",
                ".agent-artifacts/evidence/t1/run.json",
                ".agent-artifacts/bin/gate.py",
                ".agent-artifacts/claude-plans/plan.md",
            ):
                r = subprocess.run(["git", "check-ignore", "-q", ignored_rel], cwd=str(repo_h), check=False)
                self.assertEqual(r.returncode, 0, f"{ignored_rel} should be ignored in hybrid mode")

    def test_pre_commit_chaining_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _init_git_repo(repo)
            marker_out = repo / "existing-hook-ran.txt"
            hook_path = repo / ".git" / "hooks" / "pre-commit"
            hook_path.write_text(
                f'#!/usr/bin/env bash\nevent="${{0##*/}}"\necho "ran:$event" >> \'{marker_out}\'\nexit 0\n',
                encoding="utf-8",
            )
            os.chmod(hook_path, 0o755)

            res1 = kit_ws.init_workspace(repo, git_mode="local-exclude", gate_mode="git-only")
            self.assertTrue(any("pre-commit.bak." in b for b in res1["backups"]))
            self.assertTrue((repo / ".git" / "hooks" / "pre-commit.pre-agent-artifacts").is_file())

            # Re-init must be idempotent and keep original chained hook intact
            kit_ws.init_workspace(repo, git_mode="local-exclude", gate_mode="git-only")
            chained_text = (repo / ".git" / "hooks" / "pre-commit.pre-agent-artifacts").read_text(encoding="utf-8")
            self.assertIn("existing-hook-ran.txt", chained_text)

            # Create task, edit file, verify, handoff, then commit -> BOTH chained hook and gate run!
            kit_ws.create_task(repo, "chain-check", set_active=True)
            (repo / "app.py").write_text("print('ok')\n", encoding="utf-8")
            _, ev_rel, rc = kit_ws.run_verify(repo, task_id="chain-check", command=[sys.executable, "-c", "print('ok')"])
            self.assertEqual(rc, 0)
            kit_ws.record_handoff(
                repo,
                task_id="chain-check",
                agent="codex",
                status="ready_for_handoff",
                summary="Added app.py",
                evidence_refs=[ev_rel],
            )
            subprocess.run(["git", "add", "app.py"], cwd=str(repo), check=True)
            commit_proc = subprocess.run(
                ["git", "commit", "-q", "-m", "add app"],
                cwd=str(repo),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(commit_proc.returncode, 0, commit_proc.stderr.decode("utf-8", errors="replace"))
            self.assertTrue(marker_out.is_file())
            self.assertEqual(marker_out.read_text(encoding="utf-8").strip(), "ran:pre-commit")

            # Unusable TMPDIR (e.g. /dev/null/) must still run chained hook with basename pre-commit via /tmp fallback
            bad_tmp_env = dict(os.environ, TMPDIR="/dev/null/")
            bad_tmp_proc = subprocess.run(
                [str(hook_path)],
                cwd=str(repo),
                env=bad_tmp_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(bad_tmp_proc.returncode, 0, bad_tmp_proc.stderr.decode("utf-8", errors="replace"))
            self.assertEqual(
                marker_out.read_text(encoding="utf-8").splitlines(),
                ["ran:pre-commit", "ran:pre-commit"],
            )

            # Prove artifact gate actually runs after chained hook succeeds (staging excluded artifact blocks commit)
            subprocess.run(["git", "add", "-f", ".agent-artifacts/manifest.json"], cwd=str(repo), check=True)
            gate_block_proc = subprocess.run(
                [str(hook_path)],
                cwd=str(repo),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertNotEqual(gate_block_proc.returncode, 0)
            self.assertIn("agent-artifacts", gate_block_proc.stderr.decode("utf-8", errors="replace").lower())

            # Chained hook non-zero exit code must propagate cleanly WITHOUT running the artifact gate
            chained_hook = repo / ".git" / "hooks" / "pre-commit.pre-agent-artifacts"
            chained_hook.write_text("#!/bin/sh\nexit 17\n", encoding="utf-8")
            os.chmod(chained_hook, 0o755)
            hook_proc = subprocess.run(
                [str(hook_path)],
                cwd=str(repo),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(hook_proc.returncode, 17)
            self.assertNotIn("agent-artifacts", hook_proc.stderr.decode("utf-8", errors="replace").lower())
            subprocess.run(["git", "reset", "-q", "HEAD", "--", ".agent-artifacts/manifest.json"], cwd=str(repo), check=True)

            # Invalid chained_hook_name values must be rejected
            from tools.agent_artifacts.templates import render_git_pre_commit_hook
            for bad_name in ("", ".", "..", "-bad", "../escape", "a/b", "hook;id", "hook name"):
                with self.assertRaises(ValueError):
                    render_git_pre_commit_hook(chained_hook_name=bad_name)


class TestWorkflowAndAllFiveGateAdapters(unittest.TestCase):
    def test_task_verify_handoff_and_five_gate_adapters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            _init_git_repo(repo)
            kit_ws.init_workspace(repo, git_mode="local-exclude", gate_mode="cli+git")

            # Task create / list / activate + validation
            with self.assertRaises(ValueError):
                kit_ws.create_task(repo, "INVALID_TASK")
            with self.assertRaises(ValueError):
                kit_ws.create_task(repo, "ok-task", deliverables=["bad=../escape.txt"])

            t1 = kit_ws.create_task(
                repo,
                "manual-sync",
                title="Manual Sync",
                deliverables=["guide=.agent-artifacts/tasks/manual-sync/deliverables/guide.html"],
                set_active=True,
            )
            self.assertEqual(t1["activeTaskId"], "manual-sync")
            kit_ws.create_task(repo, "second-task")
            listed = kit_ws.list_tasks(repo)
            self.assertEqual(listed["activeTaskId"], "manual-sync")
            self.assertEqual(len(listed["tasks"]), 2)
            kit_ws.activate_task(repo, "second-task")
            kit_ws.activate_task(repo, "manual-sync")

            standalone_gate = repo / ".agent-artifacts" / "bin" / "gate.py"
            env_isolated = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            env_isolated["PYTHONPATH"] = ""

            # 1. Clean/read-only turn MUST PASS across all adapters (never nag!)
            for adapter, stdin_payload in (
                ("antigravity-stop", json.dumps({"cwd": str(repo), "conversationId": "c1", "continuationActive": False})),
                ("codex-stop", json.dumps({"cwd": str(repo), "session_id": "s1", "stop_hook_active": False})),
                ("claude-stop", json.dumps({"cwd": str(repo), "session_id": "s2", "stop_hook_active": False})),
                ("pi-settle", ""),
                ("git-pre-commit", ""),
            ):
                p = subprocess.run(
                    [sys.executable, "-I", str(standalone_gate), "--adapter", adapter, "--cwd", str(repo)],
                    input=stdin_payload,
                    text=True,
                    env=env_isolated,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                )
                self.assertEqual(p.returncode, 0, f"{adapter} should pass clean turn: {p.stdout} {p.stderr}")
                if adapter == "antigravity-stop":
                    self.assertEqual(json.loads(p.stdout), {})
                elif adapter in ("codex-stop", "claude-stop"):
                    self.assertEqual(p.stdout.strip(), "")

            # 2. Substantive edit WITHOUT handoff MUST BLOCK with exact per-CLI protocols
            (repo / "feature.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "feature.py"], cwd=str(repo), check=True)

            # 2a. Antigravity: run with process cwd = .agents/, payload cwd = repo -> exit 0 + decision:"continue"
            p_agy = subprocess.run(
                [sys.executable, "-I", "../.agent-artifacts/bin/gate.py", "--adapter", "antigravity-stop"],
                cwd=str(repo / ".agents"),
                input=json.dumps({"cwd": str(repo), "conversationId": "conv-1", "continuationActive": False}),
                text=True,
                env=env_isolated,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(p_agy.returncode, 0)
            agy_out = json.loads(p_agy.stdout)
            self.assertEqual(set(agy_out.keys()), {"decision", "reason"})
            self.assertEqual(agy_out["decision"], "continue")

            # 2b. Antigravity loop guard: continuationActive=true -> exit 0 + {}
            p_agy_guard = subprocess.run(
                [sys.executable, "-I", "../.agent-artifacts/bin/gate.py", "--adapter", "antigravity-stop"],
                cwd=str(repo / ".agents"),
                input=json.dumps({"cwd": str(repo), "conversationId": "conv-1", "continuationActive": True}),
                text=True,
                env=env_isolated,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(p_agy_guard.returncode, 0)
            self.assertEqual(json.loads(p_agy_guard.stdout), {})

            # 2c. Codex & Claude: exit 0 + {"decision":"block","reason":"..."} + stop_hook_active guard
            for adapter in ("codex-stop", "claude-stop"):
                p_cc = subprocess.run(
                    [sys.executable, "-I", str(standalone_gate), "--adapter", adapter],
                    input=json.dumps({"cwd": str(repo), "session_id": "sess-1", "stop_hook_active": False}),
                    text=True,
                    env=env_isolated,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                )
                self.assertEqual(p_cc.returncode, 0)
                cc_out = json.loads(p_cc.stdout)
                self.assertEqual(cc_out["decision"], "block")
                self.assertTrue(cc_out["reason"])

                p_cc_guard = subprocess.run(
                    [sys.executable, "-I", str(standalone_gate), "--adapter", adapter],
                    input=json.dumps({"cwd": str(repo), "session_id": "sess-1", "stop_hook_active": True}),
                    text=True,
                    env=env_isolated,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                )
                self.assertEqual(p_cc_guard.returncode, 0)
                self.assertEqual(p_cc_guard.stdout.strip(), "")

            # 2d. Pi settle: exit 2 + reason on stdout
            p_pi = subprocess.run(
                [sys.executable, "-I", str(standalone_gate), "--adapter", "pi-settle", "--cwd", str(repo)],
                env=env_isolated,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(p_pi.returncode, 2)
            self.assertTrue(p_pi.stdout.strip())

            # 2e. Git pre-commit: exit 1 + reason on stderr
            p_git = subprocess.run(
                [sys.executable, "-I", str(standalone_gate), "--adapter", "git-pre-commit", "--workspace", str(repo)],
                env=env_isolated,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(p_git.returncode, 1)
            self.assertIn("BLOCK:", p_git.stderr)

            # 3. Verify failing command returns exact exit code and redacts secrets
            fake_secret = "sk-" + "ZzYyXx9876543210abcdef"
            fail_rec, fail_rel, fail_rc = kit_ws.run_verify(
                repo,
                task_id="manual-sync",
                command=[sys.executable, "-c", f"import sys; print('leaked {fake_secret}'); sys.exit(3)"],
                agent="codex",
                session_id="sess-1",
            )
            self.assertEqual(fail_rc, 3)
            self.assertFalse(fail_rec["passed"])
            self.assertNotIn(fake_secret, fail_rec["stdoutTail"])
            self.assertIn("<REDACTED_SECRET>", fail_rec["stdoutTail"])
            self.assertTrue(kit_schema.verify_evidence_record(fail_rec)[0])

            # Passing verify
            pass_rec, pass_rel, pass_rc = kit_ws.run_verify(
                repo,
                task_id="manual-sync",
                command=[sys.executable, "-c", "print('all good')"],
                agent="codex",
                session_id="sess-1",
            )
            self.assertEqual(pass_rc, 0)
            self.assertTrue(pass_rec["passed"])
            self.assertEqual(pass_rec["producer"], "agent-artifacts/verify")
            self.assertTrue(kit_schema.verify_evidence_record(pass_rec)[0])

            # Handoff with failing evidence in ready_for_handoff MUST block
            kit_ws.record_handoff(
                repo,
                task_id="manual-sync",
                agent="codex",
                status="ready_for_handoff",
                summary=f"Tried with {fake_secret}",
                session_id="sess-1",
                evidence_refs=[fail_rel],
            )
            # Confirm secret redacted in handoffs.jsonl
            ho_raw = (repo / ".agent-artifacts" / "handoffs.jsonl").read_text(encoding="utf-8")
            self.assertNotIn(fake_secret, ho_raw)
            self.assertIn("<REDACTED_SECRET>", ho_raw)
            self.assertFalse(kit_gate.evaluate_gate(str(repo), adapter="cli")["passed"])

            # Record handoff referencing passing evidence -> ALL adapters PASS!
            kit_ws.record_handoff(
                repo,
                task_id="manual-sync",
                agent="codex",
                status="done",
                summary="Implemented feature.py and verified",
                session_id="sess-1",
                deliverables=["feature.py"],
                evidence_refs=[pass_rel],
                next_owner="verifier",
                next_steps=["review"],
            )
            for adapter in ("cli", "antigravity-stop", "codex-stop", "claude-stop", "pi-settle", "git-pre-commit"):
                code, out, err = kit_gate.run_gate(
                    workspace=str(repo),
                    adapter=adapter,
                    require_evidence=True,
                    stdin_text=json.dumps({"cwd": str(repo)}),
                )
                self.assertEqual(code, 0, f"{adapter} expected pass: out={out} err={err}")
                if adapter == "antigravity-stop":
                    self.assertEqual(json.loads(out), {})
                elif adapter in ("codex-stop", "claude-stop"):
                    self.assertEqual(out.strip(), "")

            # Advisory deliverable sprawl warning (non-blocking)
            (repo / ".tmp" / "sa8775-manual-v2").mkdir(parents=True)
            (repo / ".tmp" / "sa8775-manual-v3").mkdir(parents=True)
            sprawl_res = kit_gate.evaluate_gate(str(repo), adapter="cli")
            self.assertTrue(sprawl_res["passed"])
            self.assertTrue(any("sprawl" in w.lower() for w in sprawl_res["warnings"]))

            # Staging .agent-artifacts/ under local-exclude MUST block git-pre-commit
            subprocess.run(["git", "add", "-f", ".agent-artifacts/manifest.json"], cwd=str(repo), check=True)
            pre_res = kit_gate.evaluate_gate(str(repo), adapter="git-pre-commit")
            self.assertFalse(pre_res["passed"])
            self.assertTrue(any("local-exclude" in r for r in pre_res["reasons"]))
            subprocess.run(["git", "reset", "-q", "HEAD", "--", ".agent-artifacts/manifest.json"], cwd=str(repo), check=True)

            # Tampering with evidence file MUST be caught by gate!
            ev_path = repo / pass_rel
            ev_obj = json.loads(ev_path.read_text(encoding="utf-8"))
            ev_obj["stdoutTail"] = "forged output"
            ev_path.write_text(json.dumps(ev_obj) + "\n", encoding="utf-8")
            tamper_res = kit_gate.evaluate_gate(str(repo), adapter="cli")
            self.assertFalse(tamper_res["passed"])
            self.assertTrue(any("mismatch" in r.lower() or "tampered" in r.lower() for r in tamper_res["reasons"]))

    def test_non_git_workspace_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "work-ops-sample"
            ws.mkdir()
            (ws / "notes.md").write_text("# Existing Notes\n", encoding="utf-8")

            res = kit_ws.init_workspace(ws, git_mode="local-exclude", gate_mode="cli+git")
            self.assertFalse(res["isGitRepo"])
            self.assertTrue(any(a["action"] == "git_policy:skipped_non_git" for a in res["actions"]))
            self.assertTrue((ws / ".agent-artifacts" / "bin" / "gate.py").is_file())
            self.assertTrue((ws / ".agents" / "hooks.json").is_file())
            self.assertTrue((ws / ".pi" / "extensions" / "artifact-gate.ts").is_file())

            # Clean turn right after init passes
            self.assertTrue(kit_gate.evaluate_gate(str(ws), adapter="cli")["passed"])

            # Edit file -> gate blocks
            kit_ws.create_task(ws, "manual-ops", set_active=True)
            doc = ws / "notes.md"
            doc.write_text("# Updated Notes\n", encoding="utf-8")
            future_ns = time.time_ns() + 50_000_000
            os.utime(doc, ns=(future_ns, future_ns))
            blocked = kit_gate.evaluate_gate(str(ws), adapter="cli")
            self.assertFalse(blocked["passed"])

            # Record handoff with later timestamp -> gate passes
            time.sleep(0.06)
            kit_ws.record_handoff(
                ws,
                task_id="manual-ops",
                agent="antigravity",
                status="ready_for_handoff",
                summary="Updated notes.md in non-git workspace",
                deliverables=["notes.md"],
            )
            passed = kit_gate.evaluate_gate(str(ws), adapter="cli")
            self.assertTrue(passed["passed"], f"Expected pass after handoff: {passed['reasons']}")


class TestDoctorAndSyncGlobal(unittest.TestCase):
    def _seed_fake_home(self, home: Path, workspace: Path, *, diverged: bool = False) -> Path:
        shared_rules = "# Global Guardrails\n\n- Stay read-only.\n"
        for rel, content in (
            (".claude/CLAUDE.md", shared_rules),
            (".codex/AGENTS.md", shared_rules if not diverged else "# Diverged Codex Rules\n"),
            (".gemini/GEMINI.md", shared_rules),
        ):
            p = home / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")

        # Seed Codex config.toml with 1 valid skill + 2 stale skills + trailing comment
        valid_skill = home / ".agents" / "skills" / "keep-me" / "SKILL.md"
        valid_skill.parent.mkdir(parents=True, exist_ok=True)
        valid_skill.write_text("# Keep skill\n", encoding="utf-8")
        stale_1 = home / ".codex" / "skills" / "missing-a" / "SKILL.md"
        stale_2 = home / ".agents" / "skills" / "missing-b" / "SKILL.md"
        (home / ".codex" / "config.toml").write_text(
            'model = "gpt-5"\n'
            "\n"
            "[[skills.config]]\n"
            f'path = "{valid_skill}"\n'
            "enabled = true\n"
            "\n"
            "[[skills.config]]\n"
            f'path = "{stale_1}"\n'
            "enabled = true\n"
            "\n"
            "[[skills.config]]\n"
            f'path = "{stale_2}"\n'
            "enabled = false\n"
            "\n"
            "# Preserve this trailing comment!\n"
            "[features]\n"
            "hooks = true\n",
            encoding="utf-8",
        )

        # Seed Pi trust.json trusting an unrelated dir (NOT workspace)
        other_dir = home / "other-trusted"
        other_dir.mkdir(parents=True, exist_ok=True)
        pi_trust = home / ".pi" / "agent" / "trust.json"
        pi_trust.parent.mkdir(parents=True, exist_ok=True)
        pi_trust.write_text(json.dumps({str(other_dir.resolve()): True}, indent=2) + "\n", encoding="utf-8")

        # Seed fake skill source
        skill_src = home / "source-skill" / "SKILL.md"
        skill_src.parent.mkdir(parents=True, exist_ok=True)
        skill_src.write_text("---\nname: unified-artifacts\ndescription: test\n---\n# SOP\n", encoding="utf-8")
        return skill_src

    def test_doctor_read_only_and_sync_global_dry_run_then_apply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_home = base / "fake-home"
            fake_home.mkdir()
            ws = base / "workspace"
            ws.mkdir()
            _init_git_repo(ws)
            (ws / "AGENTS.md").write_text("# Workspace AGENTS\n", encoding="utf-8")
            (ws / "CLAUDE.local.md").write_text("# Local notes without import\n", encoding="utf-8")

            skill_src = self._seed_fake_home(fake_home, ws)

            # Snapshot fake_home files before doctor & dry-run
            before_files = sorted(str(p.relative_to(fake_home)) for p in fake_home.rglob("*"))

            doc = kit_doctor.run_doctor(ws, home_path=fake_home)
            self.assertTrue(doc["readOnly"])
            self.assertFalse(doc["globalRules"]["converged"])
            self.assertIn("pi", doc["globalRules"]["missingCliRules"])
            self.assertEqual(len(doc["globalRules"]["unlinkedRegularFiles"]), 3)
            self.assertEqual(len(doc["codex"]["staleSkillPaths"]), 2)
            self.assertFalse(doc["piTrust"]["workspaceTrusted"])
            self.assertTrue(doc["claudeShadowing"]["shadowingRisk"])

            # Verify doctor modified ZERO files
            self.assertEqual(before_files, sorted(str(p.relative_to(fake_home)) for p in fake_home.rglob("*")))

            # Verify sync-global defaults to dry-run and modifies ZERO files
            dry = kit_doctor.run_sync_global(
                home_path=fake_home,
                skill_source_path=skill_src,
                trust_pi_dirs=[str(ws)],
                prune_codex_stale_skills=True,
                apply=False,
            )
            self.assertEqual(dry["mode"], "dry-run")
            self.assertFalse(dry["applied"])
            self.assertEqual(dry["errors"], [])
            self.assertEqual(before_files, sorted(str(p.relative_to(fake_home)) for p in fake_home.rglob("*")))

            # Apply convergence with backups
            backup_dir = fake_home / ".agents" / "backups" / "test-run"
            applied = kit_doctor.run_sync_global(
                home_path=fake_home,
                skill_source_path=skill_src,
                trust_pi_dirs=[str(ws)],
                prune_codex_stale_skills=True,
                backup_dir_path=backup_dir,
                apply=True,
            )
            self.assertEqual(applied["mode"], "apply")
            self.assertTrue(applied["applied"])
            self.assertEqual(applied["errors"], [])
            self.assertTrue(backup_dir.is_dir())
            self.assertGreaterEqual(len(applied["backups"]), 5)

            # Verify all 4 CLI global rules are symlinks resolving to ~/.agents/AGENTS.md
            canonical = (fake_home / ".agents" / "AGENTS.md").resolve()
            self.assertTrue(canonical.is_file())
            for rel in (
                ".claude/CLAUDE.md",
                ".codex/AGENTS.md",
                ".gemini/GEMINI.md",
                ".pi/agent/AGENTS.md",
            ):
                p = fake_home / rel
                self.assertTrue(p.is_symlink(), f"{rel} should be a symlink")
                self.assertEqual(p.resolve(), canonical)

            # Verify skill installed
            installed_skill = fake_home / ".agents" / "skills" / "unified-artifacts" / "SKILL.md"
            self.assertTrue(installed_skill.is_file())
            self.assertIn("unified-artifacts", installed_skill.read_text(encoding="utf-8"))

            # Verify Codex config.toml pruned stale blocks while keeping valid block & trailing comment
            cfg_after = (fake_home / ".codex" / "config.toml").read_text(encoding="utf-8")
            self.assertIn("keep-me/SKILL.md", cfg_after)
            self.assertNotIn("missing-a/SKILL.md", cfg_after)
            self.assertNotIn("missing-b/SKILL.md", cfg_after)
            self.assertIn("# Preserve this trailing comment!", cfg_after)
            self.assertIn("hooks = true", cfg_after)

            # Verify Pi trust.json added workspace while keeping prior entry
            trust_after = json.loads((fake_home / ".pi" / "agent" / "trust.json").read_text(encoding="utf-8"))
            self.assertTrue(trust_after[str(ws.resolve())])
            self.assertTrue(trust_after[str((fake_home / "other-trusted").resolve())])

            # Fix Claude shadowing with @AGENTS.md and re-run doctor
            (ws / "CLAUDE.local.md").write_text("@AGENTS.md\n# Local notes\n", encoding="utf-8")
            doc_after = kit_doctor.run_doctor(ws, home_path=fake_home)
            self.assertTrue(doc_after["globalRules"]["converged"])
            self.assertEqual(doc_after["codex"]["staleSkillPaths"], [])
            self.assertTrue(doc_after["piTrust"]["workspaceTrusted"])
            self.assertFalse(doc_after["claudeShadowing"]["shadowingRisk"])

    def test_sync_global_refuses_silent_overwrite_on_diverged_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_home = base / "fake-home"
            fake_home.mkdir()
            ws = base / "ws"
            ws.mkdir()
            self._seed_fake_home(fake_home, ws, diverged=True)

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = kit_cli.main(["sync-global", "--home", str(fake_home), "--apply", "--json"])
            self.assertEqual(rc, 1)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["errors"])
            self.assertFalse((fake_home / ".agents" / "AGENTS.md").exists())

    def test_sync_global_seeds_from_strict_superset_with_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_home = base / "fake-home"
            fake_home.mkdir()
            ws = base / "ws"
            ws.mkdir()
            skill_src = self._seed_fake_home(fake_home, ws)
            # Pi has only a strict verbatim subset of the shared rules
            pi_rules = fake_home / ".pi" / "agent" / "AGENTS.md"
            pi_rules.parent.mkdir(parents=True, exist_ok=True)
            pi_rules.write_text("- Stay read-only.\n", encoding="utf-8")

            dry = kit_doctor.run_sync_global(home_path=fake_home, skill_source_path=skill_src, apply=False)
            self.assertEqual(dry["errors"], [])
            self.assertTrue(any("verbatim subsets" in w for w in dry["warnings"]))
            self.assertTrue(any(a["action"] == "seed_canonical_source_from_superset" for a in dry["actions"]))

            applied = kit_doctor.run_sync_global(home_path=fake_home, skill_source_path=skill_src, apply=True)
            self.assertTrue(applied["applied"])
            self.assertEqual(applied["errors"], [])
            self.assertTrue(pi_rules.is_symlink())
            self.assertIn("# Global Guardrails", pi_rules.read_text(encoding="utf-8"))

    def test_edge_cases_stale_handoff_malformed_jsonl_hybrid_stage_and_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "edge-repo"
            repo.mkdir()
            _init_git_repo(repo)
            # Oversized AGENTS.md > 24,000 B triggers budget warning on init and error in doctor
            (repo / "AGENTS.md").write_text("# Rules\n" + ("x" * 24500) + "\n", encoding="utf-8")
            init_res = kit_ws.init_workspace(repo, git_mode="hybrid", gate_mode="cli+git", update_agents_md=True)
            self.assertTrue(any("24000" in w for w in init_res["warnings"]))

            doc_budget = kit_doctor.run_doctor(repo, home_path=Path(tmp) / "empty-home")
            self.assertTrue(doc_budget["agentsMdBudgets"]["exceedsAntigravityCap"])

            kit_ws.create_task(repo, "edge-task", set_active=True)
            src_file = repo / "module.py"
            src_file.write_text("v = 1\n", encoding="utf-8")
            _, ev_rel, rc = kit_ws.run_verify(repo, task_id="edge-task", command=[sys.executable, "-c", "print('ok')"])
            self.assertEqual(rc, 0)
            kit_ws.record_handoff(
                repo,
                task_id="edge-task",
                agent="pi",
                status="in_progress",
                summary="Initial module",
                evidence_refs=[ev_rel],
            )
            self.assertTrue(kit_gate.evaluate_gate(str(repo), adapter="cli")["passed"])

            # Edit file AFTER handoff -> stale handoff MUST block
            src_file.write_text("v = 2\n", encoding="utf-8")
            future_ns = time.time_ns() + 50_000_000
            os.utime(src_file, ns=(future_ns, future_ns))
            stale = kit_gate.evaluate_gate(str(repo), adapter="cli")
            self.assertFalse(stale["passed"])
            self.assertTrue(any("newer than the latest handoff" in r for r in stale["reasons"]))

            # Staging excluded evidence under hybrid mode MUST block git-pre-commit
            subprocess.run(["git", "add", "-f", ev_rel], cwd=str(repo), check=True)
            hyb_blk = kit_gate.evaluate_gate(str(repo), adapter="git-pre-commit")
            self.assertFalse(hyb_blk["passed"])
            self.assertTrue(any("hybrid" in r for r in hyb_blk["reasons"]))
            subprocess.run(["git", "reset", "-q", "HEAD", "--", ev_rel], cwd=str(repo), check=True)

            # Corrupt JSON + raw secret in handoffs.jsonl MUST block gate & doctor
            ho_path = repo / ".agent-artifacts" / "handoffs.jsonl"
            raw_tok = "ghp_" + "9876543210abcdefghijkl"
            with open(ho_path, "a", encoding="utf-8") as fh:
                fh.write("{not valid json " + raw_tok + "\n")
            corrupt = kit_gate.evaluate_gate(str(repo), adapter="cli")
            self.assertFalse(corrupt["passed"])
            self.assertTrue(any("Invalid JSON" in r for r in corrupt["reasons"]))
            self.assertTrue(any("Unredacted secret" in r for r in corrupt["reasons"]))

            doc_corrupt = kit_doctor.run_doctor(repo, home_path=Path(tmp) / "empty-home")
            self.assertGreater(doc_corrupt["workspaceArtifacts"]["malformedHandoffLines"], 0)
            self.assertGreater(doc_corrupt["workspaceArtifacts"]["secretHandoffLines"], 0)


class TestCliWrapperEndToEnd(unittest.TestCase):
    def test_wrapper_script_runs_from_external_cwd(self) -> None:
        self.assertTrue(WRAPPER_SCRIPT.is_file())
        mode = WRAPPER_SCRIPT.stat().st_mode
        self.assertTrue(bool(mode & stat.S_IXUSR), "scripts/agent-artifacts must be executable")

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp) / "ext-repo"
            ws.mkdir()
            _init_git_repo(ws)

            def _run(*args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [str(WRAPPER_SCRIPT), *args],
                    cwd=str(ws),
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                )

            r_init = _run("init", ".", "--json")
            self.assertEqual(r_init.returncode, 0, r_init.stderr)
            self.assertEqual(json.loads(r_init.stdout)["gitMode"], "local-exclude")

            r_task = _run("task", "create", "demo-1", "--title", "Demo", "--set-active", "--json")
            self.assertEqual(r_task.returncode, 0, r_task.stderr)

            (ws / "demo.txt").write_text("hello\n", encoding="utf-8")

            # Verify handles flags like -c after `--` without argparse conflict
            r_ver = _run("verify", "--task", "demo-1", "--json", "--", sys.executable, "-c", "print('verified')")
            self.assertEqual(r_ver.returncode, 0, r_ver.stderr)
            ev_path = json.loads(r_ver.stdout)["evidencePath"]

            r_ho = _run(
                "handoff",
                "--task",
                "demo-1",
                "--agent",
                "antigravity",
                "--status",
                "done",
                "--summary",
                "Completed demo",
                "--deliverable",
                "demo.txt",
                "--evidence",
                ev_path,
                "--json",
            )
            self.assertEqual(r_ho.returncode, 0, r_ho.stderr)

            r_gate = _run("gate", "--require-evidence", "--json")
            self.assertEqual(r_gate.returncode, 0, r_gate.stderr)
            self.assertTrue(json.loads(r_gate.stdout)["passed"])


if __name__ == "__main__":
    unittest.main()
