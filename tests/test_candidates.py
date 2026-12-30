"""Free research of new places + approval (no network, no real models)."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
sys.path.insert(0, HERE)
for k in ("TAVILY_API_KEY", "GROQ_API_KEY", "CF_ACCOUNT_ID", "CF_API_TOKEN"):
    os.environ.setdefault(k, "t")
os.environ["RSS_FEEDS"] = "0"
import candidates as C  # noqa: E402
import update  # noqa: E402
import test_update_integration as TI  # noqa: E402

GOOD = [{"title": "Rebels attack Mocimboa", "url": "https://www.bbc.com/news/m1", "content": "x", "published_date": ""},
        {"title": "Fighting in Cabo Delgado", "url": "https://www.aljazeera.com/m2", "content": "x", "published_date": ""}]


def answer(conf="medium", state="high", urls=("https://www.bbc.com/news/m1", "https://www.aljazeera.com/m2")):
    return {"current": "Fighting continues.", "sources": [{"label": "x", "url": u} for u in urls], "events": [],
            "confidence": conf, "escalation": {"state": state, "position": "mid",
                                               "evidence": {"date": "2026-12-16", "what": "attack"}, "note": "Attack in Cabo Delgado"}}


class Stubs(unittest.TestCase):
    NAMES = ("run_researcher", "url_valid", "groq_with_fallback", "groq_with_fallback_src")

    def setUp(self):
        self.saved = {n: getattr(update, n) for n in self.NAMES}
        update.url_valid = lambda url, urls: True
        self.out = {"A": answer(), "B": answer()}
        update.run_researcher = lambda role, prompt, taken: (self.out[role], "cloudflare" if role == "A" else "groq")

    def tearDown(self):
        for n, v in self.saved.items():
            setattr(update, n, v)


class Research(Stubs):
    def test_ready_needs_two_sources_tier_1_or_2_and_real_fighting(self):
        r = C.research_place("Mozambique", GOOD, update)
        self.assertEqual((r["status"], r["verified_by"]), ("ready", "cloudflare+groq"))

    def test_weak_when_only_tier_3_or_calm(self):
        self.out = {"A": answer(urls=("https://www.aljazeera.com/m2", "https://www.dw.com/x")),
                    "B": answer(urls=("https://www.aljazeera.com/m2", "https://www.dw.com/x"))}
        self.assertEqual(C.research_place("Mozambique", GOOD, update)["status"], "weak")
        self.out = {"A": answer(state="simmering"), "B": answer(state="simmering")}
        self.assertEqual(C.research_place("Mozambique", GOOD, update)["status"], "weak")

    def test_one_researcher_is_never_enough_and_confidence_is_never_high(self):
        def one(role, prompt, taken):
            if role == "B":
                raise RuntimeError("down")
            return answer(conf="high"), "cloudflare"
        update.run_researcher = one
        r = C.research_place("Mozambique", GOOD, update)
        self.assertEqual(r["status"], "weak")
        self.assertNotEqual(r["confidence"], "high")

    def test_both_down_gives_nothing(self):
        def down(role, prompt, taken):
            raise RuntimeError("down")
        update.run_researcher = down
        self.assertIsNone(C.research_place("Mozambique", GOOD, update))


class Run(Stubs):
    def radar(self, *places):
        return {"places": [{"place": p, "status": "new", "items": 4, "outlets": 3} for p in places],
                "_evidence": {p: list(GOOD) for p in places}}

    def test_cap_per_run_interval_and_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "c.json")
            now = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
            ddg = lambda q, t: []
            got = C.run(self.radar("A1", "B2", "C3"), update, path, ddg, now, lambda s: None)
            self.assertEqual(len(got), C.MAX_PER_RUN)
            got = C.run(self.radar("A1", "B2", "C3"), update, path, ddg, now + timedelta(hours=12), lambda s: None)
            self.assertEqual(sorted(c["place"] for c in got), ["A1", "B2", "C3"])      # third one now; first two not redone
            self.assertEqual(len(json.load(open(path))["candidates"]), 3)

    def test_gone_from_radar_for_weeks_is_dropped(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "c.json")
            old = (datetime.now(timezone.utc) - timedelta(days=C.KEEP_DAYS + 2)).isoformat()
            json.dump({"candidates": [{"place": "Old", "status": "weak", "researched": old, "sources": []}]}, open(path, "w"))
            self.assertEqual(C.run({"places": [], "_evidence": {}}, update, path, lambda q, t: []), [])

    def test_run_never_raises(self):
        self.assertEqual(C.run(None, update, "/nonexistent/x.json"), [])


class Approve(Stubs):
    def setUp(self):
        super().setUp()
        self.d = tempfile.mkdtemp()
        self.cp, self.pp, self.fp = (os.path.join(self.d, n) for n in ("c.json", "conf.json", "p.json"))
        json.dump({"candidates": [
            {"place": "Mozambique", "status": "ready", "current": "Fighting.", "sources": [{"label": "BBC: x", "url": "https://www.bbc.com/a"}],
             "confidence": "medium", "verified_by": "cloudflare+groq"},
            {"place": "Haiti", "status": "weak", "current": "x", "sources": [], "confidence": "low", "verified_by": "x"}]}, open(self.cp, "w"))
        json.dump([{"id": "ukraine", "name": "Ukraine"}], open(self.pp, "w"))
        json.dump({"coords": {"Mozambique": [-18.7, 35.5]}}, open(self.fp, "w"))
        update.groq_with_fallback = lambda m, p, max_tokens=800, json_mode=False: {
            "who": "Insurgents vs Mozambique army", "what": "Insurgency in the north", "when": "Since 2017", "how": "Raids"}

    def tearDown(self):
        super().tearDown()
        shutil.rmtree(self.d, ignore_errors=True)

    def test_ready_candidate_is_added_as_free_flashpoint(self):
        e = C.approve("mozambique", update, self.pp, self.cp, self.fp)
        self.assertEqual((e["tier"], e.get("search"), e["lat"], e["lon"]), ("flash", None, -18.7, 35.5))
        saved = json.load(open(self.pp))
        self.assertEqual([c["id"] for c in saved], ["ukraine", "mozambique"])
        self.assertEqual(saved[1]["who"], "Insurgents vs Mozambique army")

    def test_refuses_weak_unknown_duplicate_and_missing_coordinates(self):
        for place in ("Haiti", "Atlantis"):
            with self.assertRaises(SystemExit):
                C.approve(place, update, self.pp, self.cp, self.fp)
        C.approve("Mozambique", update, self.pp, self.cp, self.fp)
        with self.assertRaises(SystemExit):
            C.approve("Mozambique", update, self.pp, self.cp, self.fp)
        json.dump({"coords": {}}, open(self.fp, "w"))
        json.dump([], open(self.pp, "w"))
        with self.assertRaises(SystemExit):
            C.approve("Mozambique", update, self.pp, self.cp, self.fp)


class FreeSearchConflictInTheDailyRun(unittest.TestCase):
    load = TI.EndToEnd.load
    NAMES = ("tavily", "cloudflare", "groq", "url_valid")

    def setUp(self):
        self.saved = {n: getattr(update, n) for n in self.NAMES}     # before the integration setUp replaces them
        self.sleep = update.time.sleep
        TI.EndToEnd.setUp(self)

    def tearDown(self):
        TI.EndToEnd.tearDown(self)
        for n, v in self.saved.items():
            setattr(update, n, v)
        update.time.sleep = self.sleep

    def test_tavily_failure_falls_back_to_free_search(self):
        ddg = C.ddg_results
        asked = []
        orig_tavily = update.tavily

        def flaky(q, depth="basic"):
            asked.append(q)
            if "gaza" in q.lower():
                raise RuntimeError("432 plan limit")
            return orig_tavily(q, depth)
        update.tavily = flaky
        C.ddg_results = lambda q, tier_of, limit=15: TI.fake_results("gaza")
        try:
            update.main()
        finally:
            C.ddg_results = ddg
        self.assertEqual(len(asked), 3)
        self.assertIn("Test paragraph.", self.load()["gaza"]["current"])


class TavilyShare(unittest.TestCase):
    def test_conflicts_take_turns_and_the_month_is_never_overspent(self):
        ids = [f"c{i}" for i in range(17)]
        usage = {"cycle_budget": 1000, "credits_used": 0, "paid": {}}
        counts = dict.fromkeys(ids, 0)
        for day in range(1, 32):
            for hour in (1, 13):
                now = datetime(2027, 1, day, hour, tzinfo=timezone.utc)
                for i in update.tavily_share(usage, now, ids):
                    usage["credits_used"] += 1
                    usage["paid"][i] += 1
                    counts[i] += 1
        self.assertLessEqual(usage["credits_used"], 950)
        self.assertLessEqual(max(counts.values()) - min(counts.values()), 1)
        self.assertGreaterEqual(min(counts.values()), 55)


if __name__ == "__main__":
    unittest.main()
