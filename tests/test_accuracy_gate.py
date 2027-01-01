"""Event kinds, death counting and the UCDP status check."""
import copy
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


# ---------------------------------------------------------------- card lines (What / When / How) follow the news
for _k in ("GROQ_API_KEY", "CF_ACCOUNT_ID", "CF_API_TOKEN", "TAVILY_API_KEY"):
    os.environ.setdefault(_k, "test")
import update            # noqa: E402
import card_refresh      # noqa: E402

CARD_DAY = date(2026, 12, 31)
CUBA = {"id": "cuba", "name": "Cuba", "who": "United States vs Cuba", "what": "US threatens invasion citing alleged Cuban military buildup",
        "when": "2024 (threats announced); no combat yet", "how": "Threats of invasion; US warship positioned near Cuba; diplomatic statements"}
CARD_TABLE = {"cuba": ["cuba", "cuban", "havana"], "iran": ["iran", "hormuz", "houthi"], "sudan": ["sudan", "khartoum"]}
CUBA_REPORTS = [
    {"title": "US launches military strike against Cuba", "url": "https://www.aljazeera.com/news/2026/12/28/a",
     "content": "The United States military has attacked Cuba, hitting a military facility and a naval shipyard in Havana.",
     "published_date": "Mon, 28 Dec 2026 09:00:00 GMT"},
    {"title": "U.S. military launches strikes against Cuba following weeks of anticipated action", "url": "https://apnews.com/article/b",
     "content": "US forces hit warehouse units in Havana that housed Cuban drones.", "published_date": "Mon, 28 Dec 2026 07:00:00 GMT"},
    {"title": "Cuba hopes international pressure will prevent further US attacks", "url": "https://www.bbc.co.uk/news/articles/c",
     "content": "Cuba severed diplomatic relations after the airstrikes on Havana.", "published_date": "Wed, 30 Dec 2026 10:00:00 GMT"},
]
GOOD = {"what": "US strikes on Havana after accusing Cuba of a military buildup; Cuba severed diplomatic relations",
        "when": "Threats from 2024; US airstrikes on Havana December 28, 2026",
        "how": "US airstrikes on a military facility and naval shipyard in Havana"}


def _card_conflicts():
    return [copy.deepcopy(CUBA), {"id": "iran", "name": "Iran"}, {"id": "sudan", "name": "Sudan"},
            {"id": "ww_yemen", "name": "Yemen", "live": False}, {"id": "ww_south", "name": "South Sudan", "live": False}]


def _card_fake(proposal, verdict=None, log=None):
    def ask(role, prompt, taken):
        if log is not None:
            log.append((role, set(taken)))
        taken.add("qwen" if role == "B" else "llama")
        if role == "B":
            return proposal, "x"
        if verdict is None:
            raise RuntimeError("quota spent")
        return verdict, "y"
    return ask


def _proposal(lines=GOOD, **kw):
    return dict({"same_conflict": True, "outdated": True, "reports": {k: [1, 2, 3] for k in ("what", "when", "how", "latest")}}, **lines, **kw)


def _verdict(names=("what", "when", "how"), reports=(1, 2, 3), ok=True):
    return {"same_conflict": True, "lines": {n: {"ok": ok, "reports": list(reports)} for n in names}}


def _cuba_check(proposal, verdict, reports=CUBA_REPORTS, log=None):
    conflicts = _card_conflicts()
    c = conflicts[0]
    ev = card_refresh.evidence_for(c, reports, conflicts, CARD_TABLE, update, CARD_DAY)
    return c, card_refresh.check_card(c, ev, card_refresh.confirmed_kinds(ev), CARD_DAY, _card_fake(proposal, verdict, log))


