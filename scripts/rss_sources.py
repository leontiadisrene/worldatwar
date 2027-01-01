"""News feeds (RSS / Atom) for Tier 1 outlets that the Tavily search cannot return.

Why: the Tavily check showed that reuters.com, theguardian.com, nytimes.com, welt.de and thestar.com return nothing
through Tavily. Their own public feeds (and, for Reuters, a Google News search feed) give headline + short summary +
date + link, which is what Tavily gives the models for the other outlets too (a ~350 character snippet).

What it does, per conflict, with no API credits and no scraping of article pages:
  1. every feed in config/rss_feeds.json is read ONCE per run (shared by all conflicts);
  2. an item is kept only if it is from the last `max_age_days`, names the conflict (config/rss_keywords.json) AND is
     about fighting, strikes, ceasefires or talks (MILITARY_TERMS);
  3. a few items (newest first, at most 2 per outlet) are returned in the same dict shape as a Tavily result, so the
     rest of the pipeline (prompts, source gate, tiers, confidence) treats them exactly like any other source.
Nothing here can stop a run: a feed that fails, changes format or is blocked is logged and skipped.

CLI:  python scripts/rss_sources.py check     (no credits; prints which feeds answer and what each conflict would get)"""
import email.utils
import html
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import event_kind  # noqa: E402  (scripts/event_kind.py: fighting / military / politics / unrelated)

HERE = os.path.dirname(os.path.abspath(__file__))
FEEDS_FILE = os.path.join(HERE, "..", "config", "rss_feeds.json")
KEYWORDS_FILE = os.path.join(HERE, "..", "config", "rss_keywords.json")
PLACES_FILE = os.path.join(HERE, "..", "config", "rss_places.json")
RADAR_FILE = os.path.join(HERE, "..", "data", "radar.json")
USER_AGENT = "Mozilla/5.0 (compatible; ConflictMap/1.0)"
PER_OUTLET_CAP = 2

# What makes a headline relevant to a WAR map (English + German, for WELT). Deliberately broad on the diplomatic side
# (ceasefire, talks, sanctions) because a truce or a collapsed negotiation changes a conflict's state as much as a strike.
MILITARY_TERMS = re.compile(
    r"\b(war|wars|warfare|strike|strikes|struck|airstrike\w*|attack\w*|offensive|invasion|invade\w*|troops?|"
    r"military|army|armed|navy|naval|warship\w*|coast guard|missiles?|drones?|rockets?|shell(?:ing|ed)|bomb\w*|"
    r"artillery|clash\w*|fighting|fighters?|killed|kills?|dead|deaths?|casualt\w*|wounded|massacre\w*|hostages?|"
    r"ceasefire|cease-fire|truce|peace|talks|negotiat\w*|sanctions?|blockade\w*|siege|occupation|insurgen\w*|rebels?|"
    r"militants?|nuclear|drills?|escalat\w*|"
    r"krieg|kriege|angriff\w*|angreifen|waffenruhe|waffenstillstand|raketen?|drohnen?|militär\w*|"
    r"getötet|tote[nr]?|luftangriff\w*|offensive|gefecht\w*|beschuss|friedens\w*|verhandlung\w*|sanktionen|truppen)\b",
    re.I)


# Stricter than MILITARY_TERMS: used by the world scan, where no conflict keyword vouches for the item. Fighting words
# only (no "talks", "sanctions", "nuclear", plain "attack" or "killed", which are mostly not wars).
WAR_CORE = re.compile(
    r"\b(war|wars|warfare|airstrike\w*|air strike\w*|offensive|invasion|invade\w*|troops|shell(?:ing|ed)|bombing|bombed|"
    r"missiles?|drones?|artillery|clashes|fighting|ceasefire|cease-fire|truce|insurgen\w*|rebels|militants|"
    r"military operation|coup|"
    r"krieg|luftangriff\w*|offensive|raketen|drohnen|beschuss|gefechte|waffenruhe|waffenstillstand|rebellen|miliz\w*|putsch)\b",
    re.I)


