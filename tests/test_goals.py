#!/usr/bin/env python3
"""Comprehensive hermetic tests for Phase 2A Goal Contracts, Four-Dimension Passive Side-Effects, Alerts, HTTP Security, and CLI."""

from __future__ import annotations

import hashlib
import io
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from typing import Any, Dict, List, Tuple
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.attention import build_attention_projection  # noqa: E402
from lens_data.errors import LensApiError  # noqa: E402
from lens_data.goals import (  # noqa: E402
    MAX_GOAL_MD_BYTES,
    VALID_GOAL_AGENTS,
    VALID_GOAL_TIERS,
    bind_readonly_goal,
    build_adapters_for_goal,
    build_goal_effects_projection,
    decide_side_effect,
    enable_managed_goal,
    get_goal_prefs,
    get_matter_goal_payload,
    goals_db_path,
    inspect_repo_worktrees,
    open_goals_db,
    parse_goal_markdown,
    parse_worktree_porcelain_z,
    read_open_goal_alerts,
    save_goal_contract,
    save_goal_prefs,
    snapshot_and_diff_worktrees,
    unbind_goal,
)
from lens_data.goals.cli import cli_main as goal_cli_main  # noqa: E402
from lens_data.matter_ledger.store import SqliteLedgerStore  # noqa: E402
from lens_data.schema import ts_to_iso  # noqa: E402
from lens_data.server import dispatch_request  # noqa: E402
from lens_data.session_store import SessionStore  # noqa: E402


def _sha256_file(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _init_git_repo(repo: pathlib.Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "goals@example.invalid"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Goals Test"], cwd=str(repo), check=True)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.py"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial commit"], cwd=str(repo), check=True)
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _write_claude_session(
    home_dir: pathlib.Path,
    project_slug: str,
    session_id: str,
    events: List[Dict[str, Any]],
) -> pathlib.Path:
    sess_file = home_dir / ".claude" / "projects" / project_slug / f"{session_id}.jsonl"
    sess_file.parent.mkdir(parents=True, exist_ok=True)
    sess_file.write_text(
        "\n".join(json.dumps(ev, ensure_ascii=False) for ev in events) + "\n",
        encoding="utf-8",
    )
    return sess_file


class _HermeticGoalCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="backread-goals-test-")
        self.addCleanup(self._td.cleanup)
        self.root = pathlib.Path(self._td.name).resolve()
        self.home = self.root / "home"
        self.xdg_data = self.root / "xdg_data"
        self.xdg_config = self.root / "xdg_config"
        self.lens_home = self.root / "agent_lens_home"
        self.code_root = self.home / "code"
        self.repo = self.code_root / "person" / "demo-repo"
        self.home.mkdir(parents=True, exist_ok=True)
        self.xdg_data.mkdir(parents=True, exist_ok=True)
        self.xdg_config.mkdir(parents=True, exist_ok=True)

        self.base_sha = _init_git_repo(self.repo)

        # Isolate HOME, XDG_DATA_HOME, XDG_CONFIG_HOME, AGENT_LENS_HOME strictly per test
        self._env_patcher = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "XDG_DATA_HOME": str(self.xdg_data),
                "XDG_CONFIG_HOME": str(self.xdg_config),
                "AGENT_LENS_HOME": str(self.lens_home),
            },
            clear=False,
        )
        self._env_patcher.start()
        self.addCleanup(self._env_patcher.stop)

        self.matter_db = self.xdg_data / "agent-lens" / "ledger.db"
        self.matter_db.parent.mkdir(parents=True, exist_ok=True)
        self.matter_store = SqliteLedgerStore(self.matter_db)
        self.store = SessionStore(
            home_dir=self.home,
            code_root=self.code_root,
            global_agents_dir=self.home / ".agents",
            gemini_dir=self.home / ".gemini",
        )

    def _seed_matter(
        self,
        title: str = "Ship deterministic passive observation",
        *,
        visibility: str = "normal",
        done_when: str = "Unit tests pass with zero host side-effects",
        dead_end: str = "",
    ) -> Tuple[str, str]:
        m = self.matter_store.seed_matter(
            title,
            category="Core",
            next_action="Verify passive observation flow",
            done_when=done_when,
            visibility=visibility,
        )
        if dead_end:
            self.matter_store.append_trace(dead_end, kind="dead_end", matter_id=m.id)
        return m.id, m.code


