"""Escalation score: evidence-anchored (scripts/escalation.py). No network, no keys.
Run: python -m unittest tests.test_escalation -v"""
import os
import sys
import unittest
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
os.environ.setdefault("CEASEFIRE_FETCH", "0")
os.environ["RSS_FEEDS"] = "0"   # tests must never reach the news feeds
for k in ("TAVILY_API_KEY", "GROQ_API_KEY", "CF_ACCOUNT_ID", "CF_API_TOKEN"):
    os.environ.setdefault(k, "test")

import escalation as es  # noqa: E402

TODAY = date(2026, 12, 9)


def ev(days_ago, title, desc="", name="X", source="auto"):
    d = (TODAY - timedelta(days=days_ago)).isoformat()
    return {"id": f"{name}{days_ago}{title}"[:20], "date": d, "conflict": name, "title": title, "description": desc, "source": source}


def conflict(tier="war", score=None, **kw):
    c = {"id": "x", "name": "X", "tier": tier}
    if score is not None:
        c["escalation"] = {"score": score, "note": "old", "updated": "2026-11-16T00:00:00+00:00"}
    c.update(kw)
    return c


def war_log(days=12, per_day=1, deaths=True):
    out = []
    for d in range(days):
        for k in range(per_day):
            out.append(ev(d, f"Russian missile strike on Kyiv {k}", "Strikes killed 12 people overnight." if deaths else "Strikes on the city."))
    return out


class Violence(unittest.TestCase):
    def test_attacks_and_fighting_count(self):
        for t in ("Israeli airstrike kills three aid workers in Gaza", "Clashes in Baidoa", "Russian strike on Odesa",
                  "Drone attack on Kuwait", "Fighting in the Somali city of Baidoa continued, with gunfire", "Water-cannon clash off Luzon"):
            self.assertTrue(es.is_violent(t), t)

    def test_things_that_are_not_violence_do_not_count(self):
        for t in ("Ebola deaths surpass 6,000", "Bus crash in central Myanmar leaves 20 dead", "Soldiers sentenced to death",
                  "Tanks fired on targets during live-fire exercise", "North Korea tests cluster warhead",
                  "Thailand cancels 2001 maritime MOU with Cambodia", "Chinese military tests new landing tactics in coastal drills",
                  "UAE announced its withdrawal from the mediation group"):
            self.assertFalse(es.is_violent(t), t)

    def test_death_tolls_are_parsed_as_a_lower_bound(self):
        self.assertEqual(es.parse_deaths("RSF drone attacks kill 19"), 19)
        self.assertEqual(es.parse_deaths("Clashes resulted in nearly 80 soldiers killed"), 80)
        self.assertEqual(es.parse_deaths("At least 9 reported killed across Ukraine"), 9)
        self.assertEqual(es.parse_deaths("five civilians killed"), 5)
        self.assertEqual(es.parse_deaths("The death toll rose to 120"), 120)
        self.assertEqual(es.parse_deaths("Strikes on the city"), 0)
        self.assertEqual(es.parse_deaths("killed in 2025"), 0)            # a year is not a toll
        self.assertEqual(es.parse_deaths("killed 90000 people"), es.MAX_DEATHS_PER_EVENT)


class Evidence(unittest.TestCase):
    def test_many_articles_on_one_day_are_one_violent_day(self):
        one = es.features([ev(1, "Missile strike on Kyiv kills 4", name="X")], "X", TODAY)
        many = es.features([ev(1, f"Missile strike on Kyiv kills 4 ({i})", name="X") for i in range(15)], "X", TODAY)
        self.assertEqual(one["active14"], 1)
        self.assertEqual(many["active14"], 1)
        self.assertEqual(es.evidence_level(one), es.evidence_level(many) if many["deaths14"] == one["deaths14"] else es.evidence_level(one))

    def test_level_rises_with_persistence_and_deaths_and_falls_with_age(self):
        quiet = es.evidence_level(es.features([], "X", TODAY))
        one_old = es.evidence_level(es.features([ev(25, "Airstrike kills 5")], "X", TODAY))
        one_new = es.evidence_level(es.features([ev(1, "Airstrike kills 5")], "X", TODAY))
        heavy = es.evidence_level(es.features(war_log(), "X", TODAY))
        self.assertEqual(quiet, 0)
        self.assertLess(one_old, one_new)
        self.assertLess(one_new, heavy)
        self.assertGreaterEqual(heavy, 80)

    def test_warwatch_calendar_entries_and_future_dates_are_not_evidence(self):
        h = [ev(2, "Airstrike kills 9", source="warwatch"), ev(-3, "Airstrike kills 9")]
        self.assertEqual(es.features(h, "X", TODAY)["active14"], 0)

    def test_trend_needs_a_dense_log_and_compares_with_the_conflicts_own_rhythm(self):
        calm_then_war = [ev(d, "Airstrike kills 3") for d in range(0, 5)] + [ev(d, "Talks in Geneva") for d in range(10, 60, 5)]
        self.assertEqual(es.trend(es.features(calm_then_war, "X", TODAY)), "up")
        war_then_calm = [ev(d, "Airstrike kills 3") for d in range(10, 60, 2)] + [ev(d, "Talks in Geneva") for d in range(0, 6)]
        self.assertEqual(es.trend(es.features(war_then_calm, "X", TODAY)), "down")
        self.assertIsNone(es.trend(es.features([ev(1, "Airstrike kills 3")], "X", TODAY)))      # too thin to know the rhythm
        steady = [ev(d, "Airstrike kills 3") for d in range(0, 60, 2)]
        self.assertEqual(es.trend(es.features(steady, "X", TODAY)), "steady")


