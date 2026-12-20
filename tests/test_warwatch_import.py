"""The one-time War WATCH import: candidate search, the duplicate decision, tiers, new-conflict drafts, the
preview / apply / one-time lock, and a second run that must not create duplicates. Fake site, fake models.
Run: python -m unittest tests.test_warwatch_import -v"""
import copy
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
# The tests run against a frozen copy of the data from BEFORE the one-time import (tests/fixtures), never against the live
# data/ and config/ folders: those change every day and, after the import ran, no longer look like a pre-import repository.
FIX = os.path.join(HERE, "fixtures")
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import warwatch as w  # noqa: E402
import warwatch_geo  # noqa: E402
import warwatch_import as imp  # noqa: E402
import warwatch_site as S  # noqa: E402
from warwatch_site import TODAY  # noqa: E402

REAL_FETCHER = w.Fetcher
GEO = warwatch_geo.load(os.path.join(ROOT, "countries-110m.json"))
QUIET = lambda *_: None


def ours():
    """The fifteen conflicts as they are in the repository today (only the fields the matching reads matter)."""
    return json.load(open(os.path.join(FIX, "data", "conflicts.json"), encoding="utf-8"))


def base_cfg():
    return json.load(open(os.path.join(FIX, "config", "warwatch_map.json"), encoding="utf-8"))


def crawl():
    """Read the fake site once (all situations), exactly as the preview does."""
    f, _, _ = S.fetcher(w)
    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "ww.json")
        assert w.run_fetch(fetcher=f, out_path=out, map_path=os.path.join(FIX, "config", "warwatch_map.json"), today=TODAY,
                           scope="all", log=QUIET) == 0
        return json.load(open(out))


WW = S.reviewed_fixture(crawl())
NO_OVERRIDES = {"ignore": set(), "new": set(), "link": {}}


def judge_always(answer, how="models"):
    def j(items):
        return [(answer if answer != "first" else it["candidates"][0]["id"], how) for it in items]
    return j


def plan(judge=None, conflicts=None, cfg=None, overrides=None, opts=None, ww=None):
    return imp.make_plan(ww or WW, conflicts or ours(), cfg or base_cfg(), overrides or NO_OVERRIDES, GEO, judge, TODAY, opts or {}, QUIET)


def by_key(p):
    return {d["key"]: d for d in p["decisions"]}


class Decide(unittest.TestCase):
    A = {"id": "a", "name": "A", "virtual": False, "point": True, "hits": ["X", "Y"], "strong": True, "very": True}
    B = {"id": "b", "name": "B", "virtual": False, "point": False, "hits": ["X"], "strong": False, "very": False}

    def test_no_candidate_means_new(self):
        self.assertEqual(imp.decide([], None, "none")[0], "new")

    def test_models_need_independent_support(self):
        self.assertEqual(imp.decide([self.A, self.B], "b", "models")[:2], ("review", None))
        self.assertEqual(imp.decide([self.A, self.B], "a", "models")[:2], ("link", "a"))

    def test_models_agree_none_is_new_unless_both_sides_and_country_match(self):
        self.assertEqual(imp.decide([self.B], "none", "models")[0], "new")
        self.assertEqual(imp.decide([self.A], "none", "models")[0], "review")

    def test_models_disagree_goes_to_review_never_guessed(self):
        self.assertEqual(imp.decide([self.A], None, "disagree")[0], "review")

    def test_one_answer_requires_review(self):
        self.assertEqual(imp.decide([self.A], "a", "single")[0], "review")
        self.assertEqual(imp.decide([self.B], "b", "single")[0], "review")
        self.assertEqual(imp.decide([self.B], "none", "single")[0], "review")
        self.assertEqual(imp.decide([self.A], "none", "single")[0], "review")

    def test_missing_models_never_auto_link(self):
        self.assertEqual(imp.decide([self.A, self.B], None, "none")[:2], ("review", None))
        self.assertEqual(imp.decide([self.B], None, "none")[0], "review")
        self.assertEqual(imp.decide([self.A, dict(self.A, id="c")], None, "none")[0], "review")

    def test_an_answer_that_is_not_a_candidate_is_ignored(self):
        self.assertEqual(imp.decide([self.A], "zzz", "models")[:2], imp.decide([self.A], None, "none")[:2])


