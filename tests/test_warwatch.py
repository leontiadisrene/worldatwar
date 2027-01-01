"""War WATCH reference layer (schema 2): page parsing, versions and lineages, discovery, fail-static fetching,
tier derivation, the reference box data, and the daily apply step. Synthetic fixtures only (tests/warwatch_site.py).
No network, no keys. Run: python -m unittest tests.test_warwatch -v"""
import copy
import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
import warwatch as w  # noqa: E402
import warwatch_site as S  # noqa: E402
from warwatch_site import B, TODAY, Resp  # noqa: E402


class Dates(unittest.TestCase):
    def test_formats(self):
        for text, want in [("On 24 February 2022, x", date(2022, 2, 24)), ("March 3, 2022 something", date(2022, 3, 3)),
                           ("2025-12-04", date(2025, 12, 4)), ("4.12.2025", date(2025, 12, 4)), ("on 1st Sept. 2024", date(2024, 9, 1))]:
            self.assertEqual(w.find_date(text)[0], want, text)

    def test_month_only_and_junk_are_ignored(self):
        for text in ("In March 2023 something", "Article 12, 2022", "31 February 2022", "", None, "12 Foo 2022"):
            self.assertIsNone(w.find_date(text), text)



class Matching(unittest.TestCase):
    def sit(self, title, slug=""):
        return {"title": title, "slug": slug, "conflicts": []}

    def test_mali_is_not_somalia_and_sudan_excludes_south_sudan(self):
        self.assertTrue(w.situation_matches({"match": [["mali"]]}, self.sit("Mali")))
        self.assertFalse(w.situation_matches({"match": [["mali"]]}, self.sit("Somalia")))
        rule = {"match": [["sudan"]], "exclude": ["south sudan", "ethiopia"]}
        self.assertTrue(w.situation_matches(rule, self.sit("Sudan")))
        self.assertFalse(w.situation_matches(rule, self.sit("South Sudan")))
        self.assertFalse(w.situation_matches(rule, self.sit("Ethiopia - Sudan")))

    def test_all_words_of_one_alternative_are_required(self):
        rule = {"match": [["israel", "palestin"], ["gaza"]]}
        self.assertTrue(w.situation_matches(rule, self.sit("Israel and Palestine")))
        self.assertTrue(w.situation_matches(rule, self.sit("Gaza")))
        self.assertFalse(w.situation_matches(rule, self.sit("Iran - Israel")))

    def test_accents_and_conflict_titles_count(self):
        s = {"title": "Situation 7", "slug": "", "conflicts": [{"title": "Democratic Republic of the Congo (DRC)"}]}
        self.assertTrue(w.situation_matches({"match": [["democratic", "republic", "congo"]]}, s))

    def test_empty_rule_matches_nothing(self):
        self.assertFalse(w.situation_matches({"match": []}, self.sit("Ukraine")))
        self.assertFalse(w.situation_matches(None, self.sit("Ukraine")))

    def test_shipped_config_is_sane(self):
        cfg = json.load(open(os.path.join(HERE, "..", "config", "warwatch_map.json"), encoding="utf-8"))
        conflicts = json.load(open(os.path.join(HERE, "..", "data", "conflicts.json"), encoding="utf-8"))
        ids = {c["id"] for c in conflicts}
        self.assertTrue(ids <= set(cfg["conflicts"]))             # every conflict has an explicit decision
        covered = {k for k, v in cfg["conflicts"].items() if v["match"]}
        self.assertTrue({"ukraine", "gaza", "iran", "sudan", "mali", "myanmar", "venezuela", "drc", "kashmir", "thaicambodia"} <= covered | {k for k, v in cfg["conflicts"].items() if v.get("lineages")})



