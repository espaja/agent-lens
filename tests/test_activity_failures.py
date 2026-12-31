"""Read-only failure triage and explicit context compactions."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from lens_data import activity, activity_failures, session_answers
from lens_data.compactions import Compactions
from lens_data.server import dispatch_request
from lens_data.session_store import SessionStore, parse_transcript_file


def event(step, kind, **kwargs):
    return {"type": kind, "step_index": step, "status": "DONE",
            "created_at": "2026-06-10T12:%02d:%02dZ" % divmod(step, 60), **kwargs}


def run(cmd):
    return {"name": "run_command", "args": {"CommandLine": json.dumps(cmd)}}


def plan(step, *calls):
    return event(step, "PLANNER_RESPONSE", tool_calls=list(calls))


def result(step, code, output=""):
    return event(step, "GENERIC", exit_code=code, content=output)


def dump(path, records):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))


class LocalSignals(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        env = patch.dict(os.environ, XDG_DATA_HOME=str(self.home / "data"),
                         XDG_CONFIG_HOME=str(self.home / "config"), AGENT_LENS_HOME=str(self.home / "usage"))
        env.start()
        self.addCleanup(env.stop)
        self.store = SessionStore(home_dir=self.home)
        self.path = self.home / ".gemini/antigravity/brain/flower/.system_generated/logs/transcript.jsonl"
        self.codex = self.home / ".codex/archived_sessions/orchid.jsonl"
        self.start = event(1, "USER_INPUT", content="Prepare the private garden report")
        self.reply = event(20, "PLANNER_RESPONSE", content="A private reply")

    def request(self, tail="id=flower", method="GET", **kwargs):
        status, headers, body = dispatch_request(
            method, "/api/activity/failures?" + tail, self.store, host="localhost", **kwargs,
        )
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        return status, json.loads(body)

    def review(self, rows):
        dump(self.path, [self.start, *rows])
        original = self.path.read_bytes()
        with patch.object(activity, "recent_sessions", return_value={"sessions": [{"id": "flower"}]}):
            status, data = self.request()
        self.assertEqual(status, 200)
        self.assertEqual(original, self.path.read_bytes())
        self.assertNotIn("private", json.dumps(data))
        return data

    def test_follow_a_mixed_call_outside_the_last_32_to_a_verified_background_completion(self):
        rows = [
            plan(2, {"name": "update_focus"}, run("python3 -c 'print(Path(\"private.txt\").read())'")),
            event(3, "GENERIC", content="Updated the focus"),
            result(4, 1, "AttributeError: 'PosixPath' object has no attribute 'read'"),
            plan(5, run("python3 -c 'print(Path(\"private.txt\").read_text())'")),
            event(6, "GENERIC", status="RUNNING", content=(
                "Created At: 12:00:06\nTool is running as a background task with task id: demo/task-6\n")),
            event(7, "SYSTEM_MESSAGE", content=(
                '<SYSTEM_MESSAGE>\n[Message] timestamp=12:00:07 sender=demo/task-6 priority=HIGH '
                'content=Task id "demo/task-6" finished with result:\nDuration: 1s\nCommand exited with code 0.\n')),
            self.reply,
            *[plan(i, {"name": "read_file"}) for i in range(21, 70)],
        ]
        data = self.review(rows)
        self.assertEqual(data["total"], 1)
        [issue] = data["failures"]
        self.assertEqual(issue["step"], 4)
        self.assertEqual(issue["cause"], "path_read")
        self.assertEqual(issue["method"], "read_text")
        self.assertEqual(issue["program"], "python3")
        self.assertEqual(issue["turn"], 1)
        self.assertEqual(issue["retry"], {"at": "2026-06-10T12:00:07Z", "code": 0, "step": 7})
        feed = activity._parse_tail_file(self.path, self.path.stat().st_size)
        self.assertEqual(issue["key"], feed["latestFailure"]["key"])
        self.assertNotIn(issue["key"], [e["key"] for e in feed["events"]])
        for change in (
            {3: plan(5, run("python3 -c 'print(Path(\"different.txt\").read_text())'"))},
            {0: plan(2, run("python3 script"), run("python3 -c 'print(Path(\"private.txt\").read())'"))},
            {5: dict(rows[5], type="GENERIC")},
            {5: dict(rows[5], content=rows[5]["content"].replace("task-6", "task-8"))},
            {5: dict(rows[5], content=rows[5]["content"].replace("sender=demo/task-6", "sender=demo/task-9"))},
        ):
            altered = [change.get(i, row) for i, row in enumerate(rows)]
            self.assertNotIn("retry", self.review(altered)["failures"][0])

    def test_a_reply_or_an_unrelated_success_never_clears_a_failure(self):
        first = run("python3 private.py")
        base = [plan(2, first), result(3, 1, "SyntaxError: broken private content")]
        data = self.review(base + [plan(4, run("python3 other.py")), result(5, 0), self.reply])
        [failure] = data["failures"]
        self.assertEqual(failure["step"], 3)
        self.assertEqual(failure["cause"], "syntax")
        self.assertIn("replyAt", failure)
        self.assertNotIn("retry", failure)
        for gap in (event(4, "USER_INPUT", content="Different request"), plan(4, first, first)):
            tail = [plan(5, first), result(6, 0)] if gap["type"] == "USER_INPUT" else [result(5, 0)]
            self.assertNotIn("retry", self.review(base + [gap] + tail)["failures"][0])
        self.assertNotIn("retry", self.review(base + [plan(4, first), self.reply])["failures"][0])
        later = self.review(base + [plan(4, first), result(5, 124), self.reply])
        self.assertEqual(later["failures"][0]["retry"]["code"], 124)
        self.assertEqual(later["failures"][1]["cause"], "timeout")
        self.assertEqual(self.review(base + [plan(4, first), result(5, 0)])["failures"][0]["retry"]["code"], 0)

    def test_codex_receipts_keep_call_identity_and_sensitive_text_local(self):
        def item(n, kind, key, **values):
            return {"type": "response_item", "timestamp": "2026-06-10T12:01:%02dZ" % n,
                    "payload": {"type": kind, "call_id": key, **values}}
        args = json.dumps({"cmd": "python3 private.py"})
        records = [item(0, "message", "ask", role="user", content="Read the sample"),
                   item(1, "function_call", "one", name="exec_command", arguments=args),
                   item(2, "function_call_output", "one", output="Exit code: 1\nPermission denied: private"),
                   item(3, "function_call", "two", name="exec_command", arguments=args),
                   item(4, "function_call_output", "three", output="Exit code: 0")]
        dump(self.codex, records)
        with patch.object(activity, "recent_sessions", return_value={"sessions": [{"id": "codex:orchid"}]}):
            status, a = self.request("id=codex:orchid")
            self.assertEqual(status, 200)
            self.assertNotIn("private", json.dumps(a))
            self.assertNotIn("retry", a["failures"][0])
            self.assertEqual(a["failures"][0]["cause"], "permission")
            dump(self.codex, records + [item(5, "function_call_output", "two", output="Exit code: 0")])
            _, b = self.request("id=codex:orchid")
            self.assertEqual(b["failures"][0]["retry"]["code"], 0)

    def test_failure_endpoint_requires_a_current_local_session_and_rejects_changes(self):
        dump(self.path, [self.start, plan(2, run("python3 private.py")), result(3, 1)])
        for query in ("", "id=../flower", "id=flower&id=", "id=flower&path=other"):
            self.assertEqual(self.request(query)[0], 400)
        self.assertEqual(self.request(origin="http://localhost:9998")[0], 403)
        self.assertEqual(self.request(sec_fetch_site="cross-site")[0], 403)
        self.assertEqual(self.request(mock_only=True)[0], 404)
        self.assertEqual(self.request(method="POST", origin="http://localhost")[0], 405)
        with patch.object(activity, "recent_sessions", return_value={"sessions": []}):
            self.assertEqual(self.request()[0], 404)

        def changed(*args, **kwargs):
            self.path.write_bytes(self.path.read_bytes() + b"\n")
            return [], False, 0

        with patch.object(activity, "recent_sessions", return_value={"sessions": [{"id": "flower"}]}), \
                patch.object(activity_failures, "read_messages", side_effect=changed):
            self.assertEqual(self.request()[0], 404)

    def test_context_compaction_deduplicates_codex_checkpoints_without_counting_calls(self):
        def point(kind, seconds, **payload):
            return {"type": kind, "timestamp": "2026-06-10T12:00:%02dZ" % seconds, "payload": payload}
        receipt = {"type": "ContextCompaction", "id": "native-receipt"}
        rows = [
            point("session_meta", 0, id="orchid"),
            point("response_item", 1, type="message", role="user", content="Review the garden"),
            point("event_msg", 2, type="item_started", item=receipt),
            point("compacted", 3, message="private summary", window_id="w1"),
            point("event_msg", 3, type="item_completed", item=receipt),
            point("event_msg", 3, type="item_completed", item=receipt),
            point("compacted", 4, message="next private summary", window_id="w2"),
            point("compacted", 4, message="replayed", window_id="w2"),
            point("event_msg", 4, type="context_compacted"),
            point("event_msg", 12, type="item_completed", item=dict(receipt, id="later")),
            point("response_item", 13, type="message", role="assistant", content="Done"),
        ]
        dump(self.codex, rows)

        def get():
            return session_answers.session_projection(self.store, "codex:orchid", None, self.home / "usage",
                                                       review=True, records="summary")
        first = get()
        self.assertEqual(first["compactions"]["count"], 3)
        self.assertEqual(len(first["compactions"]["times"]), 3)
        self.assertFalse(first["compactions"]["partial"])
        self.assertNotIn("private", str(first))
        self.assertEqual(first["records"], [])
        self.assertEqual(len(first["turns"]), 1)
        self.assertEqual(first["turns"][0]["toolCallCount"], 0)
        with self.codex.open("ab") as f:
            f.write(b"{malformed}\n")
            f.write(json.dumps(point("compacted", 20, message="not returned")).encode() + b"\n")
        self.assertEqual(get()["compactions"]["count"], 4)
        self.assertTrue(get()["compactions"]["partial"])

    def test_only_explicit_native_compactions_count(self):
        text = "# Resuming from a compaction\n\nAlready summarized."
        rows = [self.start, event(2, "CHECKPOINT", content="User saved progress"),
                event(3, "CHECKPOINT", content=text, status="RUNNING"),
                event(4, "PLANNER_RESPONSE", content=text),
                event(5, "CHECKPOINT", content=text), event(5, "CHECKPOINT", content=text)]
        dump(self.path, rows)
        counts = parse_transcript_file(self.path)["compactions"]
        self.assertEqual(counts["count"], 1)
        self.assertEqual(len(counts["times"]), 1)
        for folder, sid, event_type, payload in (
            (".claude/projects/demo", "claude:flower", "system", {"subtype": "compact_boundary", "uuid": "evt"}),
            (".pi/agent/sessions/demo", "pi:flower", "compaction", {"id": "evt"}),
        ):
            path = self.home / folder / "flower.jsonl"
            hit = {"type": event_type, **payload, "timestamp": "2026-06-10T12:01:00Z"}
            dump(path, [hit, hit, {"type": "summary", "summary": "Unrelated summary"}])
            projection = session_answers.session_projection(self.store, sid, None, self.home / "usage", review=True)
            self.assertEqual(projection["compactions"]["count"], 1)
        counts = Compactions()
        counts.add("checkpoint", None)
        self.assertEqual(counts.report(), {"count": 1, "times": [], "partial": False})