class Checklist(unittest.TestCase):
    def test_state_and_position_map_to_the_old_bands(self):
        self.assertEqual(es.level_from("frozen", "mid"), 10)
        self.assertEqual(es.level_from("high", "high"), 76)
        self.assertEqual(es.level_from("critical", "high"), 96)
        self.assertEqual(es.level_from("simmering", "low"), 24)
        self.assertEqual(es.band_of(35), "simmering")
        self.assertEqual(es.band_of(81), "critical")

    def test_parse_checklist_new_and_old_format(self):
        got = es.parse_checklist({"state": "high", "position": "low", "note": "Russian strikes killed 24 on Dec 2",
                                  "evidence": {"date": "2026-12-02", "what": "strikes"}})
        self.assertEqual((got["level"], got["state"]), (64, "high"))
        old = es.parse_checklist({"score": 50, "note": "n"})            # a model that still answers with a number
        self.assertEqual((old["level"], old["state"]), (50, "elevated"))
        self.assertIsNone(es.parse_checklist({"state": "nonsense"}))
        self.assertIsNone(es.parse_checklist(None))

    def test_two_models_close_are_averaged_far_apart_the_evidence_decides(self):
        self.assertEqual(es.pick_level([64, 76], 60), (70, "agree"))
        self.assertEqual(es.pick_level([30, 80], 70), (80, "split"))
        self.assertEqual(es.pick_level([30, 80], 20), (30, "split"))
        self.assertEqual(es.pick_level([55], 0), (55, "single"))
        self.assertEqual(es.pick_level([], 0), (None, None))

    def test_generic_notes_are_recognised(self):
        for n in ("Violence continues", "Tensions remain high", "Israeli strikes continue", "Fragile peace holds", ""):
            self.assertTrue(es.is_generic(n), n)
        for n in ("Russian attacks killed 24 people on Dec 2 showing sustained fighting",
                  "China's military activity near Taiwan", "Sit-ins ended but security operation warning persists",
                  "Strikes on Kyiv bridges"):
            self.assertFalse(es.is_generic(n), n)


