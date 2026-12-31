"""Integration contracts for the local conversation archive and matter editor."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

from lens_data.matter_ledger.card import write_card
from lens_data.matter_ledger.http_api import get_matter_detail_api_payload, handle_matters_post_api
from lens_data.matter_ledger.store import LedgerError, SqliteLedgerStore
from lens_data.server import create_server, dispatch_request
from lens_data.session_archive import archive_path, browse, sync_archive
from lens_data.session_store import SessionStore
from lens_data.usage_stats import get_usage_summary


def pair(en, zh):
    return {"en": en, "zh-CN": zh}


def reviewed():
    return {
        "seedText": pair("Choose a delivery address", "选择收货地址"),
        "brief": pair("The price depends on the city.", "不同城市的到手价不同。"),
        "nextAction": pair("Confirm the city and district", "确认收货城市和区县"),
        "doneWhen": pair("The final price is confirmed.", "已核实到手价。"),
        "kind": "blocker",
        "summary": pair("The shop needs a delivery address", "商家需要收货地址"),
        "rawRef": "session://codex:delivery#turn=2",
    }


class ConversationTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        env = patch.dict(
            os.environ, XDG_DATA_HOME=str(self.home / "data"), XDG_CONFIG_HOME=str(self.home / "config")
        )
        env.start()
        self.addCleanup(env.stop)
        self.path = self.home / ".codex/archived_sessions/delivery.jsonl"
        self.path.parent.mkdir(parents=True)
        self.path.write_text(
            "".join(
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": role,
                            "content": [{"type": "text", "text": body}],
                        },
                    }
                )
                + "\n"
                for role, body in [
                    ("developer", "internal instruction"),
                    ("user", "Compare delivery options"),
                    ("assistant", "Which city?"),
                    ("user", "Check both districts"),
                    ("assistant", "**Shipping** is included. " + "a" * 1400 + " searchable ending"),
                ]
            )
        )
        self.ledger = archive_path(self.home).with_name("ledger.db")

    def test_complete_search_reimport_and_mock_isolation(self):
        native = self.path.read_bytes()
        first = sync_archive(self.home)
        self.assertEqual(first["messages"], 4)
        self.assertEqual(sync_archive(self.home)["updated"], 0)
        self.assertEqual(self.path.read_bytes(), native)
        self.path.write_bytes(native + b"\n")
        self.assertEqual(sync_archive(self.home)["updated"], 0)
        self.assertFalse(list(self.ledger.parent.glob("conversations.*.bak")))
        self.assertFalse(self.ledger.exists())
        self.assertEqual(browse(self.home, query="internal instruction")["total"], 0)
        hits = browse(self.home, query="searchable ending")["items"]
        self.assertEqual([(r["id"], r["hit"]) for r in hits], [("codex:delivery", 2)])
        with self.path.open("a") as stream:
            stream.write(json.dumps({"type": "message", "role": "user", "content": "Third question"}) + "\n")
        self.assertEqual(sync_archive(self.home)["updated"], 1)
        self.assertEqual(
            browse(self.home, sid="codex:delivery", turn=3)["messages"][0]["body"], "Third question"
        )
        self.assertTrue(list(self.ledger.parent.glob("conversations.*.bak")))
        sessions = SessionStore(home_dir=self.home)
        for mode, origin in ((True, "http://localhost"), (False, "https://example.org")):
            status, _, _ = dispatch_request(
                "POST",
                "/api/conversations/sync",
                sessions,
                mock_only=mode,
                host="localhost",
                origin=origin,
                body=b"{}",
            )
            self.assertEqual(status, 403)
        status, _, body = dispatch_request("GET", "/api/conversations", sessions, mock_only=True)
        self.assertNotIn(b"delivery", body)

    def test_card_is_atomic_idempotent_and_bound_to_turn(self):
        sync_archive(self.home)
        card = reviewed()
        self.assertTrue(write_card(card, home=self.home, dry_run=True)["ok"])
        self.assertFalse(self.ledger.exists())
        dated = dict(card, brief=pair("Delivery is due Dec 7", "预计 12 月 7 日到货"))
        self.assertTrue(write_card(dated, home=self.home, dry_run=True)["ok"])
        for bad in [
            dict(card, rawRef="session://codex:delivery#turn=3"),
            dict(card, kind=[]),
            dict(card, brief=pair("Delivery is due Dec 7", "预计 11 月 7 日到货")),
            dict(card, nextAction=pair("Still blocked", "等待中")),
            dict(card, brief=pair("There are 2 options", "有 3 种选择")),
            dict(card, seedText={"en": "Title"}),
            dict(card, extra=True),
        ]:
            with self.assertRaises(LedgerError):
                write_card(bad, home=self.home)
        result = write_card(card, home=self.home)
        code = result["code"]
        self.assertFalse(write_card(card, home=self.home)["updated"])
        store = SqliteLedgerStore(self.ledger, keep_open=True)
        self.addCleanup(store.close)
        with self.assertRaises(LedgerError):
            store.set_copy(code, "summary", "Delivery time", en="Arrives in 2 days", zh="3 天后到货")
        with self.assertRaises(LedgerError), store.transaction():
            store.seed_matter("Rollback example")
            store.seed_matter("Do not ship feat/raw-branch")
        self.assertEqual(len(store.query_profile()), 1)
        _, data = get_matter_detail_api_payload(code, home_dir=self.home)
        self.assertEqual(data["matter"]["needsMeReason"], "blocker")
        self.assertEqual(data["matter"]["copy"]["nextAction"], card["nextAction"])
        self.assertEqual(data["matter"]["linkedSessions"][0]["turnIndex"], 2)
        self.assertEqual(browse(self.home, sid="codex:delivery")["links"][0]["code"], code)
        update = dict(card, code=code, kind="progress", summary=pair("The city is confirmed", "城市已确认"))
        write_card(update, home=self.home)
        _, data = get_matter_detail_api_payload(code, home_dir=self.home)
        self.assertIsNone(data["matter"]["needsMeReason"])
        self.assertEqual(len(data["traces"]), 2)
        store.fold_matter(code, next_action="Check the final price")
        _, data = get_matter_detail_api_payload(code, home_dir=self.home)
        self.assertNotIn("nextAction", data["matter"]["copy"])
        store.append_trace(
            "Another quote",
            kind="context",
            matter_id=data["matter"]["id"],
            raw_ref="conversation://codex:delivery#turn=1",
        )
        self.assertEqual({link["turn"] for link in browse(self.home, sid="codex:delivery")["links"]}, {1, 2})

    def test_dated_summaries_do_not_become_original_messages(self):
        root = self.home / ".trae-cn/memory/projects/store"
        for day in ("02", "01"):
            part = root / ("202601" + day) / "session_memory_shop.jsonl"
            part.parent.mkdir(parents=True)
            event = {
                "message_id": day,
                "message_summary_time": f"2026-01-{day} 08:12:23",
                "intent": "Compare local delivery prices",
                "actions": ["Called the shop on " + day],
                "outcome": "Free shipping on " + day,
            }
            part.write_text((json.dumps(event) + "\n") * 2)
        report = sync_archive(self.home)
        self.assertEqual(report["found"], 2)
        self.assertEqual(report["failures"], [])
        self.assertEqual(sync_archive(self.home)["updated"], 0)
        item = browse(self.home, query="shipping on 02")["items"][0]
        self.assertEqual((item["summaries"], item["turns"], item["hit"]), (1, 2, 2))
        thread = browse(self.home, sid=item["id"], turn=2)
        self.assertTrue(thread["item"]["summaries"])
        self.assertFalse(thread["item"]["partial"])
        self.assertEqual([m["role"] for m in thread["messages"]], ["intent", "outcome", "actions"])
        self.assertEqual(thread["messages"][1]["body"], "Free shipping on 02")

    def test_codex_visible_conversation_survives_checkpoints(self):
        def final(text):
            return {
                "type": "response_item",
                "payload": {"type": "message", "phase": "final_answer", "role": "assistant", "content": text},
            }

        def prompt(text):
            return {"type": "message", "role": "user", "content": text}

        records = [
            prompt("Compare shipping fees"),
            {"type": "event_msg", "payload": {"type": "user_message", "message": "Compare shipping fees"}},
            prompt("<skill><name>compare</name><path>internal folder</path>internal directions</skill>"),
            prompt("<heartbeat>internal timer</heartbeat>"),
            prompt("<external_browser_tabs>internal browser state</external_browser_tabs>"),
            final("internal summary"),
            {"type": "event_msg", "payload": {"type": "token_count"}},
            {"type": "compacted", "payload": {"message": "Checkpoint: internal summary"}},
            final("The price depends on the district."),
            {"type": "event_msg", "payload": {"type": "task_complete"}},
            {"type": "compacted", "payload": {"message": "The price depends on the district."}},
            prompt(
                '<send_user_message_question_reply>[{"question":"Which area?","answer":"North"}]</send_user_message_question_reply>'
            ),
            prompt(
                "<user_shell_command><command>show</command><result>internal output</result></user_shell_command>"
            ),
            prompt('<image path="internal folder"></image>Check this quote'),
            prompt("## My request for Codex:\n<image></image>"),
            final(
                "<heartbeat><decision>DONT_NOTIFY</decision><message>internal status</message></heartbeat>"
            ),
            final("<heartbeat><decision>NOTIFY</decision><message>The quote is ready</message></heartbeat>"),
            final("<proposed_plan>Check the address</proposed_plan>"),
        ]
        self.path.write_text("".join(json.dumps(row) + "\n" for row in records))
        sync_archive(self.home)
        self.assertFalse(browse(self.home, query="internal")["total"])
        thread = browse(self.home, sid="codex:delivery")
        self.assertEqual(
            [(m["turn"], m["role"], m["body"]) for m in thread["messages"]],
            [
                (1, "user", "Compare shipping fees"),
                (2, "skill", "compare"),
                (2, "assistant", "The price depends on the district."),
                (3, "user", "Which area?\nNorth"),
                (4, "command", "show"),
                (5, "user", "Check this quote"),
                (6, "attachment", "image"),
                (6, "assistant", "The quote is ready"),
                (6, "assistant", "Check the address"),
            ],
        )

    def test_copy_rules_cannot_be_disabled_by_the_caller(self):
        store = SqliteLedgerStore(self.ledger)
        item = store.seed_matter("Delivery costs")
        for bad in (
            "feat/checkout",
            "修复 /var/log/app",
            "更新配置config.json文件",
            "Check 89abcde",
            "Close the loop",
            "拉通闭环",
            "https://example.org",
            "界" * 56,
        ):
            for action in (
                lambda: store.seed_matter(bad),
                lambda: store.fold_matter(item.code, new_brief=bad, is_auto=True),
                lambda: store.append_trace(bad, kind="progress"),
                lambda: store.update_gate(item.code, wake_condition=bad),
            ):
                with self.subTest(bad=bad), self.assertRaises(LedgerError):
                    action()
        for action, data in [
            ("seed", {"seedText": "feat/bad"}),
            ("buffer", {"summary": "bad.jsonl"}),
            (item.code + "/fold", {"nextAction": "Waiting for answers"}),
            (item.code + "/trace", {"summary": "see /tmp/branch"}),
            (item.code + "/external-chat", {"title": "Read it", "url": "https://"}),
            ("import", {"content": "title,brief\nFirst,ok\nSecond,feat/test"}),
        ]:
            status, _ = handle_matters_post_api(
                "/api/matters/" + action, dict(data, curated=False), home_dir=self.home
            )
            self.assertEqual(status, 400, action)
        self.assertEqual(len(store.query_profile()), 1)
        self.assertFalse(store.list_traces())
        store.append_trace("Delivery delayed", kind="blocker", matter_id=item.id, next_action="Call the shop")
        store.append_trace(
            "Old report", kind="progress", matter_id=item.id, occurred_at=1, next_action="Ask the driver"
        )
        self.assertEqual(store.get_matter(item.code).next_action, "Call the shop")
        self.assertTrue(store.query_profile(item.code)[0].has_open_blocker)

    def test_matters_and_chat_use_shared_design_tokens(self):
        src = Path(__file__).resolve().parents[1] / "web/src"
        css = (src / "styles/matters.css").read_text()
        tokens = (src / "styles/tokens.css").read_text()
        defined = set(re.findall(r"(--[\w-]+)\s*:", tokens))
        used = set(re.findall(r"var\((--[\w-]+)", css))
        self.assertFalse(used - defined)
        self.assertTrue({"--reader-width", "--reader-rail", "--text-body", "--radius-composer"} <= used)
        self.assertNotRegex(css, r"(?i)#[a-f0-9]{3,8}\b|(?:rgba?|hsla?|oklch)\(|font-size:\s*\d")
        for component in ("MattersView", "ConversationArchive", "ConversationText"):
            self.assertNotRegex((src / f"components/{component}.tsx").read_text(), r"\bstyle\s*=\s*\{")

    def test_real_workspace_layout_and_navigation(self):
        from playwright.sync_api import sync_playwright

        sync_archive(self.home)
        code = write_card(reviewed(), home=self.home)["code"]
        store = SqliteLedgerStore(self.ledger)
        store.fold_matter(code, category="Store")
        store.seed_matter("Pick a book", category="Books", next_action="Read the first page")
        store.seed_matter("Delivered order", category="Store", status_gate="resolved", outcome="achieved")
        server = create_server(
            port=0, store=SessionStore(home_dir=self.home), agent_lens_home=self.home / "bounties"
        )
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        layout = """() => {
          const visible = e => e.getBoundingClientRect().height && e.getBoundingClientRect().width;
          const root = document.querySelector('.mt-shell');
          const errors = [];
          if (document.documentElement.scrollHeight > innerHeight || document.documentElement.scrollWidth > innerWidth)
            errors.push('outer scroll');
          if (/\\{[a-zA-Z]+\\}|(?:sessions|matters)\\.\\w+\\./.test(root.innerText)) errors.push('untranslated copy');
          const canvas = root.querySelector('.mt-detail-canvas');
          if (canvas && visible(canvas)) {
            const view = root.querySelector('.mt-workspace').getBoundingClientRect();
            const rect = canvas.getBoundingClientRect();
            if (rect.width > 768 || Math.abs(rect.left + rect.right - view.left - view.right) > 18)
              errors.push('reading width or alignment');
          }
          for (const el of root.querySelectorAll('.mt-rail,.mt-workspace,.mt-detail-scroll,.mt-detail-canvas,.mt-detail-dock,.mt-rail-head,.mt-mode-bar,.chat-turn,.mt-next,.mt-dot-tabs,.mt-topbar-right,.mt-section-head,.mt-pills,.mt-flat-row,.mt-flat-right,.mt-cat-bar')) {
            if (!visible(el)) continue;
            if (el.scrollWidth > el.clientWidth + 1) errors.push(el.className+' overflow');
            const children = [...el.children].filter(visible).map(e => e.getBoundingClientRect());
            children.forEach((a,i) => children.slice(i+1).forEach(b => {
              if (Math.min(a.right,b.right)-Math.max(a.left,b.left)>1 && Math.min(a.bottom,b.bottom)-Math.max(a.top,b.top)>1)
                errors.push(el.className+' overlap');
            }));
          }
          return errors;
        }"""
        with sync_playwright() as driver:
            browser = driver.chromium.launch()
            for width, height in [(1440, 900), (390, 844)]:
                for lang in ("en", "zh-CN"):
                    page = browser.new_page(viewport={"width": width, "height": height})
                    page.set_default_timeout(9000)
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(f"{base}/matters?lang={lang}")
                    page.locator('[data-slot="matters-needs-me"] button').first.wait_for()
                    self.assertEqual(page.evaluate(layout), [], (width, lang))
                    self.assertEqual(
                        page.locator('[data-category-filter="__all__"]').locator("span").last.inner_text(),
                        "2",
                    )
                    page.locator('[data-category-filter="Books"]').click()
                    self.assertEqual(page.locator('[data-action="inspect-matter"]').count(), 1)
                    if width == 1440:
                        page.locator(".mt-hero-title").filter(has_text="Pick a book").wait_for()
                    page.locator('[data-category-filter="__all__"]').click()
                    page.locator('[data-matters-tab="resolved"]').click()
                    self.assertEqual(
                        page.locator('[data-category-filter="Store"]').locator("span").last.inner_text(), "1"
                    )
                    page.locator('[data-matters-tab="active"]').click()
                    page.locator('[data-action="inspect-matter"]').first.click()
                    panel = page.locator('[data-slot="matter-next-step"]')
                    panel.wait_for()
                    self.assertIn(reviewed()["nextAction"][lang], panel.inner_text())
                    self.assertIn(reviewed()["summary"][lang], panel.inner_text())
                    self.assertEqual(page.evaluate(layout), [], (width, lang))
                    page.locator('[data-detail-tab="sessions"]').click()
                    page.locator('[data-action="add-external-chat"]').click()
                    draft = page.locator(".mt-customize-form input[required]")
                    draft.fill("Saved locally")
                    self.assertFalse(page.locator("[data-locale-btn]").count())
                    page.get_by_role("button", name="Settings" if lang == "en" else "设置", exact=True).click()
                    next_locale = "zh-CN" if lang == "en" else "en"
                    page.locator(f'[data-locale-btn="{next_locale}"]').click()
                    page.locator(f'html[lang="{next_locale}"]').wait_for()
                    self.assertFalse(page.locator("[data-locale-btn]").count())
                    self.assertEqual(draft.input_value(), "Saved locally")
                    self.assertEqual(page.evaluate(layout), [], (width, lang))
                    if width == 390 and lang == "zh-CN":
                        page.locator(".mt-customize-form input[type=url]").fill(
                            "https://example.org/discussion"
                        )
                        page.locator(".mt-customize-form button[type=submit]").click()
                        page.locator('.mt-flat-list a[href="https://example.org/discussion"]').wait_for()
                        self.assertEqual(page.evaluate(layout), [])
                        _, state = get_matter_detail_api_payload(code, home_dir=self.home)
                        self.assertEqual(state["matter"]["needsMeReason"], "blocker")
                        self.assertEqual(state["matter"]["linkedSessionCount"], 2)
                    page.locator('[data-action="open-linked-session"]').click()
                    page.locator('[data-turn-index="2"] .chat-prose').first.wait_for()
                    self.assertIn("turn=2", page.url)
                    expected = reviewed()["seedText"]["zh-CN" if lang == "en" else "en"]
                    self.assertEqual(page.locator(".chat-shell .mt-hero-title").inner_text(), expected)
                    original = page.locator(".chat-tools details")
                    original.locator("summary").click()
                    self.assertIn("Compare delivery options", original.inner_text())
                    self.assertEqual(page.evaluate(layout), [], (width, lang))
                    page.locator(".mt-detail-canvas .chat-tools button").first.click()
                    panel.wait_for()
                    self.assertIn(code, page.url)
                    if width == 390 and lang == "zh-CN":
                        page.goto(f"{base}/sessions?lang=en")
                        page.locator(".chat-shell input[type=search]").fill("searchable ending")
                        page.locator(".chat-shell .mt-dot-row").first.wait_for()
                        page.wait_for_function(
                            "() => document.querySelector('.chat-message mark')?.textContent === 'searchable ending'"
                        )
                        page.locator(".chat-shell .mt-dot-row").first.click()
                        page.locator('[data-turn-index="2"] .mt-section-head button').click()
                        form = page.locator(".chat-link-form")
                        form.locator("select").select_option("new")
                        form.locator("input").first.fill("Compare shipping fees")
                        form.locator("input").last.fill("Check the price for each address")
                        self.assertEqual(page.evaluate(layout), [])
                        form.locator(".mt-btn-primary").click()
                        page.locator(".mt-detail-canvas .chat-tools button").filter(
                            has_text="Compare shipping fees"
                        ).click()
                        panel.wait_for()
                        self.assertIn("Check the price for each address", panel.inner_text())
                        self.assertEqual(page.evaluate(layout), [])
                    self.assertEqual(errors, [])
                    page.close()
            browser.close()

    def test_browse_live_native_fallback_without_or_ahead_of_archive(self):
        from datetime import datetime, timezone

        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        ag_sid = "11111111-2222-3333-4444-555555555555"
        ag_file = self.home / ".gemini/antigravity/brain" / ag_sid / ".system_generated/logs/transcript.jsonl"
        ag_file.parent.mkdir(parents=True)
        ag_file.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "USER_INPUT",
                            "created_at": now_iso,
                            "content": "<USER_REQUEST>Inspect live antigravity chat</USER_REQUEST>",
                        }
                    ),
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "created_at": now_iso,
                            "model": "gemini-4-neon",
                            "input_tokens": 120,
                            "output_tokens": 45,
                            "content": "Live antigravity reply ready.",
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        codex_uuid = "01a2b2d6-1f18-74c3-bf42-141e9aaf15ff"
        codex_file = (
            self.home / ".codex/sessions/2026/12/26" / f"rollout-2026-12-26T06-51-49-{codex_uuid}.jsonl"
        )
        codex_file.parent.mkdir(parents=True)
        codex_file.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "session_meta",
                            "timestamp": now_iso,
                            "payload": {"id": codex_uuid, "cwd": str(self.home / "repo"), "model": "gpt-5.3-codex"},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "event_msg",
                            "timestamp": now_iso,
                            "payload": {"type": "user_message", "message": "Inspect live codex chat"},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "event_msg",
                            "timestamp": now_iso,
                            "payload": {
                                "type": "token_count",
                                "info": {
                                    "total_token_usage": {
                                        "input_tokens": 80,
                                        "output_tokens": 30,
                                        "total_tokens": 110,
                                    }
                                },
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "type": "response_item",
                            "timestamp": now_iso,
                            "payload": {
                                "type": "message",
                                "role": "assistant",
                                "content": [{"type": "output_text", "text": "Live codex reply ready."}],
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        claude_uuid = "claude-live-001"
        claude_file = self.home / ".claude/projects/demo" / f"{claude_uuid}.jsonl"
        claude_file.parent.mkdir(parents=True)
        claude_file.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "user",
                            "timestamp": now_iso,
                            "sessionId": claude_uuid,
                            "cwd": str(self.home / "repo"),
                            "message": {"role": "user", "content": "Inspect live claude chat"},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "assistant",
                            "timestamp": now_iso,
                            "sessionId": claude_uuid,
                            "message": {
                                "id": "msg_1",
                                "role": "assistant",
                                "model": "claude-sonnet-4-5",
                                "content": [{"type": "text", "text": "Live claude reply ready."}],
                                "usage": {"input_tokens": 90, "output_tokens": 25},
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        pi_uuid = "pi-live-001"
        pi_file = self.home / ".pi/agent/sessions/demo" / f"2026-12-26T06-51-49Z_{pi_uuid}.jsonl"
        pi_file.parent.mkdir(parents=True)
        pi_file.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "message",
                            "timestamp": now_iso,
                            "message": {"role": "user", "content": "Inspect live pi chat"},
                        }
                    ),
                    json.dumps(
                        {
                            "type": "message",
                            "timestamp": now_iso,
                            "message": {
                                "role": "assistant",
                                "model": "claude-sonnet-4-5",
                                "content": [{"type": "text", "text": "Live pi reply ready."}],
                                "usage": {"input": 50, "output": 20},
                            },
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        # Even before conversations.db exists, every usage liveSession must resolve via /api/conversations.
        self.assertFalse(archive_path(self.home).exists())
        usage = get_usage_summary(
            home_dir=self.home, agent_lens_home=self.home / "lens", force_refresh=True
        )
        live_ids = {s["sessionId"] for s in usage.get("liveSessions") or ()}
        expected_ids = {ag_sid, f"codex:{codex_uuid}", f"claude:{claude_uuid}", f"pi:{pi_uuid}"}
        self.assertTrue(expected_ids <= live_ids, (expected_ids, live_ids))

        sessions = SessionStore(home_dir=self.home)
        for sid in sorted(expected_ids):
            status, _, raw = dispatch_request(
                "GET", f"/api/conversations?id={sid}&turn=1", sessions
            )
            self.assertEqual(status, 200, sid)
            payload = json.loads(raw)
            self.assertIsNotNone(payload.get("item"), sid)
            self.assertTrue(payload.get("live"), sid)
            self.assertEqual(payload["item"]["id"], sid)
            self.assertEqual(payload["item"]["turns"], 1)
            self.assertGreaterEqual(len(payload["messages"]), 2)
        # Strictly read-only: archive DB must still not be created by GET.
        self.assertFalse(archive_path(self.home).exists())

        # Path traversal attempts must safely return item=None.
        for bad_sid in ("../etc/passwd", "claude:../secret", "codex:../../etc/passwd", "pi:a/b"):
            self.assertIsNone(browse(self.home, sid=bad_sid).get("item"), bad_sid)

        # Sync archive, then test: (1) brand-new unsynced live session, (2) live appended turn on archived session,
        # and (3) archive fallback after deleting native file.
        sync_archive(self.home)
        db_mtime_before = archive_path(self.home).stat().st_mtime_ns

        new_ag_sid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        new_ag_file = (
            self.home / ".gemini/antigravity/brain" / new_ag_sid / ".system_generated/logs/transcript.jsonl"
        )
        new_ag_file.parent.mkdir(parents=True)
        new_ag_file.write_text(
            json.dumps({"type": "USER_INPUT", "created_at": now_iso, "content": "Brand new live question"})
            + "\n",
            encoding="utf-8",
        )
        new_thread = browse(self.home, sid=new_ag_sid, turn=1)
        self.assertIsNotNone(new_thread.get("item"))
        self.assertEqual(new_thread["messages"][0]["body"], "Brand new live question")

        # Append a new turn to already-archived codex:delivery without running sync_archive.
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "message", "role": "user", "content": "Live turn three"}) + "\n")
        updated_thread = browse(self.home, sid="codex:delivery", turn=3)
        self.assertEqual(updated_thread["item"]["turns"], 3)
        self.assertEqual(updated_thread["messages"][0]["body"], "Live turn three")
        self.assertEqual(archive_path(self.home).stat().st_mtime_ns, db_mtime_before)

        # Deleting the native file still serves archived turns from conversations.db.
        self.path.unlink()
        archived_thread = browse(self.home, sid="codex:delivery", turn=2)
        self.assertEqual(archived_thread["item"]["turns"], 2)
        self.assertIn("Check both districts", archived_thread["messages"][0]["body"])

    def test_live_session_deep_link_ui_bilingual_and_responsive(self):
        from datetime import datetime, timezone
        from playwright.sync_api import sync_playwright

        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        live_sid = "22222222-3333-4444-5555-666666666666"
        live_file = self.home / ".gemini/antigravity/brain" / live_sid / ".system_generated/logs/transcript.jsonl"
        live_file.parent.mkdir(parents=True)
        live_file.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "USER_INPUT",
                            "created_at": now_iso,
                            "content": "<USER_REQUEST>Live usage bar deep link check</USER_REQUEST>",
                        }
                    ),
                    json.dumps(
                        {
                            "type": "PLANNER_RESPONSE",
                            "created_at": now_iso,
                            "content": "Live conversation opened without prior archive sync.",
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        empty_sid = "33333333-4444-5555-6666-777777777777"
        empty_db = self.home / ".gemini/antigravity-cli/conversations" / f"{empty_sid}.db"
        empty_db.parent.mkdir(parents=True)
        empty_db.write_bytes(b"")

        # Intentionally do NOT run sync_archive(self.home) — archive DB does not exist yet.
        self.assertFalse(archive_path(self.home).exists())

        server = create_server(
            port=0, store=SessionStore(home_dir=self.home), agent_lens_home=self.home / "bounties"
        )
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"

        layout = """() => {
          const visible = e => e.getBoundingClientRect().height && e.getBoundingClientRect().width;
          const root = document.querySelector('.mt-shell');
          const errors = [];
          if (document.documentElement.scrollHeight > innerHeight || document.documentElement.scrollWidth > innerWidth)
            errors.push('outer scroll');
          if (/\\{[a-zA-Z]+\\}|(?:sessions|matters)\\.\\w+\\./.test(root.innerText)) errors.push('untranslated copy');
          for (const el of root.querySelectorAll('.mt-rail,.mt-workspace,.mt-detail-scroll,.mt-detail-canvas,.chat-turn,.mt-section-head')) {
            if (!visible(el)) continue;
            if (el.scrollWidth > el.clientWidth + 1) errors.push(el.className + ' overflow');
          }
          return errors;
        }"""

        with sync_playwright() as driver:
            browser = driver.chromium.launch()
            for width, height in [(1440, 900), (390, 844)]:
                for lang in ("en", "zh-CN"):
                    page = browser.new_page(viewport={"width": width, "height": height})
                    page.set_default_timeout(9000)
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(f"{base}/sessions?session={live_sid}&lang={lang}")
                    exchange = page.locator('.review-exchange[data-turn-index="1"]')
                    # This isolated home has no model. Keep the original accessible
                    # without presenting its first paragraph as a summary.
                    exchange.locator(".review-exchange-head").wait_for()
                    body_text = page.locator(".mt-detail-canvas").inner_text()
                    self.assertNotIn("Live conversation opened without prior archive sync.", body_text)
                    self.assertIn("本机摘要模型不可用" if lang == "zh-CN" else "On-device model unavailable", body_text)
                    self.assertNotIn("找不到这条对话", body_text)
                    self.assertNotIn("This conversation is unavailable", body_text)
                    self.assertEqual(page.evaluate(layout), [], (width, lang, "live"))

                    # Switch language and confirm live session stays rendered without losing state.
                    self.assertFalse(page.locator("[data-locale-btn]").count())
                    page.get_by_role("button", name="Settings" if lang == "en" else "设置", exact=True).click()
                    next_locale = "zh-CN" if lang == "en" else "en"
                    page.locator(f'[data-locale-btn="{next_locale}"]').click()
                    page.locator(f'html[lang="{next_locale}"]').wait_for()
                    self.assertFalse(page.locator("[data-locale-btn]").count())
                    self.assertNotIn("Live conversation opened without prior archive sync.", exchange.inner_text())
                    self.assertIn("查看本轮原文" if next_locale == "zh-CN" else "Read the full turn", exchange.inner_text())
                    self.assertEqual(page.evaluate(layout), [], (width, lang, "live-toggled"))
                    exchange.locator(".review-exchange-head").click()
                    original = page.locator('.review-source[data-turn-index="1"]')
                    original.locator(".chat-prose").first.wait_for()
                    self.assertIn("Live conversation opened without prior archive sync.", original.inner_text())
                    self.assertEqual(page.evaluate(layout), [], (width, lang, "original"))

                    # Verify 0-turn live session renders clear empty-turns notice rather than "not found".
                    page.goto(f"{base}/sessions?session={empty_sid}&lang={lang}")
                    page.locator('.mt-detail-canvas p[role="status"]').first.wait_for()
                    empty_text = page.locator(".mt-detail-canvas").inner_text()
                    if lang == "zh-CN":
                        self.assertIn("还没有可阅读的文字记录", empty_text)
                    else:
                        self.assertIn("No readable text turns yet", empty_text)
                    self.assertEqual(page.evaluate(layout), [], (width, lang, "empty"))
                    self.assertEqual(errors, [])
                    page.close()
            browser.close()
        self.assertFalse(archive_path(self.home).exists())