# Money, courts and sport headlines that merely mention a war ("...rates intensified by Iran war", "Maduro insider
# trading trial", "US-China trade truce"). Dropped unless the headline itself reports fighting (STRONG_TITLE).
OFF_TOPIC = re.compile(
    r"\b(rates?|inflation|stocks?|shares|markets?|coal|ecb|central bank|tariffs?|trade|earnings|economy|economic|gdp|"
    r"trial|testif\w*|insider|lawsuit|court|election|campaign|football|soccer|culture wars?|"
    r"handel|zölle|zinsen|prozess|gericht|wahl)\b", re.I)
STRONG_TITLE = re.compile(
    r"\b(airstrike\w*|strikes?|struck|missiles?|drones?|shelling|shelled|offensive|invasion|troops|killed|dead|clashes|"
    r"ceasefire|bombing|bombed|rebels|militants|massacre|wounded|angriff\w*|luftangriff\w*|raketen|drohnen|beschuss)\b", re.I)


def off_topic(item):
    t = item["title"]
    return bool(OFF_TOPIC.search(t) and not STRONG_TITLE.search(t))


def _local(tag):
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _strip_html(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def _parse_date(v):
    if not v or not isinstance(v, str):
        return None
    v = v.strip()
    try:
        dt = email.utils.parsedate_to_datetime(v)
    except (TypeError, ValueError, IndexError):
        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_feed(data):
    """RSS 2.0 or Atom bytes -> list of {title, link, summary, published (aware UTC datetime|None), src_name, src_url}.
    Raises ValueError for anything that is not a feed (an HTML block page, for example)."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    if b"<!ENTITY" in data:                       # never expand entities from the network
        raise ValueError("feed declares XML entities")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise ValueError(f"not XML ({e})")
    out = []
    for el in root.iter():
        kind = _local(el.tag)
        if kind not in ("item", "entry"):
            continue
        f = {"title": "", "link": "", "summary": "", "published": None, "src_name": "", "src_url": ""}
        for ch in el:
            t = _local(ch.tag).lower()
            txt = (ch.text or "").strip()
            if t == "title":
                f["title"] = _strip_html(txt)
            elif t == "link":
                f["link"] = ch.get("href") or txt or f["link"]
            elif t in ("description", "summary") and not f["summary"]:
                f["summary"] = _strip_html(txt)
            elif t == "content" and not f["summary"]:
                f["summary"] = _strip_html(txt)
            elif t in ("pubdate", "published", "updated", "date") and f["published"] is None:
                f["published"] = _parse_date(txt)
            elif t == "source":
                f["src_name"], f["src_url"] = txt, (ch.get("url") or "")
        if f["title"] and f["link"]:
            out.append(f)
    if not out and _local(root.tag) not in ("rss", "feed", "RDF"):
        raise ValueError("not a feed")
    return out


def _short(e):
    """'HTTP 403' instead of requests' long message (which repeats the whole address)."""
    code = getattr(getattr(e, "response", None), "status_code", None)
    return f"HTTP {code}" if code else str(e).split(" for url")[0][:80]


def fetch(url, timeout=12):
    import requests
    r = requests.get(url, timeout=timeout, headers={"User-Agent": USER_AGENT,
                     "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*"})
    r.raise_for_status()
    return r.content


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def keywords_for(conflict, table):
    kws = table.get(conflict.get("id")) if isinstance(table, dict) else None
    if not kws:   # fallback: the words of the name ('Sahel (Mali)' -> sahel, mali)
        kws = [w for w in re.findall(r"[a-z]{4,}", (conflict.get("name") or "").lower())
               if w not in ("border", "peninsula", "strait", "conflict")]
    return [k.lower() for k in kws]


def keyword_regex(kws):
    if not kws:
        return None
    return re.compile(r"(?<![\w-])(?:" + "|".join(re.escape(k) for k in sorted(kws, key=len, reverse=True)) + r")(?![\w])", re.I)


def relevant(item, kw_re):
    text = f"{item['title']} {item['summary']}"
    return bool(kw_re and kw_re.search(text) and MILITARY_TERMS.search(text) and not off_topic(item))


# German headlines (WELT): event_kind reads English only.
DE_FIGHT = re.compile(r"\b(luftangriff\w*|raketenangriff\w*|drohnenangriff\w*|beschuss|gefechte\w*|getötet|bombardier\w*)\b", re.I)
DE_MILITARY = re.compile(r"\b(truppen|manöver|militär\w*|waffenruhe|waffenstillstand|raketen|drohnen|rebellen|miliz\w*|putsch)\b", re.I)


def report_kind(item):
    """'fighting', 'military' or something else that the world scan ignores."""
    k = event_kind.kind(item["title"], item["summary"])
    if k in ("fighting", "military"):
        return k
    text = f"{item['title']} {item['summary']}"
    return "fighting" if DE_FIGHT.search(text) else "military" if DE_MILITARY.search(text) else k


class Feeds:
    """Reads each static feed once and remembers how it went."""

    def __init__(self, cfg, fetcher=fetch, sleep=time.sleep, now=None):
        self.cfg, self.fetcher, self.sleep = cfg, fetcher, sleep
        self.settings = cfg.get("settings", {})
        self.now = now or datetime.now(timezone.utc)
        self.status = {}        # url -> "ok 37 items" / "ERROR ..."
        self._static = None

    def _read(self, url):
        try:
            items = parse_feed(self.fetcher(url, self.settings.get("timeout_s", 12)))
            self.status[url] = f"ok {len(items)} items"
            return items
        except Exception as e:          # a feed must never stop the run
            self.status[url] = "ERROR " + _short(e)
            return []

    def static_items(self):
        if self._static is None:
            self._static, seen = [], set()
            for o in self.cfg.get("outlets", []):
                if not o.get("enabled", True):
                    continue
                for url in o.get("feeds", []):
                    for it in self._read(url):
                        if it["link"] in seen:
                            continue
                        seen.add(it["link"])
                        self._static.append(dict(it, outlet=o))
                    self.sleep(self.settings.get("pause_s", 1.0) / 2)
        return self._static

    def search_items(self, kws):
        out = []
        q = "(" + " OR ".join('"%s"' % k if " " in k else k for k in kws[:4]) + ")"
        for o in self.cfg.get("outlets", []):
            if not o.get("enabled", True) or not o.get("search_template"):
                continue
            url = o["search_template"].replace("{query}", quote_plus(q))
            for it in self._read_search(url):
                out.append(dict(it, outlet=o))
            self.sleep(self.settings.get("pause_s", 1.0))
        return out

    def world_search_items(self):
        """General war-news queries (config 'world_queries') for the outlets that have a search template (Reuters)."""
        out = []
        for o in self.cfg.get("outlets", []):
            if not o.get("enabled", True) or not o.get("search_template"):
                continue
            for q in self.cfg.get("world_queries", []):
                url = o["search_template"].replace("{query}", quote_plus(q))
                for it in self._read_search(url):
                    out.append(dict(it, outlet=o))
                self.sleep(self.settings.get("pause_s", 1.0))
        return out

    def _read_search(self, url):
        try:
            items = parse_feed(self.fetcher(url, self.settings.get("timeout_s", 12)))
            self.status["(search) " + url.split("?")[0]] = f"ok (last query returned {len(items)} items)"
            return items
        except Exception as e:
            self.status["(search) " + url.split("?")[0]] = "ERROR " + _short(e)
            return []


def as_result(it):
    """A feed item as a Tavily-shaped result dict."""
    o = it["outlet"]
    title = it["title"]
    suffix = f" - {it['src_name']}" if it.get("src_name") else ""
    if suffix and title.endswith(suffix):
        title = title[: -len(suffix)]
    content = it["summary"][:500]
    if o.get("lang") == "de":
        content = "[German-language source] " + content
    return {"title": title, "url": it["link"], "content": content,
            "published_date": email.utils.format_datetime(it["published"]),
            "origin": "rss", "outlet": o["name"], "domain": o.get("domain"), "tier_override": o.get("tier", 1)}


def items_for(conflict, feeds, keyword_table):
    """Tavily-shaped result dicts for one conflict (possibly none). Never raises."""
    try:
        kws = keywords_for(conflict, keyword_table)
        kw_re = keyword_regex(kws)
        if not kw_re:
            return []
        s = feeds.settings
        cutoff = feeds.now - timedelta(days=s.get("max_age_days", 7))
        pool = [it for it in feeds.static_items() if relevant(it, kw_re)]
        for it in feeds.search_items(kws):
            if it["src_url"] and it["outlet"]["domain"] not in it["src_url"]:
                continue        # Google News also returns other publishers: keep only the outlet we asked for
            if relevant(it, kw_re):     # Google's matching is loose: the same two tests as for the other feeds
                pool.append(it)
        pool = [it for it in pool if it["published"] and cutoff <= it["published"] <= feeds.now + timedelta(hours=2)]
        pool.sort(key=lambda it: it["published"], reverse=True)
        per, picked, seen_t = {}, [], set()
        top = s.get("max_items_per_conflict", 6)

        def take(items, limit):
            for it in items:
                if len(picked) >= limit:
                    return
                o = it["outlet"]
                tkey = re.sub(r"\W+", " ", it["title"].lower()).strip()
                if per.get(o["domain"], 0) >= PER_OUTLET_CAP or tkey in seen_t:
                    continue
                per[o["domain"]] = per.get(o["domain"], 0) + 1
                seen_t.add(tkey)
                picked.append(as_result(it))

        take([it for it in pool if it["outlet"].get("tier", 1) == 1], max(1, top - 2))     # leading outlets first,
        take(pool, top)                                                                     # regional ones too
        return picked
    except Exception as e:
        print(f"  rss: {conflict.get('name')}: skipped ({e})")
        return []


def _place_regexes(places):
    """canonical name -> compiled case-sensitive regex over its name and aliases."""
    out = {}
    for name, aliases in places.items():
        forms = sorted({name, *aliases}, key=len, reverse=True)
        out[name] = re.compile(r"(?<![\w-])(?:" + "|".join(re.escape(f) for f in forms) + r")(?![\w])")
    return out


def _known_as(place, haystacks):
    """The tracked / reference conflict whose name, parties or keywords mention this place, else None."""
    pat = re.compile(r"(?<![\w-])" + re.escape(place) + r"(?![\w])", re.I)
    for label, text in haystacks:
        if pat.search(text):
            return label
    return None


def world_scan(feeds, conflicts, keyword_table, places_cfg, previous=None, today=None):
    """Where in the world do the feeds report fighting? Not limited to the conflicts on the map.

    Every recent feed item that uses fighting words (WAR_CORE) and names a place is filed under that place. Each place
    is marked: 'tracked' (a live conflict covers it), 'reference' (a War WATCH reference entry covers it) or 'new'
    (on neither list: a possible new or escalating war). 'rising' = clearly more reports than the previous run.
    This is a lead list for a human, built from headlines only; it never changes the map by itself.
    Returns a dict ready to save as data/radar.json (never raises)."""
    try:
        s = feeds.settings
        today = today or feeds.now
        cutoff = today - timedelta(days=s.get("max_age_days", 7))
        places = places_cfg.get("places", {})
        actors = set(places_cfg.get("actors", []))
        regs = _place_regexes(places)
        live = [c for c in conflicts if c.get("live", True) is not False]
        ref = [c for c in conflicts if c.get("live", True) is False]
        hay_live = [(c["name"], " ".join([c.get("name", ""), str(c.get("who", "")), " ".join(keywords_for(c, keyword_table))])) for c in live]
        hay_ref = [(c["name"], c.get("name", "")) for c in ref]      # by NAME only: a party named in 'who' is not the place
        pool, seen_links = [], set()
        for it in feeds.static_items() + feeds.world_search_items():
            if it["link"] in seen_links or not it["published"] or not (cutoff <= it["published"] <= today + timedelta(hours=2)):
                continue
            seen_links.add(it["link"])
            if it.get("src_url") and it["outlet"]["domain"] not in it["src_url"]:
                continue
            if not WAR_CORE.search(f"{it['title']} {it['summary']}") or off_topic(it):
                continue
            k = report_kind(it)
            if k in ("fighting", "military"):            # statements, votes and accidents do not count
                pool.append(dict(it, kind=k))
        by_place = {}
        for it in pool:
            title_text = it["title"]
            found = [n for n, rg in regs.items() if rg.search(title_text)]
            non_actor = [n for n in found if n not in actors]
            for n in (non_actor or found):
                by_place.setdefault(n, []).append(it)
        prev = {p["place"]: p.get("items", 0) for p in (previous or {}).get("places", []) if isinstance(p, dict)}
        rows = []
        for n, its in by_place.items():
            if n in actors:
                continue        # a party, not a place: what it does is filed under the place it acts on
            outlets = {i["outlet"]["name"] for i in its}
            tracked = _known_as(n, hay_live)
            refd = None if tracked else _known_as(n, hay_ref)
            status = "tracked" if tracked else "reference" if refd else "new"
            need_items = s.get("radar_min_items_new", 3) if status == "new" else s.get("radar_min_items_known", 2)
            if len(its) < need_items or (status == "new" and len(outlets) < s.get("radar_min_outlets_new", 2)):
                continue
            its.sort(key=lambda i: i["published"], reverse=True)
            its.sort(key=lambda i: i["kind"] != "fighting")          # fighting headlines first (newest first within)
            before = prev.get(n, 0)
            rows.append({"place": n, "status": status, "conflict": tracked or refd, "items": len(its), "outlets": len(outlets),
                         "fighting": sum(1 for i in its if i["kind"] == "fighting"),
                         "rising": bool(before and len(its) >= 4 and len(its) >= before * 1.5),
                         "newest": max(i["published"] for i in its).date().isoformat(),
                         "headlines": [{"title": as_result(i)["title"][:140], "outlet": i["outlet"]["name"], "url": i["link"],
                                        "date": i["published"].date().isoformat()} for i in its[:3]]})
        evidence = {r["place"]: [as_result(i) for i in by_place[r["place"]]] for r in rows if r["status"] == "new"}
        order = {"new": 0, "reference": 1, "tracked": 2}
        rows.sort(key=lambda r: (order[r["status"]], -r["fighting"], -r["outlets"], -r["items"]))
        failed = sorted(u for u, st in getattr(feeds, "status", {}).items() if st.startswith("ERROR"))
        return {"updated": today.isoformat(timespec="seconds"), "window_days": s.get("max_age_days", 7),
                "feeds_ok": len(getattr(feeds, "status", {})) - len(failed), "feeds_failed": failed,
                "reports_read": len(seen_links),
                "note": "Headlines from news feeds only; unverified. A lead list, not part of the map.",
                "places": rows[:s.get("radar_max_places", 25)],
                "_evidence": evidence}      # in-memory only (the full feed items behind 'new' places); never saved
    except Exception as e:
        print(f"  radar: skipped ({e})")
        return {"updated": None, "places": []}


def check():
    cfg, table = load_json(FEEDS_FILE), load_json(KEYWORDS_FILE)
    conflicts = load_json(os.path.join(HERE, "..", "data", "conflicts.json"))
    conflicts = conflicts["conflicts"] if isinstance(conflicts, dict) else conflicts
    live = [c for c in conflicts if c.get("live", True) is not False]
    feeds = Feeds(cfg)
    rows = {}
    for c in live:
        rows[c["name"]] = items_for(c, feeds, table)
    items = feeds.static_items()
    print(f"{'status':<40}feed")
    for url, st in feeds.status.items():
        print(f"{st:<40}{url[:110]}")
    newest = max((i["published"] for i in items if i["published"]), default=None)
    print(f"\nstatic feed items read: {len(items)}; newest: {newest}")
    print("\nWhat each conflict would receive (headline | outlet | date):")
    for name, got in rows.items():
        print(f"- {name}: {len(got)} item(s)")
        for g in got:
            print(f"    {g['outlet']:<20}{g['published_date'][:16]}  {g['title'][:95]}")
    radar = world_scan(feeds, conflicts, table, load_json(PLACES_FILE))
    print("\nWorld scan (fighting reported anywhere, not only on the map): place | status | reports | outlets")
    for r in radar["places"]:
        print(f"- {r['place']:<18}{r['status']:<10}{r['items']:>3} reports, {r['outlets']} outlet(s){'  RISING' if r['rising'] else ''}"
              f"{'  (' + r['conflict'] + ')' if r['conflict'] else ''}")
        for h in r["headlines"][:2]:
            print(f"      {h['outlet']:<16}{h['date']}  {h['title'][:90]}")
    dead = [u for u, st in feeds.status.items() if st.startswith("ERROR")]
    print("\nFeeds that FAILED: " + (", ".join(dead) if dead else "none"))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "check":
        check()
    else:
        print(__doc__)
