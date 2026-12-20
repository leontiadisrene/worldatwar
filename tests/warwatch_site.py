"""A small FAKE copy of warwatch.ch for the tests: REST payloads, pages with tabs, version pages, sitemap, robots.
Synthetic text only. The shapes follow what was observed on the live site through a summarising fetcher
(countries_data keyed by numeric ISO code, lineage_root_id, '(YYYY-MM-DD)' version titles, '-2' slug collisions,
a 'last updated' line per tab, 'other versions' links), so a change of the real structure shows up in --probe, not here."""
import os
import sys
from datetime import date

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))

B = "https://warwatch.ch"
TODAY = date(2026, 11, 27)


class Resp:
    def __init__(self, status=200, text="", data=None, ctype="text/html"):
        self.status_code, self.text, self._data, self.headers = status, text, data, {"content-type": ctype}

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data


class FakeSession:
    def __init__(self, routes):
        self.routes, self.headers, self.calls = routes, {}, []

    def get(self, url, timeout=None, headers=None):
        self.calls.append(url)
        r = self.routes.get(url)
        if r is None:
            return Resp(404, "nope")
        if isinstance(r, Exception):
            raise r
        return r


class Clock:
    def __init__(self):
        self.t, self.sleeps = 0.0, []

    def now(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


def conf(cid, title, types, states, nonstate=(), ended=False, end_label="", future=False):
    return {"id": cid, "title": title, "short_title": title, "types": list(types),
            "state_parties": [{"id": i, "name": n} for i, n in enumerate(states)],
            "non_state_parties": [{"id": 100 + i, "name": n} for i, n in enumerate(nonstate)], "coalitions": [],
            "is_ended": ended, "is_future": future, "status_start_label": "", "status_end_label": end_label}


def sit(sid, title, slug, countries, confs, lineage=None, violations=False, forthcoming=False):
    return {"id": sid, "title": title, "url": f"{B}/situations/{slug}/", "lineage_root_id": lineage or sid,
            "violations": violations, "forthcoming": forthcoming, "conflicts": confs, "_countries": list(countries)}


def payload(*sits):
    data = {}
    for s in sits:
        o = {k: v for k, v in s.items() if k != "_countries"}
        for code in s["_countries"]:
            data.setdefault(code, {"situations": []})["situations"].append(o)
    return {"countries_data": data, "total_conflicts": len(sits)}


def page(title, snapshot, classification, harm=None, snap_date="1 November 2026", class_date="4 November 2026",
         harm_date="2 November 2026", versions=(), extra=""):
    v = "".join(f'<li><a href="{u}">{t}</a></li>' for t, u in versions)
    sel = "".join(f'<option value="{u}">{t}</option>' for t, u in versions)
    harm_html = (f"<section><h2>Civilian harm</h2><p>{harm}</p><p>This version was last updated on: {harm_date}</p></section>"
                 if harm else "")
    return (f"<html><head><title>{title} | War WATCH</title></head><body><nav><a href='/'>Home</a></nav><main>"
            f"<h1>{title}</h1><div class='tabs'><button>Snapshot</button><button>Classification</button></div>"
            f"<section><h2>Snapshot</h2><p>{snapshot}</p><p>This version was last updated on: {snap_date}</p></section>"
            f"<section><h2>Classification</h2>{classification}<p>This version was last updated on: {class_date}</p></section>"
            f"{harm_html}<aside><h3>Other versions</h3><ul>{v}</ul><select>{sel}</select></aside>{extra}"
            f"</main><footer>On 5 May 2020, footer junk.</footer></body></html>")


UKR_NEW_URL = f"{B}/situations/international-armed-conflict-between-the-russian-federation-and-ukraine/"
UKR_OLD_URL = f"{B}/situations/international-armed-conflict-between-the-russian-federation-and-ukraine-2023-07-01/"
UKR_TITLE = "International armed conflict between the Russian Federation and Ukraine"

UKR_CLASS = (
    "<h3>Historical background</h3>"
    "<p>Hostilities between the two States began in 2014 when Russia intervened in Crimea and eastern Ukraine.</p>"
    "<p>From mid-2014 the armed conflict became international because of the direct involvement of Russian armed forces.</p>"
    "<p>On 24 February 2022, Russian forces launched a full-scale invasion of Ukraine from several directions.</p>"
    "<p>In August 2024, Ukrainian forces took control of parts of the Kursk region, which Russia regained in April 2025.</p>"
    "<p>On 1 March 2022, the UN General Assembly adopted resolution ES-11/1 deploring the aggression against Ukraine.</p>")
UKR_OLD_CLASS = (
    "<h3>Historical background</h3>"
    "<p>Hostilities between the two States began in 2014.</p>"
    "<p>On 24 February 2022, Russian forces launched a large-scale invasion of Ukraine.</p>")


def world():
    """-> (sits_latest, sits_older, routes). The older versions are listed by map-data/<year> only."""
    ukr_new = sit("4336", UKR_TITLE + " (2026-11-03)", "international-armed-conflict-between-the-russian-federation-and-ukraine",
                  ["643", "804"], [conf("c-ukr", UKR_TITLE, ["iac", "military-occupation"], ["Russian Federation", "Ukraine"])],
                  lineage="986", violations=True)
    ukr_old = sit("986", UKR_TITLE + " (2023-07-01)", "international-armed-conflict-between-the-russian-federation-and-ukraine-2023-07-01",
                  ["643", "804"], [conf("c-ukr", UKR_TITLE, ["iac"], ["Russian Federation", "Ukraine"])], lineage="986", violations=True)
    iraq_new = sit("4397", "Armed conflicts in Iraq (2025-06-01)", "armed-conflicts-in-iraq-2", ["368"],
                   [conf("c-iraq", "NIAC in Iraq", ["niac"], ["Iraq"], ["Islamic State"])], lineage="590", violations=True)
    iraq_old = sit("590", "Armed conflicts in Iraq (2023-07-01)", "armed-conflicts-in-iraq-2023-07-01", ["368"],
                   [conf("c-iraq", "NIAC in Iraq", ["niac"], ["Iraq"], ["Islamic State"])], lineage="590", violations=True)
    syria = sit("700", "Non-international armed conflict in Syria", "non-international-armed-conflict-in-syria", ["760"],
                [conf("c-syr", "NIAC in Syria", ["niac"], ["Syrian Arab Republic"], ["Hayat Tahrir al-Sham", "Syrian Democratic Forces"])], violations=True)
    cyprus = sit("710", "International armed conflict between Cyprus and Turkey", "international-armed-conflict-between-cyprus-and-turkey",
                 ["196", "792"], [conf("c-cy", "IAC Cyprus-Turkey", ["iac", "military-occupation"], ["Cyprus", "Turkiye"])])
    venez = sit("720", "International armed conflict between the United States of America and Venezuela", "international-armed-conflict-between-the-united-states-of-america-and-venezuela",
                ["840", "862"], [conf("c-ven", "IAC US-Venezuela", ["iac"], ["United States of America", "Venezuela"], ended=True, end_label="Ended January 2026")])
    indpak = sit("730", "International armed conflict between India and Pakistan", "international-armed-conflict-between-india-and-pakistan",
                 ["356", "586"], [conf("c-ip", "IAC India-Pakistan", ["iac"], ["India", "Pakistan"], ended=True, end_label="Ended May 2025")])
    sudan = sit("740", "Non-international armed conflict in Sudan", "non-international-armed-conflict-in-sudan", ["729"],
                [conf("c-sud", "NIAC in Sudan", ["niac"], ["Sudan"], ["Rapid Support Forces"])], violations=True)
    georgia = sit("750", "International armed conflict between Georgia and the Russian Federation", "international-armed-conflict-between-georgia-and-the-russian-federation",
                  ["268", "643"], [conf("c-geo", "IAC Georgia-Russia", ["iac"], ["Georgia", "Russian Federation"], ended=True, end_label="Ended August 2008")])
    armaz = sit("760", "International armed conflict between Armenia and Azerbaijan", "international-armed-conflict-between-armenia-and-azerbaijan",
                ["51", "31"], [conf("c-aa", "IAC Armenia-Azerbaijan", ["iac"], ["Armenia", "Azerbaijan"], ended=True, end_label="Ended September 2024")])
    future = sit("770", "Possible future conflict", "possible-future-conflict", ["104"],
                 [conf("c-fut", "Future", ["niac"], ["Myanmar"], future=True)], forthcoming=True)
    latest = [ukr_new, iraq_new, syria, cyprus, venez, indpak, sudan, georgia, armaz, future]
    older = [ukr_old, iraq_old]
    return latest, older


PAGES = {
    "ukr_new": page(UKR_TITLE, "International armed conflict between the Russian Federation and Ukraine, with a military occupation of parts of Ukraine.",
                    UKR_CLASS, harm="Civilians continue to be killed and injured by strikes.",
                    versions=[("2026 version", UKR_NEW_URL), ("1 July 2023 version", UKR_OLD_URL)]),
    "ukr_old": page(UKR_TITLE, "International armed conflict between the Russian Federation and Ukraine.", UKR_OLD_CLASS,
                    snap_date="1 July 2023", class_date="1 July 2023", harm_date="1 July 2023",
                    versions=[("2026 version", UKR_NEW_URL), ("1 July 2023 version", UKR_OLD_URL)]),
}


def routes(extra_pages=None, drop=(), robots="User-agent: *\nCrawl-delay: 10\n"):
    latest, older = world()
    r = {
        B + "/robots.txt": Resp(200, robots),
        B + "/wp-json/warwatch/v1/timeline-range": Resp(200, data={"min_date": "2023-07", "max_date": "2026-11"}, ctype="application/json"),
        B + "/wp-json/warwatch/v1/all-map-data": Resp(200, data=payload(*latest), ctype="application/json"),
        B + "/wp-json/warwatch/v1/map-data/2023": Resp(200, data=payload(*older), ctype="application/json"),
        B + "/sitemap.xml": Resp(200, "<urlset>" + "".join(
            f"<url><loc>{B}/situations/{s}/</loc><lastmod>2025-12-15</lastmod></url>" for s in
            ["armed-conflicts-in-iraq-2", "armed-conflicts-in-iraq-2023-07-01"]) + "</urlset>"),
        UKR_NEW_URL: Resp(200, PAGES["ukr_new"]),
        UKR_OLD_URL: Resp(200, PAGES["ukr_old"]),
    }
    generic = lambda title: page(title, f"{title}, as classified by War WATCH.",
                                 f"<h3>Historical background</h3><p>The situation is described in the background text of {title}.</p>")
    for s in latest + older:
        if s["url"] not in r:
            r[s["url"]] = Resp(200, generic(s["title"]))
    for k, v in (extra_pages or {}).items():
        r[k] = v
    for k in drop:
        r.pop(k, None)
    return r


def fetcher(w, rts=None, delay=10.0, cls=None):
    """-> (Fetcher over a fake session, session, clock). `cls` lets a test that patches w.Fetcher build the real one."""
    ck = Clock()
    sess = FakeSession(rts if rts is not None else routes())
    return (cls or w.Fetcher)(session=sess, sleep=ck.sleep, clock=ck.now, log=lambda *_: None, delay=delay), sess, ck


def reviewed_fixture(world):
    """Provide explicit ownership for synthetic events used in downstream tests.
    The raw crawl and parser tests continue to exercise unannotated prose.
    """
    lin = world["lineages"]["986"]
    for event in lin["events"] + lin["timeline"]:
        event["source_id"] = "c-ukr"
    return world
