#!/usr/bin/env python3
"""Automated verification of Repo Hygiene, Mock Isolation, Host Packaging, Cross-Stack Contract Parity, and Anti-Tamper Gates."""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.attention import build_attention_projection  # noqa: E402
from lens_data.mock_fixtures import (  # noqa: E402
    VALID_MOCK_STATES,
    get_mock_attention_payload,
    get_mock_postmortem_draft_payload,
)
from lens_data.postmortem import build_session_postmortem_draft  # noqa: E402
from lens_data.server import dispatch_request  # noqa: E402
from lens_data.session_store import SessionStore  # noqa: E402


def _parse_ts_union(ts_src: str, type_name: str) -> tuple[str, ...]:
    m = re.search(rf"export\s+type\s+{re.escape(type_name)}\s*=\s*([^;]+);", ts_src, re.MULTILINE)
    if not m:
        raise AssertionError(f"TypeScript union {type_name} not found")
    return tuple(re.findall(r'"([^"]+)"', m.group(1)))


def _parse_ts_interface_fields(ts_src: str, iface_name: str) -> set[str]:
    m = re.search(
        rf"export\s+interface\s+{re.escape(iface_name)}\s*\{{(.*?)\n\}}",
        ts_src,
        re.DOTALL,
    )
    if not m:
        raise AssertionError(f"TypeScript interface {iface_name} not found")
    fields: set[str] = set()
    depth = 0
    for line in m.group(1).splitlines():
        if depth == 0:
            fm = re.match(r"^\s*([A-Za-z0-9_]+)\??\s*:", line)
            if fm:
                fields.add(fm.group(1))
        depth += line.count("{") - line.count("}")
    return fields


def _init_git_repo(repo: pathlib.Path, *, gate_cmd: str = "python3 -c 'print(1)'") -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "test@agent-lens.local"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Agent Lens Test"], cwd=str(repo), check=True)
    (repo / ".harness").mkdir(parents=True, exist_ok=True)
    (repo / ".harness" / "manifest.json").write_text(
        json.dumps(
            {
                "protected_paths": [".harness/manifest.json"],
                "spike_smoke_cmd": gate_cmd,
                "fast_gate_cmd": gate_cmd,
                "merge_gate_cmd": gate_cmd,
            }
        ),
        encoding="utf-8",
    )
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)


