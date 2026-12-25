"""Unit & integration tests for Bounty Bundle protocol, second-0 preflight, batch import, CLI, HTTP API, and bounty-author skill."""

from __future__ import annotations

import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.bounty.bundle import (  # noqa: E402
    format_preflight_text,
    import_bounty_bundle,
    load_bounty_bundle_from_path,
    parse_bounty_bundle,
    paths_overlap,
    preflight_bounty_bundle,
)
from lens_data.bounty.engine import cli_main, resume_bounty  # noqa: E402
from lens_data.bounty.ledger import BountyLedger  # noqa: E402
from lens_data.bounty.models import (  # noqa: E402
    BountyError,
    BountyParseError,
    BountySpec,
    compute_repo_hash,
    parse_bounty_markdown,
    render_bounty_markdown,
)
from lens_data.server import dispatch_request  # noqa: E402
from lens_data.session_store import SessionStore  # noqa: E402


def _init_git_repo(
    repo: pathlib.Path,
    *,
    protected_paths: list[str] | None = None,
    gate_cmd: str = "python3 -c 'print(1)'",
) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "test@agent-lens.local"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Agent Lens Test"], cwd=str(repo), check=True)
    (repo / ".harness").mkdir(parents=True, exist_ok=True)
    (repo / ".harness" / "manifest.json").write_text(
        json.dumps(
            {
                "protected_paths": protected_paths
                or [".harness/manifest.json", ".harness/ui_smoke_probe.py", "tests/"],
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


_EDIT_APP_RUNNER_CMD = (
    "python3 -c \"import pathlib; p=pathlib.Path('app.py'); "
    "p.write_text(p.read_text(encoding='utf-8') + '# updated\\n', encoding='utf-8')\""
)


class TestBountyBundlePreflight(unittest.TestCase):
    def test_single_bounty_schema_round_trip(self) -> None:
        spec = BountySpec(
            id="dlv-schema-fields",
            mode="deliver",
            max_strikes=2,
            objective="Update session caching safely.",
            hard_invariants=("All existing unit tests pass",),
            repo="agent-lens",
            touch_scope=("lens_data/session_store.py", "web/src/components/manage/*"),
            sensitive_paths=(".github/workflows/ci.yml",),
            allowed_sensitive_paths=(".github/workflows/ci.yml",),
        )
        rendered = render_bounty_markdown(spec)
        parsed = parse_bounty_markdown(rendered)
        self.assertEqual(parsed.id, spec.id)
        self.assertEqual(parsed.repo, "agent-lens")
        self.assertEqual(parsed.touch_scope, spec.touch_scope)
        self.assertEqual(parsed.sensitive_paths, spec.sensitive_paths)
        self.assertEqual(parsed.allowed_sensitive_paths, spec.allowed_sensitive_paths)

    def test_paths_overlap_precision(self) -> None:
        self.assertTrue(paths_overlap("web/src/styles/*", "web/src/styles/bounty-hall.css"))
        self.assertTrue(paths_overlap("web/src/**", "web/src/components/BountyHall.tsx"))
        self.assertTrue(paths_overlap("web/src/styles", "web/src/styles/tokens.css"))
        self.assertTrue(paths_overlap(".harness/", ".harness/ui_smoke_probe.py"))
        self.assertTrue(paths_overlap("tests/", "tests/test_goal01.py"))

        self.assertFalse(paths_overlap("web/src/styles/*.css", "web/src/styles/*.ts"))
        self.assertFalse(paths_overlap("web/src/styles", "web/src/styles-extra/a.css"))
        self.assertFalse(paths_overlap("lens_data/session_store.py", "lens_data/config_scanner.py"))
        self.assertFalse(paths_overlap("web/src/components/manage/*", "web/src/components/drawers/*"))
        self.assertFalse(paths_overlap("web/**/*.css", "web/src/a.ts"))
        self.assertFalse(paths_overlap("lens_data/*.py", "lens_data/bounty/x.py"))
        self.assertTrue(paths_overlap("web/**/*.css", "web/src/a.css"))
        self.assertTrue(paths_overlap("lens_data/*.py", "lens_data/server.py"))

    def test_parse_markdown_fenced_json_index_and_directory_bundles(self) -> None:
        md_bundle = """# Nightly Plan

---
id: dlv-one
title: First task
mode: deliver
repo: repo-a
touch_scope:
  - src/a.py
---

## Objective
Implement feature A.

## Hard Invariants
- Tests pass

===
---
id: dlv-two
title: Second task
mode: explore
repo: repo-b
touch_scope:
  - src/b.py
---

## Objective
Explore feature B.

## Hard Invariants
- Keep exploration isolated
"""
        parsed_md = parse_bounty_bundle(md_bundle)
        self.assertEqual(parsed_md["format"], "markdown")
        self.assertEqual(parsed_md["title"], "Nightly Plan")
        self.assertEqual([s.id for s in parsed_md["specs"]], ["dlv-one", "dlv-two"])

        fenced_bundle = (
            "Here is the plan:\n\n```bounty\n---\nid: dlv-fenced\nmode: deliver\n---\n\n"
            "## Objective\nFenced block task.\n\n## Hard Invariants\n- Pass gate\n```\n"
        )
        parsed_fenced = parse_bounty_bundle(fenced_bundle)
        self.assertEqual([s.id for s in parsed_fenced["specs"]], ["dlv-fenced"])

        json_bundle = json.dumps(
            {
                "version": 1,
                "bundleId": "plan-json-1",
                "title": "JSON Plan",
                "defaultRepo": "repo-a",
                "tasks": [
                    {
                        "id": "dlv-json-1",
                        "mode": "deliver",
                        "touch_scope": ["app.py"],
                        "objective": "Update app.py value.",
                        "hard_invariants": ["Keep syntax valid"],
                    }
                ],
            }
        )
        parsed_json = parse_bounty_bundle(json_bundle)
        self.assertEqual(parsed_json["format"], "json")
        self.assertEqual(parsed_json["bundleId"], "plan-json-1")
        self.assertEqual(parsed_json["specs"][0].repo, "repo-a")

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            bdir = root / ".bounties"
            bdir.mkdir()
            (bdir / "dlv-idx-1.bounty.md").write_text(
                "---\nid: dlv-idx-1\nmode: deliver\n---\n\n## Objective\nFirst linked task.\n",
                encoding="utf-8",
            )
            (bdir / "dlv-idx-2.bounty.md").write_text(
                "---\nid: dlv-idx-2\nmode: deliver\n---\n\n## Objective\nSecond linked task.\n",
                encoding="utf-8",
            )
            idx_file = root / "INDEX.md"
            idx_file.write_text(
                "# Linked Index\n\n- [Task 1](.bounties/dlv-idx-1.bounty.md)\n- [Task 2](.bounties/dlv-idx-2.bounty.md)\n",
                encoding="utf-8",
            )
            from_idx = load_bounty_bundle_from_path(idx_file)
            self.assertEqual(from_idx["format"], "index_markdown")
            self.assertEqual([s.id for s in from_idx["specs"]], ["dlv-idx-1", "dlv-idx-2"])

            from_dir = load_bounty_bundle_from_path(bdir)
            self.assertEqual(from_dir["format"], "directory")
            self.assertEqual([s.id for s in from_dir["specs"]], ["dlv-idx-1", "dlv-idx-2"])

        with self.assertRaises(BountyParseError):
            parse_bounty_bundle("")

    def test_preflight_catches_protected_sensitive_and_same_repo_overlaps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo_a = root / "alpha"
            repo_b = root / "beta"
            home = root / "home"
            _init_git_repo(repo_a)
            _init_git_repo(repo_b)

            plan = json.dumps(
                {
                    "version": 1,
                    "title": "Mixed Risk Plan",
                    "tasks": [
                        {
                            "id": "dlv-green-clean",
                            "repo": "alpha",
                            "touch_scope": ["src/cache.py"],
                            "objective": "Add read-only cache without altering tests/ or .harness/manifest.json.",
                            "hard_invariants": ["Tests pass"],
                        },
                        {
                            "id": "dlv-overlap-1",
                            "repo": "alpha",
                            "touch_scope": ["web/src/styles/*"],
                            "sensitive_paths": [".github/workflows/ci.yml"],
                            "objective": "Update shared stylesheet and CI check.",
                            "hard_invariants": ["Zero overflow"],
                        },
                        {
                            "id": "dlv-overlap-2",
                            "repo": "alpha",
                            "touch_scope": ["web/src/styles/bounty-hall.css"],
                            "objective": "Polish modal spacing in bounty-hall.css.",
                            "hard_invariants": ["Zero raw colors"],
                        },
                        {
                            "id": "dlv-protected-harness",
                            "repo": "alpha",
                            "touch_scope": [".harness/ui_smoke_probe.py"],
                            "objective": "Extend .harness/ui_smoke_probe.py bilingual assertions.",
                            "hard_invariants": ["Manual approval required"],
                        },
                        {
                            "id": "dlv-cross-repo",
                            "repo": "beta",
                            "touch_scope": ["web/src/styles/bounty-hall.css"],
                            "objective": "Independent change in beta repo.",
                            "hard_invariants": ["Beta tests pass"],
                        },
                    ],
                }
            )

            report = preflight_bounty_bundle(
                plan,
                default_repo=repo_a,
                allowed_repos=[repo_a, repo_b],
                agent_lens_home=home,
            )
            self.assertTrue(report["ok"])
            self.assertFalse(report["ready"])
            by_id = {t["id"]: t for t in report["tasks"]}

            # Negated clause ("without altering tests/ or .harness/manifest.json") must NOT false-positive!
            self.assertEqual(by_id["dlv-green-clean"]["riskLevel"], "green")
            self.assertEqual(by_id["dlv-green-clean"]["protectedHits"], [])

            # Sensitive path caught for pre-authorization
            self.assertEqual(by_id["dlv-overlap-1"]["riskLevel"], "amber")
            self.assertIn(".github/workflows/ci.yml", by_id["dlv-overlap-1"]["sensitiveHits"])

            # Protected harness path caught at second 0 with defaultDeferred=True
            self.assertEqual(by_id["dlv-protected-harness"]["riskLevel"], "red")
            self.assertEqual(by_id["dlv-protected-harness"]["recommendedAction"], "defer_manual")
            self.assertTrue(by_id["dlv-protected-harness"]["defaultDeferred"])
            self.assertIn(".harness/ui_smoke_probe.py", by_id["dlv-protected-harness"]["protectedHits"])

            # Overlap detected ONLY between alpha tasks, NOT with beta repo!
            self.assertEqual(len(report["conflicts"]), 1)
            self.assertEqual(report["conflicts"][0]["taskA"], "dlv-overlap-1")
            self.assertEqual(report["conflicts"][0]["taskB"], "dlv-overlap-2")
            self.assertEqual(len(report["suggestedChainEdges"]), 1)
            self.assertEqual(report["suggestedChainEdges"][0], {"from": "dlv-overlap-2", "dependsOn": "dlv-overlap-1"})

            # Cross-repo task stays green with zero conflicts
            self.assertEqual(by_id["dlv-cross-repo"]["riskLevel"], "green")
            self.assertEqual(by_id["dlv-cross-repo"]["repoName"], "beta")

            # Human-readable CLI formatter works cleanly
            text_out = format_preflight_text(report)
            self.assertIn("PROTECTED (defer/manual): .harness/ui_smoke_probe.py", text_out)
            self.assertIn("dlv-overlap-1 <-> dlv-overlap-2", text_out)

    def test_import_multi_repo_defer_protected_pre_auth_auto_chain_and_resume(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo_a = root / "alpha"
            repo_b = root / "beta"
            home = root / "home"
            _init_git_repo(repo_a)
            _init_git_repo(repo_b)

            plan = json.dumps(
                {
                    "version": 1,
                    "title": "Overnight Dispatch",
                    "tasks": [
                        {
                            "id": "dlv-a-1",
                            "repo": "alpha",
                            "touch_scope": ["app.py"],
                            "sensitive_paths": [".github/workflows/ci.yml"],
                            "objective": "Task A1 in alpha.",
                            "hard_invariants": ["Keep gate green"],
                        },
                        {
                            "id": "dlv-a-2",
                            "repo": "alpha",
                            "touch_scope": ["app.py"],
                            "objective": "Task A2 overlapping app.py in alpha.",
                            "hard_invariants": ["Keep gate green"],
                        },
                        {
                            "id": "dlv-a-protected",
                            "repo": "alpha",
                            "touch_scope": [".harness/ui_smoke_probe.py"],
                            "objective": "Task touching .harness/ui_smoke_probe.py.",
                            "hard_invariants": ["Manual trigger only"],
                        },
                        {
                            "id": "dlv-b-1",
                            "repo": "beta",
                            "touch_scope": ["app.py"],
                            "objective": "Task B1 in beta.",
                            "hard_invariants": ["Keep gate green"],
                        },
                    ],
                }
            )

            res = import_bounty_bundle(
                plan,
                default_repo=repo_a,
                allowed_repos=[repo_a, repo_b],
                agent_lens_home=home,
                defer_protected=True,
                apply_suggested_chain=True,
                pre_authorized_paths={"dlv-a-1": [".github/workflows/ci.yml"]},
                run_sync=True,
                runner_cmd=_EDIT_APP_RUNNER_CMD,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["importedCount"], 4)
            self.assertEqual(res["deferredCount"], 1)
            self.assertEqual(len(res["dagIdsByRepo"]), 2)

            ledger = BountyLedger(home)
            rh_a = compute_repo_hash(repo_a)
            rh_b = compute_repo_hash(repo_b)

            row_a1 = ledger.get_bounty(rh_a, "dlv-a-1")
            row_a2 = ledger.get_bounty(rh_a, "dlv-a-2")
            row_ap = ledger.get_bounty(rh_a, "dlv-a-protected")
            row_b1 = ledger.get_bounty(rh_b, "dlv-b-1")
            assert row_a1 and row_a2 and row_ap and row_b1

            # Pre-authorized sensitive path was persisted to allowed_sensitive_paths_json
            self.assertEqual(json.loads(row_a1["allowed_sensitive_paths_json"]), [".github/workflows/ci.yml"])
            # Auto-chain serialized dlv-a-2 after dlv-a-1
            self.assertEqual(json.loads(row_a2["depends_on_json"]), ["dlv-a-1"])
            self.assertEqual(row_a2["status"], "PENDING")
            # Protected task deferred as PAUSED without blocking green tasks
            self.assertEqual(row_ap["status"], "PAUSED")
            self.assertEqual(row_ap["phase"], "awaiting_manual_approval")
            self.assertEqual(row_ap["worktree_path"], "")
            # Cross-repo task in beta launched and passed
            self.assertEqual(row_b1["status"], "READY_TO_MERGE")

            # Later, human manually resumes the deferred PAUSED task without worktree_missing error!
            resumed = resume_bounty(
                repo_a,
                "dlv-a-protected",
                run_sync=True,
                agent_lens_home=home,
                runner_cmd=_EDIT_APP_RUNNER_CMD,
            )
            self.assertTrue(resumed["ok"])
            row_ap_after = ledger.get_bounty(rh_a, "dlv-a-protected")
            assert row_ap_after is not None
            self.assertEqual(row_ap_after["status"], "READY_TO_MERGE")

    def test_http_api_preflight_and_mock_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "demo-repo"
            home = root / "home"
            _init_git_repo(repo)
            store = SessionStore(home_dir=root / "fake_home")

            sample_md = (
                "---\nid: dlv-http-1\nmode: deliver\ntouch_scope:\n  - .harness/ui_smoke_probe.py\n---\n\n"
                "## Objective\nUpdate .harness/ui_smoke_probe.py smoke checks.\n"
            )
            body = json.dumps({"content": sample_md}).encode("utf-8")

            # 1. Mock-only preflight works read-only and NEVER creates ledger.db
            status_pf_mock, _hdrs, raw_pf_mock = dispatch_request(
                "POST",
                "/api/bounties/bundle/preflight",
                store,
                repo_path=repo,
                agent_lens_home=home,
                mock_only=True,
                body=body,
                origin="http://127.0.0.1:4318",
            )
            self.assertEqual(status_pf_mock, 200)
            data_pf_mock = json.loads(raw_pf_mock.decode("utf-8"))
            self.assertEqual(data_pf_mock["tasks"][0]["riskLevel"], "red")
            self.assertFalse((home / "ledger.db").exists())

            # 2. Mock-only import remains strictly 403 read-only
            status_imp_mock, _hdrs, _raw_imp_mock = dispatch_request(
                "POST",
                "/api/bounties/bundle/import",
                store,
                repo_path=repo,
                agent_lens_home=home,
                mock_only=True,
                body=body,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
            )
            self.assertEqual(status_imp_mock, 403)
            self.assertFalse((home / "ledger.db").exists())

            # 3. Live dry-run import via HTTP API
            dry_body = json.dumps({"content": sample_md, "deferProtected": True, "dryRun": True}).encode("utf-8")
            status_dry, _hdrs, raw_dry = dispatch_request(
                "POST",
                "/api/bounties/bundle/import",
                store,
                repo_path=repo,
                agent_lens_home=home,
                mock_only=False,
                body=dry_body,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
            )
            self.assertEqual(status_dry, 200)
            dry_data = json.loads(raw_dry.decode("utf-8"))
            self.assertTrue(dry_data["dryRun"])
            self.assertEqual(dry_data["deferredCount"], 1)

    def test_cli_preflight_and_dry_run_import(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "cli-repo"
            home = root / "home"
            _init_git_repo(repo)

            plan_file = root / "plan.md"
            plan_file.write_text(
                "---\nid: dlv-cli-1\nmode: deliver\ntouch_scope:\n  - app.py\n---\n\n"
                "## Objective\nUpdate app.py.\n\n## Hard Invariants\n- Pass gate\n",
                encoding="utf-8",
            )

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_pf = cli_main(["preflight", str(plan_file), "--repo", str(repo), "--agent-lens-home", str(home), "--json"])
            self.assertEqual(rc_pf, 0)
            pf_json = json.loads(buf.getvalue())
            self.assertTrue(pf_json["ready"])

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc_imp = cli_main(
                    [
                        "import",
                        str(plan_file),
                        "--repo",
                        str(repo),
                        "--agent-lens-home",
                        str(home),
                        "--dry-run",
                        "--json",
                    ]
                )
            self.assertEqual(rc_imp, 0)
            imp_json = json.loads(buf2.getvalue())
            self.assertTrue(imp_json["ok"])
            self.assertEqual(imp_json["launchedCount"], 1)

    def test_cross_repo_dependency_blocked_in_preflight_and_import(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo_a = root / "alpha"
            repo_b = root / "beta"
            home = root / "home"
            _init_git_repo(repo_a)
            _init_git_repo(repo_b)

            plan = json.dumps(
                {
                    "version": 1,
                    "title": "Cross-repo dep plan",
                    "tasks": [
                        {
                            "id": "dlv-b-api",
                            "repo": "beta",
                            "touch_scope": ["app.py"],
                            "objective": "Add API endpoint in beta.",
                            "hard_invariants": ["Beta tests pass"],
                        },
                        {
                            "id": "dlv-a-ui",
                            "repo": "alpha",
                            "depends_on": ["dlv-b-api"],
                            "touch_scope": ["app.py"],
                            "objective": "Consume beta API in alpha.",
                            "hard_invariants": ["Alpha tests pass"],
                        },
                    ],
                }
            )

            report = preflight_bounty_bundle(
                plan,
                default_repo=repo_a,
                allowed_repos=[repo_a, repo_b],
                agent_lens_home=home,
            )
            self.assertFalse(report["ok"])
            self.assertFalse(report["ready"])
            by_id = {t["id"]: t for t in report["tasks"]}
            self.assertEqual(by_id["dlv-b-api"]["blockingIssues"], [])
            self.assertEqual(by_id["dlv-a-ui"]["riskLevel"], "red")
            self.assertFalse(by_id["dlv-a-ui"]["defaultSelected"])
            self.assertTrue(
                any("Cross-repo dependency 'dlv-b-api'" in msg for msg in by_id["dlv-a-ui"]["blockingIssues"]),
                by_id["dlv-a-ui"]["blockingIssues"],
            )
            # Waves must not falsely serialize cross-repo tasks into Wave 2
            self.assertEqual(by_id["dlv-a-ui"]["wave"], 1)
            self.assertEqual(len(report["waves"]), 1)

            with self.assertRaises(BountyError) as ctx_all:
                import_bounty_bundle(
                    plan,
                    default_repo=repo_a,
                    allowed_repos=[repo_a, repo_b],
                    agent_lens_home=home,
                    dry_run=True,
                )
            self.assertEqual(ctx_all.exception.code, "preflight_blocked")

            with self.assertRaises(BountyError) as ctx_sel:
                import_bounty_bundle(
                    plan,
                    default_repo=repo_a,
                    allowed_repos=[repo_a, repo_b],
                    agent_lens_home=home,
                    selected_ids=["dlv-b-api", "dlv-a-ui"],
                    dry_run=True,
                )
            self.assertEqual(ctx_sel.exception.code, "preflight_blocked")

    def test_unselected_dependency_rejected_on_import(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "alpha"
            home = root / "home"
            _init_git_repo(repo)

            plan = json.dumps(
                {
                    "version": 1,
                    "title": "Dependent pair",
                    "tasks": [
                        {
                            "id": "dlv-base",
                            "repo": "alpha",
                            "touch_scope": ["app.py"],
                            "objective": "Create base helper.",
                            "hard_invariants": ["Tests pass"],
                        },
                        {
                            "id": "dlv-child",
                            "repo": "alpha",
                            "depends_on": ["dlv-base"],
                            "touch_scope": ["child.py"],
                            "objective": "Use base helper.",
                            "hard_invariants": ["Tests pass"],
                        },
                    ],
                }
            )

            with self.assertRaises(BountyError) as ctx:
                import_bounty_bundle(
                    plan,
                    default_repo=repo,
                    allowed_repos=[repo],
                    agent_lens_home=home,
                    selected_ids=["dlv-child"],
                    dry_run=True,
                )
            self.assertEqual(ctx.exception.code, "unselected_dependency")
            self.assertIn("dlv-base", ctx.exception.message)

    def test_objective_detects_dotenv_sensitive_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "alpha"
            home = root / "home"
            _init_git_repo(repo)

            plan = json.dumps(
                {
                    "version": 1,
                    "title": "Dotenv detection",
                    "tasks": [
                        {
                            "id": "dlv-bare-env",
                            "repo": "alpha",
                            "touch_scope": ["app.py"],
                            "objective": "Update .env and .env.local with new timeout keys.",
                            "hard_invariants": ["Tests pass"],
                        },
                        {
                            "id": "dlv-backtick-env",
                            "repo": "alpha",
                            "touch_scope": ["worker.py"],
                            "objective": "Add feature flag to `.env.production` before deploy.",
                            "hard_invariants": ["Tests pass"],
                        },
                        {
                            "id": "dlv-negated-env",
                            "repo": "alpha",
                            "touch_scope": ["docs.md"],
                            "objective": "Document config flags; do not modify .env or .env.local.",
                            "hard_invariants": ["Tests pass"],
                        },
                    ],
                }
            )

            report = preflight_bounty_bundle(
                plan,
                default_repo=repo,
                allowed_repos=[repo],
                agent_lens_home=home,
            )
            by_id = {t["id"]: t for t in report["tasks"]}
            self.assertEqual(by_id["dlv-bare-env"]["riskLevel"], "amber")
            self.assertIn(".env", by_id["dlv-bare-env"]["sensitiveHits"])
            self.assertIn(".env.local", by_id["dlv-bare-env"]["sensitiveHits"])

            self.assertEqual(by_id["dlv-backtick-env"]["riskLevel"], "amber")
            self.assertIn(".env.production", by_id["dlv-backtick-env"]["sensitiveHits"])

            self.assertEqual(by_id["dlv-negated-env"]["riskLevel"], "green")
            self.assertEqual(by_id["dlv-negated-env"]["sensitiveHits"], [])

    def test_mock_preflight_honors_default_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "demo-repo"
            home = root / "home"
            _init_git_repo(repo)
            store = SessionStore(home_dir=root / "fake_home")

            sample_md = "---\nid: dlv-mock-repo\nmode: deliver\n---\n\n## Objective\nUpdate app.py.\n"
            body = json.dumps({"content": sample_md, "defaultRepo": "/mock/api-service"}).encode("utf-8")
            status, _hdrs, raw = dispatch_request(
                "POST",
                "/api/bounties/bundle/preflight",
                store,
                repo_path=repo,
                agent_lens_home=home,
                mock_only=True,
                body=body,
                origin="http://127.0.0.1:4318",
            )
            self.assertEqual(status, 200)
            data = json.loads(raw.decode("utf-8"))
            self.assertEqual(data["tasks"][0]["repoPath"], "/mock/api-service")
            self.assertEqual(data["tasks"][0]["repoName"], "api-service")

    def test_bounty_author_skill_present_and_well_formed(self) -> None:
        skill_path = REPO_ROOT / ".agents" / "skills" / "bounty-author" / "SKILL.md"
        self.assertTrue(skill_path.is_file(), "Missing bundled bounty-author SKILL.md")
        text = skill_path.read_text(encoding="utf-8")
        self.assertIn("name: bounty-author", text)
        self.assertIn("touch_scope", text)
        self.assertIn("sensitive_paths", text)
        self.assertIn("./scripts/lens preflight", text)


if __name__ == "__main__":
    unittest.main()
