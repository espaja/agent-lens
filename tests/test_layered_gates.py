"""Black-box tests for the hook installation, Git events and release boundary."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class LayeredGates(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        self.calls = self.base / "gate-calls"
        self.env = {"TMPDIR": str(self.base), "PATH": os.environ["PATH"], "HOME": str(self.base), "CALLLOG": str(self.calls),
                    "GIT_CONFIG_NOSYSTEM": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        self.git("init", "-q", "--template=", "-b", "main")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Local test")
        for name in (".harness/git_gate.py", ".harness/repo_checks.py", ".harness/manifest.json",
                     "scripts/install_hooks.sh", "scripts/release_host.sh", "scripts/lens"):
            target = self.root / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(ROOT / name, target)
        (self.root / "scripts/backread").symlink_to("lens")
        self.write(".gitignore", "web/node_modules/\n.gate_artifacts/\n")
        self.write("web/package.json", "{}")
        self.write("web/node_modules/.bin/tsc", "#!/bin/sh\nexit 0\n", executable=True)
        self.write("demo", "base\n")
        # This double records the tree the *real* installed hook submits for acceptance.
        self.write(".harness/merge_gate.sh", '#!/bin/bash\ncat demo >> "$CALLLOG"\nexit "${GATE_TEST_RC:-0}"\n',
                   executable=True)
        self.git("add", "-A")
        self.git("commit", "-qm", "baseline")

    def write(self, name, text, executable=False):
        dest = self.root / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text)
        if executable:
            dest.chmod(0o755)

    def call(self, *args, expect_success=True, stdin=None, **env):
        proc = subprocess.run(args, cwd=self.root, text=True, input=stdin, env={**self.env, **env},
                              capture_output=True, timeout=30)
        self.assertEqual(proc.returncode == 0, expect_success, proc.stdout + proc.stderr)
        return proc.stdout if expect_success else proc.stdout + proc.stderr

    def git(self, *args, **kwargs):
        return self.call("git", *args, **kwargs)

    def install(self, **kwargs):
        return self.call("bash", "scripts/install_hooks.sh", **kwargs)

    def feature(self, divergent=False):
        self.git("switch", "-qc", "topic")
        self.write("demo", "candidate\n")
        self.git("commit", "-qam", "change")
        self.git("switch", "-q", "main")
        if divergent:
            self.write("another", "local\n")
            self.git("add", "another")
            self.git("commit", "-qm", "diverge")
        self.install()

    def test_installation_preserves_unmanaged_hooks_and_is_idempotent(self):
        self.write(".git/hooks/pre-push", "owner hook")
        self.install(expect_success=False)
        self.assertEqual((self.root / ".git/hooks/pre-push").read_text(), "owner hook")
        self.assertFalse((self.root / ".git/hooks/pre-commit").exists())
        (self.root / ".git/hooks/pre-push").unlink()
        self.install()
        self.assertEqual(self.install(), "")

    def test_real_commit_blocks_private_index_despite_clean_working_file(self):
        self.install()
        self.write("demo", "/Users/" + "privateexample/data")
        self.git("add", "demo")
        self.write("demo", "safe unstaged content")
        msg = self.git("commit", "-qm", "private", expect_success=False)
        self.assertIn("Personal host path", msg)
        self.assertFalse(self.calls.exists())
        self.assertEqual(self.git("show", "HEAD:demo"), "base\n")

    def test_staged_protection_for_automated_callers_and_unstaged_drift(self):
        self.install()
        self.write("tests/example.py", "value = 2")
        msg = self.git("commit", "--allow-empty", "-qm", "drift", expect_success=False)
        self.assertIn("Tampered protected paths", msg)
        self.git("add", "tests")
        msg = self.git("commit", "-qm", "protected", expect_success=False, AGENT_LENS_NONINTERACTIVE="1")
        self.assertIn("Tampered protected paths", msg)

    def test_push_reads_target_objects_and_ignores_deletions_without_network(self):
        self.write("temporary.db", "synthetic")
        self.git("add", "-f", "temporary.db")
        self.git("commit", "-qm", "private tree")
        oid = self.git("rev-parse", "HEAD").strip()
        self.git("switch", "-qc", "clean", "HEAD^")
        self.install()
        zeros = "0" * len(oid)
        hook = ".git/hooks/pre-push"
        self.call(hook, stdin=f"(delete) {zeros} refs/heads/topic {oid}\n")
        msg = self.call(hook, stdin=f"refs/heads/main {oid} refs/heads/main {zeros}\n", expect_success=False)
        self.assertIn("Tracked cache/artifact/DB", msg)
        self.assertFalse(self.calls.exists())

    def test_fast_forward_failure_keeps_head_index_and_files_then_pass_checks_once(self):
        self.feature()
        base = self.git("rev-parse", "HEAD")
        self.git("merge", "--ff-only", "topic", expect_success=False, GATE_TEST_RC="23")
        self.assertEqual(self.git("rev-parse", "HEAD"), base)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual((self.root / "demo").read_text(), "base\n")
        self.git("merge", "--ff-only", "topic")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.git("rev-parse", "topic"))
        self.assertEqual(self.calls.read_text(), "candidate\ncandidate\n")

    def test_merge_commit_and_manual_retry_require_acceptance(self):
        self.feature(divergent=True)
        original = self.git("rev-parse", "HEAD")
        self.git("merge", "-m", "merge", "topic", expect_success=False, GATE_TEST_RC="17")
        self.assertEqual(self.git("rev-parse", "HEAD"), original)
        self.git("commit", "-qm", "retry", expect_success=False, GATE_TEST_RC="17")
        self.assertEqual(self.git("rev-parse", "HEAD"), original)
        self.git("commit", "-qm", "merged")
        self.assertEqual(self.calls.read_text(), "candidate\n" * 3)
        self.assertEqual(len(self.git("rev-list", "--parents", "-1", "HEAD").split()), 3)

    def test_release_flags_cannot_bypass_failure_or_touch_installed_runtime(self):
        home = self.base / "installation"
        marker = home / "host/bin/backread"
        marker.parent.mkdir(parents=True)
        marker.write_text("existing")
        for flags in ([], ["--skip-build"]):
            self.call("./scripts/backread", "release:host", "--home", str(home), *flags,
                      expect_success=False, GATE_TEST_RC="19", AGENT_LENS_SKIP_WEB_BUILD="1")
            self.assertEqual(marker.read_text(), "existing")
        self.assertEqual(self.calls.read_text(), "base\nbase\n")

    def test_release_installs_only_after_verification_and_preserves_other_files(self):
        home = self.base / "installation"
        other = home / "host/other"
        other.parent.mkdir(parents=True)
        other.write_text("local")
        for name in ("_package_host.py", "dev.sh", "menubar.sh"):
            shutil.copy2(ROOT / "scripts" / name, self.root / "scripts" / name)
        shutil.copytree(ROOT / "macos", self.root / "macos",
                        ignore=shutil.ignore_patterns(".DS_Store"))
        shutil.copytree(ROOT / "lens_data", self.root / "lens_data",
                        ignore=shutil.ignore_patterns("__pycache__"))
        self.write(".harness/merge_gate.sh",
                   '#!/bin/bash\nset -eu\nmkdir -p web/dist\necho verified > web/dist/index.html\n',
                   executable=True)
        self.call("./scripts/backread", "release:host", "--home", str(home))
        self.assertEqual((home / "host/web/dist/index.html").read_text().strip(), "verified")
        self.assertEqual(other.read_text(), "local")
        self.assertFalse((home / "host/lens_data/mock_fixtures.py").exists())
        self.assertFalse((home / "host/lens_data/bounty").exists())
        self.assertFalse((home / "host/scripts/bounty_runner.sh").exists())
        self.assertTrue((home / "host/scripts/menubar.sh").is_file())
        self.assertTrue((home / "host/macos/BackreadMenuBar.swift").is_file())
        self.assertTrue(os.access(home / "host/bin/backread", os.X_OK))



if __name__ == "__main__":
    unittest.main()