class SixtySevenPercentRule(unittest.TestCase):
    EV = {"date": "2022-02-24", "text": "Russian forces launched a full-scale invasion of Ukraine from several directions."}

    def test_same_event_different_wording_matches(self):
        e = {"date": "2022-02-25", "title": "Russia launches full-scale invasion of Ukraine", "description": "Russian forces attack from several directions"}
        coef, ok = w.is_same_event(self.EV, e)
        self.assertTrue(ok, coef)
        self.assertGreaterEqual(coef, 0.67)

    def test_unrelated_event_does_not_match(self):
        e = {"date": "2022-02-24", "title": "Ukraine grain exports resume through Black Sea corridor", "description": "Ships leave Odesa"}
        self.assertFalse(w.is_same_event(self.EV, e)[1])

    def test_date_window(self):
        e = {"date": "2022-03-05", "title": "Russia launches full-scale invasion of Ukraine", "description": "Russian forces attack from several directions"}
        self.assertFalse(w.is_same_event(self.EV, e)[1])

    def test_short_entries_cannot_pass_on_two_words(self):
        e = {"date": "2022-02-24", "title": "Russian invasion", "description": ""}
        coef, ok = w.is_same_event(self.EV, e)
        self.assertEqual(coef, 1.0)
        self.assertFalse(ok)                                           # < 4 shared meaningful words

    def test_bad_dates_never_raise(self):
        self.assertEqual(w.is_same_event(self.EV, {"date": "x", "title": "a"}), (0.0, False))
        self.assertEqual(w.is_same_event({"date": None, "text": "x"}, {"date": "2022-01-01"}), (0.0, False))



# ---------------------------------------------------------------- pages

class PageParsing(unittest.TestCase):
    def parse(self, html=None):
        return w.parse_page(html or S.PAGES["ukr_new"], TODAY)

    def test_every_tab_has_its_own_review_date_and_the_newest_counts(self):
        p = self.parse()
        self.assertEqual(p["updated_tabs"], {"snapshot": "2026-11-01", "classification": "2026-11-04", "civilian_harm": "2026-11-02"})
        self.assertEqual(p["updated"], "2026-11-04")

    def test_version_links_come_from_links_and_the_dropdown_and_stay_on_the_site(self):
        html = S.page("T", "s", "<p>c</p>", versions=[("a", S.UKR_NEW_URL), ("b", S.UKR_OLD_URL), ("off", "https://evil.example/x/")])
        links = self.parse(html)["version_links"]
        self.assertIn(S.UKR_OLD_URL, links)
        self.assertIn(S.UKR_NEW_URL, links)
        self.assertFalse([l for l in links if "evil" in l])

    def test_events_are_day_precise_dated_sentences_only_and_junk_is_dropped(self):
        p = w.parse_page(S.PAGES["ukr_new"].replace("</main>", "<p>On 12 May 2031, a future date.</p></main>"), TODAY, keep_sections=True)
        dates = {e["date"] for e in p["events"]}
        self.assertEqual(dates, {"2022-02-24", "2022-03-01"})            # month-only dates, the footer and the future are out
        self.assertIn("Hostilities between the two States began in 2014", p["background"])
        self.assertTrue(p["glance"].startswith("International armed conflict"))

    def test_from_and_beginning_sentences_are_events_but_as_of_statuses_are_not(self):
        """The live page also opens day-precise sentences with 'From <date>' and 'Beginning <date>'."""
        html = ("<html><body><main><h1>X</h1><h2>Classification</h2>"
                "<p>From 30 September 2022, following the purported incorporation of the two regions, Russia asserted sovereignty.</p>"
                "<p>Beginning 6 August 2024, a Ukrainian counter-offensive in the Kursk region led to a new front line.</p>"
                "<p>As of 1 March 2025, the situation in the occupied areas remained unchanged for civilians living there.</p>"
                "<p>This version was last updated on : 3 December 2025</p></main></body></html>")
        p = w.parse_page(html, TODAY, keep_sections=True)
        self.assertEqual({e["date"] for e in p["events"]}, {"2022-09-30", "2024-08-06"})
        self.assertEqual(p["updated"], "2025-12-03")                      # the 'on :' spacing of the live page is read

    def test_page_without_the_update_marker_yields_no_events(self):
        html = "<html><body><main><h1>X</h1><p>On 24 February 2022, something happened to the whole region.</p></main></body></html>"
        p = w.parse_page(html, TODAY)
        self.assertIsNone(p["updated"])
        self.assertEqual(p["events"], [])

    def test_garbage_html_never_raises(self):
        for junk in ("", "<<<>>>", "<html><p>On 99 Foo 2022", "\x00\x01", "<script>On 1 May 2020</script>"):
            w.parse_page(junk, TODAY)


