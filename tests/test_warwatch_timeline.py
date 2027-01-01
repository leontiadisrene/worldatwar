"""The timeline engine (first fighting vs reclassification vs escalation vs occupation vs end), the two-model
judge's combination rules, and the geography helper. Synthetic text; no network, no keys.
Run: python -m unittest tests.test_warwatch_timeline -v"""
import json
import os
import sys
import unittest
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
import warwatch as w  # noqa: E402
import warwatch_geo as geo  # noqa: E402
import warwatch_llm as llm  # noqa: E402
import warwatch_timeline as tl  # noqa: E402

TODAY = date(2026, 11, 27)

UKR = [
    {"heading": "Historical background", "paras": [
        "Hostilities between the two States began in 2014 when Russia intervened in Crimea and eastern Ukraine.",
        "From mid-2014 the armed conflict became international because of the direct involvement of Russian armed forces.",
        "On 24 February 2022, Russian forces launched a full-scale invasion of Ukraine from several directions.",
        "In August 2024, Ukrainian forces took control of parts of the Kursk region, which Russia regained in April 2025.",
        "The reporting period runs from 1 January 2024 to 30 June 2024 for the purposes of this update.",
    ]},
]


def kinds(entries):
    return [(e["date"], e["kind"]) for e in entries]


class Mentions(unittest.TestCase):
    def test_precision_day_month_range_year(self):
        m = tl.mentions("On 24 February 2022 and in March 2023, during 2014\u20132016 and in 2019.", TODAY)
        self.assertEqual([(x["iso"], x["precision"]) for x in m if not x.get("range_end")],
                         [("2022-02-24", "day"), ("2023-03-01", "month"), ("2014-01-01", "year"), ("2019-01-01", "year")])

    def test_future_and_absurd_years_are_ignored(self):
        self.assertEqual(tl.mentions("In 2031 and in 1850.", TODAY), [])

    def test_approximate_markers(self):
        m = tl.mentions("From mid-2014 the situation changed.", TODAY)
        self.assertTrue(m[0]["approx"])
        self.assertEqual(tl.fmt({"date": "2014-01-01", "precision": "year", "approx": True}), "c. 2014")
        self.assertEqual(tl.fmt({"date": "2022-02-24", "precision": "day", "approx": False}), "24 Feb 2022")


class Classification(unittest.TestCase):
    def kind(self, sent, date_text):
        i = sent.index(date_text)
        return tl.classify_mention(sent, sent[max(0, i - 45):i])[0]

    def test_first_fighting_reclassification_escalation(self):
        self.assertEqual(self.kind("Hostilities between the two States began in 2014 when Russia intervened.", "2014"), "first_hostilities")
        self.assertEqual(self.kind("From mid-2014 the armed conflict became international because of Russian forces.", "2014"), "reclassification")
        self.assertEqual(self.kind("On 24 February 2022, Russian forces launched a full-scale invasion of Ukraine.", "24 February 2022"), "escalation")

    def test_reclassification_remembers_the_new_type(self):
        k, t = tl.classify_mention("In 2014 the conflict became international when the State intervened.", "In ")
        self.assertEqual((k, t), ("reclassification", tl.IAC))
        k, t = tl.classify_mention("In 2011 the situation became a non-international armed conflict again.", "In ")
        self.assertEqual((k, t), ("reclassification", tl.NIAC))

    def test_occupation_start_and_regained_is_its_end(self):
        s = "In August 2024, Ukrainian forces took control of parts of the Kursk region, which Russia regained in April 2025."
        self.assertEqual(self.kind(s, "August 2024"), "occupation_start")
        self.assertEqual(self.kind(s, "April 2025"), "occupation_end")

    def test_end_cues(self):
        self.assertEqual(self.kind("The conflict ended in March 2025 after a ceasefire.", "March 2025"), "end")

    def test_wording_seen_on_the_live_ukraine_page(self):
        """Phrasings taken from the live Russia-Ukraine page: a leading 'On <day>' that reports regained control, a
        'Since <month year>' status that is the start of the armed confrontation, and an annexation (a legal act,
        not the start of an occupation)."""
        self.assertEqual(self.kind("On 26 April 2025, Russia reported restoring authority over the last populated area of Kursk.",
                                   "26 April 2025"), "occupation_end")
        self.assertEqual(self.kind("Since March 2014, the two States have been in armed confrontation.", "March 2014"), "first_hostilities")
        self.assertEqual(self.kind("Since February 2022, the full-scale invasion has intensified across the front.", "February 2022"), "escalation")
        self.assertEqual(self.kind("From 30 September 2022, following the purported incorporation of the DPR and LPR, Russia asserted "
                                   "sovereignty over the occupied areas.", "30 September 2022"), "other")

    def test_a_regained_control_clause_does_not_end_the_occupation_it_describes(self):
        s = "In August 2024, Ukrainian forces took control of parts of the Kursk region, which Russia regained control of on 26 April 2025."
        self.assertEqual(self.kind(s, "August 2024"), "occupation_start")
        self.assertEqual(self.kind(s, "26 April 2025"), "occupation_end")

    def test_reporting_periods_are_not_milestones(self):
        self.assertEqual(self.kind("The reporting period runs from 1 January 2024 to 30 June 2024 for this update.", "1 January 2024"), None)