class Names(unittest.TestCase):
    def test_short_names(self):
        self.assertEqual(imp.short_name("International armed conflict between the Russian Federation and Ukraine"), "Russian Federation–Ukraine")
        self.assertEqual(imp.short_name("Non-international armed conflict in Syria"), "Syria")
        self.assertEqual(imp.short_name("Armed conflicts in Iraq"), "Iraq")
        self.assertEqual(imp.short_name("Something else entirely"), "Something else entirely")

    def test_ids_are_unique_and_safe(self):
        self.assertEqual(imp.slug_id("Cyprus–Turkey", {"ww_cyprus_turkey"}), "ww_cyprus_turkey_2")
        self.assertRegex(imp.slug_id("Ça va! / x", set()), r"^ww_[a-z0-9_]+$")


class Plan(unittest.TestCase):
    def test_mapped_situations_are_links_by_config_and_never_judged(self):
        asked = []

        def j(items):
            asked.append(items)
            return [("none", "models")] * len(items)
        p = plan(j)
        d = by_key(p)
        self.assertEqual((d["986"]["action"], d["986"]["method"], d["986"]["targets"]), ("link", "config", ["ukraine"]))
        asked_titles = {it["ww"]["title"] for items in asked for it in items}
        self.assertNotIn(S.UKR_TITLE, asked_titles)

    def test_unrelated_situations_become_new_conflicts_without_asking_a_model(self):
        p = plan(judge_always("none"))
        names = {t["name"] for t in p["targets"] if t["new"]}
        self.assertEqual(names, {"Iraq", "Syria", "Cyprus–Turkey"})
        self.assertEqual(by_key(p)["710"]["method"], "rules")

    def test_a_duplicate_of_your_conflict_is_merged_not_added(self):
        p = plan(judge_always("first"))
        d = by_key(p)["760"]
        self.assertEqual((d["action"], d["targets"], d["method"]), ("link", ["caucasus"], "models"))
        self.assertNotIn("Armenia–Azerbaijan", {t["name"] for t in p["targets"] if t["new"]})

    def test_models_saying_different_while_geography_and_both_parties_match_goes_to_review(self):
        p = plan(judge_always("none"))
        d = by_key(p)["760"]
        self.assertEqual(d["action"], "review")
        self.assertNotIn("760", {l for t in p["targets"] for l in t["lineages"]})       # nothing is written for it

    def test_without_any_model_matching_parties_require_review(self):
        p = plan(None)
        self.assertEqual(by_key(p)["760"]["action"], "review")
        self.assertEqual(by_key(p)["760"]["method"], "none")

    def test_dot_colours_come_from_war_watch_once(self):
        p = plan(judge_always("none"))
        t = {x["id"]: x for x in p["targets"]}
        self.assertEqual((t["venezuela"]["old_tier"], t["venezuela"]["tier"], t["venezuela"]["retier"]), ("war", "flash", True))
        self.assertEqual((t["kashmir"]["old_tier"], t["kashmir"]["tier"], t["kashmir"]["retier"]), ("flash", "watch", True))
        self.assertFalse(t["ukraine"]["retier"])
        self.assertEqual(t["ww_cyprus_turkey"]["tier"], "flash")
        self.assertEqual(t["ww_syria"]["tier"], "flash")                                # reference-only: legal status never makes an "Active war"
        self.assertIn("does not measure", " ".join(t["ww_syria"]["tier_reasons"]))
        self.assertNotIn("taiwan", t)                                                   # no War WATCH situation: untouched

    def test_retier_can_be_switched_off(self):
        p = plan(judge_always("none"), opts={"retier": False})
        self.assertFalse(any(t["retier"] for t in p["targets"]))

    def test_old_conflicts_forthcoming_and_unwanted_colours_are_skipped_with_a_reason(self):
        d = by_key(plan(judge_always("none")))
        self.assertIn("219 months", d["750"]["why"])
        self.assertIn("forthcoming", d["770"]["why"])
        p = plan(judge_always("none"), opts={"tiers": ["watch"]})
        d = by_key(p)
        self.assertEqual(d["710"]["action"], "skip")                                    # a Flashpoint: not requested
        self.assertIn("Flashpoint", d["710"]["why"])
        self.assertEqual(d["700"]["action"], "skip")                                    # ongoing NIAC, capped to a Flashpoint: not requested either
        self.assertIn("Flashpoint", d["700"]["why"])

    def test_an_old_conflict_that_duplicates_yours_is_still_merged_not_just_skipped(self):
        cs = ours()
        for c in cs:
            if c["id"] == "caucasus":
                c["who"] = "Georgia vs Russia"
                c["lat"], c["lon"] = 42.0, 43.5
        p = plan(judge_always("first"), conflicts=cs, cfg={"conflicts": {"caucasus": {"match": []}}})
        d = by_key(p)["750"]
        self.assertEqual((d["action"], d["targets"]), ("link", ["caucasus"]))

    def test_overrides_settle_review_items(self):
        ov = {"ignore": set(), "new": set(), "link": {"760": "caucasus"}}
        p = plan(judge_always("none"), overrides=ov)
        self.assertEqual(by_key(p)["760"]["targets"], ["caucasus"])
        ov = {"ignore": {"700"}, "new": {"760"}, "link": {}}
        p = plan(judge_always("first"), overrides=ov)
        self.assertEqual(by_key(p)["700"]["action"], "skip")
        self.assertIn("Armenia–Azerbaijan", {t["name"] for t in p["targets"] if t["new"]})
        ov = {"ignore": set(), "new": set(), "link": {"760": "does-not-exist"}}
        self.assertEqual(by_key(plan(judge_always("none"), overrides=ov))["760"]["action"], "skip")

    def test_a_later_situation_is_checked_against_conflicts_this_run_is_creating(self):
        latest, older = S.world()
        extra = S.sit("790", "International armed conflict between Israel and Syria", "international-armed-conflict-between-israel-and-syria",
                      ["376", "760"], [S.conf("c-is", "IAC Israel-Syria", ["iac"], ["Israel", "Syrian Arab Republic"])], violations=True)
        ww = copy.deepcopy(WW)
        lin = w.make_lineage("790", w.group_lineages(w.find_situations(S.payload(extra)))["790"], {"790"})
        ww["lineages"]["790"] = json.loads(json.dumps(lin))
        ww["lineages"]["790"]["versions"]["790"]["page"] = {"updated": "2026-11-01"}           # a page that was read
        seen = []

        def j(items):
            seen.extend(c["id"] for it in items for c in it["candidates"])
            return [(next((c["id"] for c in it["candidates"] if c["id"].startswith("new:")), "none"), "models") for it in items]
        p = plan(j, ww=ww)
        self.assertTrue(any(i.startswith("new:") for i in seen), seen)              # the Syria draft was offered as a candidate
        syria = [t for t in p["targets"] if t["new"] and "700" in t["lineages"]][0]
        self.assertNotIn("790", syria["lineages"])
        self.assertEqual(by_key(p)["790"]["action"], "review")
        self.assertEqual(len([t for t in p["targets"] if t["new"]]), 3)

    def test_drafts_are_honest_complete_and_placed(self):
        p = plan(judge_always("none"))
        t = {x["id"]: x for x in p["targets"]}
        d = t["ww_cyprus_turkey"]["draft"]
        for key in ("id", "name", "lat", "lon", "tier", "who", "what", "when", "how", "current", "sources", "live", "origin"):
            self.assertIn(key, d)
        self.assertIs(d["live"], False)
        self.assertIn("no live reporting", d["current"])
        self.assertTrue(d["sources"][0]["url"].startswith("https://warwatch.ch/"))
        self.assertAlmostEqual(d["lat"], 34.9, delta=1.0)
        self.assertEqual(d["origin"]["lineages"], ["710"])
        self.assertIn("approximate", d["origin"]["location"])
        ua = [(c["lat"], c["lon"]) for c in ours()]
        for x in p["targets"]:
            if x["new"]:                                                             # no new dot sits on top of another
                self.assertTrue(all((x["draft"]["lat"] - a) ** 2 + (x["draft"]["lon"] - b) ** 2 >= 3.4 ** 2 for a, b in ua if (a, b) != (None, None)))

    def test_a_failing_model_never_stops_the_plan(self):
        def j(items):
            raise RuntimeError("quota")
        p = plan(j)
        self.assertEqual(by_key(p)["760"]["method"], "none")


