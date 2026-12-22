#!/usr/bin/env python3
"""Unit tests for Goal 03 (multi-repo task pool, validated creation, clean titles) and Goal 06 server routes."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from typing import Any, Dict, Optional, Sequence, Tuple
from urllib.parse import quote

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.bounty.ledger import BountyLedger  # noqa: E402
from lens_data.bounty.models import _derive_title, compute_repo_hash  # noqa: E402
from lens_data.server import dispatch_request, preview_file  # noqa: E402
from lens_data.session_store import SessionStore  # noqa: E402


def _init_git_repo(repo: pathlib.Path, *, gate_cmd: str = "true") -> None:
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


class _StubSkillManager:
    def __init__(self, store_dir: pathlib.Path) -> None:
        self.store_dir = store_dir
        self.calls: list[dict[str, Any]] = []

    def remove_stale_permissions_batch(
        self,
        *,
        raw_path: str = "",
        grant_entries: Optional[Sequence[str]] = None,
        confirm: bool = False,
    ) -> Tuple[int, Dict[str, Any]]:
        self.calls.append(
            {
                "raw_path": raw_path,
                "grant_entries": list(grant_entries) if grant_entries is not None else None,
                "confirm": confirm,
            }
        )
        if not confirm:
            return 400, {"ok": False, "error": "confirmation_required", "message": "Confirmation required."}
        entries = list(grant_entries or [])
        return 200, {
            "ok": True,
            "action": "remove_stale_permissions_batch",
            "removedCount": len(entries),
            "removedEntries": entries,
            "remainingCount": 1,
            "backupPath": "/Users/example/.tmp/backups/config.json",
            "message": f"Backed up config.json and removed {len(entries)} stale allowlist grant(s)",
        }


class TestGoal03MultiRepoAndServerRoutes(unittest.TestCase):
    def test_derive_title_strips_slash_command_prefixes_and_heals_legacy_rows(self) -> None:
        self.assertEqual(
            _derive_title("Use the /swarm \nExtend scan_configured_hooks() cleanly", "dlv-1"),
            "Extend scan_configured_hooks() cleanly",
        )
        self.assertEqual(
            _derive_title("Use the /swarm to redesign the Tasks view", "dlv-2"),
            "Redesign the Tasks view",
        )
        self.assertEqual(
            _derive_title("/goal: Fix retry counting in gate report", "dlv-3"),
            "Fix retry counting in gate report",
        )
        self.assertEqual(
            _derive_title("Please invoke /plan workflow for auth cleanup", "dlv-4"),
            "Auth cleanup",
        )
        self.assertEqual(
            _derive_title("Use the /swarm", "dlv-fallback"),
            "dlv-fallback",
        )

        with tempfile.TemporaryDirectory(prefix="goal03-title-") as td:
            root = pathlib.Path(td)
            repo = root / "repo-alpha"
            home = root / "home"
            _init_git_repo(repo)
            ledger = BountyLedger(home)
            rh = compute_repo_hash(repo)
            row = ledger.create_bounty(
                repo_hash=rh,
                repo_path=str(repo),
                bounty_id="dlv-legacy-title",
                bounty_file=str(repo / ".bounties" / "dlv-legacy-title.bounty.md"),
                title="Use the /swarm",
                mode="deliver",
                status="READY_TO_MERGE",
                max_strikes=2,
                objective="Use the /swarm \nImprove session diagnostics",
                hard_invariants=(),
            )
            card = ledger.to_public_card(row)
            self.assertEqual(card["title"], "Improve session diagnostics")
            self.assertEqual(card["repoPath"], str(repo))
            self.assertEqual(card["repoName"], "repo-alpha")

    def test_multi_repo_list_create_validation_and_cross_repo_actions(self) -> None:
        with tempfile.TemporaryDirectory(prefix="goal03-multirepo-") as td:
            root = pathlib.Path(td)
            fake_home = root / "home"
            code_root = fake_home / "code"
            lens_home = root / "lens-home"
            repo_a = code_root / "person" / "repo-alpha"
            repo_b = code_root / "work" / "repo-beta"
            outside_repo = root / "outside-secret-repo"
            _init_git_repo(repo_a)
            _init_git_repo(repo_b)
            _init_git_repo(outside_repo)

            store = SessionStore(
                home_dir=fake_home,
                code_root=code_root,
                global_agents_dir=fake_home / ".agents",
                gemini_dir=fake_home / ".gemini",
            )

            # Seed one task in repo_a and one task in repo_b via ledger (simulating atomic 1-task=1-repo runs)
            ledger = BountyLedger(lens_home)
            rh_a = compute_repo_hash(repo_a)
            rh_b = compute_repo_hash(repo_b)
            ledger.create_bounty(
                repo_hash=rh_a,
                repo_path=str(repo_a.resolve()),
                bounty_id="dlv-alpha-1",
                bounty_file=str(repo_a / ".bounties" / "dlv-alpha-1.bounty.md"),
                title="Alpha task",
                mode="deliver",
                status="READY_TO_MERGE",
                max_strikes=2,
                objective="Alpha task",
                hard_invariants=(),
            )
            ledger.create_bounty(
                repo_hash=rh_b,
                repo_path=str(repo_b.resolve()),
                bounty_id="dlv-beta-1",
                bounty_file=str(repo_b / ".bounties" / "dlv-beta-1.bounty.md"),
                title="Beta task",
                mode="deliver",
                status="GATE_BLOCKED",
                max_strikes=2,
                objective="Beta task",
                hard_invariants=(),
            )

            # 1. Default GET /api/bounties remains scoped to repo_a and lists both discovered repos
            st_def, _h, body_def = dispatch_request(
                "GET",
                "/api/bounties",
                store=store,
                repo_path=repo_a,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_def, 200)
            def_data = json.loads(body_def.decode("utf-8"))
            self.assertEqual(def_data["scope"], "repo")
            self.assertEqual([b["id"] for b in def_data["bounties"]], ["dlv-alpha-1"])
            discovered_names = {r["repoName"] for r in def_data["repos"]}
            self.assertEqual(discovered_names, {"repo-alpha", "repo-beta"})

            # 2. GET /api/bounties?repo=all aggregates both repos with clear repoName/repoPath metadata
            st_all, _h, body_all = dispatch_request(
                "GET",
                "/api/bounties?repo=all",
                store=store,
                repo_path=repo_a,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_all, 200)
            all_data = json.loads(body_all.decode("utf-8"))
            self.assertEqual(all_data["scope"], "all")
            by_id = {b["id"]: b for b in all_data["bounties"]}
            self.assertEqual(set(by_id.keys()), {"dlv-alpha-1", "dlv-beta-1"})
            self.assertEqual(by_id["dlv-alpha-1"]["repoName"], "repo-alpha")
            self.assertEqual(by_id["dlv-beta-1"]["repoName"], "repo-beta")
            self.assertEqual(all_data["metrics"]["counts"]["total"], 2)

            # 3. GET /api/bounties?repo=<repo_b> filters strictly to repo_b
            st_b, _h, body_b = dispatch_request(
                "GET",
                f"/api/bounties?repo={quote(str(repo_b), safe='')}",
                store=store,
                repo_path=repo_a,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_b, 200)
            b_data = json.loads(body_b.decode("utf-8"))
            self.assertEqual(b_data["scope"], "repo")
            self.assertEqual([b["id"] for b in b_data["bounties"]], ["dlv-beta-1"])

            # 4. Arbitrary unvalidated repo path is rejected with 403 repo_not_allowed on GET and POST
            st_bad_get, _h, body_bad_get = dispatch_request(
                "GET",
                f"/api/bounties?repo={quote(str(outside_repo), safe='')}",
                store=store,
                repo_path=repo_a,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_bad_get, 403)
            self.assertEqual(json.loads(body_bad_get.decode("utf-8"))["error"], "repo_not_allowed")

            st_bad_post, _h, body_bad_post = dispatch_request(
                "POST",
                "/api/bounties",
                store=store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                body=json.dumps(
                    {
                        "repoPath": str(outside_repo),
                        "mode": "explore",
                        "objective": "Should be rejected",
                        "sync": True,
                    }
                ).encode("utf-8"),
                repo_path=repo_a,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_bad_post, 403)
            self.assertEqual(json.loads(body_bad_post.decode("utf-8"))["error"], "repo_not_allowed")

            # repoPath="all" must be rejected on single-repo creation endpoints (POST /api/bounties & /api/bounties/dag)
            for create_ep, req_body in (
                ("/api/bounties", {"repoPath": "all", "mode": "explore", "objective": "Reject all", "sync": True}),
                ("/api/bounties/dag", {"repoPath": "all", "nodes": []}),
            ):
                st_all_post, _h, body_all_post = dispatch_request(
                    "POST",
                    create_ep,
                    store=store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=json.dumps(req_body).encode("utf-8"),
                    repo_path=repo_a,
                    agent_lens_home=lens_home,
                )
                self.assertEqual(st_all_post, 403, body_all_post.decode("utf-8"))
                self.assertEqual(json.loads(body_all_post.decode("utf-8"))["error"], "repo_not_allowed")

            # Non-localhost origin blocked by CSRF guard
            st_csrf, _h, body_csrf = dispatch_request(
                "POST",
                "/api/bounties",
                store=store,
                host="127.0.0.1:4318",
                origin="https://evil.example",
                body=json.dumps({"repoPath": str(repo_b), "mode": "explore", "objective": "CSRF"}).encode("utf-8"),
                repo_path=repo_a,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_csrf, 403)
            self.assertEqual(json.loads(body_csrf.decode("utf-8"))["error"], "csrf_origin_forbidden")

            # 5. Valid POST /api/bounties targeting repo_b creates and runs atomically inside repo_b
            runner_script = root / "beta_runner.py"
            runner_script.write_text(
                "import pathlib\npathlib.Path('app.py').write_text('VALUE = 99\\n', encoding='utf-8')\n",
                encoding="utf-8",
            )
            prev_runner = os.environ.get("AGENT_LENS_RUNNER_CMD")
            os.environ["AGENT_LENS_RUNNER_CMD"] = f"{sys.executable} {runner_script}"
            try:
                st_create_b, _h, body_create_b = dispatch_request(
                    "POST",
                    "/api/bounties",
                    store=store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=json.dumps(
                        {
                            "id": "dlv-beta-created",
                            "repoPath": str(repo_b),
                            "mode": "deliver",
                            "objective": "Use the /swarm \nCreate multi-repo task in repo-beta",
                            "maxStrikes": 1,
                            "sync": True,
                        }
                    ).encode("utf-8"),
                    repo_path=repo_a,
                    agent_lens_home=lens_home,
                )
            finally:
                if prev_runner is None:
                    os.environ.pop("AGENT_LENS_RUNNER_CMD", None)
                else:
                    os.environ["AGENT_LENS_RUNNER_CMD"] = prev_runner

            self.assertEqual(st_create_b, 200, body_create_b.decode("utf-8"))
            created_b_data = json.loads(body_create_b.decode("utf-8"))
            self.assertTrue(created_b_data["ok"])
            self.assertEqual(created_b_data["bounty"]["status"], "READY_TO_MERGE")
            self.assertEqual(created_b_data["bounty"]["repoName"], "repo-beta")
            self.assertEqual(created_b_data["bounty"]["title"], "Create multi-repo task in repo-beta")
            self.assertTrue((repo_b / ".bounties" / "dlv-beta-created.bounty.md").is_file())
            self.assertFalse((repo_a / ".bounties" / "dlv-beta-created.bounty.md").exists())

            # 6. Cross-repo inspect and purge work without explicit ?repo= (auto-located across allowed repos)
            st_insp, _h, body_insp = dispatch_request(
                "GET",
                "/api/bounties/dlv-beta-1/inspect",
                store=store,
                repo_path=repo_a,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_insp, 200, body_insp.decode("utf-8"))
            insp_data = json.loads(body_insp.decode("utf-8"))
            self.assertEqual(insp_data["id"], "dlv-beta-1")
            self.assertEqual(insp_data["status"], "GATE_BLOCKED")

            st_purge, _h, body_purge = dispatch_request(
                "POST",
                "/api/bounties/dlv-beta-1/purge",
                store=store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                body=b"{}",
                repo_path=repo_a,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_purge, 200, body_purge.decode("utf-8"))
            self.assertEqual(json.loads(body_purge.decode("utf-8"))["bounty"]["status"], "PURGED")

            # 6. Multi-repo inbox aggregation (?repo=all) succeeds
            st_inbox, _h, body_inbox = dispatch_request(
                "GET",
                "/api/bounties/inbox?repo=all",
                store=store,
                repo_path=repo_a,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_inbox, 200, body_inbox.decode("utf-8"))
            self.assertTrue(json.loads(body_inbox.decode("utf-8"))["ok"])

    def test_preview_start_line_offset_and_health_fix_batch_route(self) -> None:
        with tempfile.TemporaryDirectory(prefix="goal06-server-") as td:
            root = pathlib.Path(td)
            fake_home = root / "home"
            gemini_dir = fake_home / ".gemini"
            gemini_dir.mkdir(parents=True, exist_ok=True)
            cfg_file = gemini_dir / "config.json"
            cfg_file.write_text("\n".join(f"line-{i}" for i in range(1, 51)) + "\n", encoding="utf-8")

            store = SessionStore(
                home_dir=fake_home,
                code_root=fake_home / "code",
                global_agents_dir=fake_home / ".agents",
                gemini_dir=gemini_dir,
            )
            stub_mgr = _StubSkillManager(root / "store")

            # Direct preview_file with start_line
            st, res = preview_file(str(cfg_file), store, max_lines=5, start_line=25)
            self.assertEqual(st, 200)
            self.assertEqual(res["totalLines"], 50)
            self.assertEqual(res["startLine"], 25)
            self.assertEqual(res["endLine"], 29)
            self.assertTrue(res["truncated"])
            self.assertEqual(res["content"].splitlines(), ["line-25", "line-26", "line-27", "line-28", "line-29"])

            # HTTP GET /api/preview?startLine=48&lines=10
            st_http, _h, body_http = dispatch_request(
                "GET",
                f"/api/preview?path={quote(str(cfg_file), safe='')}&lines=10&startLine=48",
                store=store,
            )
            self.assertEqual(st_http, 200)
            http_res = json.loads(body_http.decode("utf-8"))
            self.assertEqual(http_res["startLine"], 48)
            self.assertEqual(http_res["endLine"], 50)
            self.assertEqual(http_res["totalLines"], 50)
            self.assertEqual(http_res["content"].splitlines(), ["line-48", "line-49", "line-50"])

            # HTTP GET /api/preview?offset=3&lines=2 (alias support + mock-only)
            st_mock, _h, body_mock = dispatch_request(
                "GET",
                "/api/preview?path=%2Fmock%2Frepo%2FAGENTS.md&lines=2&offset=3",
                store=store,
                mock_only=True,
            )
            self.assertEqual(st_mock, 200)
            mock_res = json.loads(body_mock.decode("utf-8"))
            self.assertEqual(mock_res["startLine"], 3)
            self.assertEqual(mock_res["endLine"], 4)

            # POST /api/health/fix-batch: CSRF, mock-only, unsupported action, and valid batch call
            st_csrf, _h, body_csrf = dispatch_request(
                "POST",
                "/api/health/fix-batch",
                store=store,
                skill_manager=stub_mgr,  # type: ignore[arg-type]
                host="127.0.0.1:4318",
                origin="https://evil.example",
                body=b"{}",
            )
            self.assertEqual(st_csrf, 403)
            self.assertEqual(json.loads(body_csrf.decode("utf-8"))["error"], "csrf_origin_forbidden")

            st_ro, _h, body_ro = dispatch_request(
                "POST",
                "/api/health/fix-batch",
                store=store,
                skill_manager=stub_mgr,  # type: ignore[arg-type]
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                body=b"{}",
                mock_only=True,
            )
            self.assertEqual(st_ro, 403)
            self.assertEqual(json.loads(body_ro.decode("utf-8"))["error"], "mock_only_read_only")

            st_bad_act, _h, body_bad_act = dispatch_request(
                "POST",
                "/api/health/fix-batch",
                store=store,
                skill_manager=stub_mgr,  # type: ignore[arg-type]
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                body=json.dumps({"fixAction": "unknown_action"}).encode("utf-8"),
            )
            self.assertEqual(st_bad_act, 400)
            self.assertEqual(json.loads(body_bad_act.decode("utf-8"))["error"], "unsupported_batch_fix_action")

            st_ok, _h, body_ok = dispatch_request(
                "POST",
                "/api/health/fix-batch",
                store=store,
                skill_manager=stub_mgr,  # type: ignore[arg-type]
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                body=json.dumps(
                    {
                        "fixAction": "remove_stale_permissions_batch",
                        "path": str(cfg_file),
                        "grantEntries": ["/Users/example/stale-a", "/Users/example/stale-b"],
                        "confirm": True,
                    }
                ).encode("utf-8"),
            )
            self.assertEqual(st_ok, 200, body_ok.decode("utf-8"))
            ok_res = json.loads(body_ok.decode("utf-8"))
            self.assertTrue(ok_res["ok"])
            self.assertEqual(ok_res["removedCount"], 2)
            self.assertEqual(len(stub_mgr.calls), 1)
            self.assertEqual(stub_mgr.calls[0]["raw_path"], str(cfg_file))
            self.assertEqual(stub_mgr.calls[0]["grant_entries"], ["/Users/example/stale-a", "/Users/example/stale-b"])
            self.assertTrue(stub_mgr.calls[0]["confirm"])


if __name__ == "__main__":
    unittest.main()
