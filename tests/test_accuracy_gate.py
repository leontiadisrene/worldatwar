"""Event kinds, death counting and the UCDP status check."""
import json
import os
import sys
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import activity          # noqa: E402
import escalation        # noqa: E402
import event_kind        # noqa: E402

TODAY = date(2026, 12, 29)


def test_only_armed_violence_is_fighting():
    fighting = ["Israeli strikes kill seven", "Rebels seize Sange town", "Iran says it hit eight oil tankers",
                "US F-16 downed near Hormuz", "Pakistan military says 10 civilians killed in militant attack"]
    for t in fighting:
        assert event_kind.kind(t) == "fighting", t
    for t in ["Ukraine Truce Starts", "China Coast Guard vessel fires water cannon", "North Korea launches ballistic missile"]:
        assert event_kind.kind(t) == "military", t
    for t in ["ICC Unseals Arrest Warrants", "UN Security Council meeting on Sudan", "Oil price drop after Trump comment",
              "Diplomatic summons over border killing", "WHO chief calls for truce"]:
        assert event_kind.kind(t) == "politics", t
    for t in ["Avalanche hits Army post in Kashmir", "Heavy rains flood Gaza tents", "Kim Jong Un opens ski resort"]:
        assert event_kind.kind(t) == "unrelated", t
    assert event_kind.kind("Refugees storm UN offices in northern Kenya") != "unrelated"


def test_totals_and_ages_are_not_an_incident_toll():
    assert escalation.parse_deaths("with the death toll since the cease-fire at 1,783 killed and 6,432 injured.") == 0
    assert escalation.parse_deaths("At least 7 killed, bringing the total since October to 1,800 killed.") == 7
    assert escalation.parse_deaths("Israeli gunfire kills 7\u2011year\u2011old girl") == 0
    assert escalation.parse_deaths("Drone strike kills 13 civilians in Nyala") == 13


def _ev(d, title, description="", conflict="Sudan"):
    return {"date": d, "conflict": conflict, "title": title, "description": description}


def test_one_incident_logged_three_times_counts_once():
    h = [_ev("2026-12-19", "Drone strike on Nyala displacement camp", "A drone struck in Nyala, killing 13 civilians."),
         _ev("2026-12-20", "Drone strike kills 13 civilians in Nyala"),
         _ev("2026-12-20", "Drone strike in Nyala", "At least 13 killed in Nyala."),
         _ev("2026-12-20", "Shelling kills 13 in El Fasher")]
    assert escalation.features(h, "Sudan", TODAY)["deaths14"] == 26


def test_flashpoint_ignores_fighting_elsewhere():
    places = escalation.place_words({"id": "kashmir", "tier": "flash"})
    h = [_ev("2026-12-20", "Separatist attack in Balochistan", "Gunmen killed 10.", "Kashmir"),
         _ev("2026-12-21", "Clash in Kashmir", "Two militants killed.", "Kashmir")]
    assert escalation.features(h, "Kashmir", TODAY, places)["deaths14"] == 2
    assert escalation.place_words({"id": "gaza", "tier": "war"}) == []


def test_tag_stores_kind_and_leaves_war_watch_alone():
    h = [_ev("2026-12-20", "Court ruling"), dict(_ev("2026-12-20", "First hostilities"), source="warwatch")]
    assert event_kind.tag(h) == 1 and h[0]["kind"] == "politics" and "kind" not in h[1]


HEAD = "id,country,side_a,side_b,date_start,best\n"


def _fake(extra):
    filler = "".join(f"f{i},Elsewhere,A,B,2026-{9 + i % 3:02d}-05,1\n" for i in range(600))
    csv_text = HEAD + filler + extra
    return lambda url: "GEDEvent_v26_0_11.csv" if url == activity.PAGE else csv_text


def _ref(cid, name):
    return {"id": cid, "name": name, "live": False, "tier": "flash", "reference": {"conflicts": [{"status": "ongoing"}]}}


def test_ucdp_status():
    cs = [_ref("ww_ethiopia", "Ethiopia"), _ref("ww_ethiopia_sudan", "Ethiopia–Sudan"),
          _ref("ww_cyprus_turkiye", "Cyprus–Türkiye")]
    rows = ("a,Ethiopia,Government of Ethiopia,Fano,2026-10-01,30\nb,Ethiopia,Government of Ethiopia,OLA,2026-11-01,5\n")
    assert activity.apply(cs, TODAY, _fake(rows), log=lambda *a: None) == 1
    assert [c["tier"] for c in cs] == ["war", "flash", "flash"]
    assert cs[0]["activity"]["through"] == "2026-11" and cs[0]["activity"]["deaths"] == 35


def test_ucdp_changed_format_changes_nothing():
    cs = [_ref("ww_ethiopia", "Ethiopia")]
    before = json.dumps(cs)
    for bad in (lambda url: "GEDEvent_v26_0_11.csv" if url == activity.PAGE else "x,y\n1,2\n", lambda url: "<html></html>"):
        try:
            activity.apply(cs, TODAY, bad, log=lambda *a: None)
        except ValueError:
            pass
        else:
            raise AssertionError("should refuse")
    assert json.dumps(cs) == before


def test_ended_war_is_not_reopened_by_unrelated_violence():
    c = {"name": "Venezuela", "tier": "war", "reference": {"conflicts": [
        {"status": "ended", "state_parties": ["United States of America (US)", "Venezuela"]}]}}
    stray = _ev("2026-12-19", "US boat strike in Pacific", "Three survivors.", "Venezuela")
    real = _ev("2026-12-20", "US air strikes on Venezuela", "", "Venezuela")
    assert escalation.renewed_between(c, [stray], TODAY) == 0
    assert escalation.renewed_between(c, [stray, real], TODAY) == 1
    assert escalation.renewed_between(dict(c, tier="flash"), [real], TODAY) is None