class Timeline(unittest.TestCase):
    def test_ukraine_example_separates_the_start_from_the_reclassification_and_the_escalation(self):
        t = tl.build_timeline(UKR, [], TODAY, log=lambda *_: None)
        k = dict((kd, d) for d, kd in kinds(t))
        self.assertEqual(k["first_hostilities"], "2014-01-01")
        self.assertEqual(k["reclassification"], "2014-01-01")
        self.assertEqual(k["escalation"], "2022-02-24")
        s = tl.summarize(t)
        self.assertEqual(s["first_hostilities"]["date"], "2014-01-01")
        self.assertEqual([e["date"] for e in s["escalations"]], ["2022-02-24"])
        self.assertFalse([e for e in t if "reporting period" in e["quote"]])
        self.assertTrue(all(e["verified"] == "rule" for e in t))

    def test_a_year_in_a_section_title_gives_the_first_hostilities(self):
        secs = [{"heading": "Origins of the conflict (2011\u20132013)", "paras": []}]
        t = tl.build_timeline(secs, [], TODAY, log=lambda *_: None)
        self.assertEqual([(e["kind"], e["date"], e["basis"]) for e in t], [("first_hostilities", "2011-01-01", "heading")])

    def test_end_label_preserves_text_of_the_same_month(self):
        confs = [{"id": "c", "title": "IAC X", "types": [tl.IAC], "ended": True, "end_label": "Ended March 2025"}]
        secs = [{"heading": "", "paras": ["The conflict ended in March 2025 after a ceasefire took effect."]}]
        t = tl.build_timeline(secs, [{"version_date": "2025-04-01", "conflicts": confs}], TODAY, log=lambda *_: None)
        ends = [e for e in t if e["kind"] == "end"]
        self.assertEqual(len(ends), 2)
        self.assertEqual({e["basis"] for e in ends}, {"data", "text"})
        self.assertEqual(next(e["source_id"] for e in ends if e["basis"] == "data"), "c")

    def test_type_change_between_versions_is_a_reclassification_between_those_dates(self):
        v1 = {"version_date": "2023-07-01", "conflicts": [{"id": "c", "title": "X", "types": [tl.NIAC], "ended": False, "end_label": ""}]}
        v2 = {"version_date": "2025-01-01", "conflicts": [{"id": "c", "title": "X", "types": [tl.IAC], "ended": False, "end_label": ""}]}
        t = tl.build_timeline([], [v1, v2], TODAY, log=lambda *_: None)
        e = t[0]
        self.assertEqual((e["kind"], e["basis"], e["approx"], e["to_type"]), ("reclassification", "version-diff", True, tl.IAC))

    def test_only_the_occupation_label_appearing_is_not_a_reclassification(self):
        v1 = {"version_date": "2023-07-01", "conflicts": [{"id": "c", "title": "X", "types": [tl.IAC], "ended": False, "end_label": ""}]}
        v2 = {"version_date": "2026-11-03", "conflicts": [{"id": "c", "title": "X", "types": [tl.IAC, tl.OCC], "ended": False, "end_label": ""}]}
        t = tl.build_timeline([], [v1, v2], TODAY, log=lambda *_: None)
        self.assertEqual([e["kind"] for e in t], ["occupation_start"])

    def test_several_page_versions_are_all_used_without_duplicates(self):
        t = tl.build_timeline([UKR, UKR], [], TODAY, log=lambda *_: None)
        self.assertEqual(len(t), len(tl.build_timeline(UKR, [], TODAY, log=lambda *_: None)))

    def test_kind_of_year(self):
        t = tl.build_timeline(UKR, [], TODAY, log=lambda *_: None)
        self.assertEqual(tl.kind_of_year(t, {"2022"})[0], "escalation")
        self.assertEqual(tl.kind_of_year(t, {"2014"})[0], "reclassification")
        self.assertEqual(tl.kind_of_year(t, {"1999"}), (None, None))


