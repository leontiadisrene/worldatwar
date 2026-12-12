"""Cases found by reading the first real preview (2026-12-05): a situation that holds two unrelated conflicts
(Cambodia-Thailand and the southern Thailand insurgency), an Iraq page that mixes Iran-war incidents with separate
conflicts, armed groups that appear in several countries, tiers that must not be decided by legal status alone, and
dropped connections. Synthetic data only. Run: python -m unittest tests.test_warwatch_cases -v"""
import copy
import json
import os
import sys
import unittest
from datetime import date, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
import warwatch as w  # noqa: E402
import warwatch_import as imp  # noqa: E402
import warwatch_timeline as w_tl  # noqa: E402
import warwatch_site as S  # noqa: E402
import test_warwatch_import as TI  # noqa: E402

TODAY = date(2026, 12, 5)


def lineage(sit, timeline=None, page=True):
    lin = w.make_lineage(sit["id"], w.group_lineages(w.find_situations(S.payload(sit)))[sit["id"]], {sit["id"]})
    lin = json.loads(json.dumps(lin))
    if page:
        lin["versions"][sit["id"]]["page"] = {"updated": "2026-02-12"}
    lin["timeline"] = timeline or []
    return lin


def tl(d, kind, precision="day"):
    return {"date": d, "precision": precision, "kind": kind, "basis": "text", "label": kind, "quote": "q"}


def world(*lins):
    return {"meta": {"retrieved": "2026-12-05"}, "lineages": {l["key"]: l for l in lins}}


def thai(with_end=True):
    sit = S.sit("3071", "Armed Conflicts in Cambodia and Thailand", "armed-conflicts-in-cambodia-and-thailand", ["116", "764"],
                [S.conf("c-iac", "Cambodia vs Thailand", ["iac"], ["Cambodia", "Thailand"]),
                 S.conf("c-brn", "Thailand vs BRN", ["niac"], ["Thailand"], ["Barisan Revolusi Nasional"])], violations=True)
    t = [tl("2025-07-24", "escalation"), tl("2025-12-01", "escalation", "month")] + ([tl("2025-12-27", "end")] if with_end else [])
    return lineage(sit, t)


OURS_TC = {"id": "thaicambodia", "name": "Thai–Cambodia border", "who": "Thailand vs Cambodia", "tier": "watch",
           "what": "Long-running border dispute that turned into open war twice in 2025", "current": "", "how": ""}


def iran_world():
    iran = lineage(S.sit("3467", "International armed conflicts involving Iran", "international-armed-conflicts-involving-iran", ["364"], [
        S.conf("i1", "Iran vs United States", ["iac"], ["Iran", "United States of America"]),
        S.conf("i2", "Iran vs Israel", ["iac"], ["Iran", "Israel"]),
        S.conf("i3", "Iran vs Iraq", ["iac"], ["Iran", "Iraq"])], violations=True))
    iraq = lineage(S.sit("590", "Armed conflicts in Iraq", "armed-conflicts-in-iraq", ["368"], [
        S.conf("q1", "Iraq vs Iran", ["iac"], ["Iraq", "Iran"]),
        S.conf("q2", "Iraq vs Israel", ["iac"], ["Iraq", "Israel"], ended=True, end_label="Ended April 2026"),
        S.conf("q3", "Iraq vs Türkiye", ["iac", "military-occupation"], ["Iraq", "Turkiye"]),
        S.conf("q4", "Iraq vs Islamic State", ["niac"], ["Iraq"], ["Islamic State"])], violations=True))
    syria = lineage(S.sit("1834", "Armed conflicts in Syria", "armed-conflicts-in-syria", ["760"], [
        S.conf("s1", "Syria vs Islamic State", ["niac"], ["Syrian Arab Republic"], ["Islamic State"])], violations=True))
    return world(iran, iraq, syria)


