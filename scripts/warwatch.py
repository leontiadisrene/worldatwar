#!/usr/bin/env python3
"""War WATCH (warwatch.ch) reference layer, schema 2.

War WATCH is the Geneva Academy's database that CLASSIFIES armed conflicts under international humanitarian
law (international / non-international armed conflict, military occupation), names the parties and gives a
reviewed legal background. It is NOT a news feed: it is the reference for classification, parties, start dates
and background, and NEVER the source of "what happened today" (the newest Tier 1 reports decide the current state).

What it reads, with no URL ever pasted by hand:
  * the site's own public REST data (all-map-data, map-data/<year>, timeline-range): every situation and its URL;
  * the sitemap: version pages the data does not list (e.g. ...-and-ukraine-2023-07-01);
  * every page's own "other versions" links;
  * on each page, every tab (Snapshot / Classification / Civilian harm) with its OWN "last updated" date.
All versions of one situation are grouped into a "lineage"; the newest version is the current one, older ones
are kept as history (they show reclassifications).

Licence: CC BY 4.0. The UI shows the credit, the link and the retrieval date.

Two halves, kept separate on purpose:
  FETCH  (python scripts/warwatch.py [--probe])   weekly workflow, writes data/warwatch.json
  APPLY  (warwatch.apply(...))                    called by update.py, the ONLY writer of the `reference`
                                                  object in data/conflicts.json and of source:"warwatch" history

Fail-static everywhere: if the site is unreachable, blocks us, or its structure is not what this parser
expects, nothing is written and the last good data/warwatch.json stays in use.

The live structure was only inspected through a summarising fetcher while this was written (the build sandbox
cannot reach warwatch.ch), so the parsers are schema-tolerant and `--probe` prints exactly what they see.
"""
import copy
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
import urllib.robotparser
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import requests

BASE = "https://warwatch.ch"
UA = "worldatwar-reference-bot/1.0 (+https://github.com/leontiadisrene/worldatwar; credits War WATCH, CC BY 4.0)"
PARSER_VERSION = 2
SCHEMA_VERSION = 2
DEFAULT_DELAY = 10.0             # robots.txt says Crawl-delay: 10; the larger of the two is used
OUT_PATH = "data/warwatch.json"
MAP_PATH = "config/warwatch_map.json"

SIMILARITY_THRESHOLD = 0.67      # overlap coefficient needed to call two events "the same"
MIN_SHARED_TOKENS = 4            # ...and at least this many shared meaningful words
DATE_WINDOW_DAYS = 3             # ...and dates within this many days

SOURCE_NAME = "Geneva Academy of International Humanitarian Law and Human Rights"
PRODUCT = "War WATCH"
LICENCE = "CC BY 4.0"
LICENCE_URL = "https://creativecommons.org/licenses/by/4.0/"

IAC_LABEL = "International armed conflict"
NIAC_LABEL = "Non-international armed conflict"
OCC_LABEL = "Military occupation"
TYPE_LABELS = {
    "iac": IAC_LABEL,
    "niac": NIAC_LABEL,
    "military-occupation": OCC_LABEL,
    "military_occupation": OCC_LABEL,
    "occupation": OCC_LABEL,
}

# --------------------------------------------------------------------------- text helpers

def clean_ws(s):
    return re.sub(r"\s+", " ", s or "").strip()


def norm_text(s):
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(ch for ch in s if not unicodedata.combining(ch)).lower()


def words(s):
    return re.findall(r"[a-z0-9]+", norm_text(s))


def term_matches(term, ws):
    """Single word: prefix match on any word ('palestin' matches 'palestinian', 'mali' does NOT
    match 'somalia'). Several words: phrase match."""
    t = words(term)
    if not t:
        return False
    if len(t) == 1:
        return any(w.startswith(t[0]) for w in ws)
    return (" " + " ".join(t) + " ") in (" " + " ".join(ws) + " ")


def situation_matches(rule, sit):
    """rule = {"match": [[term, ...], ...], "exclude": [term, ...]}.
    Alternatives in "match" are OR-ed; the terms inside one alternative must ALL be present
    in the situation's title / url slug / conflict titles."""
    if not isinstance(rule, dict):
        return False
    hay = [sit.get("title") or "", sit.get("slug") or ""]
    for c in sit.get("conflicts") or []:
        hay.append(c.get("title") or "")
    ws = words(" ".join(hay))
    if any(term_matches(x, ws) for x in rule.get("exclude") or []):
        return False
    for alt in rule.get("match") or []:
        if alt and all(term_matches(t, ws) for t in alt):
            return True
    return False


# --------------------------------------------------------------------------- dates

_MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"], 1)}
for _k, _v in list(_MONTHS.items()):
    _MONTHS[_k[:3]] = _v
_MONTHS["sept"] = 9

_DMY = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?,?\s+((?:19|20)\d{2})\b")
_MDY = re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+((?:19|20)\d{2})\b")
_ISO = re.compile(r"\b((?:19|20)\d{2})-(\d{2})-(\d{2})\b")
_DOT = re.compile(r"\b(\d{1,2})\.(\d{1,2})\.((?:19|20)\d{2})\b")


def find_date(text):
    """First day-precise date in text -> (date, start, end) or None. Month-only dates are ignored."""
    best = None

    def consider(m, y, mo, d):
        nonlocal best
        try:
            dt = date(int(y), int(mo), int(d))
        except (ValueError, TypeError):
            return
        if best is None or m.start() < best[1]:
            best = (dt, m.start(), m.end())

    for m in _DMY.finditer(text or ""):
        mo = _MONTHS.get(m.group(2).lower())
        if mo:
            consider(m, m.group(3), mo, m.group(1))
            break
    for m in _MDY.finditer(text or ""):
        mo = _MONTHS.get(m.group(1).lower())
        if mo:
            consider(m, m.group(3), mo, m.group(2))
            break
    for m in _ISO.finditer(text or ""):
        consider(m, m.group(1), m.group(2), m.group(3))
        break
    for m in _DOT.finditer(text or ""):
        consider(m, m.group(3), m.group(2), m.group(1))
        break
    return best


# --------------------------------------------------------------------------- HTML -> text blocks

_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
_SKIP = {"script", "style", "noscript", "nav", "footer", "form", "svg", "template", "button", "select"}
_BOUNDARY = _HEADINGS | {"p", "li", "ul", "ol", "tr", "td", "th", "div", "section", "article", "main",
                         "br", "details", "summary", "blockquote", "table", "figure", "figcaption"}


class _Blocks(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks, self.main_blocks = [], []
        self.title = ""
        self.links = []                 # every URL-like href / option value / data-url on the page, in order
        self._skip = 0
        self._main = 0
        self._buf = []
        self._tag = "p"
        self._in_title = False
        self._title_done = False

    def _flush(self):
        t = clean_ws(" ".join(self._buf))
        if t:
            self.blocks.append((self._tag, t))
            if self._main:
                self.main_blocks.append((self._tag, t))
        self._buf = []
        self._tag = "p"

    def _collect_links(self, tag, attrs):
        """'Other versions' may be a list of <a>, a <select> of <option>, or buttons with data attributes: take
        all of them, before the skip rules below drop <select>/<button> from the text."""
        a = dict(attrs)
        cands = []
        if tag == "a":
            cands.append(a.get("href"))
        if tag == "option":
            cands.append(a.get("value"))
        for k in ("data-url", "data-href", "data-permalink", "data-link"):
            cands.append(a.get(k))
        for v in cands:
            v = (v or "").strip()
            if v and not v.startswith(("#", "javascript:", "mailto:", "tel:")) and v not in self.links:
                self.links.append(v)

    def handle_starttag(self, tag, attrs):
        self._collect_links(tag, attrs)
        if tag == "title" and not self._title_done:
            self._in_title = True
        if tag in _SKIP:
            self._skip += 1
            return
        if tag in _BOUNDARY:
            self._flush()
            if tag in _HEADINGS:
                self._tag = tag
            if tag in ("main", "article"):
                self._main += 1

    def handle_endtag(self, tag):
        if tag == "title":
            if self._in_title:
                self._title_done = True
            self._in_title = False
        if tag in _SKIP:
            self._skip = max(0, self._skip - 1)
            return
        if tag in _BOUNDARY:
            self._flush()
            if tag in ("main", "article"):
                self._main = max(0, self._main - 1)

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        elif not self._skip:
            self._buf.append(data)

    def close(self):
        super().close()
        self._flush()


_LAST_UPD = re.compile(r"last\s+updated\s+on\s*:?\s*(.{0,40})", re.I)
_FOOTNOTE = re.compile(r"\[\d+(?:\s*[,–-]\s*\d+)*\]")
_GLUED_NOTE = re.compile(r"(?<=[a-z][.,;])\d{1,3}\b")
_ABBREV_END = re.compile(r"(?:\b[A-Z]\.|\b(?:Mr|Mrs|Ms|Dr|St|No|Nos|vs|etc|Art|Arts|para|paras|Gen|Col|Lt|Sgt|Inc|Ltd|Co)\.|U\.S\.|U\.K\.|U\.N\.)$")


def clean_note_marks(s):
    return clean_ws(_GLUED_NOTE.sub("", _FOOTNOTE.sub("", s or "")))


def split_sentences(text):
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z\[“\"'(])", text or "")
    out = []
    for p in parts:
        if out and _ABBREV_END.search(out[-1]):
            out[-1] += " " + p
        else:
            out.append(p)
    return out


def _cut(text, limit):
    text = clean_ws(text)
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0].rstrip(",;:- ")
    return cut + "…"