# ---------------------------------------------------------------- versions and lineages

def lineages_from(latest, older=()):
    """situation objects -> {lineage key: lineage}, the way discover() builds them."""
    sits = w.find_situations(S.payload(*(list(latest) + list(older))))
    latest_ids = set(w.find_situations(S.payload(*latest)))
    return {k: w.make_lineage(k, m, latest_ids) for k, m in w.group_lineages(sits).items()}


class Lineages(unittest.TestCase):
    def lins(self):
        latest, older = S.world()
        return lineages_from(latest, older)

    def test_country_codes_are_three_digit_whatever_the_site_sends(self):
        self.assertEqual(w.norm_country_code(51), "051")
        self.assertEqual(w.norm_country_code("051"), "051")
        self.assertEqual(w.norm_country_code("UKR"), "UKR")

    def test_versions_of_one_situation_become_one_lineage(self):
        lins = self.lins()
        by_title = {l["title"]: l for l in lins.values()}
        ukr = by_title[S.UKR_TITLE]
        self.assertEqual(sorted(ukr["versions"]), ["4336", "986"])
        self.assertEqual(ukr["latest"], "4336")
        self.assertEqual(ukr["versions"]["986"]["version_date"], "2023-07-01")
        self.assertEqual(ukr["versions"]["4336"]["version_date"], "2026-11-03")

    def test_wordpress_dash2_slug_and_dated_slug_are_the_same_situation(self):
        self.assertEqual(w.norm_slug("armed-conflicts-in-iraq-2"), w.norm_slug("armed-conflicts-in-iraq-2023-07-01"))
        self.assertEqual(w.norm_slug("international-armed-conflict-x-2023-07-01"), "international-armed-conflict-x")

    def test_iraq_pair_with_different_slugs_is_one_lineage_by_lineage_id(self):
        iraq = [l for l in self.lins().values() if "Iraq" in l["title"]]
        self.assertEqual(len(iraq), 1)
        self.assertEqual(sorted(iraq[0]["versions"]), ["4397", "590"])

    def test_title_loses_its_version_date(self):
        self.assertEqual(w.strip_vdate("Armed conflicts in Iraq (2023-07-01)"), "Armed conflicts in Iraq")

    def test_fingerprint_changes_when_the_data_changes_not_when_the_text_does(self):
        lin = [l for l in self.lins().values() if "Cyprus" in l["title"]][0]
        fp = w.fingerprint(lin)
        again = copy.deepcopy(lin)
        again["glance"] = "different text"
        self.assertEqual(w.fingerprint(again), fp)
        again["versions"][again["latest"]]["conflicts"][0]["ended"] = True
        self.assertNotEqual(w.fingerprint(again), fp)


# ---------------------------------------------------------------- fetching

