"""News-feed integration (no network: feeds are fake)."""
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
import email.utils

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
for k in ("TAVILY_API_KEY", "GROQ_API_KEY", "CF_ACCOUNT_ID", "CF_API_TOKEN"):
    os.environ.setdefault(k, "t")
import rss_sources as R  # noqa: E402
import update  # noqa: E402

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)


def rfc(days_ago):
    return email.utils.format_datetime(NOW - timedelta(days=days_ago))


def rss(items):
    body = "".join(f"<item><title>{t}</title><link>{l}</link><description>&lt;p&gt;{d}&lt;/p&gt;</description>"
                   f"<pubDate>{p}</pubDate></item>" for t, l, d, p in items)
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>{body}</channel></rss>'.encode()


CFG = {"settings": {"max_age_days": 7, "max_items_per_conflict": 6, "timeout_s": 1, "pause_s": 0},
       "outlets": [{"name": "The Guardian", "domain": "theguardian.com", "tier": 1, "enabled": True,
                    "feeds": ["https://g/world"]},
                   {"name": "WELT", "domain": "welt.de", "tier": 1, "enabled": True, "lang": "de", "feeds": ["https://w/latest"]}]}
KW = {"ukraine": ["ukraine", "kyiv"], "gaza": ["gaza", "hamas"]}
UKR = {"id": "ukraine", "name": "Ukraine"}


def feeds_with(pages, cfg=CFG):
    def fetcher(url, timeout):
        v = pages[url]
        if isinstance(v, Exception):
            raise v
        return v
    return R.Feeds(cfg, fetcher=fetcher, sleep=lambda s: None, now=NOW)


class Parsing(unittest.TestCase):
    def test_rss_and_atom(self):
        got = R.parse_feed(rss([("Strikes hit Kyiv", "https://g/1", "Russia &amp; Ukraine", rfc(1))]))
        self.assertEqual(got[0]["title"], "Strikes hit Kyiv")
        self.assertEqual(got[0]["summary"], "Russia & Ukraine")
        self.assertIsNotNone(got[0]["published"])
        atom = (b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>A</title><link href="https://a/1"/>'
                b'<summary>S</summary><updated>2026-12-14T10:00:00Z</updated></entry></feed>')
        a = R.parse_feed(atom)
        self.assertEqual((a[0]["link"], a[0]["published"].day), ("https://a/1", 14))

    def test_html_block_page_and_entities_are_rejected(self):
        with self.assertRaises(ValueError):
            R.parse_feed(b"<html><body>Access denied</body></html>")
        with self.assertRaises(ValueError):
            R.parse_feed(b'<!DOCTYPE x [<!ENTITY a "b">]><rss></rss>')


class Relevance(unittest.TestCase):
    def test_needs_conflict_and_war_words(self):
        p = {"https://g/world": rss([
            ("Russian missiles strike Kyiv overnight", "https://g/1", "Dozens killed", rfc(1)),
            ("Ukraine football team wins cup", "https://g/2", "A sporting night", rfc(1)),
            ("Gaza ceasefire talks stall", "https://g/3", "Hamas says no", rfc(1)),
            ("Fashion week opens", "https://g/4", "Paris", rfc(1))]),
             "https://w/latest": rss([])}
        got = R.items_for(UKR, feeds_with(p), KW)
        self.assertEqual([g["url"] for g in got], ["https://g/1"])

    def test_old_and_undated_items_are_dropped(self):
        p = {"https://g/world": rss([("Kyiv attack", "https://g/1", "x", rfc(9)), ("Kyiv strike", "https://g/2", "x", "")]),
             "https://w/latest": rss([])}
        self.assertEqual(R.items_for(UKR, feeds_with(p), KW), [])

    def test_german_item_is_marked_and_whole_words_only(self):
        p = {"https://g/world": rss([]),
             "https://w/latest": rss([("Russland greift Kiew an", "https://w/1", "Angriff auf Kyiv, Tote", rfc(0)),
                                      ("Ukrainian Dance Festival", "https://w/2", "Tanz Krieg", rfc(0))])}
        kw = {"ukraine": ["ukraine", "kyiv", "kiew"]}
        got = R.items_for(UKR, feeds_with(p), kw)
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0]["content"].startswith("[German-language source]"))
        self.assertEqual(R.keyword_regex(["niger"]).search("Nigeria floods"), None)

    def test_per_outlet_cap_and_result_shape(self):
        p = {"https://g/world": rss([(f"Kyiv strike {i}", f"https://g/{i}", "x", rfc(1)) for i in range(5)]),
             "https://w/latest": rss([])}
        got = R.items_for(UKR, feeds_with(p), KW)
        self.assertEqual(len(got), R.PER_OUTLET_CAP)
        for k in ("title", "url", "content", "published_date", "tier_override"):
            self.assertIn(k, got[0])
        self.assertIsNotNone(update.parse_pub_date(got[0]["published_date"]))

    def test_failing_or_blocked_feed_never_raises(self):
        p = {"https://g/world": RuntimeError("boom"), "https://w/latest": b"<html>blocked</html>"}
        f = feeds_with(p)
        self.assertEqual(R.items_for(UKR, f, KW), [])
        self.assertTrue(all(v.startswith("ERROR") for v in f.status.values()))

    def test_feeds_are_read_once_for_many_conflicts(self):
        calls = []

        def fetcher(url, timeout):
            calls.append(url)
            return rss([])
        f = R.Feeds(CFG, fetcher=fetcher, sleep=lambda s: None, now=NOW)
        for c in ({"id": "ukraine", "name": "Ukraine"}, {"id": "gaza", "name": "Gaza"}):
            R.items_for(c, f, KW)
        self.assertEqual(sorted(calls), ["https://g/world", "https://w/latest"])

    def test_fallback_keywords_from_name(self):
        self.assertEqual(R.keywords_for({"id": "x", "name": "Sahel (Mali)"}, {}), ["sahel", "mali"])