def extract_events(sections, today):
    """Sentences that START with a day-precise date ('On 24 February 2022, ...', 'From 30 September 2022, ...',
    'Beginning 6 August 2024, ...'). Anything else is left alone: a status ('Since 2014 ...', 'As of ...') or a
    month-only date cannot be placed on a calendar day."""
    events, seen = [], set()
    for sec in sections:
        for para in sec["paras"]:
            for s in split_sentences(clean_note_marks(para)):
                f = find_date(s)
                if not f:
                    continue
                dt, a, b = f
                if norm_text(s[:a]).strip() not in ("", "on", "from", "beginning", "starting"):
                    continue
                rest = s[b:].lstrip(" ,:;–—-").strip()
                if not (25 <= len(rest) <= 600) or re.search(r"https?://|©", rest):
                    continue
                if not (1990 <= dt.year <= today.year) or dt > today:
                    continue
                rest = rest[0].upper() + rest[1:]
                key = (dt.isoformat(), norm_text(rest)[:60])
                if key in seen:
                    continue
                seen.add(key)
                events.append({"date": dt.isoformat(), "text": rest, "heading": sec["heading"][:80]})
    events.sort(key=lambda e: e["date"], reverse=True)
    return events[:400]


_BG_PRIORITY = [r"historical background", r"background", r"at a glance", r"the armed conflict", r"overview"]


def pick_background(sections, limit=1200):
    for pat in _BG_PRIORITY:
        for i, sec in enumerate(sections):
            if sec["heading"] and re.search(pat, sec["heading"], re.I):
                paras = [p for p in sec["paras"]]
                j = i + 1
                while j < len(sections) and sections[j]["level"] > sec["level"]:
                    paras += sections[j]["paras"]
                    j += 1
                paras = [clean_note_marks(p) for p in paras if len(p) >= 40 and not _LAST_UPD.search(p)]
                if paras:
                    return _cut(" ".join(paras), limit)
    return None


_TAB_WORDS = (("snapshot", re.compile(r"snapshot|at a glance", re.I)),
              ("classification", re.compile(r"classification", re.I)),
              ("civilian_harm", re.compile(r"civilian harm|violations?|protection of civilians", re.I)))


def _tab_of(headings_before):
    """Which tab a 'last updated' line belongs to: the nearest preceding heading that names a tab."""
    for h in reversed(headings_before[-8:]):
        for tab, rx in _TAB_WORDS:
            if rx.search(h):
                return tab
    return "page"


def version_links_of(links):
    """Situation main-page URLs among the page's links (own host only, /situations/<slug>/ and nothing deeper)."""
    out = []
    for raw in links or []:
        try:
            u = urljoin(BASE + "/", raw)
            pu = urlparse(u)
        except ValueError:
            continue
        if pu.hostname not in ("warwatch.ch", "www.warwatch.ch"):
            continue
        parts = [x for x in pu.path.split("/") if x]
        if len(parts) == 2 and parts[0] == "situations":
            u = f"https://{pu.hostname}/situations/{parts[1]}/"
            if u not in out:
                out.append(u)
    return out