class TestGoalContractsAndSecurity(_HermeticGoalCase):
    def test_binding_uniqueness_managed_exclusive_idempotent_symlink_and_local_only_guards(self) -> None:
        matter_id, matter_code = self._seed_matter("Managed contract lifecycle")
        local_id, local_code = self._seed_matter("Private local matter", visibility="local_only")
        _ = local_id

        # 1. Read-only queries when unbound create ZERO files/directories in AGENT_LENS_HOME or goals/
        unbound = get_matter_goal_payload(matter_code, home_dir=self.home, agent_lens_home=self.lens_home)
        self.assertTrue(unbound["ok"])
        self.assertFalse(unbound["bound"])
        self.assertIsNone(unbound["goal"])
        self.assertFalse(self.lens_home.exists())
        self.assertFalse((self.xdg_data / "agent-lens" / "goals").exists())

        alerts_ro = read_open_goal_alerts(agent_lens_home=self.lens_home)
        self.assertTrue(alerts_ro["ok"])
        self.assertFalse(alerts_ro["available"])
        self.assertEqual(alerts_ro["items"], [])
        self.assertFalse(self.lens_home.exists())

        # 2. Symlink planted at managed path is refused before creating binding
        goals_dir = self.xdg_data / "agent-lens" / "goals"
        goals_dir.mkdir(parents=True, exist_ok=True)
        outside_target = self.root / "outside_victim.md"
        outside_target.write_text("# Do not overwrite\n", encoding="utf-8")
        managed_path = goals_dir / f"{matter_code}.md"
        os.symlink(str(outside_target), str(managed_path))
        with self.assertRaises(LensApiError) as cm_sym:
            enable_managed_goal(
                matter_code,
                allowed_repos=[str(self.repo)],
                home_dir=self.home,
                agent_lens_home=self.lens_home,
            )
        self.assertEqual(cm_sym.exception.code, "symlink_not_allowed")
        self.assertEqual(outside_target.read_text(encoding="utf-8"), "# Do not overwrite\n")
        managed_path.unlink()

        # 3. Managed creation succeeds exclusively (`created=True`) and is idempotent on retry
        res1 = enable_managed_goal(
            matter_code,
            allowed_repos=[str(self.repo)],
            soft_budget_usd=5.0,
            home_dir=self.home,
            agent_lens_home=self.lens_home,
        )
        self.assertTrue(res1["ok"])
        self.assertTrue(res1["bound"])
        self.assertTrue(res1["created"])
        self.assertEqual(pathlib.Path(res1["goal"]["mdPath"]).resolve(), managed_path.resolve())
        self.assertEqual(res1["goal"]["mode"], "managed")
        self.assertTrue(managed_path.is_file())

        # Retry is idempotent and does NOT overwrite user edits
        custom_md = f"# Custom Goal\n\n## Goal\nPreserved across retry.\n\n## Done When\n- Kept intact\n"
        save_goal_contract(matter_code, content=custom_md, home_dir=self.home, agent_lens_home=self.lens_home)
        res2 = enable_managed_goal(
            matter_code,
            allowed_repos=[str(self.repo)],
            home_dir=self.home,
            agent_lens_home=self.lens_home,
        )
        self.assertFalse(res2["created"])
        self.assertIn("Preserved across retry.", managed_path.read_text(encoding="utf-8"))

        # 4. 0..1 uniqueness enforced both at API layer (409) and DB UNIQUE(ledger_id, matter_id)
        repo_md = self.repo / "SPEC.md"
        repo_md.write_text("# Repo Spec\n\n## Goal\nReadonly spec\n", encoding="utf-8")
        with self.assertRaises(LensApiError) as cm_dup:
            bind_readonly_goal(
                matter_code,
                str(repo_md),
                allowed_repos=[str(self.repo)],
                home_dir=self.home,
                agent_lens_home=self.lens_home,
            )
        self.assertEqual(cm_dup.exception.status_code, 409)
        self.assertEqual(cm_dup.exception.code, "goal_already_bound")

        with closing(open_goals_db(self.lens_home)) as conn:
            row = conn.execute("SELECT ledger_id, matter_id FROM goal_bindings WHERE matter_code = ?", (matter_code,)).fetchone()
            self.assertIsNotNone(row)
            assert row is not None
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO goal_bindings(
                        binding_id, ledger_id, matter_id, matter_code, md_path, mode,
                        allowed_repos_json, soft_budget_usd, status, created_at, updated_at
                    ) VALUES ('gb-dup', ?, ?, ?, ?, 'managed', '[]', NULL, 'active', '2026-12-25T00:00:00Z', '2026-12-25T00:00:00Z')
                    """,
                    (row["ledger_id"], matter_id, matter_code, str(managed_path)),
                )

        # 5. local_only guard blocks enable/bind/CLI export unless allowLocalOnly=True
        with self.assertRaises(LensApiError) as cm_lo_en:
            enable_managed_goal(local_code, allowed_repos=[str(self.repo)], home_dir=self.home, agent_lens_home=self.lens_home)
        self.assertEqual(cm_lo_en.exception.status_code, 403)
        self.assertEqual(cm_lo_en.exception.code, "local_only_confirmation_required")

        with self.assertRaises(LensApiError) as cm_lo_bd:
            bind_readonly_goal(local_code, str(repo_md), allowed_repos=[str(self.repo)], home_dir=self.home, agent_lens_home=self.lens_home)
        self.assertEqual(cm_lo_bd.exception.status_code, 403)

        res_lo_ok = enable_managed_goal(
            local_code,
            allow_local_only=True,
            allowed_repos=[str(self.repo)],
            home_dir=self.home,
            agent_lens_home=self.lens_home,
        )
        self.assertTrue(res_lo_ok["bound"])
        self.assertFalse(res_lo_ok["adapters"]["localOnlyBlocked"])
        # Default GET without allow_local_only still flags localOnlyBlocked=True
        get_lo = get_matter_goal_payload(local_code, home_dir=self.home, agent_lens_home=self.lens_home)
        self.assertTrue(get_lo["adapters"]["localOnlyBlocked"])

        # 6. unbind_goal removes DB binding but NEVER deletes the managed .md file
        ub = unbind_goal(matter_code, home_dir=self.home, agent_lens_home=self.lens_home)
        self.assertTrue(ub["ok"])
        self.assertTrue(ub["unbound"])
        self.assertTrue(managed_path.is_file(), "unbind_goal must NEVER delete user Goal Markdown")
        self.assertFalse(get_matter_goal_payload(matter_code, home_dir=self.home, agent_lens_home=self.lens_home)["bound"])

    def test_bound_readonly_repo_boundary_symlink_escape_write_refusal_and_parser_guards(self) -> None:
        _mid, matter_code = self._seed_matter("Readonly repo contract")
        repo_md = self.repo / "docs" / "goal.md"
        repo_md.parent.mkdir(parents=True, exist_ok=True)
        original_text = (
            "---\n"
            f"matter_code: {matter_code}\n"
            "verify_cmd: python3 -m unittest tests/test_app.py\n"
            "---\n\n"
            "# Readonly Goal\n\n"
            "## Goal\nObserve changes cleanly.\n\n"
            "## Done When\n- All checks pass\n\n"
            "## Guardrails\n- Keep repo Markdown untouched\n"
        )
        repo_md.write_text(original_text, encoding="utf-8")

        # 1. Reject outside-repo path, relative path, non-md file, symlink escape, secret file, and >256KiB file
        outside_md = self.root / "outside.md"
        outside_md.write_text("# Outside\n", encoding="utf-8")
        with self.assertRaises(LensApiError) as cm_out:
            bind_readonly_goal(matter_code, str(outside_md), allowed_repos=[str(self.repo)], home_dir=self.home, agent_lens_home=self.lens_home)
        self.assertEqual(cm_out.exception.status_code, 403)
        self.assertEqual(cm_out.exception.code, "goal_path_outside_repo")

        with self.assertRaises(LensApiError) as cm_rel:
            bind_readonly_goal(matter_code, "docs/goal.md", allowed_repos=[str(self.repo)], home_dir=self.home, agent_lens_home=self.lens_home)
        self.assertEqual(cm_rel.exception.code, "absolute_path_required")

        non_md = self.repo / "app.py"
        with self.assertRaises(LensApiError) as cm_ext:
            bind_readonly_goal(matter_code, str(non_md), allowed_repos=[str(self.repo)], home_dir=self.home, agent_lens_home=self.lens_home)
        self.assertEqual(cm_ext.exception.code, "invalid_goal_path")

        sym_escape = self.repo / "docs" / "escape.md"
        os.symlink(str(outside_md), str(sym_escape))
        with self.assertRaises(LensApiError) as cm_sym:
            bind_readonly_goal(matter_code, str(sym_escape), allowed_repos=[str(self.repo)], home_dir=self.home, agent_lens_home=self.lens_home)
        self.assertEqual(cm_sym.exception.code, "symlink_not_allowed")

        secret_md = self.repo / "my_secret_plan.md"
        secret_md.write_text("# Secret\n", encoding="utf-8")
        with self.assertRaises(LensApiError) as cm_sec:
            bind_readonly_goal(matter_code, str(secret_md), allowed_repos=[str(self.repo)], home_dir=self.home, agent_lens_home=self.lens_home)
        self.assertEqual(cm_sec.exception.code, "secret_path_blocked")

        oversized_md = self.repo / "docs" / "huge.md"
        oversized_md.write_text("# Huge\n" + ("A" * (MAX_GOAL_MD_BYTES + 10)), encoding="utf-8")
        with self.assertRaises(LensApiError) as cm_big:
            bind_readonly_goal(matter_code, str(oversized_md), allowed_repos=[str(self.repo)], home_dir=self.home, agent_lens_home=self.lens_home)
        self.assertEqual(cm_big.exception.code, "goal_markdown_too_large")

        # 2. Valid bind_readonly_goal succeeds and refuses content writes (403 goal_readonly)
        bound = bind_readonly_goal(
            matter_code,
            str(repo_md),
            allowed_repos=[str(self.repo)],
            home_dir=self.home,
            agent_lens_home=self.lens_home,
        )
        self.assertTrue(bound["bound"])
        self.assertEqual(bound["goal"]["mode"], "bound_readonly")
        self.assertEqual(bound["goal"]["parsed"]["suggestedVerifyCmd"], "python3 -m unittest tests/test_app.py")
        self.assertEqual(bound["goal"]["parsed"]["doneWhen"], ["All checks pass"])

        with self.assertRaises(LensApiError) as cm_ro:
            save_goal_contract(
                matter_code,
                content="# Attempted overwrite\n",
                home_dir=self.home,
                agent_lens_home=self.lens_home,
            )
        self.assertEqual(cm_ro.exception.status_code, 403)
        self.assertEqual(cm_ro.exception.code, "goal_readonly")
        self.assertEqual(repo_md.read_text(encoding="utf-8"), original_text)

        # 3. Parser safety: duplicate frontmatter keys, negative budget, and conflicting matter_code rejected
        with self.assertRaises(LensApiError) as cm_dup_k:
            parse_goal_markdown("---\ntitle: A\ntitle: B\n---\n# Body\n")
        self.assertEqual(cm_dup_k.exception.code, "duplicate_frontmatter_key")

        with self.assertRaises(LensApiError) as cm_bad_b:
            parse_goal_markdown("---\nsoft_budget_usd: -5\n---\n# Body\n")
        self.assertEqual(cm_bad_b.exception.code, "invalid_frontmatter_budget")

        with self.assertRaises(LensApiError) as cm_conf:
            parse_goal_markdown("---\nmatter_code: m-9999\n---\n# Body\n", expected_matter_code=matter_code)
        self.assertEqual(cm_conf.exception.code, "matter_identity_conflict")

    def test_contract_revision_preserves_historical_attributions(self) -> None:
        _mid, matter_code = self._seed_matter("Revision stability check")
        en = enable_managed_goal(
            matter_code,
            allowed_repos=[str(self.repo)],
            home_dir=self.home,
            agent_lens_home=self.lens_home,
        )
        rev1_id = en["goal"]["revisionId"]
        rev1_short = en["goal"]["revisionShort"]
        self.assertTrue(rev1_id and rev1_short)

        now_iso = ts_to_iso(time.time())
        _write_claude_session(
            self.home,
            "demo-repo",
            "sess-rev-1",
            [
                {
                    "type": "user",
                    "timestamp": now_iso,
                    "cwd": str(self.repo),
                    "message": {"role": "user", "content": f"[goal:{matter_code}] [rev:{rev1_short}] implement v1"},
                },
            ],
        )

        proj1 = build_goal_effects_projection(matter_code, home_dir=self.home, agent_lens_home=self.lens_home)
        self.assertEqual(len(proj1["sessions"]), 1)
        self.assertEqual(proj1["sessions"][0]["revisionId"], rev1_id)

        # Update managed Markdown -> creates new revision without rewriting past attribution.revision_id
        updated = save_goal_contract(
            matter_code,
            content="# Updated v2\n\n## Goal\nSecond revision goal.\n\n## Done When\n- Revision 2 checked\n",
            home_dir=self.home,
            agent_lens_home=self.lens_home,
        )
        rev2_id = updated["goal"]["revisionId"]
        self.assertNotEqual(rev2_id, rev1_id)

        proj2 = build_goal_effects_projection(matter_code, home_dir=self.home, agent_lens_home=self.lens_home)
        self.assertEqual(proj2["revision"]["revisionId"], rev2_id)
        self.assertEqual(len(proj2["sessions"]), 1)
        self.assertEqual(
            proj2["sessions"][0]["revisionId"],
            rev1_id,
            "Contract edit MUST NOT rewrite historical attribution revisionId",
        )


class TestGoalWorktreesAndSideEffects(_HermeticGoalCase):
    def test_worktree_porcelain_z_parsing_three_layer_identity_baseline_and_gone_state(self) -> None:
        # 1. Pure NUL-delimited parser handles spaces, full 40-char SHA, detached, bare, locked, prunable
        sha40 = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
        raw_z = b"\x00".join(
            [
                b"worktree /tmp/repo with spaces/main",
                f"HEAD {sha40}".encode("utf-8"),
                b"branch refs/heads/main",
                b"",
                b"worktree /tmp/repo with spaces/wt-detached",
                f"HEAD {sha40}".encode("utf-8"),
                b"detached",
                b"locked manual hold",
                b"prunable gitdir file points to non-existent location",
                b"",
                b"worktree /tmp/repo with spaces/bare.git",
                b"bare",
                b"",
            ]
        )
        parsed = parse_worktree_porcelain_z(raw_z)
        self.assertEqual(len(parsed), 3)
        self.assertEqual(parsed[0]["headSha"], sha40)
        self.assertEqual(parsed[0]["branch"], "main")
        self.assertTrue(parsed[1]["detached"])
        self.assertTrue(parsed[1]["locked"])
        self.assertEqual(parsed[1]["lockReason"], "manual hold")
        self.assertTrue(parsed[1]["prunable"])
        self.assertTrue(parsed[2]["bare"])

        # Missing repo returns explicit error (distinct from empty list)
        common_missing, wts_missing, err_missing = inspect_repo_worktrees(str(self.root / "nonexistent-repo"))
        self.assertEqual(common_missing, "")
        self.assertEqual(wts_missing, [])
        self.assertEqual(err_missing, "repo_missing")

        # 2. Live temp git repo + baseline dirty file + added secondary worktree + commits + gone state
        (self.repo / "baseline_dirty.txt").write_text("pre-existing dirty\n", encoding="utf-8")
        wt_feat = self.root / "wt-feature"
        subprocess.run(
            ["git", "worktree", "add", "-q", "-b", "feat/goal-wt", str(wt_feat), self.base_sha],
            cwd=str(self.repo),
            check=True,
        )

        _mid, matter_code = self._seed_matter("Worktree tracking test")
        en = enable_managed_goal(
            matter_code,
            allowed_repos=[str(self.repo)],
            home_dir=self.home,
            agent_lens_home=self.lens_home,
        )
        binding_id = en["goal"]["bindingId"]

        # Make post-baseline commit, staged file, unstaged edit, and untracked file inside wt_feat
        (wt_feat / "app.py").write_text("VALUE = 2\nADDED = True\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=str(wt_feat), check=True)
        subprocess.run(["git", "commit", "-q", "-m", "feat: update app"], cwd=str(wt_feat), check=True)
        (wt_feat / "staged_new.py").write_text("S = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "staged_new.py"], cwd=str(wt_feat), check=True)
        (wt_feat / "app.py").write_text("VALUE = 3\nADDED = True\n", encoding="utf-8")
        (wt_feat / "scratch_untracked.txt").write_text("temp\n", encoding="utf-8")

        with closing(open_goals_db(self.lens_home)) as conn:
            git_proj, errs = snapshot_and_diff_worktrees(
                conn,
                binding_id=binding_id,
                allowed_repos=[str(self.repo)],
                session_edited_paths=[str(wt_feat / "app.py")],
            )
        self.assertEqual(errs, {})
        by_wt = {os.path.realpath(w["worktreePath"]): w for w in git_proj["worktrees"]}
        main_w = by_wt[os.path.realpath(str(self.repo))]
        feat_w = by_wt[os.path.realpath(str(wt_feat))]

        self.assertEqual(len(main_w["baseHeadSha"]), 40)
        self.assertIn("baseline_dirty.txt", main_w["baselineDirtyFiles"])
        self.assertEqual(feat_w["state"], "present")
        self.assertEqual(feat_w["branch"], "feat/goal-wt")
        self.assertEqual(feat_w["commitsSinceBase"], 1)
        self.assertIn("staged_new.py", feat_w["stagedFiles"])
        self.assertIn("app.py", feat_w["unstagedFiles"])
        self.assertGreaterEqual(feat_w["untrackedCount"], 1)
        self.assertGreater(feat_w["additions"], 0)
        # Honest separation: app.py is in sessionMatchedFiles; staged_new.py is only in worktreeChangedFiles
        self.assertEqual(feat_w["sessionMatchedFiles"], ["app.py"])
        self.assertIn("staged_new.py", feat_w["worktreeChangedFiles"])

        # Remove secondary worktree -> observation window persists with state == "gone"
        subprocess.run(["git", "worktree", "remove", "--force", str(wt_feat)], cwd=str(self.repo), check=True)
        with closing(open_goals_db(self.lens_home)) as conn:
            git_after, _ = snapshot_and_diff_worktrees(
                conn,
                binding_id=binding_id,
                allowed_repos=[str(self.repo)],
            )
        by_wt_after = {w["worktreePath"]: w for w in git_after["worktrees"]}
        gone_matches = [w for p, w in by_wt_after.items() if pathlib.Path(p).name == "wt-feature"]
        self.assertEqual(len(gone_matches), 1)
        self.assertEqual(gone_matches[0]["state"], "gone")

    def test_two_tier_attribution_turn_scoping_usage_separation_resolved_cutoff_and_matter_immutability(self) -> None:
        matter_id, matter_code = self._seed_matter("Four-dimension passive observation")
        sentinel_file = self.root / "MUST_NEVER_BE_EXECUTED"
        en = enable_managed_goal(
            matter_code,
            allowed_repos=[str(self.repo)],
            soft_budget_usd=5.0,
            home_dir=self.home,
            agent_lens_home=self.lens_home,
        )
        md_path = en["goal"]["mdPath"]
        # Put a tempting suggested verify_cmd in Markdown that would create sentinel_file if ever executed!
        save_goal_contract(
            matter_code,
            content=(
                "---\n"
                f"verify_cmd: python3 -m unittest tests/test_core.py\n"
                "---\n\n"
                "# Goal\n\n"
                "## Goal\nShip parser fix.\n\n"
                "## Done When\n- Unit tests pass\n"
            ),
            home_dir=self.home,
            agent_lens_home=self.lens_home,
        )

        now_ts = time.time()
        t0 = ts_to_iso(now_ts + 1.0)
        t1 = ts_to_iso(now_ts + 2.0)
        t2 = ts_to_iso(now_ts + 3.0)
        t3 = ts_to_iso(now_ts + 4.0)
        t_switch = ts_to_iso(now_ts + 20.0)
        t_after_switch = ts_to_iso(now_ts + 22.0)

        # Session A (`linked` via [goal:<code>], turn 1 scoped before switching to [goal:m-other] in turn 2)
        # Includes both priced Claude model usage AND unpriced custom model usage + observed verify run
        _write_claude_session(
            self.home,
            "demo-repo",
            "sess-linked-a",
            [
                {
                    "type": "user",
                    "timestamp": t0,
                    "cwd": str(self.repo),
                    "message": {"role": "user", "content": f"[goal:{matter_code}] fix app.py and run unittest"},
                },
                {
                    "type": "assistant",
                    "timestamp": t1,
                    "cwd": str(self.repo),
                    "requestId": "req-a-1",
                    "message": {
                        "id": "msg-a-1",
                        "role": "assistant",
                        "model": "claude-sonnet-4-5",
                        "usage": {"input_tokens": 10000, "output_tokens": 2000, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                        "content": [
                            {"type": "tool_use", "id": "tu-edit-1", "name": "edit_file", "input": {"Path": str(self.repo / "app.py")}},
                            {"type": "tool_use", "id": "tu-cmd-1", "name": "bash", "input": {"command": "python3 -m unittest tests/test_core.py"}},
                        ],
                    },
                },
                {
                    "type": "user",
                    "timestamp": t2,
                    "cwd": str(self.repo),
                    "message": {
                        "role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": "tu-cmd-1", "content": "Ran 3 tests OK\nCommand exited with code 0"}],
                    },
                },
                {
                    "type": "assistant",
                    "timestamp": t3,
                    "cwd": str(self.repo),
                    "requestId": "req-a-unpriced",
                    "message": {
                        "id": "msg-a-unpriced",
                        "role": "assistant",
                        "model": "mystery-custom-unpriced-999",
                        "usage": {"input_tokens": 5000, "output_tokens": 500},
                        "content": [{"type": "text", "text": "Finished verification."}],
                    },
                },
                # Turn 2 switches to a DIFFERENT goal -> later usage MUST be excluded by turn-range end_ts!
                {
                    "type": "user",
                    "timestamp": t_switch,
                    "cwd": str(self.repo),
                    "message": {"role": "user", "content": "[goal:m-other] unrelated second goal"},
                },
                {
                    "type": "assistant",
                    "timestamp": t_after_switch,
                    "cwd": str(self.repo),
                    "requestId": "req-a-other",
                    "message": {
                        "id": "msg-a-other",
                        "role": "assistant",
                        "model": "claude-sonnet-4-5",
                        "usage": {"input_tokens": 900000, "output_tokens": 100000},
                        "content": [{"type": "text", "text": "Worked on m-other."}],
                    },
                },
            ],
        )

        # Session B (`observed`): contacted exact bound md_path
        _write_claude_session(
            self.home,
            "demo-repo",
            "sess-observed-b",
            [
                {
                    "type": "user",
                    "timestamp": ts_to_iso(now_ts + 5.0),
                    "cwd": str(self.repo),
                    "message": {"role": "user", "content": "Inspect goal contract"},
                },
                {
                    "type": "assistant",
                    "timestamp": ts_to_iso(now_ts + 6.0),
                    "cwd": str(self.repo),
                    "message": {
                        "id": "msg-b-1",
                        "role": "assistant",
                        "content": [{"type": "tool_use", "id": "tu-read-b", "name": "read_file", "input": {"Path": md_path}}],
                    },
                },
            ],
        )

        # Session C (`candidate`): active in repo with HUGE spend ($50+) -> MUST NOT enter confirmed spend or soft_budget alert!
        _write_claude_session(
            self.home,
            "demo-repo",
            "sess-candidate-c",
            [
                {
                    "type": "user",
                    "timestamp": ts_to_iso(now_ts + 7.0),
                    "cwd": str(self.repo),
                    "message": {"role": "user", "content": "Unrelated exploratory work in demo-repo"},
                },
                {
                    "type": "assistant",
                    "timestamp": ts_to_iso(now_ts + 8.0),
                    "cwd": str(self.repo),
                    "requestId": "req-c-big",
                    "message": {
                        "id": "msg-c-big",
                        "role": "assistant",
                        "model": "claude-sonnet-4-5",
                        "usage": {"input_tokens": 2000000, "output_tokens": 500000},
                        "content": [{"type": "text", "text": "Huge unconfirmed spend"}],
                    },
                },
            ],
        )

        proj = build_goal_effects_projection(matter_code, home_dir=self.home, agent_lens_home=self.lens_home)
        self.assertTrue(proj["ok"])
        self.assertFalse(sentinel_file.exists())

        sess_by_id = {s["sessionId"]: s for s in proj["sessions"]}
        cand_by_id = {c["sessionId"]: c for c in proj["candidates"]}

        # Linked & Observed appear in sessions; Candidate appears ONLY in candidates
        self.assertIn("claude:sess-linked-a", sess_by_id)
        self.assertEqual(sess_by_id["claude:sess-linked-a"]["level"], "linked")
        self.assertEqual(sess_by_id["claude:sess-linked-a"]["turnStart"], 1)
        self.assertEqual(sess_by_id["claude:sess-linked-a"]["turnEnd"], 1)

        self.assertIn("claude:sess-observed-b", sess_by_id)
        self.assertEqual(sess_by_id["claude:sess-observed-b"]["level"], "observed")

        self.assertNotIn("claude:sess-candidate-c", sess_by_id)
        self.assertIn("claude:sess-candidate-c", cand_by_id)
        self.assertEqual(cand_by_id["claude:sess-candidate-c"]["tokens"], 2500000)

        # Usage: turn-1 priced (12000) + unpriced (5500) = 17500; turn-2 m-other (1M) & candidate (2.5M) excluded!
        usage = proj["usage"]
        self.assertEqual(usage["attributedTokens"], 17500)
        self.assertEqual(usage["unpricedTokens"], 5500)
        self.assertGreater(usage["knownCostUsd"], 0.0)
        self.assertLess(usage["knownCostUsd"], 1.0)
        self.assertEqual(usage["candidateSessionCount"], 1)
        self.assertEqual(usage["coverage"], "partial")
        # Candidate's huge spend must NOT trigger soft_budget alert!
        self.assertFalse(any(a["rule"] == "soft_budget" and a["active"] for a in proj["alerts"]))

        # Passive verification evidence extracted with zero execution
        runs = proj["verification"]["observedRuns"]
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["exitCode"], 0)
        self.assertTrue(runs[0]["passed"])
        self.assertTrue(runs[0]["matchesSuggested"])
        self.assertEqual(proj["verification"]["suggestedVerifyCmd"], "python3 -m unittest tests/test_core.py")

        # decide_side_effect updates ONLY goals.db and leaves matter_ledger SQLite byte-identical!
        ledger_sha_before = _sha256_file(self.matter_db)
        cand_attr_id = cand_by_id["claude:sess-candidate-c"]["attributionId"]
        dec_conf = decide_side_effect(
            matter_code,
            attribution_id=cand_attr_id,
            decision="confirmed",
            home_dir=self.home,
            agent_lens_home=self.lens_home,
        )
        self.assertTrue(dec_conf["ok"])
        self.assertEqual(dec_conf["attribution"]["level"], "confirmed")
        self.assertEqual(_sha256_file(self.matter_db), ledger_sha_before, "decide_side_effect MUST NOT touch matter_ledger")

        # Once confirmed, Session C moves into attributed sessions and counts toward spend
        proj_after_conf = build_goal_effects_projection(matter_code, home_dir=self.home, agent_lens_home=self.lens_home)
        self.assertIn("claude:sess-candidate-c", {s["sessionId"] for s in proj_after_conf["sessions"]})
        self.assertGreater(proj_after_conf["usage"]["knownCostUsd"], 5.0)
        self.assertTrue(any(a["rule"] == "soft_budget" and a["active"] for a in proj_after_conf["alerts"]))

        # Dismissing returns Session C out of confirmed sessions and still keeps matter_ledger byte-identical
        decide_side_effect(
            matter_code,
            attribution_id=cand_attr_id,
            decision="dismissed",
            home_dir=self.home,
            agent_lens_home=self.lens_home,
        )
        self.assertEqual(_sha256_file(self.matter_db), ledger_sha_before)
        proj_after_dis = build_goal_effects_projection(matter_code, home_dir=self.home, agent_lens_home=self.lens_home)
        self.assertNotIn("claude:sess-candidate-c", {s["sessionId"] for s in proj_after_dis["sessions"]})

        # Resolving the Matter stops expanding automatic attribution windows while preserving historical sessions!
        resolve_ts = int(now_ts + 30)
        self.matter_store.update_gate(matter_id, status_gate="resolved", outcome="achieved", now_ts=resolve_ts)
        _write_claude_session(
            self.home,
            "demo-repo",
            "sess-post-resolve-d",
            [
                {
                    "type": "user",
                    "timestamp": ts_to_iso(resolve_ts + 120.0),
                    "cwd": str(self.repo),
                    "message": {"role": "user", "content": f"[goal:{matter_code}] late follow-up after resolve"},
                },
            ],
        )
        proj_resolved = build_goal_effects_projection(matter_code, home_dir=self.home, agent_lens_home=self.lens_home)
        res_sids = {s["sessionId"] for s in proj_resolved["sessions"]}
        self.assertIn("claude:sess-linked-a", res_sids)
        self.assertNotIn("claude:sess-post-resolve-d", res_sids, "Resolved matter must stop auto-attribution expansion")

    def test_persistent_alerts_ack_unack_and_readonly_attention_projection(self) -> None:
        _mid, matter_code = self._seed_matter("Soft budget alert flow")

        # 1. Before goals.db exists: build_attention_projection creates ZERO files
        att_empty = build_attention_projection(self.store, agent_lens_home=self.lens_home)
        self.assertTrue(att_empty["ok"])
        self.assertEqual(att_empty["sourceStatus"]["goals"], {"available": False, "error": ""})
        self.assertFalse(self.lens_home.exists())

        # 2. Enable with low softBudgetUsd and seed confirmed spend -> triggers persistent soft_budget alert
        enable_managed_goal(
            matter_code,
            allowed_repos=[str(self.repo)],
            soft_budget_usd=0.01,
            home_dir=self.home,
            agent_lens_home=self.lens_home,
        )
        now_iso = ts_to_iso(time.time() + 1.0)
        _write_claude_session(
            self.home,
            "demo-repo",
            "sess-over-budget",
            [
                {
                    "type": "user",
                    "timestamp": now_iso,
                    "cwd": str(self.repo),
                    "message": {"role": "user", "content": f"[goal:{matter_code}] heavy run"},
                },
                {
                    "type": "assistant",
                    "timestamp": now_iso,
                    "cwd": str(self.repo),
                    "requestId": "req-over-1",
                    "message": {
                        "id": "msg-over-1",
                        "role": "assistant",
                        "model": "claude-sonnet-4-5",
                        "usage": {"input_tokens": 50000, "output_tokens": 10000},
                        "content": [{"type": "text", "text": "Done"}],
                    },
                },
            ],
        )

        proj = build_goal_effects_projection(matter_code, home_dir=self.home, agent_lens_home=self.lens_home)
        budget_alerts = [a for a in proj["alerts"] if a["rule"] == "soft_budget" and a["active"]]
        self.assertEqual(len(budget_alerts), 1)
        alert_id = budget_alerts[0]["alertId"]

        # 3. GET /api/attention projects open unacked goal alert with kind='goal_alert' & signalSource='goal_observer'
        st_att, hdrs_att, raw_att = dispatch_request(
            "GET",
            "/api/attention",
            self.store,
            host="127.0.0.1:4318",
            origin="http://127.0.0.1:4318",
            agent_lens_home=self.lens_home,
        )
        self.assertEqual(st_att, 200)
        self.assertEqual(hdrs_att.get("Cache-Control"), "no-store")
        att_data = json.loads(raw_att.decode("utf-8"))
        self.assertTrue(att_data["sourceStatus"]["goals"]["available"])
        goal_items = [it for it in att_data["items"] if it["kind"] == "goal_alert"]
        self.assertEqual(len(goal_items), 1)
        self.assertEqual(goal_items[0]["alertId"], alert_id)
        self.assertEqual(goal_items[0]["alertRule"], "soft_budget")
        self.assertEqual(goal_items[0]["matterCode"], matter_code)
        self.assertEqual(goal_items[0]["signalSource"], "goal_observer")

        # 4. Ack hides alert from /api/attention; unack restores it
        decide_side_effect(matter_code, alert_id=alert_id, alert_action="ack", home_dir=self.home, agent_lens_home=self.lens_home)
        att_acked = build_attention_projection(self.store, agent_lens_home=self.lens_home)
        self.assertEqual([it for it in att_acked["items"] if it["kind"] == "goal_alert"], [])

        decide_side_effect(matter_code, alert_id=alert_id, alert_action="unack", home_dir=self.home, agent_lens_home=self.lens_home)
        att_unacked = build_attention_projection(self.store, agent_lens_home=self.lens_home)
        self.assertEqual(len([it for it in att_unacked["items"] if it["kind"] == "goal_alert"]), 1)


class TestGoalAdaptersHttpAndCli(_HermeticGoalCase):
    def test_adapters_all_five_agents_three_tiers_inline_and_prefs(self) -> None:
        _mid, matter_code = self._seed_matter(
            "Adapter coverage check",
            dead_end="Tried polling filesystem mtimes; unreliable across editors",
        )
        en = enable_managed_goal(
            matter_code,
            allowed_repos=[str(self.repo)],
            home_dir=self.home,
            agent_lens_home=self.lens_home,
        )
        goal_dto = en["goal"]
        rev_short = goal_dto["revisionShort"]
        self.assertTrue(rev_short and len(rev_short) == 6)

        adapters = en["adapters"]
        self.assertEqual(set(adapters["byAgent"].keys()), set(VALID_GOAL_AGENTS))
        for ag in VALID_GOAL_AGENTS:
            self.assertEqual(set(adapters["byAgent"][ag].keys()), set(VALID_GOAL_TIERS))
            for tr in VALID_GOAL_TIERS:
                prompt = adapters["byAgent"][ag][tr]["prompt"]
                self.assertIn(f"[goal:{matter_code}]", prompt)
                self.assertIn(f"[rev:{rev_short}]", prompt)
                if tr == "minimal":
                    self.assertLessEqual(len(prompt.splitlines()), 4, f"Minimal prompt too long for {ag}")
                if tr == "guarded":
                    self.assertIn("Guardrails:", prompt)
                    self.assertIn("unreliable across editors", prompt)

        inline_prompt = adapters["inlinePrompt"]
        self.assertIn(f"[goal:{matter_code}]", inline_prompt)
        self.assertIn(f"[rev:{rev_short}]", inline_prompt)
        self.assertIn("```markdown", inline_prompt)

        # Preferences round-trip in goals.db
        save_goal_prefs(preferred_agent="pi", preferred_tier="guarded", agent_lens_home=self.lens_home)
        self.assertEqual(get_goal_prefs(agent_lens_home=self.lens_home), ("pi", "guarded"))

        # Inline mode flag selects inlinePrompt as primary prompt
        matter_info = {"matterCode": matter_code, "visibility": "normal", "deadEnds": []}
        inline_bundle = build_adapters_for_goal(matter=matter_info, goal_dto=goal_dto, agent="codex", tier="standard", inline=True)
        self.assertTrue(inline_bundle["inline"])
        self.assertEqual(inline_bundle["prompt"], inline_bundle["inlinePrompt"])

    def test_http_endpoints_security_no_store_strict_booleans_and_mock_isolation(self) -> None:
        _mid, matter_code = self._seed_matter("HTTP security matrix")
        get_routes = (
            f"/api/matters/{matter_code}/goal",
            f"/api/matters/{matter_code}/side-effects",
        )
        post_routes = (
            f"/api/matters/{matter_code}/goal-enable",
            f"/api/matters/{matter_code}/goal-bind",
            f"/api/matters/{matter_code}/goal-save",
            f"/api/matters/{matter_code}/goal-unbind",
            f"/api/matters/{matter_code}/side-effects-decide",
        )

        # 1. All GETs enforce no-store, no-CORS, and reject mockState when mock_only=False
        for gpath in get_routes:
            st_ok, hdrs_ok, raw_ok = dispatch_request(
                "GET",
                gpath,
                self.store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                agent_lens_home=self.lens_home,
            )
            self.assertEqual(st_ok, 200, raw_ok.decode("utf-8"))
            self.assertEqual(hdrs_ok.get("Cache-Control"), "no-store")
            self.assertNotIn("Access-Control-Allow-Origin", hdrs_ok)

            st_cp, hdrs_cp, _ = dispatch_request(
                "GET",
                gpath,
                self.store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:9999",
                agent_lens_home=self.lens_home,
            )
            self.assertEqual(st_cp, 403, f"Cross-port origin must be blocked on {gpath}")
            self.assertNotIn("Access-Control-Allow-Origin", hdrs_cp)

            st_mock_off, _, raw_mock_off = dispatch_request(
                "GET",
                f"{gpath}?mockState=ready_race",
                self.store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                mock_only=False,
                agent_lens_home=self.lens_home,
            )
            self.assertEqual(st_mock_off, 403)
            self.assertEqual(json.loads(raw_mock_off.decode("utf-8"))["error"], "mock_mode_disabled")

        # 2. All POSTs block cross-port origin, originless without token, and Sec-Fetch-Site: cross-site with ZERO CORS
        for ppath in post_routes:
            st_cp, h_cp, _ = dispatch_request(
                "POST",
                ppath,
                self.store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:9999",
                body=b"{}",
                agent_lens_home=self.lens_home,
            )
            self.assertEqual(st_cp, 403, f"Cross-port POST must fail on {ppath}")
            self.assertNotIn("Access-Control-Allow-Origin", h_cp)

            st_no, h_no, _ = dispatch_request(
                "POST",
                ppath,
                self.store,
                host="127.0.0.1:4318",
                origin="",
                body=b"{}",
                expected_local_token="secret-tok",
                agent_lens_home=self.lens_home,
            )
            self.assertEqual(st_no, 403, f"Originless POST without token must fail on {ppath}")
            self.assertNotIn("Access-Control-Allow-Origin", h_no)

            st_sfs, h_sfs, _ = dispatch_request(
                "POST",
                ppath,
                self.store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                sec_fetch_site="cross-site",
                body=b"{}",
                agent_lens_home=self.lens_home,
            )
            self.assertEqual(st_sfs, 403, f"Cross-site Sec-Fetch-Site must fail on {ppath}")
            self.assertNotIn("Access-Control-Allow-Origin", h_sfs)

        # 3. Strict boolean & payload validation returns 400 with no CORS
        bad_payloads = [
            (f"/api/matters/{matter_code}/goal-enable", {"allowLocalOnly": "false"}, "invalid_boolean_field"),
            (f"/api/matters/{matter_code}/goal-enable", {"allowedRepos": "not-a-list"}, "invalid_allowed_repos"),
            (f"/api/matters/{matter_code}/goal-enable", {"softBudgetUsd": True}, "invalid_budget"),
            (f"/api/matters/{matter_code}/goal-bind", {"path": "/tmp/x.md", "allowLocalOnly": "true"}, "invalid_boolean_field"),
            (f"/api/matters/{matter_code}/side-effects-decide", {"decision": "bogus", "obsId": "obs_1"}, "invalid_decision"),
        ]
        for bpath, bbody, exp_err in bad_payloads:
            st_b, h_b, raw_b = dispatch_request(
                "POST",
                bpath,
                self.store,
                host="127.0.0.1:4318",
                origin="http://127.0.0.1:4318",
                body=json.dumps(bbody).encode("utf-8"),
                agent_lens_home=self.lens_home,
            )
            self.assertEqual(st_b, 400, f"Expected 400 on {bpath} {bbody}: {raw_b.decode('utf-8')}")
            self.assertEqual(json.loads(raw_b.decode("utf-8"))["error"], exp_err)
            self.assertNotIn("Access-Control-Allow-Origin", h_b)

        # 4. Valid HTTP round-trip: enable -> save -> GET goal & side-effects -> unbind
        st_en, h_en, raw_en = dispatch_request(
            "POST",
            f"/api/matters/{matter_code}/goal-enable",
            self.store,
            host="127.0.0.1:4318",
            origin="http://127.0.0.1:4318",
            body=json.dumps({"allowedRepos": [str(self.repo)], "softBudgetUsd": 12.5}).encode("utf-8"),
            agent_lens_home=self.lens_home,
        )
        self.assertEqual(st_en, 200, raw_en.decode("utf-8"))
        self.assertEqual(h_en.get("Cache-Control"), "no-store")
        self.assertTrue(json.loads(raw_en.decode("utf-8"))["bound"])

        st_sv, h_sv, raw_sv = dispatch_request(
            "POST",
            f"/api/matters/{matter_code}/goal-save",
            self.store,
            host="127.0.0.1:4318",
            origin="http://127.0.0.1:4318",
            body=json.dumps({"preferredAgent": "codex", "preferredTier": "standard"}).encode("utf-8"),
            agent_lens_home=self.lens_home,
        )
        self.assertEqual(st_sv, 200, raw_sv.decode("utf-8"))
        self.assertEqual(h_sv.get("Cache-Control"), "no-store")
        self.assertEqual(json.loads(raw_sv.decode("utf-8"))["preferredAgent"], "codex")

        # Also exercise valid HTTP POST on side-effects-decide (ack/unack via alert_id or bind)
        st_ub, h_ub, raw_ub = dispatch_request(
            "POST",
            f"/api/matters/{matter_code}/goal-unbind",
            self.store,
            host="127.0.0.1:4318",
            origin="http://127.0.0.1:4318",
            body=b"{}",
            agent_lens_home=self.lens_home,
        )
        self.assertEqual(st_ub, 200)
        self.assertEqual(h_ub.get("Cache-Control"), "no-store")
        self.assertTrue(json.loads(raw_ub.decode("utf-8"))["unbound"])

        # Valid HTTP POST on goal-bind (bound_readonly) verifies Cache-Control: no-store too
        ro_spec = self.repo / "HTTP_GOAL.md"
        ro_spec.write_text("# HTTP Bind Spec\n\n## Goal\nVerify HTTP bind.\n", encoding="utf-8")
        st_bd, h_bd, raw_bd = dispatch_request(
            "POST",
            f"/api/matters/{matter_code}/goal-bind",
            self.store,
            host="127.0.0.1:4318",
            origin="http://127.0.0.1:4318",
            body=json.dumps({"path": str(ro_spec), "allowedRepos": [str(self.repo)]}).encode("utf-8"),
            agent_lens_home=self.lens_home,
        )
        self.assertEqual(st_bd, 200, raw_bd.decode("utf-8"))
        self.assertEqual(h_bd.get("Cache-Control"), "no-store")
        self.assertEqual(json.loads(raw_bd.decode("utf-8"))["goal"]["mode"], "bound_readonly")

        # Valid HTTP POST on side-effects-decide (alertId + alertAction) verifies 404 + no-store + no-CORS
        st_dec_404, h_dec_404, raw_dec_404 = dispatch_request(
            "POST",
            f"/api/matters/{matter_code}/side-effects-decide",
            self.store,
            host="127.0.0.1:4318",
            origin="http://127.0.0.1:4318",
            body=json.dumps({"alertId": "alrt_nonexistent", "alertAction": "ack"}).encode("utf-8"),
            agent_lens_home=self.lens_home,
        )
        self.assertEqual(st_dec_404, 404, raw_dec_404.decode("utf-8"))
        self.assertEqual(h_dec_404.get("Cache-Control"), "no-store")
        self.assertNotIn("Access-Control-Allow-Origin", h_dec_404)

        # 5. Mock-only fixtures work cleanly when mock_only=True and create zero files in isolated lens_home
        fresh_mock_home = self.root / "mock-only-lens-home"
        st_mg, h_mg, raw_mg = dispatch_request(
            "GET",
            "/api/matters/m-8k2p/goal?mockState=ready_race",
            self.store,
            host="127.0.0.1:4318",
            origin="http://127.0.0.1:4318",
            mock_only=True,
            agent_lens_home=fresh_mock_home,
        )
        self.assertEqual(st_mg, 200, raw_mg.decode("utf-8"))
        self.assertEqual(h_mg.get("Cache-Control"), "no-store")
        mg_data = json.loads(raw_mg.decode("utf-8"))
        self.assertTrue(mg_data["ok"])
        self.assertTrue(mg_data["bound"])

        st_ms, h_ms, raw_ms = dispatch_request(
            "GET",
            "/api/matters/m-8k2p/side-effects?mockState=ready_race",
            self.store,
            host="127.0.0.1:4318",
            origin="http://127.0.0.1:4318",
            mock_only=True,
            agent_lens_home=fresh_mock_home,
        )
        self.assertEqual(st_ms, 200, raw_ms.decode("utf-8"))
        self.assertEqual(h_ms.get("Cache-Control"), "no-store")
        ms_data = json.loads(raw_ms.decode("utf-8"))
        self.assertTrue(ms_data["ok"])
        for req_key in ("asOf", "partial", "sourceErrors", "git", "sessions", "usage", "verification", "alerts", "candidates", "providerCoverage"):
            self.assertIn(req_key, ms_data)

        st_unb_m, _, raw_unb_m = dispatch_request(
            "GET",
            "/api/matters/m-7c3r/goal?mockState=ready_race",
            self.store,
            host="127.0.0.1:4318",
            origin="http://127.0.0.1:4318",
            mock_only=True,
            agent_lens_home=fresh_mock_home,
        )
        self.assertEqual(st_unb_m, 200, raw_unb_m.decode("utf-8"))
        self.assertFalse(json.loads(raw_unb_m.decode("utf-8"))["bound"])
        self.assertFalse(fresh_mock_home.exists())

    def test_goal_cli_flags_clipboard_fallback_and_stage_host_probe(self) -> None:
        _mid, matter_code = self._seed_matter("CLI handoff verification")
        managed_md = self.xdg_data / "agent-lens" / "goals" / f"{matter_code}.md"

        def _invoke(argv: List[str]) -> Tuple[int, str, str]:
            out_buf = io.StringIO()
            err_buf = io.StringIO()
            with redirect_stdout(out_buf), redirect_stderr(err_buf):
                rc = goal_cli_main(argv)
            return rc, out_buf.getvalue(), err_buf.getvalue()

        common_flags = ["--home", str(self.home), "--agent-lens-home", str(self.lens_home)]

        # 1. Default call prints prompt without creating files or goals.db
        rc_def, out_def, _ = _invoke([matter_code, *common_flags])
        self.assertEqual(rc_def, 0)
        self.assertIn(f"[goal:{matter_code}]", out_def)
        self.assertFalse(managed_md.exists())
        self.assertFalse(goals_db_path(self.lens_home).exists())

        # 2. --path prints planned path without mutating disk
        rc_p, out_p, _ = _invoke([matter_code, "--path", *common_flags])
        self.assertEqual(rc_p, 0)
        self.assertEqual(pathlib.Path(out_p.strip()).resolve(), managed_md.resolve())
        self.assertFalse(managed_md.exists())

        # 3. --init creates managed file idempotently; --agent pi --tier guarded --inline --json
        rc_init, out_init, _ = _invoke(
            [matter_code, "--init", "--repo", str(self.repo), "--agent", "pi", "--tier", "guarded", "--inline", "--json", *common_flags]
        )
        self.assertEqual(rc_init, 0, out_init)
        init_payload = json.loads(out_init)
        self.assertTrue(init_payload["ok"])
        self.assertTrue(init_payload["bound"])
        self.assertTrue(init_payload["created"])
        self.assertEqual(init_payload["agent"], "pi")
        self.assertEqual(init_payload["tier"], "guarded")
        self.assertTrue(init_payload["inline"])
        self.assertIn("```markdown", init_payload["prompt"])
        self.assertTrue(managed_md.is_file())

        # Second --init is idempotent (`created: false`)
        rc_init2, out_init2, _ = _invoke([matter_code, "--init", "--json", *common_flags])
        self.assertEqual(rc_init2, 0)
        self.assertFalse(json.loads(out_init2)["created"])

        # 4. --copy failure returns non-zero while STILL printing prompt to stdout
        with mock.patch("lens_data.goals.cli._copy_to_clipboard", return_value=(False, "clipboard_tool_unavailable")):
            rc_cp, out_cp, err_cp = _invoke([matter_code, "--copy", "--agent", "claude", "--tier", "minimal", *common_flags])
        self.assertEqual(rc_cp, 1)
        self.assertIn(f"[goal:{matter_code}]", out_cp)
        self.assertIn("clipboard_tool_unavailable", err_cp)

        # 5. Wrapper `./scripts/backread goal --help` and `stage_host` probe both pass cleanly
        help_proc = subprocess.run(
            [str(REPO_ROOT / "scripts" / "backread"), "goal", "--help"],
            cwd=str(self.root),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
        self.assertIn("--init", help_proc.stdout)

        from scripts._package_host import stage_host

        staged_dir = self.root / "staged_host"
        stage_host(REPO_ROOT, staged_dir)
        self.assertTrue((staged_dir / "lens_data" / "goals" / "cli.py").is_file())


if __name__ == "__main__":
    unittest.main()