class SplitAndTier(unittest.TestCase):
    def test_a_situation_with_two_unrelated_conflicts_is_split_by_parties(self):
        rel, other = w.split_rows([thai()], w.own_text(OURS_TC))
        self.assertEqual([c["title"] for _, c in rel], ["Cambodia vs Thailand"])
        self.assertEqual([c["title"] for _, c in other], ["Thailand vs BRN"])

    def test_without_matching_parties_nothing_is_filtered_away(self):
        rel, other = w.split_rows([thai()], "completely unrelated text")
        self.assertEqual((len(rel), other), (2, []))

    def test_the_southern_insurgency_no_longer_makes_the_border_war_an_active_war(self):
        tier_all, _ = w.derive_tier([thai()], TODAY)
        self.assertEqual(tier_all, "war")                                       # the old, wrong answer: the BRN conflict is ongoing
        tier, reasons = w.derive_tier([thai()], TODAY, parties_text=w.own_text(OURS_TC))
        self.assertEqual(tier, "flash")
        self.assertIn("ended per War WATCH's text (27 December 2025)", " ".join(reasons))

    def test_the_text_end_needs_an_end_after_the_last_hostility(self):
        self.assertEqual(w.text_end_date(thai()), "2025-12-27")
        self.assertIsNone(w.text_end_date(thai(with_end=False)))
        lin = thai()
        lin["timeline"].append(tl("2026-02-01", "escalation"))                  # fighting after the ceasefire: not ended
        self.assertIsNone(w.text_end_date(lin))
        tier, _ = w.derive_tier([thai(with_end=False)], TODAY, parties_text=w.own_text(OURS_TC))
        self.assertEqual(tier, "war")                                           # the data flag stands when the text says nothing

    def test_the_reference_box_shows_the_border_war_as_ended_and_the_insurgency_as_separate(self):
        ref = w.build_reference(OURS_TC, world(thai()), {"lineages": ["3071"]}, TODAY)
        self.assertEqual(ref["status"], "ended")
        self.assertEqual(ref["types"], ["International armed conflict"])
        first, second = ref["conflicts"]
        self.assertEqual((first["status"], first.get("hedged"), first.get("separate")), ("ended", True, None))
        self.assertTrue(second["separate"])
        self.assertEqual(second["status"], "ongoing")
        rel = ref["related"]
        self.assertEqual([(r["conflict"], r["same_page"]) for r in rel], [("Thailand vs BRN", True)])

    def test_reference_only_entries_use_all_conflicts_of_their_situation(self):
        c = dict(OURS_TC, live=False)
        ref = w.build_reference(c, world(thai()), {"lineages": ["3071"]}, TODAY)
        self.assertFalse([x for x in ref["conflicts"] if x.get("separate")])


class SettleTier(unittest.TestCase):
    def test_a_lower_war_watch_tier_needs_calm_reporting(self):
        self.assertEqual(w.settle_tier("war", "flash", []), ("flash", None))
        tier, note = w.settle_tier("flash", "watch", ["Resurgence of violence in Jammu"])
        self.assertEqual(tier, "flash")
        self.assertIn("kept", note)
        self.assertIn("Resurgence of violence", note)

    def test_legal_status_alone_never_makes_an_active_war(self):
        tier, note = w.settle_tier("watch", "war", [])
        self.assertEqual(tier, "flash")
        self.assertIn("raised to flashpoint only", note)
        self.assertEqual(w.settle_tier("watch", "war", ["Heavy shelling killed 12"]), ("war", None))
        self.assertEqual(w.settle_tier("flash", "war", [])[0], "flash")                          # already a flashpoint: stays one

    def test_no_change_cases(self):
        self.assertEqual(w.settle_tier("war", "war", []), ("war", None))
        self.assertEqual(w.settle_tier("war", None, []), ("war", None))
        self.assertEqual(w.settle_tier("odd", "war", []), ("odd", None))

    def test_recent_violence_reads_titles_of_the_last_thirty_days_only(self):
        d = lambda n: (TODAY - timedelta(days=n)).isoformat()
        h = [{"conflict": "Kashmir", "date": d(3), "title": "Militant killed in Kashmir", "source": "auto"},
             {"conflict": "Kashmir", "date": d(4), "title": "Resurgence of violence in Jammu", "description": "At least 33 people have been killed", "source": "auto"},
             {"conflict": "Kashmir", "date": d(5), "title": "Body found in Neelum River", "source": "auto"},
             {"conflict": "Kashmir", "date": d(60), "title": "Missile strike", "source": "auto"},
             {"conflict": "Kashmir", "date": d(2), "title": "Attack reported by War WATCH", "source": "warwatch"},
             {"conflict": "Iran", "date": d(1), "title": "Missile attack", "source": "auto"},
             {"conflict": "Thai–Cambodia border", "date": d(14), "title": "Accusations of drone-related ceasefire breach", "source": "auto"}]
        self.assertEqual(w.recent_violence(h, "Kashmir", TODAY), ["Militant killed in Kashmir", "Resurgence of violence in Jammu"])
        self.assertEqual(w.recent_violence(h, "Thai–Cambodia border", TODAY), [])
        one = [e for e in h if e["title"] == "Militant killed in Kashmir"]
        self.assertEqual(w.recent_violence(one, "Kashmir", TODAY), [])                  # a single report does not freeze a dot
        stones = [{"conflict": "Venezuela", "date": d(1), "title": "Convoy Attack", "description": "Machado's convoy was attacked", "source": "auto"},
                  {"conflict": "Venezuela", "date": d(2), "title": "Protesters clash with police", "source": "auto"}]
        self.assertEqual(w.recent_violence(stones, "Venezuela", TODAY), [])             # unrest is not armed conflict
        self.assertEqual(w.recent_violence(None, "Kashmir", TODAY), [])


