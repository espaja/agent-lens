#!/usr/bin/env python3
"""Falsifiable acceptance tests for the Event-Sourced Matter & Trace Ledger."""

from __future__ import annotations

import csv
import json
import os
import pathlib
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from typing import Dict, List, Optional, Tuple

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.matter_ledger import (  # noqa: E402
    ImmutableTraceError,
    InvalidOutcomeError,
    LedgerStore,
    PROPOSED_SINK_SECONDS,
    PinCapExceededError,
    RefVerificationError,
    SqliteLedgerStore,
    cli_main,
    drain_cloud_inbox,
    export_cloud_brief,
    generate_ulid,
    import_legacy_ledger,
    is_valid_ulid,
    load_policy_overlay,
    resolve_scope_hint,
    sync_cloud_mailbox,
    ulid_timestamp_ms,
    verify_raw_ref,
)
from lens_data.matter_ledger.toml_compat import loads_toml  # noqa: E402

LENS_BIN = REPO_ROOT / "scripts" / "lens"


def _make_clean_env(root: pathlib.Path, *, session_id: Optional[str] = "test-tty-main") -> Dict[str, str]:
    env: Dict[str, str] = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
        "HOME": str(root / "home"),
        "XDG_CONFIG_HOME": str(root / "xdg_config"),
        "XDG_DATA_HOME": str(root / "xdg_data"),
    }
    if session_id is not None:
        env["LENS_SESSION_ID"] = session_id
    return env


def _init_git_repo(repo_dir: pathlib.Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.email", "ledger@example.test"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Ledger Test"], cwd=str(repo_dir), check=True)
    (repo_dir / "README.md").write_text("# Test Repo\n", encoding="utf-8")
    (repo_dir / "src").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "main.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo_dir), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial commit"], cwd=str(repo_dir), check=True)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(repo_dir), text=True).strip()
    return sha


