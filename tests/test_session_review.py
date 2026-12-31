"""Contracts for a read-only session review, its source links and optional association."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import tempfile
from threading import Event, Thread
import unittest
from unittest.mock import patch

from lens_data.matter_ledger.http_api import handle_matters_post_api
from lens_data.matter_ledger.store import SqliteLedgerStore
from lens_data.server import create_server, dispatch_request
from lens_data.session_archive import archive_path, browse, sync_archive
from lens_data.session_review import indexed_usage, review_turns, skill_descriptions
from lens_data.session_store import SessionStore
from lens_data import external_sessions, review_cursor, session_answers, turn_recaps
from lens_data.usage_stats import _aggregate_from_rollups, _open_cache_db


class TestSessionReview(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.data = self.home / "usage"
        env = patch.dict(os.environ, XDG_DATA_HOME=str(self.home / "data"),
                         XDG_CONFIG_HOME=str(self.home / "config"), AGENT_LENS_HOME=str(self.data))
        env.start()
        self.addCleanup(env.stop)
        self.path = self.home / ".codex/archived_sessions/orchid.jsonl"
        self.path.parent.mkdir(parents=True)
        self.skill = self.home / ".agents/skills/garden/SKILL.md"
        self.skill.parent.mkdir(parents=True)
        self.skill.write_text("---\nname: garden\ndescription: Identifies flowers by their leaves.\n---\nPrivate body.")
        self.store = SessionStore(home_dir=self.home)
        self.sid = "codex:orchid"
        self.path.write_text("".join(json.dumps(record) + "\n" for record in [
            {"type": "session_meta", "payload": {"id": "orchid", "cwd": str(self.home / "orchid-studio")}},
            self.message("developer", "Private developer instructions", "2026-12-24T21:00:00Z"),
            self.message("user", "Review Orchid Studio", "2026-12-24T23:40:00Z"),
            {"type": "response_item", "timestamp": "2026-12-24T23:50:00Z",
             "payload": {"type": "function_call", "name": "read_file", "call_id": "leaf",
                         "arguments": json.dumps({"path": str(self.skill)})}},
            self.message("assistant", "Waiting on a sample.", "2026-12-24T23:54:00.001999Z"),
            self.message("assistant", "The leaf matches.", "2026-12-25T02:04:00Z"),
            self.message("user", "Recheck tomorrow", "2026-12-26T08:00:00Z"),
        ]))

    @staticmethod
    def message(role, body, stamp):
        return {"type": "response_item", "timestamp": stamp,
                "payload": {"type": "message", "role": role, "content": [{"type": "text", "text": body}]}}

    def test_review_projection_bounded_and_time_faithful(self):
        rows = review_turns([
            (1, "user", "🌿" * 1350, "2026-12-24T23:59:59.999999Z"),
            (1, "assistant", "a" * 520, "2026-12-25T00:00:00Z"),
            (2, "user", "unanswered", "invalid"),
            (3, "skill", "garden", ""),
        ])
        self.assertEqual(len(rows[0]["prompt"]), 1201)
        self.assertNotIn("reply", rows[0])
        self.assertEqual(len(rows[0]["revision"]), 64)
        self.assertEqual(rows[0]["replies"][0] - rows[0]["at"], 1)
        self.assertIsNone(rows[1]["at"])
        self.assertNotIn("reply", rows[1])
        self.assertEqual(rows[2]["role"], "skill")
        self.assertFalse(rows[2]["replies"])

    def test_native_and_archive_review_share_turns_and_exclude_instructions(self):
        original = self.path.read_bytes()
        native = browse(self.home, sid=self.sid, turn=None, view="review")
        self.assertEqual(native["first"], 2)
        self.assertEqual(len(native["reviewTurns"]), 2)
        self.assertNotIn("reply", native["reviewTurns"][0])
        self.assertNotIn("recap", native["reviewTurns"][0])
        self.assertEqual(len(native["reviewTurns"][0]["replies"]), 2)
        self.assertNotIn("reply", native["reviewTurns"][1])
        self.assertEqual(self.path.read_bytes(), original)
        sync_archive(self.home)
        self.path.unlink()
        archived = browse(self.home, sid=self.sid, turn=None, view="review")
        self.assertEqual(archived["reviewTurns"], native["reviewTurns"])
        self.assertNotIn("reviewTurns", browse(self.home, sid=self.sid))
        source = browse(self.home, sid=self.sid, turn=1, view="turn")
        self.assertEqual([m["role"] for m in source["messages"]], ["user", "assistant", "assistant"])
        status, headers, body = dispatch_request(
            "GET", "/api/conversations?id=codex:orchid&turn=latest&view=review", self.store,
            host="localhost", agent_lens_home=self.data,
        )
        self.assertEqual(status, 200)
        self.assertIn("no-store", headers["Cache-Control"])
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        self.assertNotIn(b"Private developer", body)
        self.assertIsNone(json.loads(body)["usage"])
        self.assertFalse((self.data / "usage_cache_v1.sqlite").exists())

    def review(self):
        status, _, body = dispatch_request(
            "GET", "/api/conversations?id=" + self.sid + "&turn=latest&view=review",
            self.store, host="localhost", agent_lens_home=self.data,
        )
        self.assertEqual(status, 200)
        return json.loads(body)

    def recap_request(self, target, *, origin="http://localhost", mock_only=False):
        status, headers, body = dispatch_request(
            "POST", "/api/conversations/recap", self.store, host="localhost",
            origin=origin, body=json.dumps(target).encode(), mock_only=mock_only, agent_lens_home=self.data,
        )
        self.assertIn("no-store", headers["Cache-Control"])
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        return status, json.loads(body)

    def test_recaps_bind_to_complete_exchange_and_keep_originals_out_of_storage(self):
        path = turn_recaps._path(self.home)
        original = self.path.read_bytes()
        ask = "Examine the orchid project"
        answer = "The leaf provided a positive identification."
        with patch("lens_data.recap_model.installation", return_value=self.home), \
                patch("lens_data.recap_model.model.complete", side_effect=[ask, answer]) as complete:
            review = self.review()
            self.assertEqual(review["messages"], [])
            self.assertEqual(review["recapMode"], "local")
            self.assertFalse(path.exists())
            complete.assert_not_called()
            row = review["reviewTurns"][0]
            target = dict(id=self.sid, turn=1, revision=row["revision"])
            status, progress = self.recap_request(target)
            self.assertEqual(status, 202)
            self.assertEqual(progress["ask"], ask)
            self.assertNotIn("recap", progress)
            self.assertFalse(path.exists())
            data = json.loads(complete.call_args.args[1][-1]["content"])
            self.assertEqual(data, {"current_input": "Review Orchid Studio"})
            status, done = self.recap_request(target)
            self.assertEqual(status, 200)
            self.assertEqual(done["recap"], {"ask": ask, "answer": answer})
            evidence = json.loads(complete.call_args.args[1][-1]["content"])
            self.assertEqual(evidence["assistant_replies_in_order"], ["Waiting on a sample.", "The leaf matches."])
            self.assertEqual(evidence["request_to_address"], ask)
            self.assertEqual(self.review()["reviewTurns"][0]["recap"], done["recap"])
            self.assertEqual(self.recap_request(target), (200, done))
            self.assertEqual(complete.call_count, 2)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for private in [b"Review Orchid Studio", b"Waiting on a sample.", b"The leaf matches.", b"Private developer"]:
            self.assertNotIn(private, path.read_bytes())
        self.assertFalse(archive_path(self.home).exists())
        self.assertEqual(original, self.path.read_bytes())
        # A changed intermediate message invalidates both the conclusion and
        # the context of the next short follow-up, even if the last reply matches.
        self.path.write_bytes(original.replace(b"Waiting on a sample.", b"Evaluating a cutting."))
        fresh = self.review()["reviewTurns"]
        for previous, changed in zip(review["reviewTurns"], fresh):
            self.assertNotEqual(changed["revision"], previous["revision"])
            self.assertNotIn("recap", changed)
        self.assertEqual(self.recap_request(target)[0], 409)

    def test_recaps_keep_period_facts_separate_and_leave_unanswered_inputs_unanswered(self):
        row, later = self.review()["reviewTurns"]
        target = dict(id=self.sid, turn=1, revision=row["revision"])
        before = dict(target, fromMs=row["at"], untilMs=row["replies"][1])
        after = dict(target, fromMs=row["replies"][1], untilMs=later["at"])
        with patch("lens_data.recap_model.installation", return_value=self.home), \
                patch("lens_data.recap_model.model.complete", side_effect=[
                    "Examine the orchid project", "A specimen is still needed.",
                    "A leaf confirmed the identification.", "Check the orchid again tomorrow",
                ]) as complete:
            self.assertEqual(self.recap_request(before)[0], 202)
            status, early = self.recap_request(before)
            self.assertEqual(status, 200)
            self.assertEqual(early["recap"]["answer"], "A specimen is still needed.")
            self.assertNotIn("The leaf matches.", str(complete.call_args))
            self.assertNotIn("recap", self.review()["reviewTurns"][0])
            status, late = self.recap_request(after)
            self.assertEqual(status, 200)
            self.assertNotIn("Waiting on a sample.", str(complete.call_args))
            self.assertNotEqual(early["recap"]["answer"], late["recap"]["answer"])
            self.assertEqual(early["recap"]["ask"], late["recap"]["ask"])
            with turn_recaps._LOCK:
                self.assertEqual(self.recap_request(before), (200, early))
                self.assertEqual(self.recap_request(target), (202, {"ok": True, "busy": True}))
            status, pending = self.recap_request(dict(target, turn=2, revision=later["revision"]))
            self.assertEqual(status, 200)
            self.assertEqual(pending["recap"], {"ask": "Check the orchid again tomorrow", "answer": ""})
            self.assertIn("prior_context_only", str(complete.call_args))
            self.assertEqual(complete.call_count, 4)

    def test_active_turn_reuses_only_same_request_and_unchanged_periods(self):
        row = self.review()["reviewTurns"][0]
        target = dict(id=self.sid, turn=1, revision=row["revision"])
        window = dict(fromMs=row["at"], untilMs=row["replies"][1])
        with patch("lens_data.recap_model.installation", return_value=self.home), \
                patch("lens_data.recap_model.model.complete", side_effect=[
                    "Check orchid project evidence", "A specimen is still needed.",
                    "The leaf confirms the identification.", "The sample was later rejected.",
                ]) as complete:
            self.assertEqual(self.recap_request({**target, **window})[0], 202)
            early = self.recap_request({**target, **window})[1]["recap"]
            old = self.recap_request(target)[1]["recap"]
            self.assertNotEqual(early, old)
            records = self.path.read_text().splitlines()
            records.insert(-1, json.dumps(self.message(
                "assistant", "Correction, the sample was unsuitable.", "2026-12-25T08:00:00Z",
            )))
            self.path.write_text("\n".join(records) + "\n")
            # Simulate restarting the server. The local store has the approved
            # heading and old window. It must not return the old outcome.
            with patch("lens_data.turn_recaps._HEADINGS", {}):
                updated = self.review()["reviewTurns"][0]
                self.assertNotEqual(row["revision"], updated["revision"])
                self.assertEqual(updated["recapAsk"], old["ask"])
                self.assertNotIn("recap", updated)
                self.assertEqual(self.recap_request(target)[0], 409)
                target["revision"] = updated["revision"]
                self.assertEqual(self.recap_request({**target, **window})[1]["recap"], early)
                self.assertEqual(complete.call_count, 3)
                status, result = self.recap_request(target)
                self.assertEqual(status, 200)
                self.assertEqual(result["recap"], dict(ask=old["ask"], answer="The sample was later rejected."))
                self.assertEqual(complete.call_count, 4)
            self.path.write_text(self.path.read_text().replace("Review Orchid Studio", "Review a different plant"))
            new = self.review()["reviewTurns"][0]
            self.assertNotIn("recap", new)
            self.assertNotIn("recapAsk", new)

    def test_long_turn_rechecks_evidence_before_reusing_an_answer_after_an_append(self):
        def append(role, text, minute):
            event = self.message(role, text, "2026-12-26T10:%02d:00Z" % minute)
            with self.path.open("a") as stream:
                stream.write(json.dumps(event) + "\n")

        def target():
            row = self.review()["reviewTurns"][-1]
            self.assertNotIn("recap", row)
            return dict(id=self.sid, turn=row["turn"], revision=row["revision"])

        append("user", "Please deploy the desktop client.", 0)
        append("assistant", "The desktop client has been deployed. Try it now.", 1)
        for minute in range(2, 9):
            append("assistant", "Reviewing icon colors.", minute)
        first = target()
        with patch("lens_data.recap_model.installation", return_value=self.home), \
                patch("lens_data.recap_model.model.complete", side_effect=[
                    "Deploy the desktop client", "The desktop release is ready for use.",
                    "The client release was withdrawn after a failure.",
                ]) as complete:
            self.assertEqual(self.recap_request(first)[0], 202)
            previous = self.recap_request(first)[1]["recap"]
            append("assistant", "More icons are under review.", 9)
            updated = target()
            self.assertNotEqual(first["revision"], updated["revision"])
            self.assertEqual(self.recap_request(first)[0], 409)
            with patch("lens_data.turn_recaps._HEADINGS", {}):
                status, reused = self.recap_request(updated)
            self.assertEqual(status, 200)
            self.assertEqual(reused["recap"], previous)
            self.assertEqual(reused["revision"], updated["revision"])
            self.assertEqual(self.review()["reviewTurns"][-1]["recap"], previous)
            self.assertEqual(complete.call_count, 2)
            append("assistant", "Correction, the desktop client failed and was rolled back.", 10)
            status, changed = self.recap_request(target())
            self.assertEqual(status, 200)
            self.assertIn("withdrawn", changed["recap"]["answer"])
            self.assertIn("rolled back", str(complete.call_args))
            self.assertEqual(complete.call_count, 3)
        saved = turn_recaps._path(self.home).read_bytes()
        self.assertNotIn(b"Reviewing icon colors", saved)
        self.assertNotIn(b"Try it now", saved)

    def test_choice_uses_the_users_answer_as_intent_and_preserves_full_original(self):
        question = "测试需要临时显示预览窗口。你是否愿意继续？本次结束后会恢复。"
        choice = "同意，只限本次"
        records = self.path.read_text().splitlines()
        body = "<send_user_message_question_reply>" + json.dumps([{
            "question": question, "answer": choice,
        }]) + "</send_user_message_question_reply>"
        records.append(json.dumps(self.message("user", body, "2026-12-26T09:00:00Z")))
        self.path.write_text("\n".join(records) + "\n")
        row = self.review()["reviewTurns"][-1]
        exchange = turn_recaps.source(self.home, self.sid, row["turn"], row["revision"])
        self.assertEqual(exchange.prompt, choice)
        self.assertEqual(exchange.question, question)
        self.assertFalse(exchange.replies)
        self.assertNotIn("Recheck tomorrow", str(turn_recaps.model_input(exchange)))
        original = browse(self.home, sid=self.sid, turn=row["turn"], view="turn")["messages"]
        self.assertEqual(original[0]["body"], question + "\n" + choice)
        self.assertEqual(turn_recaps._user_input("Build the order list.\nKeep refunded orders hidden."),
                         ("Build the order list. Keep refunded orders hidden.", ""))

    def test_recap_route_rejects_arbitrary_inputs_and_does_not_cache_failures(self):
        target = dict(id=self.sid, turn=1, revision=self.review()["reviewTurns"][0]["revision"])
        self.assertEqual(self.recap_request(target, origin="http://localhost:9191")[0], 403)
        self.assertEqual(self.recap_request(target, origin="")[0], 403)
        self.assertEqual(self.recap_request(target, mock_only=True)[0], 403)
        for fields in ({"prompt": "write a story"}, {"fromMs": 0}, {"turn": True},
                       {"turn": 0}, {"fromMs": 100, "untilMs": 10}, {"revision": "bad"}):
            self.assertEqual(self.recap_request(dict(target, **fields))[0], 400)
        with patch("lens_data.recap_model.installation", return_value=None):
            self.assertEqual(self.recap_request(target)[0], 503)
        with patch("lens_data.recap_model.installation", return_value=self.home), \
                patch("lens_data.recap_model.model.complete", return_value="Review Orchid Studio") as complete:
            self.assertEqual(self.recap_request(target)[0], 422)
            self.assertEqual(complete.call_count, 2)
        self.assertFalse(turn_recaps._path(self.home).exists())

    def test_recap_validation_rejects_copies_invented_outcomes_and_tangents(self):
        exchange = turn_recaps.Exchange(
            1, "rev", "user", "Please update the address book before launch.",
            ("I'll prepare a patch for review.",), "", "full",
        )
        for answer in ["I'll prepare a patch for review.", "Deployed the change.",
                       "There are 37 contacts.", "A patch…", "First step. Second step."]:
            with self.assertRaises(turn_recaps.InvalidRecap):
                turn_recaps.validate(exchange, {"ask": "Amend the contact list", "answer": answer})
        followup = turn_recaps.Exchange(
            2, "rev", "user", "请把订单导出里的退款单去掉，先别发布。",
            ("我会先看。", "已排除退款订单，本地检查通过，暂未发布。") +
            tuple("另外正在整理首页图标。" for _ in range(28)) +
            ("更正，退款订单仍然出现在导出里，尚未修复。", "已把首页图标更新完成。"), "", "full",
        )
        prompt = turn_recaps.model_input(followup)
        self.assertNotIn("首页图标", str(prompt))
        self.assertNotIn("仍然出现", str(prompt))
        reply = turn_recaps.model_input(followup, "从订单导出中排除退款单，暂缓发布")
        self.assertIn("仍然出现在导出里", str(reply))
        self.assertNotIn("已把首页图标更新完成", str(reply))

    def test_long_recap_separates_a_reported_result_from_adjacent_plans(self):
        prompt = "请替换桌面版，方便我测试和反馈。"
        title = "替换桌面版以便试用"
        updates = (
            "我会先备份旧包以便回退。",
            "桌面版已经替换，签名也核对过了。现在可以试用。另一个服务的迁移还在进行。",
            *("正在整理首页图标。" for _ in range(8)),
            "我会在下次替换桌面版时保留实验开关。",
            "图标的颜色测试失败了。",
        )

        def evidence(*extra):
            exchange = turn_recaps.Exchange(1, "rev", "user", prompt, updates + extra, "", "full")
            return " ".join(turn_recaps._evidence(exchange, title))

        result = evidence()
        self.assertIn("桌面版已经替换", result)
        self.assertIn("现在可以试用", result)
        for unrelated in ("回退", "开关", "服务", "图标"):
            self.assertNotIn(unrelated, result)
        self.assertIn("已回滚", evidence("桌面版之后启动失败，已回滚。", "正在补齐图标。"))
        self.assertIn("已回滚", evidence("已回滚。"))
        self.assertIn("更正", evidence("更正，刚刚实际只更新了测试环境。"))
        english = turn_recaps.Exchange(
            2, "rev", "user", "Please deploy the desktop client.", (
                "I'll prepare a backup.", "The desktop client has been deployed. Try it now.",
                *("Reviewing the new icons." for _ in range(6)),
                "It was rolled back.", "I will deploy the desktop client with a feature flag.",
            ), "", "full",
        )
        report = " ".join(turn_recaps._evidence(english, "Deploy the desktop client"))
        self.assertIn("rolled back", report)
        self.assertNotIn("feature flag", report)

    def test_user_plans_are_not_evidence_of_the_assistants_stage(self):
        for ask, source, unsupported, supported in (
            ("增加店铺筛选，发布后由我验收", "已在本地实现，仍在等待审核，尚未发布。",
             "筛选开发完毕，目前待验收。", "本地已完成筛选功能，待审核，尚未发布。"),
            ("Prepare a release for acceptance", "The update is ready for review.",
             "The change is awaiting user acceptance.", "The change is pending review."),
        ):
            exchange = turn_recaps.Exchange(1, "rev", "user", ask, (source,), "", "full")
            with self.assertRaises(turn_recaps.InvalidRecap):
                turn_recaps.validate(exchange, {"ask": "Update filters", "answer": unsupported})
            actual = turn_recaps.validate(exchange, {"ask": "Update filters", "answer": supported})
            self.assertEqual(actual["answer"], supported)
        requested = "给订单报表加店铺筛选，发布后我会去验收。"
        response = "店铺筛选的本地开发完成，正在等待审核。"
        source = turn_recaps.Exchange(1, "rev", "user", requested, (response,), "", "full")
        material = turn_recaps.model_input(source, "给订单报表加店铺筛选，准备验收")[-1]
        self.assertIn("等待审核", material["content"])
        self.assertNotIn("验收", material["content"])
        short = turn_recaps.Exchange(1, "rev", "user", requested, ("我会试试。",), "", "full")
        self.assertIn("店铺筛选", turn_recaps.model_input(short, "给报表加店铺筛选")[-1]["content"])

    def test_usage_matches_agent_session_and_preserves_missing_prices(self):
        item = {"app": "Codex", "id": self.sid}
        self.assertIsNone(indexed_usage(self.home, self.data, item))
        self.assertFalse(self.data.exists())
        with closing(_open_cache_db(self.data)) as db:
            with db:
                db.executemany(
                    """INSERT INTO usage_events
                       (file_path, dedup_key, ts_ms, agent, session_id, model, workspace_id, workspace_label,
                        input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, provider_cost_usd)
                       VALUES (?, ?, ?, ?, ?, ?, 'one', 'one', 10, 20, 40, 5, ?)""", [
                        ("one", "a", 1798160000000, "codex", "orchid", "unknown-orchid", 0.25),
                        ("copy", "a", 1798160000000, "codex", self.sid, "unknown-orchid", 0.25),
                        ("one", "b", 1798170000000, "codex", self.sid, "unknown-orchid", None),
                        ("one", "c", 1798180000000, "claude", "orchid", "unknown-orchid", 850.0),
                        ("one", "d", 1798180000000, "codex", "orchid-two", "unknown-orchid", 851.0),
                    ],
                )
        # SQLite updates its volatile reader locks in -shm even in mode=ro.
        # Check every durable byte of the database and WAL and the exact file set.
        def state():
            return {p.name: None if p.name.endswith("-shm") else p.read_bytes() for p in self.data.iterdir()}

        before = state()
        seen = indexed_usage(self.home, self.data, item)
        self.assertEqual(before, state())
        self.assertEqual((seen["tokens"], seen["unpriced"], seen["samples"]), (150, 75, 2))
        self.assertEqual((seen["firstMs"], seen["lastMs"]), (1798160000000, 1798170000000))
        self.assertEqual(seen["costUsd"], 0.25)
        self.assertEqual([r["tokens"] for r in seen["intervals"]], [75, 75])
        self.assertEqual(sum(r["costUsd"] for r in seen["intervals"]), seen["costUsd"])
        self.assertIsNone(indexed_usage(self.home, self.data, dict(item, id="claude:orchid")))

    def test_missing_price_survives_provider_amount_in_any_order(self):
        base = ("codex", "new-model", "workspace", "Orchid", 1, 15, 0, 0, 0, 0, 0, 0, 0)
        paid = (495100, *base, 0.5, 0, 0, 0, 0)
        unknown = (495101, *base, 0.0, 15, 0, 0, 0)
        for rows in ([paid, unknown], [unknown, paid]):
            summary, trends, models, agents, projects = _aggregate_from_rollups(
                rows, [], {}, {}, need_trends=True, granularity="day"
            )
            self.assertEqual(summary["totalCostUsd"], 0.5)
            self.assertEqual(models[0]["pricingMatch"], "unknown")
            self.assertEqual(sum(d.get("unpricedTokens", 0) for d in trends), 15)
            self.assertEqual(next(a for a in agents if a["agent"] == "codex")["unpricedTokens"], 15)
            self.assertEqual(projects[0]["unpricedTokens"], 15)

    def _run(self):
        return session_answers.session_projection(self.store, self.sid, None, self.data, review=True)

    def test_review_wait_timeout_is_retryable_and_never_stored(self):
        with patch.object(session_answers, "session_projection", side_effect=session_answers.ReviewBusy):
            status, headers, body = dispatch_request(
                "GET", "/api/answers/session?id=codex:orchid&view=review", self.store,
                host="localhost", agent_lens_home=self.data,
            )
        self.assertEqual(status, 503)
        self.assertIn("no-store", headers["Cache-Control"])
        self.assertEqual(json.loads(body), {"ok": False, "error": "review_busy"})

    def test_compact_run_defers_only_individual_calls_and_binds_the_selected_turn(self):
        path = "/api/answers/session?id=codex:orchid&view=review"

        def get(suffix="", expected=200):
            status, headers, body = dispatch_request(
                "GET", path + suffix, self.store, host="localhost", agent_lens_home=self.data,
            )
            self.assertEqual(status, expected)
            self.assertIn("no-store", headers["Cache-Control"])
            self.assertNotIn("Access-Control-Allow-Origin", headers)
            return json.loads(body)

        for invalid in ("-1", "0", "01", "10e1", "all", "99999999999"):
            get("&records=" + invalid, 400)
        get("&records=3", 404)
        self.assertEqual(get("&records=summary"), get())
        extra = [
            {"type": "response_item", "timestamp": "2026-12-26T08:01:00Z",
             "payload": {"type": "custom_tool_call", "name": "exec", "call_id": "petal", "input": "private"}},
            {"type": "event_msg", "timestamp": "2026-12-26T08:01:01Z", "payload": {
                "type": "item_completed", "item": {"type": "FileChange", "id": "petal", "status": "completed",
                                                   "changes": {"/private/plant.txt": {"diff": "private patch"}}}}},
        ]
        with self.path.open("a") as log:
            for msg in extra:
                log.write(json.dumps(msg) + "\n")
        with patch.object(session_answers, "_INLINE_RECORDS", 1):
            complete = get()
            brief = get("&records=summary")
            self.assertNotIn("records", brief)
            self.assertEqual(brief["editRecords"], [
                {"turn": 2, "files": ["plant.txt"], "fileCount": 1, "result": "completed"},
            ])
            self.assertNotIn("private patch", json.dumps(brief))
            for key in complete.keys() - {"records"}:
                self.assertEqual(brief[key], complete[key], key)
            for i in (1, 2):
                one = get("&records=" + str(i))
                self.assertEqual(one["turns"], [complete["turns"][i - 1]])
                self.assertEqual(one["records"], [r for r in complete["records"] if r["turn"] == i])
                self.assertEqual(one["recordRevisions"][str(i)], brief["recordRevisions"][str(i)])
            self.path.write_text(self.path.read_text().replace("plant.txt", "stems.txt"))
            revised = get("&records=summary")
            self.assertEqual(brief["recordRevisions"]["1"], revised["recordRevisions"]["1"])
            self.assertNotEqual(brief["recordRevisions"]["2"], revised["recordRevisions"]["2"])

    def test_review_reuses_only_complete_reads_and_refreshes_metadata(self):
        original = self.path.read_bytes()
        stat = self.path.stat()
        with patch.object(external_sessions, "_parse_codex_run", wraps=external_sessions._parse_codex_run) as parse:
            first = self._run()
            first["turns"][0]["userPrompt"] = "mutated"
            self.skill.write_text("---\nname: garden\ndescription: Recognizes orchids.\n---\nPrivate body.")
            again = self._run()
            self.assertEqual(again["turns"][0]["userPrompt"], "Review Orchid Studio")
            self.assertEqual(again["skillDescriptions"], {"garden": "Recognizes orchids."})
            self.assertEqual(parse.call_count, 1)
            # Equal-size edits with a restored mtime must invalidate the old projection.
            self.path.write_bytes(original.replace(b"Review Orchid", b"Review Violet"))
            os.utime(self.path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            self.assertEqual(self._run()["turns"][0]["userPrompt"], "Review Violet Studio")
            self.assertEqual(parse.call_count, 2)
            self.path.write_bytes(original + b"{broken\n")
            for _ in range(2):
                self.assertTrue(self._run()["evidencePartial"])
            self.assertEqual(parse.call_count, 4)
            self.path.write_bytes(original)
            with patch.object(session_answers, "_REVIEW_ENTRY_BYTES", 1):
                self.assertEqual(self._run(), self._run())
            self.assertEqual(parse.call_count, 6)
            self.assertEqual(self._run(), self._run())
            self.assertEqual(parse.call_count, 7)

    def test_verified_append_preserves_open_calls_and_rejects_rewritten_prefix(self):
        def add(*rows):
            with self.path.open("a") as stream:
                for row in rows:
                    stream.write(json.dumps(row) + "\n")

        def call(key, kind, **fields):
            return {"type": "response_item", "timestamp": "2026-12-26T08:01:10Z",
                    "payload": {"type": kind, "call_id": key, **fields}}

        def verify(data):
            full = external_sessions._load_codex_detail(
                "orchid", self.home, (), (), journal=session_answers.SessionJournal(
                    max_events=session_answers._REVIEW_EVENTS),
                review_bytes=session_answers._REVIEW_BYTES, watch=lambda path: None,
            )
            for field in ("turns", "records", "toolUsage", "runUsage", "runWindow", "unverifiedWrappers",
                          "nestedToolUsage", "evidencePartial", "recordsLimited", "measuredTokens"):
                self.assertEqual(data.get(field), full.get(field), field)

        add(call("grow", "custom_tool_call", name="exec", input="private command that must not persist"))
        with patch.object(review_cursor, "_MIN_BYTES", 0), patch.object(review_cursor, "_latest", None), \
                patch.object(review_cursor, "_release", None):
            try:
                first = self._run()
                self.assertEqual(first["unverifiedWrappers"], 1)
                self.assertIsNotNone(review_cursor._latest)
                self.assertNotIn("private command", str(review_cursor._latest.run.journal.events))
                add({"type": "event_msg", "timestamp": "2026-12-26T08:01:11Z", "payload": {
                    "type": "item_completed", "item": {"type": "CommandExecution", "id": "grow",
                        "status": "completed", "command": "ls", "exit_code": 0}}},
                    call("grow", "custom_tool_call_output", output="Script completed"),
                    call("third", "function_call", name="mcp__garden__identify", arguments="{}"))
                original = external_sessions.CodexRun.feed
                seen = []
                def count(run, event):
                    seen.append(event["type"])
                    original(run, event)
                with patch.object(external_sessions.CodexRun, "feed", count):
                    second = self._run()
                self.assertEqual(len(seen), 3)
                self.assertEqual(second["unverifiedWrappers"], 0)
                self.assertEqual(first["unverifiedWrappers"], 1)
                verify(second)
                add(call("third", "function_call_output", output="Done"))
                verify(self._run())
                self.path.write_text(self.path.read_text().replace("Review Orchid", "Review Violet"))
                add(call("last", "function_call", name="read_file", arguments="{}"))
                seen.clear()
                with patch.object(external_sessions.CodexRun, "feed", count):
                    changed = self._run()
                self.assertEqual(len(seen), len(self.path.read_text().splitlines()))
                self.assertEqual(changed["turns"][0]["userPrompt"], "Review Violet Studio")
                verify(changed)
                # A valid record lacking a newline is not a safe continuation boundary.
                self.path.write_bytes(self.path.read_bytes().rstrip(b"\n"))
                verify(self._run())
                self.assertIsNone(review_cursor._latest)
                self.path.write_bytes(self.path.read_bytes() + b"\n")
                with patch.object(review_cursor, "_MAX_STATE", 1):
                    verify(self._run())
                self.assertIsNone(review_cursor._latest)
            finally:
                if review_cursor._release:
                    review_cursor._release.cancel()

    def test_first_appended_record_over_budget_retains_the_verified_prefix(self):
        with self.path.open("a") as stream:
            stream.write(json.dumps({"type": "response_item", "timestamp": "2026-12-26T08:01:00Z",
                                     "payload": {"type": "function_call", "name": "read_file",
                                                 "call_id": "orchid", "arguments": "{}"}}) + "\n")
        size = self.path.stat().st_size
        with patch.object(review_cursor, "_MIN_BYTES", 0), patch.object(review_cursor, "_latest", None), \
                patch.object(review_cursor, "_release", None), patch.object(session_answers, "_REVIEW_BYTES", size):
            try:
                before = self._run()
                self.assertIsNotNone(review_cursor._latest)
                with self.path.open("a") as stream:
                    stream.write(json.dumps(self.message("user", "Over the limit", "2026-12-26T10:00:00Z")) + "\n")
                after = self._run()
                self.assertTrue(after["evidencePartial"])
                self.assertEqual(after["turns"], before["turns"])
                self.assertEqual(after["records"], before["records"])
                self.assertEqual(after["records"], self._run()["records"])
                self.assertIsNone(review_cursor._latest)
            finally:
                if review_cursor._release:
                    review_cursor._release.cancel()

    def test_overlapping_reviews_share_a_read_only_after_verifying_the_full_append(self):
        started, waiting, release = Event(), Event(), Event()
        read = external_sessions._rollout_lines

        def pause(*args, **kwargs):
            for i, raw in enumerate(read(*args, **kwargs)):
                if not i:
                    started.set()
                    self.assertTrue(release.wait(5))
                yield raw

        with patch.object(external_sessions, "_rollout_lines", side_effect=pause) as calls, \
                ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self._run)
            self.assertTrue(started.wait(5))
            with session_answers._REVIEW_LOCK:
                job = next(f for (key, _), f in session_answers._REVIEW_FLIGHTS.items() if key[1] == str(self.path))
            wait = job.ready.wait
            with patch.object(job.ready, "wait", side_effect=lambda timeout: waiting.set() or wait(timeout)):
                second = pool.submit(self._run)
                try:
                    self.assertTrue(waiting.wait(5))
                    with self.path.open("a") as log:
                        log.write(json.dumps(self.message("user", "New request", "2026-12-26T09:00:00Z")) + "\n")
                finally:
                    release.set()
                left, right = first.result(timeout=5), second.result(timeout=5)
            self.assertEqual(len(left["turns"]), 3)
            self.assertEqual(left["turns"], right["turns"])
            self.assertEqual(calls.call_count, 1)
            self.assertEqual(self._run()["turns"], right["turns"])
            self.assertEqual(calls.call_count, 1)

    def test_extended_run_and_skill_descriptions_are_scoped(self):
        with patch("lens_data.session_store.FULL_TRANSCRIPT_BYTE_BUDGET", 600):
            def read(extra):
                status, headers, body = dispatch_request(
                    "GET", "/api/answers/session?id=codex:orchid" + extra, self.store,
                    host="localhost", agent_lens_home=self.data,
                )
                self.assertEqual(status, 200)
                self.assertIn("no-store", headers["Cache-Control"])
                return json.loads(body)
            partial = read("")
            run = read("&view=review")
        self.assertTrue(partial["evidencePartial"])
        self.assertNotIn("skillDescriptions", partial)
        self.assertEqual(len(run["turns"]), 2)
        self.assertEqual(run["workspaceLabel"], "orchid-studio")
        self.assertEqual(run["skillDescriptions"], {"garden": "Identifies flowers by their leaves."})
        self.assertNotIn("Private body", json.dumps(run))
        self.assertNotIn(str(self.home), json.dumps(run["skillDescriptions"]))
        other = self.home / ".codex/skills/garden/SKILL.md"
        other.parent.mkdir(parents=True)
        other.write_text("---\ndescription: A different package.\n---")
        self.assertEqual(skill_descriptions(self.home, run), {})
        other.unlink()
        self.skill.unlink()
        private = self.home / "private"
        private.write_text("---\ndescription: Never read this.\n---")
        self.skill.symlink_to(private)
        self.assertEqual(skill_descriptions(self.home, run), {})

    def test_claim_new_session_without_import_preserves_reference_and_rejects_bad_turns(self):
        sync_archive(self.home)
        ledger = SqliteLedgerStore(archive_path(self.home).with_name("ledger.db"))
        ledger.init_schema()
        topic = ledger.seed_matter("Check the leaves", project_group="Orchid Studio")
        live = self.path.with_name("cutting.jsonl")
        live.write_text(self.path.read_text().replace('"orchid"', '"cutting"'))

        def claim(session_id, **fields):
            return handle_matters_post_api(
                f"/api/matters/{topic.code}/claim",
                {"sessions": [{"sessionId": session_id, **fields}]},
                home_dir=self.home,
            )

        self.assertEqual(claim("codex:missing")[0], 400)
        self.assertEqual(claim("codex:cutting", turnIndex=3)[0], 400)
        self.assertEqual(ledger.list_traces(), [])
        for expected in (1, 0):
            status, result = claim("codex:cutting")
            self.assertEqual(status, 200, result.get("error"))
            self.assertEqual(result["claimedSessionCount"], expected)
        self.assertEqual([t.raw_ref for t in ledger.list_traces()], ["session://codex:cutting"])

    def test_review_opens_inline_and_suggests_but_does_not_auto_claim(self):
        from playwright.sync_api import sync_playwright

        sync_archive(self.home)
        ledger = SqliteLedgerStore(archive_path(self.home).with_name("ledger.db"))
        ledger.init_schema()
        ledger.seed_matter("Review other samples", project_group="Lilac Studio")
        ledger.seed_matter("Archived review", project_group="Orchid Studio", status_gate="resolved",
                           outcome="achieved")
        server = create_server(port=0, store=self.store, agent_lens_home=self.data)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://localhost:{server.server_port}/sessions?session=codex%3Aorchid&lang=zh-CN"
        def local_completion(home, messages):
            self.assertEqual(home, self.home)
            record = json.loads(messages[-1]["content"])
            if "current_input" in record:
                return ("Inspect the orchid project" if "Orchid" in record["current_input"]
                        else "Schedule a follow-up inspection")
            if "The leaf matches." in str(record):
                return "The sample was identified by its leaf."
            return "The assessment still needs a specimen."

        with patch("lens_data.recap_model.installation", return_value=self.home), \
                patch("lens_data.recap_model.model.complete", side_effect=local_completion), \
                sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(viewport={"width": 1440, "height": 900}, timezone_id="UTC", has_touch=True)
            page.set_default_timeout(9000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(url)
            page.locator(".review-execution").wait_for()
            self.assertFalse(page.locator(".review-matters, .review-suggestion").count())
            topic = ledger.seed_matter("Check the flower sample", project_group="Orchid Studio",
                                       next_action="Compare the leaves")
            page.reload()
            suggestion = page.locator("[data-slot=suggested-matter]")
            suggestion.wait_for()
            self.assertIn(topic.seed_text, suggestion.inner_text())
            self.assertFalse(page.locator(".review-matters").count())
            self.assertEqual(ledger.list_traces(), [])
            self.assertNotIn("助手最后回复", page.locator(".review-progress").inner_text())
            self.assertEqual(page.locator(".review-exchange").count(), 2)
            page.get_by_text("The sample was identified by its leaf.", exact=True).wait_for()
            self.assertNotIn("The leaf matches.", page.locator(".review-progress").inner_text())
            self.assertIn("Inspect the orchid project", page.locator(".review-progress").inner_text())
            self.assertIn("未记录回复", page.locator(".review-exchange").first.inner_text())
            skill = page.locator(".review-skill-name").first
            skill.hover()
            hint = page.locator(".review-skill-hint")
            hint.wait_for()
            self.assertIn("Identifies flowers", hint.inner_text())
            progress = page.locator(".review-progress").bounding_box()
            self.assertGreaterEqual(hint.bounding_box()["x"], progress["x"] + progress["width"])
            hint.hover()
            self.assertTrue(hint.is_visible())
            page.keyboard.press("Escape")
            hint.wait_for(state="hidden")
            page.set_viewport_size({"width": 390, "height": 844})
            skill.tap()
            hint.locator(".review-hint-run").tap()
            page.locator(".review-log-entry [data-turn-number][aria-expanded=true]").wait_for()
            self.assertIn("garden", page.locator(".review-log-meta option:checked").inner_text())
            page.locator("[data-action=read-review]").click()
            page.set_viewport_size({"width": 1440, "height": 900})
            page.locator(".review-periods button").first.click()
            first_turn = page.locator(".review-exchange-head").first
            page.get_by_text("The assessment still needs a specimen.", exact=True).wait_for()
            self.assertNotIn("Waiting on a sample.", first_turn.inner_text())
            self.assertNotIn("identified by its leaf", first_turn.inner_text())
            first_turn.click()
            page.locator(".review-source").wait_for()
            self.assertIn("Waiting on a sample.", page.locator(".review-source").inner_text())
            page.locator("[data-action=open-run]").click()
            page.locator(".review-log-entry").first.wait_for()
            self.assertGreater(page.locator(".review-log").bounding_box()["width"], 900)
            self.assertFalse(page.locator(".review-overview").count())
            self.assertEqual(page.locator('[role="dialog"]').count(), 0)
            self.assertEqual(page.url, url)
            page.locator("[data-action=read-review]").click()
            self.assertEqual(page.locator('.review-periods button[aria-pressed="true"]').count(), 1)
            suggestion.locator(".review-dismiss").click()
            self.assertFalse(page.locator(".review-matters, .review-suggestion").count())
            self.assertEqual(ledger.list_traces(), [])
            ledger.seed_matter("Inspect the roots", project_group="Orchid Studio")
            page.reload()
            choice = suggestion.locator("select")
            choice.wait_for()
            self.assertEqual(choice.input_value(), "")
            confirm = suggestion.locator("[data-action=link-suggestion]")
            self.assertTrue(confirm.is_disabled())
            self.assertEqual(choice.locator("option").count(), 3)
            choice.select_option(value=topic.code)
            self.assertEqual(ledger.list_traces(), [])
            confirm.click()
            page.locator(".review-matter").wait_for()
            self.assertEqual(ledger.get_matter(topic.code).next_action, "Compare the leaves")
            self.assertEqual(len(ledger.list_traces()), 1)
            self.assertEqual(ledger.list_traces()[0].raw_ref, "session://codex:orchid")
            page.reload()
            page.locator(".review-matter").wait_for()
            self.assertEqual(page.locator(".review-suggestion").count(), 0)
            self.assertEqual(len(ledger.list_traces()), 1)
            self.assertEqual(errors, [])
            browser.close()
