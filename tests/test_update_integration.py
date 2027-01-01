"""End-to-end test of scripts/update.py with fake search + fake models (no network, no keys).
Run: python -m unittest discover -s tests -v"""
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
for k in ("TAVILY_API_KEY", "GROQ_API_KEY", "CF_ACCOUNT_ID", "CF_API_TOKEN"):
    os.environ.setdefault(k, "test")
os.environ["CEASEFIRE_FETCH"] = "0"
os.environ["RSS_FEEDS"] = "0"   # tests must never reach the news feeds

import ceasefire_indicator as cfi  # noqa: E402
import update  # noqa: E402


def copy_of(x):
    return json.loads(json.dumps(x))


def iso_days_ago(n):
    return (datetime.now(timezone.utc) - timedelta(days=n)).strftime("%Y-%m-%dT%H:%M:%SZ")


def fake_results(cid):
    p = iso_days_ago(1)
    base = {
        "gaza": [
            ("https://www.reuters.com/world/gaza-a", "Strikes kill aid workers", "Israeli strikes killed three aid workers despite a ceasefire that took effect in October 2025, officials said."),
            ("https://www.bbc.com/news/gaza-b", "Gaza ceasefire strained", "The ceasefire has been in effect since October, but both sides accuse each other of violating the deal."),
            ("https://www.aljazeera.com/gaza-c", "Truce violations", "Hamas said Israel violated the truce again this week."),
        ],
        "ukraine": [
            ("https://www.reuters.com/world/ua-a", "Talks end", "Talks ended with a prisoner swap but there is no ceasefire in place, officials said."),
            ("https://www.theguardian.com/ua-b", "Kyiv struck", "Russia rejected a proposed ceasefire on Friday and launched fresh drone strikes on Kyiv overnight."),
            ("https://www.bbc.com/news/ua-c", "Front line", "Fighting continued along the front on Saturday."),
        ],
        "taiwan": [
            ("https://www.reuters.com/world/tw-a", "PLA drills", "China held drills near Taiwan."),
            ("https://www.bbc.com/news/tw-b", "Strait tensions", "Taipei protested new incursions."),
            ("https://www.theguardian.com/tw-c", "APEC", "Leaders met at APEC."),
        ],
    }[cid]
    return [{"url": u, "title": t, "content": c, "published_date": p} for u, t, c in base]


