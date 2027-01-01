"""Two checks that cost no search credits.

1. split(): researcher A and researcher B read DIFFERENT reports (the primary search vs. a second free search plus the
   news feeds), so one search that missed a story cannot fool both.
2. check(): the link check only says a page exists. This one asks whether a real, current report about THIS conflict
   says what an event says: right conflict, right days, the same people, places and figures, from a listed outlet.
   A second model (never the one that wrote it) can still veto it.

What fails is not shown. It is listed in data/held_events.json with the reason, and may pass on a later run."""

import html
import json
import re
import time
from datetime import date, datetime, timezone

import card_refresh

HELD_FILE = "data/held_events.json"
HELD_MAX = 200
AFTER_DAYS, BEFORE_DAYS = 6, 1     # a report about an event appears from a day before (time zones) to some days after
MIN_SHARED, MIN_RATIO, TITLE_RATIO = 3, 0.35, 0.6
FETCH_PER_EVENT, FETCH_BUDGET_S, FETCH_TIMEOUT = 2, 150.0, 6
OPINION_BATCH = 8
_clock = {"spent": 0.0}
_pages = {}

STOP = set("""about after again against also amid among area areas around attack attacks been before being between both
city claim claims conflict could country days during fighting forces from government group groups have into killed
killing least local more most near over people report reported reports said says several since some state than that
their them then there these they this those through today under until were when where which while with within would
year week month monday tuesday wednesday thursday friday saturday sunday january february march april june july august
september october november december""".split())
WORDS = ("zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
         "seventeen eighteen nineteen twenty").split()
MONTH = r"(?:January|February|March|April|May|June|July|August|September|October|November|December|Jan|Feb|Mar|Apr|Aug|Sept?|Oct|Nov|Dec)\.?"


def _stem(word):
    w = word.lower().replace("\u2019", "'").split("'")[0]
    for end in ("ing", "ies", "ed", "es", "s"):
        if w.endswith(end) and len(w) - len(end) >= 4:
            w = w[: -len(end)]
            break
    return w[:6]


def terms(text):
    return {_stem(w) for w in re.findall(r"[A-Za-z\u00C0-\u024F'\u2019]{4,}", str(text or "")) if w.lower() not in STOP}


def figures(text):
    """Counts stated in a text (not years, not days of a month)."""
    s = re.sub(rf"\b\d{{1,2}}(?:st|nd|rd|th)?\s+{MONTH}\b|\b{MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?\b", " ", str(text or ""))
    s = re.sub(r"\b(\d{1,3}(?:,\d{3})+)\b", lambda m: m.group(1).replace(",", ""), s)
    return {int(n) for n in re.findall(r"(?<![\w.\-])\d+(?![\w\-]|\.\d)", s) if not 1900 <= int(n) <= 2100}


def has_figure(n, text):
    low = re.sub(r"(?<=\d),(?=\d{3})", "", str(text or "").lower())
    if re.search(rf"(?<![\d.]){n}(?![\d]|\.\d)", low):
        return True
    return n < len(WORDS) and bool(re.search(rf"\b{WORDS[n]}\b", low))


def _date_of(x, u):
    d = u.parse_pub_date(x.get("published_date") or x.get("published") or "")
    return d.date() if d else u.extract_date_from_url(str(x.get("url") or ""))


def _conflict_names(c):
    return {p.lower() for p in card_refresh._name_parts(c.get("name"))}


def about_other(title, c, conflicts, table, text=""):
    """The headline names another card and this report does not name this one."""
    if card_refresh.names_conflict(title, c, conflicts, table, text):
        return False
    mine = [k.lower() for k in (table or {}).get(c.get("id"), [])] or sorted(_conflict_names(c))
    others = [n for o in conflicts if o.get("id") != c.get("id")
              for n in [re.sub(r"\(.*?\)", "", str(o.get("name") or "")).strip()] if n and "\u2013" not in n
              and not card_refresh._phrase([n]).search(str(c.get("who") or ""))]
    if not others or not card_refresh._phrase(others).search(title or ""):
        return False
    rest = card_refresh._phrase(others).sub(" ", title or "")       # 'South Sudan' does not name 'Sudan'
    return not card_refresh._phrase(mine).search(rest)


def _about(x, c, conflicts, table):
    title, body = str(x.get("title") or ""), str(x.get("content") or "")[:1500]
    if card_refresh.names_conflict(title, c, conflicts, table, body):
        return True
    if about_other(title, c, conflicts, table, body):
        return False
    mine = [k.lower() for k in (table or {}).get(c.get("id"), [])] or sorted(_conflict_names(c))
    longer = [str(o.get("name")) for o in conflicts if o.get("id") != c.get("id") and o.get("name")
              and any(k != str(o["name"]).lower() and card_refresh._phrase([k]).search(str(o["name"])) for k in mine)]
    if longer:
        title, body = (card_refresh._phrase(longer).sub(" ", t) for t in (title, body))
    slug = re.sub(r"[-_/.+]+", " ", str(x.get("url") or "").split("://")[-1].split("?")[0].partition("/")[2])
    return bool(card_refresh._phrase(mine).search(f"{title} {body} {slug}"))


