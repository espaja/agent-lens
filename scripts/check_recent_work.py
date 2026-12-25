"""Run with python3 -B scripts/check_recent_work.py --mock-only. No real home or network."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import urlencode
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lens_data import recent_work as rw
from lens_data.server import dispatch_request
from lens_data.session_archive import Source, archive_path
from lens_data.session_store import SessionStore

NOW = 1750000000
ROOT = Path(__file__).resolve().parents[1]


def source(sid, *turns):
    return Source(sid, "Codex", Path("unused"), "Example", inline=turns)


def phrase(value):
    return {"en": value, "zh-CN": "示例"}


def plan():
    first = {"text": phrase("A draft exists"), "refs": ["a"]}
    second = {"text": phrase("Not yet released"), "refs": ["b", "a"]}
    item = {"id": "draft", "title": phrase("Guide"), "now": phrase("Prepared"),
            "boundary": phrase("Delivery unverified"), "events": [second, first]}
    other = {**item, "id": "review", "title": phrase("Review"), "events": [first]}
    return {"version": 1, "start": NOW-600, "end": NOW-100,
            "refs": {"a": {"sid": "one", "turn": 1, "timestamp": NOW-500},
                     "b": {"sid": "two", "turn": 1, "timestamp": NOW-200}},
            "projects": [{"id": "book", "title": phrase("Book"), "summary": phrase("Waiting"),
                          "items": [item, other]}]}


class RecentTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.home = Path(root.name)
        env = patch.dict(os.environ, {"HOME": str(self.home), "XDG_DATA_HOME": str(self.home / "data"),
                                      "XDG_CONFIG_HOME": str(self.home / "config")})
        env.start()
        self.addCleanup(env.stop)
        self.sources = [source("one", ("user", "Review guide", NOW-550), ("assistant", "Draft", NOW-500)),
                        source("two", ("user", "Release?", NOW-300), ("assistant", "Unknown", NOW-200))]
        self.plan = plan()
        self.read(pin=True)

    def read(self, **kwargs):
        return rw.project(self.home, self.plan, now=NOW, inventory=self.sources, **kwargs)

    def test_one_to_many_both_ways_and_sorted_time(self):
        result = self.read()
        a, b = result["projects"][0]["items"]
        self.assertEqual((a["sessions"], b["sessions"], result["citedSessions"]), (2, 1, 2))
        self.assertEqual([row["refs"] for row in a["events"]], [["a"], ["a", "b"]])
        self.assertFalse(a["incomplete"])
        self.assertEqual(result, self.read())

    def test_appended_activity_cannot_rewrite_a_claim(self):
        old = self.read()
        s = self.sources[0]
        self.sources[0] = s._replace(inline=s.inline + (("user", "Another topic", NOW-20),
                                                       ("assistant", "New result", NOW-10)))
        self.sources.append(source("new", ("user", "Delivery?", NOW-5)))
        result = self.read()
        self.assertEqual(result["projects"], old["projects"])
        self.assertEqual(result["evidence"], old["evidence"])
        self.assertEqual([r["sid"] for r in result["later"]], ["new", "one"])
        self.assertEqual(result["later"][0]["previous"], [])
        self.assertEqual(len(result["later"][1]["previous"]), 2)
        self.assertEqual(result["later"][1]["reply"], "New result")

    def test_late_reply_within_the_same_turn(self):
        s = self.sources[1]
        self.sources[1] = s._replace(inline=s.inline + (("assistant", "A later answer", NOW-1),))
        result = self.read()
        self.assertEqual(result["later"][0]["reply"], "A later answer")
        self.assertEqual(result["evidence"]["b"]["answer"], "Unknown")

    def test_deleted_and_edited_sources_never_retarget(self):
        self.sources = [source("one", ("user", "Review guide", NOW-550),
                               ("assistant", "Changed", NOW-500))]
        for pin in (False, True):
            result = self.read(pin=pin)
            self.assertEqual(result["evidence"]["a"]["status"], "changed")
            self.assertNotIn("answer", result["evidence"]["a"])
            self.assertEqual(result["evidence"]["b"]["status"], "missing")
            self.assertTrue(all(i["incomplete"] for i in result["projects"][0]["items"]))

    def test_invalid_versions_duplicates_unknown_refs_and_future_cutoff(self):
        for change in (lambda p: p.update(version=True), lambda p: p.update(end=NOW+1),
                       lambda p: p["refs"]["a"].update(fingerprint="bad"),
                       lambda p: p["refs"]["b"].update(sid="one"),
                       lambda p: p["projects"][0]["items"][0]["events"][0].update(refs=["unknown"])):
            self.plan = plan()
            change(self.plan)
            with self.assertRaises(ValueError):
                self.read(pin=True)

    def test_no_plan_no_false_conclusions(self):
        self.sources.append(source("private", ("user", "个人信息", NOW-50)))
        self.sources.append(source("system", ("user", "Automation: run it", NOW-5)))
        self.sources.append(source("future", ("user", "Tomorrow", NOW+60)))
        self.sources.append(self.sources[0])
        raw = rw.project(self.home, now=NOW, inventory=self.sources)
        self.assertEqual((raw["projects"], raw["sessions"], len(raw["later"])), ([], 2, 2))
        self.assertEqual(rw.project(self.home, now=NOW, inventory=[])["later"], [])

    def test_secrets_and_excessive_text_are_not_copied(self):
        value = rw._excerpt("First\npassword=hiddenvalue\nsecret: hiddenvalue\nLast")
        self.assertNotIn("hiddenvalue", value)
        self.assertIn("First", value)
        self.assertIn("[…]", rw._excerpt("some words\n" * 800))

    def test_unreadable_session_is_counted(self):
        def unreadable(_):
            raise PermissionError()
        result = self.read(read=unreadable)
        self.assertEqual(result["failed"], 2)
        self.assertTrue(all(r["status"] == "missing" for r in result["evidence"].values()))

    def test_local_route_respects_scope_and_does_not_create_storage(self):
        store = SessionStore(home_dir=self.home)
        files = set(self.home.rglob("*"))
        def get(host="localhost:4318", origin="", **kwargs):
            return dispatch_request("GET", "/api/recent-work", store, host=host, origin=origin, **kwargs)
        self.assertEqual(get(host="elsewhere.invalid")[0], 403)
        self.assertEqual(get(origin="https://elsewhere.invalid")[0], 403)
        self.assertEqual(get(mock_only=True)[0], 404)
        status, headers, payload = get()
        self.assertEqual((status, headers.get("Cache-Control")), (200, "no-store"))
        self.assertEqual(json.loads(payload)["projects"], [])
        self.assertEqual(files, set(self.home.rglob("*")))

    def install_reading(self):
        path = rw.plan_path(self.home)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.plan))
        store = SessionStore(home_dir=self.home)
        self.store = store
        with patch.object(rw, "sources", return_value=self.sources):
            code, headers, body = dispatch_request("GET", "/api/recent-work?view=reading", store, host="localhost")
        self.assertEqual((code, headers["Cache-Control"]), (200, "no-store"))
        result = json.loads(body)
        self.assertNotIn("question", result["evidence"]["a"])
        self.assertNotIn("answer", result["evidence"]["a"])
        return result

    def read_cited(self, data, *, host="localhost", origin="", mock=False, **query):
        params = {"id": "one", "turn": 1, "revision": data["revision"], "ref": "a", **query}
        with patch("lens_data.reading_context.sources", return_value=self.sources):
            code, headers, raw = dispatch_request("GET", "/api/recent-work/session?" + urlencode(params),
                                                  self.store, host=host, origin=origin, mock_only=mock)
        self.assertEqual(headers["Cache-Control"], "no-store")
        return code, json.loads(raw)

    def test_full_native_conversation_without_import_or_archive_write(self):
        data = self.install_reading()
        extra = tuple(("user", "Later question " + str(i), NOW + i) for i in range(1, 27))
        self.sources[0] = self.sources[0]._replace(inline=self.sources[0].inline + extra)
        files = set(self.home.rglob("*"))
        first_code, first = self.read_cited(data)
        self.assertEqual(first_code, 200)
        self.assertEqual((first["first"], first["anchor"], first["item"]["turns"]), (1, 1, 27))
        self.assertEqual({m["turn"] for m in first["messages"]}, set(range(1, 21)))
        self.assertEqual({c["item"] for c in first["context"]}, {"draft", "review"})
        code, page = self.read_cited(data, turn=21)
        self.assertEqual((code, page["anchor"], page["first"]), (200, 1, 21))
        self.assertEqual(set(self.home.rglob("*")), files)

    def test_wrong_or_changed_citation_is_never_silently_substituted(self):
        data = self.install_reading()
        for kwargs in ({"id": "two"}, {"revision": "stale"}, {"ref": "missing"}, {"id": "../one"},
                       {"turn": 99}, {"turn": 0}, {"turn": "bad"}):
            code, body = self.read_cited(data, **kwargs)
            self.assertEqual(code, 409)
            self.assertNotIn("messages", body)
        self.sources[0] = source("one", ("user", "Different", NOW - 550), ("assistant", "Draft", NOW - 500))
        self.assertEqual(self.read_cited(data)[0], 409)
        self.sources.clear()
        self.assertEqual(self.read_cited(data)[0], 409)

    def test_full_conversation_only_same_local_origin(self):
        data = self.install_reading()
        for kwargs in ({"host": "elsewhere.invalid"}, {"origin": "https://elsewhere.invalid"},
                       {"host": ""}, {"origin": "http://localhost:9500"}):
            self.assertEqual(self.read_cited(data, **kwargs)[0], 403)
        self.assertEqual(self.read_cited(data, mock=True)[0], 404)

    def test_layout_is_pinned_to_the_plan_and_fails_back_to_readable_text(self):
        base = self.install_reading()
        layout = rw.plan_path(self.home).with_name("recent-work.a2ui.json")
        layout.write_text(json.dumps({"revision": base["revision"], "messages": []}))
        self.assertEqual(self.install_reading()["layouts"], [])
        self.plan["projects"][0]["summary"] = phrase("Changed")
        changed = self.install_reading()
        self.assertTrue(changed["layoutUnavailable"])
        self.assertNotIn("layouts", changed)
        self.assertEqual(changed["projects"][0]["summary"]["en"], "Changed")
        layout.write_text("not JSON")
        self.assertTrue(self.install_reading()["layoutUnavailable"])

    def test_archive_is_read_only_and_missing_turn_not_linked(self):
        path = archive_path(self.home)
        path.parent.mkdir(parents=True)
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE messages(session TEXT, pos INTEGER, turn INTEGER, role TEXT, body TEXT, stamp INTEGER)")
        db.executemany("INSERT INTO messages VALUES (?,?,?,?,?,?)", [
            ("one", 0, 1, "user", "Review guide", NOW-550),
            ("one", 1, 1, "assistant", "Draft", NOW-500),
            ("two", 0, 1, "user", "Release?", NOW-300),
            ("two", 1, 1, "assistant", "A different turn at the same index", NOW-200),
        ])
        db.commit()
        db.close()
        before = path.read_bytes()
        data = self.read()["evidence"]
        self.assertTrue(data["a"]["archived"])
        self.assertFalse(data["b"]["archived"])
        self.assertEqual(path.read_bytes(), before)

    def test_renderer_rejects_incomplete_or_unsafe_layouts(self):
        subprocess.run(["node", str(ROOT / "scripts/check_reading_layout.mjs"), "--mock-only"],
                       check=True, capture_output=True)

    def test_cli_file_modes_replacement_and_no_html_injection(self):
        destination = self.home / "overview.html"
        args = [str(ROOT / "scripts/backread"), "recent", "--export", str(destination)]
        subprocess.run(args, check=True, capture_output=True)
        self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
        self.assertNotEqual(subprocess.run(args, capture_output=True).returncode, 0)
        payload = self.read()
        payload["projects"][0]["title"]["en"] = "</script><img src=invalid>"
        html = rw.render_html(payload).decode()
        self.assertNotIn("</script><img", html)
        self.assertIn("default-src 'none'", html)
        self.assertIn(r"\u003c/script>", html)

    def test_local_cli_from_native_turn_through_plan_and_replacement(self):
        command = [str(ROOT / "scripts/backread"), "recent"]
        sessions = self.home / ".codex/sessions"
        sessions.mkdir(parents=True)
        transcript = sessions / "rollout-demo.jsonl"
        stamp = datetime.now(timezone.utc) - timedelta(minutes=30)
        transcript.write_text("\n".join(json.dumps(dict(
            timestamp=(stamp + timedelta(seconds=i)).isoformat(),
            type="message", role=role, content=text,
        )) for i, (role, text) in enumerate([
            ("user", "Check the manual"), ("assistant", "Build works. Review pending."),
            ("user", "个人信息"), ("assistant", "Excluded"),
        ])))
        packet = self.home / "window.json"
        subprocess.run(command + ["--prepare", str(packet)], check=True, capture_output=True)
        self.assertEqual(packet.stat().st_mode & 0o777, 0o600)
        capture = json.loads(packet.read_bytes())
        self.assertEqual(list(capture["candidates"]), ["t1"])
        self.assertNotIn("Excluded", packet.read_text())
        draft = self.home / "draft.json"
        data = dict(version=1, start=capture["start"], end=capture["end"],
                    projects=plan()["projects"], refs={"a": capture["candidates"]["t1"]["ref"]})
        data["projects"][0]["items"][0]["events"] = [{"text": phrase("Built"), "refs": ["a"]}]
        draft.write_text(json.dumps(data))
        install = command + ["--plan", str(draft)]
        subprocess.run(install, check=True, capture_output=True)
        target = rw.plan_path(self.home)
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("Review pending.", target.read_text())
        original = target.read_bytes()
        self.assertNotEqual(subprocess.run(install, capture_output=True).returncode, 0)
        data["projects"][0]["summary"] = phrase("Awaiting review")
        draft.write_text(json.dumps(data))
        subprocess.run(install + ["--replace"], check=True, capture_output=True)
        self.assertEqual(target.with_suffix(".previous.json").read_bytes(), original)
        self.assertEqual(rw.load(self.home)["evidence"]["a"]["status"], "ok")
        transcript.write_text(transcript.read_text().replace("Build works.", "Build failed."))
        self.assertNotEqual(subprocess.run(install + ["--replace"], capture_output=True).returncode, 0)
        self.assertEqual(rw.load(self.home)["evidence"]["a"]["status"], "changed")

    def test_exported_evidence_is_not_accepted_as_a_plan(self):
        self.plan["refs"]["a"]["answer"] = "text outside the plan"
        with self.assertRaises(ValueError):
            self.read(pin=True)

    def test_bad_plan_never_replaces_previous(self):
        target = rw.plan_path(self.home)
        rw._save(target, b"previous")
        before = target.read_bytes()
        plan_file = self.home / "plan.json"
        plan_file.write_text(json.dumps(self.plan))
        result = subprocess.run([str(ROOT / "scripts/backread"), "recent", "--plan", str(plan_file),
                                 "--replace"], capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(target.read_bytes(), before)


if __name__ == "__main__":
    if "--mock-only" not in sys.argv:
        sys.exit("Pass --mock-only to run checks with temporary, synthetic sessions.")
    sys.argv.remove("--mock-only")
    unittest.main()