class Fetching(unittest.TestCase):
    CFG = {"conflicts": {"ukraine": {"match": [["ukraine"]]}, "sudan": {"match": [["sudan"]], "exclude": ["south sudan"]}, "taiwan": {"match": []}}}

    def go(self, tmp, rts=None, scope="all", probe=False, prev=None, cfg=None, **kw):
        f, sess, ck = S.fetcher(w, rts)
        out, cp = os.path.join(tmp, "warwatch.json"), os.path.join(tmp, "map.json")
        json.dump(cfg or self.CFG, open(cp, "w"))
        if prev is not None:
            json.dump(prev, open(out, "w"))
        rc = w.run_fetch(probe=probe, fetcher=f, out_path=out, map_path=cp, today=TODAY, scope=scope, log=lambda *_: None, **kw)
        return rc, out, sess, ck

    def test_every_situation_and_every_version_is_found_without_pasting_links(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, out, sess, _ = self.go(tmp)
            self.assertEqual(rc, 0)
            d = json.load(open(out))
        self.assertEqual(d["meta"]["schema"], 2)
        self.assertEqual(len(d["lineages"]), 10)
        ukr = d["lineages"]["986"]
        self.assertEqual(sorted(ukr["versions"]), ["4336", "986"])
        self.assertIn(S.UKR_NEW_URL, sess.calls)
        self.assertIn(S.UKR_OLD_URL, sess.calls)                        # the older version page was read too
        self.assertEqual(ukr["versions"]["4336"]["page"]["updated_tabs"]["classification"], "2026-11-04")
        self.assertEqual(ukr["versions"]["986"]["page"]["updated"], "2023-07-01")
        self.assertEqual(d["meta"]["licence"], "CC BY 4.0")

    def test_refresh_archives_missing_quotes_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, out, *_ = self.go(tmp)
            self.assertEqual(rc, 0)
            data = w.load_json(out)
            lin = data["lineages"]["986"]
            lin["timeline"].append({"date": "2012-01-01", "quote": "Prior wording", "kind": "other"})
            for _ in range(2):
                lin["incomplete"] = True  # force an actual re-parse
                rc, out, *_ = self.go(tmp, prev=data)
                self.assertEqual(rc, 0)
                data = w.load_json(out)
                lin = data["lineages"]["986"]
                self.assertEqual([e.get("archived") for e in lin["review"] if e["quote"] == "Prior wording"], [True])
                self.assertFalse(any(e["quote"] == "Prior wording" for e in lin["timeline"]))

    def test_sitemap_lastmod_is_never_used_to_skip_a_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, out, sess, _ = self.go(tmp)
        # the sitemap said 2025-12-15 for the Iraq pages, the pages themselves say November 2026: both were downloaded
        self.assertIn(B + "/situations/armed-conflicts-in-iraq-2/", sess.calls)

    def test_a_version_page_known_only_to_the_sitemap_or_a_dropdown_is_still_collected(self):
        extra = B + "/situations/international-armed-conflict-between-the-russian-federation-and-ukraine-2024-05-01/"
        rts = S.routes(extra_pages={extra: Resp(200, S.page(S.UKR_TITLE + " (2024-05-01)", "s", "<h3>Historical background</h3><p>Old text.</p>",
                                                           snap_date="1 May 2024", class_date="1 May 2024"))})
        rts[B + "/sitemap.xml"] = Resp(200, f"<urlset><url><loc>{extra}</loc></url></urlset>")
        with tempfile.TemporaryDirectory() as tmp:
            rc, out, sess, _ = self.go(tmp, rts)
            d = json.load(open(out))
        self.assertEqual(rc, 0)
        self.assertEqual(len(d["lineages"]["986"]["versions"]), 3)
        self.assertIn(extra, sess.calls)

    def test_crawl_delay_is_respected_between_every_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, out, sess, ck = self.go(tmp)
        self.assertTrue(all(s >= 9.99 for s in ck.sleeps), ck.sleeps)
        self.assertEqual(len(ck.sleeps), len(sess.calls) - 1)

    def test_covered_scope_reads_only_the_mapped_situations(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, out, sess, _ = self.go(tmp, scope="covered")
            d = json.load(open(out))
        self.assertEqual(sorted(d["lineages"]), ["740", "986"])         # ukraine + sudan; South Sudan rule not confused

    def test_probe_writes_nothing_and_only_limit_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, out, sess, _ = self.go(tmp, probe=True, only="ukraine", limit=1)
            self.assertEqual(rc, 0)
            self.assertFalse(os.path.exists(out))
        pages = [c for c in sess.calls if "/situations/" in c]
        self.assertEqual(len(pages), 2)                                  # both versions of Ukraine, nothing else

    def test_unchanged_recent_situations_are_carried_over_not_downloaded_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, out, _, _ = self.go(tmp)
            prev = json.load(open(out))
            now = datetime.now(timezone.utc)
            for l in prev["lineages"].values():
                for v in l["versions"].values():
                    v["page"]["fetched"] = now.isoformat()
            rc, out, sess, _ = self.go(tmp, prev=prev, now=now)
            self.assertEqual(rc, 0)
        self.assertFalse([c for c in sess.calls if "/situations/" in c], sess.calls)

    def test_stale_or_changed_situations_are_downloaded_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, out, _, _ = self.go(tmp)
            prev = json.load(open(out))                                   # fetched "now": reused ...
            for l in prev["lineages"].values():
                for v in l["versions"].values():
                    v["page"]["fetched"] = "2020-01-01T00:00:00+00:00"    # ... unless older than the refresh window
            rc, out, sess, _ = self.go(tmp, prev=prev)
        self.assertTrue([c for c in sess.calls if "/situations/" in c])

    def test_imported_situations_refresh_monthly_the_others_weekly(self):
        rules = {"a": {"refresh_days": 28}, "b": {}}
        self.assertEqual(w.refresh_days_for("1", {"a": ["1"]}, rules), 28)
        self.assertEqual(w.refresh_days_for("2", {"b": ["2"]}, rules), 7)
        self.assertEqual(w.refresh_days_for("3", {}, rules), 7)

    def test_firewall_block_is_fail_static(self):
        prev = {"meta": {"retrieved": "x"}, "lineages": {"keep": 1}}
        for blocked in (Resp(403, "Forbidden"), Resp(429, "slow down"), Resp(200, "<html>Your access to this site has been limited by Wordfence</html>")):
            with tempfile.TemporaryDirectory() as tmp:
                rc, out, _, _ = self.go(tmp, S.routes(**{}) | {B + "/wp-json/warwatch/v1/all-map-data": blocked,
                                                              B + "/wp-json/warwatch/v1/timeline-range": blocked}, prev=prev)
                self.assertEqual(rc, 2)
                self.assertEqual(json.load(open(out)), prev)             # last good data untouched

    def test_html_instead_of_json_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            rts = S.routes()
            rts[B + "/wp-json/warwatch/v1/all-map-data"] = Resp(200, "<html>oops</html>")
            rts[B + "/wp-json/warwatch/v1/map-data/2023"] = Resp(200, "<html>oops</html>")
            rc, out, _, _ = self.go(tmp, rts)
            self.assertEqual(rc, 2)
            self.assertFalse(os.path.exists(out))

    def test_unknown_structure_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            rts = S.routes()
            rts[B + "/wp-json/warwatch/v1/all-map-data"] = Resp(200, data={"changed": "schema"}, ctype="application/json")
            rts[B + "/wp-json/warwatch/v1/map-data/2023"] = Resp(200, data={"changed": "schema"}, ctype="application/json")
            rc, out, _, _ = self.go(tmp, rts)
            self.assertEqual(rc, 2)
            self.assertFalse(os.path.exists(out))

    def test_no_rule_matches_writes_nothing_in_covered_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, out, _, _ = self.go(tmp, scope="covered", cfg={"conflicts": {"x": {"match": [["atlantis"]]}}})
            self.assertEqual(rc, 2)
            self.assertFalse(os.path.exists(out))

    def test_failed_page_keeps_the_previous_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, out, _, _ = self.go(tmp)
            prev = json.load(open(out))
            for v in prev["lineages"]["986"]["versions"].values():
                v["page"]["fetched"] = "2020-01-01T00:00:00+00:00"
            rts = S.routes()
            rts[S.UKR_NEW_URL] = Resp(500, "boom")
            rc, out, _, _ = self.go(tmp, rts, prev=prev)
            d = json.load(open(out))
        self.assertEqual(rc, 0)
        self.assertEqual(d["lineages"]["986"]["versions"]["4336"]["page"]["updated"], "2026-11-04")
        self.assertTrue(d["meta"]["pages_failed"])

    def test_robots_disallow_is_honoured(self):
        f, sess, _ = S.fetcher(w, S.routes(robots="User-agent: *\nDisallow: /situations/\n"))
        f.load_robots()
        with self.assertRaises(w.FetchError) as cm:
            f.get(S.UKR_NEW_URL)
        self.assertEqual(cm.exception.kind, "robots")

    def test_network_error_is_a_fetch_error(self):
        import requests
        f, _, _ = S.fetcher(w, {B + "/x": requests.ConnectionError("down")})
        with self.assertRaises(w.FetchError) as cm:
            f.get(B + "/x")
        self.assertEqual(cm.exception.kind, "network")


# ---------------------------------------------------------------- tiers

def lin_of(types, ended=False, label="", violations=False, title="X"):
    c = S.conf("c", title, types, ["A", "B"], ended=ended, end_label=label)
    return lineages_from([S.sit("1", title, "x", ["004"], [c], violations=violations)])["1"]


class Tiers(unittest.TestCase):
    def tier(self, *a, **k):
        return w.derive_tier([lin_of(*a, **k)], TODAY)[0]

    def test_ongoing_niac_is_a_war(self):
        self.assertEqual(self.tier(["niac"]), "war")

    def test_ongoing_iac_without_occupation_is_a_war(self):
        self.assertEqual(self.tier(["iac"]), "war")

    def test_iac_with_occupation_is_a_war_only_when_hostilities_are_documented(self):
        self.assertEqual(self.tier(["iac", "military-occupation"], violations=True), "war")      # Ukraine
        self.assertEqual(self.tier(["iac", "military-occupation"]), "flash")                    # Cyprus

    def test_recently_ended_is_a_flashpoint_old_is_watchlist(self):
        self.assertEqual(self.tier(["iac"], ended=True, label="Ended January 2026"), "flash")   # 10 months
        self.assertEqual(self.tier(["iac"], ended=True, label="Ended May 2025"), "watch")       # 18 months
        self.assertIsNone(self.tier(["iac"], ended=True, label=""))

    def test_future_or_empty_gives_no_tier(self):
        c = S.conf("c", "F", ["niac"], ["A"], future=True)
        lin = lineages_from([S.sit("1", "F", "f", ["004"], [c])])["1"]
        self.assertIsNone(w.derive_tier([lin], TODAY)[0])

    def test_one_ongoing_situation_makes_the_whole_conflict_a_war(self):
        a, b = lin_of(["iac"], ended=True, label="Ended May 2025"), lin_of(["niac"])
        self.assertEqual(w.derive_tier([a, b], TODAY)[0], "war")


# ---------------------------------------------------------------- the box data and the daily apply

def ww_from_site():
    f, sess, ck = S.fetcher(w)
    with tempfile.TemporaryDirectory() as tmp:
        cp = os.path.join(tmp, "m.json")
        json.dump({"conflicts": {}}, open(cp, "w"))
        out = os.path.join(tmp, "w.json")
        w.run_fetch(fetcher=f, out_path=out, map_path=cp, today=TODAY, scope="all", log=lambda *_: None)
        return json.load(open(out))


WW = S.reviewed_fixture(ww_from_site())


def conflict(**kw):
    c = {"id": "ukraine", "name": "Ukraine", "tier": "war", "who": "Russia vs Ukraine", "what": "Full-scale war", "when": "Started Feb 24, 2022",
         "how": "Missiles and drones", "current": "Strikes continue", "lat": 49, "lon": 32}
    c.update(kw)
    return c


RULE = {"match": [["ukraine"]]}


class Reference(unittest.TestCase):
    def ref(self, **kw):
        return w.build_reference(conflict(**kw), WW, RULE, TODAY)

    def test_box_carries_versions_tabs_timeline_and_the_newest_review_date(self):
        r = self.ref()
        self.assertEqual(r["reviewed"], "2026-11-04")
        self.assertEqual(r["reviewed_tabs"]["civilian_harm"], "2026-11-02")
        self.assertEqual([v["date"] for v in r["versions"]], ["2026-11-03", "2023-07-01"])
        self.assertTrue(r["versions"][0]["latest"])
        self.assertIn("first_hostilities", {e["kind"] for e in r["timeline"]})
        self.assertEqual(r["status"], "ongoing")

    def test_no_match_no_box(self):
        self.assertIsNone(w.build_reference(conflict(), WW, {"match": [["atlantis"]]}, TODAY))
        self.assertIsNone(w.build_reference(conflict(), WW, None, TODAY))

    def test_explicit_lineages_beat_the_fuzzy_match(self):
        r = w.build_reference(conflict(), WW, {"match": [["ukraine"]], "lineages": ["740"]}, TODAY)
        self.assertEqual(r["situations"][0]["title"], "Non-international armed conflict in Sudan")

    def test_start_date_that_is_really_the_escalation_is_called_out(self):
        d = {x["field"]: x["text"] for x in self.ref()["disagreements"]}
        self.assertIn("2014", d["start"])
        self.assertIn("escalation", d["start"])
        self.assertIn("not the start of the fighting", d["start"])

    def test_start_date_that_is_a_reclassification_is_named_as_one(self):
        d = {x["field"]: x["text"] for x in self.ref(when="Became international in 2014")["disagreements"] if x["field"] == "start"}
        self.assertEqual(d, {})                                          # 2014 IS the first-hostilities year: no disagreement
        lin = copy.deepcopy(WW["lineages"]["986"])
        lin["timeline"] = [e for e in lin["timeline"] if e["kind"] != "first_hostilities"] + [
            {"date": "2010-01-01", "precision": "year", "approx": False, "kind": "first_hostilities", "label": "Hostilities begin",
             "quote": "Hostilities began in 2010.", "basis": "text", "verified": "rule", "source_id": "c-ukr"}]
        ww2 = {"meta": WW["meta"], "lineages": {"986": lin}}
        r = w.build_reference(conflict(when="Since 2014"), ww2, RULE, TODAY)
        d = {x["field"]: x["text"] for x in r["disagreements"]}
        self.assertIn("change of legal classification", d["start"])

    def test_ended_vs_active_war_is_shown_not_hidden(self):
        ww2 = copy.deepcopy(WW)
        for v in ww2["lineages"]["986"]["versions"].values():
            for c in v["conflicts"]:
                c["ended"], c["end_label"] = True, "Ended March 2026"
        r = w.build_reference(conflict(), ww2, RULE, TODAY)
        self.assertIn("status", {x["field"] for x in r["disagreements"]})

    def test_dot_colour_changed_by_war_watch_while_news_says_escalated_is_disclosed(self):
        r = self.ref(tier="flash", tier_changed={"from": "war", "to": "flash", "on": "2026-11-27"}, escalation={"score": 75})
        self.assertIn("dot colour", {x["field"] for x in r["disagreements"]})
        r = self.ref(tier="flash", tier_changed={"from": "war", "to": "flash"}, escalation={"score": 20})
        self.assertNotIn("dot colour", {x["field"] for x in r["disagreements"]})

    def test_party_aliases_and_missing_party(self):
        r = self.ref(who="Russia vs Ukraine", name="Ukraine")
        self.assertNotIn("parties", {x["field"] for x in r["disagreements"]})
        r = w.build_reference(conflict(who="Ukraine and its allies"), WW, {"lineages": ["986"]}, TODAY)
        self.assertIn("parties", {x["field"] for x in r["disagreements"]})


def dup_fn(a, b):                       # stand-in for update._is_duplicate_pair
    return a["date"] == b["date"] and "invasion" in (a["title"] + b["title"]).lower()


class Apply(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = {"max_events_per_conflict": 25, "add_events": True, "conflicts": {"ukraine": RULE, "gaza": {"match": []}}}

    def run_apply(self, conflicts=None, history=None, cfg=None, ww=None, **kw):
        conflicts = conflicts if conflicts is not None else [conflict(), {"id": "gaza", "name": "Gaza", "tier": "war"}]
        return w.apply(conflicts, history or [], today=TODAY, ww=ww or WW, cfg=cfg or self.cfg, log=lambda *_: None, **kw), conflicts

    def test_reference_added_only_to_covered_conflicts(self):
        (h, stats), conflicts = self.run_apply()
        self.assertIn("reference", conflicts[0])
        self.assertNotIn("reference", conflicts[1])
        self.assertTrue(stats["loaded"])

    def test_matching_event_is_corroborated_and_the_rest_added(self):
        hist = [{"id": "a", "date": "2022-02-24", "conflict": "Ukraine", "title": "Russia launches full-scale invasion of Ukraine",
                 "description": "Russian forces launched a full-scale invasion from several directions"}]
        (h, stats), _ = self.run_apply(history=hist)
        mine = {e["id"]: e for e in h}
        self.assertEqual(mine["a"]["corroborated_by"][0]["source"], "War WATCH")
        added = [e for e in h if e.get("source") == "warwatch"]
        self.assertTrue(any(e["date"] == "2022-03-01" for e in added))
        self.assertFalse(any(e["date"] == "2022-02-24" for e in added))      # not duplicated

    def test_idempotent_across_runs(self):
        (h1, _), c1 = self.run_apply()
        (h2, _), c2 = self.run_apply(history=h1, conflicts=copy.deepcopy(c1))
        self.assertEqual(sorted(e["id"] for e in h1), sorted(e["id"] for e in h2))

    def test_cap_and_add_events_switch_and_reference_only_cap(self):
        cfg = dict(self.cfg, add_events=False)
        (h, _), _ = self.run_apply(cfg=cfg)
        self.assertFalse([e for e in h if e.get("source") == "warwatch"])
        cfg = dict(self.cfg, max_events_per_conflict=1)
        (h, _), _ = self.run_apply(cfg=cfg)
        self.assertEqual(len([e for e in h if e.get("source") == "warwatch"]), 1)
        cfg = dict(self.cfg, max_events_per_conflict=25, max_events_reference_only=1)
        (h, _), _ = self.run_apply(conflicts=[conflict(live=False)], cfg=cfg)
        self.assertEqual(len([e for e in h if e.get("source") == "warwatch"]), 1)

    def test_future_events_are_ignored(self):
        lin = copy.deepcopy(WW["lineages"]["986"])
        lin["events"].append({"date": "2031-05-12", "text": "A future date that must be ignored completely here", "heading": ""})
        (h, _), _ = self.run_apply(ww={"meta": WW["meta"], "lineages": {"986": lin}})
        self.assertFalse([e for e in h if e["date"] == "2031-05-12"])

    def test_missing_or_invalid_data_leaves_everything_untouched(self):
        hist = [{"id": "x", "date": "2024-01-01", "conflict": "Ukraine", "title": "t", "description": "d"}]
        conflicts = [conflict()]
        snap = json.dumps([hist, conflicts], sort_keys=True)
        h, stats = w.apply(conflicts, hist, today=TODAY, ww_path=os.path.join(self.tmp.name, "nope.json"),
                           cfg_path=os.path.join(self.tmp.name, "nope2.json"), log=lambda *_: None)
        self.assertFalse(stats["loaded"])
        self.assertEqual(json.dumps([h, conflicts], sort_keys=True), snap)

    def test_unexpected_error_returns_the_original_and_changes_nothing(self):
        hist = [{"id": "x", "date": "2024-01-01", "conflict": "Ukraine", "title": "t", "description": "d"}]
        conflicts = [conflict()]
        snap = json.dumps([hist, conflicts], sort_keys=True)
        bad = {"meta": WW["meta"], "lineages": {"986": {"versions": None}}}
        h, stats = w.apply(conflicts, hist, today=TODAY, ww=bad, cfg=self.cfg, log=lambda *_: None)
        self.assertFalse(stats["loaded"])
        self.assertEqual(json.dumps([h, conflicts], sort_keys=True), snap)

    def test_reference_removed_when_war_watch_no_longer_matches(self):
        conflicts = [conflict(reference={"stale": True})]
        w.apply(conflicts, [], today=TODAY, ww=WW, cfg={"conflicts": {"ukraine": {"match": [["atlantis"]]}}}, log=lambda *_: None)
        self.assertNotIn("reference", conflicts[0])

    def test_input_history_is_not_mutated(self):
        hist = [{"id": "a", "date": "2022-02-24", "conflict": "Ukraine", "title": "Russia launches full-scale invasion of Ukraine",
                 "description": "Russian forces launched a full-scale invasion from several directions"}]
        snap = json.dumps(hist, sort_keys=True)
        self.run_apply(history=hist)
        self.assertEqual(json.dumps(hist, sort_keys=True), snap)


# ---------------------------------------------------------------- the daily pipeline

class PipelineWiring(unittest.TestCase):
    def setUp(self):
        self.src = open(os.path.join(HERE, "..", "scripts", "update.py"), encoding="utf-8").read()

    def test_war_watch_entries_are_never_llm_merged_and_update_py_calls_apply(self):
        os.environ.setdefault("TAVILY_API_KEY", "t")
        for k in ("GROQ_API_KEY", "CF_ACCOUNT_ID", "CF_API_TOKEN"):
            os.environ.setdefault(k, "t")
        import update
        today = date.today().isoformat()
        hist = [{"id": "1", "date": today, "conflict": "Ukraine", "source": "warwatch", "title": "a", "description": ""},
                {"id": "2", "date": today, "conflict": "Ukraine", "source": "warwatch", "title": "b", "description": ""}]
        self.assertEqual(update.find_same_day_groups(hist), [])
        self.assertIn("warwatch.apply(conflicts, history", self.src)

    def test_reference_only_conflicts_are_not_researched(self):
        self.assertIn('c.get("live", True) is not False', self.src)
        self.assertIn("for i, c in enumerate(work):", self.src)
