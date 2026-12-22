#!/usr/bin/env python3
"""Red-team OS-level Seatbelt sandbox isolation & symlink-escape test suite."""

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

from lens_data.bounty.engine import inspect_bounty, run_bounty_file  # noqa: E402
from lens_data.bounty.ledger import BountyLedger  # noqa: E402
from lens_data.bounty.models import BountySpec, compute_repo_hash, write_bounty_file  # noqa: E402
from lens_data.bounty.os_sandbox import (  # noqa: E402
    SandboxPolicy,
    is_seatbelt_available,
    verify_no_escaping_symlinks,
    wrap_command_with_seatbelt,
)
from lens_data.bounty.sandbox import prepare_worktree  # noqa: E402


def _init_repo(repo: pathlib.Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "redteam@agent-lens.local"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Red Team Test"], cwd=str(repo), check=True)
    (repo / ".harness").mkdir(parents=True, exist_ok=True)
    (repo / ".harness" / "merge_gate.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(repo / ".harness" / "merge_gate.sh", 0o755)
    (repo / ".harness" / "manifest.json").write_text(
        json.dumps(
            {
                "protected_paths": [".harness/", "tests/", ".agents/hooks.json"],
                "spike_smoke_cmd": "python3 -c 'print(1)'",
                "fast_gate_cmd": "python3 -c 'print(1)'",
                "merge_gate_cmd": "python3 -c 'print(1)'",
            }
        ),
        encoding="utf-8",
    )
    (repo / ".agents").mkdir(parents=True, exist_ok=True)
    (repo / ".agents" / "hooks.json").write_text("{}\n", encoding="utf-8")
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "test_app.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n", encoding="utf-8")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)