def _run_lens_cli(
    args: List[str],
    *,
    env: Dict[str, str],
    cwd: Optional[pathlib.Path] = None,
) -> Tuple[subprocess.CompletedProcess[str], float]:
    t0 = time.perf_counter()
    proc = subprocess.run(
        [str(LENS_BIN), *args],
        cwd=str(cwd) if cwd is not None else str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=10.0,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return proc, elapsed_ms


class TestMatterTraceLedgerInvariants(unittest.TestCase):
    def test_01_cold_start_isolation_under_50ms_per_cli_call(self) -> None:
        """Cold-Start Isolation: init -> seed -> focus -> trace -> brief -> resolve < 50ms per CLI call."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            workspace = root / "clean_workspace"
            workspace.mkdir(parents=True, exist_ok=True)
            env = _make_clean_env(root, session_id="cold-start-tty")

            # Warm OS Mach-O / vnode cache on scripts/lens once against a throwaway dir, then test a brand-new cold XDG root
            warm_root = root / "warm_probe"
            _run_lens_cli(["matters"], env=_make_clean_env(warm_root))

            p_init, ms_init = _run_lens_cli(["init"], env=env, cwd=workspace)
            self.assertEqual(p_init.returncode, 0, p_init.stderr)

            p_seed, ms_seed = _run_lens_cli(["seed", "Ship headless event-sourced ledger"], env=env, cwd=workspace)
            self.assertEqual(p_seed.returncode, 0, p_seed.stderr)
            m_code = re.search(r"\b(m-[0-9a-f]{4})\b", p_seed.stdout)
            self.assertIsNotNone(m_code, f"Missing short code in seed output: {p_seed.stdout!r}")
            assert m_code is not None
            code = m_code.group(1)

            p_focus, ms_focus = _run_lens_cli(["focus", code], env=env, cwd=workspace)
            self.assertEqual(p_focus.returncode, 0, p_focus.stderr)

            p_trace, ms_trace = _run_lens_cli(
                ["trace", "Validated STRICT tables and WAL triggers", "--kind", "progress"],
                env=env,
                cwd=workspace,
            )
            self.assertEqual(p_trace.returncode, 0, p_trace.stderr)

            p_brief, ms_brief = _run_lens_cli(["brief"], env=env, cwd=workspace)
            self.assertEqual(p_brief.returncode, 0, p_brief.stderr)
            self.assertIn(code, p_brief.stdout)

            p_resolve, ms_resolve = _run_lens_cli(
                ["resolve", code, "--outcome", "achieved", "All invariants verified"],
                env=env,
                cwd=workspace,
            )
            self.assertEqual(p_resolve.returncode, 0, p_resolve.stderr)

            timings = [
                ("init", ms_init),
                ("seed", ms_seed),
                ("focus", ms_focus),
                ("trace", ms_trace),
                ("brief", ms_brief),
                ("resolve", ms_resolve),
            ]
            for step_name, step_ms in timings:
                self.assertLess(
                    step_ms,
                    50.0,
                    f"Cold-start step {step_name!r} exceeded 50ms budget: {step_ms:.2f}ms (all={timings})",
                )

            expected_db = root / "xdg_data" / "agent-lens" / "ledger.db"
            self.assertTrue(expected_db.is_file())
            self.assertFalse((root / "xdg_config" / "agent-lens" / "config.toml").exists())
            self.assertEqual(list(workspace.rglob("*.db")), [])

    def test_02_storage_immutability_focus_cap_strict_schema_and_protocol(self) -> None:
        """SQLite STRICT WAL triggers enforce trace immutability, <=4 pinned focus cap, and valid outcomes."""
        with tempfile.TemporaryDirectory() as td:
            db_path = pathlib.Path(td) / "ledger.db"
            store = SqliteLedgerStore(db_path)
            self.assertIsInstance(store, LedgerStore)
            init_res = store.init_schema()
            self.assertEqual(init_res["journal_mode"], "wal")

            # Verify monotonic time-sortable ULIDs
            ulids = [generate_ulid() for _ in range(16)]
            for u in ulids:
                self.assertTrue(is_valid_ulid(u), u)
                self.assertGreater(ulid_timestamp_ms(u), 0)
            self.assertEqual(ulids, sorted(ulids))

            # Verify SQLite STRICT table DDL
            raw_con = sqlite3.connect(str(db_path), isolation_level=None)
            try:
                ddl_rows = raw_con.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type = 'table' "
                    "AND name IN ('matters', 'traces', 'session_bindings')"
                ).fetchall()
                self.assertEqual(len(ddl_rows), 3)
                for tbl_name, ddl_sql in ddl_rows:
                    self.assertIn("STRICT", str(ddl_sql).upper(), f"Table {tbl_name} must be STRICT")

                # Seed 4 active pinned matters -> succeeds; 5th active pinned matter -> rejected by trigger
                pinned_matters = [
                    store.seed_matter(f"Pinned focus #{idx}", is_pinned=True)
                    for idx in range(1, 5)
                ]
                self.assertEqual(len(pinned_matters), 4)

                with self.assertRaises(PinCapExceededError):
                    store.seed_matter("Pinned focus #5", is_pinned=True)

                unpinned_5 = store.seed_matter("Unpinned active #5", is_pinned=False)
                with self.assertRaises(PinCapExceededError):
                    store.update_gate(unpinned_5.code, is_pinned=True)

                # Raw SQL bypass attempt for 5th active pinned matter must ALSO abort in SQLite trigger
                with self.assertRaises(sqlite3.IntegrityError) as raw_pin_err:
                    raw_con.execute(
                        "UPDATE matters SET is_pinned = 1 WHERE id = ?",
                        (unpinned_5.id,),
                    )
                self.assertIn("ERR_PIN_CAP", str(raw_pin_err.exception))

                # Parking one pinned matter on wake_condition frees a slot for matter #5
                store.update_gate(pinned_matters[0].code, is_pinned=False, wake_condition="2026-12-30")
                promoted_5 = store.update_gate(unpinned_5.code, is_pinned=True)
                self.assertEqual(promoted_5.is_pinned, 1)

                # Reject status_gate='resolved' without valid outcome ('achieved', 'falsified', 'dropped')
                with self.assertRaises(InvalidOutcomeError):
                    store.update_gate(promoted_5.code, status_gate="resolved", outcome=None)
                with self.assertRaises(sqlite3.IntegrityError) as raw_out_upd:
                    raw_con.execute(
                        "UPDATE matters SET status_gate = 'resolved', outcome = NULL, is_pinned = 0 WHERE id = ?",
                        (promoted_5.id,),
                    )
                self.assertIn("ERR_INVALID_OUTCOME", str(raw_out_upd.exception))
                with self.assertRaises(sqlite3.IntegrityError):
                    raw_con.execute(
                        "INSERT INTO matters (id, code, seed_text, status_gate, outcome, is_pinned, is_grounded, "
                        "visibility, baseline_sessions, created_at, updated_at) "
                        "VALUES (?, 'm-ffff', 'bad resolved', 'resolved', NULL, 0, 1, 'normal', 0, 100, 100)",
                        (generate_ulid(),),
                    )

                # Valid falsification outcome works cleanly
                falsified = store.update_gate(promoted_5.code, status_gate="resolved", outcome="falsified")
                self.assertEqual(falsified.status_gate, "resolved")
                self.assertEqual(falsified.outcome, "falsified")
                self.assertEqual(falsified.is_pinned, 0)

                # Trace immutability checks:
                # 1) Unassigned trace can ONLY transition matter_id NULL -> valid matters.id with identical payload
                buffered = store.append_trace(
                    "Buffered observation",
                    kind="dead_end",
                    actor_source="claude",
                    matter_id=None,
                    raw_ref="https://example.org/log/1",
                    scope_hint="/Users/example/repo",
                ).trace
                self.assertIsNone(buffered.matter_id)

                # Reject DELETE on traces
                with self.assertRaises(sqlite3.IntegrityError) as del_err:
                    raw_con.execute("DELETE FROM traces WHERE id = ?", (buffered.id,))
                self.assertIn("ERR_IMMUTABLE_TRACE", str(del_err.exception))

                # Reject attaching to nonexistent matter_id (even without PRAGMA foreign_keys=ON!)
                with self.assertRaises(sqlite3.IntegrityError) as bad_fk_err:
                    raw_con.execute(
                        "UPDATE traces SET matter_id = ? WHERE id = ?",
                        (generate_ulid(), buffered.id),
                    )
                self.assertIn("ERR_IMMUTABLE_TRACE", str(bad_fk_err.exception))

                # Reject mutating any payload column during NULL -> valid matter_id transition
                target_m = pinned_matters[1]
                for tampered_col, tampered_val in (
                    ("summary", "'tampered summary'"),
                    ("kind", "'progress'"),
                    ("actor_source", "'human'"),
                    ("raw_ref", "NULL"),
                    ("scope_hint", "'/Users/example/other'"),
                    ("visibility", "'local_only'"),
                    ("created_at", "999999"),
                ):
                    with self.assertRaises(sqlite3.IntegrityError) as col_err:
                        raw_con.execute(
                            f"UPDATE traces SET matter_id = ?, {tampered_col} = {tampered_val} WHERE id = ?",
                            (target_m.id, buffered.id),
                        )
                    self.assertIn("ERR_IMMUTABLE_TRACE", str(col_err.exception))

                # Valid one-way attachment succeeds
                attached = store.attach_trace(buffered.id[:10], target_m.code)
                self.assertEqual(attached.matter_id, target_m.id)

                # Once attached, further matter_id reassignment or unbinding to NULL is rejected
                with self.assertRaises(ImmutableTraceError):
                    store.attach_trace(attached.id, pinned_matters[2].code)
                with self.assertRaises(sqlite3.IntegrityError) as unbind_err:
                    raw_con.execute("UPDATE traces SET matter_id = NULL WHERE id = ?", (attached.id,))
                self.assertIn("ERR_IMMUTABLE_TRACE", str(unbind_err.exception))
            finally:
                raw_con.close()

    def test_03_idempotency_worktree_normalization_routing_mute_ref_and_fold(self) -> None:
        """Verify idempotent traces, git worktree scope parity, 4-tier routing, mute gate, --ref check, and fold."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            main_repo = root / "primary_repo"
            wt_repo = root / "secondary_worktree"
            outside_dir = root / "plain_dir"
            outside_dir.mkdir(parents=True, exist_ok=True)

            commit_sha = _init_git_repo(main_repo)
            subprocess.run(
                ["git", "worktree", "add", "-q", "-b", "wt-branch", str(wt_repo)],
                cwd=str(main_repo),
                check=True,
            )

            # Worktree normalization parity (primary root == primary subdir == worktree root == worktree subdir)
            primary_scope = resolve_scope_hint(main_repo)
            self.assertIsNotNone(primary_scope)
            self.assertEqual(resolve_scope_hint(main_repo / "src"), primary_scope)
            self.assertEqual(resolve_scope_hint(wt_repo), primary_scope)
            self.assertEqual(resolve_scope_hint(wt_repo / "src"), primary_scope)

            # Seed from primary repo, invoke CLI from secondary worktree with unbound session -> resolves identical scope_hint
            env_unbound = _make_clean_env(root, session_id="")
            _run_lens_cli(["init"], env=env_unbound, cwd=main_repo)
            p_seed, _ = _run_lens_cli(["seed", "Cross-worktree feature", "--json"], env=env_unbound, cwd=main_repo)
            self.assertEqual(p_seed.returncode, 0, p_seed.stderr)
            m1 = json.loads(p_seed.stdout)["matter"]
            self.assertEqual(m1["scope_hint"], primary_scope)

            # Tier 3 routing from secondary git worktree (no session binding, unique active matter in common repo!)
            p_wt_trace, _ = _run_lens_cli(
                [
                    "trace",
                    "Commit verified from secondary worktree",
                    "--kind",
                    "progress",
                    "--actor",
                    "codex",
                    "--ref",
                    commit_sha[:10],
                    "--idempotency-key",
                    "wt-idem-001",
                    "--json",
                ],
                env=env_unbound,
                cwd=wt_repo / "src",
            )
            self.assertEqual(p_wt_trace.returncode, 0, p_wt_trace.stderr)
            wt_payload = json.loads(p_wt_trace.stdout)
            self.assertTrue(wt_payload["created"])
            self.assertEqual(wt_payload["route_source"], "unique_repo_scope")
            self.assertEqual(wt_payload["trace"]["matter_id"], m1["id"])
            self.assertEqual(wt_payload["trace"]["scope_hint"], primary_scope)

            # Idempotency replay: identical idempotency_key is a clean no-op
            p_replay, _ = _run_lens_cli(
                [
                    "trace",
                    "Commit verified from secondary worktree",
                    "--kind",
                    "progress",
                    "--idempotency-key",
                    "wt-idem-001",
                    "--json",
                ],
                env=env_unbound,
                cwd=wt_repo,
            )
            self.assertEqual(p_replay.returncode, 0, p_replay.stderr)
            replay_payload = json.loads(p_replay.stdout)
            self.assertFalse(replay_payload["created"])
            self.assertEqual(replay_payload["trace"]["id"], wt_payload["trace"]["id"])

            # Static --ref verification rejects fabricated local files and fabricated Git SHAs
            p_bad_file, _ = _run_lens_cli(
                ["trace", "Hallucinated file", "--kind", "context", "--ref", "src/does_not_exist.py"],
                env=env_unbound,
                cwd=wt_repo,
            )
            self.assertNotEqual(p_bad_file.returncode, 0)
            self.assertIn("ERR_INVALID_REF", p_bad_file.stderr)

            p_bad_sha, _ = _run_lens_cli(
                ["trace", "Hallucinated commit", "--kind", "progress", "--ref", "deadbeefcafebabe1234"],
                env=env_unbound,
                cwd=wt_repo,
            )
            self.assertNotEqual(p_bad_sha.returncode, 0)
            self.assertIn("ERR_INVALID_REF", p_bad_sha.stderr)

            # Real file with :line anchor passes static verification
            self.assertEqual(verify_raw_ref("src/main.py:1", cwd=wt_repo), "src/main.py:1")
            with self.assertRaises(RefVerificationError):
                verify_raw_ref("deadbeef1234", cwd=outside_dir)

            # Seed a 2nd active matter in the same repo -> unique_repo_scope no longer guesses; falls back to buffer!
            p_seed2, _ = _run_lens_cli(["seed", "Second concurrent repo matter", "--json"], env=env_unbound, cwd=wt_repo)
            m2 = json.loads(p_seed2.stdout)["matter"]
            self.assertNotEqual(m1["code"], m2["code"])

            p_buf, _ = _run_lens_cli(
                ["trace", "Ambiguous repo trace buffered safely", "--kind", "dead_end", "--json"],
                env=env_unbound,
                cwd=wt_repo,
            )
            buf_payload = json.loads(p_buf.stdout)
            self.assertEqual(buf_payload["route_source"], "unassigned_buffer")
            self.assertIsNone(buf_payload["trace"]["matter_id"])
            self.assertEqual(buf_payload["trace"]["scope_hint"], primary_scope)

            # Tier 2 (session sticky binding) overrides ambiguous repo scope, and Tier 1 (--matter) overrides session
            env_sess = _make_clean_env(root, session_id="tty-window-42")
            _run_lens_cli(["focus", m1["code"]], env=env_sess, cwd=wt_repo)
            p_t2, _ = _run_lens_cli(
                ["trace", "Routed via sticky session", "--kind", "intent", "--json"],
                env=env_sess,
                cwd=outside_dir,
            )
            t2_payload = json.loads(p_t2.stdout)
            self.assertEqual(t2_payload["route_source"], "session_binding")
            self.assertEqual(t2_payload["trace"]["matter_id"], m1["id"])

            p_t1, _ = _run_lens_cli(
                ["trace", "Routed via explicit --matter", "--kind", "blocker", "--matter", m2["code"], "--json"],
                env=env_sess,
                cwd=outside_dir,
            )
            t1_payload = json.loads(p_t1.stdout)
            self.assertEqual(t1_payload["route_source"], "explicit_matter")
            self.assertEqual(t1_payload["trace"]["matter_id"], m2["id"])

            # Subagent / background mute gate silently ignores seed & trace without polluting DB
            store = SqliteLedgerStore(root / "xdg_data" / "agent-lens" / "ledger.db")
            before_count = len(store.list_traces(limit=500))
            for mute_var, mute_val in (
                ("AGENT_LENS_SUBAGENT", "1"),
                ("BOUNTY_ID", "bounty-xyz"),
                ("AGENT_SUBAGENT_DEPTH", "2"),
            ):
                muted_env = {**env_sess, mute_var: mute_val}
                pm_s, _ = _run_lens_cli(["seed", "Subagent noise matter", "--json"], env=muted_env, cwd=main_repo)
                self.assertEqual(pm_s.returncode, 0)
                self.assertTrue(json.loads(pm_s.stdout)["muted"])
                pm_t, _ = _run_lens_cli(
                    ["trace", "Subagent noise trace", "--kind", "progress", "--json"],
                    env=muted_env,
                    cwd=main_repo,
                )
                self.assertEqual(pm_t.returncode, 0)
                self.assertTrue(json.loads(pm_t.stdout)["muted"])
            self.assertEqual(len(store.list_traces(limit=500)), before_count)

            # Non-human seed enters status_gate='proposed', sinks after 48h, promotes on human focus
            now_ts = int(time.time())
            sunk_prop = store.seed_matter(
                "Old agent proposal",
                actor_source="gemini",
                now_ts=now_ts - PROPOSED_SINK_SECONDS - 60,
            )
            fresh_prop = store.seed_matter("Fresh agent proposal", actor_source="claude", now_ts=now_ts)
            self.assertEqual(sunk_prop.status_gate, "proposed")
            self.assertEqual(fresh_prop.status_gate, "proposed")

            visible_codes = {p.code for p in store.query_profile(now_ts=now_ts)}
            self.assertIn(fresh_prop.code, visible_codes)
            self.assertNotIn(sunk_prop.code, visible_codes)

            _run_lens_cli(["focus", fresh_prop.code, "--no-pin"], env=env_sess, cwd=main_repo)
            promoted = store.get_matter(fresh_prop.code)
            assert promoted is not None
            self.assertEqual(promoted.status_gate, "active")

            # Lazy incremental brief folding (folded_trace_id cursor) without mutating historical traces
            traces_before_fold = store.list_traces(matter_id=m1["id"])
            self.assertEqual(len(traces_before_fold), 2)
            p_fold_preview, _ = _run_lens_cli(["fold", m1["code"], "--json"], env=env_sess, cwd=main_repo)
            fold_prev = json.loads(p_fold_preview.stdout)
            self.assertEqual(fold_prev["delta_count"], 2)

            p_fold_apply, _ = _run_lens_cli(
                ["fold", m1["code"], "--brief", "Folded checkpoint v1", "--json"],
                env=env_sess,
                cwd=main_repo,
            )
            fold_done = json.loads(p_fold_apply.stdout)
            self.assertTrue(fold_done["updated"])
            self.assertEqual(fold_done["matter"]["current_brief"], "Folded checkpoint v1")
            self.assertEqual(fold_done["matter"]["folded_trace_id"], traces_before_fold[-1].id)
            self.assertEqual(store.list_traces(matter_id=m1["id"]), traces_before_fold)

            # Subsequent fold sees 0 delta until a new trace arrives
            self.assertEqual(len(store.fold_matter(m1["code"]).delta_traces), 0)
            t_new = store.append_trace("Post-fold step", kind="progress", matter_id=m1["id"]).trace
            delta_after = store.fold_matter(m1["code"]).delta_traces
            self.assertEqual([t.id for t in delta_after], [t_new.id])

            # Deterministic post-commit and agent-stop hooks
            (main_repo / "src" / "main.py").write_text("VALUE = 2\n", encoding="utf-8")
            # Dirty tree with old trace (>30m ago) triggers exit code 2 reminder on agent-stop
            m_stop = store.seed_matter("Hook stop check", scope_hint=primary_scope, now_ts=now_ts - 3600)
            store.bind_session("session:hook-tty", m_stop.id, now_ts=now_ts)
            rc_stop_dirty = cli_main(
                ["hook", "agent-stop", "--cwd", str(main_repo)],
                environ={**env_unbound, "LENS_SESSION_ID": "hook-tty"},
            )
            self.assertEqual(rc_stop_dirty, 2)

            subprocess.run(["git", "add", "src/main.py"], cwd=str(main_repo), check=True)
            subprocess.run(
                ["git", "commit", "-q", "-m", f"Revert broken experiment [{m_stop.code}]"],
                cwd=str(main_repo),
                check=True,
            )
            rc_post = cli_main(
                ["hook", "post-commit", "--cwd", str(main_repo)],
                environ={**env_unbound, "LENS_SESSION_ID": "hook-tty"},
            )
            self.assertEqual(rc_post, 0)
            # Re-running post-commit on same HEAD is idempotent
            cli_main(
                ["hook", "post-commit", "--cwd", str(main_repo)],
                environ={**env_unbound, "LENS_SESSION_ID": "hook-tty"},
            )
            hook_traces = store.list_traces(matter_id=m_stop.id)
            self.assertEqual(len(hook_traces), 1)
            self.assertEqual(hook_traces[0].kind, "dead_end")
            self.assertEqual(hook_traces[0].actor_source, "git")

    def test_04_grounding_transition_and_legacy_ledger_import(self) -> None:
        """Imported ungrounded matters emit UNGROUNDED banner until grounding trace flips is_grounded=1 atomically."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            env = _make_clean_env(root, session_id="grounding-tty")
            _run_lens_cli(["init"], env=env)

            legacy_csv = root / "legacy_open_loops.csv"
            with legacy_csv.open("w", encoding="utf-8", newline="") as fh:
                writer = csv.DictWriter(
                    fh,
                    fieldnames=["code", "事项名称", "状态", "关联会话数", "来源会话", "备注"],
                )
                writer.writeheader()
                writer.writerow(
                    {
                        "code": "m-a101",
                        "事项名称": "Verify QNX ringbuffer throughput",
                        "状态": "进行中",
                        "关联会话数": "6",
                        "来源会话": "conversation://legacy-001",
                        "备注": "Imported from annual spreadsheet",
                    }
                )
                writer.writerow(
                    {
                        "code": "m-a102",
                        "事项名称": "Legacy unattached grounding target",
                        "状态": "进行中",
                        "关联会话数": "2",
                        "来源会话": "",
                        "备注": "Check via buffered attach",
                    }
                )
                writer.writerow(
                    {
                        "code": "m-a103",
                        "事项名称": "Retired prototype branch",
                        "状态": "可归档",
                        "关联会话数": "3",
                        "来源会话": "",
                        "备注": "Already retired",
                    }
                )

            p_imp, _ = _run_lens_cli(["import-legacy", str(legacy_csv), "--json"], env=env)
            self.assertEqual(p_imp.returncode, 0, p_imp.stderr)
            imp_data = json.loads(p_imp.stdout)
            self.assertEqual(imp_data["imported_count"], 3)
            self.assertEqual(imp_data["resolved_count"], 1)
            self.assertEqual(imp_data["ungrounded_active_count"], 2)

            # Focusing m-a101 surfaces explicit UNGROUNDED banner; brief also surfaces UNGROUNDED banner
            p_focus1, _ = _run_lens_cli(["focus", "m-a101"], env=env)
            self.assertEqual(p_focus1.returncode, 0, p_focus1.stderr)
            self.assertIn("UNGROUNDED", p_focus1.stdout)

            p_brief1, _ = _run_lens_cli(["brief"], env=env)
            self.assertIn("UNGROUNDED", p_brief1.stdout)
            self.assertIn("m-a101", p_brief1.stdout)

            # Direct grounding trace flips is_grounded -> 1 atomically and clears UNGROUNDED banner
            p_grd1, _ = _run_lens_cli(
                [
                    "trace",
                    "Checked current branch and benchmarks from scratch",
                    "--kind",
                    "grounding",
                    "--actor",
                    "claude",
                    "--ref",
                    "conversation://live-sess-1",
                ],
                env=env,
            )
            self.assertEqual(p_grd1.returncode, 0, p_grd1.stderr)

            p_brief_after1, _ = _run_lens_cli(["brief"], env=env)
            self.assertNotIn("Matter m-a101 is unverified", p_brief_after1.stdout)

            store = SqliteLedgerStore(root / "xdg_data" / "agent-lens" / "ledger.db")
            prof1 = store.query_profile("m-a101")[0]
            self.assertEqual(prof1.is_grounded, 1)
            # baseline_sessions (6) + 1 distinct non-import/non-human/non-git session ref = 7
            self.assertEqual(prof1.total_sessions, 7)

            # Path B: attaching an unassigned grounding trace to m-a102 ALSO atomically flips is_grounded -> 1
            self.assertEqual(store.get_matter("m-a102").is_grounded, 0)  # type: ignore[union-attr]
            unassigned_g = store.append_trace(
                "Verified m-a102 directory state from zero",
                kind="grounding",
                matter_id=None,
            ).trace
            _run_lens_cli(["attach", unassigned_g.id[:10], "m-a102"], env=env)
            self.assertEqual(store.get_matter("m-a102").is_grounded, 1)  # type: ignore[union-attr]

            # Path C: Verify exact 8-column Google Sheet schema (领域,事项,状态,下一步,优先级,最后活跃,来源会话,关联会话数)
            sheet_csv = root / "sheet_tab1.csv"
            with sheet_csv.open("w", encoding="utf-8", newline="") as fh:
                w8 = csv.DictWriter(
                    fh,
                    fieldnames=["领域", "事项", "状态", "下一步", "优先级", "最后活跃", "来源会话", "关联会话数"],
                )
                w8.writeheader()
                w8.writerow({
                    "领域": "工具",
                    "事项": "Pinned sheet item",
                    "状态": "进行中",
                    "下一步": "Verify static importer folds next_step into current_brief",
                    "优先级": "Top 4",
                    "最后活跃": "2026-11-01",
                    "来源会话": "Session A; Session B",
                    "关联会话数": "4",
                })
                w8.writerow({
                    "领域": "学习",
                    "事项": "Waiting sheet item",
                    "状态": "等外部",
                    "下一步": "Wait for upstream release notes",
                    "优先级": "Top 4",
                    "最后活跃": "2026-12-01",
                    "来源会话": "Session C",
                    "关联会话数": "2",
                })
                w8.writerow({
                    "领域": "生活",
                    "事项": "Parked sheet item",
                    "状态": "搁置",
                    "下一步": "Resume after sprint",
                    "优先级": "冰冻",
                    "最后活跃": "2026-06-04",
                    "来源会话": "Session D",
                    "关联会话数": "1",
                })
            res8 = import_legacy_ledger(store, sheet_csv)
            self.assertEqual(res8["imported_count"], 3)
            self.assertEqual(res8["pinned_count"], 1)
            self.assertEqual(res8["waiting_count"], 1)
            p_pin = [p for p in store.query_profile(include_resolved=True) if p.seed_text == "Pinned sheet item"][0]
            self.assertEqual(p_pin.is_pinned, 1)
            self.assertEqual(p_pin.current_brief, "Verify static importer folds next_step into current_brief")
            self.assertGreater(p_pin.idle_days, 30.0)
            p_wait = [p for p in store.query_profile(include_resolved=True) if p.seed_text == "Waiting sheet item"][0]
            self.assertEqual(p_wait.is_pinned, 0)
            self.assertEqual(p_wait.wake_condition, "等外部条件")

            # Accidental summary-tab CSV export without title column fails explicitly instead of silent 0 import
            bad_tab_csv = root / "summary_tab.csv"
            bad_tab_csv.write_text("统计概览,数量\n进行中,10\n", encoding="utf-8")
            p_bad_tab, _ = _run_lens_cli(["import-legacy", str(bad_tab_csv)], env=env)
            self.assertNotEqual(p_bad_tab.returncode, 0)
            self.assertIn("ERR_IMPORT_HEADER_MISMATCH", p_bad_tab.stderr)

    def test_05_redaction_airgap_and_cloud_mailbox_sync(self) -> None:
        """Any matter/trace matching external config.toml paths or regexes is airgapped from cloud brief."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            env = _make_clean_env(root, session_id="airgap-tty")
            cfg_dir = root / "xdg_config" / "agent-lens"
            cfg_dir.mkdir(parents=True, exist_ok=True)

            private_ws = root / "restricted_automotive_ws"
            private_ws.mkdir(parents=True, exist_ok=True)
            private_file = private_ws / "chip_spec.txt"
            private_file.write_text("confidential spec\n", encoding="utf-8")

            public_ws = root / "public_oss_ws"
            public_ws.mkdir(parents=True, exist_ok=True)

            # Generate synthetic secret token dynamically at runtime (zero static secret literals in repo!)
            runtime_tag = secrets.token_hex(5).upper()
            synthetic_token = f"SYNTH_GUARD_{runtime_tag}"
            synthetic_hw_code = f"CHIP_{runtime_tag}"
            brief_out = root / "cloud_drive" / "MATTERS_BRIEF.md"
            inbox_file = root / "cloud_drive" / "CLOUD_INBOX.md"

            toml_body = (
                "[privacy]\n"
                f'sensitive_roots = ["{private_ws.as_posix()}"]\n'
                f"secret_patterns = ['SYNTH_GUARD_[0-9A-F]+', 'CHIP_[0-9A-F]+']\n"
                'slot_prefix = "WORK-AIRGAP"\n\n'
                "[cloud_sync]\n"
                f'matters_brief_path = "{brief_out.as_posix()}"\n'
                f'cloud_inbox_path = "{inbox_file.as_posix()}"\n'
            )
            cfg_file = cfg_dir / "config.toml"
            cfg_file.write_text(toml_body, encoding="utf-8")

            # Verify pure-Python TOML fallback and stdlib loader produce identical parsed structures
            self.assertEqual(loads_toml(toml_body, force_fallback=False), loads_toml(toml_body, force_fallback=True))
            policy = load_policy_overlay(cfg_file, environ=env)
            self.assertTrue(policy.loaded)

            _run_lens_cli(["init"], env=env, cwd=public_ws)

            # 1) Matter seeded inside sensitive workspace root -> persisted as local_only
            p_priv_ws, _ = _run_lens_cli(
                ["seed", "Tune board DMA ringbuffer", "--json"],
                env={**env, "LENS_SESSION_ID": "s-priv-1"},
                cwd=private_ws,
            )
            m_priv_ws = json.loads(p_priv_ws.stdout)["matter"]
            self.assertEqual(m_priv_ws["visibility"], "local_only")

            # 2) Matter seeded in public dir matching secret regex -> persisted as local_only
            p_priv_rx, _ = _run_lens_cli(
                ["seed", f"Investigate {synthetic_hw_code} boot latency", "--json"],
                env={**env, "LENS_SESSION_ID": "s-priv-2"},
                cwd=public_ws,
            )
            m_priv_rx = json.loads(p_priv_rx.stdout)["matter"]
            self.assertEqual(m_priv_rx["visibility"], "local_only")

            # 3) Normal public matter that later receives a sensitive trace -> both trace & parent escalate to local_only
            p_escalate, _ = _run_lens_cli(
                ["seed", "Initially normal diagnostic task", "--json"],
                env={**env, "LENS_SESSION_ID": "s-esc"},
                cwd=public_ws,
            )
            m_esc = json.loads(p_escalate.stdout)["matter"]
            self.assertEqual(m_esc["visibility"], "normal")

            p_sens_tr, _ = _run_lens_cli(
                [
                    "trace",
                    f"Captured token {synthetic_token} from trace dump",
                    "--kind",
                    "context",
                    "--ref",
                    str(private_file),
                    "--json",
                ],
                env={**env, "LENS_SESSION_ID": "s-esc"},
                cwd=public_ws,
            )
            esc_payload = json.loads(p_sens_tr.stdout)
            self.assertEqual(esc_payload["trace"]["visibility"], "local_only")
            self.assertEqual(esc_payload["matter"]["visibility"], "local_only")

            # 4) Genuinely public open-source matter stays normal and appears in cloud brief
            p_pub, _ = _run_lens_cli(
                ["seed", "Refactor open-source SQLite ULID helper", "--pin", "--json"],
                env={**env, "LENS_SESSION_ID": "s-pub"},
                cwd=public_ws,
            )
            m_pub = json.loads(p_pub.stdout)["matter"]
            self.assertEqual(m_pub["visibility"], "normal")
            _run_lens_cli(
                ["trace", "Avoided regex import on CLI startup path", "--kind", "dead_end"],
                env={**env, "LENS_SESSION_ID": "s-pub"},
                cwd=public_ws,
            )

            # Prepare CLOUD_INBOX with one public trace and one sensitive trace
            inbox_file.parent.mkdir(parents=True, exist_ok=True)
            inbox_content = (
                "# Append-only Cloud Inbox\n"
                f"[2026-12-21T03:00:00Z] [{m_pub['code']}] [progress] Documented XDG directory contract\n"
                f"[2026-12-21T03:05:00Z] [INBOX] [intent] Check {synthetic_token} rotation schedule\n"
            )
            inbox_file.write_text(inbox_content, encoding="utf-8")

            p_sync, _ = _run_lens_cli(["sync-cloud", "--json"], env=env, cwd=public_ws)
            self.assertEqual(p_sync.returncode, 0, p_sync.stderr)
            sync_payload = json.loads(p_sync.stdout)
            self.assertEqual(sync_payload["inbox"]["created_count"], 2)

            # Inbox was drained cleanly (only header comment remains); re-feeding identical lines is an idempotent no-op
            self.assertNotIn("Documented XDG", inbox_file.read_text(encoding="utf-8"))
            inbox_file.write_text(inbox_content, encoding="utf-8")
            store = SqliteLedgerStore(root / "xdg_data" / "agent-lens" / "ledger.db")
            redrain = drain_cloud_inbox(store, inbox_file, policy=policy)
            self.assertEqual(redrain["created_count"], 0)
            self.assertEqual(redrain["duplicate_count"], 2)

            # Verify Redaction Airgap on exported MATTERS_BRIEF
            exported_md = brief_out.read_text(encoding="utf-8")
            self.assertIn(m_pub["code"], exported_md)
            self.assertIn("Refactor open-source SQLite ULID helper", exported_md)
            self.assertIn("Documented XDG directory contract", exported_md)

            # Zero leakage of local_only summaries, seed_text, raw_ref pointers, workspace paths, or secret tokens!
            for forbidden in (
                synthetic_token,
                synthetic_hw_code,
                "Tune board DMA ringbuffer",
                "Initially normal diagnostic task",
                "Captured token",
                "chip_spec.txt",
                private_ws.as_posix(),
                "rotation schedule",
            ):
                self.assertNotIn(
                    forbidden,
                    exported_md,
                    f"Redaction airgap violated: {forbidden!r} leaked into MATTERS_BRIEF:\n{exported_md}",
                )

            # Confirm whitelist slot rows exist for the 3 local_only matters
            for priv_code in (m_priv_ws["code"], m_priv_rx["code"], m_esc["code"]):
                self.assertIn(f"[WORK-AIRGAP {priv_code}]", exported_md)

    def test_06_http_api_and_spa_route_integration(self) -> None:
        """Verify /api/matters GET/POST lifecycle, --mock-only zero-DB isolation, and /matters SPA route."""
        from lens_data.server import dispatch_request
        from lens_data.session_store import SessionStore

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_home = root / "home"
            fake_home.mkdir(parents=True, exist_ok=True)
            static_dir = root / "dist"
            static_dir.mkdir(parents=True, exist_ok=True)
            (static_dir / "index.html").write_text("<!doctype html><div id='root'></div>", encoding="utf-8")

            xdg_data = fake_home / ".local" / "share"
            xdg_cfg = fake_home / ".config"
            expected_db = xdg_data / "agent-lens" / "ledger.db"

            old_xdg_data = os.environ.get("XDG_DATA_HOME")
            old_xdg_cfg = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_DATA_HOME"] = str(xdg_data)
            os.environ["XDG_CONFIG_HOME"] = str(xdg_cfg)
            try:
                sess_store = SessionStore(
                    home_dir=fake_home,
                    code_root=root,
                    global_agents_dir=fake_home / ".agents",
                    gemini_dir=fake_home / ".gemini",
                )

                # 1) --mock-only mode returns in-memory matters and NEVER creates ledger.db
                st, _h, raw = dispatch_request("GET", "/api/matters?mockState=ready_race", sess_store, mock_only=True)
                self.assertEqual(st, 200)
                mock_list = json.loads(raw.decode("utf-8"))
                self.assertTrue(mock_list["ok"])
                self.assertEqual(mock_list["mockState"], "ready_race")
                self.assertGreaterEqual(len(mock_list["matters"]), 4)
                self.assertFalse(expected_db.exists())

                st_d, _h, raw_d = dispatch_request("GET", "/api/matters/m-8k2p?mockState=ready_race", sess_store, mock_only=True)
                self.assertEqual(st_d, 200)
                self.assertEqual(json.loads(raw_d.decode("utf-8"))["matter"]["code"], "m-8k2p")

                st_ro, _h, raw_ro = dispatch_request(
                    "POST",
                    "/api/matters/seed",
                    sess_store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=json.dumps({"seedText": "Blocked in mock"}).encode("utf-8"),
                    mock_only=True,
                )
                self.assertEqual(st_ro, 403)
                self.assertEqual(json.loads(raw_ro.decode("utf-8"))["error"], "mock_only_read_only")
                self.assertFalse(expected_db.exists())

                # 2) Live mode rejects ?mockState=... and keeps uninitialized GET read-only (zero DB creation)
                st_md, _h, _ = dispatch_request("GET", "/api/matters?mockState=ready_race", sess_store, mock_only=False)
                self.assertEqual(st_md, 403)

                st_empty, _h, raw_empty = dispatch_request("GET", "/api/matters", sess_store, mock_only=False)
                self.assertEqual(st_empty, 200)
                empty_payload = json.loads(raw_empty.decode("utf-8"))
                self.assertFalse(empty_payload["dbInitialized"])
                self.assertFalse(expected_db.exists())

                # 2b) POST /api/matters/import with dryRun=true works in --mock-only and pre-init live mode with ZERO DB creation
                headless_tsv = (
                    "工具\tPaste-imported top item\t进行中\tVerify TSV paste confirmation card\tTop 4\t2026-12-10\tSession T1\t3\n"
                    "学习\tPaste-imported waiting item\t等外部\tWait for benchmark run\t排队\t2026-12-12\tSession T2\t1\n"
                    "生活\tPaste-imported archived item\t可归档\tDone earlier\t冰冻\t2026-09-01\tSession T3\t1\n"
                )
                st_dry_mock, _h, raw_dry_mock = dispatch_request(
                    "POST",
                    "/api/matters/import",
                    sess_store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=json.dumps({"content": headless_tsv, "sourceName": "clipboard.tsv", "dryRun": True}).encode("utf-8"),
                    mock_only=True,
                )
                self.assertEqual(st_dry_mock, 200)
                dry_mock_obj = json.loads(raw_dry_mock.decode("utf-8"))
                self.assertTrue(dry_mock_obj["dryRun"])
                self.assertEqual(dry_mock_obj["importResult"]["importedCount"], 3)
                self.assertEqual(dry_mock_obj["importResult"]["pinnedCount"], 1)
                self.assertEqual(dry_mock_obj["importResult"]["waitingCount"], 1)
                self.assertEqual(dry_mock_obj["importResult"]["resolvedCount"], 1)
                self.assertFalse(expected_db.exists())

                st_dry_live, _h, _ = dispatch_request(
                    "POST",
                    "/api/matters/import",
                    sess_store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=json.dumps({"content": headless_tsv, "dryRun": True}).encode("utf-8"),
                    mock_only=False,
                )
                self.assertEqual(st_dry_live, 200)
                self.assertFalse(expected_db.exists())

                # 3) First POST /api/matters/seed auto-initializes DB and creates pinned matter
                st_seed, _h, raw_seed = dispatch_request(
                    "POST",
                    "/api/matters/seed",
                    sess_store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=json.dumps({"seedText": "Interactive UI open loop", "isPinned": True}).encode("utf-8"),
                )
                self.assertEqual(st_seed, 201)
                seed_res = json.loads(raw_seed.decode("utf-8"))
                code = seed_res["matter"]["code"]
                self.assertTrue(expected_db.is_file())
                self.assertTrue(seed_res["snapshot"]["dbInitialized"])
                self.assertEqual(seed_res["snapshot"]["summary"]["pinnedCount"], 1)
                self.assertEqual(seed_res["matter"]["displayTitle"], "Interactive UI open loop")

                # 4) Append dead_end trace, fold brief, set wait, and resolve via HTTP API
                st_tr, _h, raw_tr = dispatch_request(
                    "POST",
                    f"/api/matters/{code}/trace",
                    sess_store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=json.dumps({"kind": "dead_end", "summary": "Polling timer wasted idle CPU"}).encode("utf-8"),
                )
                self.assertEqual(st_tr, 201)
                tr_res = json.loads(raw_tr.decode("utf-8"))
                self.assertEqual(tr_res["detail"]["matter"]["deadEndsHit"], 1)
                self.assertEqual(tr_res["detail"]["unfoldedCount"], 1)

                st_fold, _h, raw_fold = dispatch_request(
                    "POST",
                    f"/api/matters/{code}/fold",
                    sess_store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=json.dumps({"brief": "Switched to event-driven SQLite triggers"}).encode("utf-8"),
                )
                self.assertEqual(st_fold, 200)
                fold_res = json.loads(raw_fold.decode("utf-8"))
                self.assertEqual(fold_res["detail"]["unfoldedCount"], 0)
                self.assertEqual(fold_res["detail"]["matter"]["displayTitle"], "Interactive UI open loop")
                self.assertEqual(fold_res["detail"]["matter"]["currentBrief"], "Switched to event-driven SQLite triggers")

                st_res, _h, raw_res = dispatch_request(
                    "POST",
                    f"/api/matters/{code}/resolve",
                    sess_store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=json.dumps({"outcome": "achieved", "note": "Shipped /matters page"}).encode("utf-8"),
                )
                self.assertEqual(st_res, 200)
                res_obj = json.loads(raw_res.decode("utf-8"))
                self.assertEqual(res_obj["detail"]["matter"]["statusGate"], "resolved")
                self.assertEqual(res_obj["detail"]["matter"]["outcome"], "achieved")

                # 4b) POST /api/matters/import dryRun=false commits rows and skips duplicates on re-import
                st_imp_commit, _h, raw_imp_commit = dispatch_request(
                    "POST",
                    "/api/matters/import",
                    sess_store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=json.dumps({"content": headless_tsv, "sourceName": "clipboard.tsv", "dryRun": False}).encode("utf-8"),
                )
                self.assertEqual(st_imp_commit, 200)
                imp_commit_obj = json.loads(raw_imp_commit.decode("utf-8"))
                self.assertEqual(imp_commit_obj["importResult"]["importedCount"], 3)
                self.assertEqual(imp_commit_obj["snapshot"]["summary"]["pinnedCount"], 1)
                self.assertEqual(imp_commit_obj["snapshot"]["summary"]["waitingCount"], 1)

                st_imp_dup, _h, raw_imp_dup = dispatch_request(
                    "POST",
                    "/api/matters/import",
                    sess_store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=json.dumps({"content": headless_tsv, "dryRun": False}).encode("utf-8"),
                )
                self.assertEqual(st_imp_dup, 200)
                imp_dup_obj = json.loads(raw_imp_dup.decode("utf-8"))
                self.assertEqual(imp_dup_obj["importResult"]["importedCount"], 0)
                self.assertEqual(imp_dup_obj["importResult"]["skippedCount"], 3)

                # 5) Direct SPA route GET /matters serves index.html
                st_spa, hdr_spa, raw_spa = dispatch_request("GET", "/matters", sess_store, static_dir=static_dir)
                self.assertEqual(st_spa, 200)
                self.assertIn("text/html", hdr_spa["Content-Type"])
                self.assertIn(b"root", raw_spa)
            finally:
                if old_xdg_data is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_xdg_data
                if old_xdg_cfg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg_cfg

    def test_07_decision_ordering_structured_card_lock_occurred_at_and_turn_buffer(self) -> None:
        """Verify Needs-Me decision ordering, 3-row status card + human lock, occurred_at backfill, v1->v2 migration, and turn-level buffering."""
        from lens_data.server import dispatch_request
        from lens_data.session_store import SessionStore

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_home = root / "home"
            fake_home.mkdir(parents=True, exist_ok=True)
            xdg_data = fake_home / ".local" / "share"
            xdg_cfg = fake_home / ".config"
            db_path = xdg_data / "agent-lens" / "ledger.db"

            # 1) Simulate a legacy Schema v1 database and verify lossless v1 -> v2 auto-migration + resume_point backfill
            db_path.parent.mkdir(parents=True, exist_ok=True)
            v1_con = sqlite3.connect(str(db_path), isolation_level=None)
            try:
                v1_con.execute("PRAGMA journal_mode = WAL;")
                v1_con.executescript(
                    """
                    CREATE TABLE matters (
                      id                TEXT PRIMARY KEY,
                      code              TEXT NOT NULL UNIQUE,
                      seed_text         TEXT NOT NULL,
                      current_brief     TEXT,
                      folded_trace_id   TEXT,
                      status_gate       TEXT NOT NULL DEFAULT 'active',
                      outcome           TEXT,
                      is_pinned         INTEGER NOT NULL DEFAULT 0,
                      is_grounded       INTEGER NOT NULL DEFAULT 0,
                      visibility        TEXT NOT NULL DEFAULT 'normal',
                      wake_condition    TEXT,
                      scope_hint        TEXT,
                      baseline_sessions INTEGER NOT NULL DEFAULT 0,
                      created_at        INTEGER NOT NULL,
                      updated_at        INTEGER NOT NULL
                    ) STRICT;
                    CREATE TABLE traces (
                      id                TEXT PRIMARY KEY,
                      idempotency_key   TEXT UNIQUE,
                      matter_id         TEXT REFERENCES matters(id),
                      actor_source      TEXT NOT NULL,
                      kind              TEXT NOT NULL,
                      summary           TEXT NOT NULL,
                      raw_ref           TEXT,
                      scope_hint        TEXT,
                      visibility        TEXT NOT NULL DEFAULT 'normal',
                      created_at        INTEGER NOT NULL
                    ) STRICT;
                    CREATE TABLE session_bindings (
                      binding_key       TEXT PRIMARY KEY,
                      matter_id         TEXT NOT NULL REFERENCES matters(id),
                      bound_at          INTEGER NOT NULL,
                      expires_at        INTEGER NOT NULL
                    ) STRICT;
                    PRAGMA user_version = 0;
                    """
                )
                now_ts = int(time.time())
                mid_v1 = generate_ulid((now_ts - 86400 * 10) * 1000)
                tid_v1 = generate_ulid((now_ts - 86400 * 10) * 1000 + 1)
                v1_con.execute(
                    "INSERT INTO matters VALUES (?, 'm-c001', 'Legacy v1 item', 'Check retry key', NULL, "
                    "'active', NULL, 0, 0, 'normal', NULL, NULL, 3, ?, ?)",
                    (mid_v1, now_ts - 86400 * 10, now_ts - 86400 * 10),
                )
                v1_con.execute(
                    "INSERT INTO traces VALUES (?, 'imp-v1', ?, 'import', 'context', "
                    "'领域=工具 | 来源会话=session://sess-legacy-42#turn=3', 'session://sess-legacy-42#turn=3', NULL, 'normal', ?)",
                    (tid_v1, mid_v1, now_ts - 86400 * 10),
                )
            finally:
                v1_con.close()

            store = SqliteLedgerStore(db_path)
            migrated_prof = store.query_profile("m-c001")[0]
            self.assertEqual(migrated_prof.resume_point, "session://sess-legacy-42#turn=3")
            self.assertEqual(migrated_prof.brief_locked, 0)

            # 2) Decision-first ordering: Needs-Me (due wake_condition & open blocker) beats 20-message agent progress churn!
            churn_m = store.seed_matter("Noisy 20-trace agent matter", is_pinned=False, now_ts=now_ts - 3600)
            for idx in range(20):
                store.append_trace(
                    f"Agent routine progress #{idx + 1}",
                    kind="progress",
                    actor_source="codex",
                    matter_id=churn_m.id,
                    now_ts=now_ts - 100 + idx,
                )

            pinned_m = store.seed_matter("Pinned calm matter", is_pinned=True, now_ts=now_ts - 7200)

            blocked_m = store.seed_matter("Blocked delivery decision", is_pinned=False, now_ts=now_ts - 86400 * 2)
            store.append_trace(
                "Need human sign-off on idempotency key reuse for timeout retries",
                kind="blocker",
                actor_source="claude",
                matter_id=blocked_m.id,
                now_ts=now_ts - 86400,
            )

            due_wait_m = store.seed_matter(
                "Follow up external vendor release",
                is_pinned=False,
                wake_condition="2025-01-15",
                now_ts=now_ts - 86400 * 5,
            )
            future_wait_m = store.seed_matter(
                "Future scheduled check",
                is_pinned=False,
                wake_condition="2099-12-31",
                now_ts=now_ts - 60,
            )

            ordered = store.query_profile(now_ts=now_ts)
            ordered_codes = [p.code for p in ordered]
            # Tier 0: blocked_m and due_wait_m BOTH appear ahead of pinned_m and churn_m (despite churn_m being newest!)
            self.assertLess(ordered_codes.index(blocked_m.code), ordered_codes.index(pinned_m.code))
            self.assertLess(ordered_codes.index(due_wait_m.code), ordered_codes.index(pinned_m.code))
            self.assertLess(ordered_codes.index(pinned_m.code), ordered_codes.index(churn_m.code))
            self.assertLess(ordered_codes.index(churn_m.code), ordered_codes.index(future_wait_m.code))

            # Appending a fresh progress trace AFTER the blocker clears has_open_blocker automatically
            store.append_trace(
                "Confirmed timeout retry reuses request key in PR #42",
                kind="progress",
                actor_source="human",
                matter_id=blocked_m.id,
                now_ts=now_ts + 5,
            )
            self.assertEqual(store.query_profile(blocked_m.code, now_ts=now_ts + 10)[0].has_open_blocker, 0)

            # 3) Late-arriving historical trace (occurred_at 20 days ago) sorts chronologically and does NOT reset idle_days to 0
            old_m = store.seed_matter("Historical idle check", now_ts=now_ts - 86400 * 15)
            store.append_trace(
                "Initial milestone",
                kind="progress",
                matter_id=old_m.id,
                now_ts=now_ts - 86400 * 15,
                occurred_at=now_ts - 86400 * 15,
            )
            store.append_trace(
                "Backfilled earlier discovery from older log",
                kind="dead_end",
                matter_id=old_m.id,
                now_ts=now_ts,
                occurred_at=now_ts - 86400 * 20,
            )
            old_prof = store.query_profile(old_m.code, now_ts=now_ts)[0]
            self.assertGreater(old_prof.idle_days, 14.0)
            old_traces = store.list_traces(matter_id=old_m.id)
            self.assertEqual(old_traces[0].kind, "dead_end")
            self.assertEqual(old_traces[1].kind, "progress")

            # 4) HTTP API: 3-row status card (brief / doneWhen / resumePoint) + human briefLocked protection + /api/matters/buffer
            old_xdg_data = os.environ.get("XDG_DATA_HOME")
            old_xdg_cfg = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_DATA_HOME"] = str(xdg_data)
            os.environ["XDG_CONFIG_HOME"] = str(xdg_cfg)
            try:
                sess_store = SessionStore(
                    home_dir=fake_home,
                    code_root=root,
                    global_agents_dir=fake_home / ".agents",
                    gemini_dir=fake_home / ".gemini",
                )

                st_card, _h, raw_card = dispatch_request(
                    "POST",
                    f"/api/matters/{pinned_m.code}/fold",
                    sess_store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=json.dumps({
                        "brief": "Human-authored next step",
                        "doneWhen": "Parallel retry tests pass and PR #42 merges",
                        "resumePoint": "session://sess-dlv-ready-001#turn=2",
                    }).encode("utf-8"),
                )
                self.assertEqual(st_card, 200)
                card_res = json.loads(raw_card.decode("utf-8"))["detail"]["matter"]
                self.assertEqual(card_res["currentBrief"], "Human-authored next step")
                self.assertEqual(card_res["doneWhen"], "Parallel retry tests pass and PR #42 merges")
                self.assertEqual(card_res["resumePoint"], "session://sess-dlv-ready-001#turn=2")
                self.assertTrue(card_res["briefLocked"])

                # Subsequent auto-fold MUST NOT overwrite human-locked brief unless force=True
                store.append_trace("New agent step", kind="progress", actor_source="codex", matter_id=pinned_m.id)
                st_auto, _h, raw_auto = dispatch_request(
                    "POST",
                    f"/api/matters/{pinned_m.code}/fold",
                    sess_store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=json.dumps({"auto": True}).encode("utf-8"),
                )
                self.assertEqual(st_auto, 200)
                auto_res = json.loads(raw_auto.decode("utf-8"))
                self.assertTrue(auto_res["skippedLocked"])
                self.assertEqual(auto_res["detail"]["matter"]["currentBrief"], "Human-authored next step")

                # CLI --auto also respects brief_locked, while --auto --force overrides when explicitly requested
                env_cli = {
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "HOME": str(fake_home),
                    "XDG_DATA_HOME": str(xdg_data),
                    "XDG_CONFIG_HOME": str(xdg_cfg),
                }
                p_cli_lock, _ = _run_lens_cli(["fold", pinned_m.code, "--auto", "--json"], env=env_cli)
                self.assertEqual(p_cli_lock.returncode, 0, p_cli_lock.stderr)
                self.assertTrue(json.loads(p_cli_lock.stdout)["skipped_locked"])

                p_cli_force, _ = _run_lens_cli(["fold", pinned_m.code, "--auto", "--force", "--json"], env=env_cli)
                self.assertEqual(p_cli_force.returncode, 0, p_cli_force.stderr)
                self.assertTrue(json.loads(p_cli_force.stdout)["updated"])

                # Turn-level snippet buffering from /sessions into Inbox (POST /api/matters/buffer) + setResumePoint on attach/trace
                st_buf, _h, raw_buf = dispatch_request(
                    "POST",
                    "/api/matters/buffer",
                    sess_store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=json.dumps({
                        "kind": "dead_end",
                        "summary": "Timeout retry delay alone still double-submitted under burst load",
                        "rawRef": "session://sess-dlv-ready-001#turn=1",
                    }).encode("utf-8"),
                )
                self.assertEqual(st_buf, 201)
                buf_obj = json.loads(raw_buf.decode("utf-8"))
                self.assertIsNone(buf_obj["trace"]["matterId"])
                self.assertEqual(buf_obj["trace"]["rawRef"], "session://sess-dlv-ready-001#turn=1")
                self.assertGreaterEqual(buf_obj["snapshot"]["summary"]["unassignedTraceCount"], 1)

                st_turn_tr, _h, raw_turn_tr = dispatch_request(
                    "POST",
                    f"/api/matters/{churn_m.code}/trace",
                    sess_store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=json.dumps({
                        "kind": "progress",
                        "summary": "Linked directly from session turn #4",
                        "rawRef": "session://sess-dlv-ready-001#turn=4",
                        "setResumePoint": True,
                    }).encode("utf-8"),
                )
                self.assertEqual(st_turn_tr, 201)
                self.assertEqual(
                    json.loads(raw_turn_tr.decode("utf-8"))["detail"]["matter"]["resumePoint"],
                    "session://sess-dlv-ready-001#turn=4",
                )
            finally:
                if old_xdg_data is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_xdg_data
                if old_xdg_cfg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg_cfg

    def test_v3_categories_sources_external_sessions_and_discovery_claim(self) -> None:
        from lens_data.server import dispatch_request
        from lens_data.session_store import SessionStore

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_home = root / "home"
            repo_dir = fake_home / "code" / "demo-log"
            repo_dir.mkdir(parents=True)
            subprocess.run(["git", "init", "-b", "develop"], cwd=str(repo_dir), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "dev@example.com"], cwd=str(repo_dir), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.name", "Dev"], cwd=str(repo_dir), check=True, capture_output=True)
            doc_file = repo_dir / "design-handoff.md"
            doc_file.write_text("# Demo Log Handoff\nDual-track logging design.\n", encoding="utf-8")
            subprocess.run(["git", "add", "design-handoff.md"], cwd=str(repo_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "init develop"], cwd=str(repo_dir), check=True, capture_output=True)
            subprocess.run(["git", "checkout", "-b", "feat/demo-log-dual"], cwd=str(repo_dir), check=True, capture_output=True)
            (repo_dir / "collector.cpp").write_text("int main() { return 0; }\n", encoding="utf-8")
            subprocess.run(["git", "add", "collector.cpp"], cwd=str(repo_dir), check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "feat: add dual collector"], cwd=str(repo_dir), check=True, capture_output=True)

            # Seed fake Codex state_5.sqlite + rollout jsonl
            codex_dir = fake_home / ".codex"
            rollout_dir = codex_dir / "sessions" / "2026" / "12" / "20"
            rollout_dir.mkdir(parents=True)
            codex_tid = "019a0000-1111-7222-8333-444455556666"
            rollout_path = rollout_dir / f"rollout-2026-12-20T10-00-00-{codex_tid}.jsonl"
            rollout_lines = [
                {"timestamp": "2026-12-20T10:00:00Z", "type": "session_meta", "payload": {"id": codex_tid, "cwd": str(repo_dir), "model_provider": "openai"}},
                {"timestamp": "2026-12-20T10:00:05Z", "type": "event_msg", "payload": {"type": "user_message", "message": "Investigate demo-log ENOSPC backoff behavior"}},
                {"timestamp": "2026-12-20T10:00:12Z", "type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "call_id": "call_1", "arguments": json.dumps({"cmd": "git status"})}},
                {"timestamp": "2026-12-20T10:00:13Z", "type": "response_item", "payload": {"type": "function_call_output", "call_id": "call_1", "output": "Process exited with code 0\nOutput:\nOn branch feat/demo-log-dual"}},
                {"timestamp": "2026-12-20T10:00:20Z", "type": "event_msg", "payload": {"type": "agent_message", "message": "Verified ENOSPC backoff behavior on feat/demo-log-dual."}},
            ]
            rollout_path.write_text("\n".join(json.dumps(x) for x in rollout_lines) + "\n", encoding="utf-8")

            c_conn = sqlite3.connect(str(codex_dir / "state_5.sqlite"))
            c_conn.execute(
                """
                CREATE TABLE threads (
                    id TEXT PRIMARY KEY,
                    rollout_path TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    model_provider TEXT NOT NULL,
                    cwd TEXT NOT NULL,
                    title TEXT NOT NULL,
                    sandbox_policy TEXT NOT NULL,
                    approval_mode TEXT NOT NULL,
                    tokens_used INTEGER NOT NULL DEFAULT 0,
                    first_user_message TEXT NOT NULL DEFAULT ''
                )
                """
            )
            c_conn.execute(
                "INSERT INTO threads VALUES (?, ?, ?, ?, 'cli', 'openai', ?, ?, 'workspace-write', 'on-request', 4200, ?)",
                (
                    codex_tid,
                    str(rollout_path),
                    1766224800,
                    1766224820,
                    str(repo_dir),
                    "Investigate demo-log ENOSPC backoff",
                    "Investigate demo-log ENOSPC backoff behavior",
                ),
            )
            c_conn.commit()
            c_conn.close()

            # Seed fake Claude Code session jsonl
            claude_proj = fake_home / ".claude" / "projects" / "-fake-demo-log"
            claude_proj.mkdir(parents=True)
            claude_sid = "51fb0d86-1111-4222-8333-444455556666"
            claude_jsonl = claude_proj / f"{claude_sid}.jsonl"
            claude_lines = [
                {
                    "type": "user",
                    "uuid": "u1",
                    "timestamp": "2026-12-20T11:00:00Z",
                    "cwd": str(repo_dir),
                    "gitBranch": "feat/demo-log-dual",
                    "sessionId": claude_sid,
                    "message": {"role": "user", "content": "Review demo-log dual-track architecture doc"},
                },
                {
                    "type": "assistant",
                    "uuid": "a1",
                    "timestamp": "2026-12-20T11:00:15Z",
                    "cwd": str(repo_dir),
                    "sessionId": claude_sid,
                    "message": {
                        "model": "claude-opus-4-6",
                        "role": "assistant",
                        "usage": {"input_tokens": 1200, "cache_read_input_tokens": 800, "output_tokens": 350},
                        "content": [
                            {"type": "tool_use", "id": "tu_1", "name": "Read", "input": {"file_path": str(doc_file)}},
                            {"type": "text", "text": "Reviewed dual-track partition isolation in design-handoff.md."},
                        ],
                    },
                },
            ]
            claude_jsonl.write_text("\n".join(json.dumps(x) for x in claude_lines) + "\n", encoding="utf-8")

            xdg_data = fake_home / ".local" / "share"
            xdg_cfg = fake_home / ".config"
            db_path = xdg_data / "agent-lens" / "ledger.db"

            old_xdg_data = os.environ.get("XDG_DATA_HOME")
            old_xdg_cfg = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_DATA_HOME"] = str(xdg_data)
            os.environ["XDG_CONFIG_HOME"] = str(xdg_cfg)
            try:
                sess_store = SessionStore(
                    home_dir=fake_home,
                    code_root=fake_home / "code",
                    global_agents_dir=fake_home / ".agents",
                    gemini_dir=fake_home / ".gemini",
                )

                # 1. Verify SessionStore indexes both Codex & Claude sessions and serves full session detail
                snap = sess_store.get_snapshot(limit=50)
                sids = {s["id"] for s in snap["sessions"]}
                self.assertIn(f"codex:{codex_tid}", sids)
                self.assertIn(f"claude:{claude_sid}", sids)

                det_codex = sess_store.get_session_detail(f"codex:{codex_tid}")
                self.assertIsNotNone(det_codex)
                assert det_codex is not None
                self.assertEqual(det_codex["sourceApp"], "codex")
                self.assertGreaterEqual(len(det_codex["turns"]), 1)

                det_claude = sess_store.get_session_detail(f"claude:{claude_sid}")
                self.assertIsNotNone(det_claude)
                assert det_claude is not None
                self.assertEqual(det_claude["sourceApp"], "claude")
                self.assertEqual(det_claude["primaryModel"], "claude-opus-4-6")

                # 2. Seed a v3 matter with category + projectGroup, discover local candidates, and claim them
                store = SqliteLedgerStore(str(db_path))
                store.init_schema()
                seeded = store.seed_matter(
                    "Demo-log dual-track board bring-up",
                    is_pinned=True,
                    scope_hint=str(repo_dir),
                    category="Work",
                    project_group="DemoLog",
                )

                st_disc, _h, raw_disc = dispatch_request(
                    "GET",
                    "/api/matters/discover?q=demo-log",
                    sess_store,
                    host="127.0.0.1:4318",
                )
                self.assertEqual(st_disc, 200)
                disc_obj = json.loads(raw_disc.decode("utf-8"))
                self.assertTrue(any(b["branch"] == "feat/demo-log-dual" for b in disc_obj["branches"]))
                self.assertTrue(any(d["label"] == "design-handoff.md" for d in disc_obj["docs"]))
                disc_sids = {s["sessionId"] for s in disc_obj["sessions"]}
                self.assertIn(f"codex:{codex_tid}", disc_sids)
                self.assertIn(f"claude:{claude_sid}", disc_sids)

                st_claim, _h, raw_claim = dispatch_request(
                    "POST",
                    f"/api/matters/{seeded.code}/claim",
                    sess_store,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=json.dumps({
                        "sources": disc_obj["branches"][:1] + disc_obj["docs"][:1],
                        "sessions": [
                            {"sessionId": f"codex:{codex_tid}", "agent": "Codex", "title": "Investigate demo-log ENOSPC backoff"},
                            {"sessionId": f"claude:{claude_sid}", "agent": "Claude", "title": "Review demo-log dual-track architecture doc"},
                        ],
                    }).encode("utf-8"),
                )
                self.assertEqual(st_claim, 200)
                claim_res = json.loads(raw_claim.decode("utf-8"))
                self.assertEqual(claim_res["claimedSessionCount"], 2)
                det_matter = claim_res["detail"]["matter"]
                self.assertEqual(det_matter["category"], "Work")
                self.assertEqual(det_matter["projectGroup"], "DemoLog")
                self.assertEqual(det_matter["linkedSessionCount"], 2)
                self.assertGreaterEqual(det_matter["totalSessions"], 2)
                self.assertEqual(len(det_matter["linkedSessions"]), 2)
                self.assertTrue(all(ls["resolvable"] for ls in det_matter["linkedSessions"]))
                branch_src = next(s for s in det_matter["sources"] if s["kind"] == "branch")
                self.assertEqual(branch_src["liveStatus"], "unmerged")
                self.assertEqual(branch_src["aheadCount"], 1)
                doc_src = next(s for s in det_matter["sources"] if s["kind"] == "doc")
                self.assertTrue(doc_src["previewable"])
            finally:
                if old_xdg_data is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_xdg_data
                if old_xdg_cfg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg_cfg

    def test_batched_list_matters_equivalence_and_connection_budget(self) -> None:
        """list_matters_api_payload preserves byte-for-byte payload equivalence using 1 SQLite connection and 4 SELECT queries."""
        from unittest.mock import patch

        from lens_data.matter_ledger import http_api

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            fake_home = root / "home"
            xdg_data = fake_home / ".local" / "share"
            xdg_cfg = fake_home / ".config"
            db_path = xdg_data / "agent-lens" / "ledger.db"

            old_xdg_data = os.environ.get("XDG_DATA_HOME")
            old_xdg_cfg = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_DATA_HOME"] = str(xdg_data)
            os.environ["XDG_CONFIG_HOME"] = str(xdg_cfg)
            try:
                # Default keep_open=False on _open_store_and_policy so external callers don't leak connections
                default_store, _, _ = http_api._open_store_and_policy(fake_home)
                self.assertFalse(default_store._keep_open)

                store = SqliteLedgerStore(db_path, keep_open=True)
                store.init_schema()
                base_ts = 1766100000

                # Active pinned matter with reviewed bilingual copy, dead-ends, sources, and out-of-order occurred_at
                m_active = store.seed_matter(
                    "Ship shared SQLite read path",
                    is_pinned=True,
                    category="Infra",
                    project_group="Ledger",
                    done_when="Single connection per ledger request",
                    resume_point="session://sess-active-1#turn=2",
                    sources_json=json.dumps([{"kind": "doc", "label": "perf-spec.md", "path": "/tmp/perf-spec.md"}]),
                    now_ts=base_ts,
                )
                store.append_trace(
                    "Tried per-matter connection pool",
                    kind="dead_end",
                    matter_id=m_active.id,
                    now_ts=base_ts + 30,
                    occurred_at=base_ts + 10,
                )
                store.append_trace(
                    "Tried unindexed sort",
                    kind="dead_end",
                    matter_id=m_active.id,
                    now_ts=base_ts + 40,
                    occurred_at=base_ts + 20,
                )
                store.append_trace(
                    "Confirmed composite index eliminates temp B-tree",
                    kind="progress",
                    actor_source="codex",
                    raw_ref="session://sess-active-1#turn=5",
                    matter_id=m_active.id,
                    now_ts=base_ts + 50,
                )
                store.set_copy(
                    m_active.code,
                    "title",
                    "Ship shared SQLite read path",
                    en="Ship shared SQLite read path",
                    zh="上线共享 SQLite 读取路径",
                )
                store.set_copy(
                    m_active.code,
                    "trace",
                    "Confirmed composite index eliminates temp B-tree",
                    en="Confirmed composite index eliminates temp B-tree",
                    zh="已确认复合索引消除临时排序",
                )
                store.set_copy(
                    m_active.code,
                    "source",
                    "perf-spec.md",
                    en="Performance spec",
                    zh="性能规格说明",
                )

                # Active waiting matter
                m_waiting = store.seed_matter(
                    "Wait for upstream SQLite benchmark signoff",
                    wake_condition="2026-12-30",
                    category="Infra",
                    now_ts=base_ts + 60,
                )
                store.append_trace(
                    "Sent benchmark numbers to maintainer",
                    kind="context",
                    matter_id=m_waiting.id,
                    now_ts=base_ts + 70,
                )

                # Active blocked matter (ungrounded)
                m_blocked = store.seed_matter(
                    "Resolve WAL lock contention on CI",
                    is_grounded=False,
                    category="Reliability",
                    now_ts=base_ts + 80,
                )
                store.append_trace(
                    "Blocked on reproduction trace from CI runner",
                    kind="blocker",
                    actor_source="claude",
                    matter_id=m_blocked.id,
                    now_ts=base_ts + 90,
                )

                # Proposed matter
                store.seed_matter(
                    "Explore read-only replica cache",
                    actor_source="claude",
                    category="Ideas",
                    now_ts=base_ts + 100,
                )

                # Resolved matter
                m_resolved = store.seed_matter(
                    "Clean up legacy JSONL reader",
                    status_gate="resolved",
                    outcome="achieved",
                    category="Infra",
                    now_ts=base_ts + 110,
                )
                store.append_trace(
                    "Removed legacy JSONL reader after migration",
                    kind="progress",
                    matter_id=m_resolved.id,
                    now_ts=base_ts + 120,
                )

                # Extra matters to ensure N+1 would clearly exceed 1 connection
                for idx in range(20):
                    extra = store.seed_matter(
                        f"Additional tracked matter #{idx:02d}",
                        category="Batch",
                        now_ts=base_ts + 200 + idx,
                    )
                    store.append_trace(
                        f"Progress note for matter #{idx:02d}",
                        kind="progress",
                        matter_id=extra.id,
                        now_ts=base_ts + 300 + idx,
                    )

                # Unassigned traces
                for u_idx in range(3):
                    store.append_trace(
                        f"Buffered unassigned note #{u_idx}",
                        kind="context",
                        matter_id=None,
                        now_ts=base_ts + 400 + u_idx,
                    )
                store.close()

                # Compute reference baseline payload using per-matter store.list_traces/read_copy/count_unassigned_traces
                fixed_now = base_ts + 1000
                ref_store = SqliteLedgerStore(db_path, auto_init=False)
                ref_profiles = ref_store.query_profile(
                    include_resolved=True,
                    include_sunk_proposed=True,
                    now_ts=fixed_now,
                )
                ref_items = []
                ref_cats = []
                ref_counts = dict(needs=0, pinned=0, active=0, ungrounded=0, waiting=0, proposed=0, resolved=0)
                for prof in ref_profiles:
                    if prof.category and prof.category not in ref_cats:
                        ref_cats.append(prof.category)
                    if prof.status_gate == "active":
                        if prof.is_pinned:
                            ref_counts["pinned"] += 1
                        if prof.wake_condition:
                            ref_counts["waiting"] += 1
                        else:
                            ref_counts["active"] += 1
                        if not prof.is_grounded:
                            ref_counts["ungrounded"] += 1
                    elif prof.status_gate == "proposed":
                        ref_counts["proposed"] += 1
                    elif prof.status_gate == "resolved":
                        ref_counts["resolved"] += 1
                    m_tr = ref_store.list_traces(matter_id=prof.id, limit=None)
                    cp = ref_store.read_copy(prof.id)
                    camel_tr = [http_api._trace_to_camel(tr, cp) for tr in m_tr]
                    de = [tr for tr in camel_tr if tr["kind"] == "dead_end"][-2:] if (prof.status_gate != "resolved" and prof.dead_ends_hit > 0) else []
                    blk_sum = None
                    blk_ts = None
                    if prof.status_gate == "active" and prof.has_open_blocker:
                        blks = [tr for tr in m_tr if tr.kind == "blocker"]
                        if blks:
                            blk_sum = blks[-1].summary
                            blk_ts = blks[-1].occurred_at if blks[-1].occurred_at is not None else blks[-1].created_at
                    ci = http_api._profile_to_camel(
                        prof,
                        now_ts=fixed_now,
                        recent_dead_ends=de,
                        latest_blocker_summary=blk_sum,
                        latest_blocker_ts=blk_ts,
                        camel_traces=camel_tr,
                        sources=http_api.parse_sources_json(prof.sources_json),
                        linked_session_count=len(http_api.extract_session_refs_from_matter(m_tr, prof.resume_point)),
                        copies=cp,
                    )
                    if ci["needsMeReason"] is not None:
                        ref_counts["needs"] += 1
                    ref_items.append(ci)
                ref_unassigned = ref_store.list_traces(unassigned_only=True, limit=None)
                expected_payload = {
                    "ok": True,
                    "mockState": None,
                    "dbInitialized": True,
                    "categories": ref_cats,
                    "summary": {
                        "needsMeCount": ref_counts["needs"],
                        "pinnedCount": ref_counts["pinned"],
                        "maxPinned": http_api.MAX_ACTIVE_PINNED_MATTERS,
                        "activeCount": ref_counts["active"],
                        "ungroundedCount": ref_counts["ungrounded"],
                        "waitingCount": ref_counts["waiting"],
                        "proposedCount": ref_counts["proposed"],
                        "resolvedCount": ref_counts["resolved"],
                        "unassignedTraceCount": ref_store.count_unassigned_traces(),
                    },
                    "matters": ref_items,
                    "unassignedTraces": [http_api._trace_to_camel(t) for t in reversed(ref_unassigned)],
                }

                # Execute list_matters_api_payload while counting sqlite3.connect calls and SELECT queries
                real_connect = sqlite3.connect
                opened_connections: list[sqlite3.Connection] = []
                select_queries: list[str] = []

                def tracked_connect(*args: object, **kwargs: object) -> sqlite3.Connection:
                    con = real_connect(*args, **kwargs)  # type: ignore[arg-type]
                    opened_connections.append(con)

                    def _trace(sql: str) -> None:
                        if sql.strip().upper().startswith("SELECT"):
                            select_queries.append(sql.strip())

                    con.set_trace_callback(_trace)
                    return con

                with patch("sqlite3.connect", side_effect=tracked_connect), patch.object(
                    http_api.time, "time", return_value=float(fixed_now)
                ):
                    actual_payload = http_api.list_matters_api_payload(home_dir=fake_home)

                # Byte-for-byte JSON equivalence (including key ordering)
                self.assertEqual(
                    json.dumps(actual_payload, ensure_ascii=False),
                    json.dumps(expected_payload, ensure_ascii=False),
                )
                # At most 1 SQLite connection and 4 SELECT queries regardless of matter count (25 matters here)
                self.assertEqual(len(opened_connections), 1)
                self.assertEqual(len(select_queries), 4, f"Unexpected SELECT queries: {select_queries}")
                # Connection must be closed after list_matters_api_payload returns
                with self.assertRaises(sqlite3.ProgrammingError):
                    opened_connections[0].execute("SELECT 1")

                # Chunking > 500 matter IDs works without exceeding SQLite variable limits
                chunk_ids = [m_active.id] + [f"NONEXISTENT-{i:04d}" for i in range(550)] + [m_blocked.id]
                batch_store = SqliteLedgerStore(db_path, keep_open=True)
                try:
                    batched_traces = batch_store.list_traces_by_matters(chunk_ids)
                    batched_copies = batch_store.read_copies_by_matters(chunk_ids)
                    self.assertEqual(len(batched_traces[m_active.id]), 3)
                    self.assertEqual(len(batched_traces[m_blocked.id]), 1)
                    self.assertEqual(batched_traces["NONEXISTENT-0000"], [])
                    self.assertIn(("title", "Ship shared SQLite read path"), batched_copies[m_active.id])
                    self.assertEqual(batched_copies["NONEXISTENT-0000"], {})
                finally:
                    batch_store.close()
            finally:
                if old_xdg_data is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_xdg_data
                if old_xdg_cfg is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = old_xdg_cfg

    def test_schema_v5_to_v6_migration_and_trace_index_query_plan(self) -> None:
        """Opening a v5 DB additively creates idx_traces_matter_order, bumps user_version to 6, and eliminates temp B-tree sort."""
        with tempfile.TemporaryDirectory() as td:
            db_path = pathlib.Path(td) / "v5_ledger.db"

            # Initialize a current DB, then downgrade it to exact v5 state (drop idx_traces_matter_order & set user_version=5)
            seed_store = SqliteLedgerStore(db_path, keep_open=True)
            seed_store.init_schema()
            m1 = seed_store.seed_matter("Version 5 existing matter", now_ts=1766200000)
            m2 = seed_store.seed_matter("Second version 5 matter", now_ts=1766200005)
            seed_store.append_trace("First trace", kind="progress", matter_id=m1.id, now_ts=1766200010)
            seed_store.append_trace("Earlier occurred trace", kind="dead_end", matter_id=m1.id, now_ts=1766200020, occurred_at=1766200002)
            seed_store.append_trace("Second matter trace", kind="context", matter_id=m2.id, now_ts=1766200030)
            seed_store.close()

            raw_con = sqlite3.connect(str(db_path))
            try:
                raw_con.execute("DROP INDEX IF EXISTS idx_traces_matter_order;")
                raw_con.execute("PRAGMA user_version = 5;")
                raw_con.commit()
                triggers_before = raw_con.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' ORDER BY name"
                ).fetchall()
                matters_before = raw_con.execute("SELECT * FROM matters ORDER BY id").fetchall()
                traces_before = raw_con.execute("SELECT * FROM traces ORDER BY id").fetchall()
                self.assertIsNone(
                    raw_con.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'index' AND name = 'idx_traces_matter_order'"
                    ).fetchone()
                )
            finally:
                raw_con.close()

            # Opening via SqliteLedgerStore migrates v5 -> v6 additively
            migrated_store = SqliteLedgerStore(db_path, keep_open=True)
            try:
                grouped = migrated_store.list_traces_by_matters([m1.id, m2.id])
                self.assertEqual([t.summary for t in grouped[m1.id]], ["Earlier occurred trace", "First trace"])
                self.assertEqual([t.summary for t in grouped[m2.id]], ["Second matter trace"])
            finally:
                migrated_store.close()

            verify_con = sqlite3.connect(str(db_path))
            try:
                uv = verify_con.execute("PRAGMA user_version;").fetchone()[0]
                self.assertEqual(uv, 6)
                idx_row = verify_con.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'index' AND name = 'idx_traces_matter_order'"
                ).fetchone()
                self.assertIsNotNone(idx_row)
                # Existing rows and triggers remain untouched
                self.assertEqual(
                    verify_con.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger' ORDER BY name").fetchall(),
                    triggers_before,
                )
                self.assertEqual(verify_con.execute("SELECT * FROM matters ORDER BY id").fetchall(), matters_before)
                self.assertEqual(verify_con.execute("SELECT * FROM traces ORDER BY id").fetchall(), traces_before)

                # EXPLAIN QUERY PLAN confirms idx_traces_matter_order is used without temp B-tree sort
                single_plan = " | ".join(
                    str(r[3])
                    for r in verify_con.execute(
                        "EXPLAIN QUERY PLAN SELECT id FROM traces WHERE matter_id = ? "
                        "ORDER BY COALESCE(occurred_at, created_at) ASC, id ASC",
                        (m1.id,),
                    ).fetchall()
                )
                self.assertIn("idx_traces_matter_order", single_plan)
                self.assertNotIn("TEMP B-TREE", single_plan.upper())

                batch_plan = " | ".join(
                    str(r[3])
                    for r in verify_con.execute(
                        "EXPLAIN QUERY PLAN SELECT id FROM traces WHERE matter_id IN (?, ?) "
                        "ORDER BY matter_id ASC, COALESCE(occurred_at, created_at) ASC, id ASC",
                        (m1.id, m2.id),
                    ).fetchall()
                )
                self.assertIn("idx_traces_matter_order", batch_plan)
                self.assertNotIn("TEMP B-TREE", batch_plan.upper())
            finally:
                verify_con.close()


if __name__ == "__main__":
    unittest.main()