def test_card_is_rewritten_when_outlets_and_two_models_agree():
    log = []
    c, (lines, _) = _cuba_check(_proposal(), _verdict(), log=log)
    assert lines == ["how", "what", "when"] and c["when"] == GOOD["when"]
    assert c["card"]["before"]["when"] == CUBA["when"] and c["card"]["updated"] == "2026-12-31"
    assert len(c["card"]["sources"]) == 3
    assert log == [("B", set()), ("A", {"qwen"})]                      # the second model is another family


def test_card_stays_when_the_second_model_does_not_confirm():
    c, (lines, note) = _cuba_check(_proposal(), _verdict(ok=False))
    assert not lines and c["when"] == CUBA["when"] and note.startswith("rejected")
    c, (lines, _) = _cuba_check(_proposal(), dict(_verdict(), same_conflict=False))
    assert not lines and c["what"] == CUBA["what"]
    c, (lines, _) = _cuba_check(_proposal(), _verdict(reports=[1]))     # it could only point to one outlet
    assert not lines


def test_card_rejects_what_no_report_says():
    for bad in ({"when": "US airstrikes on Havana December 14, 2026"},           # invented date
                {"how": "US airstrikes and a Marine landing near Santiago"},     # invented names
                {"what": "Unprovoked US aggression against Cuba"},               # loaded wording
                {"how": "US airstrikes on Havana left 2024 injured"}):           # casualty figures
        c, (lines, note) = _cuba_check(_proposal(bad), _verdict(tuple(bad)))
        assert not lines, (bad, note)


def test_card_needs_two_outlets_and_the_same_conflict():
    conflicts = _card_conflicts()
    one = card_refresh.evidence_for(conflicts[0], CUBA_REPORTS[:1], conflicts, CARD_TABLE, update, CARD_DAY)
    assert card_refresh.confirmed_kinds(one) == []
    wire = [dict(CUBA_REPORTS[0]), dict(CUBA_REPORTS[0], url="https://apnews.com/article/z")]   # one story, reprinted
    assert card_refresh.confirmed_kinds(card_refresh.evidence_for(conflicts[0], wire, conflicts, CARD_TABLE, update, CARD_DAY)) == []
    name = card_refresh.names_conflict
    by = {c["id"]: c for c in conflicts}
    assert not name("Houthis attack Yemen port", by["iran"], conflicts, CARD_TABLE)          # belongs to Yemen
    assert name("Iran and Yemen's Houthis attack shipping", by["iran"], conflicts, CARD_TABLE)
    assert not name("South Sudan army attacks town", by["sudan"], conflicts, CARD_TABLE)
    assert name("Sudan drone strike kills dozens", by["sudan"], conflicts, CARD_TABLE)
    assert not name("US launches strike on Venezuela boat", by["cuba"], conflicts, CARD_TABLE)
    assert not name("Yemen urges restraint over US airstrikes on Cuba", by["cuba"], conflicts, CARD_TABLE)   # a comment
    assert not name("Yemen sends help after US airstrikes on Cuba", by["ww_yemen"], conflicts, CARD_TABLE)
    assert name("Sudanese army shells market", by["sudan"], conflicts, CARD_TABLE)
    assert not name("South Sudanese troops clash", by["sudan"], conflicts, CARD_TABLE)


def test_card_check_timing():
    conflicts = _card_conflicts()
    c = conflicts[0]
    ev = card_refresh.evidence_for(c, CUBA_REPORTS, conflicts, CARD_TABLE, update, CARD_DAY)
    assert card_refresh.due(c, ev, ["fighting"], CARD_DAY)[0] == 0      # "no combat yet" against strikes: first in line
    c["card"] = {"checked": "2026-12-31", "seen": "2026-12-30", "kinds": ["fighting"]}
    assert card_refresh.due(c, ev, ["fighting"], CARD_DAY) is None      # once a day at most
    calm = dict(c, when="Since 2024", what="US strikes on Havana", how="Airstrikes")
    calm["card"] = {"checked": "2026-12-28", "seen": "2026-12-28", "kinds": ["fighting"]}
    assert card_refresh.due(calm, ev, ["fighting"], CARD_DAY) is None                  # nothing new in kind, checked 3 days ago
    assert card_refresh.due(calm, ev, ["ceasefire", "fighting"], CARD_DAY) is not None  # a ceasefire appears: checked at once