class ApplyPlan(unittest.TestCase):
    def setUp(self):
        self.p = plan(judge_always("first"))
        self.history = json.load(open(os.path.join(FIX, "data", "history.json"), encoding="utf-8"))

    def go(self, p=None, conflicts=None):
        return imp.apply_plan(p or self.p, conflicts or ours(), self.history, base_cfg(), WW, TODAY, log=QUIET)

    def test_result_has_new_conflicts_new_tiers_and_boxes_and_no_duplicates(self):
        conflicts, history, cfg, stats = self.go()
        ids = [c["id"] for c in conflicts]
        self.assertEqual(len(ids), len(set(ids)))
        names = [c["name"].lower() for c in conflicts]
        self.assertEqual(len(names), len(set(names)))
        by = {c["id"]: c for c in conflicts}
        self.assertEqual(by["venezuela"]["tier"], "flash")
        self.assertEqual(by["venezuela"]["tier_changed"]["from"], "war")
        self.assertIn("reference", by["ww_syria"])
        self.assertIn("reference", by["caucasus"])                                  # the merged duplicate now carries the War WATCH box
        self.assertEqual(stats["new"], 3)
        self.assertEqual(cfg["conflicts"]["ww_syria"]["lineages"], ["700"])
        self.assertEqual(cfg["conflicts"]["caucasus"]["lineages"], ["760"])
        self.assertIn("986", cfg["conflicts"]["ukraine"]["lineages"])

    def test_the_differs_box_is_recomputed_after_the_import(self):
        conflicts, *_ = self.go()
        ukr = [c for c in conflicts if c["id"] == "ukraine"][0]
        fields = {d["field"] for d in ukr["reference"]["disagreements"]}
        self.assertIn("start", fields)
        self.assertIn("escalation", [d for d in ukr["reference"]["disagreements"] if d["field"] == "start"][0]["text"])

    def test_input_is_not_mutated(self):
        c = ours()
        snap = json.dumps(c, sort_keys=True)
        imp.apply_plan(self.p, c, self.history, base_cfg(), WW, TODAY, log=QUIET)
        self.assertEqual(json.dumps(c, sort_keys=True), snap)

    def test_a_plan_for_other_data_is_refused(self):
        with self.assertRaises(ValueError):
            self.go(conflicts=[c for c in ours() if c["id"] != "gaza"])

    def test_reference_only_events_are_capped(self):
        conflicts, history, cfg, stats = self.go()
        mine = [e for e in history if e.get("source") == "warwatch" and e["conflict"] == "Syria"]
        self.assertLessEqual(len(mine), 6)