class JudgeInTimeline(unittest.TestCase):
    def test_models_can_relabel_and_disagreement_drops_the_entry(self):
        calls = []

        def judge(items):
            calls.append(len(items))
            out = []
            for it in items:
                if it["rule"] == "first_hostilities":
                    out.append(("reclassification", "models"))           # the models overrule the keyword rule
                elif it["rule"] == "escalation":
                    out.append((None, "disagree"))                       # no agreement: dropped
                else:
                    out.append((it["rule"], "rule+model"))
            return out
        t = tl.build_timeline(UKR, [], TODAY, judge=judge, log=lambda *_: None)
        self.assertNotIn("escalation", [e["kind"] for e in t])
        self.assertNotIn("first_hostilities", [e["kind"] for e in t])
        self.assertTrue(all(e["verified"] in ("models", "rule+model") for e in t))

    def test_judge_failure_keeps_rule_labels(self):
        def broken(items):
            raise RuntimeError("quota")
        t = tl.build_timeline(UKR, [], TODAY, judge=broken, log=lambda *_: None)
        self.assertIn("first_hostilities", [e["kind"] for e in t])
        self.assertTrue(all(e["verified"] == "rule" for e in t))

    def test_wrong_number_of_answers_counts_as_failure(self):
        t = tl.build_timeline(UKR, [], TODAY, judge=lambda items: [], log=lambda *_: None)
        self.assertTrue(all(e["verified"] == "rule" for e in t))


class CombineRules(unittest.TestCase):
    def test_kind(self):
        self.assertEqual(llm.combine_kind("escalation", None, None), ("escalation", "rule"))
        self.assertEqual(llm.combine_kind("escalation", "first_hostilities", "first_hostilities"), ("first_hostilities", "models"))
        self.assertEqual(llm.combine_kind("escalation", "escalation", None), ("escalation", "rule+model"))
        self.assertEqual(llm.combine_kind("escalation", "first_hostilities", "end"), (None, "disagree"))
        self.assertEqual(llm.combine_kind("escalation", "unclear", "unclear"), (None, "models"))
        self.assertEqual(llm.combine_kind("escalation", "first_hostilities", None), (None, "disagree"))

    def test_same(self):
        self.assertEqual(llm.combine_same("a", "a"), ("a", "models"))
        self.assertEqual(llm.combine_same("none", "none"), ("none", "models"))
        self.assertEqual(llm.combine_same("a", "b"), (None, "disagree"))
        self.assertEqual(llm.combine_same("a", None), ("a", "single"))
        self.assertEqual(llm.combine_same(None, None), (None, "none"))


class JudgeTalkingToModels(unittest.TestCase):
    def test_independent_families_and_validated_answers(self):
        def ask(prompt):
            return [("llama", {"results": [{"i": 0, "label": "first_hostilities"}, {"i": 1, "label": "nonsense"}]}),
                    ("qwen", {"results": [{"i": 0, "label": "first_hostilities"}, {"i": 1, "label": "end"}]}),
                    ("qwen", {"results": [{"i": 0, "label": "end"}]})]                  # a third answer is ignored
        j = llm.kind_judge(log=lambda *_: None, ask=ask, pause=0, sleep=lambda s: None)
        out = j([{"date": "2014-01-01", "precision": "year", "quote": "x", "rule": "escalation"},
                 {"date": "2015-01-01", "precision": "year", "quote": "y", "rule": "end"}])
        self.assertEqual(out[0], ("first_hostilities", "models"))
        self.assertEqual(out[1], ("end", "rule+model"))            # one model's answer was invalid; the other agrees with the rule

    def test_two_answers_from_the_same_family_are_not_independent(self):
        ask = lambda p: [("qwen", {"results": [{"i": 0, "match": "a"}]}), ("qwen", {"results": [{"i": 0, "match": "a"}]})]
        j = llm.same_conflict_judge(log=lambda *_: None, ask=ask, pause=0, sleep=lambda s: None)
        out = j([{"ww": {"title": "t"}, "candidates": [{"id": "a"}, {"id": "b"}]}])
        self.assertEqual(out, [("a", "single")])

    def test_candidate_id_must_be_one_of_the_candidates(self):
        ask = lambda p: [("llama", {"results": [{"i": 0, "match": "zzz"}]}), ("qwen", {"results": [{"i": 0, "match": "none"}]})]
        j = llm.same_conflict_judge(log=lambda *_: None, ask=ask, pause=0, sleep=lambda s: None)
        self.assertEqual(j([{"ww": {}, "candidates": [{"id": "a"}]}]), [("none", "single")])

    def test_no_models_available_gives_no_answers_and_budget_is_respected(self):
        j = llm.same_conflict_judge(log=lambda *_: None, ask=lambda p: [], max_rounds=1, pause=0, sleep=lambda s: None)
        items = [{"ww": {}, "candidates": [{"id": "a"}]}] * 12                         # 3 rounds needed, 1 allowed
        out = j(items)
        self.assertEqual(len(out), 12)
        self.assertTrue(all(o == (None, "none") for o in out))