class NoiseFromTheFirstRealRun(unittest.TestCase):
    """Headlines that the first real feed check let through but are not about fighting."""
    KW = {"iran": ["iran"], "venezuela": ["venezuela", "maduro"], "gaza": ["gaza"]}

    def got(self, title, cid="iran", name="Iran"):
        p = {"https://g/world": rss([(title, "https://g/x", "", rfc(1))]), "https://w/latest": rss([])}
        return R.items_for({"id": cid, "name": name}, feeds_with(p), self.KW)

    def test_money_court_and_trade_headlines_are_dropped(self):
        for t in ("European Central Bank raises rates by a quarter point to contain inflation intensified by Iran war",
                  "Iran War Pushed Global Coal Use to a Record High"):
            self.assertEqual(self.got(t), [], t)
        self.assertEqual(self.got("US soldier accused of Maduro insider trading testifies at trial", "venezuela", "Venezuela"), [])

    def test_real_fighting_headlines_stay_even_with_money_words(self):
        self.assertEqual(len(self.got("Iran missile strikes hit oil markets and tankers")), 1)
        self.assertEqual(len(self.got("Israeli strikes kill dozens in Gaza as talks stall", "gaza", "Gaza")), 1)

    def test_scan_ignores_trade_truce_and_never_lists_actors(self):
        places = {"actors": ["United States", "China"], "places": {"United States": ["US"], "China": [], "Iraq": [], "Syria": []},}
        conflicts = [{"id": "syria", "name": "Syria", "who": "Syria, Iraq and the US", "live": False}]
        a = rss([("China and US will work to extend trade truce", "https://a/1", "", rfc(1)),
                 ("China and US trade truce holds", "https://a/2", "", rfc(1)),
                 ("Drone hits tanker near Iraq's Basra port", "https://a/3", "", rfc(1)),
                 ("Two tankers hit by drones off Iraq", "https://a/4", "", rfc(1))])
        b = rss([("Iraq: drone attack on oil port", "https://b/1", "", rfc(1))])
        cfg = {"settings": {"max_age_days": 7, "pause_s": 0}, "outlets": [
            {"name": "A", "domain": "a.com", "tier": 1, "enabled": True, "feeds": ["https://a/f"]},
            {"name": "B", "domain": "b.com", "tier": 1, "enabled": True, "feeds": ["https://b/f"]}]}
        f = R.Feeds(cfg, fetcher=lambda u, t: {"https://a/f": a, "https://b/f": b}[u], sleep=lambda s: None, now=NOW)
        rows = {r["place"]: r for r in R.world_scan(f, conflicts, {}, places)["places"]}
        self.assertNotIn("United States", rows)
        self.assertNotIn("China", rows)
        self.assertEqual(rows["Iraq"]["status"], "new")          # named only as a party of the Syria entry: not "reference"

    def test_error_text_is_short(self):
        import requests
        r = requests.Response()
        r.status_code = 403
        self.assertEqual(R._short(requests.HTTPError("403 Client Error: Forbidden for url: https://x", response=r)), "HTTP 403")


