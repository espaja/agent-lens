"""Unit and HTTP integration tests for Backread's local-first observability stack."""

from __future__ import annotations

import http.client
import json
import logging
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from typing import Any, Dict, Tuple

from lens_data.cli import _build_cli_parser, cli_main
from lens_data.observability import (
    MAX_EXPORT_BYTES,
    MAX_RAW_SANITIZE_CHARS,
    RotatingJsonlWriter,
    begin_request_context,
    create_observability_runtime,
    end_request_context,
    format_server_timing,
    normalize_api_route,
    parse_or_create_request_id,
    parse_or_create_traceparent,
    sanitize_observability_text,
    trace_span,
)
from lens_data.runtime_map import API_GROUPS, RuntimeMap, classify_api_group
from lens_data.server import (
    _get_logger,
    _parse_server_args,
    create_server,
    dispatch_request,
)
from lens_data.settings import clear_settings_cache, load_settings


class _StubStore:
    def __init__(self, home_dir: pathlib.Path) -> None:
        self.home_dir = home_dir
        self.code_root = home_dir / "code"
        self.global_agents_dir = home_dir / ".agents"
        self.gemini_dir = home_dir / ".gemini"

    def get_health(self) -> Dict[str, Any]:
        return {"ok": True, "status": "ok"}

    def get_snapshot(self, **kwargs: Any) -> Dict[str, Any]:
        _ = kwargs
        return {"ok": True, "sessions": [], "workspaces": []}

    def get_session_detail(self, sid: str, **kwargs: Any) -> Dict[str, Any]:
        _ = kwargs
        return {"ok": True, "id": sid}


def _http_request(
    port: int,
    method: str,
    path: str,
    *,
    headers: Dict[str, str] | None = None,
    body: bytes | None = None,
) -> Tuple[int, Dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        req_headers = {"Host": f"127.0.0.1:{port}"}
        if headers:
            req_headers.update(headers)
        conn.request(method, path, body=body, headers=req_headers)
        resp = conn.getresponse()
        raw_body = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, raw_body
    finally:
        conn.close()


class SanitizationAndTracingTests(unittest.TestCase):
    def test_sanitize_secrets_ips_emails_and_linear_perf(self) -> None:
        home = pathlib.Path("/Users/example")
        sample = (
            "Authorization: Bearer sk-secret123456789012345 "
            "ip1=192.0.2.7. ip2=node.192.0.2.7 json={\"203.0.113.42\":1} "
            "loop=127.0.0.1 mail=alice@example.com local=bob@localhost "
            "ipmail=alice@192.0.2.7 uni=用户@localhost idn=alice@例子.测试 apo=o'connor@localhost "
            "path=/Users/example/work/app other=/home/alice/repo"
        )
        out = sanitize_observability_text(sample, home_dir=home, max_len=1024)
        self.assertNotIn("sk-secret123456789012345", out)
        self.assertNotIn("192.0.2.7", out)
        self.assertNotIn("203.0.113.42", out)
        self.assertIn("127.0.0.1", out)
        self.assertNotIn("alice@example.com", out)
        self.assertNotIn("bob@localhost", out)
        self.assertNotIn("alice@<REDACTED_IP>", out)
        self.assertNotIn("用户@localhost", out)
        self.assertNotIn("alice@例子.测试", out)
        self.assertNotIn("o'connor@localhost", out)
        self.assertIn("<REDACTED_EMAIL>", out)
        self.assertIn("~/work/app", out)
        self.assertNotIn("/home/alice", out)
        self.assertIn("/<REDACTED_HOME>/repo", out)

        # Lone UTF-16 surrogates are stripped cleanly without raising on UTF-8 encode
        surrogate_out = sanitize_observability_text("bad\ud800surrogate")
        surrogate_out.encode("utf-8")

        # Unicode whitespace truncation (e.g. ideographic space \u3000)
        uni_trunc = sanitize_observability_text("alpha\u3000beta\u3000gamma", max_len=11)
        self.assertEqual(uni_trunc, "alpha...")
        self.assertLessEqual(len(uni_trunc), 11)

        # Amendment A: O(1) oversized guard
        oversized = "a" * (MAX_RAW_SANITIZE_CHARS + 1)
        self.assertEqual(sanitize_observability_text(oversized), "<REDACTED_OVERSIZED>")

        # Amendment A: scrub BEFORE truncate (token spanning max_len boundary must never leak)
        boundary_input = ("prefix " * 15) + "ghp_abcdefghij1234567890 tail"
        bounded = sanitize_observability_text(boundary_input, max_len=120)
        self.assertLessEqual(len(bounded), 120)
        self.assertNotIn("ghp_", bounded)
        self.assertNotIn("abcdefghij", bounded)
        self.assertTrue(bounded.endswith("..."))

        # O(N) performance on adversarial '@' input
        adversarial = ("a" * 30000) + ("@" * 1000) + ("b" * 30000)
        t0 = time.perf_counter()
        res_adv = sanitize_observability_text(adversarial, max_len=256)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 500.0)
        self.assertLessEqual(len(res_adv), 256)

    def test_home_path_masking_amendment_b(self) -> None:
        # Standard OS home collapses ONLY at separator/EOL; prefix collisions fall through to generic mask
        std_home = pathlib.Path("/Users/alice")
        self.assertEqual(
            sanitize_observability_text("/Users/alice/project/a.py", home_dir=std_home),
            "~/project/a.py",
        )
        self.assertEqual(
            sanitize_observability_text("/Users/alice", home_dir=std_home),
            "~",
        )
        collisions = (
            "/Users/" + "alice2" + "/file",
            "/Users/" + "alice smith" + "/file",
            "/Users/" + "alice\\smith",
        )
        for collision in collisions:
            masked = sanitize_observability_text(collision, home_dir=std_home)
            self.assertNotIn("alice2", masked)
            self.assertNotIn("alice smith", masked)
            self.assertNotIn("alice\\smith", masked)
            self.assertNotIn("~2", masked)
            self.assertIn("<REDACTED_HOME>", masked)

        # Repeated slashes & JSON-escaped Windows paths
        rep_masked = sanitize_observability_text("/home//alice/work and C:\\\\Users\\\\alice\\\\doc", home_dir=pathlib.Path("/Users/example"))
        self.assertNotIn("alice", rep_masked)
        self.assertIn("/<REDACTED_HOME>/work", rep_masked)
        self.assertIn("<REDACTED_HOME>", rep_masked)

        # Windows home generic mask runs before Unix mask
        win_text = r"error in C:\Users\alice\AppData and D:/Users/example/doc"
        win_masked = sanitize_observability_text(win_text, home_dir=std_home)
        self.assertNotIn("alice", win_masked)
        self.assertNotIn("example", win_masked)
        self.assertEqual(win_masked.count("<REDACTED_HOME>"), 2)

        # Container paths must never collapse to ~
        for container in ("/", "/Users", "/home", "C:\\", "C:\\Users", "C:/Users"):
            res = sanitize_observability_text("/Users/alice/secret.txt", home_dir=pathlib.Path(container))
            self.assertNotIn("alice", res)
            self.assertIn("/<REDACTED_HOME>/secret.txt", res)

        # Custom non-container home path collapses to ~ including :line boundary
        with tempfile.TemporaryDirectory() as td:
            custom_home = pathlib.Path(td)
            res = sanitize_observability_text(f"opened {custom_home}/notes.md at {custom_home}:42", home_dir=custom_home)
            self.assertIn("~/notes.md", res)
            self.assertIn("~:42", res)
            self.assertNotIn(str(custom_home), res)

    def test_correlation_headers_spans_and_route_normalization(self) -> None:
        self.assertEqual(parse_or_create_request_id("req_abcd1234"), "req_abcd1234")
        self.assertTrue(parse_or_create_request_id("bad id!").startswith("req_"))
        # IPv4 and secret-shaped strings must be rejected as X-Request-Id
        ip_rid = parse_or_create_request_id("192.0.2.7")
        self.assertNotEqual(ip_rid, "192.0.2.7")
        self.assertTrue(ip_rid.startswith("req_"))
        sec_rid = parse_or_create_request_id("ghp_1234567890abcdef")
        self.assertNotIn("ghp_", sec_rid)

        # Valid W3C traceparent adopted
        tp = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
        tid, sid, psid, out_tp = parse_or_create_traceparent(tp)
        self.assertEqual(tid, "4bf92f3577b34da6a3ce929d0e0e4736")
        self.assertEqual(psid, "00f067aa0ba902b7")
        self.assertNotEqual(sid, psid)
        self.assertEqual(out_tp, f"00-{tid}-{sid}-01")

        # All-zero traceparent rejected
        z_tid, z_sid, z_psid, _ = parse_or_create_traceparent("00-00000000000000000000000000000000-00f067aa0ba902b7-01")
        self.assertNotEqual(z_tid, "0" * 32)
        self.assertIsNone(z_psid)
        self.assertEqual(len(z_sid), 16)

        # Zero-overhead no-op outside active context
        with trace_span("noop.span"):
            outside_ok = True
        self.assertTrue(outside_ok)

        # Context lifecycle + 32-span cap + 8-entry Server-Timing cap
        ctx, token = begin_request_context(method="GET", raw_path="/api/sessions/abc123?secret=1")
        try:
            self.assertEqual(ctx.route, "/api/sessions/:id")
            self.assertEqual(ctx.route_group, "sessions")
            for idx in range(40):
                with trace_span(f"step.{idx}"):
                    val = idx
            self.assertEqual(len(ctx.spans), 32)
            st_hdr = format_server_timing(12.34, ctx.spans)
            entries = [e.strip() for e in st_hdr.split(",")]
            self.assertEqual(len(entries), 8)
            self.assertTrue(entries[0].startswith("total;dur="))
        finally:
            end_request_context(token)

        # Route normalization & shared group classification
        self.assertEqual(normalize_api_route("/api/matters/M-123/goal?x=1"), "/api/matters/:code/:action")
        self.assertEqual(normalize_api_route("/api/matters/M-123"), "/api/matters/:code")
        self.assertEqual(normalize_api_route("/api/unknown-secret/foo/bar"), "/api/unknown")
        self.assertEqual(normalize_api_route("/assets/app.js"), "/static")
        self.assertEqual(classify_api_group("/api/observability/summary"), ("service", "other"))
        self.assertEqual(classify_api_group("/api/usage/summary"), ("overview", "usage"))
        rm = RuntimeMap()
        tkt = rm.begin("/api/sessions/abc")
        rm.end(tkt, 200)
        snap = rm.snapshot(4318, True)
        self.assertEqual(snap["totals"]["sessions"], 1)


