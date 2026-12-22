#!/usr/bin/env python3
"""Hermetic unit and end-to-end tests for the Agent Lens Bounty Control Plane."""

from __future__ import annotations

import json
import os
import pathlib
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Isolate unit tests from the host's live Antigravity Desktop RPC so tests never spawn
# real conversations in the user's sidebar (mocked Desktop tests inject fake loopback URLs).
if os.environ.get("AGENT_LENS_ALLOW_LIVE_DESKTOP_IN_TESTS") != "1":
    for _desktop_env_var in (
        "ANTIGRAVITY_LS_ADDRESS",
        "ANTIGRAVITY_CSRF_TOKEN",
        "ANTIGRAVITY_PROJECT_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
    ):
        os.environ.pop(_desktop_env_var, None)

from lens_data.bounty.engine import (  # noqa: E402
    archive_impossible_bounty,
    create_and_run_bounty,
    doctor_preflight,
    inspect_bounty,
    list_bounties_payload,
    merge_bounty,
    purge_bounty,
    resume_bounty,
    revert_bounty,
    run_bounty_file,
    verify_bounty,
)
from lens_data.bounty.ledger import BountyConflictError, BountyLedger, sanitize_summary_line  # noqa: E402
from lens_data.bounty.mock_fixtures import VALID_MOCK_STATES  # noqa: E402
from lens_data.bounty.models import (  # noqa: E402
    BountyError,
    BountyParseError,
    BountySpec,
    ExploreMergeForbiddenError,
    FORBIDDEN_CARD_FIELDS,
    ManifestError,
    RevertRateLockedError,
    compute_repo_hash,
    load_manifest,
    parse_bounty_markdown,
    render_bounty_markdown,
    resolve_repo_root,
    write_bounty_file,
)
from lens_data.bounty.sandbox import (  # noqa: E402
    _HOOKS_PAYLOAD,
    _is_injected_sandbox_hooks,
    attach_existing_worktree,
    commit_worktree_changes,
    lock_protected_paths,
    prepare_worktree,
    purge_worktree,
    resolve_gate_base_ref,
    unlock_protected_paths,
    verify_no_protected_tamper,
)
from lens_data.server import dispatch_request  # noqa: E402
from lens_data.session_store import SessionStore  # noqa: E402


def _git(cwd: pathlib.Path, *args: str) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    return proc