class TruceCues(unittest.TestCase):
    def kind(self, sent, date_text):
        i = sent.index(date_text)
        return w_tl.classify_mention(sent, sent[max(0, i - 45):i])[0]

    def test_a_signed_ceasefire_is_an_end_but_a_collapsed_or_proposed_one_is_not(self):
        self.assertEqual(self.kind("On 27 December 2025, a ceasefire agreement was signed between Thailand and Cambodia.", "27 December 2025"), "end")
        self.assertEqual(self.kind("Thailand and Cambodia signed a ceasefire agreement on 27 December 2025.", "27 December 2025"), "end")
        self.assertEqual(self.kind("In August 2025, a Malaysia-brokered ceasefire brought temporary calm.", "August 2025"), "end")
        self.assertEqual(self.kind("On 12 March 2025, talks on a ceasefire collapsed after renewed fighting.", "12 March 2025"), "escalation")
        self.assertIsNone(self.kind("On 3 May 2025, the ceasefire was violated by artillery fire.", "3 May 2025"))
        self.assertIsNone(self.kind("On 9 June 2025, the minister proposed a ceasefire agreement.", "9 June 2025"))

    def test_the_cambodia_thailand_page_reads_as_ended_through_its_own_dates(self):
        import warwatch_timeline as t
        secs = [{"heading": "Historical background", "paras": [
            "On 24 July 2025, significant armed force was used between the two States.",
            "In early December 2025, hostilities escalated again along the border.",
            "On 27 December 2025, Thailand and Cambodia signed a new ceasefire agreement.",
            "On 31 December 2025, Thailand repatriated the eighteen remaining Cambodian soldiers."]}]
        entries = t.build_timeline([secs], [], TODAY, judge=None, log=lambda *_: None)
        kinds = {(e["date"], e["kind"]) for e in entries}
        self.assertIn(("2025-12-27", "end"), kinds)
        lin = thai(with_end=False)
        lin["timeline"] = entries
        self.assertEqual(w.text_end_date(lin), "2025-12-27")