class SettingsAndCliTests(unittest.TestCase):
    def tearDown(self) -> None:
        clear_settings_cache()

    def test_settings_precedence_and_override_sources(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td)
            cfg_path = home / ".config" / "agent-lens" / "settings.json"
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_text(
                json.dumps({
                    "observability": {
                        "logLevel": "WARNING",
                        "telemetryEnabled": True,
                        "slowRequestMs": 400,
                        "logMaxBytes": 100,  # clamped up to 65536
                        "logBackupCount": 99,  # clamped down to 20
                    }
                }),
                encoding="utf-8",
            )
            clear_settings_cache()
            # File source
            s_file = load_settings(home_dir=home, environ={})
            self.assertEqual(s_file.log_level, "WARNING")
            self.assertEqual(s_file.log_level_source, "file")
            self.assertTrue(s_file.telemetry_enabled)
            self.assertEqual(s_file.telemetry_source, "file")
            self.assertEqual(s_file.slow_request_ms, 400)
            self.assertEqual(s_file.slow_request_ms_source, "file")
            self.assertEqual(s_file.log_max_bytes, 65536)
            self.assertEqual(s_file.log_backup_count, 20)

            # Env overrides file; invalid env falls back to file
            s_env = load_settings(
                home_dir=home,
                environ={
                    "AGENT_LENS_LOG_LEVEL": "debug",
                    "AGENT_LENS_TELEMETRY": "0",
                    "AGENT_LENS_SLOW_REQUEST_MS": "not-a-num",
                    "AGENT_LENS_LOG_FORMAT": "json",
                },
            )
            self.assertEqual(s_env.log_level, "DEBUG")
            self.assertEqual(s_env.log_level_source, "env")
            self.assertFalse(s_env.telemetry_enabled)
            self.assertEqual(s_env.telemetry_source, "env")
            self.assertEqual(s_env.slow_request_ms, 400)
            self.assertEqual(s_env.slow_request_ms_source, "file")
            self.assertEqual(s_env.log_format, "json")

            # CLI overrides env
            s_cli = load_settings(
                home_dir=home,
                cli_overrides={"log_level": "ERROR", "telemetry_enabled": True, "log_to_file": False},
                environ={"AGENT_LENS_LOG_LEVEL": "DEBUG", "AGENT_LENS_TELEMETRY": "0"},
            )
            self.assertEqual(s_cli.log_level, "ERROR")
            self.assertEqual(s_cli.log_level_source, "cli")
            self.assertTrue(s_cli.telemetry_enabled)
            self.assertEqual(s_cli.telemetry_source, "cli")
            self.assertFalse(s_cli.log_to_file)

    def test_cli_flags_tri_state_and_validation_parity(self) -> None:
        # Default unspecified -> None
        a0 = _parse_server_args(["--port", "4318"])
        self.assertIsNone(a0["telemetry"])
        self.assertIsNone(a0["log_level"])
        self.assertFalse(a0["no_log_file"])

        # Last flag wins in fast parser AND argparse fallback (triggered via --unknown? trigger via --auto-port? no, via --log-level=debug + --port=0)
        a1 = _parse_server_args(["--telemetry", "--no-telemetry", "--log-level", "debug", "--no-log-file"])
        self.assertIs(a1["telemetry"], False)
        self.assertEqual(a1["log_level"], "DEBUG")
        self.assertTrue(a1["no_log_file"])

        a2 = _parse_server_args(["--no-telemetry", "--telemetry"])
        self.assertIs(a2["telemetry"], True)

        # Invalid --log-level exits 2
        import contextlib
        import io

        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                _parse_server_args(["--log-level", "TRACE"])
        self.assertEqual(cm.exception.code, 2)

        # cli.py serve parser accepts and parses the same flags with last-flag-wins
        parser = _build_cli_parser()
        ns1 = parser.parse_args(["serve", "--log-level", "WARNING", "--no-log-file", "--telemetry", "--no-telemetry"])
        self.assertEqual(ns1.log_level, "WARNING")
        self.assertTrue(ns1.no_log_file)
        self.assertIs(ns1.telemetry, False)
        ns2 = parser.parse_args(["serve", "--no-telemetry", "--telemetry"])
        self.assertIs(ns2.telemetry, True)

        # Real subprocess check: importing lens_data.server and lens_data.observability stays lightweight (no eager sqlite3/session_store)
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, lens_data.server, lens_data.observability; "
                "assert 'sqlite3' not in sys.modules; "
                "assert 'lens_data.session_store' not in sys.modules; "
                "print('LIGHT_OK')",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        self.assertEqual(proc.stdout.strip(), "LIGHT_OK")