def fake_model_factory(mode):
    """Behaves like a careful researcher: cites only sentences it can see in the CEASEFIRE SENTENCES list."""
    def model(prompt, force_unclear=False):
        ids_hold, ids_collapse = [], []
        for m in re.finditer(r"^(E\d+) \[[^\]]*\] (.+)$", prompt, re.M):
            pol = cfi.polarity(m.group(2))
            (ids_hold if pol == "holds" else ids_collapse if pol == "collapse" else []).append(m.group(1))
        urls = re.findall(r"\((https://[^)\s]+)\)", prompt)[:3]
        if "CEASEFIRE SENTENCES" not in prompt:
            cf = None
        elif force_unclear:
            cf = {"status": "unclear", "evidence_ids": []}
        elif ids_hold and not ids_collapse:
            cf = {"status": "in_force", "evidence_ids": ids_hold}
        elif ids_collapse and not ids_hold:
            cf = {"status": "not_in_force", "evidence_ids": ids_collapse}
        else:
            cf = {"status": "unclear", "evidence_ids": []}
        out = {"current": "Test paragraph.", "sources": [{"label": "x", "url": u} for u in urls], "events": mode.get("events", []),
               "perspective": {"dominant_frame": "x", "divergence": "low"},
               "escalation": mode.get("esc", {"score": 50, "note": "n"}), "confidence": "medium"}
        if cf:
            out["ceasefire"] = cf
        return out
    return model


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old = os.getcwd()
        os.chdir(self.tmp)
        os.makedirs("data")
        conflicts = [{"id": i, "name": i.title(), "tier": t, "lat": 0, "lon": 0, "who": "", "what": "", "when": "", "how": "",
                      "current": "old", "sources": []} for i, t in (("gaza", "war"), ("ukraine", "war"), ("taiwan", "flash"))]
        with open("data/conflicts.json", "w") as f:
            json.dump(conflicts, f)
        with open("data/history.json", "w") as f:
            json.dump([], f)
        self.mode = {"cf_down": False}
        model = fake_model_factory(self.mode)
        update.tavily = lambda q, depth="basic": fake_results(next(i for i in ("gaza", "ukraine", "taiwan") if i in q.lower()))
        update.cloudflare = lambda m, prompt, max_tokens=1200: model(prompt)
        def groq(m, prompt, max_tokens=900, json_mode=True, retries=2, total_timeout=None):
            if self.mode["cf_down"]:
                raise RuntimeError("Groq 429")
            return model(prompt)
        update.groq = groq
        update.url_valid = lambda url, urls: True
        update.time.sleep = lambda s: None
        self._saved_gemini_chain = update.gemini_chain      # default: no Gemini key -> fallback unavailable
        update.gemini_chain = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("GEMINI_API_KEY not set"))

    def tearDown(self):
        update.gemini_chain = self._saved_gemini_chain
        os.chdir(self.old)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def load(self):
        with open("data/conflicts.json") as f:
            return {c["id"]: c for c in json.load(f)}

    def test_an_event_is_logged_only_when_a_report_says_it(self):
        day = iso_days_ago(1)[:10]
        self.mode["events"] = [
            {"date": day, "date_quote": "yesterday", "title": "Israeli strikes kill three aid workers",
             "description": "Israeli strikes killed three aid workers."},
            {"date": day, "date_quote": "yesterday", "title": "Militants overrun Rafah airport",
             "description": "Militants overran the airport, leaving 900 dead."}]
        saved = update.claim_check._page
        update.claim_check._page = lambda url, u: ""          # no page downloads in tests
        try:
            update.main()
        finally:
            update.claim_check._page = saved
        with open("data/history.json") as f:
            logged = [e for e in json.load(f) if e["conflict_id"] == "gaza"]
        self.assertEqual([e["title"] for e in logged], ["Israeli strikes kill three aid workers"])
        self.assertTrue(logged[0]["support"][0]["url"].startswith("https://"))
        with open("data/held_events.json") as f:
            held = [e for e in json.load(f) if e["conflict_id"] == "gaza"]
        self.assertEqual([e["title"] for e in held], ["Militants overrun Rafah airport"])
        self.assertTrue(held[0]["reason"])

    def test_full_run_then_partial_outage(self):
        update.main()
        c = self.load()
        g = c["gaza"]["indicators"][0]
        self.assertEqual((g["state"], g["carried"]), ("yes", False))
        self.assertEqual(c["gaza"]["verified_by"], "cloudflare+groq")      # provenance label unchanged on the normal path
        self.assertTrue(g["violations"])
        self.assertGreaterEqual(len({e["outlet"] for e in g["evidence"]}), 2)
        for e in g["evidence"]:
            self.assertTrue(e["url"].startswith("https://"))
            self.assertTrue(e["quote"])
        u = c["ukraine"]["indicators"][0]
        self.assertEqual(u["state"], "no")
        self.assertNotIn("indicators", c["taiwan"])          # excluded conflicts get no ceasefire row at all
        with open("data/indicator_log.json") as f:
            log = json.load(f)
        self.assertEqual({x["conflict"] for x in log}, {"gaza", "ukraine"})

        # second run: Groq is down. Previous green/red must be kept (marked carried), never flipped.
        self.mode["cf_down"] = True
        update.main()
        c2 = self.load()
        for cid, state in (("gaza", "yes"), ("ukraine", "no")):
            it = c2[cid]["indicators"][0]
            self.assertEqual((it["state"], it["carried"]), (state, True))
            self.assertIn("Last confirmed", it["note"])

    def test_baseline_keeps_dots_when_models_are_down(self):
        """The situation in the real Actions log: Cloudflare/Groq quota gone, no strict verdict possible."""
        today = datetime.now(timezone.utc).date().isoformat()
        ev = lambda o: [{"outlet": o, "date": today, "url": f"https://{o}/a", "quote": "q"}] * 2
        os.makedirs("config")
        json.dump({"conflicts": {
            "gaza": {"status": "yes", "violations": True, "verified": today, "subject": ["gaza"], "evidence": ev("a.com")},
            "ukraine": {"status": "no", "verified": today, "subject": ["ukrain"], "evidence": ev("b.com")},
        }}, open("config/ceasefire_baseline.json", "w"))
        self.mode["cf_down"] = True            # Groq (model B) down; model A answers alone -> single_model
        update.main()
        c = self.load()
        g, u = c["gaza"]["indicators"][0], c["ukraine"]["indicators"][0]
        self.assertEqual((g["state"], g["basis"], g["violations"]), ("yes", "baseline", True))
        self.assertEqual((u["state"], u["basis"]), ("no", "baseline"))
        self.assertNotIn("indicators", c["taiwan"])
        log = json.load(open("data/indicator_log.json"))
        self.assertTrue(all(x["shown"] in ("yes", "no") and x["basis"] == "baseline" for x in log))
        # a second run changes nothing and never flips
        update.main()
        c2 = self.load()
        self.assertEqual([c2[i]["indicators"][0]["state"] for i in ("gaza", "ukraine")], ["yes", "no"])

    def test_cloudflare_quota_gemini_replaces_A_and_label_is_honest(self):
        """Cloudflare out of free neurons: researcher A becomes Gemini, B stays Groq; the run still verifies with two
        different models and the published label names them."""
        update.cloudflare = lambda m, prompt, max_tokens=1200: (_ for _ in ()).throw(
            RuntimeError("Cloudflare HTTP 429: you have used up your daily free allocation of 10,000 neurons"))
        update.gemini_chain = lambda prompt, max_tokens=900, json_mode=True: fake_model_factory(self.mode)(prompt)
        update.main()
        c = self.load()
        self.assertEqual({c[i]["verified_by"] for i in ("gaza", "ukraine", "taiwan")}, {"gemini+groq"})
        self.assertEqual((c["gaza"]["indicators"][0]["state"], c["ukraine"]["indicators"][0]["state"]), ("yes", "no"))

    def test_cloudflare_and_groq_out_gives_gemini_plus_gptoss_never_gemini_twice(self):
        update.cloudflare = lambda m, prompt, max_tokens=1200: (_ for _ in ()).throw(RuntimeError("Cloudflare HTTP 429: daily free allocation"))
        model = fake_model_factory(self.mode)
        def groq(m, prompt, max_tokens=900, json_mode=True, retries=2, total_timeout=None):
            if "gpt-oss" in m:
                return model(prompt)
            raise RuntimeError("Groq 429")
        update.groq = groq
        update.gemini_chain = lambda prompt, max_tokens=900, json_mode=True: model(prompt)
        update.main()
        c = self.load()
        self.assertEqual({c[i]["verified_by"] for i in ("gaza", "ukraine", "taiwan")}, {"gemini+gpt-oss"})

    def test_everything_down_but_gemini_is_single_model_and_never_green(self):
        update.cloudflare = lambda m, prompt, max_tokens=1200: (_ for _ in ()).throw(RuntimeError("Cloudflare HTTP 429: daily free allocation"))
        update.groq = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("Groq 429"))
        update.gemini_chain = lambda prompt, max_tokens=900, json_mode=True: fake_model_factory(self.mode)(prompt)
        update.main()
        c = self.load()
        self.assertEqual(c["gaza"]["verified_by"], "gemini-only")
        self.assertEqual(c["gaza"]["indicators"][0]["state"], "unknown")      # one model alone can never make a dot


    def test_escalation_checklist_is_turned_into_an_evidence_checked_score(self):
        """The models answer a checklist (no number); the published score is settled against the site's own events."""
        self.mode["esc"] = {"state": "high", "position": "mid", "evidence": {"date": "2026-12-01", "what": "strikes"},
                            "note": "Russian strikes on Kyiv killed 4 on Dec 1"}
        update.main()
        c = self.load()
        for cid in ("gaza", "ukraine", "taiwan"):
            e = c[cid]["escalation"]
            self.assertEqual((e["method"], e["ai"], e["state"]), ("evidence-v1", 70, "high"))
            self.assertLessEqual(e["score"], 50)             # the log has no violent days: a high state cannot stand alone
            self.assertIn("Kyiv", e["note"])
            self.assertTrue(e["basis"])
        self.assertLessEqual(c["taiwan"]["escalation"]["score"], 50)

    def test_a_stale_inflated_score_is_cut_even_when_the_models_skip_that_conflict(self):
        conflicts = json.load(open("data/conflicts.json"))
        for c in conflicts:
            if c["id"] == "taiwan":
                c["escalation"] = {"score": 79, "note": "No clear resolution in sight", "updated": "2026-11-16T00:00:00+00:00"}
        json.dump(conflicts, open("data/conflicts.json", "w"))
        orig = update.tavily
        update.tavily = lambda q, depth="basic": [] if "taiwan" in q.lower() else orig(q, depth)
        update.main()
        e = self.load()["taiwan"]["escalation"]
        self.assertEqual(e["method"], "evidence-v1")
        self.assertLessEqual(e["score"], 50)
        self.assertEqual(e["ai"], 79)                        # the old judgement is kept as the AI part, the evidence limits it
        self.assertIn("no violent events", e["basis"])

    def test_reference_only_conflicts_are_never_researched_and_stay_untouched(self):
        with open("data/conflicts.json") as f:
            conflicts = json.load(f)
        ref = {"id": "ww_syria", "name": "Syria", "tier": "war", "lat": 35, "lon": 38, "who": "States: Syria", "what": "NIAC", "when": "x",
               "how": "x", "current": "Reference entry from War WATCH.", "sources": [], "live": False}
        conflicts.append(copy_of(ref))
        with open("data/conflicts.json", "w") as f:
            json.dump(conflicts, f)
        searched = []
        orig = update.tavily
        update.tavily = lambda q, depth="basic": (searched.append(q), orig(q, depth))[1]
        update.main()
        self.assertFalse([q for q in searched if "syria" in q.lower()], searched)
        self.assertEqual(self.load()["ww_syria"], ref)                        # not a single field touched
        self.assertEqual(len(searched), 3)                                    # only the three live conflicts cost credits

    def _write_war_watch(self, updated="2026-11-04"):
        os.makedirs("config", exist_ok=True)
        with open("config/warwatch_map.json", "w") as f:
            json.dump({"add_events": True, "max_events_per_conflict": 25,
                       "conflicts": {"ukraine": {"lineages": ["10"]}, "gaza": {"match": []}, "taiwan": {"match": []}}}, f)
        conf = {"id": "c1", "title": "Russia - Ukraine", "types": ["International armed conflict"], "state_parties": ["Russian Federation", "Ukraine"],
                "non_state_parties": [], "coalitions": [], "ended": False, "future": False, "start_label": "", "end_label": ""}
        page = {"updated": updated, "updated_tabs": {"classification": updated}, "parser": 2, "fetched": "2026-11-27T01:02:03+00:00",
                "background": "Background text.", "headings": [], "version_links": [], "glance": None}
        url = "https://warwatch.ch/situations/russia-ukraine/"
        lin = {"key": "10", "title": "Russia - Ukraine", "slug": "russia-ukraine", "countries": ["643", "804"], "violations": True,
               "forthcoming": False, "latest": "10", "fingerprint": "x", "glance": None, "timeline": [],
               "versions": {"10": {"id": "10", "title": "Russia - Ukraine", "url": url, "version_date": None, "latest": True,
                                   "conflicts": [conf], "page": page}},
               "events": [{"source_id": "c1", "date": "2022-02-24", "text": "Russian forces launched a full-scale invasion of Ukraine from several directions.", "heading": "h"}]}
        with open("data/warwatch.json", "w") as f:
            json.dump({"meta": {"retrieved": "2026-11-27T01:02:03+00:00", "schema": 2}, "schema": 2, "lineages": {"10": lin}}, f)

    def test_war_watch_layer_end_to_end_and_fail_static(self):
        self._write_war_watch()
        update.main()
        c = self.load()
        ref = c["ukraine"]["reference"]
        self.assertEqual((ref["status"], ref["reviewed"], ref["retrieved"]), ("ongoing", "2026-11-04", "2026-11-27"))
        self.assertNotIn("reference", c["gaza"])                              # explicitly not covered
        self.assertNotIn("reference", c["taiwan"])
        self.assertEqual(c["ukraine"]["indicators"][0]["state"], "no")        # ceasefire indicator untouched by War WATCH
        with open("data/history.json") as f:
            h1 = json.load(f)
        ww = [e for e in h1 if e["source"] == "warwatch"]
        self.assertEqual([(e["date"], e["conflict"]) for e in ww], [("2022-02-24", "Ukraine")])
        update.main()                                                         # second run: same War WATCH data -> same result
        with open("data/history.json") as f:
            h2 = json.load(f)
        self.assertEqual([e for e in h2 if e["source"] == "warwatch"], ww)
        self.assertEqual(self.load()["ukraine"]["reference"], ref)
        with open("data/warwatch.json", "w") as f:                            # corrupt file: previous reference and events stay
            f.write("{broken")
        update.main()
        self.assertEqual(self.load()["ukraine"]["reference"], ref)
        with open("data/history.json") as f:
            self.assertEqual([e for e in json.load(f) if e["source"] == "warwatch"], ww)

if __name__ == "__main__":
    unittest.main()