def test_real_headlines_are_read_correctly():
    want = {
        "fighting": ["Death toll from Saudi strike on Yemen's port city rises to 37, says health ministry",
                     "Jihadists overrun army base in Mali", "Haiti gangs storm neighbourhood, dozens dead",
                     "US strikes drone storage facility in Cuba"],
        "military": ["US warship spotted off Cuban coast as fears of a strike grow", "China sends warships and jets near Taiwan"],
        "politics": ["Russia and China block UN statement naming Ethiopia in RSF attacks",
                     "Sudan's army should choose dialogue over confrontation with Ethiopia"],
        "unrelated": ["Teachers strike in Finland enters second week", "Six wounded in shooting at Sikh temple in California"],
    }
    for expected, titles in want.items():
        for title in titles:
            assert event_kind.kind(title) == expected, title


def _strikes(days, deaths):
    return [{"date": date(2027, 1, d).isoformat(), "conflict": "Cuba", "title": f"Air strikes kill {deaths} in Havana district {d}",
             "description": ""} for d in days]


def test_a_flashpoint_becomes_a_war_only_with_sustained_deadly_fighting_and_steps_back():
    today = date(2027, 1, 10)
    c = {"id": "x", "name": "Cuba", "tier": "flash"}
    escalation.promote(c, escalation.features(_strikes([9], 40), "Cuba", today))
    assert c["tier"] == "flash"                                  # one strike is not a war
    escalation.promote(c, escalation.features(_strikes([5, 7, 9], 12), "Cuba", today))
    assert c["tier"] == "war"
    escalation.promote(c, escalation.features(_strikes([5, 7, 9], 12), "Cuba", date(2027, 3, 1)))
    assert c["tier"] == "flash" and "auto_tier" not in c


def test_the_cited_incident_is_logged_only_with_dated_sources():
    import os
    for k in ("TAVILY_API_KEY", "GROQ_API_KEY", "CF_ACCOUNT_ID", "CF_API_TOKEN"):
        os.environ.setdefault(k, "test")
    import update
    c = {"id": "cuba", "name": "Cuba", "tier": "flash"}
    said = [{"state": "high", "evidence": {"date": "2026-12-29", "what": "U.S. airstrikes targeted a naval shipyard in Havana"}}]
    links = [{"url": "https://www.nytimes.com/2026/12/29/world/a.html"}, {"url": "https://www.thestar.com/news/b"}]
    today = date(2026, 12, 30)
    ev = update.backstop_event(c, said, links, {}, [], today)
    assert ev["date"] == "2026-12-29" and ev["conflict"] == "Cuba"
    assert update.backstop_event(c, said, links, {}, [ev], today) is None          # already logged
    assert update.backstop_event(c, said, links[1:] * 2, {}, [], today) is None    # no dated source


def test_a_spent_groq_quota_is_not_waited_for(monkeypatch):
    import os
    for k in ("TAVILY_API_KEY", "GROQ_API_KEY", "CF_ACCOUNT_ID", "CF_API_TOKEN"):
        os.environ.setdefault(k, "test")
    import pytest, update
    calls = []

    class Spent:
        status_code, headers = 429, {"retry-after": "1236"}
    monkeypatch.setattr(update.requests, "post", lambda *a, **k: calls.append(1) or Spent())
    monkeypatch.setattr(update.time, "sleep", lambda s: pytest.fail("waited"))
    update._GROQ_DEAD.clear()
    for _ in range(2):
        with pytest.raises(RuntimeError):
            update.groq("m", "p")
    assert len(calls) == 1
    update._GROQ_DEAD.clear()


def test_protest_files_on_the_ucdp_page_are_left_out():
    import activity
    page = ('<a href="candidateged/GEDEvent_v26_0_11.csv">a</a>'
            '<a href="/downloads/vpp/GEDEvent_v26_1_4_1101_2512.csv">b</a>')
    assert activity.file_links(page) == [activity.BASE + "GEDEvent_v26_0_11.csv"]


def test_tavily_own_meter_is_respected_and_a_month_never_passes_the_limit(monkeypatch):
    import os
    from datetime import datetime, timezone
    for k in ("TAVILY_API_KEY", "GROQ_API_KEY", "CF_ACCOUNT_ID", "CF_API_TOKEN"):
        os.environ.setdefault(k, "test")
    import update

    class Meter:
        def __init__(self, n): self.n = n
        def raise_for_status(self): pass
        def json(self): return {"key": {"usage": self.n}}
    for real, expected in ((120, 120), (40, 100), (5000, 100)):     # higher, lower (lag), implausible
        monkeypatch.setattr(update.requests, "get", lambda *a, _n=real, **k: Meter(_n))
        assert update.sync_usage({"credits_used": 100, "cycle_budget": 1000})["credits_used"] == expected

    # a whole month with the real planning code: basic + advanced never pass 950
    usage = {"cycle_budget": 1000, "credits_used": 0, "advanced_days_done": 0, "last_advanced_date": None, "paid": {}}
    ids = [f"c{i}" for i in range(17)]
    for day in range(1, 32):
        for hour in (7, 20):
            now = datetime(2027, 1, day, hour, tzinfo=timezone.utc)
            advanced, _ = update.compute_advanced_this_run(usage, now, hour >= 12, len(ids))
            got = update.tavily_share(usage, now, ids)
            usage["credits_used"] += len(got) + min(advanced, len(got))
            for i in got:
                usage["paid"][i] += 1
    assert 930 <= usage["credits_used"] <= 950, usage["credits_used"]
    assert max(usage["paid"].values()) - min(usage["paid"].values()) <= 1