class TestContractParityAndInvariants(unittest.TestCase):
    def test_cross_stack_attention_and_postmortem_contract_parity(self) -> None:
        ts_src = (REPO_ROOT / "web" / "src" / "types" / "attention.ts").read_text(encoding="utf-8")

        ts_buckets = set(_parse_ts_union(ts_src, "AttentionBucket"))
        ts_exec_states = set(_parse_ts_union(ts_src, "ExecutionState"))
        ts_freshness = set(_parse_ts_union(ts_src, "EvidenceFreshness"))
        ts_signal_sources = set(_parse_ts_union(ts_src, "SignalSource"))

        ts_attention_resp_fields = _parse_ts_interface_fields(ts_src, "AttentionProjectionResponse")
        ts_attention_item_fields = _parse_ts_interface_fields(ts_src, "AttentionItem")
        ts_postmortem_fields = _parse_ts_interface_fields(ts_src, "PostmortemDraftResponse")

        self.assertNotIn("metrics", ts_attention_resp_fields)
        self.assertEqual(
            ts_attention_resp_fields,
            {"ok", "scannedAt", "counts", "workspaces", "sourceStatus", "items"},
        )

        # Verify live Attention projection matches TypeScript AttentionProjectionResponse exactly
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            store = SessionStore(home_dir=root / "home", code_root=root / "code")
            live_att = build_attention_projection(store, agent_lens_home=root / "fresh-home")
            self.assertEqual(set(live_att.keys()), ts_attention_resp_fields)
            self.assertEqual(set(live_att["sourceStatus"].keys()), {"activity", "liveInbox", "goals"})

        # Verify all mock Attention states match TS contract and emit only session|live_observation|goal_alert items
        for state_name in VALID_MOCK_STATES:
            mock_att = get_mock_attention_payload(state_name)
            self.assertEqual(set(mock_att.keys()), ts_attention_resp_fields, f"Mock attention keys mismatch in {state_name}")
            self.assertEqual(set(mock_att["sourceStatus"].keys()), {"activity", "liveInbox", "goals"})
            for item in mock_att["items"]:
                self.assertIn(item["kind"], ("session", "live_observation", "goal_alert"))
                self.assertIn(item["attention"], ts_buckets)
                self.assertIn(item["execution"], ts_exec_states)
                self.assertIn(item["freshness"], ts_freshness)
                self.assertIn(item["signalSource"], ts_signal_sources)
                self.assertTrue(
                    set(item.keys()).issubset(ts_attention_item_fields),
                    f"Unexpected keys in mock AttentionItem ({state_name}): {set(item.keys()) - ts_attention_item_fields}",
                )

        # Verify session PostmortemDraftResponse parity (live builder + mock fixture)
        sample_detail = {
            "id": "sess-parity-1",
            "title": "Parity postmortem check",
            "workspaceLabel": "agent-lens",
            "oscilloscope": {
                "steps": [
                    {
                        "turnIndex": 1,
                        "stepIndex": 1,
                        "category": "error",
                        "summary": "Unit test failed",
                        "cmd": "python3 -m unittest",
                    }
                ]
            },
            "anomalies": [],
            "equipment": [],
        }
        live_pm = build_session_postmortem_draft(sample_detail)
        self.assertEqual(set(live_pm.keys()), ts_postmortem_fields)
        self.assertEqual(live_pm["subjectKind"], "session")

        mock_pm = get_mock_postmortem_draft_payload("session", "sess-dlv-ready-001")
        self.assertEqual(set(mock_pm.keys()), ts_postmortem_fields)
        self.assertEqual(mock_pm["subjectKind"], "session")

        # Verify merge_gate.sh writes canonical camelCase GateReport keys
        gate_sh = (REPO_ROOT / ".harness" / "merge_gate.sh").read_text(encoding="utf-8")
        for key in ("stage", "passed", "exitCode", "reason", "command", "durationMs", "diagnostics", "createdAt"):
            self.assertIn(f'"{key}":', gate_sh, f"merge_gate.sh missing canonical GateReport key {key!r}")

    def test_mock_fixtures_unreachable_without_mock_only_and_excluded_from_host_release(self) -> None:
        server_src = (REPO_ROOT / "lens_data" / "server.py").read_text(encoding="utf-8")
        self.assertNotRegex(server_src, r"(?m)^from\s+\.(?:bounty\.)?mock_fixtures\s+import")

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_git_repo(repo)
            store = SessionStore(home_dir=root, code_root=root, global_agents_dir=root / ".agents", gemini_dir=root / ".gemini")

            for endpoint in (
                "/api/attention?mockState=ready_race",
                "/api/snapshot?mockState=ready_race",
                "/api/manage/inventory?mockState=ready_race",
                "/api/bundle/export?mockState=ready_race",
                "/api/preview?path=%2Fmock%2Frepo%2FAGENTS.md&mockState=ready_race",
            ):
                st, _hdrs, body = dispatch_request(
                    "GET",
                    endpoint,
                    store=store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    repo_path=repo,
                    mock_only=False,
                    agent_lens_home=home,
                )
                self.assertEqual(st, 403, f"Expected 403 for {endpoint} when mock_only=False")
                self.assertEqual(json.loads(body.decode("utf-8"))["error"], "mock_mode_disabled")

            # Retired bounty endpoints return 404
            for retired_ep in ("/api/bounties", "/api/bounties/dlv-1/inspect"):
                st_ret, _h_ret, _b_ret = dispatch_request(
                    "GET",
                    retired_ep,
                    store=store,
                    repo_path=repo,
                    mock_only=False,
                    agent_lens_home=home,
                )
                self.assertEqual(st_ret, 404, f"Retired endpoint {retired_ep} must return 404, got {st_ret}")

            # Exercise the real packaging step without recursively starting the release gate.
            from scripts._package_host import install, stage_host

            stage_host(REPO_ROOT, home / "host")
            self.assertFalse((home / "host" / "lens_data" / "mock_fixtures.py").exists())
            self.assertFalse((home / "host" / "lens_data" / "bounty").exists())
            self.assertFalse((home / "host" / "scripts" / "bounty_runner.sh").exists())
            self.assertTrue((home / "host" / "scripts" / "menubar.sh").is_file())
            self.assertTrue((home / "host" / "macos" / "BackreadMenuBar.swift").is_file())

            install(REPO_ROOT, home / "installed")
            installed_host = home / "installed" / "host"
            self.assertFalse((installed_host / "lens_data" / "mock_fixtures.py").exists())
            self.assertFalse((installed_host / "lens_data" / "bounty").exists())
            self.assertFalse((installed_host / "scripts" / "bounty_runner.sh").exists())
            self.assertTrue((installed_host / "scripts" / "menubar.sh").is_file())
            self.assertTrue((installed_host / "macos" / "BackreadMenuBar.swift").is_file())

            # Verify installed CLI runs independently outside source checkout without PYTHONPATH
            backread_bin = installed_host / "bin" / "backread"
            self.assertTrue(os.access(backread_bin, os.X_OK))
            clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            clean_env["PYTHONDONTWRITEBYTECODE"] = "1"
            outside_cwd = root / "outside"
            outside_cwd.mkdir(parents=True, exist_ok=True)
            for subcmd in ("serve", "goal", "profile", "replay", "menubar"):
                proc = subprocess.run(
                    [str(backread_bin), subcmd, "--help"],
                    cwd=str(outside_cwd),
                    env=clean_env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"Installed backread {subcmd} --help failed (rc={proc.returncode}):\n{proc.stdout}\n{proc.stderr}",
                )

    def test_monotonic_tamper_floor_and_fail_closed_gates(self) -> None:
        manifest_text = (REPO_ROOT / ".harness" / "manifest.json").read_text(encoding="utf-8")
        manifest_data = json.loads(manifest_text)
        self.assertIn("tsconfig.app.json", manifest_data["fast_gate_cmd"])
        self.assertIn("tsconfig.node.json", manifest_data["fast_gate_cmd"])

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            _init_git_repo(repo)
            harness_dir = repo / ".harness"
            shutil.copy2(REPO_ROOT / ".harness" / "stage1_hook.sh", harness_dir / "stage1_hook.sh")
            shutil.copy2(REPO_ROOT / ".harness" / "merge_gate.sh", harness_dir / "merge_gate.sh")
            shutil.copy2(REPO_ROOT / ".harness" / "repo_checks.py", harness_dir / "repo_checks.py")
            (harness_dir / "stage1_hook.sh").chmod(0o755)
            (harness_dir / "merge_gate.sh").chmod(0o755)

            # Empty protected_paths fails closed in both repo_checks.py and stage1_hook.sh
            (harness_dir / "manifest.json").write_text(
                json.dumps({"protected_paths": [], "fast_gate_cmd": "true", "merge_gate_cmd": "true"}),
                encoding="utf-8",
            )
            p_rc_empty = subprocess.run(
                [sys.executable, "-B", str(harness_dir / "repo_checks.py"), "protect", "HEAD", "0", "0"],
                cwd=str(repo),
                text=True,
                capture_output=True,
            )
            self.assertEqual(p_rc_empty.returncode, 2, p_rc_empty.stdout + p_rc_empty.stderr)

            p_empty_prot = subprocess.run(
                ["bash", str(harness_dir / "stage1_hook.sh")],
                cwd=str(repo),
                input="{}",
                text=True,
                capture_output=True,
            )
            self.assertEqual(p_empty_prot.returncode, 2, p_empty_prot.stdout + p_empty_prot.stderr)

            # Restore valid manifest and verify merge_gate enforces monotonic tamper floor even with GATE_PROTECTED_PATHS=[]
            (harness_dir / "manifest.json").write_text(
                json.dumps(
                    {
                        "protected_paths": [".harness/", "app.py"],
                        "spike_smoke_cmd": f"{sys.executable} -c 'print(1)'",
                        "fast_gate_cmd": f"{sys.executable} -c 'print(1)'",
                        "merge_gate_cmd": f"{sys.executable} -c 'print(1)'",
                    }
                ),
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-q", "-m", "add harness"], cwd=str(repo), check=True)

            # Modify protected file app.py and try bypassing via GATE_PROTECTED_PATHS='[]'
            (repo / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
            env_bypass = dict(os.environ)
            for k in (
                "GATE_BASE_REF",
                "GATE_FAST_GATE_CMD",
                "GATE_DIAGNOSTICS_FILE",
                "GATE_REPORT_FILE",
                "AGENT_LENS_NONINTERACTIVE",
            ):
                env_bypass.pop(k, None)
            env_bypass["GATE_PROTECTED_PATHS"] = "[]"
            p_tamper = subprocess.run(
                ["bash", str(harness_dir / "merge_gate.sh")],
                cwd=str(repo),
                env=env_bypass,
                text=True,
                capture_output=True,
            )
            self.assertEqual(p_tamper.returncode, 10, p_tamper.stdout + p_tamper.stderr)

            # Automated non-interactive caller cannot opt out via --author
            env_auto = {**env_bypass, "AGENT_LENS_NONINTERACTIVE": "1"}
            p_author_auto = subprocess.run(
                ["bash", str(harness_dir / "merge_gate.sh"), "--author"],
                cwd=str(repo),
                env=env_auto,
                text=True,
                capture_output=True,
            )
            self.assertEqual(p_author_auto.returncode, 10, p_author_auto.stdout + p_author_auto.stderr)

    def test_complete_retirement_hygiene_and_frontend_stale_immunity(self) -> None:
        settings_src = (REPO_ROOT / "lens_data" / "settings.py").read_text(encoding="utf-8")
        self.assertNotIn("flywheel_dir", settings_src)
        self.assertNotIn("AGENT_LENS_FLYWHEEL_DIR", settings_src)

        example_cfg = (REPO_ROOT / "human" / "examples" / "settings.example.json").read_text(encoding="utf-8")
        self.assertNotIn("flywheelDir", example_cfg)

        gitignore_src = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        for pat in (".bounties/", "IMPOSSIBLE.md", "*.tsbuildinfo", "web/.vite/", ".venv/", ".ruff_cache/"):
            self.assertIn(pat, gitignore_src)

        self.assertFalse((REPO_ROOT / "lens_data" / "bounty").exists())
        self.assertFalse((REPO_ROOT / "scripts" / "bounty_runner.sh").exists())
        self.assertFalse((REPO_ROOT / ".agents" / "skills" / "bounty-author").exists())

        stale_targets = (
            "web/src/components/ManageView.tsx",
            "web/src/components/SessionsWorkspace.tsx",
            "web/src/components/manage/SkillInstallWizard.tsx",
            "web/src/components/manage/BundleImportPanel.tsx",
            "web/src/components/manage/ManagePatchbay.tsx",
        )
        for rel in stale_targets:
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("SeqRef", text, rel)
            self.assertTrue("!== " in text or "=== " in text, rel)
            self.assertTrue("mountedRef" in text or "cancelled" in text, rel)


if __name__ == "__main__":
    unittest.main()