class GoogleNewsReuters(unittest.TestCase):
    def test_only_reuters_items_and_title_suffix_removed(self):
        cfg = {"settings": CFG["settings"], "outlets": [{"name": "Reuters", "domain": "reuters.com", "tier": 1, "enabled": True,
               "search_template": "https://news.google.com/rss/search?q=site:reuters.com+{query}"}]}
        xml = (b'<rss version="2.0"><channel>'
               b'<item><title>Russian drones hit Kyiv - Reuters</title><link>https://news.google.com/rss/articles/AAA</link>'
               b'<pubDate>' + rfc(1).encode() + b'</pubDate><description>x</description><source url="https://www.reuters.com">Reuters</source></item>'
               b'<item><title>Other paper strike news - Other</title><link>https://news.google.com/rss/articles/BBB</link>'
               b'<pubDate>' + rfc(1).encode() + b'</pubDate><source url="https://other.com">Other</source></item></channel></rss>')
        f = R.Feeds(cfg, fetcher=lambda u, t: xml, sleep=lambda s: None, now=NOW)
        got = R.items_for(UKR, f, KW)
        self.assertEqual([g["title"] for g in got], ["Russian drones hit Kyiv"])
        update.TIER_OVERRIDES[got[0]["url"]] = got[0]["tier_override"]
        self.assertEqual(update.tier_of(got[0]["url"]), 1)

    def test_google_news_pages_are_never_downloaded(self):
        import ceasefire_indicator as cfi
        self.assertIn("news.google.com", cfi._SKIP_FETCH)


class Config(unittest.TestCase):
    def test_shipped_config_is_valid(self):
        cfg, kw = R.load_json(R.FEEDS_FILE), R.load_json(R.KEYWORDS_FILE)
        self.assertTrue(all(o.get("feeds") or o.get("search_template") for o in cfg["outlets"]))
        live = [c["id"] for c in R.load_json(os.path.join(HERE, "..", "data", "conflicts.json")) if c.get("live", True) is not False]
        self.assertEqual([i for i in live if i not in kw], [], "every live conflict needs keywords")
        allowed = {1: update.TIER_1_DOMAINS, 2: update.TIER_2_DOMAINS, 3: update.TIER_3_DOMAINS}
        for o in cfg["outlets"]:                      # every feed is from the allow-list, at its own tier
            self.assertIn(o["domain"], allowed[o.get("tier", 1)])


class WorldScan(unittest.TestCase):
    PLACES = {"actors": ["Russia", "United States"],
              "places": {"Ukraine": [], "Russia": [], "United States": ["US"], "Sudan": [], "Mozambique": [], "Haiti": [],
                         "Syria": ["Syrien"], "Gaza": [], "Israel": []}}
    CONFLICTS = [{"id": "ukraine", "name": "Ukraine", "who": "Russia vs Ukraine"},
                 {"id": "gaza", "name": "Gaza", "who": "Israel vs Hamas"},
                 {"id": "syria", "name": "Syria", "who": "", "live": False}]
    KW = {"ukraine": ["ukraine"], "gaza": ["gaza"]}

    def scan(self, pages, previous=None):
        cfg = {"settings": {"max_age_days": 7, "pause_s": 0, "radar_min_items_new": 3, "radar_min_outlets_new": 2,
                            "radar_min_items_known": 2, "radar_max_places": 25},
               "outlets": [{"name": "A", "domain": "a.com", "tier": 1, "enabled": True, "feeds": ["https://a/f"]},
                           {"name": "B", "domain": "b.com", "tier": 1, "enabled": True, "feeds": ["https://b/f"]}]}
        f = R.Feeds(cfg, fetcher=lambda u, t: pages[u], sleep=lambda s: None, now=NOW)
        return {r["place"]: r for r in R.world_scan(f, self.CONFLICTS, self.KW, self.PLACES, previous)["places"]}

    def test_new_places_are_found_and_marked_by_status(self):
        a = rss([("Rebels launch offensive in Mozambique", "https://a/1", "x", rfc(1)),
                 ("Mozambique clashes kill dozens as troops advance", "https://a/2", "x", rfc(2)),
                 ("Russia drone attack on Ukraine", "https://a/3", "x", rfc(1)),
                 ("Russia missile strikes hit Ukraine again", "https://a/4", "x", rfc(1)),
                 ("Syrien: Luftangriffe in Damaskus", "https://a/5", "x", rfc(1)),
                 ("Syria airstrikes continue", "https://a/6", "x", rfc(1)),
                 ("Local football match ends in fighting", "https://a/7", "x", rfc(1))])
        b = rss([("Mozambique ceasefire collapses amid shelling", "https://b/1", "x", rfc(1)),
                 ("Ukraine war: shelling overnight", "https://b/2", "x", rfc(1))])
        got = self.scan({"https://a/f": a, "https://b/f": b})
        self.assertEqual(got["Mozambique"]["status"], "new")
        self.assertEqual((got["Mozambique"]["items"], got["Mozambique"]["outlets"]), (3, 2))
        self.assertEqual(got["Ukraine"]["status"], "tracked")
        self.assertEqual(got["Syria"]["status"], "reference")
        self.assertNotIn("Russia", got)                    # an actor is filed under the place it acts on
        self.assertEqual(list(got)[0], "Mozambique")       # new places first

    def test_noise_thresholds_and_rising(self):
        a = rss([("Haiti gangs clash", "https://a/1", "x", rfc(1)), ("Haiti clashes continue", "https://a/2", "x", rfc(1)),
                 ("Haiti troops deployed", "https://a/3", "x", rfc(1))])
        self.assertEqual(self.scan({"https://a/f": a, "https://b/f": rss([])}), {})      # 3 reports but ONE outlet
        a2 = rss([(f"Ukraine drone attack {i}", f"https://a/{i}", "x", rfc(1)) for i in range(5)])
        prev = {"places": [{"place": "Ukraine", "items": 2}]}
        self.assertTrue(self.scan({"https://a/f": a2, "https://b/f": rss([])}, prev)["Ukraine"]["rising"])

    def test_scan_never_raises(self):
        f = R.Feeds({"settings": {}, "outlets": [{"name": "A", "domain": "a.com", "enabled": True, "feeds": ["https://a/f"]}]},
                    fetcher=lambda u, t: (_ for _ in ()).throw(RuntimeError("down")), sleep=lambda s: None, now=NOW)
        self.assertEqual(R.world_scan(f, self.CONFLICTS, self.KW, self.PLACES)["places"], [])

    def test_shipped_places_file(self):
        d = R.load_json(R.PLACES_FILE)
        self.assertIn("Ukraine", d["places"])
        self.assertTrue(set(d["actors"]) <= set(d["places"]))


