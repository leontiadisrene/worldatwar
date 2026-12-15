"""Merge memory + source ordering (no network, no model calls)."""
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
for k in ("TAVILY_API_KEY", "GROQ_API_KEY", "CF_ACCOUNT_ID", "CF_API_TOKEN"):
    os.environ.setdefault(k, "t")
import update  # noqa: E402


def hist(n_groups, day=None):
    day = day or date.today().isoformat()
    h = []
    for g in range(n_groups):
        for k in range(2):
            h.append({"id": f"{g}-{k}", "date": day, "conflict": f"C{g}", "title": f"t{g}{k}", "description": "", "source": "auto"})
    return h


class MergeMemory(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.orig_batch, self.orig_pause = update._merge_batch, update.MERGE_BATCH_PAUSE
        update.MERGE_BATCH_PAUSE = 0

        def fake(groups, history, label=""):
            self.calls.append(len(groups))
            return [] if self.ok else None
        self.ok = True
        update._merge_batch = fake

    def tearDown(self):
        update._merge_batch, update.MERGE_BATCH_PAUSE = self.orig_batch, self.orig_pause

    def test_backlog_is_capped_per_run_and_drains_over_runs(self):
        h = hist(30)
        groups = update.find_same_day_groups(h)
        reviewed = {}
        update.merge_groups_with_llm(groups, h, reviewed)
        self.assertEqual(sum(self.calls), update.MERGE_MAX_BATCHES * update.MERGE_BATCH_SIZE)
        self.assertEqual(len(reviewed), 24)
        self.calls.clear()
        update.merge_groups_with_llm(groups, h, reviewed)          # next run: only the 6 left
        self.assertEqual(sum(self.calls), 6)
        self.calls.clear()
        update.merge_groups_with_llm(groups, h, reviewed)          # then nothing
        self.assertEqual(self.calls, [])

    def test_failed_batch_is_not_remembered(self):
        h = hist(3)
        reviewed = {}
        self.ok = False
        update.merge_groups_with_llm(update.find_same_day_groups(h), h, reviewed)
        self.assertEqual(reviewed, {})

    def test_new_event_in_a_group_makes_it_reviewable_again(self):
        h = hist(1)
        reviewed = {}
        update.merge_groups_with_llm(update.find_same_day_groups(h), h, reviewed)
        self.calls.clear()
        h.append({"id": "new", "date": h[0]["date"], "conflict": "C0", "title": "x", "description": "", "source": "auto"})
        update.merge_groups_with_llm(update.find_same_day_groups(h), h, reviewed)
        self.assertEqual(sum(self.calls), 1)

    def test_without_memory_behaves_as_before(self):
        h = hist(20)
        update.merge_groups_with_llm(update.find_same_day_groups(h), h)
        self.assertEqual(sum(self.calls), 20)

    def test_memory_file_round_trip_and_pruning(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "r.json")
            self.assertEqual(update.load_reviewed(p), {})
            old = (date.today() - timedelta(days=update.MERGE_REVIEWED_DAYS + 5)).isoformat()
            update.save_reviewed({"a": date.today().isoformat(), "b": old, "c": "junk"}, p)
            self.assertEqual(list(update.load_reviewed(p)), ["a"])
            open(p, "w").write("not json")
            self.assertEqual(update.load_reviewed(p), {})


class SourceOrdering(unittest.TestCase):
    def test_tier_mix(self):
        items = [{"url": "https://www.bbc.com/x"}, {"url": "https://aljazeera.com/y"}, {"url": "https://news.un.org/z"},
                 {"url": "https://example.com/q"}]
        self.assertEqual(update.tier_mix(items), "T1=1 T2=1 T3=1 other=1")

    def test_sort_key_puts_tier_1_first_and_is_stable(self):
        urls = ["https://aljazeera.com/1", "https://hrw.org/2", "https://apnews.com/3", "https://dw.com/4", "https://bbc.co.uk/5"]
        items = [{"url": u} for u in urls]
        items.sort(key=lambda x: update.tier_of(x["url"]) or 9)
        self.assertEqual([x["url"] for x in items],
                         ["https://apnews.com/3", "https://bbc.co.uk/5", "https://hrw.org/2", "https://aljazeera.com/1", "https://dw.com/4"])

    def test_wider_search_costs_the_same_credit(self):
        self.assertEqual(update.TAVILY_MAX_RESULTS, 15)


if __name__ == "__main__":
    unittest.main()