class Geography(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.g = geo.load(os.path.join(HERE, "..", "countries-110m.json"))

    def test_ids_are_three_digit_and_equivalent(self):
        self.assertEqual(self.g.name("51"), "Armenia")
        self.assertEqual(self.g.name("051"), "Armenia")
        self.assertEqual(self.g.name(804), "Ukraine")

    def test_point_in_country_and_antimeridian(self):
        self.assertIn("804", self.g.countries_at(49.0, 32.0))
        self.assertNotIn("643", self.g.countries_at(49.0, 32.0))
        lat, lon = self.g.centroid("643")
        self.assertTrue(-180 <= lon <= 180, lon)                    # Russia crosses the antimeridian: no 200-degree centroid

    def test_dot_for_a_two_country_situation_lands_in_the_smaller_country(self):
        self.assertEqual(self.g.location_code("International armed conflict between the Russian Federation and Ukraine", ["643", "804"]), "804")
        self.assertEqual(self.g.location_code("Armed conflict in Syria", ["760"]), "760")
        self.assertEqual(self.g.location_code("x", []), None)

    def test_country_names_in_text(self):
        self.assertEqual(set(self.g.codes_in_text("Israel and the United States vs Iran")), {"376", "840", "364"})


class StrictLabels(unittest.TestCase):
    """A milestone is shown only when its own sentence says it, whatever the keyword rules or models proposed."""
    def got(self, kind, quote, iso, precision="day", **extra):
        e = dict({"date": iso, "precision": precision, "kind": kind, "basis": "text", "quote": quote,
                  "label": tl.label_for(kind)}, **extra)
        return tl.check_milestone(e, TODAY)["kind"]

    def test_the_end_of_a_period_is_not_the_end_of_a_war(self):
        for quote in ("From 1 July 2024 to 30 June 2025, at least 2,245 civilians were killed in the fighting.",
                      "The mission's mandate was extended until 30 June 2025 amid the conflict.",
                      "The conflict was assessed for the reporting period that ended on 30 June 2025."):
            self.assertNotEqual(self.got("end", quote, "2025-06-30"), "end", quote)

    def test_an_end_needs_explicit_words(self):
        self.assertEqual(self.got("end", "Hostilities between the two groups ended on 30 June 2025.", "2025-06-30"), "end")

    def test_a_ceasefire_is_not_the_end(self):
        self.assertEqual(self.got("end", "The parties agreed a ceasefire on 30 June 2025.", "2025-06-30"), "ceasefire")

    def test_renewed_fighting_is_not_the_first_fighting(self):
        for quote in ("Heavy fighting erupted again in early December 2025 before a further ceasefire.",
                      "Hostilities resumed in December 2025."):
            self.assertEqual(self.got("first_hostilities", quote, "2025-12-01", "month"), "escalation", quote)

    def test_a_real_start_is_still_a_start(self):
        self.assertEqual(self.got("first_hostilities", "The armed conflict began in December 2025.", "2025-12-01", "month"),
                         "first_hostilities")

    def test_captured_soldiers_are_not_an_occupation(self):
        self.assertEqual(self.got("occupation_start", "Thailand has held the eighteen captured soldiers since December 2025.",
                                  "2025-12-01", "month"), "other")

    def test_political_crisis_and_calming_are_not_escalation(self):
        for quote in ("The leak on 18 June 2025 intensified political unrest in the capital.",
                      "An agreement on 18 June 2025 opened a period of de-escalation of hostilities."):
            self.assertEqual(self.got("escalation", quote, "2025-06-18"), "other", quote)
        self.assertEqual(self.got("escalation", "Further strikes followed on 18 June 2025, prompting calls for de-escalation.",
                                  "2025-06-18"), "escalation")

    def test_stored_history_titles_are_corrected(self):
        cut = lambda text, n: text[:n]
        e = {"date": "2025-06-30", "title": "Ceasefire or end: Mission mandate extended until 30 June 2025",
             "description": "Mission mandate extended until 30 June 2025"}
        self.assertTrue(tl.retitle(e, TODAY, cut))
        self.assertEqual(e["title"], "Mission mandate extended until 30 June 2025")
        self.assertFalse(tl.retitle(e, TODAY, cut))


if __name__ == "__main__":
    unittest.main()