class ObservabilityHttpAndStorageTests(unittest.TestCase):
    def tearDown(self) -> None:
        clear_settings_cache()

    def test_mock_only_zero_observability_disk_io(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            alh = pathlib.Path(td) / "agent-lens"
            home.mkdir(parents=True)
            store = _StubStore(home)
            server = create_server(
                host="127.0.0.1",
                port=0,
                static_dir=None,
                store=store,  # type: ignore[arg-type]
                mock_only=True,
                agent_lens_home=alh,
            )
            port = server.server_port
            th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            th.start()
            try:
                st, hdrs, body = _http_request(port, "GET", "/api/observability/summary")
                self.assertEqual(st, 200)
                self.assertEqual(hdrs.get("cache-control"), "no-store")
                self.assertNotIn("access-control-allow-origin", hdrs)
                self.assertIn("x-request-id", hdrs)
                self.assertIn("traceparent", hdrs)
                self.assertIn("server-timing", hdrs)
                data = json.loads(body.decode("utf-8"))
                self.assertTrue(data["mockOnly"])
                self.assertFalse(data["available"])
                self.assertEqual(data["storage"]["totalBytes"], 0)

                # Config handshake
                st_c, _, body_c = _http_request(port, "GET", "/api/observability/summary?view=config")
                self.assertEqual(st_c, 200)
                cfg_d = json.loads(body_c.decode("utf-8"))
                self.assertTrue(cfg_d["mockOnly"])
                self.assertFalse(cfg_d["telemetryEnabled"])

                # Silent no-op POST /events in mock mode
                ev_body = json.dumps({
                    "schemaVersion": 1,
                    "clientSessionId": "cs_mocksession1234",
                    "events": [{"event": "ui.action", "route": "/", "props": {"action": "ask_submit"}}],
                }).encode("utf-8")
                st_ev, _, body_ev = _http_request(
                    port,
                    "POST",
                    "/api/observability/events",
                    headers={"Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json"},
                    body=ev_body,
                )
                self.assertEqual(st_ev, 200)
                ev_d = json.loads(body_ev.decode("utf-8"))
                self.assertTrue(ev_d["mockOnly"])
                self.assertEqual(ev_d["accepted"], 0)
                self.assertEqual(ev_d["dropped"], 1)

                # POST /settings blocked in mock mode
                st_set, _, body_set = _http_request(
                    port,
                    "POST",
                    "/api/observability/settings",
                    headers={"Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json"},
                    body=b'{"telemetryEnabled":true}',
                )
                self.assertEqual(st_set, 403)
                self.assertEqual(json.loads(body_set.decode("utf-8"))["error"], "mock_only_read_only")

                # Export works with empty arrays and zero disk reads
                st_ex, hdrs_ex, body_ex = _http_request(port, "GET", "/api/observability/export")
                self.assertEqual(st_ex, 200)
                self.assertIn("attachment; filename=", hdrs_ex.get("content-disposition", ""))
                ex_d = json.loads(body_ex.decode("utf-8"))
                self.assertTrue(ex_d["mockOnly"])
                self.assertEqual(ex_d["recentLogs"], [])
                self.assertEqual(ex_d["recentTraces"], [])
                self.assertEqual(ex_d["recentTelemetry"], [])
            finally:
                server.shutdown()
                server.server_close()
                th.join(timeout=2)

            self.assertFalse(alh.exists())
            self.assertFalse((home / ".config").exists())

    def test_security_method_table_body_limits_and_zero_write_disabled_events(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            alh = pathlib.Path(td) / "agent-lens"
            home.mkdir(parents=True)
            store = _StubStore(home)
            server = create_server(
                host="127.0.0.1",
                port=0,
                static_dir=None,
                store=store,  # type: ignore[arg-type]
                mock_only=False,
                agent_lens_home=alh,
                obs_cli_overrides={"log_to_stderr": False, "telemetry_enabled": False},
            )
            port = server.server_port
            token = server.local_client_token
            th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            th.start()
            try:
                # Strict OPTIONS includes Cache-Control: no-store and no CORS
                st_opt, hdrs_opt, _ = _http_request(
                    port,
                    "OPTIONS",
                    "/api/observability/summary",
                    headers={"Origin": f"http://127.0.0.1:{port}"},
                )
                self.assertEqual(st_opt, 204)
                self.assertEqual(hdrs_opt.get("cache-control"), "no-store")
                self.assertNotIn("access-control-allow-origin", hdrs_opt)

                # Explicit method table -> strict no-CORS 405 with Allow
                st_405a, hdrs_405a, body_405a = _http_request(
                    port,
                    "POST",
                    "/api/observability/summary",
                    headers={"Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json"},
                    body=b"{}",
                )
                self.assertEqual(st_405a, 405)
                self.assertEqual(hdrs_405a.get("allow"), "GET, HEAD, OPTIONS")
                self.assertEqual(json.loads(body_405a.decode("utf-8"))["error"], "method_not_allowed")

                st_405b, hdrs_405b, _ = _http_request(port, "GET", "/api/observability/events")
                self.assertEqual(st_405b, 405)
                self.assertEqual(hdrs_405b.get("allow"), "POST, OPTIONS")

                st_405c, hdrs_405c, _ = _http_request(port, "HEAD", "/api/observability/settings")
                self.assertEqual(st_405c, 405)
                self.assertEqual(hdrs_405c.get("allow"), "POST, OPTIONS")

                # HEAD on summary returns 200 with empty body
                st_head, hdrs_head, body_head = _http_request(port, "HEAD", "/api/observability/summary")
                self.assertEqual(st_head, 200)
                self.assertEqual(body_head, b"")
                self.assertIn("x-request-id", hdrs_head)

                # Non-GET/HEAD/POST/OPTIONS returns 501 with X-Request-Id and no Server-Timing
                st_501, hdrs_501, _ = _http_request(port, "DELETE", "/api/observability/summary")
                self.assertEqual(st_501, 501)
                self.assertIn("x-request-id", hdrs_501)
                self.assertNotIn("server-timing", hdrs_501)

                # Cross-origin blocked
                st_csrf, _, _ = _http_request(
                    port,
                    "POST",
                    "/api/observability/events",
                    headers={"Origin": "http://evil.example", "Content-Type": "application/json"},
                    body=b'{"schemaVersion":1,"events":[]}',
                )
                self.assertEqual(st_csrf, 403)

                # Originless POST requires valid X-Backread-Local-Token
                st_notok, _, _ = _http_request(
                    port,
                    "POST",
                    "/api/observability/events",
                    headers={"Content-Type": "application/json"},
                    body=b'{"schemaVersion":1,"events":[]}',
                )
                self.assertEqual(st_notok, 403)

                # Disabled telemetry POST /events with fresh open writers -> 200 zero disk writes!
                alh_dis = pathlib.Path(td) / "alh_disabled_fresh"
                srv_dis = create_server(
                    host="127.0.0.1",
                    port=0,
                    static_dir=None,
                    store=store,  # type: ignore[arg-type]
                    mock_only=False,
                    agent_lens_home=alh_dis,
                    obs_cli_overrides={"log_to_stderr": False, "log_level": "DEBUG", "telemetry_enabled": False},
                )
                th_dis = threading.Thread(target=srv_dis.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
                th_dis.start()
                try:
                    self.assertFalse(srv_dis.observability._server_writer._closed)
                    self.assertFalse(srv_dis.observability._trace_writer._closed)
                    self.assertFalse(srv_dis.observability._telemetry_writer._closed)
                    st_dis, _, body_dis = _http_request(
                        srv_dis.server_port,
                        "POST",
                        "/api/observability/events",
                        headers={"X-Backread-Local-Token": srv_dis.local_client_token, "Content-Type": "application/json"},
                        body=b'{"schemaVersion":1,"events":[{"event":"ui.action","route":"/","props":{"action":"ask_submit"}}]}',
                    )
                    self.assertEqual(st_dis, 200)
                    dis_d = json.loads(body_dis.decode("utf-8"))
                    self.assertFalse(dis_d["telemetryEnabled"])
                    self.assertEqual(dis_d["accepted"], 0)
                    self.assertEqual(dis_d["dropped"], 1)
                finally:
                    srv_dis.shutdown()
                    srv_dis.server_close()
                    th_dis.join(timeout=2)
                self.assertFalse((alh_dis / "logs").exists())

                # Shared body limit 64 KiB on /events (Content-Length AND chunked) and 16 KiB on /settings
                big_events = b'{"schemaVersion":1,"events":[]}' + (b" " * 66000)
                st_big, _, body_big = _http_request(
                    port,
                    "POST",
                    "/api/observability/events",
                    headers={"X-Backread-Local-Token": token, "Content-Type": "application/json"},
                    body=big_events,
                )
                self.assertEqual(st_big, 413)
                self.assertEqual(json.loads(body_big.decode("utf-8"))["error"], "request_body_too_large")

                # Chunked overflow > 64 KiB rejected with 413
                import socket as _socket

                with _socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
                    chunk_a = b'{"schemaVersion":1,"events":[]}' + (b" " * 40000)
                    chunk_b = b" " * 30000
                    raw_req = (
                        f"POST /api/observability/events HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{port}\r\n"
                        f"X-Backread-Local-Token: {token}\r\n"
                        f"Content-Type: application/json\r\n"
                        f"Transfer-Encoding: chunked\r\n\r\n"
                        f"{len(chunk_a):x}\r\n"
                    ).encode("ascii") + chunk_a + f"\r\n{len(chunk_b):x}\r\n".encode("ascii") + chunk_b + b"\r\n0\r\n\r\n"
                    sock.sendall(raw_req)
                    raw_resp = sock.recv(4096)
                self.assertTrue(raw_resp.startswith(b"HTTP/1.1 413"))

                # HEAD on /export returns 200 with Content-Disposition and empty body
                st_hex, hdrs_hex, body_hex = _http_request(port, "HEAD", "/api/observability/export")
                self.assertEqual(st_hex, 200)
                self.assertEqual(body_hex, b"")
                self.assertIn("attachment; filename=", hdrs_hex.get("content-disposition", ""))

                big_settings = b'{"logLevel":"INFO"}' + (b" " * 17000)
                st_big_s, _, _ = _http_request(
                    port,
                    "POST",
                    "/api/observability/settings",
                    headers={"X-Backread-Local-Token": token, "Content-Type": "application/json"},
                    body=big_settings,
                )
                self.assertEqual(st_big_s, 413)

                # Non-loopback peer check via dispatch_request
                st_nl, _, body_nl = dispatch_request(
                    "GET",
                    "/api/observability/summary",
                    store,  # type: ignore[arg-type]
                    host=f"127.0.0.1:{port}",
                    client_address="203.0.113.42",
                )
                self.assertEqual(st_nl, 403)
                self.assertEqual(json.loads(body_nl.decode("utf-8"))["error"], "non_loopback_client_forbidden")
            finally:
                server.shutdown()
                server.server_close()
                th.join(timeout=2)

    def test_settings_persistence_backup_fail_closed_and_hot_apply(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            alh = pathlib.Path(td) / "agent-lens"
            backup_root = home / ".tmp" / "backups"
            home.mkdir(parents=True)
            settings_path = home / ".config" / "agent-lens" / "settings.json"
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            settings_path.write_text(json.dumps({"server": {"port": 4318}, "customKeep": "yes"}), encoding="utf-8")

            store = _StubStore(home)
            rt = create_observability_runtime(
                home_dir=home,
                agent_lens_home=alh,
                mock_only=False,
                cli_overrides={"log_to_stderr": False, "log_level": "WARNING"},
                environ={},
                attach_logger=False,
            )
            try:
                # Update telemetryEnabled + logLevel (logLevel is CLI-overridden!)
                st, res = rt.update_settings(
                    {"telemetryEnabled": True, "logLevel": "DEBUG", "slowRequestMs": 120},
                    backup_root=backup_root,
                )
                self.assertEqual(st, 200)
                self.assertTrue(res["ok"])
                self.assertIsNotNone(res["backupPath"])
                self.assertTrue(res["backupPath"].startswith("~/"))
                self.assertEqual(res["overriddenFields"], ["logLevel"])
                self.assertTrue(res["config"]["telemetryEnabled"])
                self.assertEqual(res["config"]["telemetrySource"], "file")
                self.assertEqual(res["config"]["logLevel"], "WARNING")
                self.assertEqual(res["config"]["logLevelSource"], "cli")
                self.assertEqual(res["config"]["slowRequestMs"], 120)

                # Unrelated keys preserved & 0o600 perms
                saved = json.loads(settings_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["customKeep"], "yes")
                self.assertTrue(saved["observability"]["telemetryEnabled"])
                self.assertEqual(stat.S_IMODE(settings_path.stat().st_mode), 0o600)

                # Backup file exists with 0o600 perms
                backups = list((backup_root / "settings-backups").glob("settings.*.json"))
                self.assertEqual(len(backups), 1)
                self.assertEqual(stat.S_IMODE(backups[0].stat().st_mode), 0o600)

                # Fail closed 409 on malformed existing settings.json
                settings_path.write_text("{broken json", encoding="utf-8")
                st_bad, res_bad = rt.update_settings({"telemetryEnabled": False}, backup_root=backup_root)
                self.assertEqual(st_bad, 409)
                self.assertEqual(res_bad["error"], "invalid_existing_settings")
                self.assertEqual(settings_path.read_text(encoding="utf-8"), "{broken json")

                # Invalid payload rejected with 400
                st_inv, res_inv = rt.update_settings({"slowRequestMs": True}, backup_root=backup_root)
                self.assertEqual(st_inv, 400)
                self.assertEqual(res_inv["error"], "invalid_observability_setting")
            finally:
                rt.close()

    def test_telemetry_allowlist_rate_limit_logging_bridge_rotation_and_export_cap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            alh = pathlib.Path(td) / "agent-lens"
            home.mkdir(parents=True)
            store = _StubStore(home)
            server = create_server(
                host="127.0.0.1",
                port=0,
                static_dir=None,
                store=store,  # type: ignore[arg-type]
                mock_only=False,
                agent_lens_home=alh,
                obs_cli_overrides={
                    "log_to_stderr": False,
                    "log_level": "DEBUG",
                    "telemetry_enabled": True,
                    "slow_request_ms": 10,
                },
            )
            port = server.server_port
            token = server.local_client_token
            th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            th.start()
            try:
                # 1. Trigger normal API call + verify CORS exposure on non-strict route
                st_h, hdrs_h, _ = _http_request(
                    port,
                    "GET",
                    "/api/health",
                    headers={
                        "Origin": f"http://127.0.0.1:{port}",
                        "X-Request-Id": "req_custom_test_01",
                        "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
                    },
                )
                self.assertEqual(st_h, 200)
                self.assertEqual(hdrs_h.get("x-request-id"), "req_custom_test_01")
                self.assertTrue((hdrs_h.get("traceparent") or "").startswith("00-4bf92f3577b34da6a3ce929d0e0e4736-"))
                self.assertIn("server-timing", hdrs_h)
                self.assertIn("Server-Timing", hdrs_h.get("access-control-expose-headers", ""))

                # 2. Bridged logger sanitizes secrets/IPs & drops tracebacks
                self.assertEqual(_get_logger().name, "lens_data.server")
                try:
                    raise RuntimeError("boom token=sk-secret999999999999999 ip=203.0.113.42")
                except RuntimeError:
                    _get_logger().error("Caught failure for alice@example.com", exc_info=True)

                # 3. Telemetry ingestion: allowlist, strip unknown/dup props, reject nested, sanitize error
                batch = {
                    "schemaVersion": 1,
                    "clientSessionId": "cs_client12345678",
                    "locale": "zh-CN",
                    "theme": "dark-film",
                    "events": [
                        {
                            "event": "ui.action",
                            "tsMs": 1767000000000,
                            "route": "/guide?secret=1",
                            "props": {"action": "diagnostics_export", "target": "runtime_panel", "route": "/dup", "unknown": "x"},
                        },
                        {
                            "event": "ui.web_vital",
                            "route": "/",
                            "props": {"metric": "LCP", "value": 1234.56, "rating": "good"},
                        },
                        {
                            "event": "ui.error",
                            "route": "/sessions/123",
                            "props": {
                                "errorName": "TypeError",
                                "message": "failed at /Users/alice/app.tsx for alice@example.com 203.0.113.42",
                                "source": "error_boundary",
                                "component": "AppStage",
                            },
                        },
                        {
                            "event": "ui.unknown_event",
                            "route": "/",
                            "props": {},
                        },
                        {
                            "event": "ui.action",
                            "route": "/",
                            "props": {"action": "ask_submit", "nested": {"bad": 1}},
                        },
                    ],
                }
                st_ev, _, body_ev = _http_request(
                    port,
                    "POST",
                    "/api/observability/events",
                    headers={"X-Backread-Local-Token": token, "Content-Type": "application/json"},
                    body=json.dumps(batch).encode("utf-8"),
                )
                self.assertEqual(st_ev, 200)
                ev_res = json.loads(body_ev.decode("utf-8"))
                self.assertEqual(ev_res["accepted"], 3)
                self.assertEqual(ev_res["dropped"], 2)
                self.assertFalse(ev_res["rateLimited"])

                # 4. Summary schema check
                st_sum, _, body_sum = _http_request(port, "GET", "/api/observability/summary")
                self.assertEqual(st_sum, 200)
                summary = json.loads(body_sum.decode("utf-8"))
                self.assertTrue(summary["available"])
                self.assertEqual(set(summary["metrics"]["byGroup"].keys()), set(API_GROUPS))
                self.assertEqual(summary["telemetry"]["acceptedTotal"], 3)
                self.assertEqual(summary["telemetry"]["droppedTotal"], 2)
                self.assertEqual(summary["telemetry"]["errorTotal"], 1)
                self.assertEqual(summary["telemetry"]["webVitals"]["LCP"]["count"], 1)
                err_item = summary["telemetry"]["recentErrors"][0]
                self.assertEqual(err_item["route"], "/sessions/:id")
                self.assertNotIn("alice@example.com", err_item["message"])
                self.assertNotIn("203.0.113.42", err_item["message"])
                self.assertNotIn("/Users/alice", err_item["message"])
                self.assertTrue(summary["storage"]["includesRotated"])
                self.assertGreater(summary["storage"]["totalBytes"], 0)

                # 5. Export bundle check
                st_ex, hdrs_ex, body_ex = _http_request(port, "GET", "/api/observability/export?logLines=50&traceLimit=20&telemetryLimit=50")
                self.assertEqual(st_ex, 200)
                self.assertLessEqual(len(body_ex), MAX_EXPORT_BYTES)
                self.assertEqual(hdrs_ex.get("cache-control"), "no-store")
                ex_data = json.loads(body_ex.decode("utf-8"))
                self.assertTrue(ex_data["redactionApplied"])
                ex_text = body_ex.decode("utf-8")
                self.assertNotIn("sk-secret999999999999999", ex_text)
                self.assertNotIn("alice@example.com", ex_text)
                self.assertNotIn("203.0.113.42", ex_text)
                self.assertNotIn("Traceback", ex_text)
                # Ensure no duplicate route inside telemetry props
                for trec in ex_data["recentTelemetry"]:
                    self.assertNotIn("route", trec["props"])
                    self.assertNotIn("requestId", trec["props"])

                # 6. Directory and file permissions (0o700 / 0o600)
                logs_dir = alh / "logs"
                self.assertEqual(stat.S_IMODE(logs_dir.stat().st_mode), 0o700)
                for log_file in logs_dir.glob("*.jsonl"):
                    self.assertEqual(stat.S_IMODE(log_file.stat().st_mode), 0o600)

                # 7. Export Amendment C hard-cap fallback with tight max_bytes
                _, capped_bytes = server.observability.build_export_bundle(port=port, max_bytes=700)
                self.assertLessEqual(len(capped_bytes), 700)
                capped_doc = json.loads(capped_bytes.decode("utf-8"))
                self.assertIsNone(capped_doc["summary"])
                self.assertTrue(capped_doc["truncated"]["summary"])
                self.assertEqual(capped_doc["recentLogs"], [])

                # 8. Rate limit 500 events/min partial acceptance
                ev_50 = [{"event": "ui.action", "route": "/", "props": {"action": "ask_submit"}} for _ in range(50)]
                total_acc = 3
                saw_rl = False
                for _ in range(11):
                    _, res_rl = server.observability.ingest_telemetry_events({
                        "schemaVersion": 1,
                        "clientSessionId": "cs_ratelimit12345",
                        "events": ev_50,
                    })
                    total_acc += res_rl["accepted"]
                    if res_rl["rateLimited"]:
                        saw_rl = True
                self.assertEqual(total_acc, 500)
                self.assertTrue(saw_rl)
            finally:
                server.shutdown()
                server.server_close()
                th.join(timeout=2)

            # Handler detached cleanly on server_close() and original logger level restored
            from lens_data.observability import _GLOBAL_LOG_BRIDGE

            self.assertFalse(_GLOBAL_LOG_BRIDGE.is_registered(server.observability))

    def test_rotating_writer_and_no_log_file_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            logs_dir = pathlib.Path(td) / "logs"
            writer = RotatingJsonlWriter(
                logs_dir / "server.jsonl",
                max_bytes=65536,
                backup_count=2,
                enabled=True,
                mock_only=False,
            )
            try:
                line = (json.dumps({"schemaVersion": 1, "msg": "x" * 1000}) + "\n").encode("utf-8")
                for _ in range(90):
                    self.assertTrue(writer.write_line(line))
                self.assertTrue((logs_dir / "server.jsonl").is_file())
                self.assertTrue((logs_dir / "server.jsonl.1").is_file())
                self.assertEqual(stat.S_IMODE((logs_dir / "server.jsonl.1").stat().st_mode), 0o600)
                self.assertGreater(writer.storage_bytes(), 65536)
            finally:
                writer.close()

            # --no-log-file suppresses all file writes
            alh2 = pathlib.Path(td) / "alh_nofile"
            rt_nofile = create_observability_runtime(
                home_dir=pathlib.Path(td),
                agent_lens_home=alh2,
                mock_only=False,
                cli_overrides={"log_to_file": False, "log_to_stderr": False, "telemetry_enabled": True},
                attach_logger=False,
            )
            try:
                st_ev, res_ev = rt_nofile.ingest_telemetry_events({
                    "schemaVersion": 1,
                    "clientSessionId": "cs_nofile12345678",
                    "events": [{"event": "ui.action", "route": "/", "props": {"action": "ask_submit"}}],
                })
                self.assertEqual(st_ev, 200)
                self.assertEqual(res_ev["accepted"], 1)
                self.assertFalse(alh2.exists())
            finally:
                rt_nofile.close()

    def test_unhandled_500_sanitizes_logs_and_returns_correlation_headers(self) -> None:
        class _ExplodingStore(_StubStore):
            def get_health(self) -> Dict[str, Any]:
                raise RuntimeError("secret sk-explode123456789012345 at /Users/alice/code")

        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            alh = pathlib.Path(td) / "agent-lens"
            home.mkdir(parents=True)
            server = create_server(
                host="127.0.0.1",
                port=0,
                static_dir=None,
                store=_ExplodingStore(home),  # type: ignore[arg-type]
                mock_only=False,
                agent_lens_home=alh,
                obs_cli_overrides={"log_to_stderr": False, "log_level": "DEBUG"},
            )
            port = server.server_port
            th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            th.start()
            try:
                st, hdrs, body = _http_request(port, "GET", "/api/health?secret=my_raw_query_secret")
                self.assertEqual(st, 500)
                self.assertIn("x-request-id", hdrs)
                self.assertIn("traceparent", hdrs)
                self.assertIn("server-timing", hdrs)
                self.assertEqual(json.loads(body.decode("utf-8"))["error"], "internal_server_error")
            finally:
                server.shutdown()
                server.server_close()
                th.join(timeout=2)

            log_text = (alh / "logs" / "server.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("my_raw_query_secret", log_text)
            self.assertNotIn("sk-explode123456789012345", log_text)
            self.assertNotIn("/Users/alice", log_text)
            self.assertNotIn("Traceback", log_text)
            self.assertIn("RuntimeError", log_text)

    def test_disk_write_failure_never_fails_api_requests(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            alh = pathlib.Path(td) / "agent-lens"
            home.mkdir(parents=True)
            alh.mkdir(parents=True)
            # Create a regular file at alh/logs so mkdir/open raises OSError
            (alh / "logs").write_text("blocker", encoding="utf-8")
            store = _StubStore(home)
            server = create_server(
                host="127.0.0.1",
                port=0,
                static_dir=None,
                store=store,  # type: ignore[arg-type]
                mock_only=False,
                agent_lens_home=alh,
                obs_cli_overrides={"log_to_stderr": False, "log_level": "DEBUG"},
            )
            port = server.server_port
            th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            th.start()
            try:
                st, hdrs, body = _http_request(port, "GET", "/api/health")
                self.assertEqual(st, 200)
                self.assertIn("x-request-id", hdrs)
                self.assertTrue(json.loads(body.decode("utf-8"))["ok"])
                deadline = time.monotonic() + 1.0
                while server.observability._server_writer.write_errors < 1 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertGreaterEqual(server.observability._server_writer.write_errors, 1)
            finally:
                server.shutdown()
                server.server_close()
                th.join(timeout=2)

    def test_regressions_deep_export_bridge_isolation_strict_json_and_head_501(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = pathlib.Path(td) / "home"
            alh1 = pathlib.Path(td) / "alh1"
            alh2 = pathlib.Path(td) / "alh2"
            home.mkdir(parents=True)
            store = _StubStore(home)

            # 1. Mock runtime rejects update_settings directly and LensHTTPServer rejects non-mock runtime when mock_only=True
            rt_mock = create_observability_runtime(home_dir=home, agent_lens_home=alh1, mock_only=True, attach_logger=False)
            st_m, res_m = rt_mock.update_settings({"telemetryEnabled": True})
            self.assertEqual(st_m, 403)
            self.assertEqual(res_m["error"], "mock_only_read_only")

            rt_live = create_observability_runtime(home_dir=home, agent_lens_home=alh1, mock_only=False, cli_overrides={"log_to_stderr": False, "log_level": "DEBUG", "telemetry_enabled": True})
            try:
                with self.assertRaises(ValueError):
                    create_server(host="127.0.0.1", port=0, static_dir=None, store=store, mock_only=True, observability=rt_live)  # type: ignore[arg-type]

                # 2. Direct dispatch_request("HEAD", ...) returns empty body + Content-Length; DELETE returns 501
                st_hd, hdrs_hd, body_hd = dispatch_request(
                    "HEAD",
                    "/api/observability/summary",
                    store,  # type: ignore[arg-type]
                    host="127.0.0.1:4318",
                    observability=rt_live,
                )
                self.assertEqual(st_hd, 200)
                self.assertEqual(body_hd, b"")
                self.assertGreater(int(hdrs_hd["Content-Length"]), 0)

                st_del, _, body_del = dispatch_request(
                    "DELETE",
                    "/api/observability/summary",
                    store,  # type: ignore[arg-type]
                    host="127.0.0.1:4318",
                    observability=rt_live,
                )
                self.assertEqual(st_del, 501)
                self.assertEqual(json.loads(body_del.decode("utf-8"))["error"], "method_not_implemented")

                # 3. Strict JSON rejects NaN/Infinity in POST body and existing settings.json; giant int & IPv4 errorName dropped cleanly
                st_nan, _, body_nan = dispatch_request(
                    "POST",
                    "/api/observability/events",
                    store,  # type: ignore[arg-type]
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                    body=b'{"schemaVersion":1,"events":[{"event":"ui.web_vital","route":"/","props":{"metric":"LCP","value":NaN,"rating":"good"}}]}',
                    observability=rt_live,
                )
                self.assertEqual(st_nan, 400)
                self.assertEqual(json.loads(body_nan.decode("utf-8"))["error"], "invalid_json_body")

                st_bad_ev, res_bad_ev = rt_live.ingest_telemetry_events({
                    "schemaVersion": 1,
                    "clientSessionId": "cs_strictcheck123",
                    "events": [
                        {"event": "ui.web_vital", "route": "/", "props": {"metric": "LCP", "value": 10**400, "rating": "good"}},
                        {"event": "ui.error", "route": "/", "props": {"errorName": "192.0.2.7", "message": "oops", "source": "window.error"}},
                    ],
                })
                self.assertEqual(st_bad_ev, 200)
                self.assertEqual(res_bad_ev["accepted"], 0)
                self.assertEqual(res_bad_ev["dropped"], 2)

                # NaN in existing settings.json fails closed 409
                cfg_p = home / ".config" / "agent-lens" / "settings.json"
                cfg_p.parent.mkdir(parents=True, exist_ok=True)
                cfg_p.write_text('{"observability":{"slowRequestMs":NaN}}', encoding="utf-8")
                st_409, res_409 = rt_live.update_settings({"telemetryEnabled": True})
                self.assertEqual(st_409, 409)
                self.assertEqual(res_409["error"], "invalid_existing_settings")

                # 4. Deep export validation drops container values in scalar fields & strips unknown telemetry props
                logs_dir = alh1 / "logs"
                logs_dir.mkdir(parents=True, exist_ok=True)
                (logs_dir / "server.jsonl").write_text(
                    json.dumps({"schemaVersion": 1, "ts": "2026-12-31T00:00:00.000Z", "tsMs": 1, "level": "INFO", "event": "log", "message": {"unexpected": "user@localhost"}}) + "\n"
                    + json.dumps({"schemaVersion": 1, "ts": "2026-12-31T00:00:00.000Z", "tsMs": 2, "level": "INFO", "event": "log", "message": "clean"}) + "\n",
                    encoding="utf-8",
                )
                (logs_dir / "telemetry.jsonl").write_text(
                    json.dumps({"schemaVersion": 1, "ts": "2026-12-31T00:00:00.000Z", "tsMs": 1, "clientSessionId": "cs_export12345678", "locale": "en", "theme": "paper", "event": "ui.action", "route": "/", "props": {"action": "ask_submit", "unexpected": "leak"}}) + "\n",
                    encoding="utf-8",
                )
                _, exp_bytes = rt_live.build_export_bundle(port=4318)
                exp_doc = json.loads(exp_bytes.decode("utf-8"))
                self.assertEqual(len(exp_doc["recentLogs"]), 1)
                self.assertEqual(exp_doc["recentLogs"][0]["message"], "clean")
                self.assertEqual(len(exp_doc["recentTelemetry"]), 1)
                self.assertNotIn("unexpected", exp_doc["recentTelemetry"][0]["props"])

                # 5. Multi-listener logger isolation: logs during listener 2 request do not write to listener 1; mock ctx does not write to live listener
                rt_live2 = create_observability_runtime(home_dir=home, agent_lens_home=alh2, mock_only=False, cli_overrides={"log_to_stderr": False, "log_level": "DEBUG"})
                try:
                    c2, tok2 = begin_request_context(method="GET", raw_path="/api/health", owner_runtime=rt_live2)
                    try:
                        _get_logger().info("scoped_to_listener_two")
                    finally:
                        end_request_context(tok2)
                    cm, tokm = begin_request_context(method="POST", raw_path="/api/observability/events", suppress_disk_write=True, owner_runtime=rt_live2)
                    try:
                        _get_logger().error("must_never_hit_disk")
                    finally:
                        end_request_context(tokm)
                finally:
                    rt_live2.close()
                # Post-close writer refuses further writes
                self.assertFalse(rt_live2._server_writer.write_line(b'{"after":"close"}\n'))
                l1_txt = (alh1 / "logs" / "server.jsonl").read_text(encoding="utf-8")
                l2_txt = (alh2 / "logs" / "server.jsonl").read_text(encoding="utf-8")
                self.assertNotIn("scoped_to_listener_two", l1_txt)
                self.assertIn("scoped_to_listener_two", l2_txt)
                self.assertNotIn("must_never_hit_disk", l2_txt)
                self.assertNotIn('"after":"close"', l2_txt)
            finally:
                rt_live.close()

            # 6. Early 501 error on /api/* emits traceparent alongside X-Request-Id (and omits Server-Timing)
            srv = create_server(host="127.0.0.1", port=0, static_dir=None, store=store, mock_only=True)  # type: ignore[arg-type]
            th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            th.start()
            try:
                st_501, hdrs_501, _ = _http_request(srv.server_port, "DELETE", "/api/observability/summary")
                self.assertEqual(st_501, 501)
                self.assertIn("x-request-id", hdrs_501)
                self.assertIn("traceparent", hdrs_501)
                self.assertNotIn("server-timing", hdrs_501)
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=2)

            # 7. Concurrent settings updates serialize cleanly under lock and backup failure aborts write
            cfg_p = home / ".config" / "agent-lens" / "settings.json"
            cfg_p.write_text(json.dumps({"keep": 1}), encoding="utf-8")
            rt_conc = create_observability_runtime(home_dir=home, agent_lens_home=alh1, mock_only=False, cli_overrides={"log_to_stderr": False}, attach_logger=False)
            try:
                # Backup failure (backup_root is a regular file) must fail 500 and NOT overwrite settings.json
                bad_bak = pathlib.Path(td) / "not_a_dir"
                bad_bak.write_text("file", encoding="utf-8")
                st_bf, res_bf = rt_conc.update_settings({"telemetryEnabled": True}, backup_root=bad_bak)
                self.assertEqual(st_bf, 500)
                self.assertEqual(res_bf["error"], "settings_backup_failed")
                self.assertEqual(json.loads(cfg_p.read_text(encoding="utf-8")), {"keep": 1})

                # Concurrent mutations keep valid JSON
                good_bak = home / ".tmp" / "backups"
                results: list[int] = []

                def _worker(ms: int) -> None:
                    st_w, _ = rt_conc.update_settings({"slowRequestMs": ms}, backup_root=good_bak)
                    results.append(st_w)

                threads = [threading.Thread(target=_worker, args=(100 + i,)) for i in range(6)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=5)
                self.assertEqual(results, [200] * 6)
                final_cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
                self.assertEqual(final_cfg["keep"], 1)
                self.assertIn(final_cfg["observability"]["slowRequestMs"], range(100, 106))
            finally:
                rt_conc.close()

            # 8. cli.py validates --log-level strictly (exits 2 on invalid value)
            import contextlib
            import io

            parser = _build_cli_parser()
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    parser.parse_args(["serve", "--log-level", "INFO", "--log-level", "INVALID"])
            self.assertEqual(cm.exception.code, 2)

            # 9. Surgical regressions: unsafe viewportBucket/overviewMode/clientSessionId/span.name,
            #    mid-request enablement suppression, direct mock injection, malformed-header traceparent, 1e999/surrogate settings
            from lens_data.settings import _pos_int

            self.assertEqual(_pos_int(1e400, 10), 10)
            ctx_sp, tok_sp = begin_request_context(method="GET", raw_path="/api/health")
            try:
                with trace_span("192.0.2.7"):
                    marker = 1
                self.assertEqual(marker, 1)
                self.assertEqual(ctx_sp.spans[0]["name"], "span")
            finally:
                end_request_context(tok_sp)

            alh_reg = pathlib.Path(td) / "alh_reg"
            rt_reg = create_observability_runtime(
                home_dir=home,
                agent_lens_home=alh_reg,
                mock_only=False,
                cli_overrides={"log_to_stderr": False, "telemetry_enabled": True},
                attach_logger=False,
            )
            try:
                # Direct mock dispatch with non-mock runtime raises ValueError
                with self.assertRaises(ValueError):
                    dispatch_request("GET", "/api/observability/summary", store, host="127.0.0.1:4318", mock_only=True, observability=rt_reg)  # type: ignore[arg-type]

                # Direct DELETE without Host returns 501 (parity with socket handler)
                st_d501, _, body_d501 = dispatch_request("DELETE", "/api/observability/summary", store)  # type: ignore[arg-type]
                self.assertEqual(st_d501, 501)
                self.assertEqual(json.loads(body_d501.decode("utf-8"))["error"], "method_not_implemented")

                # Unsafe viewportBucket / overviewMode stripped; unsafe clientSessionId rejected
                st_cs, _ = rt_reg.ingest_telemetry_events({
                    "schemaVersion": 1,
                    "clientSessionId": "cs_ghp_1234567890abcdef",
                    "events": [{"event": "ui.action", "route": "/", "props": {"action": "ask_submit"}}],
                })
                self.assertEqual(st_cs, 400)

                st_vb, res_vb = rt_reg.ingest_telemetry_events({
                    "schemaVersion": 1,
                    "clientSessionId": "cs_safeclient12345",
                    "events": [
                        {"event": "ui.app_boot", "route": "/", "props": {"viewportBucket": "ghp_1234567890abcdef"}},
                        {"event": "ui.route_view", "route": "/", "props": {"overviewMode": "ghp_1234567890abcdef"}},
                    ],
                })
                self.assertEqual(st_vb, 200)
                self.assertEqual(res_vb["accepted"], 2)
                tel_txt = (alh_reg / "logs" / "telemetry.jsonl").read_text(encoding="utf-8")
                self.assertNotIn("ghp_1234567890abcdef", tel_txt)

                # Entry-time suppress_disk_write honored even if telemetry_enabled is True mid-request
                alh_sup = pathlib.Path(td) / "alh_sup"
                rt_sup = create_observability_runtime(
                    home_dir=home,
                    agent_lens_home=alh_sup,
                    mock_only=False,
                    cli_overrides={"log_to_stderr": False, "telemetry_enabled": True},
                    attach_logger=False,
                )
                try:
                    c_sup, t_sup = begin_request_context(
                        method="POST",
                        raw_path="/api/observability/events",
                        suppress_disk_write=True,
                        owner_runtime=rt_sup,
                    )
                    try:
                        st_sup, res_sup = rt_sup.ingest_telemetry_events({
                            "schemaVersion": 1,
                            "clientSessionId": "cs_safeclient12345",
                            "events": [{"event": "ui.action", "route": "/", "props": {"action": "ask_submit"}}],
                        })
                        self.assertEqual(st_sup, 200)
                        self.assertEqual(res_sup["accepted"], 0)
                        self.assertFalse(res_sup["telemetryEnabled"])
                    finally:
                        end_request_context(t_sup)
                    self.assertFalse((alh_sup / "logs").exists())
                finally:
                    rt_sup.close()

                # 1e999 and escaped surrogate in settings.json map to 409 invalid_existing_settings
                for bad_json in ('{"observability":{"slowRequestMs":1e999}}', '{"note":"\\ud800"}'):
                    cfg_p.write_text(bad_json, encoding="utf-8")
                    st_bad, res_bad = rt_reg.update_settings({"telemetryEnabled": True})
                    self.assertEqual(st_bad, 409)
                    self.assertEqual(res_bad["error"], "invalid_existing_settings")
            finally:
                rt_reg.close()

            # Malformed header on /api/* emits both X-Request-Id and traceparent (omits Server-Timing)
            import socket as _socket

            srv_mh = create_server(host="127.0.0.1", port=0, static_dir=None, store=store, mock_only=True)  # type: ignore[arg-type]
            th_mh = threading.Thread(target=srv_mh.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            th_mh.start()
            try:
                with _socket.create_connection(("127.0.0.1", srv_mh.server_port), timeout=5) as sock:
                    sock.sendall(b"GET /api/observability/summary HTTP/1.1\r\nBadHeaderNoColon\r\n\r\n")
                    raw_mh = sock.recv(4096).decode("latin-1")
                self.assertTrue(raw_mh.startswith("HTTP/1.1 400"))
                low_mh = raw_mh.lower()
                self.assertIn("x-request-id:", low_mh)
                self.assertIn("traceparent:", low_mh)
                self.assertNotIn("server-timing:", low_mh)
            finally:
                srv_mh.shutdown()
                srv_mh.server_close()
                th_mh.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