def _score(claim_all, claim_title, text):
    found = terms(text)
    shared, head = len(claim_all & found), len(claim_title & found)
    ratio = shared / len(claim_all) if claim_all else 0.0
    head_ratio = head / len(claim_title) if claim_title else 0.0
    ok = (shared >= min(MIN_SHARED, len(claim_all)) and ratio >= MIN_RATIO) or (head >= 2 and head_ratio >= TITLE_RATIO)
    return ok and shared > 0, max(ratio, head_ratio)


def _page(url, u):
    """Article text (free download, cached, within a time budget); '' when the site cannot be read."""
    if url in _pages:
        return _pages[url]
    import ceasefire_indicator as cfi
    host = cfi.host_of(url)
    if _clock["spent"] >= FETCH_BUDGET_S or any(host == d or host.endswith("." + d) for d in cfi._SKIP_FETCH):
        return ""
    text, t0 = "", time.time()
    try:
        resp = u.requests.get(url, timeout=FETCH_TIMEOUT, stream=True, headers={
            "User-Agent": "Mozilla/5.0 (compatible; ConflictMap/1.0)", "Accept": "text/html,*/*"})
        if resp.status_code == 200 and "html" in resp.headers.get("Content-Type", ""):
            raw = resp.raw.read(600_000, decode_content=True).decode(resp.encoding or "utf-8", "replace")
            raw = re.sub(r"(?is)<(script|style|noscript|nav|footer|header|aside)\b.*?</\1>", " ", raw)
            paras = re.findall(r"(?is)<p\b[^>]*>(.*?)</p>", raw)
            text = html.unescape(" ".join(re.sub(r"(?s)<[^>]+>", " ", p) for p in paras))[:12_000]
        resp.close()
    except Exception:
        pass
    _clock["spent"] += time.time() - t0
    _pages[url] = text
    return text


def _excerpt(claim_all, x, extra):
    body = re.sub(r"\s+", " ", f"{x.get('content') or ''} {extra}")
    sentences = [s for s in re.split(r"(?<=[.!?])\s+", body) if len(s) > 30]
    best = sorted(sentences, key=lambda s: -len(claim_all & terms(s)))[:2]
    return f"{x.get('title') or ''}. {' '.join(best)}"[:450]


def check(ev, c, conflicts, table, results, u, need_two=False, fetch=True):
    """-> {'ok', 'reason', 'support': [{'url', 'outlet', 'tier'}], 'outlets', 'excerpt'}"""
    out = {"ok": False, "reason": "", "support": [], "outlets": 0, "excerpt": ""}
    try:
        day = date.fromisoformat(str(ev.get("date"))[:10])
    except ValueError:
        out["reason"] = "no usable date"
        return out
    names = terms(" ".join([str(c.get("name") or "")] + list(_conflict_names(c))))
    claim_title = terms(ev.get("title")) - names
    claim_all = claim_title | (terms(ev.get("description")) - names)
    wanted = figures(f"{ev.get('title') or ''}. {ev.get('description') or ''}")

    usable = [x for x in results or [] if str(x.get("url") or "").startswith("http") and u.tier_of(x.get("url")) is not None]
    dated = any(_date_of(x, u) for x in usable)
    pool = []
    for x in usable:
        pub = _date_of(x, u)
        if pub and not -BEFORE_DAYS <= (pub - day).days <= AFTER_DAYS:
            continue
        if not _about(x, c, conflicts, table):
            continue
        ok, score = _score(claim_all, claim_title, f"{x.get('title') or ''} {x.get('content') or ''}")
        pool.append({"x": x, "ok": ok, "score": score, "pub": pub, "extra": "", "tier": u.tier_of(x["url"])})
    if not pool:
        out["reason"] = "no current report about this conflict"
        return out

    text_of = lambda p: f"{p['x'].get('title') or ''} {p['x'].get('content') or ''} {p['extra']}"
    missing = lambda good: sorted(n for n in wanted if not any(has_figure(n, text_of(p)) for p in good))
    good = [p for p in pool if p["ok"]]
    if fetch and (not good or missing(good)):      # short search snippets: read the closest articles in full
        for p in sorted(pool, key=lambda p: (-p["score"], p["tier"]))[:FETCH_PER_EVENT]:
            p["extra"] = _page(p["x"]["url"], u)
            if p["extra"]:
                p["ok"], p["score"] = _score(claim_all, claim_title, text_of(p))
        good = [p for p in pool if p["ok"]]
    if not good:
        out["reason"] = "the reports do not say this"
        return out
    if dated and not any(p["pub"] for p in good):
        out["reason"] = "no dated report supports it"
        return out
    if missing(good):
        out["reason"] = f"figure not found in any report: {', '.join(str(n) for n in missing(good))}"
        return out

    good.sort(key=lambda p: (p["tier"], -p["score"]))
    reports = [{"title": str(p["x"].get("title") or ""), "outlet": card_refresh.outlet_key(p["x"])} for p in good]
    out["outlets"] = card_refresh.independent(reports)
    seen = set()
    for p, r in zip(good, reports):
        if r["outlet"] not in seen:
            seen.add(r["outlet"])
            out["support"].append({"url": p["x"]["url"], "outlet": r["outlet"], "tier": p["tier"]})
    out["support"] = out["support"][:3]
    out["excerpt"] = _excerpt(claim_all, good[0]["x"], good[0]["extra"])
    if need_two and out["outlets"] < 2:
        out["reason"] = "only one outlet, and only one researcher saw it"
    elif out["outlets"] < 2 and good[0]["tier"] > 2:
        out["reason"] = "a single Tier 3 outlet"
    else:
        out["ok"] = True
    return out


