#!/usr/bin/env python3
"""Unit and adversarial tests for opt-in Durable Inbox safety, durability, scrubbing, ordering, and freshness."""

from __future__ import annotations

import json
import os
import pathlib
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from lens_data.process_utils import get_boot_id, get_proc_start_us  # noqa: E402
from lens_data import live_inbox  # noqa: E402
from lens_data.live_emit import build_event_from_hook_payload, emit_pending_event  # noqa: E402
from lens_data.live_inbox import (  # noqa: E402
    _prune_quarantine,
    consume_live_inbox,
    inbox_root,
    read_live_inbox_status,
    read_live_observations,
)
from lens_data.schema import ts_to_iso  # noqa: E402


class TestLiveInbox(unittest.TestCase):
    def test_pending_snapshot_rechecks_permissions_changes_order_and_time(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "agent-lens"
            root = inbox_root(home)
            folder = root / "pending"
            folder.mkdir(parents=True, mode=0o700)
            now = time.time()
            prompt = folder / "start.json"
            event = dict(version=1, sessionKey="flower", source="codex_hook", toolCallId="first",
                         eventType="permission_request", command="echo orchid")
            prompt.write_text(json.dumps(event))
            os.utime(prompt, (now - 10, now - 10))

            def scan(at=now, **kwargs):
                return read_live_observations(agent_lens_home=home, now_ts=at, include_pending=True, **kwargs)

            with patch.object(live_inbox, "normalize_observation", wraps=live_inbox.normalize_observation) as parse:
                sessions = scan()["sessions"]
                sessions[0]["openPrompt"]["command"] = "mutated"
                self.assertEqual(scan()["sessions"][0]["openPrompt"]["command"], "echo orchid")
                self.assertEqual(parse.call_count, 1)
                stamp = prompt.stat()
                prompt.write_text(json.dumps(dict(event, command="echo violet")))
                os.utime(prompt, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                self.assertEqual(scan()["sessions"][0]["openPrompt"]["command"], "echo violet")
                self.assertEqual(parse.call_count, 2)
                prompt.chmod(0o666)
                self.assertEqual(scan()["error"], "incomplete_inbox")
                prompt.chmod(0o600)
                self.assertEqual(scan(now + 600)["sessions"][0]["freshness"], "stale")
                with patch.object(live_inbox, "_PENDING_BUDGET", 0):
                    self.assertTrue(scan()["ok"])
                    self.assertFalse(live_inbox._PENDING_FILES)
                self.assertTrue(scan()["sessions"][0]["openPrompt"])
            end = folder / "end.json"
            end.write_text(json.dumps(dict(event, eventType="tool_end", command="echo done")))
            before = {p.name: p.read_bytes() for p in folder.iterdir()}
            paired = []
            def observe(start, finish):
                paired.append((start["command"], finish["command"]))
            self.assertEqual(scan(now + 600, metadata_only_ends=True, on_end=observe)["sessions"], [])
            self.assertEqual(paired, [("echo violet", "")])
            self.assertEqual(scan(now + 600, on_end=observe)["sessions"], [])
            self.assertEqual(paired[-1], ("echo violet", "echo done"))
            self.assertIsNone(scan(now, metadata_only_ends=True)["sessions"][0]["openPrompt"])
            self.assertEqual(scan(now, metadata_only_ends=True)["sessions"][0]["latestEvent"]["command"], "echo done")
            self.assertEqual({p.name: p.read_bytes() for p in folder.iterdir()}, before)
            # Historical closures are still fully validated, even when their commands are not needed.
            end.write_text(json.dumps(dict(event, eventType="tool_end", command="\ud800")))
            self.assertEqual(scan(now + 600, metadata_only_ends=True)["error"], "incomplete_inbox")
            end.unlink()
            self.assertTrue(scan(now + 600, metadata_only_ends=True)["sessions"][0]["openPrompt"])
            end.symlink_to(prompt)
            self.assertEqual(scan()["error"], "incomplete_inbox")
            self.assertFalse((root / "events.db").exists())

    def test_disabled_mode_creates_zero_directories_or_db(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "agent-lens"
            status = read_live_inbox_status(agent_lens_home=home)
            self.assertFalse(status["initialized"])
            self.assertEqual(status["processingCount"], 0)
            self.assertFalse(home.exists())

            c_res = consume_live_inbox(agent_lens_home=home)
            self.assertTrue(c_res["ok"])
            self.assertEqual(c_res["ingested"], 0)
            self.assertFalse(home.exists())

            r_res = read_live_observations(agent_lens_home=home)
            self.assertTrue(r_res["ok"])
            self.assertFalse(r_res["available"])
            self.assertFalse(home.exists())

    def test_emit_scrubs_short_passwords_urls_keys_and_preserves_pi_summary(self) -> None:
        """H4 + M11 regression: strong scrubbing on all fields and Pi `summary` preserved."""
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "agent-lens"
            ev = build_event_from_hook_payload(
                source="pi_extension",
                event_type="ui_prompt_start",
                raw_input={
                    "session_id": "pi-sess-1",
                    "cwd": "/tmp/demo-repo",
                    "summary": "Approve deploy password=ab12 https://bob:s3cr3t@git.example.com/r.git Bearer sk-supersecretvalue1234567890",
                },
            )
            pending_file = emit_pending_event(ev, home_override=str(home))
            self.assertIsNotNone(pending_file)
            raw_on_disk = pending_file.read_text(encoding="utf-8")
            self.assertNotIn("ab12", raw_on_disk)
            self.assertNotIn("s3cr3t", raw_on_disk)
            self.assertNotIn("sk-supersecretvalue1234567890", raw_on_disk)
            self.assertIn("Approve deploy", ev["summary"])

            dup_file = pending_file.parent / "dup_event.json"
            dup_file.write_text(raw_on_disk, encoding="utf-8")

            c_res = consume_live_inbox(agent_lens_home=home)
            self.assertTrue(c_res["ok"])
            self.assertEqual(c_res["ingested"], 1)
            self.assertEqual(c_res["duplicates"], 1)
            self.assertEqual(c_res["quarantined"], 0)

            obs = read_live_observations(agent_lens_home=home)
            self.assertTrue(obs["ok"])
            self.assertTrue(obs["available"])
            self.assertEqual(len(obs["sessions"]), 1)
            sess = obs["sessions"][0]
            self.assertEqual(sess["sessionKey"], "pi:pi-sess-1")
            self.assertEqual(sess["attention"], "needs_input")
            self.assertEqual(sess["execution"], "paused")
            self.assertEqual(sess["freshness"], "recent")

            # After TTL expiry, freshness downgrades to stale without claiming paused live
            obs_stale = read_live_observations(agent_lens_home=home, now_ts=time.time() + 600.0)
            self.assertEqual(obs_stale["sessions"][0]["freshness"], "stale")
            self.assertEqual(obs_stale["sessions"][0]["execution"], "unknown")

    def test_malformed_oversized_symlink_fifo_overflow_and_deep_nesting_isolated(self) -> None:
        """H8 + H4 regression: poison pills never block, crash, leak version text, or roll back valid events."""
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "agent-lens"
            root = inbox_root(home)
            pending = root / "pending"
            pending.mkdir(parents=True, mode=0o700)

            # 1. Malformed JSON with secret
            (pending / "001_bad.json").write_text("{broken sk-secretpayload123456789", encoding="utf-8")
            # 2. Oversized file (> 32 KiB)
            (pending / "002_big.json").write_text('{"x":"' + ("A" * 40000) + '"}', encoding="utf-8")
            # 3. Symlink file pointing outside pending/
            outside = pathlib.Path(td) / "secret.txt"
            outside.write_text('{"version":1,"source":"pi_extension","sessionKey":"s","eventType":"turn_stop"}', encoding="utf-8")
            os.symlink(str(outside), str(pending / "003_link.json"))
            # 4. POSIX FIFO (must NOT block consumer!)
            os.mkfifo(str(pending / "004_pipe.json"), 0o600)
            # 5. Huge integer exceeding SQLite int64 range
            (pending / "005_overflow.json").write_text(
                json.dumps({"version": 1, "source": "claude_hook", "sessionKey": "s1", "eventType": "turn_stop", "sourceSequence": 1 << 80}),
                encoding="utf-8",
            )
            # 6. Deeply nested JSON triggering RecursionError
            (pending / "006_deep.json").write_text('{"a":' * 1500 + "1" + "}" * 1500, encoding="utf-8")
            # 7. Hostile version string (must NOT be echoed into quarantine diagnostic reason)
            (pending / "007_ver.json").write_text(
                json.dumps({"version": "evil-secret-ver-99", "source": "claude_hook", "sessionKey": "s1", "eventType": "turn_stop"}),
                encoding="utf-8",
            )
            # 8. Impossible future occurredAt (+2 hours)
            (pending / "008_future.json").write_text(
                json.dumps({
                    "version": 1, "source": "claude_hook", "sessionKey": "s1", "eventType": "permission_request",
                    "occurredAt": ts_to_iso(time.time() + 7200.0),
                }),
                encoding="utf-8",
            )
            # 9. Valid event in the same batch must still commit cleanly
            good = build_event_from_hook_payload(
                source="claude_hook",
                event_type="permission_request",
                raw_input={"session_id": "claude-1", "cwd": "/tmp/ws", "tool_name": "Bash", "command": "rm -rf build"},
            )
            emit_pending_event(good, home_override=str(home))

            res = consume_live_inbox(agent_lens_home=home)
            self.assertTrue(res["ok"])
            self.assertEqual(res["ingested"], 1)
            self.assertEqual(res["quarantined"], 8)

            q_files = list((root / "quarantine").glob("diag_*.json"))
            self.assertEqual(len(q_files), 8)
            for qf in q_files:
                txt = qf.read_text(encoding="utf-8")
                self.assertNotIn("sk-secretpayload123456789", txt)
                self.assertNotIn("evil-secret-ver-99", txt)

    def test_redirected_dirs_db_symlink_and_external_sentinels_protected(self) -> None:
        """B2 regression: redirected processing/quarantine dirs & DB symlinks are rejected; unrelated files survive."""
        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)
            external = base / "external_victim"
            external.mkdir(mode=0o700)
            sentinels = [external / f"keep_{i}.txt" for i in range(60)]
            for s in sentinels:
                s.write_text("DO NOT DELETE\n", encoding="utf-8")

            # Case 1: quarantine symlinked to external dir -> refused, zero deletions
            home1 = base / "h1"
            root1 = inbox_root(home1)
            (root1 / "pending").mkdir(parents=True, mode=0o700)
            os.symlink(str(external), str(root1 / "quarantine"))
            (root1 / "pending" / "bad.json").write_text("{broken", encoding="utf-8")
            r1 = consume_live_inbox(agent_lens_home=home1)
            self.assertFalse(r1["ok"])
            self.assertEqual(r1["error"], "unsafe_inbox_dir")
            self.assertTrue(all(s.is_file() for s in sentinels))

            # Case 2: processing symlinked to external dir -> refused, zero writes
            home2 = base / "h2"
            root2 = inbox_root(home2)
            (root2 / "pending").mkdir(parents=True, mode=0o700)
            os.symlink(str(external), str(root2 / "processing"))
            (root2 / "pending" / "good.json").write_text(
                json.dumps({"version": 1, "source": "pi_extension", "sessionKey": "s", "eventType": "turn_stop"}),
                encoding="utf-8",
            )
            r2 = consume_live_inbox(agent_lens_home=home2)
            self.assertFalse(r2["ok"])
            self.assertEqual(r2["error"], "unsafe_inbox_dir")
            self.assertEqual(len(list(external.iterdir())), 60)

            # Case 3: legitimate quarantine dir with unrelated file -> pruning deletes ONLY diag_*.json
            q_real = base / "q_real"
            q_real.mkdir(mode=0o700)
            unrelated = q_real / "unrelated_note.json"
            unrelated.write_text("keep\n", encoding="utf-8")
            for i in range(55):
                (q_real / f"diag_{100000 + i}_{i:010x}.json").write_text("{}\n", encoding="utf-8")
            _prune_quarantine(q_real)
            self.assertTrue(unrelated.is_file())
            self.assertEqual(len(list(q_real.glob("diag_*.json"))), 50)

            # Case 4: symlinked events.db -> refused
            home3 = base / "h3"
            root3 = inbox_root(home3)
            (root3 / "pending").mkdir(parents=True, mode=0o700)
            target_db = base / "victim.db"
            target_db.write_text("victim", encoding="utf-8")
            os.symlink(str(target_db), str(root3 / "events.db"))
            (root3 / "pending" / "good.json").write_text(
                json.dumps({"version": 1, "source": "pi_extension", "sessionKey": "s", "eventType": "turn_stop"}),
                encoding="utf-8",
            )
            r3 = consume_live_inbox(agent_lens_home=home3)
            self.assertFalse(r3["ok"])
            self.assertEqual(r3["error"], "unsafe_inbox_db")
            self.assertEqual(target_db.read_text(encoding="utf-8"), "victim")

    def test_concurrent_consumers_and_processing_crash_recovery(self) -> None:
        """H8 regression: concurrent consumers serialize cleanly and processing/ recovery exposes processingCount."""
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "agent-lens"
            for i in range(20):
                ev = build_event_from_hook_payload(
                    source="claude_hook",
                    event_type="tool_start",
                    raw_input={"session_id": f"conc-{i % 4}", "cwd": "/tmp/ws", "tool_name": "Bash"},
                )
                emit_pending_event(ev, home_override=str(home))

            with ThreadPoolExecutor(max_workers=4) as pool:
                outs = list(pool.map(lambda _: consume_live_inbox(agent_lens_home=home), range(4)))
            self.assertTrue(all(o["ok"] for o in outs))
            self.assertEqual(sum(o["ingested"] for o in outs), 20)
            self.assertEqual(sum(o["quarantined"] for o in outs), 0)

            # Simulate crashed consumer leaving a file in processing/
            proc_dir = inbox_root(home) / "processing"
            proc_dir.mkdir(exist_ok=True, mode=0o700)
            (proc_dir / "claim_crash_recovery.json").write_text(
                json.dumps({"version": 1, "source": "pi_extension", "sessionKey": "rec-1", "eventType": "turn_stop"}),
                encoding="utf-8",
            )
            st = read_live_inbox_status(agent_lens_home=home)
            self.assertEqual(st["processingCount"], 1)
            rec_out = consume_live_inbox(agent_lens_home=home)
            self.assertEqual(rec_out["ingested"], 1)
            self.assertEqual(read_live_inbox_status(agent_lens_home=home)["processingCount"], 0)

    def test_delayed_event_freshness_ordering_pid_start_tool_end_and_provider_keys(self) -> None:
        """H7 + M4 + M5 regression: event age governs freshness, startIdentity guards PID reuse, tool_end != completed."""
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "agent-lens"
            root = inbox_root(home)
            pending = root / "pending"
            pending.mkdir(parents=True, mode=0o700)
            now_ts = time.time()

            # 1. Delayed event (occurred 10 minutes ago, ingested now) MUST be stale
            (pending / "01_delayed.json").write_text(
                json.dumps({
                    "version": 1, "source": "pi_extension", "sessionKey": "delayed-1",
                    "eventType": "ui_prompt_start", "occurredAt": ts_to_iso(now_ts - 600.0),
                    "summary": "Old prompt",
                }),
                encoding="utf-8",
            )
            # 2. Out-of-order events on same session: newer sourceSequence/occurredAt wins even if ingested earlier
            (pending / "02_newer.json").write_text(
                json.dumps({
                    "version": 1, "source": "claude_hook", "sessionKey": "ord-1",
                    "eventType": "turn_stop", "occurredAt": ts_to_iso(now_ts - 5.0),
                    "sourceSequence": 2, "summary": "Turn finished",
                }),
                encoding="utf-8",
            )
            (pending / "03_older.json").write_text(
                json.dumps({
                    "version": 1, "source": "claude_hook", "sessionKey": "ord-1",
                    "eventType": "permission_request", "occurredAt": ts_to_iso(now_ts - 15.0),
                    "sourceSequence": 1, "summary": "Old permission",
                }),
                encoding="utf-8",
            )
            # 3. PID reuse defense: current PID with wrong startIdentity -> stale; matching startIdentity -> verified
            my_pid = os.getpid()
            my_start = get_proc_start_us(my_pid)
            boot_id = get_boot_id()
            (pending / "04_bad_start.json").write_text(
                json.dumps({
                    "version": 1, "source": "codex_hook", "sessionKey": "pid-reuse",
                    "eventType": "tool_end", "occurredAt": ts_to_iso(now_ts - 2.0),
                    "process": {"pid": my_pid, "startIdentity": "1", "bootIdentity": boot_id},
                }),
                encoding="utf-8",
            )
            (pending / "05_good_start.json").write_text(
                json.dumps({
                    "version": 1, "source": "codex_hook", "sessionKey": "tool-end-live",
                    "eventType": "tool_end", "occurredAt": ts_to_iso(now_ts - 2.0),
                    "process": {"pid": my_pid, "startIdentity": str(my_start or ""), "bootIdentity": boot_id},
                }),
                encoding="utf-8",
            )
            # 4. Cross-provider identical bare sessionKey must NOT collide
            (pending / "06_claude_shared.json").write_text(
                json.dumps({"version": 1, "source": "claude_hook", "sessionKey": "same-id", "eventType": "permission_request", "occurredAt": ts_to_iso(now_ts - 2.0)}),
                encoding="utf-8",
            )
            (pending / "07_codex_shared.json").write_text(
                json.dumps({"version": 1, "source": "codex_hook", "sessionKey": "same-id", "eventType": "turn_stop", "occurredAt": ts_to_iso(now_ts - 2.0)}),
                encoding="utf-8",
            )

            res = consume_live_inbox(agent_lens_home=home)
            self.assertEqual(res["ingested"], 7)

            obs = read_live_observations(agent_lens_home=home, now_ts=now_ts)
            by_sk = {s["sessionKey"]: s for s in obs["sessions"]}

            # Delayed event downgraded
            self.assertEqual(by_sk["pi:delayed-1"]["freshness"], "stale")
            self.assertEqual(by_sk["pi:delayed-1"]["execution"], "unknown")
            self.assertEqual(by_sk["pi:delayed-1"]["attention"], "review_required")

            # Newer turn_stop beats older permission_request
            self.assertEqual(by_sk["claude:ord-1"]["latestEvent"]["eventType"], "turn_stop")
            self.assertEqual(by_sk["claude:ord-1"]["execution"], "completed")

            # Mismatched startIdentity rejected as stale
            self.assertEqual(by_sk["codex:pid-reuse"]["freshness"], "stale")

            # tool_end is working (NOT completed) and verified when startIdentity matches
            self.assertEqual(by_sk["codex:tool-end-live"]["execution"], "working")
            if my_start:
                self.assertEqual(by_sk["codex:tool-end-live"]["freshness"], "verified")

            # Provider-qualified keys stay separate
            self.assertEqual(by_sk["claude:same-id"]["attention"], "needs_input")
            self.assertEqual(by_sk["codex:same-id"]["execution"], "completed")

    def test_r7_r8_b2_h7_m4_round2_hardening(self) -> None:
        """R7 + R8 + B2 + H7 + M4 regressions: rich redaction, poison normalization, hardlinks, missing occurredAt, requestId."""
        from lens_data.live_emit import _scrub
        from lens_data.schema import scrub_sensitive_text

        # 1. R7: Quoted whitespace password, JSON password, CLI flag password, PEM private key scrubbed in BOTH modules
        samples = [
            ('password="my secret with spaces"', "my secret with spaces"),
            ("password='single quoted pass'", "single quoted pass"),
            ('{"password": "json secret val", "api_key": "tok val"}', "json secret val"),
            ("cli --password secret_arg --token 'tok with space' run", "secret_arg"),
            ("-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----", "MIIEowIBAAKCAQEA"),
        ]
        for raw_txt, leaked in samples:
            self.assertNotIn(leaked, _scrub(raw_txt), f"live_emit._scrub leaked {leaked!r}")
            self.assertNotIn(leaked, scrub_sensitive_text(raw_txt), f"schema.scrub_sensitive_text leaked {leaked!r}")
        # Ensure normal non-secret flags like `mkdir -p foo` are NOT corrupted
        self.assertEqual(scrub_sensitive_text("mkdir -p build/out"), "mkdir -p build/out")

        with tempfile.TemporaryDirectory() as td:
            base = pathlib.Path(td)

            # 2. R8: Timestamp overflow, unpaired surrogate, and >200-char pending filename isolated without aborting batch
            home = base / "h_r8"
            pend = inbox_root(home) / "pending"
            pend.mkdir(parents=True, mode=0o700)
            (pend / "01_overflow.json").write_text(
                json.dumps({"version": 1, "source": "pi_extension", "sessionKey": "ov1", "eventType": "turn_stop", "occurredAt": 1e30}),
                encoding="utf-8",
            )
            # Raw JSON with unpaired UTF-16 surrogate \ud800 and NO observationId
            (pend / "02_surrogate.json").write_text(
                '{"version":1,"source":"pi_extension","sessionKey":"sur1","eventType":"turn_stop","summary":"bad\\ud800text"}',
                encoding="utf-8",
            )
            long_name = ("a" * 210) + ".json"
            (pend / long_name).write_text(
                json.dumps({"version": 1, "source": "pi_extension", "sessionKey": "long-ok", "eventType": "turn_stop", "occurredAt": ts_to_iso(time.time())}),
                encoding="utf-8",
            )
            res_r8 = consume_live_inbox(agent_lens_home=home)
            self.assertTrue(res_r8["ok"])
            self.assertEqual(res_r8["ingested"], 1)
            self.assertEqual(res_r8["quarantined"], 2)

            # 3. B2: Hard-linked events.db MUST be rejected without mutating linked file
            home_hl = base / "h_hl"
            root_hl = inbox_root(home_hl)
            (root_hl / "pending").mkdir(parents=True, mode=0o700)
            victim = base / "hardlink_victim.db"
            victim.write_text("KEEP_INTACT", encoding="utf-8")
            os.link(str(victim), str(root_hl / "events.db"))
            (root_hl / "pending" / "ev.json").write_text(
                json.dumps({"version": 1, "source": "pi_extension", "sessionKey": "hl1", "eventType": "turn_stop", "occurredAt": ts_to_iso(time.time())}),
                encoding="utf-8",
            )
            res_hl = consume_live_inbox(agent_lens_home=home_hl)
            self.assertFalse(res_hl["ok"])
            self.assertEqual(res_hl["error"], "unsafe_inbox_db")
            self.assertEqual(victim.read_text(encoding="utf-8"), "KEEP_INTACT")

            # 4. H7 + M4: Missing occurredAt -> stale; correlated requestId -> resolved; distinct sourceInstance separated
            home_h7 = base / "h_h7"
            pend_h7 = inbox_root(home_h7) / "pending"
            pend_h7.mkdir(parents=True, mode=0o700)
            now_ts = time.time()
            # Missing occurredAt on permission_request must NOT become recent/needs_input
            (pend_h7 / "01_no_ts.json").write_text(
                json.dumps({"version": 1, "source": "claude_hook", "sessionKey": "no-ts", "eventType": "permission_request"}),
                encoding="utf-8",
            )
            # Correlated requestId: ui_prompt_start + ui_prompt_end with same requestId -> resolved
            (pend_h7 / "02_req_start.json").write_text(
                json.dumps({
                    "version": 1, "source": "pi_extension", "sessionKey": "req-corr",
                    "eventType": "ui_prompt_start", "requestId": "req-42",
                    "occurredAt": ts_to_iso(now_ts - 1.0), "sourceSequence": 2,
                }),
                encoding="utf-8",
            )
            (pend_h7 / "03_req_end.json").write_text(
                json.dumps({
                    "version": 1, "source": "pi_extension", "sessionKey": "req-corr",
                    "eventType": "ui_prompt_end", "requestId": "req-42",
                    "occurredAt": ts_to_iso(now_ts - 2.0), "sourceSequence": 1,
                }),
                encoding="utf-8",
            )
            # Two distinct sourceInstance values sharing same raw sessionKey stay separated
            for inst in ("inst-alpha", "inst-beta"):
                (pend_h7 / f"04_{inst}.json").write_text(
                    json.dumps({
                        "version": 1, "source": "claude_hook", "sourceInstance": inst,
                        "sessionKey": "dup-sk", "eventType": "tool_start", "occurredAt": ts_to_iso(now_ts - 1.0),
                    }),
                    encoding="utf-8",
                )
            self.assertEqual(consume_live_inbox(agent_lens_home=home_h7)["ingested"], 5)
            obs_h7 = read_live_observations(agent_lens_home=home_h7, now_ts=now_ts)
            by_k = {s["sessionKey"]: s for s in obs_h7["sessions"]}
            self.assertEqual(by_k["claude:no-ts"]["freshness"], "stale")
            self.assertEqual(by_k["claude:no-ts"]["attention"], "review_required")
            self.assertEqual(by_k["claude:no-ts"]["execution"], "unknown")
            self.assertEqual(by_k["pi:req-corr"]["attention"], "none")
            self.assertIn("claude@inst-alpha:dup-sk", by_k)
            self.assertIn("claude@inst-beta:dup-sk", by_k)

    def test_r7_r8_h7_m5_round3_hardening(self) -> None:
        """R7 + R8 + H7 + M5 regressions: extended redaction, non-ASCII startIdentity, multibyte claim len, unrelated completions, exact PID match."""
        import sqlite3
        from unittest import mock

        from lens_data.process_utils import proc_matches_and_alive
        from lens_data.live_emit import _scrub
        from lens_data.observation import normalize_observation
        from lens_data.schema import scrub_sensitive_text, ts_to_iso

        # 1. R7: Multiline quoted password, escaped CLI whitespace, comma-containing assignment, numeric JSON password, composite shell-quoted fragments & partial token prefix
        r7_samples = [
            ('password="line1\nline2_secret"', "line2_secret"),
            ("password='single\nsecret_val'", "secret_val"),
            (r"cmd --password my\ secret\ tailval next", "tailval"),
            ("password=abc,def_secret next", "def_secret"),
            ('{"password": 987654321, "user": "alice"}', "987654321"),
            ('cmd --password "multi\nline_cli_sec" next', "line_cli_sec"),
            ("--password=abc,'TAIL_FRAG' next", "TAIL_FRAG"),
            (r"--password='prefix'\ TAIL_ESC next", "TAIL_ESC"),
            (r"cmd --password 'prefix'\ CLI_TAIL_ESC next", "CLI_TAIL_ESC"),
            ('password="sk-ant-1234567890abcdef\nMULTILINE_TAIL_SEC"', "MULTILINE_TAIL_SEC"),
            ("--password=abc{BRACE_TAIL} next", "BRACE_TAIL"),
            ("--password abc}CLOSE_BRACE_TAIL next", "CLOSE_BRACE_TAIL"),
            ("--password='abc'{QUOTED_BRACE_TAIL} next", "QUOTED_BRACE_TAIL"),
            ("--password=abc,]BRACKET_TAIL next", "BRACKET_TAIL"),
            ("--password=sk-ant-1234567890abcdef{TOKEN_BRACE_TAIL}", "TOKEN_BRACE_TAIL"),
            ("--password ghp_123456789012,]TOKEN_BRACKET_TAIL", "TOKEN_BRACKET_TAIL"),
            ('cmd "--password" ghp_123456789012,]QUOTED_FLAG_TAIL', "QUOTED_FLAG_TAIL"),
            ("cmd --password \\\n  ghp_123456789012,]CONT_LINE_TAIL", "CONT_LINE_TAIL"),
            ('cmd "--password"=\\\r\nDEMO_TAIL', "DEMO_TAIL"),
            ("cmd --pass\\\nword DEMO_TAIL", "DEMO_TAIL"),
            ('cmd --"password" ghp_123456789012,]TAIL', "TAIL"),
            ("cmd --pass\\\r\nword \\\r\n  CRLF_SPLIT_TAIL", "CRLF_SPLIT_TAIL"),
            ('cmd --"password=EMBEDDED_EQ_TAIL"', "EMBEDDED_EQ_TAIL"),
            ("bash -c 'cmd --password NESTED_SHELL_TAIL'", "NESTED_SHELL_TAIL"),
            ('sh -c \'cmd "--password"=\\\r\nNESTED_CRLF_TAIL\'', "NESTED_CRLF_TAIL"),
            ("cmd $'--password' ANSIC_FLAG_TAIL", "ANSIC_FLAG_TAIL"),
            ("cmd --password=<REDACTED_SECRET>SMUGGLED_TAIL", "SMUGGLED_TAIL"),
            ("API_KEY=\\\r\nENV_CRLF_TAIL cmd", "ENV_CRLF_TAIL"),
            ("password: \\\r\nCOLON_CRLF_TAIL", "COLON_CRLF_TAIL"),
            ('sh -c "cmd --password \\"prefix DEMO_TAIL\\""', "DEMO_TAIL"),
            ('{"message":"cmd --password \\"prefix DEMO_TAIL\\""}', "DEMO_TAIL"),
            ("cmd $'--pass\\x77ord' DEMO_TAIL", "DEMO_TAIL"),
            ("cmd $'--pass\\167ord' DEMO_TAIL", "DEMO_TAIL"),
            ("cmd $'--pass\\u0077ord' DEMO_TAIL", "DEMO_TAIL"),
            ("cmd --password 2>/dev/null DEMO_TAIL", "DEMO_TAIL"),
            ("cmd --password $(cat path)DEMO_TAIL", "DEMO_TAIL"),
            ("bash -c 'cmd --password '\\''prefix DEMO_TAIL'\\'''", "DEMO_TAIL"),
            ("bash -c $'cmd --pass\\x77ord DEMO_TAIL'", "DEMO_TAIL"),
            ("cmd $'\\x2d\\x2dpassword' DEMO_TAIL", "DEMO_TAIL"),
            ("cmd $'\\055\\055password' DEMO_TAIL", "DEMO_TAIL"),
            ("cmd --password <<< data DEMO_TAIL", "DEMO_TAIL"),
            ('echo >"$(cmd --password DEMO_TAIL)"', "DEMO_TAIL"),
            ("echo ${v:-$(cmd --password DEMO_TAIL)}", "DEMO_TAIL"),
            ('{"message": "cmd --password DEMO_TAIL"}', "DEMO_TAIL"),
            ('{"message": "cmd --pass\\\\\\nword DEMO_TAIL"}', "DEMO_TAIL"),
            ('echo "$(cmd --password "DEMO_TAIL")"', "DEMO_TAIL"),
            ('echo "$(cmd "--password" DEMO_TAIL)"', "DEMO_TAIL"),
            ("cmd --password < <(echo data) DEMO_TAIL", "DEMO_TAIL"),
            ('sh -c "cmd --pass""word DEMO_TAIL"', "DEMO_TAIL"),
            ('{"message": "--password=DEMO_TAIL", "ok": true}', "DEMO_TAIL"),
            ('{"message": "cmd --password=DEMO_TAIL", "ok": true}', "DEMO_TAIL"),
            ('{"url": "https://h?password=DEMO_TAIL", "ok": true}', "DEMO_TAIL"),
            ('{"note": "password: DEMO_TAIL", "ok": true}', "DEMO_TAIL"),
        ]
        for raw_txt, leaked in r7_samples:
            sc_emit = _scrub(raw_txt)
            sc_schema = scrub_sensitive_text(raw_txt)
            self.assertEqual(sc_emit, sc_schema, f"Scrubber parity mismatch on {raw_txt!r}")
            self.assertEqual(_scrub(sc_emit), sc_emit, f"Scrubber not idempotent on {raw_txt!r}")
            self.assertNotIn(leaked, sc_emit, f"live_emit._scrub leaked {leaked!r} from {raw_txt!r}")
            self.assertNotIn(leaked, sc_schema, f"schema.scrub_sensitive_text leaked {leaked!r} from {raw_txt!r}")
            ev_built = build_event_from_hook_payload(
                source="claude_hook", event_type="tool_start",
                raw_input={"session_id": "s-r7", "command": raw_txt, "summary": raw_txt},
            )
            self.assertNotIn(leaked, ev_built["command"])
            self.assertNotIn(leaked, ev_built["summary"])
            norm_ev, norm_err = normalize_observation({
                "version": 1, "source": "claude_hook", "sessionKey": "s-r7",
                "eventType": "tool_start", "command": raw_txt, "summary": raw_txt,
            })
            self.assertEqual(norm_err, "")
            assert norm_ev is not None
            self.assertNotIn(leaked, norm_ev["command"])
            self.assertNotIn(leaked, norm_ev["summary"])

        # R7 JSON preservation across repeated passes, multi-char upper() crash safety (\cß), & O(N) 64 KiB PEM
        for raw_j in (
            '{"message":"cmd --password \\"prefix DEMO_TAIL\\""}',
            '{"message": "cmd --password DEMO_TAIL"}',
            '{"message": "cmd --pass\\\\\\nword DEMO_TAIL"}',
            '{"message": "--password=DEMO_TAIL", "ok": true}',
            '{"message": "cmd --password=DEMO_TAIL", "ok": true}',
            '{"url": "https://h?password=DEMO_TAIL", "ok": true}',
            '{"note": "password: DEMO_TAIL", "ok": true}',
        ):
            p1_j = scrub_sensitive_text(raw_j)
            p2_j = scrub_sensitive_text(p1_j)
            self.assertEqual(p1_j, p2_j, f"JSON scrubbing not idempotent for {raw_j!r}")
            parsed_j = json.loads(p2_j)
            self.assertNotIn("DEMO_TAIL", json.dumps(parsed_j))
            if '"ok": true' in raw_j:
                self.assertIs(parsed_j.get("ok"), True)
        # Non-ASCII \cß MUST NOT raise TypeError in ANSI-C decoder
        ev_beta = build_event_from_hook_payload(
            source="claude_hook", event_type="tool_start",
            raw_input={"session_id": "s-beta", "command": "cmd $'--pass\\cßord' DEMO_TAIL"},
        )
        self.assertEqual(ev_beta["source"], "claude_hook")
        unterm_pem = "-----BEGIN PRIVATE KEY-----\n" * 2400
        t0_pem = time.perf_counter()
        ev_pem = build_event_from_hook_payload(
            source="claude_hook", event_type="tool_start",
            raw_input={"session_id": "s-pem", "command": unterm_pem, "summary": unterm_pem},
        )
        self.assertLess((time.perf_counter() - t0_pem) * 1000.0, 250.0, "Emitter must scale linearly O(N) on repeated unterminated PEM headers")
        self.assertEqual(ev_pem["source"], "claude_hook")

        # 2. R8: Non-ASCII digit ('²') in startIdentity rejected at normalization AND harmless in DB projection
        norm_bad, err_bad = normalize_observation({
            "version": 1, "source": "claude_hook", "sessionKey": "s-bad-pid",
            "eventType": "tool_start",
            "process": {"pid": os.getpid(), "startIdentity": "²", "bootIdentity": "boot-1"},
        })
        self.assertIsNone(norm_bad)
        self.assertEqual(err_bad, "invalid_process_start_identity")

        # 3. M5: Exact zero-tolerance start identity match when require_start_match=True
        with mock.patch("lens_data.process_utils.get_proc_start_us", return_value=10_000_000):
            self.assertTrue(proc_matches_and_alive(os.getpid(), 10_000_000, is_pid_alive_fn=lambda _p: True, require_start_match=True))
            self.assertFalse(proc_matches_and_alive(os.getpid(), 11_000_000, is_pid_alive_fn=lambda _p: True, require_start_match=True))

        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            pend = inbox_root(home) / "pending"
            pend.mkdir(parents=True, mode=0o700)
            now_ts = float(int(time.time()))

            # 4. R8: Multibyte UTF-8 source filename (242 bytes <= 255) hashes cleanly so claim filename never hits ENAMETOOLONG
            mb_name = ("测" * 79) + ".json"  # 79*3 + 5 = 242 UTF-8 bytes
            self.assertLessEqual(len(mb_name.encode("utf-8")), 255)
            (pend / mb_name).write_text(
                json.dumps({
                    "version": 1, "source": "pi_extension", "sessionKey": "mb-ok",
                    "eventType": "tool_start", "occurredAt": ts_to_iso(now_ts),
                }),
                encoding="utf-8",
            )

            # 5. H7: Unrelated tool_end / other-requestId / anonymous ui_prompt_end MUST NOT suppress open permission_request
            # Including named request `anon:123` vs anonymous end, and >12 newer unrelated events
            h7_events = [
                ("01_open_perm.json", {
                    "version": 1, "source": "claude_hook", "sessionKey": "open-perm",
                    "eventType": "permission_request", "requestId": "req-open",
                    "occurredAt": ts_to_iso(now_ts - 25.0), "sourceSequence": 1,
                }),
                ("02_unrelated_tool_end.json", {
                    "version": 1, "source": "claude_hook", "sessionKey": "open-perm",
                    "eventType": "tool_end",
                    "occurredAt": ts_to_iso(now_ts - 23.0), "sourceSequence": 2,
                }),
                ("03_other_req_end.json", {
                    "version": 1, "source": "claude_hook", "sessionKey": "open-perm",
                    "eventType": "ui_prompt_end", "requestId": "req-other",
                    "occurredAt": ts_to_iso(now_ts - 22.0), "sourceSequence": 3,
                }),
                ("04_anon_prompt_end.json", {
                    "version": 1, "source": "claude_hook", "sessionKey": "open-perm",
                    "eventType": "ui_prompt_end",
                    "occurredAt": ts_to_iso(now_ts - 21.0), "sourceSequence": 4,
                }),
                ("05_anon_named_start.json", {
                    "version": 1, "source": "claude_hook", "sessionKey": "anon-ns",
                    "eventType": "permission_request", "requestId": "anon:123",
                    "occurredAt": ts_to_iso(now_ts - 10.0), "sourceSequence": 1,
                }),
                ("06_anon_named_unrelated_end.json", {
                    "version": 1, "source": "claude_hook", "sessionKey": "anon-ns",
                    "eventType": "ui_prompt_end",
                    "occurredAt": ts_to_iso(now_ts - 5.0), "sourceSequence": 2,
                }),
            ]
            # Add 15 newer unrelated tool_end events after `req-open` (exceeding old 12-event bucket cap!)
            for idx_ev in range(15):
                h7_events.append((
                    f"10_extra_{idx_ev:02d}.json",
                    {
                        "version": 1, "source": "claude_hook", "sessionKey": "open-perm",
                        "eventType": "tool_end",
                        "toolCallId": f"call-extra-{idx_ev:02d}",
                        "occurredAt": ts_to_iso(now_ts - 18.0 + idx_ev),
                        "sourceSequence": 10 + idx_ev,
                    },
                ))
            for fname, payload in h7_events:
                (pend / fname).write_text(json.dumps(payload), encoding="utf-8")

            c_res = consume_live_inbox(agent_lens_home=home)
            self.assertTrue(c_res["ok"])
            self.assertEqual(c_res["ingested"], 1 + len(h7_events))

            # Inject a pre-existing legacy DB row with non-ASCII '²' pid_start -> projection MUST NOT raise ValueError
            dbp = inbox_root(home) / "events.db"
            conn = sqlite3.connect(str(dbp))
            conn.execute("UPDATE live_observations SET pid = ?, pid_start = ?, boot_id = ? WHERE session_key = 'pi:mb-ok'", (os.getpid(), "²", "boot-x"))
            conn.commit()
            conn.close()

            # Inject 410 newer unrelated tool_end events into events.db (> global LIMIT 400!) -> open prompt MUST STILL surface!
            # Also inject 3 old permission_denied + 1 anonymous tool_end + 405 newer tool_start on `no-false-streak` -> streak MUST be 0 (not loop_risk!)
            conn = sqlite3.connect(str(dbp))
            conn.executemany(
                """INSERT INTO live_observations (
                    observation_id, source, source_instance, session_key, event_type,
                    occurred_at, occurred_ts, received_at, received_ts, source_sequence,
                    request_id, tool_call_id, turn_id, pid, pid_start, boot_id,
                    cwd, workspace_id, evidence_ref, tool, summary, command, command_truncated
                ) VALUES (?, 'claude_hook', 'claude_hook', 'claude:open-perm', 'tool_end', ?, ?, ?, ?, ?, '', ?, '', NULL, '', '', '', '', '', 'Read', 'ok', '', 0)""",
                [
                    (f"obs_bulk_{i:04d}", ts_to_iso(now_ts - 2.0 + i * 0.001), now_ts - 2.0 + i * 0.001, ts_to_iso(now_ts), now_ts, 100 + i, f"call_bulk_{i}")
                    for i in range(410)
                ],
            )
            streak_rows = [
                (f"obs_pd_{i}", "permission_denied", now_ts - 50.0 + i, 1 + i) for i in range(3)
            ] + [
                ("obs_pd_reset", "tool_end", now_ts - 40.0, 10),
            ] + [
                (f"obs_ts_{i:04d}", "tool_start", now_ts - 1.0 + i * 0.001, 20 + i) for i in range(405)
            ]
            conn.executemany(
                """INSERT INTO live_observations (
                    observation_id, source, source_instance, session_key, event_type,
                    occurred_at, occurred_ts, received_at, received_ts, source_sequence,
                    request_id, tool_call_id, turn_id, pid, pid_start, boot_id,
                    cwd, workspace_id, evidence_ref, tool, summary, command, command_truncated
                ) VALUES (?, 'claude_hook', 'claude_hook', 'claude:no-false-streak', ?, ?, ?, ?, ?, ?, '', '', '', NULL, '', '', '', '', '', 'Read', 'step', '', 0)""",
                [(oid, et, ts_to_iso(ts), ts, ts_to_iso(now_ts), now_ts, seq) for oid, et, ts, seq in streak_rows],
            )
            # Cross-session displacement: Session `displaced-ok` had 3 denials + tool_end, then another session pushes it out of global LIMIT 400 -> MUST NOT resurrect as failed!
            disp_rows = [
                (f"obs_disp_pd_{i}", "permission_denied", now_ts - 90.0 + i, 1 + i) for i in range(3)
            ] + [
                ("obs_disp_end", "tool_end", now_ts - 80.0, 10),
            ]
            conn.executemany(
                """INSERT INTO live_observations (
                    observation_id, source, source_instance, session_key, event_type,
                    occurred_at, occurred_ts, received_at, received_ts, source_sequence,
                    request_id, tool_call_id, turn_id, pid, pid_start, boot_id,
                    cwd, workspace_id, evidence_ref, tool, summary, command, command_truncated
                ) VALUES (?, 'claude_hook', 'claude_hook', 'claude:displaced-ok', ?, ?, ?, ?, ?, ?, '', '', '', NULL, '', '', '', '', '', 'Read', 'step', '', 0)""",
                [(oid, et, ts_to_iso(ts), ts, ts_to_iso(now_ts), now_ts, seq) for oid, et, ts, seq in disp_rows],
            )
            # H7: Reused requestId across turns (`r -> tool_end r -> turn_stop -> r`), within same turn, AND delayed cross-turn closure (`t1` after `t2`) MUST stay open
            reuse_rows = [
                ("obs_reuse_1", "claude:reuse-xturn", "permission_request", now_ts - 8.0, 1, "r", ""),
                ("obs_reuse_2", "claude:reuse-xturn", "tool_end", now_ts - 7.0, 2, "r", ""),
                ("obs_reuse_3", "claude:reuse-xturn", "turn_stop", now_ts - 6.0, 3, "", ""),
                ("obs_reuse_4", "claude:reuse-xturn", "permission_request", now_ts - 1.0, 4, "r", ""),
                ("obs_reuse_s1", "claude:reuse-same", "permission_request", now_ts - 8.0, 1, "r", ""),
                ("obs_reuse_s2", "claude:reuse-same", "ui_prompt_end", now_ts - 7.0, 2, "r", ""),
                ("obs_reuse_s3", "claude:reuse-same", "tool_end", now_ts - 6.0, 3, "r", ""),
                ("obs_reuse_s4", "claude:reuse-same", "permission_request", now_ts - 1.0, 4, "r", ""),
                ("obs_delay_1", "claude:delay-turn", "permission_request", now_ts - 8.0, 1, "r", "t1"),
                ("obs_delay_2", "claude:delay-turn", "turn_stop", now_ts - 7.0, 2, "", "t1"),
                ("obs_delay_3", "claude:delay-turn", "permission_request", now_ts - 2.0, 3, "r", "t2"),
                ("obs_delay_4", "claude:delay-turn", "tool_end", now_ts - 1.0, 4, "r", "t1"),
            ]
            conn.executemany(
                """INSERT INTO live_observations (
                    observation_id, source, source_instance, session_key, event_type,
                    occurred_at, occurred_ts, received_at, received_ts, source_sequence,
                    request_id, tool_call_id, turn_id, pid, pid_start, boot_id,
                    cwd, workspace_id, evidence_ref, tool, summary, command, command_truncated
                ) VALUES (?, 'claude_hook', 'claude_hook', ?, ?, ?, ?, ?, ?, ?, ?, '', ?, NULL, '', '', '', '', '', 'Bash', 'prompt', '', 0)""",
                [(oid, sk, et, ts_to_iso(ts), ts, ts_to_iso(now_ts), now_ts, seq, rid, tid) for oid, sk, et, ts, seq, rid, tid in reuse_rows],
            )
            conn.commit()
            conn.close()

            obs = read_live_observations(agent_lens_home=home, now_ts=now_ts)
            self.assertTrue(obs["ok"])
            by_k = {s["sessionKey"]: s for s in obs["sessions"]}
            self.assertIn("pi:mb-ok", by_k)
            self.assertEqual(by_k["claude:open-perm"]["attention"], "needs_input")
            self.assertEqual(by_k["claude:open-perm"]["execution"], "paused")
            self.assertEqual(by_k["claude:anon-ns"]["attention"], "needs_input")
            self.assertEqual(by_k["claude:anon-ns"]["execution"], "paused")
            self.assertEqual(by_k["claude:no-false-streak"]["attention"], "none")
            self.assertEqual(by_k["claude:no-false-streak"]["execution"], "working")
            self.assertEqual(by_k["claude:no-false-streak"]["failStreak"], 0)
            self.assertNotIn("claude:displaced-ok", by_k, "Displaced closed-prompt session MUST NOT resurrect stale permission_denied as failure")
            self.assertEqual(by_k["claude:reuse-xturn"]["attention"], "needs_input")
            self.assertEqual(by_k["claude:reuse-xturn"]["execution"], "paused")
            self.assertEqual(by_k["claude:reuse-same"]["attention"], "needs_input")
            self.assertEqual(by_k["claude:reuse-same"]["execution"], "paused")
            self.assertEqual(by_k["claude:delay-turn"]["attention"], "needs_input")
            self.assertEqual(by_k["claude:delay-turn"]["execution"], "paused")

            # H7 complete hook emitter -> derived observationId (shared timestamp, omitted observationId) -> SQLite projection
            for spell in ("turnId", "turn_id"):
                sk_e = f"emit-{spell}"
                em_seq = [
                    build_event_from_hook_payload(source="claude_hook", event_type="permission_request", raw_input={"session_id": sk_e, "request_id": "r", spell: "t1", "sourceSequence": 1}),
                    build_event_from_hook_payload(source="claude_hook", event_type="turn_stop", raw_input={"session_id": sk_e, spell: "t1", "sourceSequence": 2}),
                    build_event_from_hook_payload(source="claude_hook", event_type="permission_request", raw_input={"session_id": sk_e, "request_id": "r", spell: "t2", "sourceSequence": 3}),
                    build_event_from_hook_payload(source="claude_hook", event_type="tool_end", raw_input={"session_id": sk_e, "request_id": "r", spell: "t1", "sourceSequence": 4}),
                ]
                for idx_em, ev_em in enumerate(em_seq):
                    self.assertIn(ev_em["turnId"], ("t1", "t2"))
                    ev_em.pop("observationId", None)
                    ev_em["occurredAt"] = ts_to_iso(now_ts - 1.0)
                    (pend / f"h7_{spell}_{idx_em}.json").write_text(json.dumps(ev_em), encoding="utf-8")
            c_h7_em = consume_live_inbox(agent_lens_home=home)
            self.assertEqual(c_h7_em["ingested"], 8)
            obs_em = read_live_observations(agent_lens_home=home, now_ts=now_ts)
            by_k_em = {s["sessionKey"]: s for s in obs_em["sessions"]}
            for spell in ("turnId", "turn_id"):
                self.assertEqual(by_k_em[f"claude:emit-{spell}"]["attention"], "needs_input")
                self.assertEqual(by_k_em[f"claude:emit-{spell}"]["execution"], "paused")

            # R12 H7: Long turnId & requestId (121 chars & 301 chars) preserve distinct identities through emitter + SQLite
            for id_len in (120, 300):
                t_a = ("t" * id_len) + "1"
                t_b = ("t" * id_len) + "2"
                sk_long = f"long-turn-{id_len}"
                long_evs = [
                    build_event_from_hook_payload(source="codex_hook", event_type="permission_request", raw_input={"session_id": sk_long, "turn_id": t_a, "command": "echo a"}),
                    build_event_from_hook_payload(source="codex_hook", event_type="permission_request", raw_input={"session_id": sk_long, "turn_id": t_b, "command": "echo b"}),
                    build_event_from_hook_payload(source="codex_hook", event_type="tool_end", raw_input={"session_id": sk_long, "turn_id": t_a}),
                ]
                self.assertNotEqual(long_evs[0]["turnId"], long_evs[1]["turnId"])
                self.assertLessEqual(len(long_evs[0]["turnId"]), 160)
                self.assertLessEqual(len(long_evs[1]["turnId"]), 160)
                for idx_l, ev_l in enumerate(long_evs):
                    ev_l.pop("observationId", None)
                    ev_l["occurredAt"] = ts_to_iso(now_ts - 2.0 if ev_l["eventType"] == "permission_request" else now_ts - 1.0)
                    (pend / f"h7_long_{id_len}_{idx_l}.json").write_text(json.dumps(ev_l), encoding="utf-8")
            c_long = consume_live_inbox(agent_lens_home=home)
            self.assertEqual(c_long["ingested"], 6)
            obs_long = read_live_observations(agent_lens_home=home, now_ts=now_ts)
            by_k_long = {s["sessionKey"]: s for s in obs_long["sessions"]}
            for id_len in (120, 300):
                self.assertEqual(by_k_long[f"codex:long-turn-{id_len}"]["attention"], "needs_input")
                self.assertEqual(by_k_long[f"codex:long-turn-{id_len}"]["execution"], "paused")

            # R13 H7: Cross-path correlation (hook-emitted open + directly normalized close) for >160-char & spaced turn/request IDs
            xp_home = pathlib.Path(td) / "h_xp_r13"
            xp_pend = inbox_root(xp_home) / "pending"
            xp_pend.mkdir(parents=True, mode=0o700)
            for xp_kind in ("turn", "request"):
                for xp_raw in ("q" * 160 + "1", "q" * 300 + "1", "spaced id " + "z" * 180):
                    sk_xp = f"xp-{xp_kind}-{len(xp_raw)}"
                    if xp_kind == "turn":
                        ev_xo = build_event_from_hook_payload(
                            source="codex_hook", event_type="permission_request",
                            raw_input={"session_id": sk_xp, "request_id": "req-xp", "turn_id": xp_raw, "command": "echo hi"},
                        )
                        ev_xc = {
                            "version": 1, "source": "codex_hook", "sessionKey": sk_xp,
                            "eventType": "tool_end", "requestId": "req-xp", "turnId": xp_raw,
                            "occurredAt": ts_to_iso(now_ts - 1.0),
                        }
                    else:
                        ev_xo = build_event_from_hook_payload(
                            source="codex_hook", event_type="permission_request",
                            raw_input={"session_id": sk_xp, "request_id": xp_raw, "command": "echo hi"},
                        )
                        ev_xc = {
                            "version": 1, "source": "codex_hook", "sessionKey": sk_xp,
                            "eventType": "tool_end", "requestId": xp_raw,
                            "occurredAt": ts_to_iso(now_ts - 1.0),
                        }
                    ev_xo["occurredAt"] = ts_to_iso(now_ts - 2.0)
                    (xp_pend / f"xp_01_{sk_xp}.json").write_text(json.dumps(ev_xo), encoding="utf-8")
                    (xp_pend / f"xp_02_{sk_xp}.json").write_text(json.dumps(ev_xc), encoding="utf-8")
            c_xp = consume_live_inbox(agent_lens_home=xp_home)
            self.assertEqual(c_xp["ingested"], 12)
            by_k_xp = {s["sessionKey"]: s for s in read_live_observations(agent_lens_home=xp_home, now_ts=now_ts)["sessions"]}
            for xp_kind in ("turn", "request"):
                for xp_len in (161, 301, 190):
                    self.assertEqual(by_k_xp[f"codex:xp-{xp_kind}-{xp_len}"]["attention"], "none")

            # R14/R15 H7: Scrubbed identifiers (RFC 5737 IPv4 + >160 chars) & truncation-boundary IDs canonicalize
            # idempotently across hook & direct paths in both directions without false cross-ID collisions
            from lens_data.live_emit import _bound_id
            from lens_data.observation import _clean_id

            ip_id = "203.0.113.1-" + ("x" * 170)
            ip_id_other = "203.0.113.2-" + ("x" * 170)
            boundary_ids = [
                ("b-ip-1", ("x" * 134) + "192.0.2.1111" + ("b" * 40)),
                ("b-ip-2", ("x" * 134) + "192.0.2.1000" + ("x" * 40)),
                ("b-sk-1", ("a" * 130) + "sk-1234567890:foo" + ("z" * 20)),
                ("b-ip-3", ip_id),
                ("b-ip-4", ip_id_other),
            ]
            seen_bound = set()
            for _, bid_raw in boundary_ids:
                for pfx in ("", "sess-", "req-", "turn-", "call-"):
                    em_id = _bound_id(bid_raw, pfx)
                    nm_id = _clean_id(bid_raw, pfx)
                    self.assertEqual(em_id, nm_id)
                    self.assertEqual(_clean_id(em_id, pfx), em_id)
                    self.assertEqual(_bound_id(nm_id, pfx), nm_id)
                    self.assertLessEqual(len(em_id), 160)
                    self.assertNotIn("192.0.2.1", em_id)
                    self.assertNotIn("203.0.113.", em_id)
                seen_bound.add(_bound_id(bid_raw, "req-"))
            self.assertEqual(len(seen_bound), len(boundary_ids))

            for ip_src in ("claude_hook", "codex_hook"):
                for ip_kind in ("turn", "request"):
                    for ip_dir in ("hook_open", "direct_open"):
                        sk_ip = f"ip-{ip_src}-{ip_kind}-{ip_dir}"
                        ev_h = build_event_from_hook_payload(
                            source=ip_src,
                            event_type="permission_request" if ip_dir == "hook_open" else "tool_end",
                            raw_input={
                                "session_id": sk_ip,
                                "request_id": ip_id if ip_kind == "request" else "r-ip",
                                **({"turn_id": ip_id} if ip_kind == "turn" else {}),
                            },
                        )
                        ev_d = {
                            "version": 1, "source": ip_src, "sessionKey": sk_ip,
                            "eventType": "tool_end" if ip_dir == "hook_open" else "permission_request",
                            "requestId": ip_id if ip_kind == "request" else "r-ip",
                            **({"turnId": ip_id} if ip_kind == "turn" else {}),
                        }
                        if ip_dir == "hook_open":
                            ev_h["occurredAt"] = ts_to_iso(now_ts - 2.0)
                            ev_d["occurredAt"] = ts_to_iso(now_ts - 1.0)
                        else:
                            ev_d["occurredAt"] = ts_to_iso(now_ts - 2.0)
                            ev_h["occurredAt"] = ts_to_iso(now_ts - 1.0)
                        (xp_pend / f"ip_01_{sk_ip}.json").write_text(json.dumps(ev_h), encoding="utf-8")
                        (xp_pend / f"ip_02_{sk_ip}.json").write_text(json.dumps(ev_d), encoding="utf-8")
            # Boundary-truncation ID correlates across hook & direct paths, while distinct IPv4 IDs do NOT falsely close each other
            b_ip_id = ("x" * 134) + "192.0.2.1111" + ("b" * 40)
            ev_bh_open = build_event_from_hook_payload(
                source="codex_hook", event_type="permission_request",
                raw_input={"session_id": "ip-boundary-match", "request_id": b_ip_id},
            )
            ev_bh_open["occurredAt"] = ts_to_iso(now_ts - 2.0)
            ev_bd_close = {
                "version": 1, "source": "codex_hook", "sessionKey": "ip-boundary-match",
                "eventType": "tool_end", "requestId": b_ip_id, "occurredAt": ts_to_iso(now_ts - 1.0),
            }
            ev_neg_open = build_event_from_hook_payload(
                source="codex_hook", event_type="permission_request",
                raw_input={"session_id": "ip-neg-distinct", "request_id": ip_id},
            )
            ev_neg_open["occurredAt"] = ts_to_iso(now_ts - 2.0)
            ev_neg_close = {
                "version": 1, "source": "codex_hook", "sessionKey": "ip-neg-distinct",
                "eventType": "tool_end", "requestId": ip_id_other, "occurredAt": ts_to_iso(now_ts - 1.0),
            }
            for fname_b, payload_b in (
                ("ip_b_01.json", ev_bh_open),
                ("ip_b_02.json", ev_bd_close),
                ("ip_neg_01.json", ev_neg_open),
                ("ip_neg_02.json", ev_neg_close),
            ):
                (xp_pend / fname_b).write_text(json.dumps(payload_b), encoding="utf-8")
            self.assertEqual(consume_live_inbox(agent_lens_home=xp_home)["ingested"], 20)
            by_k_ip = {s["sessionKey"]: s for s in read_live_observations(agent_lens_home=xp_home, now_ts=now_ts)["sessions"]}
            for ip_src in ("claude_hook", "codex_hook"):
                prov = "claude" if ip_src == "claude_hook" else "codex"
                for ip_kind in ("turn", "request"):
                    for ip_dir in ("hook_open", "direct_open"):
                        self.assertEqual(by_k_ip[f"{prov}:ip-{ip_src}-{ip_kind}-{ip_dir}"]["attention"], "none")
            self.assertEqual(by_k_ip["codex:ip-boundary-match"]["attention"], "none")
            self.assertEqual(by_k_ip["codex:ip-neg-distinct"]["attention"], "needs_input")

            # R12 R7: Mixed quoted/unquoted shell words, deep nested subst (incl. 1100-deep balanced & unterminated),
            # escaped-quote JSON, compact JSON preservation, Pass 1 & Pass 2 idempotency, and SQLite persistence
            from lens_data.live_emit import _scrub
            from lens_data.schema import scrub_sensitive_text

            r12_r7_cases = [
                'sh -c "cmd --password "DEMO_TAIL',
                'sh -c "cmd --pass"word\\ DEMO_TAIL',
                'echo "$(echo "$(echo "$(cmd --password DEMO_TAIL)")")"',
                'echo "$(echo "$(echo "$(echo "$(echo "$(cmd --password DEMO_TAIL)")")")")"',
                'echo "$(bash -c "cmd --password \\"foo DEMO_TAIL\\"")"',
                'sh -c "cmd --password prefix""DEMO_TAIL"',
                'sh -c cmd\\ --password\\ DEMO_TAIL',
                "cmd $\\\n'--pass\\x77ord' DEMO_TAIL",
                'cmd --password=\\"abc\\"DEMO_TAIL',
                'cmd --password=\\"foo\\"\\"DEMO_TAIL\\"',
                '{"note": "password: \\"foo DEMO_TAIL\\"", "ok": true}',
                '{"message": "--password=DEMO_TAIL","ok": true}',
                '{"message": "cmd --password=DEMO_TAIL","ok": true}',
                '{"password": ["DEMO_TAIL"], "ok": true}',
                '{"password": "DEMO_TAIL", "password": "<REDACTED_SECRET>", "ok": true}',
                '{"message": "cmd --password DEMO_TAIL", "message": "ok", "ok": true}',
                '{"message": "cmd --password=DEMO_TAIL", "ok": 1e999}',
                '{"password": ["DEMO_TAIL"], "ok": 1e999}',
                '{"password": ["DEMO_TAIL"], "ok": 1e999, "__BACKREAD_JSON_NUM_0__": true}',
                '{"pass\\u0077ord": "DEMO_TAIL", "ok": 1e999}',
                '{"message": "cmd --password DEMO_TAIL", "ok": "\\ud800"}',
                '{"a":{"pass\\u0077ord":"DEMO_TAIL"}',
                '{"a":{"pass\\u0077ord":["DEMO_TAIL"',
                '{"pass\\u0077ord":"DEMO_TAIL',
                '{"password":[null,"DEMO_TAIL"]',
                '{"password":[{"value":"DEMO_TAIL"}]',
                '{"password":{"value":"DEMO_TAIL"}',
                '{"password":{"value":"DEMO_TAIL"]}',
                '{"password":[} "token":"DEMO_TAIL"}',
                '{"password":123DEMO_TAIL}',
                '{"password":-DEMO_TAIL}',
                '{"password":"foo"DEMO_TAIL}',
                '{"password":{"DEMO_TAIL"}',
                '{"password":{"value":"a"}"DEMO_TAIL"}',
                '{"password":[1,2]DEMO_TAIL}',
                'payload: {"message": "--password=DEMO_TAIL","ok": true}',
                'payload: {"message": "cmd --password=DEMO_TAIL","ok": true}',
                'payload: {"pass\\u0077ord": "DEMO_TAIL", "ok": true}',
                'curl --data=\'{"password":["DEMO_TAIL"]}\'',
                'curl --data=\'{"pass\\u0077ord":"DEMO_TAIL"}\'',
                'curl --data=\'{"ok":true}\'"$(cmd --password DEMO_TAIL)"',
                'curl --data=\'{"password":"DEMO_TAIL"}\'"$(cmd --password DEMO_TAIL)"',
                'curl --data=\'{"ok":true}\'\'cmd --pass\'"word DEMO_TAIL" ',
                'curl --data="{\\"password\\":\\"DEMO_TAIL"',
                'curl --data=\'{"ok":true}\'"{\\"pass\\u0077ord\\":\\"DEMO_TAIL"',
                'curl --data="{\\"pass\\u0077ord\\":\\"DEMO_TAIL"\'{"ok":true}\'',
                'curl -d "{\\"password\\":\\"DEMO_TAIL"',
                'curl -d \'{"message":"sh -c \\"cmd --password \\"DEMO_TAIL","ok":true}\'',
                'curl -d "{\\"message\\": \\"--password=DEMO_TAIL\\",\\"ok\\": true}" https://api.example.com',
                'curl -d "{\\"message\\":\\"password=\\\\\\"foo DEMO_TAIL\\\\\\"\\",\\"ok\\":true}"',
                'curl -d "{\\"message\\":\\"echo $(cmd --password DEMO_TAIL)\\",\\"ok\\":true}"',
                "cmd $\\\n'\\x2d\\x2dpassword' DEMO_TAIL",
                'echo >"$(cmd $\\\n\'\\x2d\\x2dpassword\' DEMO_TAIL)"',
                'log --password=\\"foo DEMO_TAIL\\" end',
                'echo ' + '"$(echo ' * 1100 + 'cmd --password DEMO_TAIL' + ')"' * 1100,
                'echo ' + '"$(' * 1100 + 'cmd --password DEMO_TAIL',
                '{"a":' * 1100 + '"password=DEMO_TAIL"' + '}' * 1100,
                '[' * 1100 + '{"pass\\u0077ord":"DEMO_TAIL"}' + ']' * 1100,
                '[' * 1100 + '{"password":["DEMO_TAIL"]}',
            ]
            for idx_r7, raw_r7 in enumerate(r12_r7_cases):
                s_p1 = scrub_sensitive_text(raw_r7)
                e_p1 = _scrub(raw_r7)
                s_p2 = scrub_sensitive_text(s_p1)
                self.assertEqual(s_p1, e_p1, f"R12 R7 parity mismatch on case {idx_r7}")
                self.assertNotIn("DEMO_TAIL", s_p1, f"R12 R7 Pass 1 leaked on case {idx_r7}: {s_p1[:160]!r}")
                self.assertEqual(s_p2, s_p1, f"R12 R7 idempotency failed on case {idx_r7}")
                if "1e999" in raw_r7:
                    self.assertNotIn("Infinity", s_p1)
                    if "__BACKREAD_JSON_NUM_0__" in raw_r7:
                        self.assertTrue(json.loads(s_p1).get("__BACKREAD_JSON_NUM_0__"))
                if raw_r7.startswith("{") and raw_r7.endswith("}") and raw_r7.count("{") == raw_r7.count("}") and len(raw_r7) < 500 and "1e999" not in raw_r7 and '"ok"' in raw_r7:
                    parsed_j = json.loads(s_p1)
                    self.assertTrue(parsed_j.get("ok"))
                    s_p1.encode("utf-8")
                ev_r7 = build_event_from_hook_payload(
                    source="claude_hook",
                    event_type="permission_request",
                    raw_input={"session_id": f"r12-r7-{idx_r7}", "command": raw_r7, "summary": raw_r7},
                )
                self.assertNotIn("DEMO_TAIL", json.dumps(ev_r7))
                (pend / f"r12_r7_{idx_r7:02d}.json").write_text(json.dumps(ev_r7), encoding="utf-8")
            # R15 R7 mismatched-closer termination & O(N) linearity guard (must never hang on `{"password":[}`)
            for bad_mismatch in ('{"password":[}', '{"password":' + ('[' * 2048) + '}'):
                t0_mm = time.perf_counter()
                mm_s = scrub_sensitive_text(bad_mismatch)
                mm_e = _scrub(bad_mismatch)
                self.assertEqual(mm_s, mm_e)
                self.assertEqual(scrub_sensitive_text(mm_s), mm_s)
                self.assertLess((time.perf_counter() - t0_mm) * 1000.0, 150.0)
            # R14 R7 O(N) linearity guards: `\t` prefix exercises all 12,799 monotonic cursor range checks, and 4K overflow literals stay linear
            rep_subst_64k = 'echo "\\t' + ('$(cmd --password X) ' * 3200) + '"'
            t0_rep = time.perf_counter()
            rep_out = scrub_sensitive_text(rep_subst_64k)
            self.assertNotIn("password X", rep_out)
            self.assertEqual(rep_out.count("<REDACTED_SECRET>"), 3200)
            self.assertLess((time.perf_counter() - t0_rep) * 1000.0, 500.0)
            ov_4k = '{"password":"DEMO_TAIL","nums":[' + ",".join(["1e999"] * 4096) + "]}"
            t0_ov = time.perf_counter()
            ov_out = scrub_sensitive_text(ov_4k)
            self.assertNotIn("DEMO_TAIL", ov_out)
            self.assertNotIn("Infinity", ov_out)
            self.assertLess((time.perf_counter() - t0_ov) * 1000.0, 200.0)
            c_r7 = consume_live_inbox(agent_lens_home=home)
            self.assertEqual(c_r7["ingested"], len(r12_r7_cases))
            self.assertNotIn("DEMO_TAIL", json.dumps(read_live_observations(agent_lens_home=home, now_ts=now_ts)))

    def test_p0_1_p0_2_p0_3_cookie_curl_unterminated_pem_linear_tokens_and_ast_parity(self) -> None:
        """P0-1/P0-2/P0-3 regressions: Cookie headers, curl auth flags, fail-closed PEM, O(N) known tokens, AST parity."""
        import ast
        from lens_data.live_emit import _scrub
        from lens_data.observation import normalize_observation
        from lens_data.schema import scrub_sensitive_text

        # 1. P0-1: Multi-value Cookie / Set-Cookie headers & curl/wget auth flags end-to-end
        secret_cases = [
            ('curl -H "Cookie: sid=SYN_C1; csrf=SYN_C2; theme=SYN_C3" https://api.example.com', ("SYN_C1", "SYN_C2", "SYN_C3")),
            ("Cookie: a=SYN_C1; b=SYN_C2\nUser-Agent: test/1.0", ("SYN_C1", "SYN_C2")),
            ("Set-Cookie: session=SYN_C1; Path=/; HttpOnly", ("SYN_C1",)),
            ("Cookie: <REDACTED_SECRET>; extra=SYN_C2", ("SYN_C2",)),
            ('Cookie: "a=SYN_C1"; b=SYN_C2', ("SYN_C1", "SYN_C2")),
            ('sh -c "curl -H \\"Cookie: a=SYN_C1; b=SYN_C2\\" https://api.example.com"', ("SYN_C1", "SYN_C2")),
            ('curl --cookie "sid=SYN_C1; csrf=SYN_C2" https://api.example.com', ("SYN_C1", "SYN_C2")),
            ('curl --cookie=sid=SYN_C1 https://api.example.com', ("SYN_C1",)),
            ('curl -b "sid=SYN_C1; csrf=SYN_C2" https://api.example.com', ("SYN_C1", "SYN_C2")),
            ("curl -bsid=SYN_C1 https://api.example.com", ("SYN_C1",)),
            ("curl --user alice:SYN_PASS https://api.example.com", ("alice", "SYN_PASS")),
            ("curl --user=alice:SYN_PASS https://api.example.com", ("alice", "SYN_PASS")),
            ("curl -u alice:SYN_PASS https://api.example.com", ("alice", "SYN_PASS")),
            ("curl -ualice:SYN_PASS https://api.example.com", ("alice", "SYN_PASS")),
            ("sudo env FOO=1 /usr/bin/curl -U pxuser:SYN_PASS https://api.example.com", ("pxuser", "SYN_PASS")),
            ("curl --proxy-user pxuser:SYN_PASS https://api.example.com", ("pxuser", "SYN_PASS")),
            ("curl --oauth2-bearer SYN_BEARER_VAL https://api.example.com", ("SYN_BEARER_VAL",)),
            ("wget --user=bob --http-password=SYN_PASS https://api.example.com", ("bob", "SYN_PASS")),
            ("mycli --user admin:SYN_PASS run", ("SYN_PASS",)),
            ("mycli --user=admin:SYN_PASS run", ("SYN_PASS",)),
        ]
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "p0_inbox"
            pend = inbox_root(home) / "pending"
            pend.mkdir(parents=True, mode=0o700)
            for idx, (cmd_raw, markers) in enumerate(secret_cases):
                s_out = scrub_sensitive_text(cmd_raw)
                e_out = _scrub(cmd_raw)
                self.assertEqual(s_out, e_out, f"Parity mismatch on P0-1 case {idx}: {cmd_raw!r}")
                self.assertEqual(scrub_sensitive_text(s_out), s_out, f"Not idempotent on P0-1 case {idx}: {s_out!r}")
                ev = build_event_from_hook_payload(
                    source="claude_hook",
                    event_type="tool_start",
                    raw_input={"session_id": f"p0-1-{idx}", "command": cmd_raw, "summary": cmd_raw},
                )
                norm, err = normalize_observation(ev)
                self.assertEqual(err, "")
                assert norm is not None
                for marker in markers:
                    self.assertNotIn(marker, s_out, f"schema leaked {marker!r} in {cmd_raw!r}")
                    self.assertNotIn(marker, json.dumps(ev), f"live_emit leaked {marker!r} in {cmd_raw!r}")
                    self.assertNotIn(marker, json.dumps(norm), f"normalize_observation leaked {marker!r} in {cmd_raw!r}")
                (pend / f"p0_1_{idx:02d}.json").write_text(json.dumps(ev), encoding="utf-8")

            c_res = consume_live_inbox(agent_lens_home=home)
            self.assertEqual(c_res["ingested"], len(secret_cases))
            obs_dump = json.dumps(read_live_observations(agent_lens_home=home, now_ts=time.time()))
            for marker in ("SYN_C1", "SYN_C2", "SYN_C3", "SYN_PASS", "SYN_BEARER_VAL"):
                self.assertNotIn(marker, obs_dump)

        # Negative controls: benign non-auth flags remain intact
        for benign in (
            "git checkout -b feat/demo-branch",
            "pip install --user requests",
            "systemctl --user status backread",
            "python3 -u script.py",
            "curl --url https://api.example.com --basic",
            "Cookie: sid=SYN_C1\nUser-Agent: test/1.0",
        ):
            out_b = scrub_sensitive_text(benign)
            self.assertEqual(out_b, _scrub(benign))
            if "SYN_C1" not in benign:
                self.assertEqual(out_b, benign, f"Benign command corrupted: {benign!r} -> {out_b!r}")
            else:
                self.assertIn("User-Agent: test/1.0", out_b)

        # 2. P0-2: Unterminated PEM blocks fail closed + strictly O(N) on 64 KiB repeated headers
        unterm_cases = [
            ("cat <<'EOF'\n-----BEGIN PRIVATE KEY-----\nSYN_PEM_BODY_1\nSYN_PEM_BODY_2\n", ("SYN_PEM_BODY_1", "SYN_PEM_BODY_2")),
            ('KEY="-----BEGIN RSA PRIVATE KEY-----\nSYN_PEM_BODY_1\nSYN_PEM_BODY_2" && echo ok', ("SYN_PEM_BODY_1", "SYN_PEM_BODY_2")),
            ('{"pem": "-----BEGIN EC PRIVATE KEY-----\\nSYN_PEM_BODY_1', ("SYN_PEM_BODY_1",)),
        ]
        for raw_pem, markers in unterm_cases:
            s_p = scrub_sensitive_text(raw_pem)
            e_p = _scrub(raw_pem)
            self.assertEqual(s_p, e_p)
            self.assertIn("<REDACTED_PRIVATE_KEY>", s_p)
            for mk in markers:
                self.assertNotIn(mk, s_p)
        self.assertIn("echo ok", scrub_sensitive_text('KEY="-----BEGIN RSA PRIVATE KEY-----\nSYN_PEM_BODY_1" && echo ok'))

        for adv_pem in ("-----BEGIN PRIVATE KEY-----\n" * 2400, '"-----BEGIN PRIVATE KEY-----" ' * 2000):
            t0 = time.perf_counter()
            sp_adv = scrub_sensitive_text(adv_pem)
            ep_adv = _scrub(adv_pem)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual(sp_adv, ep_adv)
            self.assertNotIn("BEGIN PRIVATE KEY", sp_adv)
            self.assertLess(dt_ms, 150.0, f"PEM scrubber must be O(N), took {dt_ms:.1f}ms")

        # 3. P0-3: Known tokens functional coverage + strictly linear O(N) on 32 KiB adversarial token-like strings
        jwt_sample = "eyJ0123456789abc.0123456789def.0123456789ghi"
        token_samples = [
            "ghp_0123456789abcdef",
            "github_pat_0123456789abcdef",
            "glpat-0123456789abcdef",
            "sk-proj-0123456789abcdef",
            "pk-live-0123456789abcdef",
            "AIza0123456789abcdefghij",
            "xoxb-0123456789abcdef",
            "AKIA0123456789ABCDEF",
            jwt_sample,
        ]
        for tok in token_samples:
            wrapped = f"use {tok} done"
            self.assertEqual(scrub_sensitive_text(wrapped), "use <REDACTED_SECRET> done", f"Failed token {tok!r}")
            self.assertEqual(_scrub(wrapped), "use <REDACTED_SECRET> done")
        # Non-matching near-misses remain untouched
        self.assertEqual(scrub_sensitive_text("AKIA0123456789ABCDEFG"), "AKIA0123456789ABCDEFG")
        self.assertEqual(scrub_sensitive_text("foo_sk-0123456789abcdef"), "foo_sk-0123456789abcdef")

        for adv_tok in (
            "eyJ" + ("a" * 10 + ".") * 2900,
            "sk-" + ("-" * 32000),
            ("sk-" * 10000) + "-",
            "glpat-" + ("-" * 32000),
            "xoxb-" + ("-" * 32000),
            "AIza" + ("-" * 32000),
            ("eyJ" + "a" * 10 + ".") * 2000 + "short",
        ):
            t0 = time.perf_counter()
            s_t = scrub_sensitive_text(adv_tok)
            e_t = _scrub(adv_tok)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            self.assertEqual(s_t, e_t)
            self.assertLess(dt_ms, 120.0, f"Known-token scrubber must be O(N), took {dt_ms:.1f}ms on len={len(adv_tok)}")

        # 4. Structural AST parity between schema.py and standalone live_emit.py + zero internal imports in live_emit.py
        schema_tree = ast.parse((REPO_ROOT / "lens_data" / "schema.py").read_text(encoding="utf-8"))
        emit_tree = ast.parse((REPO_ROOT / "lens_data" / "live_emit.py").read_text(encoding="utf-8"))
        for node in ast.walk(emit_tree):
            if isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "live_emit.py must not use relative package imports")
                self.assertFalse((node.module or "").startswith("lens_data"), "live_emit.py must not import lens_data")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(alias.name.startswith("lens_data"), "live_emit.py must not import lens_data")

        def _norm_fn(fn_node: ast.AST) -> str:
            clone = ast.parse(ast.unparse(fn_node))
            for n in ast.walk(clone):
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    if (
                        n.body
                        and isinstance(n.body[0], ast.Expr)
                        and isinstance(n.body[0].value, ast.Constant)
                        and isinstance(n.body[0].value.value, str)
                    ):
                        n.body.pop(0)
                if isinstance(n, ast.arg):
                    n.annotation = None
                if isinstance(n, ast.FunctionDef):
                    n.returns = None
                if isinstance(n, ast.AnnAssign):
                    n.annotation = ast.Name(id="_", ctx=ast.Load())
            return ast.dump(clone)

        schema_defs = {n.name: n for n in schema_tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
        emit_defs = {n.name: n for n in emit_tree.body if isinstance(n, (ast.FunctionDef, ast.ClassDef))}
        shared_redaction_names = [
            "_is_full_redacted", "_redact_shell_word_value", "_unescape_shell_dq", "_escape_shell_dq",
            "_scrub_pem_keys", "_scrub_cookie_headers", "_is_word_ch", "_scrub_known_token_segment",
            "_scrub_known_tokens", "_decode_ansic_escape", "_scan_balanced_subst", "_scan_backtick",
            "_apply_replacements", "_scrub_dq_nested_inner", "_scrub_ansic_nested_inner",
            "_scrub_shell_secret_tokens_spans", "_scrub_shell_secret_tokens", "_scrub_embedded_json_spans",
            "_RawJsonNumber", "_dumps_json_with_raw_nums", "_is_shell_closing_sq_at",
            "_scan_malformed_json_value_end", "_scrub_json_text_fallback", "_scrub_text_non_json",
            "_scrub_json_document",
        ]
        for name in shared_redaction_names:
            self.assertIn(name, schema_defs, f"Missing {name} in schema.py")
            self.assertIn(name, emit_defs, f"Missing {name} in live_emit.py")
            self.assertEqual(_norm_fn(schema_defs[name]), _norm_fn(emit_defs[name]), f"AST parity drift in {name}")


if __name__ == "__main__":
    unittest.main()
