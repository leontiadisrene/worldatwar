"""The claim check and the two separate readings (scripts/claim_check.py). No network, no keys."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
for k in ("TAVILY_API_KEY", "GROQ_API_KEY", "CF_ACCOUNT_ID", "CF_API_TOKEN"):
    os.environ.setdefault(k, "test")

import claim_check as cc  # noqa: E402
import update  # noqa: E402

CARDS = [{"id": "sudan", "name": "Sudan", "who": "SAF vs RSF"}, {"id": "ssd", "name": "South Sudan", "who": ""},
         {"id": "mali", "name": "Mali", "who": ""}]
EVENT = {"id": "e1", "date": "2026-12-20", "conflict": "Sudan", "title": "Drone strike kills 13 civilians in Nyala",
         "description": "A drone strike on a displacement camp in Nyala killed 13 civilians."}


def report(url, title, content="", day="2026-12-20"):
    return {"url": url, "title": title, "content": content or title, "published_date": day}


BBC = report("https://www.bbc.com/news/a", "Drone strike in Sudan's Nyala kills 13 civilians",
             "A drone strike on a displacement camp in Nyala, Sudan, killed 13 civilians on Sunday.")
AJ = report("https://www.aljazeera.com/news/b", "Thirteen civilians killed in Nyala camp strike",
            "Sudan: a drone hit a displacement camp in Nyala.")


def check(results, event=EVENT, **kw):
    return cc.check(event, CARDS[0], CARDS, {}, results, update, fetch=False, **kw)


class Claims(unittest.TestCase):
    def test_a_claim_two_outlets_report_passes_with_its_sources(self):
        got = check([BBC, AJ])
        self.assertTrue(got["ok"], got["reason"])
        self.assertEqual(got["outlets"], 2)
        self.assertEqual({s["outlet"] for s in got["support"]}, {"bbc", "aljazeera"})

    def test_a_working_link_about_something_else_does_not_count(self):
        self.assertFalse(check([report("https://www.bbc.com/news/c", "Sudan talks open in Geneva")])["ok"])

    def test_the_wrong_conflict_does_not_count(self):
        other = report(BBC["url"], "Drone strike in South Sudan town kills 13 civilians", "A drone strike hit a camp.")
        self.assertFalse(check([other])["ok"])

    def test_an_old_report_does_not_count(self):
        self.assertFalse(check([dict(BBC, published_date="2026-11-01")])["ok"])

    def test_a_figure_no_report_gives_holds_the_event(self):
        wrong = dict(EVENT, title="Drone strike kills 130 civilians in Nyala", description="")
        got = check([BBC, AJ], wrong)
        self.assertFalse(got["ok"])
        self.assertIn("130", got["reason"])

    def test_one_tier_1_outlet_is_enough_but_one_side_needs_two(self):
        self.assertTrue(check([BBC])["ok"])
        self.assertFalse(check([BBC], need_two=True)["ok"])

    def test_the_summary_loses_a_sentence_with_an_unknown_figure(self):
        self.assertEqual(cc.backed_sentences("Fighting goes on. At least 900 died.", "13 civilians killed"), "Fighting goes on.")


class SecondOpinion(unittest.TestCase):
    def test_only_a_clear_no_removes_an_event_and_silence_removes_nothing(self):
        queue = [(EVENT, "excerpt", "llama"), (dict(EVENT, id="e2"), "excerpt", "llama")]
        answer = lambda p, w: {"answers": [{"n": 1, "verdict": "unclear"}, {"n": 2, "verdict": "no"}]}
        self.assertEqual(cc.second_opinion(queue, answer), {"e2"})

        def down(p, w):
            raise RuntimeError("429")
        self.assertEqual(cc.second_opinion(queue, down, log=lambda *a: None), set())


class SeparateReading(unittest.TestCase):
    def test_b_reads_only_what_a_did_not(self):
        a = [report(f"https://www.bbc.com/news/{i}", t) for i, t in enumerate(["Alpha one story", "Beta two story", "Gamma three story"])]
        b = [a[0], report("https://www.dawn.com/x", "Alpha one story")] + [
            report(f"https://www.{h}.com/{i}", t) for i, (h, t) in enumerate(
                [("aljazeera", "Delta four news"), ("france24", "Epsilon five news"), ("dw", "Zeta six news")])]
        set_a, set_b, separate = cc.split(a, b)
        self.assertTrue(separate)
        self.assertEqual([x["title"] for x in set_b], ["Delta four news", "Epsilon five news", "Zeta six news"])
        set_a, set_b, separate = cc.split(a, b[:3])
        self.assertFalse(separate)                       # too little of its own: both read everything, and it is said so
        self.assertEqual(set_a, set_b)

    def test_contradicting_readings_are_reviewed(self):
        a, b = {"ceasefire": {"status": "in_force"}, "events": [{"date": "2026-12-01"}]}, \
               {"ceasefire": {"status": "not_in_force"}, "events": [{"date": "2026-12-09"}]}
        self.assertEqual(update.compare(a, b, separate=True), ["ceasefire mismatch"])
        self.assertEqual(update.compare(a, b), ["event-date mismatch"])


if __name__ == "__main__":
    unittest.main()