class Related(unittest.TestCase):
    def test_iraq_incidents_that_involve_the_iran_war_are_listed_next_to_it_not_merged(self):
        ww = iran_world()
        lins = [ww["lineages"]["3467"]]
        rel, other = w.split_rows(lins, None)
        got = {r["conflict"]: r for r in w.related_conflicts(lins, rel, other, ww, TODAY, parties_text="Israel and the US vs Iran")}
        self.assertIn("Iraq vs Iran", got)                                       # both are parties of the Iran war, Iran is a main party
        self.assertIn("Iraq vs Israel", got)                                     # ended April 2026: still recent
        self.assertNotIn("Iraq vs Türkiye", got)                                 # Türkiye is not a party of the Iran war
        self.assertNotIn("Iraq vs Islamic State", got)                           # a different conflict in the same country
        self.assertTrue(all(not r["same_page"] for r in got.values()))

    def test_the_same_armed_group_in_another_country_is_a_relation(self):
        ww = iran_world()
        lins = [ww["lineages"]["590"]]
        rel, other = w.split_rows(lins, None)
        got = [r for r in w.related_conflicts(lins, rel, other, ww, TODAY)]
        self.assertIn(("Syria vs Islamic State", "same armed group: islamic state"), [(r["conflict"], r["why"]) for r in got])

    def test_old_ended_conflicts_are_not_related(self):
        ww = iran_world()
        for c in ww["lineages"]["590"]["versions"]["590"]["conflicts"]:
            c["ended"], c["end_label"] = True, "Ended March 2023"
        lins = [ww["lineages"]["3467"]]
        rel, other = w.split_rows(lins, None)
        self.assertEqual(w.related_conflicts(lins, rel, other, ww, TODAY), [])

    def test_iraq_can_be_kept_out_of_the_iran_mapping_by_lineage_id(self):
        ww = iran_world()
        rule = {"match": [["iran"]]}
        self.assertIn("590", w.wanted_lineages(ww["lineages"], {"iran": rule})["iran"])          # the fuzzy rule catches 'Iraq vs Iran'
        rule["exclude_lineages"] = ["590"]
        self.assertNotIn("590", w.wanted_lineages(ww["lineages"], {"iran": rule})["iran"])
        self.assertEqual([l["key"] for l in w.matching_lineages(rule, ww)], ["3467"])
        self.assertEqual([l["key"] for l in w.matching_lineages({"lineages": ["3467", "590"], "exclude_lineages": ["590"]}, ww)], ["3467"])

    def test_the_shipped_config_keeps_iraq_out_of_the_iran_conflict(self):
        cfg = TI.base_cfg()["conflicts"]
        self.assertIn("590", cfg["iran"]["exclude_lineages"])


class PlanRules(unittest.TestCase):
    def test_existing_conflicts_follow_scoped_authority(self):
        d = lambda n: (date(2026, 11, 27) - timedelta(days=n)).isoformat()
        hist = [{"conflict": "Kashmir", "date": d(2), "title": "Militant killed in Kashmir", "source": "auto"},
                {"conflict": "Kashmir", "date": d(3), "title": "Forces kill commander", "source": "auto"}]
        p = imp.make_plan(TI.WW, TI.ours(), TI.base_cfg(), TI.NO_OVERRIDES, TI.GEO, TI.judge_always("none"), S.TODAY, {}, TI.QUIET, history=hist)
        t = {x["id"]: x for x in p["targets"]}
        self.assertEqual((t["kashmir"]["tier"], t["kashmir"]["retier"]), ("flash", False))     # our newest reports describe violence
        self.assertIn("kept", t["kashmir"]["note"])
        self.assertEqual((t["venezuela"]["tier"], t["venezuela"]["retier"]), ("flash", True))  # calm reporting: War WATCH's end applies
        report = imp.render_report(p, None, S.TODAY)
        self.assertIn("Looked at, not changed", report)
        self.assertIn("Kashmir", report)

    def test_a_tier_override_is_obeyed(self):
        ov = dict(TI.NO_OVERRIDES, tier={"700": "war"})
        p = imp.make_plan(TI.WW, TI.ours(), TI.base_cfg(), ov, TI.GEO, TI.judge_always("none"), S.TODAY, {}, TI.QUIET)
        t = {x["id"]: x for x in p["targets"]}
        self.assertEqual(t["ww_syria"]["tier"], "war")
        ov = dict(TI.NO_OVERRIDES, tier={"venezuela": "war"})
        p = imp.make_plan(TI.WW, TI.ours(), TI.base_cfg(), ov, TI.GEO, TI.judge_always("none"), S.TODAY, {}, TI.QUIET)
        self.assertFalse({x["id"]: x for x in p["targets"]}["venezuela"]["retier"])

    def test_the_override_file_ignores_unknown_tiers(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "o.json")
            json.dump({"new": ["1"], "tier": {"1": "war", "2": "nonsense"}}, open(path, "w"))
            self.assertEqual(imp.load_overrides(path)["tier"], {"1": "war"})

    def test_a_situation_whose_page_could_not_be_read_is_not_added_from_half_data(self):
        ww = copy.deepcopy(TI.WW)
        ww["lineages"]["700"]["versions"]["700"]["page"] = None                  # Syria: the fetch failed
        p = imp.make_plan(ww, TI.ours(), TI.base_cfg(), TI.NO_OVERRIDES, TI.GEO, TI.judge_always("none"), S.TODAY, {}, TI.QUIET)
        d = TI.by_key(p)["700"]
        self.assertEqual(d["action"], "skip")
        self.assertTrue(d["incomplete"])
        self.assertIn("run the preview again", d["why"])
        self.assertNotIn("700", {k for t in p["targets"] if t["new"] for k in t["lineages"]})

    def test_a_mapped_conflict_keeps_its_dot_when_its_page_could_not_be_read(self):
        ww = copy.deepcopy(TI.WW)
        ww["lineages"]["730"]["versions"]["730"]["page"] = None                  # India-Pakistan (Kashmir): the fetch failed
        p = imp.make_plan(ww, TI.ours(), TI.base_cfg(), TI.NO_OVERRIDES, TI.GEO, TI.judge_always("none"), S.TODAY, {}, TI.QUIET)
        t = {x["id"]: x for x in p["targets"]}["kashmir"]
        self.assertEqual((t["tier"], t["retier"]), (t["old_tier"], False))
        self.assertIn("could not be read", t["note"])

    def test_the_report_lists_related_conflicts(self):
        after = [{"name": "Iran", "reference": {"related": [{"conflict": "Iraq vs Iran", "status": "ongoing", "end": "", "situation": "Armed conflicts in Iraq",
                                                              "why": "involves Iran and Iraq, parties of this conflict"}]}}]
        p = imp.make_plan(TI.WW, TI.ours(), TI.base_cfg(), TI.NO_OVERRIDES, TI.GEO, None, S.TODAY, {}, TI.QUIET)
        text = imp.render_report(p, after, S.TODAY)
        self.assertIn("## 7. Related conflicts", text)
        self.assertIn("**Iran** ↔ Iraq vs Iran (ongoing)", text)