class Run(unittest.TestCase):
    """The real entry point in a scratch copy of the repository, talking to the fake site."""
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        for d in ("data", "config"):
            shutil.copytree(os.path.join(FIX, d), os.path.join(self.tmp, d))
        shutil.copy(os.path.join(ROOT, "countries-110m.json"), self.tmp)
        self.cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, self.cwd)
        p = mock.patch.object(w, "Fetcher", lambda *a, **k: S.fetcher(w, cls=REAL_FETCHER)[0])
        p.start()
        self.addCleanup(p.stop)

    def run_mode(self, mode, **kw):
        return imp.run(mode, dict(imp.DEFAULTS, **kw.pop("opts", {})), no_judge=kw.pop("no_judge", True), today=TODAY, log=QUIET, **kw)

    def snapshot(self):
        files = ("data/conflicts.json", "data/history.json", "config/warwatch_map.json", "data/warwatch.json")
        out = {}
        for f in files:
            if os.path.exists(f):
                with open(f, "rb") as fh:
                    out[f] = fh.read()
        return out

    def test_probe_and_preview_write_nothing_to_the_repository(self):
        before = self.snapshot()
        self.assertEqual(self.run_mode("probe"), 0)
        self.assertEqual(self.run_mode("preview"), 0)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(os.path.exists("data/warwatch_import.json"))
        self.assertTrue(os.path.exists(".import-cache/plan.json"))
        self.assertIn("Dot colour changes", open(".import-cache/report.md", encoding="utf-8").read())

    def test_apply_runs_once_and_refuses_a_second_time(self):
        self.assertEqual(self.run_mode("preview"), 0)
        self.assertEqual(self.run_mode("apply"), 0)
        after = self.snapshot()
        marker = json.load(open("data/warwatch_import.json"))
        self.assertTrue(marker["done"])
        self.assertEqual(len(marker["created"]), 3)
        self.assertTrue(os.path.exists("data/warwatch_import_backup/conflicts.json"))
        self.assertEqual(self.run_mode("apply"), imp.EXIT_DONE)
        self.assertEqual(self.snapshot(), after)                                    # the refusal changed nothing

    def test_apply_uses_exactly_the_previewed_plan(self):
        self.run_mode("preview")
        saved = json.load(open(".import-cache/plan.json"))["plan"]["created"]
        logs = []
        imp.run("apply", dict(imp.DEFAULTS), no_judge=True, today=TODAY, log=logs.append)
        self.assertTrue(any(saved in l for l in logs), logs)

    def test_apply_without_a_preview_computes_the_plan_itself(self):
        logs = []
        self.assertEqual(imp.run("apply", dict(imp.DEFAULTS), no_judge=True, today=TODAY, log=logs.append), 0)
        self.assertTrue(any("No valid saved preview" in l for l in logs))

    def test_force_rerun_creates_no_duplicates(self):
        self.run_mode("apply")
        first = json.load(open("data/conflicts.json"))
        self.assertEqual(self.run_mode("apply", force=True), 0)
        second = json.load(open("data/conflicts.json"))
        self.assertEqual([c["id"] for c in first], [c["id"] for c in second])
        cfg = json.load(open("config/warwatch_map.json"))["conflicts"]
        self.assertEqual(cfg["ww_syria"]["lineages"], ["700"])

    def test_too_many_new_conflicts_is_refused(self):
        before = self.snapshot()
        self.assertEqual(self.run_mode("apply", opts={"max_new": 1}), imp.EXIT_TOO_MANY)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(os.path.exists("data/warwatch_import.json"))

    def test_broken_input_files_stop_before_anything_is_written(self):
        open("data/conflicts.json", "w").write("not json")
        self.assertEqual(self.run_mode("preview"), 2)

    def test_site_down_changes_nothing(self):
        before = self.snapshot()
        dead = S.routes(drop=(S.B + "/wp-json/warwatch/v1/all-map-data", S.B + "/wp-json/warwatch/v1/map-data/2023"))
        with mock.patch.object(w, "Fetcher", lambda *a, **k: S.fetcher(w, dead, cls=REAL_FETCHER)[0]):
            self.assertEqual(self.run_mode("apply"), 2)
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(os.path.exists("data/warwatch_import.json"))


if __name__ == "__main__":
    unittest.main()