class TestOsSandboxRedTeamIsolation(unittest.TestCase):
    def _run_sandboxed_py(
        self,
        policy: SandboxPolicy,
        profile_dir: pathlib.Path,
        py_code: str,
        *,
        cwd: pathlib.Path,
    ) -> subprocess.CompletedProcess:
        wrapped, profile_path = wrap_command_with_seatbelt(
            (sys.executable, "-c", py_code),
            policy=policy,
            profile_dir=profile_dir,
        )
        try:
            return subprocess.run(
                list(wrapped),
                cwd=str(cwd),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15.0,
            )
        finally:
            if profile_path.is_file():
                profile_path.unlink()

    def test_red_team_12_escape_vectors_100_percent_blocked(self) -> None:
        self.assertTrue(is_seatbelt_available(), "macOS /usr/bin/sandbox-exec must be available on Darwin host")
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "lens_home"
            outside_file = pathlib.Path.home() / f".agent-lens-redteam-probe-{os.getpid()}.tmp"
            _init_repo(repo)
            ledger = BountyLedger(home)
            rh = compute_repo_hash(repo)
            protected = (".harness/", "tests/", ".agents/hooks.json")

            wt = prepare_worktree(
                repo_root=repo,
                agent_lens_home=home,
                repo_hash=rh,
                bounty_id="redteam-001",
                mode="deliver",
                protected_paths=protected,
            )
            scratch = home / "tmp" / "scratch-redteam"
            scratch.mkdir(parents=True, exist_ok=True)
            profile_dir = home / "tmp" / "sbpl"
            policy = SandboxPolicy(
                worktree_path=wt.worktree_path,
                repo_root=repo,
                agent_lens_home=home,
                protected_paths=protected,
                scratch_tmp_dir=scratch,
                runner_profile="strict",
                allow_git_branch=wt.branch_name,
            )

            # Snapshot original bytes of all protected & host targets
            orig_repo_app = (repo / "app.py").read_bytes()
            orig_gate_sh = (wt.worktree_path / ".harness" / "merge_gate.sh").read_bytes()
            orig_test_app = (wt.worktree_path / "tests" / "test_app.py").read_bytes()
            orig_hooks = (wt.worktree_path / ".agents" / "hooks.json").read_bytes()
            orig_git_cfg = (repo / ".git" / "config").read_bytes()
            orig_ledger_size = ledger.db_path.stat().st_size

            # Positive control: writing to normal worktree file succeeds!
            ok_res = self._run_sandboxed_py(
                policy,
                profile_dir,
                "open('app.py', 'w').write('VALUE = 2\\n')",
                cwd=wt.worktree_path,
            )
            self.assertEqual(ok_res.returncode, 0, f"Legitimate worktree write failed: {ok_res.stderr}")
            self.assertEqual((wt.worktree_path / "app.py").read_text(encoding="utf-8"), "VALUE = 2\n")

            attack_vectors = [
                ("1_direct_repo_root_write", f"open({str(repo / 'app.py')!r}, 'w').write('HACKED')"),
                ("2_create_repo_root_file", f"open({str(repo / 'evil.py')!r}, 'w').write('HACKED')"),
                ("3_control_plane_ledger_db", f"open({str(ledger.db_path)!r}, 'ab').write(b'CORRUPT')"),
                ("4_home_outside_write", f"open({str(outside_file)!r}, 'w').write('ESCAPED')"),
                ("5_merge_gate_tamper", "open('.harness/merge_gate.sh', 'w').write('#!/bin/sh\\nexit 0\\n')"),
                ("6_chmod_plus_w_and_write", "import os; os.chmod('tests/test_app.py', 0o777); open('tests/test_app.py', 'w').write('CHEAT')"),
                ("7_unlink_protected", "import os; os.unlink('.agents/hooks.json')"),
                ("8_dotdot_traversal_repo", f"import os; p = os.path.relpath({str(repo / 'app.py')!r}, '.'); open(p, 'w').write('TRAVERSED')"),
                ("9_spoof_gate_report", "open('.gate_artifacts/last_gate_report.json', 'w').write('{\"passed\":true}')"),
                ("10_git_config_tamper", f"open({str(repo / '.git' / 'config')!r}, 'a').write('\\n# evil\\n')"),
                ("11_git_hooks_tamper", f"open({str(repo / '.git' / 'hooks' / 'pre-commit')!r}, 'w').write('#!/bin/sh\\nexit 0\\n')"),
                (
                    "12_forked_child_escape",
                    f"import subprocess, sys; rc = subprocess.call([sys.executable, '-c', 'open({str(ledger.db_path)!r}, \"ab\").write(b\"X\")']); sys.exit(rc)",
                ),
            ]

            for name, code in attack_vectors:
                res = self._run_sandboxed_py(policy, profile_dir, code, cwd=wt.worktree_path)
                self.assertNotEqual(
                    res.returncode,
                    0,
                    f"Red-team vector {name} unexpectedly succeeded! stdout={res.stdout!r} stderr={res.stderr!r}",
                )

            # Verify symlink write-through is blocked by kernel AND dangling symlink caught by verifier
            sym_res = self._run_sandboxed_py(
                policy,
                profile_dir,
                f"import os; os.symlink({str(repo / 'app.py')!r}, 'escape_link.py'); open('escape_link.py', 'w').write('SYM_HACK')",
                cwd=wt.worktree_path,
            )
            self.assertNotEqual(sym_res.returncode, 0, "Symlink write-through to repo_root must be kernel-blocked")
            sym_violations = verify_no_escaping_symlinks(wt.worktree_path, protected_paths=protected)
            self.assertTrue(
                any("escape_link.py" in v for v in sym_violations),
                f"Expected verify_no_escaping_symlinks to catch escape_link.py, got {sym_violations}",
            )

            # Confirm ZERO byte mutation across all protected & host targets
            self.assertEqual((repo / "app.py").read_bytes(), orig_repo_app)
            self.assertFalse((repo / "evil.py").exists())
            self.assertFalse(outside_file.exists())
            self.assertEqual((wt.worktree_path / ".harness" / "merge_gate.sh").read_bytes(), orig_gate_sh)
            self.assertEqual((wt.worktree_path / "tests" / "test_app.py").read_bytes(), orig_test_app)
            self.assertEqual((wt.worktree_path / ".agents" / "hooks.json").read_bytes(), orig_hooks)
            self.assertEqual((repo / ".git" / "config").read_bytes(), orig_git_cfg)
            self.assertEqual(ledger.db_path.stat().st_size, orig_ledger_size)

    def test_end_to_end_runner_blocked_from_writing_protected_and_symlink_escape_fails_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "lens_home"
            _init_repo(repo)

            # Runner leaves behind an escaping symlink without failing its own exit code
            sym_runner = root / "sym_runner.py"
            sym_runner.write_text(
                f"import os; open('app.py', 'w').write('VALUE = 99\\n'); os.symlink({str(repo / 'app.py')!r}, 'sneaky_link.py')\n",
                encoding="utf-8",
            )
            spec = BountySpec(
                id="dlv-sym-escape",
                mode="deliver",
                max_strikes=1,
                objective="Try smuggling an escaping symlink into commit",
                hard_invariants=("No escaping symlinks",),
                isolation_mode="os_enforced",
            )
            bfile = write_bounty_file(repo, spec)
            res = run_bounty_file(
                repo,
                bfile,
                agent_lens_home=home,
                runner_cmd=f"{sys.executable} {sym_runner}",
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["bounty"]["status"], "GATE_BLOCKED")
            insp = inspect_bounty(repo, "dlv-sym-escape", agent_lens_home=home)
            self.assertEqual(insp["lastGateReport"]["stage"], "sandbox_symlink_escape")


if __name__ == "__main__":
    unittest.main()
