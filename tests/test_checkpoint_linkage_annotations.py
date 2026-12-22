#!/usr/bin/env python3
"""Tests for mid-run pause/steer/resume zero-context-loss, bidirectional evidence linkage, and line-level annotations."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.bounty.engine import (  # noqa: E402
    add_bounty_annotation,
    create_and_run_bounty,
    get_bounty_linkage,
    inspect_bounty,
    list_bounty_annotations,
    pause_bounty,
    request_targeted_fix,
    steer_bounty,
)


def _init_repo(repo: pathlib.Path, *, gate_cmd: str = "python3 -c 'import app; assert app.VALUE == 42'") -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "cp@agent-lens.local"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Checkpoint Test"], cwd=str(repo), check=True)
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


class TestCheckpointLinkageAnnotations(unittest.TestCase):
    def test_mid_run_pause_human_edit_steer_and_zero_loss_resume(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            _init_repo(repo)

            started_marker = root / "started.flag"
            steering_capture = root / "captured_steering.txt"
            runner_py = root / "pauseable_runner.py"
            runner_py.write_text(
                "import os, pathlib, time\n"
                "diag_path = pathlib.Path(os.environ.get('GATE_DIAGNOSTICS_FILE', ''))\n"
                "diag_txt = diag_path.read_text(encoding='utf-8') if diag_path.is_file() else ''\n"
                "if 'Use constant 42' in diag_txt:\n"
                f"    pathlib.Path({str(steering_capture)!r}).write_text(diag_txt, encoding='utf-8')\n"
                "    # Preserve human_note.txt created during pause and set VALUE = 42\n"
                "    assert pathlib.Path('human_note.txt').is_file()\n"
                "    pathlib.Path('app.py').write_text('VALUE = 42\\n', encoding='utf-8')\n"
                "else:\n"
                "    pathlib.Path('app.py').write_text('VALUE = 10\\n', encoding='utf-8')\n"
                f"    pathlib.Path({str(started_marker)!r}).write_text('running', encoding='utf-8')\n"
                "    time.sleep(30)\n",
                encoding="utf-8",
            )
            cmd = f"{sys.executable} {runner_py}"

            # Launch asynchronously
            create_res = create_and_run_bounty(
                repo,
                bounty_id="pause-001",
                mode="deliver",
                objective="Compute target constant in app.py",
                run_sync=False,
                agent_lens_home=home,
                runner_cmd=cmd,
            )
            self.assertTrue(create_res["ok"])

            deadline = time.monotonic() + 10.0
            while not started_marker.is_file() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(started_marker.is_file(), "Background runner did not start")

            # Pause mid-run
            pause_res = pause_bounty(repo, "pause-001", reason="Human review needed", agent_lens_home=home)
            self.assertTrue(pause_res["ok"])
            self.assertEqual(pause_res["bounty"]["status"], "PAUSED")
            self.assertIsNotNone(pause_res["checkpoint"])
            self.assertIn("app.py", pause_res["checkpoint"]["changedFiles"])

            # Human manually edits worktree while paused (zero manual copy-paste!)
            insp = inspect_bounty(repo, "pause-001", agent_lens_home=home)
            wt_path = pathlib.Path(insp["full_worktree_path"])
            (wt_path / "human_note.txt").write_text("manual helper added by human\n", encoding="utf-8")

            # Steer & resume seamlessly
            steer_res = steer_bounty(
                repo,
                "pause-001",
                steering_note="Use constant 42 in app.py and keep human_note.txt",
                run_sync=True,
                agent_lens_home=home,
                runner_cmd=cmd,
            )
            self.assertTrue(steer_res["ok"])
            self.assertEqual(steer_res["bounty"]["status"], "READY_TO_MERGE")
            captured = steering_capture.read_text(encoding="utf-8")
            self.assertIn("Preserved Pause Checkpoint", captured)
            self.assertIn("Human Manual Edits Applied During Pause", captured)
            self.assertIn("human_note.txt", captured)
            self.assertIn("Use constant 42", captured)

    def test_bidirectional_linkage_and_line_annotation_targeted_fix_auto_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            home = root / "home"
            # Gate fails until app.py contains `# reviewed-ok`
            gate_cmd = (
                "python3 -c \"import pathlib, sys; "
                "txt = pathlib.Path('app.py').read_text(); "
                "assert 'VALUE = 42' in txt, 'app.py:1: expected VALUE = 42'\""
            )
            _init_repo(repo, gate_cmd=gate_cmd)

            runner_py = root / "ann_runner.py"
            runner_py.write_text(
                "import pathlib\n"
                "fb = pathlib.Path('.gate_artifacts/review_feedback.md')\n"
                "if fb.is_file() and 'add docstring' in fb.read_text(encoding='utf-8'):\n"
                "    pathlib.Path('app.py').write_text('\"\"\"Reviewed.\"\"\"\\nVALUE = 42\\n', encoding='utf-8')\n"
                "else:\n"
                "    pathlib.Path('app.py').write_text('VALUE = 42\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            cmd = f"{sys.executable} {runner_py}"

            res = create_and_run_bounty(
                repo,
                bounty_id="ann-001",
                mode="deliver",
                objective="Update VALUE in app.py",
                run_sync=True,
                agent_lens_home=home,
                runner_cmd=cmd,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["bounty"]["status"], "READY_TO_MERGE")

            # Verify bidirectional linkage exists for app.py <-> strike-0
            link_before = get_bounty_linkage(repo, "ann-001", agent_lens_home=home)
            self.assertIn("app.py", link_before["byFile"])
            self.assertIn("strike-0", link_before["byFile"]["app.py"]["attempts"])
            self.assertIn("app.py", link_before["byAttempt"]["strike-0"]["filesTouched"])

            # Reviewer adds line-level annotation on app.py:1 and clicks Request Targeted Fix (0 manual re-typing!)
            add_res = add_bounty_annotation(
                repo,
                "ann-001",
                file_path="app.py",
                line_number=1,
                side="new",
                code_anchor="VALUE = 42",
                comment="Please add docstring at top of app.py",
                agent_lens_home=home,
            )
            ann_id = add_res["annotation"]["annotationId"]
            self.assertEqual(add_res["annotation"]["status"], "open")

            fix_res = request_targeted_fix(
                repo,
                "ann-001",
                run_sync=True,
                agent_lens_home=home,
                runner_cmd=cmd,
            )
            self.assertTrue(fix_res["ok"])
            self.assertEqual(fix_res["bounty"]["status"], "READY_TO_MERGE")

            # Annotation MUST automatically transition to resolved!
            anns_after = list_bounty_annotations(repo, "ann-001", agent_lens_home=home)["annotations"]
            by_aid = {a["annotationId"]: a for a in anns_after}
            self.assertEqual(by_aid[ann_id]["status"], "resolved")
            insp = inspect_bounty(repo, "ann-001", agent_lens_home=home)
            self.assertIn('"""Reviewed."""', insp["diff"])


if __name__ == "__main__":
    unittest.main()
