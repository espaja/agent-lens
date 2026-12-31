"""The usage timeline, totals and request pages must describe the same index."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from lens_data import usage_stats as usage


class UsagePagination(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.index = self.home / "index"
        self.log = self.home / ".codex/sessions/flower.jsonl"
        self.log.parent.mkdir(parents=True)
        self.start = int(time.time()) - 3600
        header = {"type": "session_meta", "payload": {
            "id": "iris", "model": "orchid-test", "cwd": str(self.home / "flowers"),
        }}
        self.log.write_text(json.dumps(header) + "\n")
        for i in range(9):
            self.append(i)
        self.sync()

    def append(self, i):
        row = {"type": "event_msg", "timestamp": self.start + i,
               "payload": {"type": "token_count",
                           "info": {"last_token_usage": {"input_tokens": 1000, "output_tokens": 10}}}}
        with self.log.open("a") as stream:
            stream.write(json.dumps(row) + "\n")

    def sync(self):
        usage.sync_usage_index(self.home, agent_lens_home=self.index, force=True)

    def page(self, offset=0, limit=3, period="all", **fields):
        return usage.get_usage_dashboard(self.home, agent_lens_home=self.index, range_key=period,
                                         limit=limit, offset=offset, **fields)

    def test_pages_match_fresh_data_and_keep_filters_separate(self):
        with patch.object(usage, "_aggregate_from_rollups", wraps=usage._aggregate_from_rollups) as aggregate:
            first = self.page()
            second = self.page(3)
            rest = self.page(6, limit=5)
            self.assertEqual(self.page(9)["logs"]["items"], [])
            self.assertEqual(self.page()["logs"], first["logs"])
            self.assertEqual(aggregate.call_count, 1)
            self.assertEqual([first["logs"]["offset"], second["logs"]["offset"], rest["logs"]["offset"]], [0, 3, 6])
            rows = [i for page in (first, second, rest) for i in page["logs"]["items"]]
            self.assertEqual([i["tsMs"] for i in rows], [(self.start + j) * 1000 for j in reversed(range(9))])
            for field in ("agent", "model", "workspace"):
                missing = self.page(3, **{field: "pi" if field == "agent" else "other"})
                self.assertEqual(missing["logs"]["total"], 0)
                self.assertEqual(missing["logs"]["items"], [])
            self.assertEqual(self.page(3, workspace="flowers")["logs"], second["logs"])
            fresh = self.page(3, force_refresh=True)
            for key in ("logs", "summary", "trends", "byModel", "byAgent", "byWorkspace", "heatmap"):
                self.assertEqual(second[key], fresh[key], key)
            n = aggregate.call_count
            self.page(0, period="24h")
            self.page(3, period="24h")
            self.assertEqual(aggregate.call_count, n + 2)

    def test_prices_and_appends_invalidate_both_history_and_page(self):
        self.assertEqual(self.page()["summary"]["totalCostUsd"], 0.0)
        pricing = usage._pricing_config_path(self.home)
        pricing.parent.mkdir(parents=True, exist_ok=True)
        pricing.write_text(json.dumps({"customModels": {"orchid-test": {"input": 10}}}))
        priced = self.page(3)
        self.assertEqual(priced["summary"]["totalCostUsd"], 0.09)
        self.assertEqual(priced["logs"]["items"][0]["costUsd"], 0.01)
        self.append(9)
        updated = self.page(6, force_refresh=True)
        self.assertEqual(updated["summary"]["totalCostUsd"], 0.10)
        self.assertEqual(updated["logs"]["total"], 10)
        self.assertEqual(self.page(3)["logs"]["items"][0]["tsMs"], (self.start + 6) * 1000)

    def test_other_connection_committing_between_totals_and_page_does_not_relabel_old_data(self):
        query = usage._query_logs_page
        def concurrent_writer(*args, **kwargs):
            self.append(9)
            self.sync()
            return query(*args, **kwargs)
        with patch.object(usage, "_query_logs_page", side_effect=concurrent_writer):
            old = self.page()
        self.assertEqual(old["logs"]["total"], 9)
        self.assertEqual(old["logs"]["items"][0]["tsMs"], (self.start + 8) * 1000)
        new = self.page(3)
        self.assertEqual(new["summary"]["totalRequests"], 10)
        self.assertEqual(new["logs"]["total"], 10)
        self.assertEqual(new["logs"]["items"][0]["tsMs"], (self.start + 6) * 1000)