def test_card_models_unavailable_leaves_it_for_the_next_run():
    conflicts = _card_conflicts()
    try:
        c, _ = _cuba_check(_proposal(), None)
    except RuntimeError:
        pass
    else:
        raise AssertionError("should have raised")
    saved = update.run_researcher
    update.run_researcher = _card_fake(_proposal(), None)
    try:
        assert card_refresh.run(conflicts, {"cuba": CUBA_REPORTS}, update, None, CARD_TABLE, CARD_DAY, radar_path="/nonexistent") == 0
    finally:
        update.run_researcher = saved
    assert conflicts[0]["when"] == CUBA["when"] and "card" not in conflicts[0]


def test_reference_entry_keeps_war_watch_lines_and_gets_a_latest_line():
    conflicts = _card_conflicts()
    c = conflicts[3]
    c.update(what="Non-international armed conflict (legal classification by War WATCH)", how="Background text.", when="War WATCH: 2015")
    reports = [{"title": "Saudi air strikes hit Yemen port", "url": "https://www.bbc.co.uk/news/1", "content": "Strikes on Mukalla.",
                "published_date": "Tue, 29 Dec 2026 09:00:00 GMT"},
               {"title": "Yemen: air strikes on Mukalla port reported", "url": "https://www.aljazeera.com/news/2", "content": "",
                "published_date": "Tue, 29 Dec 2026 11:00:00 GMT"}]
    ev = card_refresh.evidence_for(c, reports, conflicts, {}, update, CARD_DAY)
    text = "Air strikes hit Mukalla port in Yemen on December 29, 2026"
    lines, note = card_refresh.check_card(c, ev, card_refresh.confirmed_kinds(ev), CARD_DAY,
                                          _card_fake(_proposal({"latest": text}), _verdict(("latest",), (1, 2))))
    assert lines == ["latest"], note
    assert c["card"]["latest"] == text and c["how"] == "Background text." and c["when"] == "War WATCH: 2015"


def _ended_card(**extra):
    return dict({"id": "v", "name": "Venezuela", "tier": "war", "reference": {"status": "ended", "conflicts": [
        {"title": "US vs Venezuela", "status": "ended", "end": "Ended January 2026"}]}}, **extra)


def _hits(days, deaths):
    return [{"date": date(2027, 1, d).isoformat(), "conflict": "Venezuela", "title": f"Air strikes kill {deaths} in Caracas district {d}",
             "description": ""} for d in days]


def test_an_ended_war_is_not_shown_as_active_because_of_the_crisis_after_it():
    today = date(2027, 1, 10)
    c = _ended_card()
    unrest = [{"date": "2027-01-08", "conflict": "Venezuela", "title": "Protesters clash with police over minimum wage", "description": ""}]
    escalation.promote(c, escalation.features(unrest, "Venezuela", today))
    assert c["tier"] == "flash" and "Ended January 2026" in c["situation_note"]
    assert c["reference"]["status"] == "ended"                   # the legal classification is never rewritten
    escalation.promote(c, escalation.features(_hits([5, 7, 9], 12), "Venezuela", today))
    assert c["tier"] == "war" and "situation_note" not in c      # new sustained, deadly fighting is still shown
    ongoing = _ended_card(reference={"status": "ongoing"})
    escalation.promote(ongoing, escalation.features(unrest, "Venezuela", today))
    assert ongoing["tier"] == "war"


def test_political_unrest_is_not_fighting():
    for title in ["Protesters clash with police over minimum wage", "Government supporters attacked the opposition rally"]:
        assert event_kind.kind(title) == "politics", title
    assert event_kind.kind("Troops open fire as protesters clash with police, five dead") == "fighting"