def parse_page(html, today=None, keep_sections=False):
    """-> {title, updated, updated_tabs, updated_marks, background, glance, headings, events, version_links, blocks}.
    `updated` is the newest 'This version was last updated on: <date>' on the page; `updated_tabs` the newest one per
    tab (snapshot / classification / civilian_harm / page): War WATCH dates each tab separately. updated None means the
    page does not look like a War WATCH article (so no events are ever taken from it)."""
    today = today or datetime.now(timezone.utc).date()
    p = _Blocks()
    p.feed(html or "")
    p.close()
    # Prefer the <main>/<article> text, but only when it really is the page body (a small <article> card
    # elsewhere on the page must not hide the rest).
    blocks = p.main_blocks if len(p.main_blocks) >= max(5, len(p.blocks) // 2) else p.blocks

    marks, heads = [], []
    for i, (tag, text) in enumerate(p.blocks):
        if tag in _HEADINGS:
            heads.append(text)
        m = _LAST_UPD.search(text)
        if not m:
            continue
        tail = m.group(1)
        if not find_date(tail) and i + 1 < len(p.blocks):
            tail = p.blocks[i + 1][1][:40]
        f = find_date(tail)
        if f and f[0] <= today:
            marks.append({"date": f[0].isoformat(), "tab": _tab_of(heads)})
    tabs = {}
    for mk in marks:
        if mk["date"] > tabs.get(mk["tab"], ""):
            tabs[mk["tab"]] = mk["date"]

    sections, cur = [], {"heading": "", "level": 0, "paras": []}
    for tag, text in blocks:
        if tag in _HEADINGS:
            sections.append(cur)
            cur = {"heading": text, "level": int(tag[1]), "paras": []}
        else:
            cur["paras"].append(text)
    sections.append(cur)
    sections = [s for s in sections if s["heading"] or s["paras"]]

    page = {
        "title": clean_ws(p.title)[:200],
        "updated": max(m["date"] for m in marks) if marks else None,
        "updated_tabs": tabs or None,
        "updated_marks": marks[:12],
        "background": pick_background(sections),
        "glance": pick_glance(sections),
        "headings": [s["heading"] for s in sections if s["heading"]][:60],
        "events": [],
        "version_links": version_links_of(p.links)[:40],
        "blocks": len(blocks),
    }
    if page["updated"]:
        page["events"] = extract_events(sections, today)
    if keep_sections:
        page["_sections"] = sections
    return page


def pick_glance(sections, limit=700):
    """The Snapshot / 'at a glance' text (a short summary at the top of the page), if the page has one."""
    for i, sec in enumerate(sections):
        if sec["heading"] and re.search(r"snapshot|at a glance", sec["heading"], re.I):
            paras = list(sec["paras"])
            j = i + 1
            while j < len(sections) and sections[j]["level"] > sec["level"]:
                paras += sections[j]["paras"]
                j += 1
            paras = [clean_note_marks(x) for x in paras if len(x) >= 40 and not _LAST_UPD.search(x)]
            if paras:
                return _cut(" ".join(paras), limit)
    return None


# --------------------------------------------------------------------------- polite HTTP

class FetchError(Exception):
    def __init__(self, kind, msg):
        super().__init__(msg)
        self.kind = kind          # blocked | http | network | robots | format


class Fetcher:
    def __init__(self, session=None, delay=DEFAULT_DELAY, sleep=time.sleep, clock=time.monotonic, log=print):
        self.s = session or requests.Session()
        self.s.headers.update({"User-Agent": UA})
        self.delay, self.sleep, self.clock, self.log = delay, sleep, clock, log
        self._last = None
        self.robots = None
        self.count = 0

    def _raw(self, url, accept):
        if self._last is not None:
            gap = self.delay - (self.clock() - self._last)
            if gap > 0:
                self.sleep(gap)
        self.count += 1
        try:
            r = self.s.get(url, timeout=60, headers={"Accept": accept})
        except requests.RequestException as e:
            self._last = self.clock()
            raise FetchError("network", f"{url}: {e}")
        self._last = self.clock()
        return r

    def _raw_retry(self, url, accept, tries=3):
        """A dropped connection ('Remote end closed connection') is usually transient: try again a little later."""
        for i in range(tries):
            try:
                return self._raw(url, accept)
            except FetchError as e:
                if e.kind != "network" or i == tries - 1:
                    raise
                self.log(f"  network error on {url} (try {i + 1} of {tries}); waiting before the next try")
                self.sleep(8 * (i + 1))

    def load_robots(self):
        try:
            r = self._raw(BASE + "/robots.txt", "text/plain")
        except FetchError as e:
            self.log(f"robots.txt not readable ({e}); continuing with the default {self.delay:.0f}s delay")
            return
        if r.status_code != 200:
            self.log(f"robots.txt HTTP {r.status_code}; continuing with the default {self.delay:.0f}s delay")
            return
        rp = urllib.robotparser.RobotFileParser()
        rp.parse(r.text.splitlines())
        self.robots = rp
        cd = rp.crawl_delay(UA) or rp.crawl_delay("*")
        if cd:
            self.delay = max(self.delay, float(cd))
        self.log(f"robots.txt read; crawl delay {self.delay:.0f}s")

    def get(self, url, expect="html"):
        if self.robots is not None and not self.robots.can_fetch(UA, url):
            raise FetchError("robots", f"{url} is disallowed by robots.txt")
        accept = "application/json" if expect == "json" else "text/html,application/xhtml+xml,application/xml"
        r = self._raw_retry(url, accept)
        if r.status_code in (500, 502, 504):          # one polite retry
            r = self._raw_retry(url, accept)
        head = (r.text or "")[:3000].lower()
        if r.status_code in (403, 429, 503) or "wordfence" in head or "access to this site has been limited" in head:
            raise FetchError("blocked", f"{url}: HTTP {r.status_code} (site firewall / rate limit)")
        if r.status_code >= 400:
            raise FetchError("http", f"{url}: HTTP {r.status_code}")
        if expect == "json":
            try:
                return r.json()
            except ValueError:
                raise FetchError("format", f"{url}: expected JSON, got {(r.headers.get('content-type') or '?')[:40]}")
        return r.text



# --------------------------------------------------------------------------- JSON payload -> situations

def _names(v):
    out = []
    for p in v or []:
        n = p.get("name") if isinstance(p, dict) else p
        if isinstance(n, str) and n.strip():
            out.append(n.strip())
    return out


def norm_conflict(c):
    types = []
    for t in c.get("types") or []:
        t = str(t).strip()
        if t:
            types.append(TYPE_LABELS.get(t.lower(), t.replace("-", " ").replace("_", " ").capitalize()))
    return {
        "id": str(c.get("id") or ""),
        "title": clean_ws(c.get("short_title") or c.get("title") or ""),
        "types": types,
        "state_parties": _names(c.get("state_parties")),
        "non_state_parties": _names(c.get("non_state_parties")),
        "coalitions": _names(c.get("coalitions")),
        "ended": bool(c.get("is_ended")),
        "future": bool(c.get("is_future")),
        "start_label": clean_ws(str(c.get("status_start_label") or "")),
        "end_label": clean_ws(str(c.get("status_end_label") or "")),
    }


_VDATE_TITLE = re.compile(r"\s*\((\d{4}-\d{2}-\d{2})\)\s*$")
_VDATE_SLUG = re.compile(r"-(\d{4}-\d{2}-\d{2})$")


def _valid_iso(s):
    try:
        return date.fromisoformat(s).isoformat()
    except (ValueError, TypeError):
        return None


def version_date(title, slug):
    """A version's own date: '(2026-11-03)' at the end of its title, or '-2023-07-01' at the end of its URL slug."""
    m = _VDATE_TITLE.search(title or "") or _VDATE_SLUG.search(slug or "")
    return _valid_iso(m.group(1)) if m else None


def strip_vdate(title):
    return _VDATE_TITLE.sub("", title or "").strip()


def norm_slug(slug):
    """Same situation, different version: 'armed-conflicts-in-iraq-2023-07-01' and 'armed-conflicts-in-iraq-2'
    (WordPress adds -2 when a slug is taken) both become 'armed-conflicts-in-iraq'."""
    s = _VDATE_SLUG.sub("", slug or "")
    return re.sub(r"-\d{1,2}$", "", s)


def _slug_of(url):
    parts = [x for x in urlparse(url or "").path.split("/") if x]
    return parts[-1] if parts else ""


def norm_country_code(code):
    """War WATCH keys its map data by numeric ISO country code; '51' and '051' must be the same country."""
    c = str(code).strip()
    return c.zfill(3) if c.isdigit() else c


def find_situations(payload):
    """Walk any JSON and collect dicts that look like situations (a title plus a list of conflicts). Also records
    the numeric country codes a situation is listed under (War WATCH's map data is keyed by them)."""
    found = {}

    def walk(o, country=None):
        if isinstance(o, dict):
            if isinstance(o.get("title"), str) and isinstance(o.get("conflicts"), list) and (o.get("url") or o.get("id")):
                url = str(o.get("url") or "")
                key = str(o.get("id") or url)
                sit = found.get(key)
                if sit is None:
                    title = clean_ws(o["title"])
                    sit = found[key] = {
                        "id": key, "title": title, "url": url, "slug": _slug_of(url),
                        "lineage": str(o.get("lineage_root_id") or ""), "countries": [],
                        "violations": bool(o.get("violations")), "forthcoming": bool(o.get("forthcoming")),
                        "conflicts": [norm_conflict(c) for c in o["conflicts"] if isinstance(c, dict)],
                    }
                    sit["version_date"] = version_date(title, sit["slug"])
                if country and country not in sit["countries"]:
                    sit["countries"].append(country)
            for k, v in o.items():
                if k == "countries_data" and isinstance(v, dict):
                    for code, sub in v.items():
                        walk(sub, norm_country_code(code))
                else:
                    walk(v, country)
        elif isinstance(o, list):
            for v in o:
                walk(v, country)

    walk(payload)
    for s in found.values():
        s["countries"].sort()
    return found


def parse_sitemap(xml):
    """{url: lastmod} from a sitemap. (lastmod is NOT trusted for change detection: War WATCH's sitemap said
    2025-12-15 for a page whose own text says it was updated on 4 November 2026.)"""
    out = {}
    for m in re.finditer(r"<url>(.*?)</url>", xml or "", re.S):
        loc = re.search(r"<loc>\s*([^<\s]+)\s*</loc>", m.group(1))
        mod = re.search(r"<lastmod>\s*([^<\s]+)\s*</lastmod>", m.group(1))
        if loc:
            out[loc.group(1)] = mod.group(1) if mod else None
    return out


def main_situation_urls(urls):
    """Situation main pages only (not /classification/ or /violations/ sub-pages)."""
    out = []
    for u in urls:
        p = [x for x in urlparse(u).path.split("/") if x]
        if len(p) == 2 and p[0] == "situations":
            out.append(u if u.endswith("/") else u + "/")
    return out


# --------------------------------------------------------------------------- lineages (a situation and all its versions)

def _num(x):
    return int(x) if str(x).isdigit() else -1


def group_lineages(sits):
    """Group situation objects that are versions of the same situation. Three independent links, any one is enough:
    same lineage_root_id; the same conflict id (only if their countries agree); the same normalised URL slug."""
    parent = {sid: sid for sid in sits}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    by = {}
    for sid, s in sits.items():
        if s.get("lineage"):
            by.setdefault(("lin", s["lineage"]), []).append(sid)
        if not s.get("lineage") or s["lineage"] == str(sid):
            by.setdefault(("lin", str(sid)), []).append(sid)       # a root version's own id is its lineage id
        ns = norm_slug(s.get("slug"))
        if ns:
            by.setdefault(("slug", ns), []).append(sid)
        for c in s.get("conflicts") or []:
            if c.get("id"):
                by.setdefault(("conf", c["id"]), []).append(sid)
    for (kind, _), ids in by.items():
        if len(ids) < 2:
            continue
        for other in ids[1:]:
            if kind == "conf":
                a, b = set(sits[ids[0]]["countries"]), set(sits[other]["countries"])
                if a and b and a != b:
                    continue
            union(ids[0], other)
    groups = {}
    for sid in sits:
        groups.setdefault(find(sid), []).append(sid)
    out = {}
    for ids in groups.values():
        nums = [_num(i) for i in ids] + [_num(sits[i].get("lineage")) for i in ids]
        nums = [n for n in nums if n >= 0]
        key = str(min(nums)) if nums else sorted(ids)[0]
        out[key] = [sits[i] for i in sorted(ids, key=lambda i: (_num(i), i))]
    return out


def pick_latest(members, latest_ids):
    pool = [m for m in members if m["id"] in latest_ids] or members
    return max(pool, key=lambda m: (m.get("version_date") or "", _num(m["id"])))


def make_lineage(key, members, latest_ids):
    latest = pick_latest(members, latest_ids)
    versions = {}
    for m in members:
        versions[m["id"]] = {"id": m["id"], "title": m["title"], "url": m["url"], "version_date": m.get("version_date"),
                             "latest": m["id"] == latest["id"], "conflicts": m["conflicts"], "page": None}
    countries = sorted({c for m in members for c in m["countries"]})
    lin = {"key": key, "title": strip_vdate(latest["title"]), "slug": norm_slug(latest["slug"]), "countries": countries,
           "violations": bool(latest.get("violations")), "forthcoming": bool(latest.get("forthcoming")),
           "latest": latest["id"], "versions": versions, "events": [], "timeline": [], "glance": None}
    lin["fingerprint"] = fingerprint(lin)
    return lin


def fingerprint(lin):
    """What the JSON data says about a lineage (not its page text): lets a refresh skip pages whose data did not change."""
    raw = json.dumps([lin["latest"], sorted(lin["versions"]), bool(lin.get("violations")),
                      [[c["id"], sorted(c["types"]), c["ended"], c["future"], c["end_label"]]
                       for v in sorted(lin["versions"]) for c in lin["versions"][v]["conflicts"]]], sort_keys=True)
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def lineage_as_sit(lin):
    lv = lin["versions"].get(lin["latest"]) or {}
    return {"title": lin["title"], "slug": lin["slug"], "conflicts": lv.get("conflicts") or []}


def latest_version(lin):
    return lin["versions"].get(lin["latest"]) or next(iter(lin["versions"].values()), {})


# --------------------------------------------------------------------------- discovery

def _abs(url):
    return url if str(url).startswith("http") else urljoin(BASE, url)


def _host_ok(url):
    return urlparse(url).hostname in ("warwatch.ch", "www.warwatch.ch")


def discover(f, log=print):
    """-> (situations by id, ids of the latest versions, year range). The newest version of every situation comes
    from all-map-data; older versions come from map-data/<year> for every year of the timeline and from the sitemap."""
    sits, latest = {}, {}
    min_year = max_year = datetime.now(timezone.utc).year
    try:
        rng = f.get(BASE + "/wp-json/warwatch/v1/timeline-range", "json") or {}
        if re.match(r"\d{4}", str(rng.get("min_date") or "")):
            min_year = int(str(rng["min_date"])[:4])
        if re.match(r"\d{4}", str(rng.get("max_date") or "")):
            max_year = int(str(rng["max_date"])[:4])
    except FetchError as e:
        if e.kind in ("blocked", "robots"):
            raise
        min_year = max_year - 3                       # unknown range: look at the last four years, a missing year is just skipped
        log(f"timeline-range not usable ({e}); using the last four years ({min_year}-{max_year})")
    try:
        latest = find_situations(f.get(BASE + "/wp-json/warwatch/v1/all-map-data", "json"))
        log(f"all-map-data: {len(latest)} situation(s)")
    except FetchError as e:
        if e.kind in ("blocked", "robots"):
            raise
        log(f"all-map-data not usable ({e}); falling back to map-data/<year>")
    for s in latest.values():
        sits[s["id"]] = s
    for y in range(max_year, min_year - 1, -1):
        try:
            got = find_situations(f.get(f"{BASE}/wp-json/warwatch/v1/map-data/{y}", "json"))
        except FetchError as e:
            if e.kind in ("blocked", "robots"):
                raise
            log(f"map-data/{y} not usable ({e})")
            continue
        new = 0
        for sid, s in got.items():
            if sid in sits:
                for c in s["countries"]:
                    if c not in sits[sid]["countries"]:
                        sits[sid]["countries"].append(c)
            else:
                sits[sid] = s
                new += 1
            if not latest and y == max_year:
                latest[sid] = sits[sid]
        log(f"map-data/{y}: {len(got)} situation(s), {new} not seen before")
    if not sits:
        raise FetchError("format", "no situations found in all-map-data or map-data (the JSON structure has probably changed)")
    try:                                          # extra version URLs that only the sitemap knows
        urls = main_situation_urls(parse_sitemap(f.get(BASE + "/sitemap.xml", "xml")))
        known = {u.rstrip("/") for s in sits.values() for u in [_abs(s["url"])] if s["url"]}
        added = 0
        for u in urls:
            if u.rstrip("/") not in known:
                slug = _slug_of(u)
                sid = "url:" + slug
                sits[sid] = {"id": sid, "title": slug.replace("-", " "), "url": u, "slug": slug, "lineage": "", "countries": [],
                             "violations": False, "forthcoming": False, "conflicts": [], "version_date": version_date("", slug), "stub": True}
                added += 1
        log(f"sitemap: {len(urls)} situation page(s), {added} version page(s) not in the data")
    except FetchError as e:
        if e.kind in ("blocked", "robots"):
            raise
        log(f"sitemap not used ({e})")
    for s in sits.values():
        s["countries"].sort()
    return sits, set(latest), (min_year, max_year)


# --------------------------------------------------------------------------- pages

_CLASS_HEAD = re.compile(r"classification|historical background|key developments", re.I)


def fetch_page(f, url, today):
    html = f.get(url, "html")
    page = parse_page(html, today, keep_sections=True)
    if not any(_CLASS_HEAD.search(h) for h in page["headings"]):          # tabs may be separate pages
        try:
            page = parse_page(html + "\n" + f.get(url.rstrip("/") + "/classification/", "html"), today, keep_sections=True)
            page["subpage"] = True
        except FetchError as e:
            if e.kind in ("blocked", "robots"):
                raise
    page["fetched"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    page["parser"] = PARSER_VERSION
    return page


def crawl_lineage(f, lin, prev_lin, today, log=print, judge=None, max_versions=10):
    """Fetch the page of every version of one lineage (following 'other versions' links that lead to the same
    situation), then derive the lineage's events, timeline and 'at a glance' text. Returns a list of failures."""
    import warwatch_timeline as tl
    failed, versions = [], lin["versions"]
    seen = {_abs(v["url"]).rstrip("/") for v in versions.values()}
    queue = sorted(versions, key=lambda i: (not versions[i]["latest"], i))
    n = 0
    while n < len(queue):
        vid = queue[n]
        n += 1
        rec = versions[vid]
        url = _abs(rec["url"])
        if not _host_ok(url):
            failed.append(f"{rec['title']}: unexpected host")
            continue
        try:
            page = fetch_page(f, url, today)
        except FetchError as e:
            if e.kind in ("blocked", "robots"):
                raise
            failed.append(f"{rec['title']} ({vid}): {e}")
            log(f"  page failed ({e.kind}): {e}")
            old = ((prev_lin or {}).get("versions", {}).get(vid) or {}).get("page")
            if old:
                rec["page"] = old
            continue
        rec["page"] = page
        for link in page.get("version_links") or []:
            ln = link.rstrip("/")
            if ln in seen or len(versions) >= max_versions or norm_slug(_slug_of(link)) != lin["slug"]:
                continue
            seen.add(ln)
            sid = "url:" + _slug_of(link)
            versions[sid] = {"id": sid, "title": _slug_of(link).replace("-", " "), "url": link, "version_date": version_date("", _slug_of(link)),
                             "latest": False, "conflicts": [], "page": None}
            queue.append(sid)
    ordered = sorted(versions.values(), key=lambda v: ((v.get("version_date") or (v.get("page") or {}).get("updated") or "9999"), _num(v["id"])))
    sections_list = [v["page"]["_sections"] for v in reversed(ordered) if v.get("page") and v["page"].get("_sections") and v["page"].get("updated")]
    vlist = [{"id": v["id"], "version_date": v.get("version_date"), "updated": (v.get("page") or {}).get("updated"),
              "conflicts": v["conflicts"]} for v in ordered]
    lin["timeline"] = tl.build_timeline(sections_list, vlist, today, judge=judge, log=log) if (sections_list or vlist) else []
    events, seen_ev = [], set()
    for v in sorted(ordered, key=lambda v: (not v["latest"], v["id"])):
        for e in (v.get("page") or {}).get("events") or []:
            key = (e["date"], norm_text(e["text"])[:60])
            if key not in seen_ev:
                seen_ev.add(key)
                events.append(dict(e, version=v["id"]))
    events.sort(key=lambda e: e["date"], reverse=True)
    lin["events"] = events[:120]
    lin["glance"] = (latest_version(lin).get("page") or {}).get("glance")
    for v in versions.values():                                   # keep the file small: no sections, no per-page events
        pg = v.get("page")
        if pg:
            pg.pop("_sections", None)
            pg.pop("events", None)
            pg["headings"] = (pg.get("headings") or [])[:30]
            pg["version_links"] = (pg.get("version_links") or [])[:12]
            pg["updated_marks"] = (pg.get("updated_marks") or [])[:6]
    return failed


# --------------------------------------------------------------------------- FETCH half

def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def write_json_atomic(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)


def wanted_lineages(lineages, rules):
    """Keys of the lineages the mapping config points at (explicit `lineages`, or title/slug `match` rules)."""
    out = {}
    for cid, rule in (rules or {}).items():
        if not isinstance(rule, dict):
            continue
        skip = {str(x) for x in rule.get("exclude_lineages") or []}
        if rule.get("lineages"):
            hit = [k for k in lineages if k in {str(x) for x in rule["lineages"]} and k not in skip]
        else:
            hit = [k for k, lin in lineages.items() if k not in skip and situation_matches(rule, lineage_as_sit(lin))]
        out[cid] = hit
    return out


def _age_days(page, now):
    try:
        return (now - datetime.fromisoformat(page["fetched"])).total_seconds() / 86400
    except (KeyError, TypeError, ValueError):
        return 1e9


def can_reuse(lin, prev_lin, refresh_days, now):
    """A lineage whose JSON data is unchanged and whose pages were read recently is carried over instead of
    re-fetched (the site's crawl delay makes a full crawl take about an hour). Page TEXT can change without the
    JSON changing, so every lineage is re-read at least every `refresh_days` - 1 days."""
    if not prev_lin or prev_lin.get("fingerprint") != lin.get("fingerprint"):
        return False
    for v in prev_lin.get("versions", {}).values():
        pg = v.get("page")
        if not pg or pg.get("parser") != PARSER_VERSION or _age_days(pg, now) >= refresh_days - 1:
            return False
    return bool(prev_lin.get("versions"))


def refresh_days_for(key, mapping, rules, default=7):
    days = [int((rules.get(cid) or {}).get("refresh_days", default)) for cid, ks in mapping.items() if key in ks]
    return min(days) if days else default


def print_overview(lineages, log):
    log(f"All {len(lineages)} situation lineage(s) found (key | versions | latest version | title):")
    for k in sorted(lineages, key=lambda x: (lineages[x]["title"].lower(), x)):
        l = lineages[k]
        lv = latest_version(l)
        kinds = "/".join(sorted({t for c in lv.get("conflicts") or [] for t in c["types"]})) or "?"
        log(f"  {k:>6} | {len(l['versions'])} | {lv.get('version_date') or '-':10} | {l['title']}  [{kinds}]")


def run_fetch(probe=False, fetcher=None, out_path=OUT_PATH, map_path=MAP_PATH, today=None, log=print,
              scope="covered", judge=None, max_versions=10, only=None, limit=None, now=None, prev_path=None):
    """Returns 0 ok, 2 nothing written (blocked / structure changed).
    scope 'covered': only the situations our conflicts map to.  scope 'all': every situation (one-time import).
    only / limit (probe): read the pages of just the lineages whose title contains `only`, at most `limit` of them."""
    now = now or datetime.now(timezone.utc)
    today = today or datetime.now(timezone.utc).date()
    cfg = load_json(map_path, {}) or {}
    rules = cfg.get("conflicts") or {}
    prev = load_json(prev_path or out_path, {}) or {}
    prev_lins = prev.get("lineages") or {}
    f = fetcher or Fetcher(log=log)
    try:
        f.load_robots()
        sits, latest_ids, years = discover(f, log)
        groups = group_lineages(sits)
        lineages = {k: make_lineage(k, m, latest_ids) for k, m in groups.items()}
        log(f"{len(sits)} situation object(s) -> {len(lineages)} situation lineage(s) "
            f"({sum(1 for l in lineages.values() if len(l['versions']) > 1)} with more than one version)")
        mapping = wanted_lineages(lineages, rules)
        log("Mapping (our conflict -> War WATCH situation):")
        for cid, keys in mapping.items():
            note = (rules.get(cid) or {}).get("note")
            log(f"  {cid:14s} -> {[lineages[k]['title'] for k in keys] if keys else 'no match' + (' (' + note + ')' if note else '')}")
        if probe:
            print_overview(lineages, log)
        keys = sorted(lineages) if scope == "all" else sorted({k for ks in mapping.values() for k in ks})
        if only:
            keys = [k for k in keys if only.lower() in lineages[k]["title"].lower() or only.lower() in lineages[k]["slug"]]
        if limit:
            keys = keys[:int(limit)]
        if not keys:
            log("FAILED: no situation matched config/warwatch_map.json. Nothing written.")
            if probe:
                log("All situations seen: " + "; ".join(sorted(f"{l['key']}: {l['title']}" for l in lineages.values())))
            return 2
        log(f"Fetching {len(keys)} lineage(s) (scope={scope}); about {int(len(keys) * 2.2 * f.delay / 60) + 1} minute(s) at the "
            f"{f.delay:.0f}s crawl delay")
        failed, out_lins, reused = [], {}, 0
        for k in keys:
            lin = lineages[k]
            if not probe and can_reuse(lin, prev_lins.get(k), refresh_days_for(k, mapping, rules), now):
                keep = prev_lins[k]
                for fld in ("title", "slug", "countries", "violations", "forthcoming", "latest", "fingerprint"):
                    keep[fld] = lin[fld]
                out_lins[k] = keep
                reused += 1
                continue
            failed += crawl_lineage(f, lin, prev_lins.get(k), today, log, judge, max_versions)
            out_lins[k] = lin
            lv = latest_version(lin)
            pg = lv.get("page") or {}
            log(f"  [{k}] {lin['title']}: {len(lin['versions'])} version(s); latest reviewed {pg.get('updated')} "
                f"(tabs: {pg.get('updated_tabs') or '-'}); timeline {len(lin['timeline'])}; events {len(lin['events'])}; "
                f"glance={'yes' if lin['glance'] else 'NO'}")
            if probe:
                for v in sorted(lin["versions"].values(), key=lambda v: v.get("version_date") or ""):
                    p = v.get("page") or {}
                    log(f"      version {v['id']} {v.get('version_date') or '-'} {'(latest) ' if v['latest'] else ''}{v['url']} "
                        f"updated={p.get('updated')} headings={len(p.get('headings') or [])}")
                for e in lin["timeline"][:14]:
                    import warwatch_timeline as tl
                    log(f"      timeline {tl.fmt(e):>14} {e['kind']:<17} [{e['basis']}/{e['verified']}] {e['quote'][:90]}")
                for e in lin["events"][:3]:
                    log(f"      event {e['date']}: {e['text'][:100]}")
                if not pg.get("updated"):
                    log("      !! no 'This version was last updated on' marker found on the latest page: no events/timeline are taken from text")
    except FetchError as e:
        log(f"FAILED ({e.kind}): {e}")
        log("Nothing was written; the previous data/warwatch.json (if any) stays in use.")
        return 2
    if probe:
        log(f"PROBE done ({f.count} request(s)); nothing written.")
        return 0
    if reused:
        log(f"{reused} lineage(s) carried over unchanged from the previous file (data unchanged and read recently)")
    if failed and not any((latest_version(l).get("page") or {}).get("updated") for l in out_lins.values()):
        log("FAILED: no page could be read; nothing written.")
        return 2
    out = {
        "meta": {"source": SOURCE_NAME, "product": PRODUCT, "url": BASE + "/", "licence": LICENCE, "licence_url": LICENCE_URL,
                 "retrieved": now.isoformat(timespec="seconds"), "schema": SCHEMA_VERSION,
                 "scope": scope, "years": list(years), "parser": PARSER_VERSION, "pages_failed": failed},
        "lineages": out_lins,
    }
    write_json_atomic(out_path, out)
    log(f"Wrote {out_path}: {len(out_lins)} lineage(s), {len(failed)} failure(s), {f.count} request(s).")
    return 0


# --------------------------------------------------------------------------- APPLY half

_STOP = set("""the and for with from that this these those their his her its they them which who whom after before during
while into over under between against also than then but not said says say according reported reports reportedly
were was been being have has had are will would could should may might can all any more most other such only
about out off per via new""".split())


def _stem(w):
    for suf in ("ing", "ed", "es", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf) and not w.endswith("ss"):
            return w[:-len(suf)]
    return w


def sig_tokens(text):
    return {_stem(w) for w in words(text) if len(w) >= 3 and w not in _STOP}


def similarity(a_text, b_text):
    """Overlap coefficient of meaningful words (shared / the smaller set) and the shared count."""
    a, b = sig_tokens(a_text), sig_tokens(b_text)
    if not a or not b:
        return 0.0, 0
    shared = len(a & b)
    return shared / min(len(a), len(b)), shared


def is_same_event(ww_event, entry):
    """The 67% rule (used for calendar events only). Same conflict is checked by the caller."""
    try:
        d1, d2 = date.fromisoformat(ww_event["date"]), date.fromisoformat(entry.get("date", ""))
    except (ValueError, TypeError, KeyError):
        return 0.0, False
    if abs((d1 - d2).days) > DATE_WINDOW_DAYS:
        return 0.0, False
    coef, shared = similarity(ww_event["text"], (entry.get("title") or "") + " " + (entry.get("description") or ""))
    return coef, (coef >= SIMILARITY_THRESHOLD and shared >= MIN_SHARED_TOKENS)


def load_data(path=OUT_PATH):
    d = load_json(path)
    if not (isinstance(d, dict) and isinstance(d.get("lineages"), dict) and isinstance(d.get("meta"), dict)
            and d["meta"].get("retrieved")):
        return None
    return d


def matching_lineages(rule, ww):
    """Lineages a conflict's mapping rule points at. Explicit `lineages` (written by the import) beat fuzzy rules."""
    if not isinstance(rule, dict):
        return []
    skip = {str(k) for k in rule.get("exclude_lineages") or []}
    if rule.get("lineages"):
        keys = {str(k) for k in rule["lineages"]} - skip
        return [l for k, l in ww["lineages"].items() if k in keys]
    return [l for k, l in ww["lineages"].items() if k not in skip and situation_matches(rule, lineage_as_sit(l))]


_GENERIC = {"republic", "democratic", "islamic", "federation", "kingdom", "state", "states", "united", "people",
            "peoples", "federal", "arab", "socialist", "america", "the", "and", "of"}
_ALIASES = {
    "united states of america": ["united states", "us", "usa", "american", "america"],
    "united kingdom": ["uk", "britain", "british"],
    "myanmar": ["burma"],
    "palestine": ["gaza", "hamas", "palestin"],
}


def party_hit(name, own_tokens, own_norm):
    """True only on a REAL hit: the party (or a known alias of it) is named in our text."""
    base = re.sub(r"\(.*?\)", " ", name)
    key = " ".join(words(base))
    sig = [w for w in words(base) if len(w) >= 4 and w not in _GENERIC]
    for w in sig:
        if any(t[:5] == w[:5] for t in own_tokens if len(t) >= 4):
            return True
    for a in _ALIASES.get(key, []):
        aw = words(a)
        if len(aw) == 1 and (aw[0] in own_tokens or (len(aw[0]) >= 5 and any(t.startswith(aw[0][:5]) for t in own_tokens))):
            return True
        if len(aw) > 1 and (" " + " ".join(aw) + " ") in own_norm:
            return True
    return False


def party_mentioned(name, own_tokens, own_norm):
    """party_hit, but a party with nothing meaningful to look for counts as mentioned (never claim a mismatch)."""
    if party_hit(name, own_tokens, own_norm):
        return True
    base = re.sub(r"\(.*?\)", " ", name)
    key = " ".join(words(base))
    sig = [w for w in words(base) if len(w) >= 4 and w not in _GENERIC]
    return not sig and key not in _ALIASES


def _status(confs):
    live = [c for c in confs if not c["future"]]
    if any(not c["ended"] for c in live):
        return "ongoing"
    if live and all(c["ended"] for c in live):
        return "ended"
    return "unknown"


def _end_months_ago(label, today):
    ms = [m for m in _month_year(label)]
    if not ms:
        return None
    y, mo = max(ms)
    return (today.year - y) * 12 + (today.month - mo)


def _month_year(label):
    out = []
    for m in re.finditer(r"([A-Za-z]{3,9})\.?\s+((?:19|20)\d{2})", label or ""):
        mo = _MONTHS.get(m.group(1).lower())
        if mo:
            out.append((int(m.group(2)), mo))
    return out


def _usable_rows(lins):
    return [(lin, c) for lin in lins for c in (latest_version(lin).get("conflicts") or [])
            if not c["future"] and (c["types"] or c["title"])]


def split_rows(lins, parties_text):
    """One War WATCH situation can hold several unrelated conflicts (Cambodia-Thailand AND the southern Thailand
    insurgency). -> (relevant, other) lists of (lineage, conflict) for a conflict of ours described by `parties_text`:
    a sub-conflict is relevant when at least two of its parties (or all of them, if it has fewer) are named in that
    text. If that would leave nothing, everything is relevant (the old behaviour)."""
    rows = _usable_rows(lins)
    if not parties_text:
        return rows, []
    toks, norm = set(words(parties_text)), " " + " ".join(words(parties_text)) + " "
    rel, other = [], []
    for lin, c in rows:
        names = c["state_parties"] + c["non_state_parties"]
        hits = [n for n in names if party_hit(n, toks, norm)]
        (rel if names and len(hits) >= min(2, len(names)) else other).append((lin, c))
    return (rel, other) if rel else (rows, [])


def text_end_date(lin):
    """ISO date on which War WATCH's own TEXT reports an end (ceasefire, peace agreement, ...) later than every
    hostility it dates, else None. War WATCH's data flag and its prose can disagree for a while after a ceasefire."""
    tl = [e for e in lin.get("timeline") or [] if e.get("basis") != "version-diff"]
    ends = [e["date"] for e in tl if e.get("kind") == "end"]
    if not ends:
        return None
    hostile = [e["date"] for e in tl if e.get("kind") in ("first_hostilities", "escalation", "reclassification", "occupation_start")]
    return max(ends) if not hostile or max(ends) > max(hostile) else None


def effective(lin, c):
    """The conflict as War WATCH's text describes it today: an international armed conflict whose data flag says
    'ongoing' but whose text reports its end is treated as ended (and says so)."""
    if c["ended"] or c["future"]:
        return c
    t = set(c["types"])
    if IAC_LABEL in t and NIAC_LABEL not in t and OCC_LABEL not in t:
        d = text_end_date(lin)
        if d:
            try:
                shown = date.fromisoformat(d).strftime("%d %B %Y").lstrip("0")
            except ValueError:
                return c
            return dict(c, ended=True, hedged=True, end_date=d, end_label=f"ended per War WATCH's text ({shown})")
    return c


def derive_tier(lins, today, flash_months=12, parties_text=None):
    """War WATCH status -> our dot colour, with the reasons (shown in the import preview).
      war   = an ongoing NIAC; or an ongoing IAC without occupation; or an ongoing IAC+occupation WITH a civilian-harm
              section (documented hostilities, e.g. Ukraine).
      flash = ongoing but frozen: IAC+occupation without documented hostilities (e.g. Cyprus), occupation only, or a
              conflict that ended less than `flash_months` months ago (also when only its text says it ended).
      watch = everything ended longer ago.
    With `parties_text` only the sub-conflicts that belong to that conflict count (see split_rows).
    Returns (tier|None, reasons)."""
    reasons, hostile, frozen, recent, old, total = [], False, False, False, False, 0
    rel, _ = split_rows(lins, parties_text)
    for lin, c in rel:
        c = effective(lin, c)
        t = set(c["types"])
        total += 1
        name = c["title"] or lin["title"]
        if not c["ended"]:
            if NIAC_LABEL in t:
                hostile = True
                reasons.append(f"{name}: ongoing non-international armed conflict")
            elif IAC_LABEL in t and OCC_LABEL not in t:
                hostile = True
                reasons.append(f"{name}: ongoing international armed conflict")
            elif IAC_LABEL in t and lin.get("violations"):
                hostile = True
                reasons.append(f"{name}: ongoing IAC with documented civilian harm")
            else:
                frozen = True
                reasons.append(f"{name}: ongoing but no documented hostilities (occupation / frozen)")
        else:
            ago = _end_months_ago(c["end_label"], today)
            if c.get("end_date"):                       # a day-precise end: count whole months, not calendar months
                ago = int((today - date.fromisoformat(c["end_date"])).days / 30.44)
            if ago is not None and ago < flash_months:
                recent = True
                reasons.append(f"{name}: {c['end_label']} ({ago} months ago)")
            else:
                old = True
                reasons.append(f"{name}: {c['end_label'] or 'ended'}")
    if not total:
        return None, ["no usable conflict entries"]
    tier = "war" if hostile else "flash" if (frozen or recent) else "watch"
    return tier, reasons[:8]


_TIER_RANK = {"watch": 0, "flash": 1, "war": 2}
_VIOLENT = re.compile(r"\b(?:kill\w*|dead|deaths?|died|casualt\w*|air ?strikes?|shell(?:ing|ed)|missiles?|artillery|offensive|bomb\w*|"
                      r"massacre\w*|gunfire|invasion|invaded|ambush\w*)\b", re.I)


def recent_violence(history, name, today, days=30, minimum=2):
    """Titles of this conflict's own calendar events of the last `days` days that report deaths, strikes or shelling.
    This is the 'current state' evidence the newest reports give; War WATCH's legal status never overrides it.
    One such event is not enough (a single stray report, or one filed under the wrong conflict, must not freeze a dot);
    below `minimum` events the answer is empty."""
    out = []
    for e in history or []:
        if e.get("conflict") != name or e.get("source") == "warwatch":
            continue
        try:
            age = (today - date.fromisoformat(str(e.get("date"))[:10])).days
        except ValueError:
            continue
        txt = f"{e.get('title') or ''} {e.get('description') or ''}"
        if 0 <= age <= days and _VIOLENT.search(txt):
            out.append(str(e.get("title") or "")[:80])
    return out if len(out) >= minimum else []


def settle_tier(ours, ww_tier, violence):
    """Scoped authority for a conflict we track live: War WATCH decides the LEGAL status, our newest reports decide the
    CURRENT state. -> (tier, note). A lower War WATCH tier is applied only when no recent violence is reported; a
    higher one lifts the dot to 'flash' at most, unless recent violence is reported too (the legal status alone
    cannot make a war)."""
    if ww_tier is None or ours not in _TIER_RANK or ww_tier == ours:
        return ours, None
    if _TIER_RANK[ww_tier] < _TIER_RANK[ours]:
        if violence:
            return ours, ("kept: War WATCH would lower it to " + ww_tier + ", but our newest reports describe violence: "
                          + "; ".join(violence[:2]))
        return ww_tier, None
    if ww_tier == "war" and not violence:
        return ("flash" if ours == "watch" else ours), ("raised to flashpoint only: War WATCH lists an ongoing conflict, but our newest "
                                                        "reports describe no fighting, which an Active war needs")
    return ww_tier, None


def _party_key(n):
    return " ".join(words(re.sub(r"\(.*?\)", " ", n)))


def related_conflicts(own_lins, rel_rows, other_rows, ww, today, limit=8, months=24, parties_text=None):
    """Conflicts of OTHER War WATCH situations (or of the same page) that touch this one without being part of it.
    They are listed next to it, never merged and never counted twice. A conflict is related when
      - it is on the same page but between other parties,
      - at least two of its states are parties of ours and one of them is a main party of ours (appears in two or more
        of our conflicts), e.g. 'Iraq vs Iran' next to the Iran war, or
      - it involves the same armed group, e.g. Boko Haram in Nigeria, Cameroon and Chad.
    Ended more than `months` months ago does not count. -> list of small dicts (newest first)."""
    own_keys = {l["key"] for l in own_lins}
    counts, nonstate = {}, set()
    for _, c in rel_rows:
        for n in {_party_key(x) for x in c["state_parties"]}:
            counts[n] = counts.get(n, 0) + 1
        nonstate |= {_party_key(x) for x in c["non_state_parties"]}
    core = set(counts)
    main = {n for n, k in counts.items() if k >= 2}
    if parties_text:                                  # the parties our own text names ('Israel and the US vs Iran') are main parties
        toks, norm = set(words(parties_text)), " " + " ".join(words(parties_text)) + " "
        main |= {n for n in core if party_hit(n, toks, norm)}
    main = main or core

    def fresh(c):
        if not c["ended"]:
            return True
        ago = _end_months_ago(c["end_label"], today)
        return ago is not None and ago < months

    def item(lin, c, why, same_page):
        return {"situation": lin["title"], "url": latest_version(lin).get("url"), "conflict": c["title"] or lin["title"],
                "types": c["types"], "status": "ended" if c["ended"] else "ongoing", "end": c["end_label"] if c["ended"] else "",
                "why": why, "same_page": same_page}
    out = []
    for lin, c in other_rows:
        if fresh(c):
            out.append(item(lin, c, "on the same War WATCH page, but between other parties", True))
    for k, lin in ww["lineages"].items():
        if k in own_keys:
            continue
        for c in latest_version(lin).get("conflicts") or []:
            if c["future"] or not (c["types"] or c["title"]) or not fresh(c):
                continue
            st = {_party_key(x) for x in c["state_parties"]}
            ns = {_party_key(x) for x in c["non_state_parties"]}
            both = st & core
            if len(st) >= 2 and len(both) >= 2 and both & main:
                out.append(item(lin, c, "involves " + " and ".join(sorted(both)[:3]) + ", parties of this conflict", False))
            elif ns & nonstate:
                out.append(item(lin, c, "same armed group: " + ", ".join(sorted(ns & nonstate)[:2]), False))
    out.sort(key=lambda r: (r["status"] != "ongoing", r["situation"], r["conflict"]))
    return out[:limit]


def own_text(conflict):
    return " ".join(str(conflict.get(k) or "") for k in ("name", "who", "what", "current", "how"))


def disagreements(conflict, confs, status, reviewed, timeline=None):
    import warwatch_timeline as tl
    timeline = timeline or []
    out = []
    when = f" (reviewed {reviewed})" if reviewed else ""
    if status == "ended" and conflict.get("tier") == "war":
        out.append({"field": "status", "text": f"War WATCH lists this as ended{when}, but the live reports on this page describe an "
                    "active war. For the current state the newest Tier 1 reports apply; both are shown."})
    tc, score = conflict.get("tier_changed"), (conflict.get("escalation") or {}).get("score")
    if (isinstance(tc, dict) and tc.get("to") in ("flash", "watch") and conflict.get("live") is not False
            and isinstance(score, (int, float)) and score >= 60):
        out.append({"field": "dot colour", "text": f"The dot colour follows War WATCH's classification ({tc['to']}), but this page's newest "
                    f"reports rate the escalation at {int(score)}/100. For what is happening now, those reports apply; the colour will not "
                    "change again on its own."})
    own_years = set(re.findall(r"\b(?:19|20)\d{2}\b", str(conflict.get("when") or "")))
    first = tl.summarize(timeline)["first_hostilities"]
    if own_years and first and first["date"][:4] not in own_years:
        usable = [e for e in timeline if e["basis"] != "version-diff"]
        kind, ev = tl.kind_of_year(usable, own_years)
        text = (f"Start date: this page says “{conflict.get('when')}”; War WATCH dates the first hostilities to {tl.fmt(first)}.")
        if kind:
            text += (f" The date on this page matches War WATCH's {kind.replace('_', ' ')} ({tl.fmt(ev)}), which is "
                     f"{'a change of legal classification' if kind == 'reclassification' else 'an escalation inside an existing conflict' if kind == 'escalation' else 'the start of an occupation'}, "
                     "not the start of the fighting.")
        out.append({"field": "start", "text": text})
    own = own_text(conflict)
    own_tokens, own_norm = set(words(own)), " " + " ".join(words(own)) + " "
    missing = []
    for c in confs:
        for n in c["state_parties"]:
            if n not in missing and not party_mentioned(n, own_tokens, own_norm):
                missing.append(n)
    if missing:
        out.append({"field": "parties", "text": "Named by War WATCH as state parties but not mentioned in this page's summary: "
                    + ", ".join(missing[:6]) + "."})
    return out


_KIND_PRIORITY = {"first_hostilities": 0, "reclassification": 1, "occupation_start": 2, "occupation_end": 2, "end": 3, "escalation": 4}


def build_reference(conflict, ww, rule, today=None):
    """The per-conflict 'reference' object shown in the 'Legal classification (War WATCH)' box,
    or None when War WATCH does not cover this conflict."""
    import warwatch_timeline as tl
    lins = matching_lineages(rule, ww) if rule else []
    if not lins:
        return None
    live = conflict.get("live") is not False
    rel_rows, other_rows = split_rows(lins, own_text(conflict) if live else None)
    rel_ids = {id(c) for _, c in rel_rows}
    confs, separate, pages, versions, timeline, tabs = [], [], [], [], [], {}
    for lin in lins:
        lv = latest_version(lin)
        for c in lv.get("conflicts") or []:
            if not (c["title"] or c["types"]):
                continue
            if c["future"] or id(c) in rel_ids:
                confs.append(effective(lin, c))
            else:
                separate.append(c)                  # another conflict on the same page: shown, never counted for this one
        pg = lv.get("page") or {}
        pages.append(pg)
        for t, d in (pg.get("updated_tabs") or {}).items():
            if d and d > tabs.get(t, ""):
                tabs[t] = d
        for v in lin["versions"].values():
            versions.append({"date": v.get("version_date"), "title": v["title"], "url": v["url"],
                             "reviewed": (v.get("page") or {}).get("updated"), "latest": bool(v.get("latest"))})
        timeline += lin.get("timeline") or []
    rev = [p["updated"] for p in pages if p.get("updated")] or [(v.get("page") or {}).get("updated") for l in lins
                                                                  for v in l["versions"].values() if (v.get("page") or {}).get("updated")]
    reviewed = max(rev) if rev else None
    background = next((p["background"] for p in pages if p.get("background")), None)
    glance = next((l.get("glance") for l in lins if l.get("glance")), None)
    status = _status(confs)
    types = []
    for c in confs:
        for t in c["types"]:
            if t not in types:
                types.append(t)
    timeline = sorted(timeline, key=lambda e: (e["date"], e["kind"]))
    if len(timeline) > 16:
        keep = sorted(timeline, key=lambda e: (_KIND_PRIORITY.get(e["kind"], 9), e["date"]))[:16]
        timeline = sorted(keep, key=lambda e: (e["date"], e["kind"]))
    versions.sort(key=lambda v: (v["date"] or "", v["url"]), reverse=True)
    return {
        "source": PRODUCT, "url": lins[0]["versions"][lins[0]["latest"]]["url"] if lins[0]["latest"] in lins[0]["versions"] else lins[0]["title"],
        "situations": [{"title": l["title"], "url": latest_version(l).get("url"), "reviewed": (latest_version(l).get("page") or {}).get("updated")}
                       for l in lins][:6],
        "versions": versions[:10],
        "types": types, "status": status,
        "conflicts": [dict({
            "title": c["title"], "types": c["types"],
            "status": "upcoming" if c["future"] else ("ended" if c["ended"] else "ongoing"),
            "start": c["start_label"], "end": c["end_label"],
            "state_parties": c["state_parties"][:10],
            "non_state_parties": c["non_state_parties"][:8], "non_state_total": len(c["non_state_parties"]),
            "coalitions": c["coalitions"][:6],
        }, **({"hedged": True} if c.get("hedged") else {}), **({"separate": True} if sep else {}))
            for sep, c in [(False, c) for c in confs] + [(True, c) for c in separate]][:8],
        "timeline": [{k: e.get(k) for k in ("date", "precision", "approx", "kind", "label", "quote", "basis", "verified")} for e in timeline],
        "reviewed": reviewed, "reviewed_tabs": tabs or None,
        "retrieved": str(ww["meta"]["retrieved"])[:10],
        "background": background, "glance": glance,
        "disagreements": disagreements(conflict, confs, status, reviewed, timeline),
        "related": related_conflicts(lins, rel_rows, other_rows, ww, today or datetime.now(timezone.utc).date(),
                                     parties_text=own_text(conflict) if live else None),
    }


def _selected_events(lins, today):
    """Dated sentences from every version plus day-precise timeline milestones (labelled with their kind)."""
    evs, seen = [], set()
    for lin in lins:
        for e in lin.get("events") or []:
            try:
                if date.fromisoformat(e["date"]) > today:
                    continue
            except (ValueError, KeyError, TypeError):
                continue
            key = (e["date"], norm_text(e["text"])[:60])
            if key not in seen:
                seen.add(key)
                evs.append(dict(e, url=latest_version(lin).get("url")))
        for t in lin.get("timeline") or []:
            if t.get("precision") != "day" or t.get("basis") != "text" or t["kind"] == "other":
                continue
            if any(x["date"] == t["date"] and similarity(x["text"], t["quote"])[0] >= SIMILARITY_THRESHOLD for x in evs):
                continue
            evs.append({"date": t["date"], "text": t["quote"], "label": t.get("label"), "heading": t.get("heading", ""),
                        "url": latest_version(lin).get("url")})
    evs.sort(key=lambda e: e["date"], reverse=True)
    return evs


def apply(conflicts, history, today=None, ww_path=OUT_PATH, cfg_path=MAP_PATH, dup_fn=None, log=print, ww=None, cfg=None):
    """Attach c['reference'] to every covered conflict, mark history events War WATCH corroborates
    ('corroborated_by') and, if enabled, add War WATCH's dated developments as history events
    (source 'warwatch'). Returns (history, stats). Never raises: on any problem the data is untouched."""
    stats = {"loaded": False, "references": 0, "corroborated": 0, "added": 0}
    original = history
    try:
        ww = ww or load_data(ww_path)
        cfg = cfg or load_json(cfg_path, {}) or {}
        if not ww or not cfg.get("conflicts"):
            log("War WATCH: no valid data/warwatch.json or config; reference layer skipped (existing data untouched)")
            return history, stats
        stats["loaded"] = True
        today = today or datetime.now(timezone.utc).date()
        rules = cfg["conflicts"]
        cap = int(cfg.get("max_events_per_conflict", 25))
        ref_cap = int(cfg.get("max_events_reference_only", 6))      # conflicts added by the import have no news feed of their own
        add_events = bool(cfg.get("add_events", True))

        history = copy.deepcopy(history)                      # work on a copy; commit only if everything succeeded
        for e in history:                                     # recomputed from scratch every run
            if isinstance(e.get("corroborated_by"), list):
                e["corroborated_by"] = [x for x in e["corroborated_by"] if x.get("source") != PRODUCT]
                if not e["corroborated_by"]:
                    del e["corroborated_by"]
        history = [e for e in history if e.get("source") != "warwatch"]

        refs = {}
        for c in conflicts:
            rule = rules.get(c.get("id"))
            if rule is None:
                continue
            ref = build_reference(c, ww, rule, today)
            refs[c["id"]] = ref
            if not ref:
                continue
            stats["references"] += 1
            lins = matching_lineages(rule, ww)
            mine = [e for e in history if e.get("conflict") == c.get("name")]
            chosen = []
            limit = ref_cap if c.get("live") is False else cap
            for ev in _selected_events(lins, today):
                best = None
                for e in mine:
                    coef, ok = is_same_event(ev, e)
                    if not ok and dup_fn:
                        try:
                            ok = bool(dup_fn({"conflict": c["name"], "date": ev["date"], "title": ev["text"][:90],
                                              "description": ev["text"]}, e))
                        except Exception:
                            ok = False
                    if ok and (best is None or coef > best[0]):
                        best = (coef, e)
                if best:
                    best[1].setdefault("corroborated_by", []).append(
                        {"source": PRODUCT, "url": ev["url"], "date": ev["date"], "similarity": round(best[0], 2)})
                    stats["corroborated"] += 1
                elif add_events and len(chosen) < limit:
                    title = _cut(f"{ev['label']}: {ev['text']}" if ev.get("label") else ev["text"], 90)
                    cand = {"date": ev["date"], "title": title, "description": _cut(ev["text"], 320)}
                    if not any(_chosen_dup(cand, x, dup_fn, c["name"]) for x in chosen):
                        chosen.append(dict(cand, text=ev["text"], url=ev["url"]))
            for ev in chosen:
                history.append({
                    "id": hashlib.sha1(f"warwatch|{c['id']}|{ev['date']}|{ev['text']}".encode()).hexdigest()[:12],
                    "date": ev["date"], "conflict": c["name"], "tier": c.get("tier", "watch"),
                    "title": ev["title"], "description": ev["description"], "source": "warwatch", "url": ev["url"],
                })
                stats["added"] += 1
        for c in conflicts:                                   # everything above succeeded: commit
            if c.get("id") in refs:
                if refs[c["id"]]:
                    c["reference"] = refs[c["id"]]
                else:
                    c.pop("reference", None)
        stats["history_changed"] = True
        log(f"War WATCH: reference on {stats['references']} conflict(s); {stats['corroborated']} history event(s) corroborated; "
            f"{stats['added']} War WATCH event(s) in history (add_events={add_events}, cap {cap}/conflict, {ref_cap}/reference-only conflict)")
    except Exception as e:                                    # the reference layer must never break the refresh
        log(f"War WATCH: skipped because of an unexpected error: {e!r}")
        return original, {"loaded": False, "references": 0, "corroborated": 0, "added": 0}
    return history, stats


def _chosen_dup(a, b, dup_fn, name):
    if not dup_fn:
        return False
    try:
        return bool(dup_fn(dict(a, conflict=name), dict(b, conflict=name)))
    except Exception:
        return False


def make_judge(log=print, max_rounds=None):
    """Two independent free models (different families) that must agree. None when no model access is configured."""
    try:
        import warwatch_llm
        return warwatch_llm.kind_judge(log, **({"max_rounds": max_rounds} if max_rounds else {}))
    except Exception as e:
        log(f"  no model judge available ({str(e)[:100]}); timeline labels stay rule-based")
        return None


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description="Fetch War WATCH reference data into data/warwatch.json")
    ap.add_argument("--probe", action="store_true", help="fetch and print what the parser sees; write nothing")
    ap.add_argument("--scope", choices=("covered", "all"), default="covered")
    ap.add_argument("--out", default=OUT_PATH)
    ap.add_argument("--no-judge", action="store_true", help="do not use the two-model check for timeline labels")
    ap.add_argument("--only", help="probe: read the pages of situations whose title contains this text")
    ap.add_argument("--limit", type=int, help="probe: read at most this many situations' pages")
    a = ap.parse_args(argv)
    judge = None if (a.no_judge or a.probe) else make_judge()
    return run_fetch(probe=a.probe, out_path=a.out, scope=a.scope, judge=judge, only=a.only, limit=a.limit)


if __name__ == "__main__":
    import warwatch as _canonical          # run as a script: use the importable module so helpers share one copy
    sys.exit(_canonical.main(sys.argv[1:]))