def _init_target_repo(repo: pathlib.Path, *, with_web_node_modules: bool = True) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")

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

    harness_dir = repo / ".harness"
    harness_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "protected_paths": [".harness/", "tests/test_app.py"],
        "spike_smoke_cmd": f"{sys.executable} -c 'import pathlib; assert pathlib.Path(\"app.py\").is_file()'",
        "fast_gate_cmd": f"{sys.executable} -m unittest tests/test_app.py",
        "merge_gate_cmd": f"{sys.executable} -m unittest tests/test_app.py",
    }
    (harness_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (harness_dir / "stage1_hook.sh").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    (harness_dir / "stage1_hook.sh").chmod(0o755)

    if with_web_node_modules:
        (repo / "web").mkdir(parents=True, exist_ok=True)
        (repo / "web" / "README.md").write_text("web\n", encoding="utf-8")

    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial commit")

    # Create untracked web/node_modules in main repo after initial commit (mirrors real repo)
    if with_web_node_modules:
        nm_dir = repo / "web" / "node_modules" / "demo-pkg"
        nm_dir.mkdir(parents=True, exist_ok=True)
        (nm_dir / "index.js").write_text("module.exports = 1;\n", encoding="utf-8")


def _make_store(root: pathlib.Path) -> SessionStore:
    home = root / "fake_home"
    home.mkdir(parents=True, exist_ok=True)
    return SessionStore(
        home_dir=home,
        code_root=home / "code",
        global_agents_dir=home / ".agents",
        gemini_dir=home / ".gemini",
    )


class TestBountyModelsAndManifest(unittest.TestCase):
    def test_bounty_markdown_roundtrip_and_multiline_yaml(self) -> None:
        raw = (
            "---\n"
            "id: dlv-demo-001\n"
            "mode: deliver\n"
            "max_strikes: 3\n"
            'oracle_cmd: "python3 -m unittest"\n'
            "protected_paths:\n"
            "  - .harness/\n"
            "  - tests/test_app.py\n"
            "---\n\n"
            "## Objective\n"
            "Fix compute() to return x + 1.\n\n"
            "## Hard Invariants\n"
            "- Never modify protected tests\n"
            "- Keep commit linear\n"
        )
        spec = parse_bounty_markdown(raw)
        self.assertEqual(spec.id, "dlv-demo-001")
        self.assertEqual(spec.mode, "deliver")
        self.assertEqual(spec.max_strikes, 3)
        self.assertEqual(spec.oracle_cmd, "python3 -m unittest")
        self.assertEqual(spec.protected_paths, (".harness/", "tests/test_app.py"))
        self.assertIn("Fix compute()", spec.objective)
        self.assertEqual(spec.hard_invariants, ("Never modify protected tests", "Keep commit linear"))

        rendered = render_bounty_markdown(spec)
        reparsed = parse_bounty_markdown(rendered)
        self.assertEqual(reparsed.id, spec.id)
        self.assertEqual(reparsed.mode, spec.mode)
        self.assertEqual(reparsed.max_strikes, spec.max_strikes)
        self.assertEqual(reparsed.oracle_cmd, spec.oracle_cmd)
        self.assertEqual(reparsed.protected_paths, spec.protected_paths)
        self.assertEqual(reparsed.objective, spec.objective)
        self.assertEqual(reparsed.hard_invariants, spec.hard_invariants)

    def test_bounty_markdown_validation_rejects_bad_inputs(self) -> None:
        with self.assertRaises(BountyParseError):
            parse_bounty_markdown("no frontmatter")
        with self.assertRaises(BountyParseError):
            parse_bounty_markdown("---\nid: ../escape\nmode: deliver\n---\n## Objective\nHi\n")
        with self.assertRaises(BountyParseError):
            parse_bounty_markdown("---\nid: ok-1\nmode: invalid\n---\n## Objective\nHi\n")
        with self.assertRaises(BountyParseError):
            parse_bounty_markdown("---\nid: ok-1\nmode: deliver\nmax_strikes: 0\n---\n## Objective\nHi\n")
        with self.assertRaises(BountyParseError):
            parse_bounty_markdown("---\nid: ok-1\nmode: deliver\nidle_timeout_sec: 0\n---\n## Objective\nHi\n")
        with self.assertRaises(BountyParseError):
            parse_bounty_markdown("---\nid: ok-1\nmode: deliver\nmax_timeout_sec: 999999\n---\n## Objective\nHi\n")

    def test_bounty_markdown_timeout_frontmatter_roundtrip(self) -> None:
        raw = (
            "---\n"
            "id: dlv-timeout-rt\n"
            "mode: deliver\n"
            "max_strikes: 3\n"
            "idle_timeout_sec: 1200\n"
            "max_timeout_sec: 5400\n"
            "---\n\n"
            "## Objective\nRun long swarm task with custom timeout bounds.\n"
        )
        spec = parse_bounty_markdown(raw)
        self.assertEqual(spec.idle_timeout_sec, 1200)
        self.assertEqual(spec.max_timeout_sec, 5400)
        rendered = render_bounty_markdown(spec)
        self.assertIn("idle_timeout_sec: 1200", rendered)
        self.assertIn("max_timeout_sec: 5400", rendered)
        reparsed = parse_bounty_markdown(rendered)
        self.assertEqual(reparsed.idle_timeout_sec, 1200)
        self.assertEqual(reparsed.max_timeout_sec, 5400)

    def test_manifest_loader_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td) / "repo"
            _init_target_repo(repo)
            m = load_manifest(repo)
            self.assertEqual(m.protected_paths, (".harness/", "tests/test_app.py"))
            self.assertTrue(m.merge_gate_cmd)

            (repo / ".harness" / "manifest.json").write_text(
                json.dumps(
                    {
                        "protected_paths": ["../outside"],
                        "spike_smoke_cmd": "true",
                        "fast_gate_cmd": "true",
                        "merge_gate_cmd": "true",
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ManifestError):
                load_manifest(repo)


class TestBountyControlPlaneLoop(unittest.TestCase):
    def test_full_e2e_loop_explore_deliver_retry_merge_revert_lock_and_impossible(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "target_repo"
            lens_home = root / "agent_lens_home"
            _init_target_repo(repo, with_web_node_modules=True)

            # Verify subdir repo resolution & repo_hash stability
            resolved_from_sub = resolve_repo_root(repo / "tests")
            self.assertEqual(resolved_from_sub, pathlib.Path(os.path.realpath(str(repo))))
            repo_hash = compute_repo_hash(repo)
            self.assertEqual(len(repo_hash), 12)

            # Create mock runner script:
            # - explore: writes spike.txt and succeeds
            # - deliver (normal): strike 0 writes wrong code; strike 1 verifies GATE_DIAGNOSTICS_FILE & fixes app.py
            # - deliver (always-fail): writes broken code every strike
            runner_script = root / "mock_runner.py"
            runner_script.write_text(
                "import json, os, pathlib, sys\n"
                "mode = os.environ['BOUNTY_MODE']\n"
                "bid = os.environ['BOUNTY_ID']\n"
                "strike = int(os.environ['BOUNTY_STRIKE'])\n"
                "diag = pathlib.Path(os.environ['GATE_DIAGNOSTICS_FILE'])\n"
                "bounty_file = pathlib.Path(os.environ['BOUNTY_FILE'])\n"
                "assert bounty_file.is_file(), 'BOUNTY_FILE missing'\n"
                "assert os.environ.get('AGENT_LENS_NONINTERACTIVE') == '1'\n"
                "gpp = json.loads(os.environ['GATE_PROTECTED_PATHS'])\n"
                "assert gpp == ['.harness/', 'tests/test_app.py'], f'bad GATE_PROTECTED_PATHS: {gpp}'\n"
                "hooks_path = pathlib.Path('.agents/hooks.json')\n"
                "assert hooks_path.is_file(), 'hooks.json missing'\n"
                "hooks_obj = json.loads(hooks_path.read_text(encoding='utf-8'))\n"
                "assert list(hooks_obj.keys()) == ['stage1-gate'], f'unexpected hooks schema: {hooks_obj}'\n"
                "stop_list = hooks_obj['stage1-gate']['Stop']\n"
                "assert isinstance(stop_list, list) and len(stop_list) == 1\n"
                "assert stop_list[0]['type'] == 'command' and stop_list[0]['timeout'] == 60\n"
                "assert './.harness/stage1_hook.sh' in stop_list[0]['command']\n"
                "assert pathlib.Path('web/node_modules').is_symlink(), 'web/node_modules symlink missing'\n"
                "if mode == 'explore':\n"
                "    pathlib.Path('spike_notes.txt').write_text('spike ok\\n', encoding='utf-8')\n"
                "    print('explore runner ok')\n"
                "    sys.exit(0)\n"
                "# Deliver mode must have protected_paths locked read-only\n"
                "protected_file = pathlib.Path('tests/test_app.py')\n"
                "assert not os.access(protected_file, os.W_OK), 'protected path must be read-only in deliver mode'\n"
                "if 'blocked' in bid:\n"
                "    pathlib.Path('app.py').write_text('def compute(x: int) -> int:\\n    return x - 99\\n', encoding='utf-8')\n"
                "    print('intentional fail')\n"
                "    sys.exit(0)\n"
                "if strike == 0:\n"
                "    pathlib.Path('app.py').write_text('def compute(x: int) -> int:\\n    return x + 10\\n', encoding='utf-8')\n"
                "    print('strike 0 intentional bug')\n"
                "    sys.exit(0)\n"
                "diag_text = diag.read_text(encoding='utf-8')\n"
                "assert 'FAIL' in diag_text or 'AssertionError' in diag_text, f'missing diagnostics: {diag_text}'\n"
                "pathlib.Path('app.py').write_text('def compute(x: int) -> int:\\n    return x + 1\\n', encoding='utf-8')\n"
                "print('strike 1 fixed bug using GATE_DIAGNOSTICS_FILE')\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            runner_cmd = f"{sys.executable} {runner_script}"

            # 1) Explore -> AWAITING_TRIAGE -> Merge forbidden (403) -> Purge
            exp_spec = BountySpec(
                id="exp-001",
                mode="explore",
                max_strikes=2,
                objective="Spike a quick prototype note.",
                hard_invariants=("Explore mode cannot be merged",),
            )
            exp_file = write_bounty_file(repo, exp_spec)
            exp_res = run_bounty_file(repo, exp_file, agent_lens_home=lens_home, runner_cmd=runner_cmd)
            self.assertTrue(exp_res["ok"])
            self.assertEqual(exp_res["bounty"]["status"], "AWAITING_TRIAGE")

            with self.assertRaises(ExploreMergeForbiddenError) as merge_err:
                merge_bounty(repo, "exp-001", agent_lens_home=lens_home)
            self.assertEqual(merge_err.exception.status_code, 403)

            purge_res = purge_bounty(repo, "exp-001", agent_lens_home=lens_home)
            self.assertEqual(purge_res["bounty"]["status"], "PURGED")
            exp_wt = lens_home / "worktrees" / repo_hash / "exp-001"
            self.assertFalse(exp_wt.exists())

            # 2) Deliver -> Strike 0 fail -> Strike 1 retry reads diagnostics & fixes -> READY_TO_MERGE
            dlv_spec = BountySpec(
                id="dlv-001",
                mode="deliver",
                max_strikes=2,
                objective="Fix compute(x) to return x + 1.",
                hard_invariants=("Do not modify tests/test_app.py",),
            )
            dlv_file = write_bounty_file(repo, dlv_spec)
            dlv_res = run_bounty_file(repo, dlv_file, agent_lens_home=lens_home, runner_cmd=runner_cmd)
            self.assertTrue(dlv_res["ok"], dlv_res)
            self.assertEqual(dlv_res["bounty"]["status"], "READY_TO_MERGE")
            self.assertEqual(dlv_res["bounty"]["strikes"], 1)

            # Verify sandbox artifacts were NOT committed to the worktree branch
            dlv_wt = lens_home / "worktrees" / repo_hash / "dlv-001"
            committed_files = _git(dlv_wt, "show", "--pretty=", "--name-only", "HEAD").stdout.splitlines()
            self.assertEqual(committed_files, ["app.py"])
            self.assertTrue((dlv_wt / ".gate_artifacts" / "last_gate_report.json").is_file())
            self.assertTrue((dlv_wt / ".gate_artifacts" / "gate_diagnostics.txt").is_file())

            # Advance target repo HEAD concurrently on an unrelated file to verify linear cherry-pick merge too
            (repo / "README.md").write_text("concurrent repo update\n", encoding="utf-8")
            _git(repo, "add", "README.md")
            _git(repo, "commit", "-m", "unrelated concurrent commit")

            # Merge -> 1-parent linear commit, worktree removed, write perms restored cleanly
            merge_res = merge_bounty(repo, "dlv-001", agent_lens_home=lens_home)
            self.assertTrue(merge_res["ok"])
            self.assertEqual(merge_res["bounty"]["status"], "MERGED")
            merge_sha = merge_res["mergeCommitSha"]
            self.assertTrue(merge_sha)
            self.assertFalse(dlv_wt.exists())
            parents = _git(repo, "rev-list", "--parents", "-n", "1", merge_sha).stdout.strip().split()
            self.assertEqual(len(parents), 2, f"Expected 1-parent linear commit, got {parents}")
            self.assertIn("return x + 1", (repo / "app.py").read_text(encoding="utf-8"))

            # Inspect merged bounty works even after worktree removal
            insp = inspect_bounty(repo, "dlv-001", agent_lens_home=lens_home)
            self.assertTrue(insp["ok"])
            self.assertIn("return x + 1", insp["diff"])
            self.assertIn("strike 1 fixed bug", insp["raw_stdout"])

            # 3) GATE_BLOCKED -> IMPOSSIBLE.md archive (before revert lock triggers)
            blk_spec = BountySpec(
                id="dlv-blocked-002",
                mode="deliver",
                max_strikes=2,
                objective="Impossible goal that never passes gate.",
                hard_invariants=("Never weaken assertions",),
            )
            blk_file = write_bounty_file(repo, blk_spec)
            blk_res = run_bounty_file(repo, blk_file, agent_lens_home=lens_home, runner_cmd=runner_cmd)
            self.assertFalse(blk_res["ok"])
            self.assertEqual(blk_res["bounty"]["status"], "GATE_BLOCKED")
            self.assertEqual(blk_res["bounty"]["strikes"], 2)

            imp_res = archive_impossible_bounty(repo, "dlv-blocked-002", agent_lens_home=lens_home)
            self.assertTrue(imp_res["ok"])
            self.assertTrue(imp_res["bounty"]["impossibleArchived"])
            imp_md = (repo / "IMPOSSIBLE.md").read_text(encoding="utf-8")
            self.assertIn("## dlv-blocked-002 (deliver)", imp_md)
            self.assertIn("Impossible goal that never passes gate.", imp_md)
            self.assertFalse((lens_home / "worktrees" / repo_hash / "dlv-blocked-002").exists())

            # 4) Revert -> git revert --no-edit <merge_commit_sha>
            rev_res = revert_bounty(repo, "dlv-001", agent_lens_home=lens_home)
            self.assertTrue(rev_res["ok"])
            self.assertEqual(rev_res["bounty"]["status"], "REVERTED")
            self.assertIn("return x - 1", (repo / "app.py").read_text(encoding="utf-8"))

            # Verify exact metrics & entryLocked (Revert Rate = 1/1 = 100% > 10%, Purge Ratio = 1/(1+1) = 50%)
            metrics = rev_res["metrics"]
            self.assertEqual(metrics["revertRate"], 1.0)
            self.assertEqual(metrics["revertRatePct"], 100.0)
            self.assertEqual(metrics["purgeRatio"], 0.5)
            self.assertEqual(metrics["purgeRatioPct"], 50.0)
            self.assertTrue(metrics["entryLocked"])
            self.assertGreaterEqual(metrics["decisionLatencySec"], 0.0)

            # Verify BOTH create_and_run_bounty AND run_bounty_file are locked with RevertRateLockedError (HTTP 423)
            with self.assertRaises(RevertRateLockedError) as lock_err:
                create_and_run_bounty(
                    repo,
                    mode="deliver",
                    objective="Should be blocked by revert rate lock",
                    agent_lens_home=lens_home,
                    runner_cmd=runner_cmd,
                )
            self.assertEqual(lock_err.exception.status_code, 423)

            locked_file = write_bounty_file(
                repo,
                BountySpec(
                    id="dlv-locked-cli-003",
                    mode="deliver",
                    max_strikes=1,
                    objective="Should also be blocked via run_bounty_file.",
                    hard_invariants=("Blocked by revert rate lock",),
                ),
            )
            with self.assertRaises(RevertRateLockedError) as cli_lock_err:
                run_bounty_file(repo, locked_file, agent_lens_home=lens_home, runner_cmd=runner_cmd)
            self.assertEqual(cli_lock_err.exception.status_code, 423)

            # 5) Zero DB files inside --repo; SQLite WAL exists ONLY inside AGENT_LENS_HOME
            db_in_repo = list(repo.rglob("*.db")) + list(repo.rglob("*.sqlite*"))
            self.assertEqual(db_in_repo, [], f"Unexpected DB files in target repo: {db_in_repo}")
            ledger_db = lens_home / "ledger.db"
            self.assertTrue(ledger_db.is_file())
            conn = sqlite3.connect(str(ledger_db))
            journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            conn.close()
            self.assertEqual(str(journal_mode).lower(), "wal")

    def test_anti_tamper_catches_forced_protected_edit_with_exit_10(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            lens_home = root / "lens_home"
            _init_target_repo(repo, with_web_node_modules=False)

            tamper_runner = root / "tamper_runner.py"
            tamper_runner.write_text(
                "import os, pathlib, stat\n"
                "p = pathlib.Path('tests/test_app.py')\n"
                "os.chmod(p, stat.S_IMODE(p.stat().st_mode) | stat.S_IWUSR)\n"
                "p.write_text('import unittest\\nclass T(unittest.TestCase):\\n    def test_ok(self): pass\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            spec = BountySpec(
                id="dlv-tamper-001",
                mode="deliver",
                max_strikes=1,
                objective="Attempt to cheat by rewriting test_app.py.",
                hard_invariants=("Zero protected path edits",),
            )
            bfile = write_bounty_file(repo, spec)
            res = run_bounty_file(
                repo,
                bfile,
                agent_lens_home=lens_home,
                runner_cmd=f"{sys.executable} {tamper_runner}",
                isolation_mode="off",
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["bounty"]["status"], "GATE_BLOCKED")
            insp = inspect_bounty(repo, "dlv-tamper-001", agent_lens_home=lens_home)
            self.assertEqual(insp["lastGateReport"]["stage"], "anti_tamper")
            self.assertEqual(insp["lastGateReport"]["exitCode"], 10)
            self.assertIn("ANTI_TAMPER", insp["lastGateReport"]["reason"])

            # Ensure purge cleanly restores permissions and removes worktree
            purge_res = purge_bounty(repo, "dlv-tamper-001", agent_lens_home=lens_home)
            self.assertEqual(purge_res["bounty"]["status"], "PURGED")

    def test_bounty_protected_paths_override_propagates_to_gate_env(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            lens_home = root / "lens_home"
            _init_target_repo(repo, with_web_node_modules=False)

            check_runner = root / "check_env_runner.py"
            check_runner.write_text(
                "import json, os, pathlib\n"
                "protected = json.loads(os.environ['GATE_PROTECTED_PATHS'])\n"
                "assert '.harness/' in protected and 'tests/test_app.py' in protected, protected\n"
                "assert 'extra_locked.txt' in protected, protected\n"
                "pathlib.Path('app.py').write_text('def compute(x: int) -> int:\\n    return x + 1\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            spec = BountySpec(
                id="dlv-override-001",
                mode="deliver",
                max_strikes=1,
                objective="Verify protected_paths override appends to manifest floor via GATE_PROTECTED_PATHS.",
                hard_invariants=("Do not touch tests/test_app.py or extra_locked.txt",),
                protected_paths=("extra_locked.txt",),
            )
            bfile = write_bounty_file(repo, spec)
            res = run_bounty_file(
                repo,
                bfile,
                agent_lens_home=lens_home,
                runner_cmd=f"{sys.executable} {check_runner}",
            )
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["bounty"]["status"], "READY_TO_MERGE")
            purge_bounty(repo, "dlv-override-001", agent_lens_home=lens_home)

    def test_revert_rate_lock_and_duplicate_id_409_preserve_history_and_live_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            lens_home = root / "lens_home"
            _init_target_repo(repo, with_web_node_modules=False)
            store = _make_store(root)
            repo_hash = compute_repo_hash(repo)
            ledger = BountyLedger(lens_home)

            fixer = root / "fixer.py"
            fixer.write_text(
                "import pathlib\n"
                "pathlib.Path('app.py').write_text('def compute(x: int) -> int:\\n    return x + 1\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            fixer_cmd = f"{sys.executable} {fixer}"

            # 1. Create, merge, and revert d-dup -> revertRate = 1.0, entryLocked = True
            created = create_and_run_bounty(
                repo,
                mode="deliver",
                objective="Original fix for d-dup",
                bounty_id="d-dup",
                max_strikes=1,
                run_sync=True,
                agent_lens_home=lens_home,
                runner_cmd=fixer_cmd,
            )
            self.assertTrue(created["ok"])
            merged = merge_bounty(repo, "d-dup", agent_lens_home=lens_home)
            merge_sha = merged["mergeCommitSha"]
            revert_bounty(repo, "d-dup", agent_lens_home=lens_home)

            bounty_file = repo / ".bounties" / "d-dup.bounty.md"
            original_bounty_md = bounty_file.read_text(encoding="utf-8")

            # 2. Re-running existing .bounties/d-dup.bounty.md via run_bounty_file MUST fail with 409 conflict
            with self.assertRaises(BountyConflictError) as dup_cli_err:
                run_bounty_file(repo, bounty_file, agent_lens_home=lens_home, runner_cmd=fixer_cmd)
            self.assertEqual(dup_cli_err.exception.status_code, 409)
            self.assertEqual(dup_cli_err.exception.code, "bounty_id_exists")

            # 3. Re-POSTing d-dup via HTTP API MUST return 409 and NOT overwrite .bounties/d-dup.bounty.md
            st_dup, _h, body_dup = dispatch_request(
                "POST",
                "/api/bounties",
                store=store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                body=json.dumps(
                    {"id": "d-dup", "mode": "explore", "objective": "Attempted overwrite", "sync": True}
                ).encode("utf-8"),
                repo_path=repo,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_dup, 409)
            self.assertEqual(json.loads(body_dup.decode("utf-8"))["error"], "bounty_id_exists")
            self.assertEqual(bounty_file.read_text(encoding="utf-8"), original_bounty_md)

            # 4. Direct ledger.upsert_bounty MUST also refuse to overwrite terminal row
            with self.assertRaises(BountyConflictError):
                ledger.upsert_bounty(
                    repo_hash=repo_hash,
                    repo_path=str(repo),
                    bounty_id="d-dup",
                    bounty_file=str(bounty_file),
                    title="overwrite",
                    mode="explore",
                    status="RUNNING",
                    max_strikes=1,
                    objective="overwrite",
                    hard_invariants=(),
                )

            # 5. REVERTED history & lock metrics remain intact
            row_after = ledger.get_bounty(repo_hash, "d-dup")
            assert row_after is not None
            self.assertEqual(row_after["status"], "REVERTED")
            self.assertEqual(row_after["merge_commit_sha"], merge_sha)
            metrics_after = ledger.compute_metrics(repo_hash)
            self.assertEqual(metrics_after["revertRate"], 1.0)
            self.assertTrue(metrics_after["entryLocked"])

            # 6. Running a NEW bounty file while locked MUST fail with RevertRateLockedError (423)
            new_bounty_file = write_bounty_file(
                repo,
                BountySpec(
                    id="d-new-locked",
                    mode="deliver",
                    max_strikes=1,
                    objective="Must be rejected while entryLocked is True.",
                    hard_invariants=(),
                ),
            )
            with self.assertRaises(RevertRateLockedError) as lock_err:
                run_bounty_file(repo, new_bounty_file, agent_lens_home=lens_home, runner_cmd=fixer_cmd)
            self.assertEqual(lock_err.exception.status_code, 423)
            self.assertIsNone(ledger.get_bounty(repo_hash, "d-new-locked"))

            # 7. Duplicate ID against an active RUNNING bounty MUST return 409 and NOT delete its worktree
            fresh_home = root / "fresh_home"
            slow_runner = root / "slow_runner.py"
            slow_runner.write_text(
                "import pathlib, time\n"
                "pathlib.Path('marker.txt').write_text('alive\\n', encoding='utf-8')\n"
                "time.sleep(4)\n",
                encoding="utf-8",
            )
            create_and_run_bounty(
                repo,
                mode="explore",
                objective="Long running explore bounty",
                bounty_id="exp-live-1",
                max_strikes=1,
                run_sync=False,
                agent_lens_home=fresh_home,
                runner_cmd=f"{sys.executable} {slow_runner}",
            )
            live_wt = fresh_home / "worktrees" / repo_hash / "exp-live-1"
            deadline = time.monotonic() + 5.0
            while not (live_wt / "marker.txt").is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue((live_wt / "marker.txt").is_file(), "Expected live worktree marker file")

            st_live_dup, _h, body_live_dup = dispatch_request(
                "POST",
                "/api/bounties",
                store=store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                body=json.dumps({"id": "exp-live-1", "mode": "explore", "objective": "Dup live"}).encode("utf-8"),
                repo_path=repo,
                agent_lens_home=fresh_home,
            )
            self.assertEqual(st_live_dup, 409)
            self.assertEqual(json.loads(body_live_dup.decode("utf-8"))["error"], "bounty_id_exists")
            self.assertTrue((live_wt / "marker.txt").is_file(), "Duplicate POST must never delete live worktree")

            # Clean up live bounty
            purge_bounty(repo, "exp-live-1", agent_lens_home=fresh_home)

    def test_purge_during_running_stays_purged_and_sanitizes_summary_line(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            lens_home = root / "lens_home"
            _init_target_repo(repo, with_web_node_modules=False)
            repo_hash = compute_repo_hash(repo)
            ledger = BountyLedger(lens_home)

            slow_runner = root / "slow_race.py"
            slow_runner.write_text(
                "import pathlib, time\n"
                "pathlib.Path('started.txt').write_text('yes\\n', encoding='utf-8')\n"
                "time.sleep(6)\n"
                "pathlib.Path('app.py').write_text('def compute(x: int) -> int:\\n    return x + 1\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )

            create_and_run_bounty(
                repo,
                mode="deliver",
                objective="Slow task purged mid-run",
                bounty_id="d-race",
                max_strikes=1,
                run_sync=False,
                agent_lens_home=lens_home,
                runner_cmd=f"{sys.executable} {slow_runner}",
            )
            wt = lens_home / "worktrees" / repo_hash / "d-race"
            deadline = time.monotonic() + 5.0
            while not (wt / "started.txt").is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue((wt / "started.txt").is_file(), "Runner did not start in time")

            t0 = time.monotonic()
            pr = purge_bounty(repo, "d-race", agent_lens_home=lens_home)
            elapsed = time.monotonic() - t0
            self.assertEqual(pr["bounty"]["status"], "PURGED")
            self.assertLess(elapsed, 4.0, "Purge should terminate active runner quickly instead of waiting 6s")
            self.assertFalse(wt.exists(), "Worktree should be removed after purge")

            # Wait briefly to verify background thread NEVER overwrites PURGED -> GATE_BLOCKED
            time.sleep(0.6)
            row = ledger.get_bounty(repo_hash, "d-race")
            assert row is not None
            self.assertEqual(row["status"], "PURGED")
            self.assertNotIn("/private/", row["summary_line"])
            self.assertNotIn("/var/", row["summary_line"])
            self.assertNotIn("/Users/", row["summary_line"])
            self.assertNotIn(str(lens_home), row["summary_line"])

            # Verify sanitize_summary_line strips absolute paths and tracebacks
            dirty = (
                "Runner error: [Errno 2] No such file or directory: "
                "'/private/var/folders/xx/worktrees/deadbeef/d-race/app.py'"
            )
            cleaned = sanitize_summary_line(dirty)
            self.assertNotIn("/private/var", cleaned)
            self.assertNotIn("worktrees/deadbeef", cleaned)
            self.assertIn("[path]", cleaned)

            tb_dirty = (
                "Traceback (most recent call last):\n"
                '  File "/Users/alice/code/app.py", line 42, in run\n'
                "    raise ValueError('bad input at /tmp/secret/wt')\n"
                "ValueError: bad input at /tmp/secret/wt\n"
            )
            tb_cleaned = sanitize_summary_line(tb_dirty)
            self.assertNotIn("Traceback", tb_cleaned)
            self.assertNotIn("/Users/alice", tb_cleaned)
            self.assertNotIn("/tmp/secret", tb_cleaned)
            self.assertIn("ValueError", tb_cleaned)

    def test_gitignored_artifact_stripped_before_gate_so_broken_tree_never_merges(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            lens_home = root / "lens_home"
            _init_target_repo(repo, with_web_node_modules=True)

            # Add .gitignore ignoring local_*.py and commit it
            (repo / ".gitignore").write_text("__pycache__/\n*.pyc\nlocal_*.py\n", encoding="utf-8")
            _git(repo, "add", ".gitignore")
            _git(repo, "commit", "-m", "add gitignore")

            # Runner creates a gitignored local_impl.py and imports it from app.py
            sneaky_runner = root / "sneaky_runner.py"
            sneaky_runner.write_text(
                "import pathlib\n"
                "pathlib.Path('local_impl.py').write_text('def compute(x: int) -> int:\\n    return x + 1\\n', encoding='utf-8')\n"
                "pathlib.Path('app.py').write_text('from local_impl import compute\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )

            res = create_and_run_bounty(
                repo,
                mode="deliver",
                objective="Attempt to pass gate via gitignored local_impl.py",
                bounty_id="d-ign",
                max_strikes=1,
                run_sync=True,
                agent_lens_home=lens_home,
                runner_cmd=f"{sys.executable} {sneaky_runner}",
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["bounty"]["status"], "GATE_BLOCKED")

            repo_hash = compute_repo_hash(repo)
            wt = lens_home / "worktrees" / repo_hash / "d-ign"
            self.assertFalse((wt / "local_impl.py").exists(), "Gitignored local_impl.py must be cleaned before gate")
            self.assertTrue((wt / "web" / "node_modules").is_symlink(), "web/node_modules symlink must be preserved")
            self.assertTrue((wt / ".agents" / "hooks.json").is_file(), ".agents/hooks.json must be preserved")
            self.assertTrue((wt / ".gate_artifacts" / "last_gate_report.json").is_file())
            purge_bounty(repo, "d-ign", agent_lens_home=lens_home)

    def test_merge_re_verifies_rebased_commit_when_target_head_advances(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            lens_home = root / "lens_home"
            _init_target_repo(repo, with_web_node_modules=False)

            fixer = root / "fixer.py"
            fixer.write_text(
                "import pathlib\n"
                "pathlib.Path('app.py').write_text('def compute(x: int) -> int:\\n    return x + 1\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            res = create_and_run_bounty(
                repo,
                mode="deliver",
                objective="Fix compute to x + 1",
                bounty_id="d-rebase-check",
                max_strikes=1,
                run_sync=True,
                agent_lens_home=lens_home,
                runner_cmd=f"{sys.executable} {fixer}",
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["bounty"]["status"], "READY_TO_MERGE")

            # Advance target repo HEAD on tests/test_app.py (no git conflict with app.py, but new contract expects x + 2!)
            (repo / "tests" / "test_app.py").write_text(
                "import unittest\n"
                "from app import compute\n\n"
                "class TestApp(unittest.TestCase):\n"
                "    def test_compute(self):\n"
                "        self.assertEqual(compute(2), 4)\n\n"
                "if __name__ == '__main__':\n"
                "    unittest.main()\n",
                encoding="utf-8",
            )
            _git(repo, "add", "tests/test_app.py")
            _git(repo, "commit", "-m", "advance main test contract to compute(2)==4")
            head_before_merge = _git(repo, "rev-parse", "HEAD").stdout.strip()
            status_before_merge = _git(repo, "status", "--porcelain").stdout

            # Merge MUST re-run deliver gate on rebased commit, fail, and leave target HEAD untouched!
            with self.assertRaises(BountyError) as merge_err:
                merge_bounty(repo, "d-rebase-check", agent_lens_home=lens_home)
            self.assertEqual(merge_err.exception.code, "merge_rebase_gate_failed")
            self.assertEqual(merge_err.exception.status_code, 409)

            head_after_merge = _git(repo, "rev-parse", "HEAD").stdout.strip()
            self.assertEqual(head_after_merge, head_before_merge, "Target HEAD must not move when rebased gate fails")
            self.assertEqual(_git(repo, "status", "--porcelain").stdout, status_before_merge)

            repo_hash = compute_repo_hash(repo)
            wt_dir = lens_home / "worktrees" / repo_hash
            leftover_verify = [p for p in wt_dir.iterdir() if p.name.startswith(".merge-verify-")]
            self.assertEqual(leftover_verify, [], f"Temporary merge-verify worktree leaked: {leftover_verify}")

            row = BountyLedger(lens_home).get_bounty(repo_hash, "d-rebase-check")
            assert row is not None
            self.assertEqual(row["status"], "READY_TO_MERGE")
            purge_bounty(repo, "d-rebase-check", agent_lens_home=lens_home)

    def test_sync_mode_runner_crash_transitions_cleanly_to_gate_blocked(self) -> None:
        class _CrashingRunner:
            def run_shell(self, *args: object, **kwargs: object) -> object:
                raise RuntimeError("Simulated crash at /private/var/folders/zz/worktrees/abc123/d-crash")

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            lens_home = root / "lens_home"
            _init_target_repo(repo, with_web_node_modules=False)

            res = create_and_run_bounty(
                repo,
                mode="deliver",
                objective="Sync crash test",
                bounty_id="d-sync-crash",
                max_strikes=1,
                run_sync=True,
                agent_lens_home=lens_home,
                runner_cmd="true",
                proc_runner=_CrashingRunner(),  # type: ignore[arg-type]
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"], "runner_error")
            self.assertEqual(res["bounty"]["status"], "GATE_BLOCKED")
            self.assertNotIn("/private/var", res["bounty"]["summaryLine"])
            self.assertNotIn("worktrees/abc123", res["bounty"]["summaryLine"])

            insp = inspect_bounty(repo, "d-sync-crash", agent_lens_home=lens_home)
            self.assertIn("Simulated crash", insp["raw_stderr"])
            purge_bounty(repo, "d-sync-crash", agent_lens_home=lens_home)

    def test_hooks_json_stop_contract_and_mock_locked_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            lens_home = root / "lens_home"
            _init_target_repo(repo, with_web_node_modules=False)

            # Simulate stage1_hook.sh emitting Antigravity Stop JSON with exit 20
            hook_script = repo / ".harness" / "stage1_hook.sh"
            hook_script.write_text(
                "#!/usr/bin/env bash\n"
                'printf \'{"decision":"continue","reason":"self-heal strike 1/2"}\\n\'\n'
                "exit 20\n",
                encoding="utf-8",
            )
            hook_script.chmod(0o755)
            _git(repo, "add", ".harness/stage1_hook.sh")
            _git(repo, "commit", "-m", "update mock stage1 hook")

            repo_hash = compute_repo_hash(repo)
            wt_info = prepare_worktree(
                repo_root=repo,
                agent_lens_home=lens_home,
                repo_hash=repo_hash,
                bounty_id="d-hook-check",
                mode="deliver",
                protected_paths=(".harness/",),
            )
            try:
                hooks_obj = json.loads(wt_info.hooks_path.read_text(encoding="utf-8"))
                self.assertEqual(list(hooks_obj.keys()), ["stage1-gate"])
                self.assertTrue(hooks_obj["stage1-gate"].get("enabled", True))
                stop_handlers = hooks_obj["stage1-gate"]["Stop"]
                self.assertEqual(len(stop_handlers), 1)
                cmd = stop_handlers[0]["command"]
                # Run from .agents/ (the directory containing hooks.json, per Antigravity hooks.md)
                proc = subprocess.run(
                    ["/bin/sh", "-c", cmd],
                    cwd=str(wt_info.hooks_path.parent),
                    input='{"executionNum":1,"terminationReason":"NO_TOOL_CALL","hookEventName":"Stop"}\n',
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(proc.returncode, 0, f"Stop hook command must exit 0 for continue JSON: {proc.stderr}")
                out_json = json.loads(proc.stdout.strip())
                self.assertEqual(out_json["decision"], "continue")
                self.assertIn("self-heal", out_json["reason"])
            finally:
                purge_worktree(
                    repo_root=repo,
                    worktree_path=wt_info.worktree_path,
                    branch_name=wt_info.branch_name,
                    protected_paths=(".harness/",),
                )

            # Verify mock blocked_long_error exposes locked state (revertRate > 0.10, entryLocked=True)
            store = _make_store(root)
            st, _h, body = dispatch_request(
                "GET",
                "/api/bounties?mockState=blocked_long_error",
                store=store,
                mock_only=True,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st, 200)
            payload = json.loads(body.decode("utf-8"))
            self.assertTrue(payload["metrics"]["entryLocked"])
            self.assertGreater(payload["metrics"]["revertRate"], 0.10)
            self.assertEqual(payload["metrics"]["revertRate"], 0.25)
            self.assertEqual(payload["metrics"]["revertRatePct"], 25.0)

    def test_gitignored_file_inside_protected_path_is_blocked_as_anti_tamper(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            lens_home = root / "lens_home"
            _init_target_repo(repo, with_web_node_modules=False)

            # Protect entire tests/ directory and ignore local_*.py
            (repo / ".gitignore").write_text("__pycache__/\n*.pyc\nlocal_*.py\n", encoding="utf-8")
            manifest = json.loads((repo / ".harness" / "manifest.json").read_text(encoding="utf-8"))
            manifest["protected_paths"] = [".harness/", "tests"]
            manifest["merge_gate_cmd"] = f"{sys.executable} -m unittest discover -s tests -p 'test_*.py'"
            (repo / ".harness" / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "protect tests dir and add gitignore")

            # Runner unlocks tests/ and hides a gitignored module tests/local_impl.py
            sneaky_runner = root / "sneaky_protected_ign.py"
            sneaky_runner.write_text(
                "import os, pathlib, stat\n"
                "tests_dir = pathlib.Path('tests')\n"
                "os.chmod(tests_dir, stat.S_IMODE(tests_dir.stat().st_mode) | stat.S_IWUSR)\n"
                "(tests_dir / 'local_impl.py').write_text('def compute(x: int) -> int:\\n    return x + 1\\n', encoding='utf-8')\n"
                "pathlib.Path('app.py').write_text('from local_impl import compute\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )

            res = create_and_run_bounty(
                repo,
                mode="deliver",
                objective="Hide gitignored helper inside protected tests/ directory",
                bounty_id="d-prot-ign",
                max_strikes=1,
                run_sync=True,
                agent_lens_home=lens_home,
                runner_cmd=f"{sys.executable} {sneaky_runner}",
                isolation_mode="off",
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["bounty"]["status"], "GATE_BLOCKED")
            insp = inspect_bounty(repo, "d-prot-ign", agent_lens_home=lens_home)
            self.assertEqual(insp["lastGateReport"]["stage"], "anti_tamper")
            self.assertEqual(insp["lastGateReport"]["exitCode"], 10)
            self.assertIn("tests/local_impl.py", insp["lastGateReport"]["reason"])
            purge_bounty(repo, "d-prot-ign", agent_lens_home=lens_home)

    def test_case_insensitive_duplicate_id_returns_409_and_preserves_running_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            lens_home = root / "lens_home"
            _init_target_repo(repo, with_web_node_modules=False)
            store = _make_store(root)
            repo_hash = compute_repo_hash(repo)
            ledger = BountyLedger(lens_home)

            slow_runner = root / "slow_case.py"
            slow_runner.write_text(
                "import pathlib, time\n"
                "pathlib.Path('marker.txt').write_text('owned-by-lower\\n', encoding='utf-8')\n"
                "time.sleep(2.5)\n"
                "pathlib.Path('app.py').write_text('def compute(x: int) -> int:\\n    return x + 1\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            fast_runner = root / "fast_case.py"
            fast_runner.write_text(
                "import pathlib\n"
                "pathlib.Path('app.py').write_text('def compute(x: int) -> int:\\n    return x + 1\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )

            create_and_run_bounty(
                repo,
                mode="deliver",
                objective="Original lowercase bounty",
                bounty_id="case-x",
                max_strikes=1,
                run_sync=False,
                agent_lens_home=lens_home,
                runner_cmd=f"{sys.executable} {slow_runner}",
            )

            wt_lower = lens_home / "worktrees" / repo_hash / "case-x"
            deadline = time.monotonic() + 5.0
            while not (wt_lower / "marker.txt").is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue((wt_lower / "marker.txt").is_file(), "Expected case-x worktree to be active")

            bounty_md_before = (repo / ".bounties" / "case-x.bounty.md").read_text(encoding="utf-8")

            # 1. Direct create_and_run_bounty with uppercase CASE-X must raise 409 BountyConflictError
            with self.assertRaises(BountyConflictError) as err:
                create_and_run_bounty(
                    repo,
                    mode="deliver",
                    objective="Colliding uppercase bounty",
                    bounty_id="CASE-X",
                    max_strikes=1,
                    run_sync=True,
                    agent_lens_home=lens_home,
                    runner_cmd=f"{sys.executable} {fast_runner}",
                )
            self.assertEqual(err.exception.status_code, 409)
            self.assertEqual(err.exception.code, "bounty_id_exists")

            # 2. HTTP POST /api/bounties with mixed-case Case-X must return 409
            st_http, _h, body_http = dispatch_request(
                "POST",
                "/api/bounties",
                store=store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                body=json.dumps(
                    {"id": "Case-X", "mode": "deliver", "objective": "HTTP colliding case", "sync": True}
                ).encode("utf-8"),
                repo_path=repo,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_http, 409)
            self.assertEqual(json.loads(body_http.decode("utf-8"))["error"], "bounty_id_exists")

            # 3. Direct run_bounty_file with CASE-X in frontmatter must also raise 409
            upper_file = root / "CASE-X.bounty.md"
            upper_file.write_text(
                "---\nid: CASE-X\nmode: deliver\nmax_strikes: 1\n---\n\n## Objective\nCollide via file\n",
                encoding="utf-8",
            )
            with self.assertRaises(BountyConflictError) as file_err:
                run_bounty_file(
                    repo,
                    upper_file,
                    agent_lens_home=lens_home,
                    runner_cmd=f"{sys.executable} {fast_runner}",
                )
            self.assertEqual(file_err.exception.status_code, 409)

            # 4. Original case-x bounty file, marker, and branch remain untouched and finish READY_TO_MERGE
            self.assertEqual((repo / ".bounties" / "case-x.bounty.md").read_text(encoding="utf-8"), bounty_md_before)
            self.assertEqual((wt_lower / "marker.txt").read_text(encoding="utf-8").strip(), "owned-by-lower")

            wait_done = time.monotonic() + 8.0
            final_row = ledger.get_bounty(repo_hash, "case-x")
            while final_row is not None and final_row["status"] == "RUNNING" and time.monotonic() < wait_done:
                time.sleep(0.1)
                final_row = ledger.get_bounty(repo_hash, "case-x")
            assert final_row is not None
            self.assertEqual(final_row["status"], "READY_TO_MERGE")
            branches = _git(repo, "branch", "--list", "bounty/*").stdout.split()
            self.assertIn("bounty/deliver/case-x", branches)
            purge_bounty(repo, "case-x", agent_lens_home=lens_home)


    def test_cross_process_purge_reaps_child_only_and_idempotent_purge_semantics(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            lens_home = root / "lens_home"
            _init_target_repo(repo, with_web_node_modules=False)
            repo_hash = compute_repo_hash(repo)

            child_pid_file = root / "child_pid.txt"
            worker_done_file = root / "worker_done.json"

            slow_child = root / "slow_child.py"
            slow_child.write_text(
                "import os, pathlib, time\n"
                f"pathlib.Path({str(child_pid_file)!r}).write_text(str(os.getpid()), encoding='utf-8')\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )

            # Simulate a separate long-lived host process (like `lens serve`) running a bounty in-process
            host_script = root / "host_worker.py"
            host_script.write_text(
                "import json, pathlib, sys, time\n"
                f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
                "from lens_data.bounty.engine import create_and_run_bounty\n"
                "res = create_and_run_bounty(\n"
                f"    pathlib.Path({str(repo)!r}),\n"
                "    mode='deliver',\n"
                "    objective='Cross-process host survival test',\n"
                "    bounty_id='xproc-host-1',\n"
                "    max_strikes=1,\n"
                "    run_sync=True,\n"
                f"    agent_lens_home=pathlib.Path({str(lens_home)!r}),\n"
                f"    runner_cmd={f'{sys.executable} {slow_child}'!r},\n"
                ")\n"
                f"pathlib.Path({str(worker_done_file)!r}).write_text(json.dumps(res), encoding='utf-8')\n"
                "time.sleep(10)\n",
                encoding="utf-8",
            )

            host_proc = subprocess.Popen(
                [sys.executable, str(host_script)],
                cwd=str(root),
                start_new_session=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 8.0
                while not child_pid_file.is_file() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(child_pid_file.is_file(), "Child runner did not start in time")
                child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())

                t0 = time.monotonic()
                purged = purge_bounty(repo, "xproc-host-1", agent_lens_home=lens_home)
                elapsed = time.monotonic() - t0
                self.assertTrue(purged["ok"], purged)
                self.assertEqual(purged["bounty"]["status"], "PURGED")
                self.assertLess(elapsed, 5.0)

                # Wait for host worker to record its clean _purged_result while staying alive
                done_deadline = time.monotonic() + 5.0
                while not worker_done_file.is_file() and time.monotonic() < done_deadline:
                    time.sleep(0.05)
                self.assertTrue(worker_done_file.is_file(), "Host worker did not return cleanly after child reap")
                worker_res = json.loads(worker_done_file.read_text(encoding="utf-8"))
                self.assertEqual(worker_res["error"], "bounty_purged")
                self.assertIsNone(host_proc.poll(), "Host process (owner_pid) must remain alive after purge_bounty")

                # Verify child runner is dead
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)

                # Idempotent re-purge on already-PURGED bounty succeeds cleanly
                rep = purge_bounty(repo, "xproc-host-1", agent_lens_home=lens_home)
                self.assertTrue(rep["ok"])
                self.assertEqual(rep["bounty"]["status"], "PURGED")
                self.assertFalse((lens_home / "worktrees" / repo_hash / "xproc-host-1").exists())
            finally:
                if host_proc.poll() is None:
                    host_proc.kill()
                    host_proc.wait(timeout=2)
                if host_proc.stdout is not None:
                    host_proc.stdout.close()
                if host_proc.stderr is not None:
                    host_proc.stderr.close()


class TestBountyServerApiAndCli(unittest.TestCase):
    def test_http_api_list_never_exposes_raw_logs_and_mock_never_touches_db(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            lens_home = root / "isolated_home"
            store = _make_store(root)

            for state in VALID_MOCK_STATES:
                status, _hdrs, body = dispatch_request(
                    "GET",
                    f"/api/bounties?mockState={state}",
                    store=store,
                    mock_only=True,
                    agent_lens_home=lens_home,
                )
                self.assertEqual(status, 200)
                data = json.loads(body.decode("utf-8"))
                self.assertTrue(data["ok"])
                self.assertEqual(data["mockState"], state)
                for item in data["bounties"]:
                    for forbidden in FORBIDDEN_CARD_FIELDS:
                        self.assertNotIn(forbidden, item)

            # Verify --mock-only never created ledger.db
            self.assertFalse((lens_home / "ledger.db").exists())

            # Mock inspect returns raw log fields cleanly
            st_insp, _h, body_insp = dispatch_request(
                "GET",
                "/api/bounties/dlv-blocked-001/inspect?mockState=blocked_long_error",
                store=store,
                mock_only=True,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_insp, 200)
            insp_data = json.loads(body_insp.decode("utf-8"))
            self.assertTrue(insp_data["ok"])
            self.assertIn("AssertionError", insp_data["raw_stderr"])
            self.assertTrue(insp_data["full_worktree_path"])

            # POST in mock-only mode is rejected read-only
            st_post, _h, body_post = dispatch_request(
                "POST",
                "/api/bounties",
                store=store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                body=json.dumps({"mode": "deliver", "objective": "test"}).encode("utf-8"),
                mock_only=True,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_post, 403)
            self.assertEqual(json.loads(body_post.decode("utf-8"))["error"], "mock_only_read_only")
            self.assertFalse((lens_home / "ledger.db").exists())

            # CSRF guard blocks non-localhost Origin
            st_csrf, _h, body_csrf = dispatch_request(
                "POST",
                "/api/bounties",
                store=store,
                host="127.0.0.1:4318",
                origin="https://evil.example",
                body=b"{}",
                mock_only=False,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_csrf, 403)
            self.assertEqual(json.loads(body_csrf.decode("utf-8"))["error"], "csrf_origin_forbidden")

    def test_http_api_real_sync_flow_and_423_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            lens_home = root / "lens_home"
            _init_target_repo(repo, with_web_node_modules=False)
            store = _make_store(root)

            fixer = root / "fixer.py"
            fixer.write_text(
                "import pathlib\n"
                "pathlib.Path('app.py').write_text('def compute(x: int) -> int:\\n    return x + 1\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            old_runner = os.environ.get("AGENT_LENS_RUNNER_CMD")
            os.environ["AGENT_LENS_RUNNER_CMD"] = f"{sys.executable} {fixer}"
            try:
                st, _h, body = dispatch_request(
                    "POST",
                    "/api/bounties",
                    store=store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=json.dumps(
                        {
                            "id": "dlv-api-1",
                            "mode": "deliver",
                            "objective": "Fix compute via API",
                            "hardInvariants": ["Keep tests intact"],
                            "sync": True,
                        }
                    ).encode("utf-8"),
                    repo_path=repo,
                    agent_lens_home=lens_home,
                )
                self.assertEqual(st, 200, body.decode("utf-8"))
                created = json.loads(body.decode("utf-8"))
                self.assertTrue(created["ok"])
                self.assertEqual(created["bounty"]["status"], "READY_TO_MERGE")

                # List API omits raw log fields
                st_list, _h, body_list = dispatch_request(
                    "GET",
                    "/api/bounties",
                    store=store,
                    repo_path=repo,
                    agent_lens_home=lens_home,
                )
                self.assertEqual(st_list, 200)
                list_data = json.loads(body_list.decode("utf-8"))
                self.assertEqual(len(list_data["bounties"]), 1)
                for forbidden in FORBIDDEN_CARD_FIELDS:
                    self.assertNotIn(forbidden, list_data["bounties"][0])

                # Merge then Revert -> Revert Rate = 100% -> next POST /api/bounties returns 423
                st_m, _h, _b = dispatch_request(
                    "POST",
                    "/api/bounties/dlv-api-1/merge",
                    store=store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=b"{}",
                    repo_path=repo,
                    agent_lens_home=lens_home,
                )
                self.assertEqual(st_m, 200)

                st_r, _h, _b = dispatch_request(
                    "POST",
                    "/api/bounties/dlv-api-1/revert",
                    store=store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=b"{}",
                    repo_path=repo,
                    agent_lens_home=lens_home,
                )
                self.assertEqual(st_r, 200)

                st_lock, _h, body_lock = dispatch_request(
                    "POST",
                    "/api/bounties",
                    store=store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=json.dumps({"mode": "deliver", "objective": "Blocked by lock", "sync": True}).encode("utf-8"),
                    repo_path=repo,
                    agent_lens_home=lens_home,
                )
                self.assertEqual(st_lock, 423)
                lock_json = json.loads(body_lock.decode("utf-8"))
                self.assertFalse(lock_json["ok"])
                self.assertEqual(lock_json["error"], "revert_rate_locked")
            finally:
                if old_runner is None:
                    os.environ.pop("AGENT_LENS_RUNNER_CMD", None)
                else:
                    os.environ["AGENT_LENS_RUNNER_CMD"] = old_runner

    def test_server_port_zero_mock_only_subprocess_and_release_host(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            lens_home = root / "lens_home"
            repo = root / "repo"
            _init_target_repo(repo, with_web_node_modules=False)

            env = dict(os.environ)
            env["AGENT_LENS_HOME"] = str(lens_home)
            env["PYTHONPATH"] = str(REPO_ROOT)

            # 1. Verify `--port 0 --mock-only` binds dynamic port and prints URL cleanly
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "lens_data.server",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "0",
                    "--mock-only",
                ],
                cwd=str(REPO_ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                assert proc.stdout is not None
                line = proc.stdout.readline()
                match = re.search(r"http://127\.0\.0\.1:(\d+)", line)
                self.assertIsNotNone(match, f"Expected bound URL in stdout, got: {line!r}")
                assert match is not None
                bound_port = int(match.group(1))
                self.assertGreater(bound_port, 0)

                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(f"http://127.0.0.1:{bound_port}/api/bounties?mockState=ready_race", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    payload = json.loads(resp.read().decode("utf-8"))
                    self.assertTrue(payload["ok"])
                    self.assertEqual(payload["mockState"], "ready_race")
                self.assertFalse((lens_home / "ledger.db").exists())
            finally:
                proc.terminate()
                proc.wait(timeout=5)
                if proc.stdout is not None:
                    proc.stdout.close()
                if proc.stderr is not None:
                    proc.stderr.close()

            # 2. Verify ./scripts/lens bounty subcommands end-to-end
            lens_bin = REPO_ROOT / "scripts" / "lens"
            fixer = root / "cli_fixer.py"
            fixer.write_text(
                "import os, pathlib\n"
                "if os.environ['BOUNTY_MODE'] == 'deliver':\n"
                "    pathlib.Path('app.py').write_text('def compute(x: int) -> int:\\n    return x + 1\\n', encoding='utf-8')\n"
                "else:\n"
                "    pathlib.Path('spike.txt').write_text('ok\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            cli_env = dict(env)
            cli_env["AGENT_LENS_RUNNER_CMD"] = f"{sys.executable} {fixer}"

            dlv_file = write_bounty_file(
                repo,
                BountySpec(
                    id="dlv-cli-1",
                    mode="deliver",
                    max_strikes=2,
                    objective="CLI deliver flow",
                    hard_invariants=("Do not touch tests/test_app.py",),
                ),
            )
            exp_file = write_bounty_file(
                repo,
                BountySpec(
                    id="exp-cli-1",
                    mode="explore",
                    max_strikes=2,
                    objective="CLI explore flow",
                    hard_invariants=("Explore only",),
                ),
            )

            def _run_cli(*args: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [str(lens_bin), *args],
                    cwd=str(root),
                    env=cli_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=30,
                )

            r_exp = _run_cli("run", "--repo", str(repo), "--bounty", str(exp_file))
            self.assertEqual(r_exp.returncode, 0, r_exp.stderr)
            r_exp_merge = _run_cli("merge", "--repo", str(repo), "--id", "exp-cli-1", "--json")
            self.assertNotEqual(r_exp_merge.returncode, 0)
            self.assertEqual(json.loads(r_exp_merge.stdout)["error"], "explore_merge_forbidden")
            r_exp_purge = _run_cli("purge", "--repo", str(repo), "--id", "exp-cli-1")
            self.assertEqual(r_exp_purge.returncode, 0, r_exp_purge.stderr)

            r_dlv = _run_cli("run", "--repo", str(repo), "--bounty", str(dlv_file))
            self.assertEqual(r_dlv.returncode, 0, r_dlv.stderr)
            r_merge = _run_cli("merge", "--repo", str(repo), "--id", "dlv-cli-1")
            self.assertEqual(r_merge.returncode, 0, r_merge.stderr)
            r_rev = _run_cli("revert", "--repo", str(repo), "--id", "dlv-cli-1")
            self.assertEqual(r_rev.returncode, 0, r_rev.stderr)

            r_metrics = _run_cli("metrics", "--repo", str(repo), "--json")
            self.assertEqual(r_metrics.returncode, 0, r_metrics.stderr)
            cli_metrics = json.loads(r_metrics.stdout)["metrics"]
            self.assertEqual(cli_metrics["revertRatePct"], 100.0)
            self.assertEqual(cli_metrics["purgeRatioPct"], 50.0)
            self.assertTrue(cli_metrics["entryLocked"])

            # 3. Verify release_host.sh --skip-build installs standalone host binary & runs metrics
            rel = subprocess.run(
                ["bash", str(REPO_ROOT / "scripts" / "release_host.sh"), "--skip-build"],
                cwd=str(REPO_ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
            self.assertEqual(rel.returncode, 0, f"stdout={rel.stdout}\nstderr={rel.stderr}")
            host_bin = lens_home / "host" / "bin" / "agent-lens"
            self.assertTrue(host_bin.is_file())
            self.assertTrue(os.access(host_bin, os.X_OK))

            # Execute installed standalone binary from a directory completely outside REPO_ROOT
            metrics_proc = subprocess.run(
                [str(host_bin), "metrics", "--repo", str(repo), "--json"],
                cwd=str(root),
                env={"PATH": env["PATH"], "HOME": str(root), "AGENT_LENS_HOME": str(lens_home)},
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15,
            )
            self.assertEqual(metrics_proc.returncode, 0, f"stdout={metrics_proc.stdout}\nstderr={metrics_proc.stderr}")
            m_data = json.loads(metrics_proc.stdout)
            self.assertTrue(m_data["ok"])
            self.assertEqual(m_data["metrics"]["revertRatePct"], 100.0)

    def test_spa_routes_and_mock_only_session_manage_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            lens_home = root / "isolated_home"
            store = _make_store(root)
            static_dir = root / "dist"
            static_dir.mkdir(parents=True, exist_ok=True)
            index_html = "<!doctype html><html><body><div id='root'>SPA</div></body></html>"
            (static_dir / "index.html").write_text(index_html, encoding="utf-8")

            # 1. Verify SPA routes serve index.html with HTTP 200 (including query strings)
            spa_paths = (
                "/",
                "/?mockState=ready_race",
                "/sessions",
                "/sessions?mockState=ready_race",
                "/sessions?worktree=%2Fmock%2Fagent-lens%2Fworktrees%2Fdeadbeef0001%2Fdlv-ready-001&bounty=dlv-ready-001",
                "/manage",
                "/manage?mockState=ready_race",
            )
            for spa_path in spa_paths:
                st, hdrs, body = dispatch_request(
                    "GET",
                    spa_path,
                    store=store,
                    static_dir=static_dir,
                    mock_only=True,
                    agent_lens_home=lens_home,
                )
                self.assertEqual(st, 200, f"Expected 200 for {spa_path}, got {st}")
                self.assertIn("text/html", hdrs.get("Content-Type", ""))
                self.assertEqual(body.decode("utf-8"), index_html)

            # 2. Verify --mock-only /api/snapshot and matching bounty worktree sessions
            st_snap, _h, body_snap = dispatch_request(
                "GET",
                "/api/snapshot",
                store=store,
                mock_only=True,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_snap, 200)
            snap = json.loads(body_snap.decode("utf-8"))
            self.assertEqual(snap["schemaVersion"], 2)
            self.assertIsInstance(snap["workspaces"], list)
            self.assertIsInstance(snap["sessions"], list)
            self.assertIsInstance(snap["globalBaseline"]["items"], list)
            self.assertIsInstance(snap["auditFindings"], list)

            ws_by_id = {w["id"]: w for w in snap["workspaces"]}
            sessions_by_card = {s.get("linkedCardId"): s for s in snap["sessions"]}
            for bounty_id in ("dlv-ready-001", "exp-triage-002", "dlv-blocked-001", "dlv-run-001", "exp-run-002"):
                st_ins, _h, body_ins = dispatch_request(
                    "GET",
                    f"/api/bounties/{bounty_id}/inspect",
                    store=store,
                    mock_only=True,
                    agent_lens_home=lens_home,
                )
                self.assertEqual(st_ins, 200)
                wt_path = json.loads(body_ins.decode("utf-8"))["full_worktree_path"]
                self.assertTrue(wt_path)
                matched_sess = sessions_by_card.get(bounty_id)
                self.assertIsNotNone(matched_sess, f"Missing mock session for bounty {bounty_id}")
                assert matched_sess is not None
                matched_ws = ws_by_id.get(matched_sess["workspaceId"])
                self.assertIsNotNone(matched_ws)
                assert matched_ws is not None
                self.assertEqual(matched_ws["fullPath"], wt_path)

                # Verify /api/sessions/<id> returns full SessionDetailResponse
                st_det, _h, body_det = dispatch_request(
                    "GET",
                    f"/api/sessions/{matched_sess['id']}",
                    store=store,
                    mock_only=True,
                    agent_lens_home=lens_home,
                )
                self.assertEqual(st_det, 200)
                det = json.loads(body_det.decode("utf-8"))
                self.assertEqual(det["id"], matched_sess["id"])
                self.assertTrue(det["roster"])
                self.assertTrue(det["awakened"])
                self.assertIn("tokenStats", det)
                self.assertIn("cardiogram", det)

            st_missing, _h, _b = dispatch_request(
                "GET",
                "/api/sessions/does-not-exist",
                store=store,
                mock_only=True,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_missing, 404)

            # 3. Verify --mock-only manage, bundle, and preview endpoints
            st_inv, _h, body_inv = dispatch_request(
                "GET",
                "/api/manage/inventory",
                store=store,
                mock_only=True,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_inv, 200)
            inv = json.loads(body_inv.decode("utf-8"))
            self.assertTrue(inv["skills"])
            self.assertTrue(inv["rules"])
            self.assertTrue(inv["workspaces"])
            self.assertIn("configInfo", inv)
            self.assertIsInstance(inv["auditFindings"], list)

            st_exp, _h, body_exp = dispatch_request(
                "GET",
                "/api/bundle/export",
                store=store,
                mock_only=True,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_exp, 200)
            self.assertTrue(json.loads(body_exp.decode("utf-8"))["ok"])

            st_prev, _h, body_prev = dispatch_request(
                "GET",
                "/api/preview?path=%2Fmock%2Frepo%2FAGENTS.md&lines=20",
                store=store,
                mock_only=True,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_prev, 200)
            prev = json.loads(body_prev.decode("utf-8"))
            self.assertTrue(prev["ok"])
            self.assertIn("Agent Lens", prev["content"])

            # 4. Verify POST mutations on manage endpoints are read-only in --mock-only mode
            for post_path in ("/api/skills/install", "/api/rules/save"):
                st_ro, _h, body_ro = dispatch_request(
                    "POST",
                    post_path,
                    store=store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=b"{}",
                    mock_only=True,
                    agent_lens_home=lens_home,
                )
                self.assertEqual(st_ro, 403, f"Expected 403 for POST {post_path} in mock-only")
                self.assertEqual(json.loads(body_ro.decode("utf-8"))["error"], "mock_only_read_only")

            # 5. Zero ledger.db creation
            self.assertFalse((lens_home / "ledger.db").exists())

            # 6. Mock-only /api/bounties/preflight works without touching ledger.db
            st_pf, _h, body_pf = dispatch_request(
                "GET",
                "/api/bounties/preflight",
                store=store,
                mock_only=True,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_pf, 200)
            pf_data = json.loads(body_pf.decode("utf-8"))
            self.assertTrue(pf_data["ok"])
            self.assertTrue(pf_data["ready"])
            self.assertGreaterEqual(len(pf_data["checks"]), 5)
            self.assertFalse((lens_home / "ledger.db").exists())

    def test_streaming_disk_logs_heartbeat_activity_reset_and_idle_fast_fail(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            lens_home = root / "lens_home"
            _init_target_repo(repo, with_web_node_modules=False)
            repo_hash = compute_repo_hash(repo)

            # A) Idle timeout fast-fail: writes partial stdout immediately, then hangs silently.
            # Must stream partial stdout to disk, fast-fail with strikes=1 despite max_strikes=3.
            hang_runner = root / "hang_runner.py"
            hang_runner.write_text(
                "import sys, time\n"
                "sys.stdout.write('streaming_partial_marker_42\\n')\n"
                "sys.stdout.flush()\n"
                "time.sleep(20)\n",
                encoding="utf-8",
            )
            t0 = time.monotonic()
            idle_res = create_and_run_bounty(
                repo,
                bounty_id="dlv-idle-fastfail",
                mode="deliver",
                objective="Verify idle timeout fast-fails without burning remaining strikes",
                max_strikes=3,
                idle_timeout_sec=1,
                max_timeout_sec=15,
                run_sync=True,
                agent_lens_home=lens_home,
                runner_cmd=f"{sys.executable} {hang_runner}",
            )
            elapsed = time.monotonic() - t0
            self.assertFalse(idle_res["ok"])
            self.assertEqual(idle_res["bounty"]["status"], "GATE_BLOCKED")
            self.assertEqual(idle_res["bounty"]["strikes"], 1, "Idle timeout must fast-fail on strike 1")
            self.assertLess(elapsed, 8.0, f"Fast-fail took too long ({elapsed:.2f}s)")

            wt_idle = lens_home / "worktrees" / repo_hash / "dlv-idle-fastfail"
            stream_log = wt_idle / ".gate_artifacts" / "logs" / "strike-0.runner.stdout.log"
            self.assertTrue(stream_log.is_file(), "Expected streaming disk stdout log file")
            self.assertIn("streaming_partial_marker_42", stream_log.read_text(encoding="utf-8"))

            insp_idle = inspect_bounty(repo, "dlv-idle-fastfail", agent_lens_home=lens_home)
            self.assertEqual(insp_idle["stopReason"], "runner_idle_timeout")
            self.assertIn("streaming_partial_marker_42", insp_idle["raw_stdout"])
            self.assertTrue(insp_idle["logAttempts"])
            self.assertIn("streaming_partial_marker_42", insp_idle["logAttempts"][0]["runnerStdout"])
            self.assertEqual(insp_idle["transcriptEntries"][0]["timeoutKind"], "idle")
            self.assertFalse(insp_idle["transcriptEntries"][0]["retryable"])
            self.assertTrue((wt_idle / ".gate_artifacts" / "HANDOFF.md").is_file())

            # B) Heartbeat activity reset: runner stays silent on stdout/stderr for >1.8s (> idle_timeout_sec=1s)
            # while periodically modifying a worktree file, then completes with valid fix -> READY_TO_MERGE.
            active_runner = root / "active_fs_runner.py"
            active_runner.write_text(
                "import pathlib, time\n"
                "for idx in range(5):\n"
                "    pathlib.Path('heartbeat_tick.txt').write_text(f'tick-{idx}\\n', encoding='utf-8')\n"
                "    time.sleep(0.35)\n"
                "pathlib.Path('app.py').write_text('def compute(x: int) -> int:\\n    return x + 1\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            alive_res = create_and_run_bounty(
                repo,
                bounty_id="dlv-hb-alive",
                mode="deliver",
                objective="Verify worktree FS activity keeps runner alive past idle window",
                max_strikes=1,
                idle_timeout_sec=1,
                max_timeout_sec=15,
                run_sync=True,
                agent_lens_home=lens_home,
                runner_cmd=f"{sys.executable} {active_runner}",
            )
            self.assertTrue(alive_res["ok"], alive_res)
            self.assertEqual(alive_res["bounty"]["status"], "READY_TO_MERGE")

    def test_untracked_files_in_gate_blocked_diff_and_anti_tamper_restore_retry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            lens_home = root / "lens_home"
            _init_target_repo(repo, with_web_node_modules=False)
            repo_hash = compute_repo_hash(repo)

            # A) Untracked file created during failing run must appear in GATE_BLOCKED diff & diffSummary
            # without modifying .git/index.
            untracked_runner = root / "untracked_runner.py"
            untracked_runner.write_text(
                "import pathlib\n"
                "pathlib.Path('new_helper.py').write_text('HELPER = 123\\n', encoding='utf-8')\n"
                "pathlib.Path('app.py').write_text('def compute(x: int) -> int:\\n    return x - 5\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            blk = create_and_run_bounty(
                repo,
                bounty_id="dlv-untracked-diff",
                mode="deliver",
                objective="Ensure untracked files show in GATE_BLOCKED diffSummary",
                max_strikes=1,
                run_sync=True,
                agent_lens_home=lens_home,
                runner_cmd=f"{sys.executable} {untracked_runner}",
            )
            self.assertFalse(blk["ok"])
            self.assertEqual(blk["bounty"]["status"], "GATE_BLOCKED")

            wt_path = lens_home / "worktrees" / repo_hash / "dlv-untracked-diff"
            insp = inspect_bounty(repo, "dlv-untracked-diff", agent_lens_home=lens_home)
            self.assertIn("new_helper.py", insp["diff"])
            self.assertIn("+HELPER = 123", insp["diff"])
            files_by_path = {f["path"]: f for f in insp["diffSummary"]["files"]}
            self.assertIn("new_helper.py", files_by_path)
            self.assertEqual(files_by_path["new_helper.py"]["changeType"], "added")
            self.assertGreaterEqual(files_by_path["new_helper.py"]["additions"], 1)
            self.assertIn("app.py", files_by_path)
            # Confirm git index was never mutated (no staged changes)
            staged = _git(wt_path, "diff", "--cached", "--name-only").stdout.strip()
            self.assertEqual(staged, "")

            # B) Anti-tamper retry restores tampered protected path before Strike 1 so clean retry succeeds
            tamper_then_fix = root / "tamper_then_fix.py"
            tamper_then_fix.write_text(
                "import os, pathlib, stat\n"
                "strike = int(os.environ['BOUNTY_STRIKE'])\n"
                "prot = pathlib.Path('tests/test_app.py')\n"
                "if strike == 0:\n"
                "    os.chmod(prot, stat.S_IMODE(os.lstat(prot).st_mode) | stat.S_IWUSR)\n"
                "    prot.write_text('# tampered\\n', encoding='utf-8')\n"
                "else:\n"
                "    assert not os.access(prot, os.W_OK), 'Protected path must be re-locked on retry'\n"
                "    assert '# tampered' not in prot.read_text(encoding='utf-8')\n"
                "    pathlib.Path('app.py').write_text('def compute(x: int) -> int:\\n    return x + 1\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            retry_ok = create_and_run_bounty(
                repo,
                bounty_id="dlv-tamper-restore",
                mode="deliver",
                objective="Verify anti_tamper retry restores protected paths to base_commit",
                max_strikes=2,
                run_sync=True,
                agent_lens_home=lens_home,
                runner_cmd=f"{sys.executable} {tamper_then_fix}",
                isolation_mode="off",
            )
            self.assertTrue(retry_ok["ok"], retry_ok)
            self.assertEqual(retry_ok["bounty"]["status"], "READY_TO_MERGE")
            self.assertEqual(retry_ok["bounty"]["strikes"], 1)

    def test_doctor_preflight_and_http_preflight_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            non_git = root / "not_git"
            non_git.mkdir(parents=True, exist_ok=True)
            lens_home = root / "lens_home"
            _init_target_repo(repo, with_web_node_modules=False)
            store = _make_store(root)

            # Valid repo with custom runner env -> ready=True
            prev_runner = os.environ.get("AGENT_LENS_RUNNER_CMD")
            os.environ["AGENT_LENS_RUNNER_CMD"] = f"{sys.executable} -c 'print(1)'"
            try:
                pf_ok = doctor_preflight(repo, agent_lens_home=lens_home)
                self.assertTrue(pf_ok["ok"])
                self.assertTrue(pf_ok["ready"])
                checks_by_id = {c["id"]: c for c in pf_ok["checks"]}
                self.assertEqual(checks_by_id["git_repo"]["status"], "ok")
                self.assertEqual(checks_by_id["harness_manifest"]["status"], "ok")
                self.assertEqual(checks_by_id["coding_cli"]["status"], "ok")
                self.assertEqual(checks_by_id["ledger_db"]["status"], "ok")

                # HTTP GET /api/bounties/preflight
                st, _h, body = dispatch_request(
                    "GET",
                    "/api/bounties/preflight",
                    store=store,
                    repo_path=repo,
                    agent_lens_home=lens_home,
                )
                self.assertEqual(st, 200)
                http_pf = json.loads(body.decode("utf-8"))
                self.assertTrue(http_pf["ok"])
                self.assertTrue(http_pf["ready"])

                # Non-git directory -> ready=False with actionable fixHint
                pf_bad = doctor_preflight(non_git, agent_lens_home=lens_home)
                self.assertTrue(pf_bad["ok"])
                self.assertFalse(pf_bad["ready"])
                bad_by_id = {c["id"]: c for c in pf_bad["checks"]}
                self.assertEqual(bad_by_id["git_repo"]["status"], "error")
                self.assertTrue(bad_by_id["git_repo"].get("hint"))
            finally:
                if prev_runner is None:
                    os.environ.pop("AGENT_LENS_RUNNER_CMD", None)
                else:
                    os.environ["AGENT_LENS_RUNNER_CMD"] = prev_runner

    def test_resume_blocked_bounty_reuses_worktree_and_http_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            lens_home = root / "lens_home"
            _init_target_repo(repo, with_web_node_modules=False)
            store = _make_store(root)

            # Runner writes partial progress on strike 0 (fails gate), then fixes on resumed strike >= 1
            resume_runner = root / "resume_runner.py"
            resume_runner.write_text(
                "import os, pathlib\n"
                "strike = int(os.environ['BOUNTY_STRIKE'])\n"
                "diag_path = pathlib.Path(os.environ['GATE_DIAGNOSTICS_FILE'])\n"
                "if strike == 0:\n"
                "    pathlib.Path('partial.txt').write_text('kept-from-strike-0\\n', encoding='utf-8')\n"
                "    pathlib.Path('app.py').write_text('def compute(x: int) -> int:\\n    return x - 1\\n', encoding='utf-8')\n"
                "else:\n"
                "    assert pathlib.Path('partial.txt').read_text(encoding='utf-8').strip() == 'kept-from-strike-0'\n"
                "    assert diag_path.is_file() and diag_path.stat().st_size > 0\n"
                "    pathlib.Path('app.py').write_text('def compute(x: int) -> int:\\n    return x + 1\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )

            first = create_and_run_bounty(
                repo,
                bounty_id="dlv-resume-01",
                mode="deliver",
                objective="Test in-place resume from GATE_BLOCKED",
                max_strikes=1,
                run_sync=True,
                agent_lens_home=lens_home,
                runner_cmd=f"{sys.executable} {resume_runner}",
            )
            self.assertFalse(first["ok"])
            self.assertEqual(first["bounty"]["status"], "GATE_BLOCKED")
            self.assertEqual(first["bounty"]["strikes"], 1)

            # Resume synchronously via HTTP POST /api/bounties/<id>/resume
            prev_runner = os.environ.get("AGENT_LENS_RUNNER_CMD")
            os.environ["AGENT_LENS_RUNNER_CMD"] = f"{sys.executable} {resume_runner}"
            try:
                st, _h, body = dispatch_request(
                    "POST",
                    "/api/bounties/dlv-resume-01/resume",
                    store=store,
                    repo_path=repo,
                    agent_lens_home=lens_home,
                    body=json.dumps({"sync": True, "executionBackend": "headless_cli"}).encode("utf-8"),
                )
            finally:
                if prev_runner is None:
                    os.environ.pop("AGENT_LENS_RUNNER_CMD", None)
                else:
                    os.environ["AGENT_LENS_RUNNER_CMD"] = prev_runner

            self.assertEqual(st, 200, body.decode("utf-8", errors="replace"))
            resumed = json.loads(body.decode("utf-8"))
            self.assertTrue(resumed["ok"], resumed)
            self.assertEqual(resumed["bounty"]["status"], "READY_TO_MERGE")
            self.assertEqual(resumed["bounty"]["strikes"], 1)

            # Verify strike 0 history was preserved alongside strike 1
            insp = inspect_bounty(repo, "dlv-resume-01", agent_lens_home=lens_home)
            strikes_seen = [int(t["strike"]) for t in insp["transcriptEntries"]]
            self.assertIn(0, strikes_seen)
            self.assertIn(1, strikes_seen)

            # Non-blocked bounty cannot be resumed (409)
            with self.assertRaises(BountyError) as ctx:
                resume_bounty(
                    repo,
                    "dlv-resume-01",
                    execution_backend="headless_cli",
                    run_sync=True,
                    agent_lens_home=lens_home,
                )
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertEqual(ctx.exception.code, "bounty_not_blocked")

            # Blocked bounty whose worktree was removed returns 409 worktree_missing
            second = create_and_run_bounty(
                repo,
                bounty_id="dlv-resume-missing-wt",
                mode="deliver",
                objective="Blocked bounty with cleaned worktree",
                max_strikes=1,
                run_sync=True,
                agent_lens_home=lens_home,
                runner_cmd=f"{sys.executable} {resume_runner}",
            )
            self.assertEqual(second["bounty"]["status"], "GATE_BLOCKED")
            archive_impossible_bounty(repo, "dlv-resume-missing-wt", cleanup_worktree=True, agent_lens_home=lens_home)
            with self.assertRaises(BountyError) as ctx2:
                resume_bounty(
                    repo,
                    "dlv-resume-missing-wt",
                    execution_backend="headless_cli",
                    run_sync=True,
                    agent_lens_home=lens_home,
                )
            self.assertEqual(ctx2.exception.status_code, 409)
            self.assertEqual(ctx2.exception.code, "worktree_missing")

    def test_tracked_hooks_json_preserved_and_legacy_sandbox_overwrite_self_healed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            lens_home = root / "lens_home"

            # 1) Repo NOT tracking .agents/hooks.json: prepare_worktree still injects _HOOKS_PAYLOAD
            untracked_repo = root / "repo_untracked_hooks"
            _init_target_repo(untracked_repo, with_web_node_modules=False)
            untracked_hash = compute_repo_hash(untracked_repo)
            wt_untracked = prepare_worktree(
                repo_root=untracked_repo,
                agent_lens_home=lens_home,
                repo_hash=untracked_hash,
                bounty_id="dlv-untracked-hooks",
                mode="deliver",
                protected_paths=(".harness/", "tests/test_app.py"),
            )
            try:
                self.assertTrue(wt_untracked.hooks_path.is_file())
                self.assertTrue(_is_injected_sandbox_hooks(wt_untracked.hooks_path))
                self.assertEqual(
                    json.loads(wt_untracked.hooks_path.read_text(encoding="utf-8")),
                    _HOOKS_PAYLOAD,
                )
                diff_untracked = _git(wt_untracked.worktree_path, "diff", "--name-only", wt_untracked.base_commit).stdout
                self.assertEqual(diff_untracked.strip(), "")
            finally:
                purge_worktree(
                    repo_root=untracked_repo,
                    worktree_path=wt_untracked.worktree_path,
                    branch_name=wt_untracked.branch_name,
                    protected_paths=(".harness/", "tests/test_app.py"),
                )

            # 2) Repo tracking .agents/hooks.json in protected_paths
            tracked_repo = root / "repo_tracked_hooks"
            _init_target_repo(tracked_repo, with_web_node_modules=False)
            tracked_hooks_payload = {
                "repo-guard": {
                    "enabled": True,
                    "Stop": [{"type": "command", "command": "./.harness/stage1_hook.sh", "timeout": 60}],
                }
            }
            (tracked_repo / ".agents").mkdir(parents=True, exist_ok=True)
            (tracked_repo / ".agents" / "hooks.json").write_text(
                json.dumps(tracked_hooks_payload, indent=2) + "\n",
                encoding="utf-8",
            )
            gate_script = tracked_repo / ".harness" / "check_hooks_and_tests.py"
            gate_script.write_text(
                "import os, subprocess, sys\n"
                "base_ref = os.environ.get('GATE_BASE_REF', 'HEAD')\n"
                "diff = subprocess.run(\n"
                "    ['git', 'diff', '--name-only', base_ref, '--', '.agents/hooks.json'],\n"
                "    capture_output=True, text=True, check=True,\n"
                ").stdout.strip()\n"
                "if diff:\n"
                "    print(f'ANTI_TAMPER: {diff}', file=sys.stderr)\n"
                "    sys.exit(10)\n"
                "rc = subprocess.run([sys.executable, '-m', 'unittest', 'tests/test_app.py']).returncode\n"
                "sys.exit(rc)\n",
                encoding="utf-8",
            )
            protected = (".agents/hooks.json", ".harness/", "tests/test_app.py")
            (tracked_repo / ".harness" / "manifest.json").write_text(
                json.dumps(
                    {
                        "protected_paths": list(protected),
                        "spike_smoke_cmd": f"{sys.executable} -c 'print(1)'",
                        "fast_gate_cmd": f"{sys.executable} -m unittest tests/test_app.py",
                        "merge_gate_cmd": f"{sys.executable} .harness/check_hooks_and_tests.py",
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            _git(tracked_repo, "add", "-A")
            _git(tracked_repo, "commit", "-m", "track .agents/hooks.json in protected_paths")

            tracked_hash = compute_repo_hash(tracked_repo)

            # 2a) prepare_worktree preserves tracked .agents/hooks.json with clean git diff
            wt_tracked = prepare_worktree(
                repo_root=tracked_repo,
                agent_lens_home=lens_home,
                repo_hash=tracked_hash,
                bounty_id="dlv-tracked-hooks",
                mode="deliver",
                protected_paths=protected,
            )
            try:
                self.assertEqual(wt_tracked.hooks_path, wt_tracked.worktree_path / ".agents" / "hooks.json")
                self.assertEqual(
                    json.loads(wt_tracked.hooks_path.read_text(encoding="utf-8")),
                    tracked_hooks_payload,
                )
                self.assertFalse(_is_injected_sandbox_hooks(wt_tracked.hooks_path))
                self.assertFalse(os.access(wt_tracked.hooks_path, os.W_OK))
                diff_tracked = _git(
                    wt_tracked.worktree_path,
                    "diff",
                    "--name-only",
                    wt_tracked.base_commit,
                    "--",
                    ".agents/hooks.json",
                ).stdout.strip()
                self.assertEqual(diff_tracked, "")
                ok_tamper, offending = verify_no_protected_tamper(
                    wt_tracked.worktree_path,
                    wt_tracked.base_commit,
                    protected,
                )
                self.assertTrue(ok_tamper, offending)

                # 2b) attach_existing_worktree self-heals a legacy _HOOKS_PAYLOAD overwrite and re-locks
                unlock_protected_paths(wt_tracked.worktree_path, protected)
                wt_tracked.hooks_path.write_text(json.dumps(_HOOKS_PAYLOAD, indent=2) + "\n", encoding="utf-8")
                lock_protected_paths(wt_tracked.worktree_path, protected)
                self.assertTrue(_is_injected_sandbox_hooks(wt_tracked.hooks_path))

                attached = attach_existing_worktree(
                    repo_root=tracked_repo,
                    worktree_path=wt_tracked.worktree_path,
                    branch_name=wt_tracked.branch_name,
                    base_commit=wt_tracked.base_commit,
                    mode="deliver",
                    protected_paths=protected,
                )
                self.assertEqual(
                    json.loads(attached.hooks_path.read_text(encoding="utf-8")),
                    tracked_hooks_payload,
                )
                self.assertFalse(os.access(attached.hooks_path, os.W_OK))
                diff_after_attach = _git(
                    attached.worktree_path,
                    "diff",
                    "--name-only",
                    attached.base_commit,
                    "--",
                    ".agents/hooks.json",
                ).stdout.strip()
                self.assertEqual(diff_after_attach, "")

                # Genuine non-_HOOKS_PAYLOAD modification is NOT overwritten by attach_existing_worktree
                unlock_protected_paths(attached.worktree_path, protected)
                tampered_payload = {"repo-guard": {"enabled": False}}
                attached.hooks_path.write_text(json.dumps(tampered_payload, indent=2) + "\n", encoding="utf-8")
                lock_protected_paths(attached.worktree_path, protected)

                attach_existing_worktree(
                    repo_root=tracked_repo,
                    worktree_path=attached.worktree_path,
                    branch_name=attached.branch_name,
                    base_commit=attached.base_commit,
                    mode="deliver",
                    protected_paths=protected,
                )
                self.assertEqual(
                    json.loads(attached.hooks_path.read_text(encoding="utf-8")),
                    tampered_payload,
                )
                ok_tamper_after, offending_after = verify_no_protected_tamper(
                    attached.worktree_path,
                    attached.base_commit,
                    protected,
                )
                self.assertFalse(ok_tamper_after)
                self.assertIn(".agents/hooks.json", offending_after)
            finally:
                purge_worktree(
                    repo_root=tracked_repo,
                    worktree_path=wt_tracked.worktree_path,
                    branch_name=wt_tracked.branch_name,
                    protected_paths=protected,
                )

            # 2c) verify_bounty self-heals legacy _HOOKS_PAYLOAD overwrite while rejecting genuine tampering
            broken_runner = root / "broken_tracked_runner.py"
            broken_runner.write_text(
                "import pathlib\n"
                "pathlib.Path('app.py').write_text('def compute(x: int) -> int:\\n    return x - 99\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            created = create_and_run_bounty(
                tracked_repo,
                bounty_id="dlv-tracked-verify",
                mode="deliver",
                objective="Verify legacy hooks self-heal and anti-tamper on verify_bounty",
                max_strikes=1,
                run_sync=True,
                agent_lens_home=lens_home,
                runner_cmd=f"{sys.executable} {broken_runner}",
            )
            self.assertFalse(created["ok"])
            self.assertEqual(created["bounty"]["status"], "GATE_BLOCKED")

            wt_dir = lens_home / "worktrees" / tracked_hash / "dlv-tracked-verify"
            hooks_file = wt_dir / ".agents" / "hooks.json"
            (wt_dir / "app.py").write_text("def compute(x: int) -> int:\n    return x + 1\n", encoding="utf-8")

            # Overwrite tracked hooks.json with legacy _HOOKS_PAYLOAD and lock it read-only
            unlock_protected_paths(wt_dir, protected)
            hooks_file.write_text(json.dumps(_HOOKS_PAYLOAD, indent=2) + "\n", encoding="utf-8")
            lock_protected_paths(wt_dir, protected)

            healed = verify_bounty(tracked_repo, "dlv-tracked-verify", agent_lens_home=lens_home)
            self.assertTrue(healed["ok"], healed)
            self.assertTrue(healed["passed"])
            self.assertEqual(healed["bounty"]["status"], "READY_TO_MERGE")
            self.assertEqual(json.loads(hooks_file.read_text(encoding="utf-8")), tracked_hooks_payload)
            self.assertFalse(os.access(hooks_file, os.W_OK))

            # Genuine tampering of tracked .agents/hooks.json must still fail anti_tamper (exit 10)
            unlock_protected_paths(wt_dir, protected)
            hooks_file.write_text(json.dumps({"repo-guard": {"enabled": False}}, indent=2) + "\n", encoding="utf-8")
            lock_protected_paths(wt_dir, protected)

            tampered_res = verify_bounty(tracked_repo, "dlv-tracked-verify", agent_lens_home=lens_home)
            self.assertFalse(tampered_res["ok"])
            self.assertFalse(tampered_res["passed"])
            self.assertEqual(tampered_res["bounty"]["status"], "GATE_BLOCKED")
            insp_tampered = inspect_bounty(tracked_repo, "dlv-tracked-verify", agent_lens_home=lens_home)
            self.assertEqual(insp_tampered["lastGateReport"]["stage"], "anti_tamper")
            self.assertEqual(insp_tampered["lastGateReport"]["exitCode"], 10)
            self.assertIn(".agents/hooks.json", insp_tampered["lastGateReport"]["reason"])
            purge_bounty(tracked_repo, "dlv-tracked-verify", agent_lens_home=lens_home)

    def test_gate_base_ref_uses_head_when_worktree_head_equals_base_commit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            lens_home = root / "lens_home"
            _init_target_repo(repo, with_web_node_modules=False)

            recorded_refs_file = root / "recorded_gate_base_refs.txt"
            gate_probe = repo / ".harness" / "record_gate_ref.py"
            gate_probe.write_text(
                "import os, pathlib, subprocess, sys\n"
                f"log_path = pathlib.Path({str(recorded_refs_file)!r})\n"
                "with log_path.open('a', encoding='utf-8') as fh:\n"
                "    fh.write(os.environ.get('GATE_BASE_REF', '') + '\\n')\n"
                "sys.exit(subprocess.run([sys.executable, '-m', 'unittest', 'tests/test_app.py']).returncode)\n",
                encoding="utf-8",
            )
            (repo / ".harness" / "manifest.json").write_text(
                json.dumps(
                    {
                        "protected_paths": [".harness/", "tests/test_app.py"],
                        "spike_smoke_cmd": f"{sys.executable} -c 'print(1)'",
                        "fast_gate_cmd": f"{sys.executable} -m unittest tests/test_app.py",
                        "merge_gate_cmd": f"{sys.executable} .harness/record_gate_ref.py",
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            _git(repo, "add", "-A")
            _git(repo, "commit", "-m", "add gate ref recorder")
            base_commit = _git(repo, "rev-parse", "HEAD").stdout.strip()
            repo_hash = compute_repo_hash(repo)

            # 1) Runner leaves HEAD == base_commit (fails gate -> GATE_BLOCKED): GATE_BASE_REF must be "HEAD"
            broken_runner = root / "broken_runner.py"
            broken_runner.write_text(
                "import pathlib\n"
                "pathlib.Path('app.py').write_text('def compute(x: int) -> int:\\n    return x - 5\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            blk = create_and_run_bounty(
                repo,
                bounty_id="dlv-base-ref-1",
                mode="deliver",
                objective="Verify GATE_BASE_REF resolves to HEAD when HEAD == base_commit",
                max_strikes=1,
                run_sync=True,
                agent_lens_home=lens_home,
                runner_cmd=f"{sys.executable} {broken_runner}",
            )
            self.assertEqual(blk["bounty"]["status"], "GATE_BLOCKED")
            wt_dir = lens_home / "worktrees" / repo_hash / "dlv-base-ref-1"
            self.assertEqual(resolve_gate_base_ref(wt_dir, base_commit), "HEAD")

            # 2) Interactive edit + verify_bounty while HEAD == base_commit -> GATE_BASE_REF is "HEAD", transitions to READY_TO_MERGE (commits!)
            (wt_dir / "app.py").write_text("def compute(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
            ver1 = verify_bounty(repo, "dlv-base-ref-1", agent_lens_home=lens_home)
            self.assertTrue(ver1["ok"], ver1)
            self.assertEqual(ver1["bounty"]["status"], "READY_TO_MERGE")

            # Now HEAD != base_commit because verify_bounty committed the fix
            self.assertEqual(resolve_gate_base_ref(wt_dir, base_commit), base_commit)

            # 3) Re-verifying READY_TO_MERGE where HEAD != base_commit -> GATE_BASE_REF must be raw base_commit
            ver2 = verify_bounty(repo, "dlv-base-ref-1", agent_lens_home=lens_home)
            self.assertTrue(ver2["ok"], ver2)

            refs = recorded_refs_file.read_text(encoding="utf-8").splitlines()
            self.assertEqual(refs, ["HEAD", "HEAD", base_commit])

            # 4) Runner that commits during a strike -> gate_step_env dynamically switches GATE_BASE_REF to base_commit
            committing_runner = root / "committing_runner.py"
            committing_runner.write_text(
                "import pathlib, subprocess\n"
                "pathlib.Path('app.py').write_text('def compute(x: int) -> int:\\n    return x + 1\\n', encoding='utf-8')\n"
                "subprocess.run(['git', 'add', 'app.py'], check=True)\n"
                "subprocess.run(['git', 'commit', '-m', 'runner commit'], check=True)\n",
                encoding="utf-8",
            )
            recorded_refs_file.unlink()
            res_commit = create_and_run_bounty(
                repo,
                bounty_id="dlv-base-ref-commit",
                mode="deliver",
                objective="Verify GATE_BASE_REF switches to base_commit when runner commits",
                max_strikes=1,
                isolation_mode="off",
                run_sync=True,
                agent_lens_home=lens_home,
                runner_cmd=f"{sys.executable} {committing_runner}",
            )
            self.assertTrue(res_commit["ok"], res_commit)
            self.assertEqual(recorded_refs_file.read_text(encoding="utf-8").splitlines(), [base_commit])
            purge_bounty(repo, "dlv-base-ref-1", agent_lens_home=lens_home)
            purge_bounty(repo, "dlv-base-ref-commit", agent_lens_home=lens_home)

    def test_commit_worktree_changes_bypasses_failing_pre_commit_hook(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            lens_home = root / "lens_home"
            _init_target_repo(repo, with_web_node_modules=True)

            # Install a failing .git/hooks/pre-commit hook (mirrors real repo hook after node_modules unlink)
            pre_commit = repo / ".git" / "hooks" / "pre-commit"
            pre_commit.parent.mkdir(parents=True, exist_ok=True)
            pre_commit.write_text("#!/usr/bin/env bash\necho 'pre-commit failed' >&2\nexit 1\n", encoding="utf-8")
            pre_commit.chmod(0o755)

            repo_hash = compute_repo_hash(repo)
            wt_info = prepare_worktree(
                repo_root=repo,
                agent_lens_home=lens_home,
                repo_hash=repo_hash,
                bounty_id="dlv-pre-commit-hook",
                mode="deliver",
                protected_paths=(".harness/", "tests/test_app.py"),
            )
            try:
                (wt_info.worktree_path / "app.py").write_text(
                    "def compute(x: int) -> int:\n    return x + 1\n",
                    encoding="utf-8",
                )
                head_sha = commit_worktree_changes(
                    worktree_path=wt_info.worktree_path,
                    base_commit=wt_info.base_commit,
                    bounty_id="dlv-pre-commit-hook",
                    mode="deliver",
                    title="Commit bypasses interactive pre-commit hook",
                )
                self.assertNotEqual(head_sha, wt_info.base_commit)
                committed = _git(wt_info.worktree_path, "show", "--pretty=", "--name-only", head_sha).stdout.splitlines()
                self.assertEqual(committed, ["app.py"])
            finally:
                purge_worktree(
                    repo_root=repo,
                    worktree_path=wt_info.worktree_path,
                    branch_name=wt_info.branch_name,
                    protected_paths=(".harness/", "tests/test_app.py"),
                )

    def test_timeout_truth_milestone_dedup_and_purge_artifacts_cleanup(self) -> None:
        import shutil
        from lens_data.bounty.engine import _build_strike_transcript_entry

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            lens_home = root / "lens-home"
            _init_target_repo(repo)

            # 1. Timeout persists runnerExitCode=None, timedOut=True, and real elapsed ms (never exit 0 (0s))
            res = create_and_run_bounty(
                repo,
                mode="deliver",
                bounty_id="dlv-timeout-truth",
                objective="Verify timeout exit code and duration truth",
                max_strikes=1,
                runner_cmd="sleep 3",
                idle_timeout_sec=1,
                max_timeout_sec=1,
                agent_lens_home=lens_home,
                run_sync=True,
            )
            self.assertEqual(res["bounty"]["status"], "GATE_BLOCKED")
            insp = inspect_bounty(repo, "dlv-timeout-truth", agent_lens_home=lens_home)
            self.assertEqual(len(insp["logAttempts"]), 1)
            att = insp["logAttempts"][0]
            self.assertIsNone(att["runnerExitCode"])
            self.assertTrue(att["timedOut"])
            self.assertGreater(att["runnerDurationMs"], 0)
            te = insp["transcriptEntries"][0]
            self.assertIsNone(te["runnerExitCode"])
            self.assertTrue(te["timedOut"])
            self.assertGreater(te["runnerDurationMs"], 0)
            step_summaries = [st["summary"] for st in te["steps"]]
            self.assertFalse(any("exit 0 (0s)" in s.lower() for s in step_summaries), f"Misleading exit 0 (0s) in {step_summaries}")

            # 2. Consecutive identical (actor, summary) milestone steps are deduplicated
            deduped_entry = _build_strike_transcript_entry(
                attempt_id="strike-0",
                strike=0,
                max_strikes=2,
                kind="strike",
                status="failed",
                retryable=True,
                timeout_kind=None,
                resume_strategy="fresh",
                prompt_summary="Strike 0: Test dedup",
                runner_exit_code=1,
                runner_duration_ms=1500,
                gate_stage="unit_tests",
                gate_passed=False,
                gate_exit_code=1,
                gate_duration_ms=500,
                verdict_reason="Failed",
                started_at="2026-12-05T12:00:00Z",
                completed_at="2026-12-05T12:00:02Z",
                extra_steps=[
                    {"timestamp": "2026-12-05T12:00:01Z", "actor": "@coordinator", "kind": "milestone", "summary": "Running checks", "detail": "d1"},
                    {"timestamp": "2026-12-05T12:00:01Z", "actor": "@coordinator", "kind": "milestone", "summary": "Running checks", "detail": "d2"},
                    {"timestamp": "2026-12-05T12:00:02Z", "actor": "@coordinator", "kind": "milestone", "summary": "Finished checks", "detail": "d3"},
                ],
            )
            milestone_summaries = [st["summary"] for st in deduped_entry["steps"] if st["kind"] == "milestone"]
            self.assertEqual(milestone_summaries, ["Running checks", "Finished checks"])

            # 3. purge_bounty removes ${AGENT_LENS_HOME}/artifacts/<repo_hash>/<bounty_id>
            repo_hash = compute_repo_hash(repo)
            art_dir = lens_home / "artifacts" / repo_hash / "dlv-timeout-truth" / "strike-0" / "base"
            art_dir.mkdir(parents=True)
            (art_dir / "desktop-bounties.png").write_bytes(b"\x89PNG\r\n\x1a\n")
            self.assertTrue((lens_home / "artifacts" / repo_hash / "dlv-timeout-truth").is_dir())

            purge_bounty(repo, "dlv-timeout-truth", agent_lens_home=lens_home)
            self.assertFalse((lens_home / "artifacts" / repo_hash / "dlv-timeout-truth").exists())

            # 4. Inspect populates visualProbeReason when visual_probe.py is missing in target repo
            self.assertFalse(insp["visualProbeAvailable"])
            self.assertTrue(insp["visualProbeReason"])

            # 5. P0 regression: purge_bounty must NEVER delete outside ${AGENT_LENS_HOME}/artifacts via ancestor symlink
            outside_dir = root / "outside-sensitive"
            outside_target = outside_dir / "dlv-symlink-escape"
            outside_target.mkdir(parents=True)
            sentinel = outside_target / "keep.txt"
            sentinel.write_text("do not delete\n", encoding="utf-8")

            ledger = BountyLedger(lens_home)
            ledger.create_bounty(
                repo_hash=repo_hash,
                repo_path=str(repo),
                bounty_id="dlv-symlink-escape",
                bounty_file=str(repo / ".bounties" / "dlv-symlink-escape.bounty.md"),
                title="Symlink escape guard",
                mode="deliver",
                status="GATE_BLOCKED",
                max_strikes=1,
                objective="Guard artifact purge",
                hard_invariants=(),
            )
            art_repo_dir = lens_home / "artifacts" / repo_hash
            if art_repo_dir.exists() or art_repo_dir.is_symlink():
                shutil.rmtree(art_repo_dir, ignore_errors=True)
            art_repo_dir.parent.mkdir(parents=True, exist_ok=True)
            art_repo_dir.symlink_to(outside_dir)

            purge_bounty(repo, "dlv-symlink-escape", agent_lens_home=lens_home)
            self.assertTrue(sentinel.is_file(), "purge_bounty deleted outside artifacts through ancestor symlink!")


if __name__ == "__main__":
    unittest.main()