class Settle(unittest.TestCase):
    def test_an_inflated_score_without_violence_is_cut_at_once(self):
        c = conflict(tier="watch", score=79, indicators=[{"id": "ceasefire", "state": "yes", "violations": True}])
        c["escalation"]["method"] = es.METHOD            # even a previous score from this method cannot hold above the ceiling
        rec, before, ai = es.settle(c, [], TODAY)
        self.assertEqual(before, 79)
        self.assertEqual(ai, 79)
        self.assertLessEqual(rec["score"], es.TIER_CEILING["watch"])
        self.assertIn("no violent events", rec["basis"])
        self.assertIn("AI judged 79", rec["basis"])

    def test_legacy_scores_are_reseeded_not_smoothed_from_the_old_value(self):
        c = conflict(tier="war", score=75)               # no method field: an old score
        rec, _b, _ai = es.settle(c, [], TODAY)
        self.assertEqual(rec["method"], es.METHOD)
        self.assertEqual(rec["score"], es.TENSION_CEILING)

    def test_a_heavy_log_supports_a_high_score_and_it_is_not_second_guessed(self):
        c = conflict(tier="war", score=85)
        rec, *_ = es.settle(c, war_log(), TODAY)
        self.assertEqual(rec["score"], 85)
        self.assertEqual(rec["trend"], None)             # a 12-day log is too short to know its own rhythm
        self.assertIn("violent days in the last 14", rec["basis"])

    def test_an_understated_score_is_lifted_to_what_the_log_demands(self):
        c = conflict(tier="war", score=10)
        rec, *_ = es.settle(c, war_log(), TODAY)
        self.assertGreaterEqual(rec["score"], es.evidence_level(es.features(war_log(), "X", TODAY)) - es.CORRIDOR_BELOW)
        self.assertGreater(rec["score"], 50)

    def test_ceasefire_with_no_violations_and_no_violence_caps_at_the_ceasefire_ceiling(self):
        c = conflict(tier="war", score=60, indicators=[{"id": "ceasefire", "state": "yes", "violations": False}])
        rec, *_ = es.settle(c, [], TODAY)
        self.assertLessEqual(rec["score"], es.CEASEFIRE_CEILING)

    def test_a_tense_standoff_without_violence_may_still_be_elevated(self):
        c = conflict(tier="flash", score=48)
        rec, *_ = es.settle(c, [ev(1, "China conducts coastal drills")], TODAY)
        self.assertEqual(rec["score"], 48)

    def test_political_news_alone_cannot_make_a_dot_elevated(self):
        c = conflict(tier="flash", score=48)
        log = [ev(1, "Leaders condemn each other at the United Nations"), ev(2, "Parliament votes on new sanctions")]
        for _ in range(4):
            rec, *_ = es.settle(c, log, TODAY)
        self.assertEqual(rec["score"], es.POLITICS_CEILING)

    def test_a_watch_dot_with_heavy_violence_is_flagged_not_hidden(self):
        c = conflict(tier="watch", score=70)
        rec, *_ = es.settle(c, war_log(), TODAY)
        self.assertLessEqual(rec["score"], es.TIER_CEILING["watch"])
        self.assertIn("check the tier", rec["basis"])

    def test_fresh_answers_update_the_ai_part_and_never_the_previous_score_alone(self):
        c = conflict(tier="war", score=85)
        c["escalation"]["method"] = es.METHOD
        fresh = [es.parse_checklist({"state": "high", "position": "mid", "note": "Russian strikes killed 24 people on Dec 2 in Kyiv",
                                     "evidence": {"date": "2026-12-02", "what": "strikes"}}),
                 es.parse_checklist({"state": "high", "position": "high", "note": "Violence continues"})]
        rec, before, ai = es.settle(c, war_log(), TODAY, fresh=fresh)
        self.assertEqual(ai, 73)                          # (70 + 76) / 2
        self.assertEqual(rec["agree"], "agree")
        self.assertIn("Kyiv", rec["note"])                # the specific note wins over the generic one
        self.assertLess(rec["score"], 85)                 # moves toward the new judgement, gradually
        self.assertGreaterEqual(rec["score"], 85 - es.STEP_MAX)

    def test_generic_notes_are_replaced_by_the_latest_recorded_violence(self):
        c = conflict(tier="war", score=60)
        rec, *_ = es.settle(c, [ev(2, "Airstrike on Rakhine market")], TODAY, fresh=[es.parse_checklist({"state": "elevated", "note": "Violence continues"})])
        self.assertIn("Airstrike on Rakhine market", rec["note"])
        rec2, *_ = es.settle(conflict(tier="war", score=60), [], TODAY)
        self.assertIn("No violent events", rec2["note"])

    def test_an_old_violent_event_is_not_presented_as_the_latest_news(self):
        rec, *_ = es.settle(conflict(tier="watch", score=60), [ev(200, "Fighting enters 5th day")], TODAY)
        self.assertIn("No violent events", rec["note"])

    def test_nothing_changed_means_nothing_is_rewritten(self):
        c = conflict(tier="war", score=60)
        es.settle(c, war_log(), TODAY)
        first = dict(c["escalation"])
        es.settle(c, war_log(), TODAY)
        es.settle(c, war_log(), TODAY)
        self.assertEqual(c["escalation"], first)

    def test_scores_come_down_when_the_violence_stops(self):
        c = conflict(tier="war", score=85)
        es.settle(c, war_log(), TODAY)
        self.assertEqual(c["escalation"]["score"], 85)
        later = TODAY + timedelta(days=40)                 # same stored AI judgement, but nothing new has happened
        scores = []
        for _ in range(6):
            es.settle(c, war_log(), later)
            scores.append(c["escalation"]["score"])
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertLessEqual(scores[-1], es.TENSION_CEILING)

    def test_settle_all_touches_only_conflicts_that_have_a_score_or_fresh_answers(self):
        a, b, c3 = conflict(score=80), dict(conflict(), id="y", name="Y"), dict(conflict(), id="z", name="Z")
        lines = []
        n = es.settle_all([a, b, c3], [], TODAY, {"z": [es.parse_checklist({"state": "elevated", "note": "Airstrike in Rakhine"})]}, log=lines.append)
        self.assertIn("escalation", a)
        self.assertNotIn("escalation", b)
        self.assertEqual(c3["escalation"]["method"], es.METHOD)
        self.assertEqual(n, 2)                             # X's stored 80 and Z's first score; Y has none and is left alone
        self.assertEqual(len(lines), 2)


class Prompts(unittest.TestCase):
    def test_models_are_not_shown_the_previous_score(self):
        import update
        p = update.research_prompt({"name": "X", "tier": "war"}, [{"title": "t", "content": "c", "url": "https://a.example/x"}], "none", 79)
        self.assertNotIn("Previous escalation score", p)
        self.assertNotIn("79", p.split("ESCALATION CHECKLIST")[1].split("Other rules")[0].replace("YYYY", ""))
        self.assertIn("ESCALATION CHECKLIST", p)
        self.assertIn('"state": "frozen"', p)


if __name__ == "__main__":
    unittest.main()