class Retry(unittest.TestCase):
    def fetcher(self, results):
        class Sess:
            headers = {}
            def __init__(self):
                self.calls = 0
            def get(self, url, timeout=None, headers=None):
                r = results[min(self.calls, len(results) - 1)]
                self.calls += 1
                if isinstance(r, Exception):
                    raise r
                return r
        import requests
        sess = Sess()
        ck = S.Clock()
        return w.Fetcher(session=sess, sleep=ck.sleep, clock=ck.now, log=lambda *_: None, delay=10.0), sess, ck, requests

    def test_a_dropped_connection_is_retried_and_then_works(self):
        import requests
        f, sess, ck, _ = self.fetcher([requests.ConnectionError("Remote end closed connection without response"), S.Resp(200, "<html>ok</html>")])
        self.assertEqual(f.get("https://warwatch.ch/situations/x/"), "<html>ok</html>")
        self.assertEqual(sess.calls, 2)
        self.assertTrue(any(s >= 8 for s in ck.sleeps))                          # it waited before the second try

    def test_three_failures_still_end_as_a_clean_network_error(self):
        import requests
        f, sess, _, _ = self.fetcher([requests.ConnectionError("down")])
        with self.assertRaises(w.FetchError) as cm:
            f.get("https://warwatch.ch/situations/x/")
        self.assertEqual((cm.exception.kind, sess.calls), ("network", 3))

    def test_a_blocked_site_is_not_retried(self):
        f, sess, _, _ = self.fetcher([S.Resp(403, "Access to this site has been limited by the site owner")])
        with self.assertRaises(w.FetchError) as cm:
            f.get("https://warwatch.ch/situations/x/")
        self.assertEqual((cm.exception.kind, sess.calls), ("blocked", 1))

    def test_unusable_timeline_range_falls_back_to_the_last_four_years(self):
        import requests
        rts = S.routes()
        rts[S.B + "/wp-json/warwatch/v1/timeline-range"] = requests.ConnectionError("Remote end closed connection without response")
        f, sess, _ = S.fetcher(w, rts)
        logs = []
        w.discover(f, log=logs.append)
        years = [u for u in sess.calls if "/map-data/" in u]
        self.assertEqual(len(years), 4)
        self.assertTrue(any("last four years" in l for l in logs))


if __name__ == "__main__":
    unittest.main()
