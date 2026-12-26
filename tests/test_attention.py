#!/usr/bin/env python3
"""Unit and integration tests for strictly read-only Attention projection, source isolation, mock contracts, and WAL safety."""

from __future__ import annotations

import json
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.attention import build_attention_projection  # noqa: E402
from lens_data.live_emit import emit_pending_event  # noqa: E402
from lens_data.live_inbox import consume_live_inbox, with_readonly_sqlite_snapshot  # noqa: E402
from lens_data.mock_fixtures import VALID_MOCK_STATES  # noqa: E402
from lens_data.schema import ts_to_iso  # noqa: E402
from lens_data.server import dispatch_request  # noqa: E402
from lens_data.session_store import SessionStore  # noqa: E402


def _init_repo(repo: pathlib.Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.email", "att@agent-lens.local"], cwd=str(repo), check=True)
    subprocess.run(["git", "config", "user.name", "Attention Test"], cwd=str(repo), check=True)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(repo), check=True)


class TestAttentionProjection(unittest.TestCase):
    def test_attention_real_endpoint_health_and_mock_contracts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            repo = root / "repo"
            _init_repo(repo)
            store = SessionStore(home_dir=root / "home", code_root=root)
            lens_home = root / "fresh-lens"

            # /api/health returns 200 ok: True
            st_h, _, raw_h = dispatch_request(
                "GET",
                "/api/health",
                store,
                host="127.0.0.1:4318",
                repo_path=repo,
                mock_only=False,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_h, 200)
            self.assertTrue(json.loads(raw_h.decode("utf-8"))["ok"])

            # Non-mock real GET /api/attention succeeds read-only without creating lens_home
            st_live, hdrs_live, raw_live = dispatch_request(
                "GET",
                "/api/attention",
                store,
                host="127.0.0.1:4318",
                repo_path=repo,
                mock_only=False,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_live, 200)
            self.assertNotIn("Access-Control-Allow-Origin", hdrs_live)
            live_payload = json.loads(raw_live.decode("utf-8"))
            self.assertTrue(live_payload["ok"])
            self.assertNotIn("metrics", live_payload)
            self.assertEqual(set(live_payload["sourceStatus"].keys()), {"activity", "liveInbox", "goals"})
            self.assertNotIn("bounty", live_payload["sourceStatus"])
            for it in live_payload["items"]:
                self.assertIn(it["kind"], ("session", "live_observation", "goal_alert"))
            self.assertFalse(lens_home.exists(), "Read-only /api/attention must never create AGENT_LENS_HOME")

            # Mock-only gating when mock_only=False
            st_forbid, _, _ = dispatch_request(
                "GET",
                "/api/attention?mockState=ready_race",
                store,
                host="127.0.0.1:4318",
                mock_only=False,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_forbid, 403)

            # Mock contract across all valid mock states: no metrics, no sourceStatus.bounty, only session|live_observation
            for state_name in VALID_MOCK_STATES:
                st_m, _, raw_m = dispatch_request(
                    "GET",
                    f"/api/attention?mockState={state_name}",
                    store,
                    host="127.0.0.1:4318",
                    mock_only=True,
                    agent_lens_home=lens_home,
                )
                self.assertEqual(st_m, 200, f"mockState={state_name} failed: {raw_m!r}")
                m_data = json.loads(raw_m.decode("utf-8"))
                self.assertTrue(m_data["ok"])
                self.assertNotIn("metrics", m_data)
                self.assertEqual(set(m_data["sourceStatus"].keys()), {"activity", "liveInbox", "goals"})
                self.assertNotIn("bounty", m_data["sourceStatus"])
                for it in m_data["items"]:
                    self.assertIn(it["kind"], ("session", "live_observation", "goal_alert"))
            self.assertFalse(lens_home.exists(), "Mock /api/attention must never touch AGENT_LENS_HOME")

            # Mock contract: invalid mockState returns 400 (no unhandled exception)
            st_bad_ms, _, raw_bad_ms = dispatch_request(
                "GET",
                "/api/attention?mockState=totally_invalid",
                store,
                host="127.0.0.1:4318",
                mock_only=True,
                agent_lens_home=lens_home,
            )
            self.assertEqual(st_bad_ms, 400)
            self.assertEqual(json.loads(raw_bad_ms.decode("utf-8"))["error"], "invalid_mock_state")

            # Mock contract: missing mock session postmortem returns clean 404
            st_ms404, _, raw_ms404 = dispatch_request(
                "GET",
                "/api/postmortem/draft?kind=session&id=does-not-exist",
                store,
                host="127.0.0.1:4318",
                mock_only=True,
            )
            self.assertEqual(st_ms404, 404)
            self.assertEqual(json.loads(raw_ms404.decode("utf-8"))["error"], "session_not_found")

            # Removed kind=bounty returns 400 invalid_postmortem_kind
            st_mb400, _, raw_mb400 = dispatch_request(
                "GET",
                "/api/postmortem/draft?kind=bounty&id=dlv-ready-001",
                store,
                host="127.0.0.1:4318",
                mock_only=True,
            )
            self.assertEqual(st_mb400, 400)
            self.assertEqual(json.loads(raw_mb400.decode("utf-8"))["error"], "invalid_postmortem_kind")

            # Valid mock session postmortem draft returns 200 with subjectKind='session'
            st_msok, _, raw_msok = dispatch_request(
                "GET",
                "/api/postmortem/draft?kind=session&id=sess-dlv-ready-001",
                store,
                host="127.0.0.1:4318",
                mock_only=True,
            )
            self.assertEqual(st_msok, 200, raw_msok.decode("utf-8"))
            ms_data = json.loads(raw_msok.decode("utf-8"))
            self.assertTrue(ms_data["ok"])
            self.assertTrue(ms_data["readOnlyPreview"])
            self.assertEqual(ms_data["subjectKind"], "session")
            self.assertEqual(ms_data["subjectId"], "sess-dlv-ready-001")

    def test_attention_activity_and_live_observation_projection_and_source_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "lens-home"
            store = SessionStore(home_dir=root / "u_home", code_root=root / "code")
            now_ts = time.time()

            # Emit an open live permission request
            emit_pending_event(
                {
                    "version": 1,
                    "observationId": "obs_perm_001",
                    "source": "claude_hook",
                    "sourceInstance": "claude_hook",
                    "sessionKey": "sess-live-perm",
                    "eventType": "permission_request",
                    "requestId": "req-001",
                    "occurredAt": ts_to_iso(now_ts - 5.0),
                    "cwd": str(root / "code" / "demo-ws"),
                    "command": "rm -rf build_out",
                    "summary": "Waiting for shell approval",
                },
                home_override=str(home),
            )
            self.assertEqual(consume_live_inbox(agent_lens_home=home)["ingested"], 1)

            # 1. Combine live observation (needs_input) with activity failure loop (loop_risk)
            fake_feed = {
                "sessions": [
                    {
                        "id": "codex:sess-loop-001",
                        "sourceApp": "codex",
                        "title": "Fix failing unit tests",
                        "workspaceLabel": "demo-ws",
                        "lastModifiedIso": ts_to_iso(now_ts - 15.0),
                        "activity": {
                            "state": "failure",
                            "streak": 3,
                            "failures": 3,
                            "latestFailure": {
                                "tool": "run_command",
                                "result": "error",
                                "code": 1,
                                "ts": ts_to_iso(now_ts - 15.0),
                            },
                        },
                    }
                ]
            }
            with mock.patch("lens_data.attention.recent_sessions", return_value=fake_feed):
                proj = build_attention_projection(store, agent_lens_home=home)

            self.assertTrue(proj["ok"])
            self.assertNotIn("metrics", proj)
            self.assertEqual(set(proj["sourceStatus"].keys()), {"activity", "liveInbox", "goals"})
            self.assertTrue(proj["sourceStatus"]["activity"]["available"])
            self.assertTrue(proj["sourceStatus"]["liveInbox"]["available"])
            self.assertFalse(proj["sourceStatus"]["goals"]["available"])
            self.assertEqual(proj["counts"]["needsInput"], 1)
            self.assertEqual(proj["counts"]["loopRisk"], 1)
            self.assertEqual(proj["counts"]["totalAttention"], 2)
            # needs_input sorts ahead of loop_risk
            self.assertEqual([it["kind"] for it in proj["items"]], ["live_observation", "session"])
            self.assertEqual(proj["items"][0]["attention"], "needs_input")
            self.assertEqual(proj["items"][1]["attention"], "loop_risk")

            # 2. Degraded activity source must NOT hide healthy live observations
            with mock.patch("lens_data.attention.recent_sessions", side_effect=RuntimeError("disk timeout")):
                degraded = build_attention_projection(store, agent_lens_home=home)

            self.assertTrue(degraded["ok"])
            self.assertFalse(degraded["sourceStatus"]["activity"]["available"])
            self.assertIn("RuntimeError", degraded["sourceStatus"]["activity"]["error"])
            self.assertTrue(degraded["sourceStatus"]["liveInbox"]["available"])
            self.assertEqual(len(degraded["items"]), 1)
            self.assertEqual(degraded["items"][0]["kind"], "live_observation")

    def test_m4_newer_historical_failure_beats_older_recent_live_tool_end(self) -> None:
        """M4 regression: historical failure recorded after a live tool_end MUST surface instead of being hidden."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            home = root / "lens-home"
            store = SessionStore(home_dir=root / "u_home", code_root=root / "code")
            now_ts = time.time()
            live_ev = {
                "version": 1,
                "observationId": "obs_m4_live_1",
                "source": "claude_hook",
                "sourceInstance": "claude_hook",
                "sessionKey": "sess-m4-race",
                "eventType": "tool_end",
                "occurredAt": ts_to_iso(now_ts - 30.0),
                "cwd": str(root),
                "summary": "tool finished",
            }
            emit_pending_event(live_ev, home_override=str(home))
            self.assertEqual(consume_live_inbox(agent_lens_home=home)["ingested"], 1)

            fake_feed = {
                "sessions": [
                    {
                        "id": "claude:sess-m4-race",
                        "sourceApp": "claude",
                        "title": "Failing session",
                        "workspaceLabel": "repo",
                        "lastModifiedIso": ts_to_iso(now_ts - 10.0),
                        "activity": {
                            "state": "failure",
                            "streak": 2,
                            "failures": 2,
                            "latestFailure": {
                                "tool": "Bash",
                                "result": "error",
                                "code": 1,
                                "ts": ts_to_iso(now_ts - 10.0),
                            },
                        },
                    }
                ]
            }
            with mock.patch("lens_data.attention.recent_sessions", return_value=fake_feed):
                proj = build_attention_projection(store, agent_lens_home=home)
            self.assertEqual(proj["counts"]["totalAttention"], 1)
            self.assertEqual(proj["counts"]["reviewRequired"], 1)
            self.assertEqual(proj["items"][0]["attention"], "review_required")
            self.assertEqual(proj["items"][0]["execution"], "failed")

    def test_m1_readonly_wal_snapshot_zero_sidecars_and_concurrent_retry(self) -> None:
        """M1 regression: read-only dir WAL snapshot creates zero sidecars, and mid-read WAL writer triggers mode=ro retry."""
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)

            # 1. Cleanly closed WAL DB with absent -wal/-shm opens cleanly in 0o500 dir without creating sidecars
            ro_dir = root / "ro_dir"
            ro_dir.mkdir()
            ro_db = ro_dir / "state.db"
            con0 = sqlite3.connect(str(ro_db))
            con0.execute("PRAGMA journal_mode=WAL;")
            con0.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
            con0.execute("INSERT INTO kv VALUES ('status', 'ok')")
            con0.commit()
            con0.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            con0.close()
            for sfx in ("-wal", "-shm"):
                sp = pathlib.Path(str(ro_db) + sfx)
                if sp.exists():
                    sp.unlink()
            self.assertEqual(sorted(p.name for p in ro_dir.iterdir()), ["state.db"])

            ro_dir.chmod(0o500)
            try:
                exists_ro, val_ro = with_readonly_sqlite_snapshot(
                    ro_db,
                    lambda conn: str(conn.execute("SELECT v FROM kv WHERE k = 'status'").fetchone()[0]),
                )
                self.assertTrue(exists_ro)
                self.assertEqual(val_ro, "ok")
                self.assertEqual(sorted(p.name for p in ro_dir.iterdir()), ["state.db"])
            finally:
                ro_dir.chmod(0o700)

            # 2. Writer starting mid-immutable snapshot invalidates stale read and retries cleanly on mode=ro
            wal_db = root / "mid_race.db"
            w0 = sqlite3.connect(str(wal_db))
            w0.execute("PRAGMA journal_mode=WAL;")
            w0.execute("CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")
            w0.execute("INSERT INTO kv VALUES ('x', 'before')")
            w0.commit()
            w0.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            w0.close()
            for sfx in ("-wal", "-shm"):
                sp = pathlib.Path(str(wal_db) + sfx)
                if sp.exists():
                    sp.unlink()
            self.assertFalse(pathlib.Path(str(wal_db) + "-wal").exists())

            writer_conn_holder: list[sqlite3.Connection] = []
            calls = [0]

            def _racing_reader(conn: sqlite3.Connection) -> str:
                calls[0] += 1
                val = str(conn.execute("SELECT v FROM kv WHERE k = 'x'").fetchone()[0])
                if calls[0] == 1:
                    wc = sqlite3.connect(str(wal_db))
                    wc.execute("UPDATE kv SET v = 'after' WHERE k = 'x'")
                    wc.commit()
                    writer_conn_holder.append(wc)
                return val

            try:
                exists_r, result_r = with_readonly_sqlite_snapshot(wal_db, _racing_reader)
                self.assertTrue(exists_r)
                self.assertEqual(calls[0], 2, "Snapshot MUST discard invalidated immutable read and retry under mode=ro")
                self.assertEqual(result_r, "after")
            finally:
                for wc in writer_conn_holder:
                    wc.close()


if __name__ == "__main__":
    unittest.main()
