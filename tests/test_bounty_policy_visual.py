"""Unit tests for Gate Policy loader (`lens_data/bounty/policy.py`) and visual diff artifacts (`lens_data/bounty/visual.py`)."""

from __future__ import annotations

import json
import os
import pathlib
import tempfile
import unittest

from lens_data.bounty.models import BountyError, BountyParseError
from lens_data.bounty.policy import CANONICAL_GATE_STAGES, load_gate_policy
from lens_data.bounty.visual import (
    artifacts_root_for_bounty,
    list_visual_artifacts,
    resolve_artifact_file,
)

# Minimal valid 1x1 transparent PNG bytes
_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\rIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


class GatePolicyTests(unittest.TestCase):
    def test_load_gate_policy_parses_real_repo_manifest_and_rules(self) -> None:
        repo_root = pathlib.Path(__file__).resolve().parent.parent
        policy = load_gate_policy(repo_root)

        self.assertTrue(policy["ok"])
        self.assertTrue(policy["manifestFound"])
        self.assertEqual(policy["manifestPath"], ".harness/manifest.json")
        self.assertIn(".harness/merge_gate.sh", policy["protectedPaths"])
        self.assertIn("tests/", policy["protectedPaths"])
        self.assertEqual(policy["commands"]["mergeGateCmd"], "./.harness/merge_gate.sh")
        self.assertTrue(policy["commands"]["fastGateCmd"])
        self.assertEqual(len(policy["stages"]), len(CANONICAL_GATE_STAGES))
        stage_ids = [s["id"] for s in policy["stages"]]
        self.assertEqual(
            stage_ids,
            [
                "anti_tamper",
                "repo_hygiene",
                "ast_grep",
                "typecheck",
                "vite_build",
                "unit_tests",
                "ui_smoke",
            ],
        )
        rule_ids = {r["id"] for r in policy["astGrepRules"]}
        self.assertIn("ui-no-pre-on-primary-surface", rule_ids)
        self.assertIn("no-unittest-skip-py", rule_ids)
        self.assertIn("no-except-pass-py", rule_ids)
        for rule in policy["astGrepRules"]:
            self.assertTrue(rule["id"])
            self.assertTrue(rule["severity"])
            self.assertTrue(rule["message"])
            self.assertIsInstance(rule["files"], list)
            self.assertTrue(rule["language"])

    def test_load_gate_policy_missing_manifest_returns_clean_defaults(self) -> None:
        with tempfile.TemporaryDirectory(prefix="policy-missing-") as tmp:
            repo_dir = pathlib.Path(tmp)
            policy = load_gate_policy(repo_dir)
            self.assertTrue(policy["ok"])
            self.assertFalse(policy["manifestFound"])
            self.assertEqual(policy["manifestPath"], "")
            self.assertEqual(policy["protectedPaths"], [])
            self.assertEqual(policy["astGrepRules"], [])
            self.assertEqual(len(policy["stages"]), 7)
            self.assertFalse(policy["visualProbeAvailable"])
            self.assertTrue(policy["visualProbeReason"])

    def test_load_gate_policy_parses_custom_manifest_and_inline_files_rule(self) -> None:
        with tempfile.TemporaryDirectory(prefix="policy-custom-") as tmp:
            repo_dir = pathlib.Path(tmp)
            rules_dir = repo_dir / ".harness" / "rules"
            rules_dir.mkdir(parents=True)
            (repo_dir / ".harness" / "manifest.json").write_text(
                json.dumps(
                    {
                        "protected_paths": [".harness/manifest.json", "tests/"],
                        "merge_gate_cmd": "./gate.sh",
                        "fast_gate_cmd": "./fast.sh",
                        "spike_smoke_cmd": "./smoke.sh",
                        "visual_probe_cmd": "python3 scripts/visual_probe.py",
                    }
                ),
                encoding="utf-8",
            )
            (rules_dir / "custom.yml").write_text(
                (
                    'id: sample-rule-one\n'
                    'language: python\n'
                    'severity: warning\n'
                    'message: "Avoid debug print"\n'
                    'files:\n'
                    '  - "src/**/*.py"\n'
                    '  - "lib/**/*.py"\n'
                    '---\n'
                    'id: sample-rule-two\n'
                    'language: typescript\n'
                    'severity: error\n'
                    "message: 'No console log'\n"
                    'files: ["web/src/**/*.ts", "web/src/**/*.tsx"]\n'
                ),
                encoding="utf-8",
            )
            policy = load_gate_policy(repo_dir)
            self.assertTrue(policy["manifestFound"])
            self.assertEqual(policy["commands"]["mergeGateCmd"], "./gate.sh")
            self.assertEqual(policy["commands"]["visualProbeCmd"], "python3 scripts/visual_probe.py")
            self.assertEqual(len(policy["astGrepRules"]), 2)
            r1, r2 = policy["astGrepRules"]
            self.assertEqual(r1["id"], "sample-rule-one")
            self.assertEqual(r1["severity"], "warning")
            self.assertEqual(r1["files"], ["src/**/*.py", "lib/**/*.py"])
            self.assertEqual(r2["id"], "sample-rule-two")
            self.assertEqual(r2["files"], ["web/src/**/*.ts", "web/src/**/*.tsx"])

    def test_load_gate_policy_rejects_symlinks_oversized_and_deep_recursion(self) -> None:
        with tempfile.TemporaryDirectory(prefix="policy-hardening-") as tmp:
            base = pathlib.Path(tmp)
            outside = base / "outside.json"
            outside.write_text('{"protected_paths": ["secret"]}', encoding="utf-8")

            # 1. Symlinked manifest.json and symlinked rule file are rejected/skipped
            repo1 = base / "repo1"
            (repo1 / ".harness" / "rules").mkdir(parents=True)
            os.symlink(outside, repo1 / ".harness" / "manifest.json")
            os.symlink(outside, repo1 / ".harness" / "rules" / "link.yml")
            p1 = load_gate_policy(repo1)
            self.assertTrue(p1["ok"])
            self.assertFalse(p1["manifestFound"])
            self.assertIn("Symlinked", p1.get("manifestError", ""))
            self.assertEqual(p1["astGrepRules"], [])

            # 2. Oversized manifest (> 256 KB) and oversized rule file are skipped safely
            repo2 = base / "repo2"
            (repo2 / ".harness" / "rules").mkdir(parents=True)
            (repo2 / ".harness" / "manifest.json").write_text("{" + (" " * (300 * 1024)) + "}", encoding="utf-8")
            (repo2 / ".harness" / "rules" / "huge.yml").write_text("id: huge\n" + ("#x\n" * 120_000), encoding="utf-8")
            p2 = load_gate_policy(repo2)
            self.assertTrue(p2["ok"])
            self.assertIn("maximum allowed size", p2.get("manifestError", ""))
            self.assertEqual(p2["astGrepRules"], [])

            # 3. Deeply nested JSON triggering RecursionError is caught cleanly
            repo3 = base / "repo3"
            (repo3 / ".harness").mkdir(parents=True)
            deep_json = ("[" * 2500) + ("]" * 2500)
            (repo3 / ".harness" / "manifest.json").write_text(deep_json, encoding="utf-8")
            p3 = load_gate_policy(repo3)
            self.assertTrue(p3["ok"])
            self.assertTrue(p3.get("manifestError"))


class VisualArtifactsSecurityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="visual-artifacts-test-")
        self.addCleanup(self._tmp.cleanup)
        self.base_dir = pathlib.Path(self._tmp.name)
        self.repo_dir = self.base_dir / "repo"
        self.repo_dir.mkdir(parents=True)
        self.home_dir = self.base_dir / "lens-home"
        self.home_dir.mkdir(parents=True)
        self.bounty_id = "dlv-20261205-visual-1a2b"
        self.bounty_root = artifacts_root_for_bounty(
            self.repo_dir,
            self.bounty_id,
            agent_lens_home=self.home_dir,
        )

    def _write_pair(self, attempt_id: str, filename: str = "desktop-bounties.png") -> pathlib.Path:
        for side in ("base", "head"):
            side_dir = self.bounty_root / attempt_id / side
            side_dir.mkdir(parents=True, exist_ok=True)
            (side_dir / filename).write_bytes(_TINY_PNG)
        return self.bounty_root / attempt_id

    def test_resolve_valid_png_and_list_artifacts(self) -> None:
        attempt_dir = self._write_pair("attempt-1-20261205T080000Z", "desktop-bounties.png")
        self._write_pair("attempt-1-20261205T080000Z", "mobile-bounties.png")
        (attempt_dir / "manifest.json").write_text(
            json.dumps(
                {
                    "attemptId": "attempt-1-20261205T080000Z",
                    "capturedAt": "2026-12-05T08:00:00Z",
                    "captures": [
                        {"filename": "desktop-bounties.png", "viewport": "1440x900", "route": "/bounties"},
                        {"filename": "mobile-bounties.png", "viewport": "390x844", "route": "/bounties"},
                    ],
                }
            ),
            encoding="utf-8",
        )

        resolved = resolve_artifact_file(
            self.repo_dir,
            self.bounty_id,
            "attempt-1-20261205T080000Z/base/desktop-bounties.png",
            agent_lens_home=self.home_dir,
        )
        self.assertTrue(resolved.is_file())
        self.assertEqual(resolved.read_bytes(), _TINY_PNG)

        items = list_visual_artifacts(self.repo_dir, self.bounty_id, agent_lens_home=self.home_dir)
        self.assertEqual(len(items), 2)
        viewports = {item["viewport"] for item in items}
        self.assertEqual(viewports, {"1440x900", "390x844"})
        for item in items:
            self.assertEqual(item["attemptId"], "attempt-1-20261205T080000Z")
            self.assertEqual(item["route"], "/bounties")
            self.assertEqual(item["capturedAt"], "2026-12-05T08:00:00Z")
            self.assertTrue(item["baseUrl"].startswith(f"/api/bounties/{self.bounty_id}/artifacts/"))
            self.assertTrue(item["headUrl"].endswith(".png"))

    def test_resolve_rejects_traversal_non_png_and_bad_ids(self) -> None:
        self._write_pair("attempt-1", "desktop-bounties.png")
        (self.bounty_root / "attempt-1" / "base" / "notes.txt").write_text("secret", encoding="utf-8")

        for bad_rel in (
            "../secret.png",
            "attempt-1/../../secret.png",
            "/etc/passwd.png",
            "attempt-1/base/notes.txt",
            "attempt-1/other/desktop-bounties.png",
            "attempt-1/base/desktop-bounties.PNG",
            "attempt-1\\base\\desktop-bounties.png",
            "attempt-1/base/sub/desktop-bounties.png",
            "",
        ):
            with self.assertRaises(BountyError) as ctx:
                resolve_artifact_file(
                    self.repo_dir,
                    self.bounty_id,
                    bad_rel,
                    agent_lens_home=self.home_dir,
                )
            self.assertIn(ctx.exception.status_code, (400, 403))

        with self.assertRaises(BountyParseError):
            resolve_artifact_file(
                self.repo_dir,
                "../escape",
                "attempt-1/base/desktop-bounties.png",
                agent_lens_home=self.home_dir,
            )

    def test_resolve_rejects_symlink_escape(self) -> None:
        outside_png = self.base_dir / "outside.png"
        outside_png.write_bytes(_TINY_PNG)
        base_dir = self.bounty_root / "attempt-1" / "base"
        base_dir.mkdir(parents=True, exist_ok=True)
        link_file = base_dir / "escape.png"
        os.symlink(outside_png, link_file)

        with self.assertRaises(BountyError) as ctx:
            resolve_artifact_file(
                self.repo_dir,
                self.bounty_id,
                "attempt-1/base/escape.png",
                agent_lens_home=self.home_dir,
            )
        self.assertEqual(ctx.exception.status_code, 403)

    def test_resolve_rejects_ancestor_symlink_escape(self) -> None:
        from lens_data.bounty.models import compute_repo_hash

        outside_dir = self.base_dir / "outside-tree"
        (outside_dir / "attempt-1" / "base").mkdir(parents=True)
        (outside_dir / "attempt-1" / "base" / "stolen.png").write_bytes(_TINY_PNG)
        (outside_dir / "attempt-1" / "head").mkdir(parents=True)
        (outside_dir / "attempt-1" / "head" / "stolen.png").write_bytes(_TINY_PNG)

        # Case A: symlinked <bounty_id> dir
        repo_hash = compute_repo_hash(self.repo_dir)
        repo_art_dir = self.home_dir / "artifacts" / repo_hash
        repo_art_dir.mkdir(parents=True, exist_ok=True)
        bounty_link = repo_art_dir / "dlv-symlink-bounty"
        os.symlink(outside_dir, bounty_link)

        with self.assertRaises(BountyError) as ctx_a:
            resolve_artifact_file(
                self.repo_dir,
                "dlv-symlink-bounty",
                "attempt-1/base/stolen.png",
                agent_lens_home=self.home_dir,
            )
        self.assertEqual(ctx_a.exception.status_code, 403)
        self.assertEqual(
            list_visual_artifacts(self.repo_dir, "dlv-symlink-bounty", agent_lens_home=self.home_dir),
            [],
        )

        # Case B: symlinked <repo_hash> ancestor dir
        home2 = self.base_dir / "home-ancestor-link"
        (home2 / "artifacts").mkdir(parents=True)
        outside_repo_root = self.base_dir / "outside-repo-root"
        (outside_repo_root / self.bounty_id / "attempt-1" / "base").mkdir(parents=True)
        (outside_repo_root / self.bounty_id / "attempt-1" / "base" / "stolen.png").write_bytes(_TINY_PNG)
        os.symlink(outside_repo_root, home2 / "artifacts" / repo_hash)

        with self.assertRaises(BountyError) as ctx_b:
            resolve_artifact_file(
                self.repo_dir,
                self.bounty_id,
                "attempt-1/base/stolen.png",
                agent_lens_home=home2,
            )
        self.assertEqual(ctx_b.exception.status_code, 403)
        self.assertEqual(
            list_visual_artifacts(self.repo_dir, self.bounty_id, agent_lens_home=home2),
            [],
        )

    def test_capture_lock_busy_running_bounty_and_missing_chromium_503(self) -> None:
        from unittest import mock as umock
        from lens_data.bounty.models import compute_repo_hash
        from lens_data.bounty.visual import (
            _run_probe_for_side,
            _visual_capture_lock,
            capture_visual_diff,
        )

        # Non-blocking lock contention returns 409 visual_capture_busy
        repo_hash = compute_repo_hash(self.repo_dir)
        with _visual_capture_lock(self.home_dir, repo_hash):
            with self.assertRaises(BountyError) as ctx_busy:
                with _visual_capture_lock(self.home_dir, repo_hash):
                    self.fail("Nested lock acquisition should fail non-blockingly")
        self.assertEqual(ctx_busy.exception.status_code, 409)
        self.assertEqual(ctx_busy.exception.code, "visual_capture_busy")

        # Missing Chromium binary maps to 503 visual_probe_unavailable
        with umock.patch(
            "lens_data.bounty.visual._run_subprocess_with_pgid",
            return_value=(1, "", "Error: Executable doesn't exist at /ms-playwright/chromium; please run playwright install"),
        ):
            with self.assertRaises(BountyError) as ctx_503:
                _run_probe_for_side(
                    self.repo_dir,
                    self.repo_dir,
                    self.base_dir / "out",
                    py_exec="python3",
                    manifest_cmd="",
                    timeout_sec=10.0,
                )
        self.assertEqual(ctx_503.exception.status_code, 503)
        self.assertEqual(ctx_503.exception.code, "visual_probe_unavailable")

        # RUNNING bounty rejected with 409 bounty_running
        with umock.patch(
            "lens_data.bounty.visual.check_visual_probe_availability",
            return_value=(True, ""),
        ), umock.patch(
            "lens_data.bounty.visual.BountyLedger.get_bounty",
            return_value={"id": self.bounty_id, "status": "RUNNING", "base_commit": "abc1234"},
        ):
            with self.assertRaises(BountyError) as ctx_run:
                capture_visual_diff(self.repo_dir, self.bounty_id, agent_lens_home=self.home_dir)
        self.assertEqual(ctx_run.exception.status_code, 409)
        self.assertEqual(ctx_run.exception.code, "bounty_running")

    def test_resolve_missing_file_returns_404(self) -> None:
        with self.assertRaises(BountyError) as ctx:
            resolve_artifact_file(
                self.repo_dir,
                self.bounty_id,
                "attempt-9/base/missing.png",
                agent_lens_home=self.home_dir,
            )
        self.assertEqual(ctx.exception.status_code, 404)


class PolicyAndVisualHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="policy-visual-http-")
        self.addCleanup(self._tmp.cleanup)
        self.base_dir = pathlib.Path(self._tmp.name)
        self.home_dir = self.base_dir / "lens-home"
        self.home_dir.mkdir(parents=True)
        self.repo_root = pathlib.Path(__file__).resolve().parent.parent
        from lens_data.session_store import SessionStore

        self.store = SessionStore(home_dir=self.base_dir / "fake-home")

    def test_get_policy_live_and_rejects_unconfigured_repo(self) -> None:
        from lens_data.server import dispatch_request

        status, _hdrs, body = dispatch_request(
            "GET",
            "/api/bounties/policy",
            self.store,
            repo_path=self.repo_root,
            agent_lens_home=self.home_dir,
        )
        self.assertEqual(status, 200)
        payload = json.loads(body.decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["manifestFound"])
        self.assertEqual(len(payload["stages"]), 7)
        self.assertGreater(len(payload["astGrepRules"]), 0)

        # Arbitrary unverified ?repo= outside configured repo must be 403
        other_dir = self.base_dir / "other-repo"
        other_dir.mkdir(parents=True)
        status_bad, _hdrs_bad, body_bad = dispatch_request(
            "GET",
            f"/api/bounties/policy?repo={other_dir}",
            self.store,
            repo_path=self.repo_root,
            agent_lens_home=self.home_dir,
        )
        self.assertEqual(status_bad, 403)
        self.assertEqual(json.loads(body_bad.decode("utf-8"))["error"], "repo_not_allowed")

    def test_get_policy_mock_only(self) -> None:
        from lens_data.server import dispatch_request

        status, _hdrs, body = dispatch_request(
            "GET",
            "/api/bounties/policy",
            self.store,
            repo_path=self.repo_root,
            mock_only=True,
            agent_lens_home=self.home_dir,
        )
        self.assertEqual(status, 200)
        payload = json.loads(body.decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["stages"]), 7)

    def test_get_artifact_png_and_security_guards(self) -> None:
        from lens_data.server import dispatch_request

        bounty_id = "dlv-20261205-http-99aa"
        root = artifacts_root_for_bounty(self.repo_root, bounty_id, agent_lens_home=self.home_dir)
        base_dir = root / "attempt-1" / "base"
        base_dir.mkdir(parents=True)
        (base_dir / "desktop-bounties.png").write_bytes(_TINY_PNG)
        (base_dir / "secret.txt").write_text("nope", encoding="utf-8")

        status, headers, body = dispatch_request(
            "GET",
            f"/api/bounties/{bounty_id}/artifacts/attempt-1/base/desktop-bounties.png",
            self.store,
            repo_path=self.repo_root,
            agent_lens_home=self.home_dir,
        )
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "image/png")
        self.assertEqual(body, _TINY_PNG)

        # Reject non-png and traversal
        for bad_url in (
            f"/api/bounties/{bounty_id}/artifacts/attempt-1/base/secret.txt",
            f"/api/bounties/{bounty_id}/artifacts/attempt-1/../../etc/passwd.png",
            f"/api/bounties/{bounty_id}/artifacts/%2e%2e/escape.png",
        ):
            st, _h, _b = dispatch_request(
                "GET",
                bad_url,
                self.store,
                repo_path=self.repo_root,
                agent_lens_home=self.home_dir,
            )
            self.assertIn(st, (400, 403))

        # Mock-only mode never reads host disk artifacts
        st_mock, _h_mock, _b_mock = dispatch_request(
            "GET",
            f"/api/bounties/{bounty_id}/artifacts/attempt-1/base/desktop-bounties.png",
            self.store,
            repo_path=self.repo_root,
            mock_only=True,
            agent_lens_home=self.home_dir,
        )
        self.assertEqual(st_mock, 404)

    def test_post_visual_diff_csrf_and_mock_only_and_unavailable(self) -> None:
        from unittest import mock as umock
        from lens_data.server import dispatch_request

        # Non-localhost Origin rejected with 403
        st_csrf, _h, _b = dispatch_request(
            "POST",
            "/api/bounties/dlv-1/visual-diff",
            self.store,
            origin="https://evil.example",
            host="127.0.0.1:4318",
            repo_path=self.repo_root,
            agent_lens_home=self.home_dir,
        )
        self.assertEqual(st_csrf, 403)

        # Mock-only POST rejected with 403
        st_mock, _h, _b = dispatch_request(
            "POST",
            "/api/bounties/dlv-1/visual-diff",
            self.store,
            origin="http://127.0.0.1:4318",
            host="127.0.0.1:4318",
            repo_path=self.repo_root,
            mock_only=True,
            agent_lens_home=self.home_dir,
        )
        self.assertEqual(st_mock, 403)

        # When Playwright/probe unavailable, returns 503 with clear reason
        with umock.patch(
            "lens_data.bounty.visual.check_visual_probe_availability",
            return_value=(False, "Playwright not installed"),
        ):
            st_503, _h, body_503 = dispatch_request(
                "POST",
                "/api/bounties/dlv-1/visual-diff",
                self.store,
                origin="http://127.0.0.1:4318",
                host="127.0.0.1:4318",
                repo_path=self.repo_root,
                agent_lens_home=self.home_dir,
            )
            self.assertEqual(st_503, 503)
            err_payload = json.loads(body_503.decode("utf-8"))
            self.assertEqual(err_payload["error"], "visual_probe_unavailable")
            self.assertIn("Playwright", err_payload["message"])


if __name__ == "__main__":
    unittest.main()
