"""Unit and HTTP API tests for Matters learning links, dynamic playbooks, and spaced recall."""

from __future__ import annotations

import json
import os
import pathlib
import sqlite3
import tempfile
import unittest

from lens_data.matter_ledger import http_api, playbooks, store as ledger_store
from lens_data.server import dispatch_request
from lens_data.session_store import SessionStore


class TestMatterLearningCapabilities(unittest.TestCase):
    def test_links_dag_cycle_detection_and_canonical_related(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "ledger.db")
            st = ledger_store.SqliteLedgerStore(db_path)
            st.init_schema()

            m_base = st.seed_matter("Study policy gradient variance basics", category="Learning")
            m_mid = st.seed_matter("Implement GRPO group advantage loss", category="Learning")
            m_proj = st.seed_matter("Ship log classifier fine-tune experiment", category="Engineering")

            # m_mid requires m_base; m_mid supports m_proj
            l1 = st.add_link(m_mid.code, m_base.code, "prereq", now_ts=1_700_000_000)
            l2 = st.add_link(m_mid.code, m_proj.code, "supports", now_ts=1_700_000_005)
            self.assertEqual(l1.relation, "prereq")
            self.assertEqual(l2.relation, "supports")

            # Self-link rejected
            with self.assertRaises(ledger_store.LedgerError) as ctx_self:
                st.add_link(m_mid.code, m_mid.code, "related")
            self.assertEqual(ctx_self.exception.code, "ERR_LINK_SELF")

            # Direct & transitive prereq cycles rejected
            with self.assertRaises(ledger_store.LedgerError) as ctx_cyc1:
                st.add_link(m_base.code, m_mid.code, "prereq")
            self.assertEqual(ctx_cyc1.exception.code, "ERR_LINK_CYCLE")

            m_top = st.seed_matter("Benchmark GRPO reward shaping", category="Learning")
            st.add_link(m_top.code, m_mid.code, "prereq")
            with self.assertRaises(ledger_store.LedgerError) as ctx_cyc2:
                st.add_link(m_base.code, m_top.code, "prereq")
            self.assertEqual(ctx_cyc2.exception.code, "ERR_LINK_CYCLE")

            # Symmetric related canonicalization prevents duplicate reverse rows
            st.add_link(m_base.code, m_proj.code, "related")
            st.add_link(m_proj.code, m_base.code, "related")
            rel_rows = [lnk for lnk in st.list_all_links() if lnk.relation == "related"]
            self.assertEqual(len(rel_rows), 1)

            # Removing related works from either direction
            self.assertTrue(st.remove_link(m_proj.code, m_base.code, "related"))
            self.assertEqual([lnk for lnk in st.list_all_links() if lnk.relation == "related"], [])

    def test_half_life_spaced_review_cadence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "ledger.db")
            st = ledger_store.SqliteLedgerStore(db_path)
            st.init_schema()
            m = st.seed_matter("Verify lock-free ring buffer memory ordering", category="Learning")

            # Day 0: schedule tomorrow (1d)
            day0 = 1_766_664_000  # 2025-12-25 12:00 UTC
            r0 = st.update_review(m.code, action="schedule", next_days=1, now_ts=day0)
            self.assertEqual(r0.review_interval_days, 1)
            self.assertFalse(ledger_store.is_review_due(r0.review_due_date, day0))
            self.assertTrue(ledger_store.is_review_due(r0.review_due_date, day0 + 86400))

            # Day 1 (due): pass -> doubles to 2d
            day1 = day0 + 86400
            r1 = st.update_review(m.code, action="pass", now_ts=day1)
            self.assertEqual(r1.review_interval_days, 2)
            self.assertEqual(r1.review_count, 1)

            # Same-day repeat pass does NOT inflate interval
            r1_dup = st.update_review(m.code, action="pass", now_ts=day1 + 3600)
            self.assertEqual(r1_dup.review_interval_days, 2)

            # Day 5 (overdue by >= current interval of 2d): pass -> triples to 6d
            day5 = day1 + 4 * 86400
            r2 = st.update_review(m.code, action="pass", now_ts=day5)
            self.assertEqual(r2.review_interval_days, 6)

            # Miss halves interval (6 -> 3)
            r3 = st.update_review(m.code, action="miss", now_ts=day5 + 6 * 86400)
            self.assertEqual(r3.review_interval_days, 3)

            # Clear pauses schedule while keeping review_count history
            r4 = st.update_review(m.code, action="clear", now_ts=day5 + 7 * 86400)
            self.assertIsNone(r4.review_due_date)
            self.assertIsNone(r4.review_interval_days)
            self.assertEqual(r4.review_count, r3.review_count)

    def test_custom_playbooks_crud_and_local_skill_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp) / "home"
            repo = pathlib.Path(tmp) / "repo"
            (home / ".agents" / "skills" / "grill-me").mkdir(parents=True)
            (home / ".agents" / "skills" / "grill-me" / "SKILL.md").write_text(
                "---\nname: grill-me\ndescription: Adversarial design interrogation\n---\n\nAsk sharp boundary questions.\n",
                encoding="utf-8",
            )
            (repo / ".agents" / "skills" / "repo-local").mkdir(parents=True)
            (repo / ".agents" / "skills" / "repo-local" / "SKILL.md").write_text(
                "---\nname: repo-local\ndescription: Repo helper\n---\n\nVerify invariants first.\n",
                encoding="utf-8",
            )

            # Save custom playbook
            saved = playbooks.save_custom_playbook(
                "paper-grill",
                title="Paper Grill",
                summary="Pre-test before reading",
                prompt="Ask 3 blind questions first.",
                home_dir=home,
            )
            self.assertEqual(saved["id"], "custom:paper-grill")
            saved_path = pathlib.Path(saved["path"])
            self.assertTrue(saved_path.is_file())
            self.assertEqual(os.stat(saved_path).st_mode & 0o777, 0o600)

            # List includes builtin + custom + discovered local skills
            listed = playbooks.list_playbooks_payload(home_dir=home, repo_path=repo)
            ids = {pb["id"] for pb in listed["playbooks"]}
            self.assertIn("builtin:jit-drill", ids)
            self.assertIn("custom:paper-grill", ids)
            self.assertIn("skill:grill-me", ids)
            self.assertIn("skill:repo-local", ids)

            # Reject path traversal / invalid slugs
            with self.assertRaises(ledger_store.LedgerError):
                playbooks.save_custom_playbook("../../../etc/passwd", title="Bad", prompt="Nope", home_dir=home)

            # Delete custom playbook
            self.assertTrue(playbooks.delete_custom_playbook("custom:paper-grill", home_dir=home))
            self.assertFalse(saved_path.exists())

    def test_http_api_learning_flow_and_server_routing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = pathlib.Path(tmp) / "home"
            repo = pathlib.Path(tmp) / "repo"
            home.mkdir()
            repo.mkdir()
            old_xdg = os.environ.get("XDG_DATA_HOME")
            os.environ["XDG_DATA_HOME"] = str(home / ".local" / "share")
            try:
                # 1. Seed target project matter
                st_p, res_p = http_api.handle_matters_post_api(
                    "/api/matters/seed",
                    {"seedText": "Build streaming kv cache engine", "nextAction": "Check prefill throughput on long prompts"},
                    home_dir=home,
                    default_repo=repo,
                )
                self.assertEqual(st_p, 201, res_p)
                proj_code = res_p["matter"]["code"]

                # 2. Seed queued 48h learning item linked to project with playbook & scheduled recall
                st_l, res_l = http_api.handle_matters_post_api(
                    "/api/matters/seed",
                    {
                        "seedText": "Study paged attention block tables",
                        "statusGate": "proposed",
                        "category": "Learning",
                        "doneWhen": "Write the block table mapping and explain fragmentation",
                        "playbookId": "builtin:faded-scaffold",
                        "links": [{"targetCode": proj_code, "relation": "supports"}],
                        "scheduleReview": 1,
                    },
                    home_dir=home,
                    default_repo=repo,
                )
                self.assertEqual(st_l, 201, res_l)
                learn_m = res_l["matter"]
                self.assertEqual(learn_m["statusGate"], "proposed")
                self.assertEqual(learn_m["playbookId"], "builtin:faded-scaffold")
                self.assertEqual(learn_m["reviewIntervalDays"], 1)
                self.assertEqual(len(learn_m["links"]), 1)
                self.assertEqual(learn_m["links"][0]["relation"], "supports")
                self.assertEqual(learn_m["links"][0]["direction"], "outgoing")
                self.assertEqual(learn_m["links"][0]["targetCode"], proj_code)

                # Project detail shows incoming supports link
                st_det, det_p = http_api.get_matter_detail_api_payload(proj_code, home_dir=home)
                self.assertEqual(st_det, 200)
                self.assertEqual(len(det_p["matter"]["links"]), 1)
                self.assertEqual(det_p["matter"]["links"][0]["direction"], "incoming")
                self.assertEqual(det_p["matter"]["links"][0]["targetCode"], learn_m["code"])

                # 3. Record review pass with note
                st_rev, res_rev = http_api.handle_matters_post_api(
                    f"/api/matters/{learn_m['code']}/review",
                    {"action": "pass", "note": "Recalled block offset formula cleanly"},
                    home_dir=home,
                    default_repo=repo,
                )
                self.assertEqual(st_rev, 200)
                self.assertEqual(res_rev["detail"]["matter"]["reviewCount"], 1)

                # 4. In-process server.py GET/POST /api/matters/playbooks + CSRF guard
                sess_store = SessionStore(home_dir=home)
                status_get, _hdrs, body_get = dispatch_request(
                    method="GET",
                    raw_path="/api/matters/playbooks",
                    store=sess_store,
                    repo_path=repo,
                    host="127.0.0.1:4318",
                    origin="http://127.0.0.1:4318",
                )
                self.assertEqual(status_get, 200)
                parsed_get = json.loads(body_get.decode("utf-8"))
                self.assertTrue(parsed_get["ok"])
                self.assertTrue(any(p["id"] == "builtin:jit-drill" for p in parsed_get["playbooks"]))

                # Non-localhost origin rejected on POST
                status_bad, _h2, _b2 = dispatch_request(
                    method="POST",
                    raw_path="/api/matters/playbooks",
                    body=json.dumps({"action": "save", "slug": "evil", "title": "Evil", "prompt": "x"}).encode(),
                    store=sess_store,
                    repo_path=repo,
                    host="127.0.0.1:4318",
                    origin="https://evil.example",
                )
                self.assertEqual(status_bad, 403)
            finally:
                if old_xdg is None:
                    os.environ.pop("XDG_DATA_HOME", None)
                else:
                    os.environ["XDG_DATA_HOME"] = old_xdg

    def test_v6_to_v7_lossless_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = os.path.join(tmp, "ledger.db")
            st = ledger_store.SqliteLedgerStore(db_path)
            st.init_schema()
            m = st.seed_matter("Pre-migration matter", next_action="Verify upgrade preserves data")

            # Simulate a v6 DB (drop matter_links and downgrade user_version to 6)
            with sqlite3.connect(db_path) as con:
                con.execute("DROP TABLE matter_links;")
                con.execute("PRAGMA user_version = 6;")
                con.commit()

            st2 = ledger_store.SqliteLedgerStore(db_path)
            profs = st2.query_profile(m.code)
            self.assertEqual(len(profs), 1)
            self.assertEqual(profs[0].seed_text, "Pre-migration matter")
            with sqlite3.connect(db_path) as con:
                self.assertEqual(con.execute("PRAGMA user_version;").fetchone()[0], 7)
                tbl = con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='matter_links'"
                ).fetchone()
                self.assertIsNotNone(tbl)


if __name__ == "__main__":
    unittest.main()