def attach(event, proof):
    event["support"] = [{"url": s["url"], "outlet": s["outlet"]} for s in proof["support"]]
    event["outlets"] = proof["outlets"]


OPINION_PROMPT = """You check a news log against its sources. For each numbered item: does the report excerpt support the claim?
Answer "no" ONLY when the excerpt says something different: another place or another conflict, a denial, a plan or warning
instead of something that happened, a clearly different figure, or an older incident told again. A shorter or differently
worded excerpt that fits the claim is "yes". If you cannot tell, answer "unclear".
Return ONLY JSON: {"answers": [{"n": 1, "verdict": "yes"}]}

"""


def second_opinion(queue, ask, log=print):
    """queue: [(event, excerpt, writer)]; ask(prompt, writer) -> dict from a model other than the writer's.
    -> set of event ids a model says the excerpt contradicts. No answer changes nothing."""
    rejected = set()
    for writer in sorted({w for _, _, w in queue}, key=str):
        mine = [(e, x) for e, x, w in queue if w == writer]
        for start in range(0, len(mine), OPINION_BATCH):
            batch = mine[start:start + OPINION_BATCH]
            body = "\n".join(f"{n}. CLAIM ({e['date']}, {e['conflict']}): {e['title']}. {e.get('description', '')[:300]}\n"
                             f"   EXCERPT: {x}" for n, (e, x) in enumerate(batch, 1))
            try:
                answers = ask(OPINION_PROMPT + body, writer).get("answers") or []
            except Exception as e:
                log(f"  claim check: second model not available ({str(e)[:100]}); text match alone decides")
                return rejected
            for a in answers:
                try:
                    n = int(a["n"])
                    if str(a["verdict"]).strip().lower() == "no" and 1 <= n <= len(batch):
                        rejected.add(batch[n - 1][0]["id"])
                except (KeyError, TypeError, ValueError):
                    continue
    return rejected


def hold(held, event, reason):
    held.append(dict({k: event.get(k) for k in ("id", "date", "conflict", "conflict_id", "title", "description")},
                     reason=reason, held_at=datetime.now(timezone.utc).isoformat(timespec="seconds")))


def save_held(held, path=HELD_FILE):
    """Keep the newest HELD_MAX, one line per event id, so a person can see what was kept off the page and why."""
    if not held:
        return
    try:
        with open(path, encoding="utf-8") as f:
            old = json.load(f)
        old = old if isinstance(old, list) else []
    except (OSError, ValueError):
        old = []
    ids = {h["id"] for h in held}
    rows = ([h for h in old if isinstance(h, dict) and h.get("id") not in ids] + held)[-HELD_MAX:]
    with open(path, "w", encoding="utf-8") as f:
        json.dump(rows, f, indent=2, ensure_ascii=False)
        f.write("\n")


def backed_sentences(text, read):
    """The summary without the sentences that state a figure found nowhere in what was read."""
    parts = re.split(r"(?<=[.!?])\s+", str(text or "").strip())
    return " ".join(p for p in parts if all(has_figure(n, read) for n in figures(p)))


# ---------------------------------------------------------------- two searches that do not share results
def _title_words(x):
    return set(re.findall(r"[a-z0-9]+", str(x.get("title") or "").lower()))


def _url_key(x):
    return str(x.get("url") or "").split("?")[0].rstrip("/")


def split(primary, second):
    """-> (set_a, set_b, separate). set_b holds only reports that are not in set_a (neither the link nor the headline).
    When either side is too thin, both researchers read everything and the run is marked as not separate."""
    set_a, set_b = list(primary or []), []
    seen_urls = {_url_key(x) for x in set_a}
    seen_titles = [_title_words(x) for x in set_a]
    for x in second or []:
        w = _title_words(x)
        if _url_key(x) in seen_urls or any(w and t and len(w & t) / len(w | t) >= 0.8 for t in seen_titles):
            continue
        seen_urls.add(_url_key(x))
        seen_titles.append(w)
        set_b.append(x)
    if len(set_a) >= 3 and len(set_b) >= 3 and len({card_refresh.outlet_key(x) for x in set_b}) >= 2:
        return set_a, set_b, True
    union = set_a + set_b
    return union, union, False
