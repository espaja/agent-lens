"""Evidence boundaries for the on-demand context compaction review."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from lens_data import compaction_review
from lens_data.server import dispatch_request
from lens_data.session_archive import _find_native_source, read_messages
from lens_data.session_review import review_turns
from lens_data.session_store import SessionStore


def stamp(i):
    return "2026-06-10T12:%02d:%02d.000Z" % divmod(i, 60)


def record(i, kind, **payload):
    return {"type": kind, "timestamp": stamp(i), "payload": payload}


def message(i, text, role="user", key=None):
    return record(i, "response_item", role=role, type="message", id=key, content=[{"type": "input_text", "text": text}])


def usage(response, turn="same", tokens=400_000):
    return {"response_id": response, "turn_id": turn, "usage": {"input_tokens": tokens},
            "turn_token_usage": {"input_tokens": 80_000_000}}


def checkpoint(i, history, **extra):
    return record(i, "compacted", window_id="window-" + str(i), compaction_response_id=str(i),
                  replacement_history=history, **extra)


def save(path, rows):
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")


class CompactionReview(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        env = patch.dict(os.environ, XDG_DATA_HOME=str(self.home / "data"),
                         XDG_CONFIG_HOME=str(self.home / "config"), AGENT_LENS_HOME=str(self.home / "usage"))
        env.start()
        self.addCleanup(env.stop)
        self.store = SessionStore(home_dir=self.home)
        self.path = self.home / ".codex/archived_sessions/flower.jsonl"
        self.sid = "codex:flower"

    def api(self, query="id=codex:flower&turn=1", method="GET", **kw):
        status, headers, body = dispatch_request(method, "/api/conversations/compactions?" + query, self.store,
                                                 host="localhost", **kw)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        return status, json.loads(body)

    def inspect(self, rows, turn=1):
        save(self.path, rows)
        original = self.path.read_bytes()
        result = compaction_review.inspect_compactions(self.home, self.sid, turn)
        self.assertIsNotNone(result)
        self.assertEqual(original, self.path.read_bytes())
        return result

    def test_one_checkpoint_receipt_and_three_distinct_token_measures(self):
        ask = message(1, "private user input", key="private-id")
        answer = message(2, "private public reply", "assistant")
        later = message(8, "future reply", "assistant")
        saved = {"assistant_messages": [{"text": text, "complete": True} for text in
                                       ["private public reply", "future reply", "private hidden content"]],
                 "assistant_messages_incomplete": True}
        item = checkpoint(3, [
            ask["payload"], {"type": "message", "role": "developer", "content": "private"},
            {"type": "function_call_output", "output": "private"},
            {"type": "compaction", "encrypted_content": "private"},
        ], retained_context=saved, latest_token_usage_record=usage("3"))
        reset = record(4, "event_msg", type="token_count", info={
            "last_token_usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 38000},
            "total_token_usage": {"total_tokens": 90_000_000}})
        receipt = record(4, "event_msg", type="item_completed", item={"type": "ContextCompaction", "id": "private"})
        source = [ask, answer, item, reset, receipt, receipt, record(6, "token_usage_record", **usage("6", tokens=25000)), later]
        save(self.path, source)
        # A previously cached transcript must not short-circuit checkpoint parsing.
        rows = review_turns(read_messages(_find_native_source(self.home, self.sid))[0])
        status, result = self.api()
        self.assertEqual(status, 200)
        self.assertNotIn("private", str(result))
        self.assertNotIn("future reply", str(result))
        self.assertNotIn("window-3", str(result))
        self.assertFalse(result["partial"])
        self.assertEqual(result["checks"][0]["revision"], rows[0]["revision"])
        self.assertEqual(result["checks"][0]["states"], ["direct"])
        [point] = result["events"]
        self.assertEqual((point["before"], point["after"], point["next"]), (400000, 38000, 25000))
        self.assertEqual(point["replyRefs"], {"1": [0]})
        self.assertEqual(point["storedReplies"], 3)
        self.assertTrue(point["encrypted"])
        self.assertTrue(point["repliesIncomplete"])
        self.assertEqual((point["replies"], point["results"]), (0, 1))
        self.assertEqual(self.api()[1], result)

    def test_repeated_prompts_truncation_and_local_copies_do_not_prove_delivery(self):
        a, b, c, d = (message(i, txt, key=str(i)) for i, txt in enumerate(
            ["Keep this", "Keep this", "Check the map", "Another long instruction"], 1))
        rc = {"user_messages": [
            {"message_id": "3", "text": "Check the map", "complete": True},
            {"message_id": "4", "text": "Another", "complete": False},
        ]}
        facts = self.inspect([a, b, c, d,
            checkpoint(5, [a["payload"], b["payload"], c["payload"], d["payload"]]),
            checkpoint(6, [a["payload"], dict(b["payload"], content="Changed instruction")], retained_context=rc),
            checkpoint(7, [b["payload"], {"type": "message", "role": "assistant", "content": "Check the map"}]),
            record(8, "event_msg", type="context_compacted"),
            record(11, "event_msg", type="context_compacted"),
            message(12, "Later user request"), checkpoint(14, []),
        ], turn=4)
        self.assertEqual([row["states"] for row in facts["checks"]], [
            ["direct", "direct", "unmatched", "unknown"],
            ["direct", "changed", "direct", "unknown"],
            ["direct", "recorded", "unmatched", "unknown"],
            ["direct", "partial", "unmatched", "unknown"],
        ])

    def test_no_guessing_for_duplicate_text_or_clipped_input_prefixes(self):
        long = "A" * 1250
        old, new = message(1, "OK"), message(2, "OK")
        r = self.inspect([old, new, message(3, long + " one", key="q"),
                          checkpoint(4, [old["payload"], message(3, long + " two", key="q")["payload"]])], turn=3)
        self.assertEqual([c["states"][0] for c in r["checks"]], ["unmatched", "unmatched", "changed"])
        self.assertEqual(r["checks"][2]["differences"], {"0": [1251, 1254]})

    def test_search_continuation_only_uses_scrubbed_original_user_text(self):
        prefix = "界" * 1201
        original = message(1, prefix + "Check the final condition password=example-for-redaction", key="q")
        history = [dict(original["payload"], content=prefix + "checkpoint-only text")]
        facts = self.inspect([original, checkpoint(2, history)])
        [check] = facts["checks"]
        self.assertEqual(check["promptTail"], "Check the final condition password=<REDACTED_SECRET>")
        self.assertNotIn("checkpoint-only", str(facts))
        self.assertNotIn("example-for-redaction", str(facts))
        with patch.object(compaction_review, "_SEARCH_CHARS", 4):
            [limited] = self.api()[1]["checks"]
        self.assertNotIn("promptTail", limited)
        self.assertEqual(len(limited["unindexed"]), 64)

    def test_only_original_difference_offsets_are_exposed_and_count_code_points(self):
        body = "🧭 保留日期，禁止发布，需复核。"
        ask = message(1, body, key="q")
        missing = "禁止发布，"
        rc = {"user_messages": [{"message_id": "q", "text": body[:5], "complete": False}]}
        facts = self.inspect([ask,
            checkpoint(2, [dict(ask["payload"], content=body.replace(missing, ""))]),
            checkpoint(3, [], retained_context=rc),
            checkpoint(4, [ask["payload"]], retained_context=rc),
        ])
        [row] = facts["checks"]
        self.assertEqual(row["states"], ["changed", "partial", "direct"])
        self.assertEqual(body[slice(*row["differences"]["0"])], missing)
        self.assertEqual(row["differences"]["1"], [5, len(body)])
        self.assertNotIn("2", row["differences"])
        self.assertNotIn("禁止发布", str(facts))

    def test_adjacent_compaction_requests_and_malformed_records_are_not_next_model_inputs(self):
        facts = self.inspect([message(1, "Begin"), checkpoint(2, [], latest_token_usage_record=usage("2")),
                              record(3, "token_usage_record", **usage("4")),
                              checkpoint(4, [], latest_token_usage_record=usage("4")),
                              record(5, "event_msg", type="token_count", info={
                                  "last_token_usage": {"input_tokens": False, "output_tokens": 0, "total_tokens": 20}})])
        self.assertIsNone(facts["events"][0].get("next"))
        self.assertIsNone(facts["events"][1].get("after"))
        with self.path.open("ab") as stream:
            stream.write(b"{broken}\n")
        self.assertTrue(self.api()[1]["partial"])

    def test_explicit_provider_counts_without_verifiable_request_history(self):
        for folder, sid, item in (
            (".pi/agent/sessions/project", "pi:flower", {"type": "compaction", "id": "event-id",
             "tokensBefore": 48123, "tokensAfter": 333, "summary": "private-note"}),
            (".claude/projects/project", "claude:flower", {"type": "system", "subtype": "compact_boundary",
             "uuid": "event-id", "compactMetadata": {"preTokens": 48123, "postTokens": 333}}),
        ):
            path = self.home / folder / "flower.jsonl"
            save(path, [{"type": "message", "timestamp": stamp(1),
                         "message": {"role": "user", "content": "Keep my request."}},
                        dict(item, timestamp=stamp(2)), dict(item, timestamp=stamp(2))])
            result = compaction_review.inspect_compactions(self.home, sid, 1)
            [point] = result["events"]
            self.assertEqual((point["before"], point["after"]), (48123, 333))
            self.assertEqual(result["checks"][0]["states"], ["unknown"])
            self.assertNotIn("private-note", str(result))

    def test_usage_never_crosses_responses_turns_or_checkpoints(self):
        ask = message(1, "Keep every receipt")
        facts = self.inspect([ask,
            checkpoint(2, [], latest_token_usage_record=usage("wrong")),
            record(3, "event_msg", type="token_count", info={"last_token_usage": {"input_tokens": 500, "total_tokens": 510}}),
            checkpoint(4, [], latest_token_usage_record=usage("4")),
            record(5, "token_usage_record", **usage("next", turn="other")),
            checkpoint(6, [], latest_token_usage_record=usage("6", tokens=True)),
            record(7, "token_usage_record", **usage("6", tokens=965)),
            checkpoint(8, []), message(9, "Start over"), record(10, "token_usage_record", **usage("next")),
        ])
        self.assertEqual([p.get("before") for p in facts["events"]], [None, 400000, None, None])
        self.assertTrue(all(p.get("after") is None and p.get("next") is None for p in facts["events"]))

    def test_only_complete_unambiguous_visible_replies_can_be_linked(self):
        saved = [{"text": text, "complete": complete} for text, complete in
                 [("Same answer", True), ("Partial answer", False), ("Known", True)]]
        result = self.inspect([message(1, "Where"), message(2, "Same answer", "assistant"),
            message(3, "Same answer", "assistant"), message(4, "Partial answer", "assistant"),
            message(5, "Known", "assistant"), checkpoint(6, [], retained_context={"assistant_messages": saved})])
        self.assertEqual(result["events"][0]["replyRefs"], {"1": [3]})

    def test_native_quote_requires_an_exact_numbered_request(self):
        path = self.home / ".gemini/antigravity/brain/flower/.system_generated/logs/transcript.jsonl"
        save(path, [
            {"type": "USER_INPUT", "created_at": stamp(1), "content": "Preserve A"},
            {"type": "USER_INPUT", "created_at": stamp(2), "content": "Preserve B"},
            {"type": "CHECKPOINT", "step_index": 3, "created_at": stamp(3), "status": "DONE",
             "input_tokens": 500, "cache_read_tokens": 2000, "output_tokens": 315,
             "content": "# Resuming from a compaction\n# User Requests\n1. Preserve A\n\n# Notes\nPreserve B"},
            {"type": "PLANNER_RESPONSE", "created_at": stamp(4), "input_tokens": 400, "cache_read_tokens": 200},
        ])
        status, result = self.api("id=flower&turn=2")
        self.assertEqual(status, 200)
        self.assertEqual([c["states"] for c in result["checks"]], [["quoted"], ["unmatched"]])
        [point] = result["events"]
        self.assertEqual((point["before"], point.get("after"), point["next"]), (2500, None, 600))
        self.assertNotIn("Preserve", str(result))

    def test_endpoint_boundaries_and_changing_sources(self):
        ask = message(1, "Keep this")
        save(self.path, [ask, checkpoint(2, [ask["payload"]])])
        for bad in ("id=codex:flower", "turn=1", "id=../flower&turn=1", "id=codex:flower&turn=1&turn=2",
                    "id=codex:flower&turn=0", "id=codex:flower&turn=1&file=other", "id=codex:flower&turn=20001"):
            self.assertEqual(self.api(bad)[0], 400, bad)
        self.assertEqual(self.api(origin="https://example.test")[0], 403)
        self.assertEqual(self.api(mock_only=True)[0], 404)
        self.assertEqual(self.api(method="POST", origin="http://localhost")[0], 405)
        self.assertEqual(self.api("id=codex:flower&turn=2")[0], 404)
        with patch.object(compaction_review, "_REVIEW_BYTES", 24):
            self.assertEqual(self.api()[0], 404)
        def append(*args, **kwargs):
            result = read_messages(*args, **kwargs)
            with self.path.open("ab") as stream:
                stream.write(b"\n")
            return result
        with patch.object(compaction_review, "read_messages", side_effect=append):
            self.assertEqual(self.api()[0], 404)
        save(self.path, [ask, message(1, "Ambiguous time"), checkpoint(2, [])])
        self.assertEqual(self.api()[0], 404)
        save(self.path, [record(1, "session_meta", source="subagent"), ask, checkpoint(2, [])])
        self.assertEqual(self.api()[0], 404)