sys.path.insert(0, HERE)
import test_update_integration as TI  # noqa: E402


class RunWithFeeds(unittest.TestCase):
    """update.main() end to end with fake search results AND a fake feed: the feed item must reach the models."""
    load = TI.EndToEnd.load
    _NAMES = ("tavily", "cloudflare", "groq", "url_valid")

    def setUp(self):
        self._saved = {n: getattr(update, n) for n in self._NAMES}
        self._sleep = update.time.sleep
        TI.EndToEnd.setUp(self)

    def tearDown(self):
        TI.EndToEnd.tearDown(self)
        for n, v in self._saved.items():       # the integration setUp replaces these; never leak them into other tests
            setattr(update, n, v)
        update.time.sleep = self._sleep

    def test_feed_item_reaches_the_prompt_and_gets_tier_1(self):
        prompts = []
        inner = update.cloudflare
        update.cloudflare = lambda m, prompt, max_tokens=1200: (prompts.append(prompt), inner(m, prompt, max_tokens))[1]
        feed = rss([("Israeli strikes hit Gaza City", "https://www.theguardian.com/world/2026/dec/16/gaza-strikes",
                     "Dozens killed overnight", email.utils.format_datetime(datetime.now(timezone.utc) - timedelta(hours=3)))])
        real_feeds = R.Feeds
        R.Feeds = lambda cfg: real_feeds(cfg, fetcher=lambda u, t: feed, sleep=lambda s: None)
        old_env = os.environ.get("RSS_FEEDS")
        os.environ["RSS_FEEDS"] = "1"
        try:
            update.main()
        finally:
            R.Feeds = real_feeds
            update.cloudflare = inner
            os.environ["RSS_FEEDS"] = old_env or "0"
        gaza_prompts = [p for p in prompts if "Conflict: Gaza" in p]
        self.assertTrue(any("theguardian.com/world/2026/dec/16/gaza-strikes" in p for p in gaza_prompts))
        self.assertEqual(update.tier_of("https://www.theguardian.com/world/2026/dec/16/gaza-strikes"), 1)
        self.assertFalse(any("gaza-strikes" in p for p in prompts if "Conflict: Taiwan" in p))     # wrong conflict: not used
        with open("data/radar.json") as f:                                                   # the world scan ran and saved
            self.assertIn("places", json.load(f))


if __name__ == "__main__":
    unittest.main()
