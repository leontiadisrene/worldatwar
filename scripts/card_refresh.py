"""Keeps a card's What / When / How lines true to the news. Costs no search credits.

A line changes only when ALL of this holds:
  - each report used names this conflict in its headline,
  - fighting, or a ceasefire or peace deal, is reported by two different outlets, one of them Tier 1 or 2,
  - one model proposes the change and a model of another family confirms every changed line,
  - the numbers, dates and names in the new line are found in those reports (or were already on the card).
Otherwise the old line stays. War WATCH reference entries keep War WATCH's own lines; they get a "latest" line."""
import json
import re
import time
from datetime import date

import attack_days
import candidates
import day_words
import event_kind
import rss_sources

LINES = {"what": 140, "when": 140, "how": 200}
LATEST_MAX = 200
MAX_PER_RUN = 4          # each check is up to two free model calls
RECHECK_DAYS = 7         # unless the card contradicts the news, or a new kind of news appears
MAX_AGE_DAYS = 14        # older reports cannot change a card
LATEST_KEEP_DAYS = 30    # a reference entry's "latest" line is dropped after this without new reports
EXTRA_SECONDS = 10 * 60  # how far past the run's soft deadline card checks may still start

WAR_WATCH_MARK = "(legal classification by War WATCH)"
QUIET = re.compile(r"\b(no (combat|fighting|hostilities|armed)|not yet established|threats? of|threatens? (invasion|to)|calm|"
                   r"quiet|lull|pause|on hold)\b", re.I)
TRUCE_DONE = re.compile(r"\b(agree\w*|sign(?:s|ed)?|takes? effect|in force|declar\w*|announc\w*|holds?|broker\w*|reach\w*)\b", re.I)
LOADED = re.compile(r"\b(aggression|terroris\w*|massacre\w*|genocid\w*|brutal\w*|heroic|illegal|unprovoked|regime)\b", re.I)
TOLL = re.compile(r"\b\d[\d,]*\+?\s+(?:[\w-]+\s+){0,2}(?:killed|dead|deaths|injured|wounded|casualties)\b|"
                  r"\b(?:kill(?:s|ed|ing)?|injur\w+|wound\w+)\s+(?:at least |over |more than )?\d", re.I)
MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
          "November", "December")
FULL_DATE = re.compile(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.? (\d{1,2}), (\d{4})", re.I)
OUTLET_ALIAS = {"ap": "apnews", "associatedpress": "apnews", "apnewscom": "apnews", "guardian": "theguardian",
                "newyorktimes": "nytimes", "washpost": "washingtonpost"}


# ------------------------------------------------------------------ which reports belong to which conflict
ADJECTIVE = r"(?:(?<=a)ns?|(?<=[qn])is?|(?<=[ao]n)ese)?"      # Ethiopia-n, Iraq-i, Sudan-ese (Niger is not Nigeria)
REACTION = re.compile(r"\b(condemn\w*|urges?|calls? (?:for|on)|denounc\w+|deplores?|reacts?|restraint|concerns?|critici[sz]\w+)\b", re.I)


def _phrase(words):
    return re.compile(r"(?<![\w])(?:" + "|".join(re.escape(w) for w in sorted(words, key=len, reverse=True)) + r")"
                      + ADJECTIVE + r"(?!\w)", re.I)


def _name_parts(name):
    """'Ethiopia–Sudan' -> ['Ethiopia', 'Sudan']: a headline must name both."""
    return [p.strip() for p in re.split(r"[–—]", re.sub(r"\(.*?\)", "", name or "")) if p.strip()]


def names_conflict(title, c, conflicts, table, text=""):
    """Is this report about THIS conflict? The headline must name it; a headline that names no card at all may name it
    in the first lines of the article. 'South Sudan' is not 'Sudan', and a headline that only mentions a side word of
    this card (Houthi under Iran) while naming another card (Yemen) belongs to the other one."""
    kws = table.get(c.get("id")) if isinstance(table, dict) else None
    mine = [k.lower() for k in kws] if kws else []
    parts = [p.lower() for p in _name_parts(c.get("name"))]
    others = [n for o in conflicts if o is not c and o.get("id") != c.get("id")
              for n in [re.sub(r"\(.*?\)", "", str(o.get("name") or "")).strip()] if n and "–" not in n]
    longer = [n for n in others if any(k != n.lower() and _phrase([k]).search(n) for k in (mine or parts))]
    elsewhere = [n for n in others if not _phrase([n]).search(str(c.get("who") or ""))]     # a party is not elsewhere
    other = lambda s: bool(elsewhere) and bool(_phrase(elsewhere).search(s))

    def own(s):
        for n in longer:                              # 'South Sudan' is removed before looking for 'sudan'
            s = _phrase([n]).sub(" ", s)
        if not mine:
            return bool(parts) and all(_phrase([p]).search(s) for p in parts)
        return bool(_phrase(mine).search(s))

    head = title or ""
    if other(head) and REACTION.search(head):        # 'Nigeria urges restraint over strikes on Cuba': a comment
        return False
    if own(head):
        if not mine:                                  # a reference entry: any other card in the headline is doubt
            return not other(head)
        return bool(_phrase([mine[0]] + parts).search(head)) or not other(head)
    lead = str(text or "")[:250]
    return not other(head) and own(lead) and not other(lead)


def _label(host):
    parts = re.sub(r"^(https?://)?(www\.)?", "", host or "").split("/")[0].split(".")
    cut = 3 if len(parts) > 2 and parts[-2] in ("co", "com", "org", "net") else 2
    return parts[-cut] if len(parts) >= cut else parts[0]


def outlet_key(item):
    name = _label(str(item.get("url") or ""))
    if name in ("google", ""):                        # a Google News link: the publisher is named by the feed
        name = _label(item["domain"]) if item.get("domain") else str(item.get("outlet") or "")
    key = re.sub(r"[^a-z0-9]", "", re.sub(r"^the\s+|\(.*?\)", "", name.lower()))
    return OUTLET_ALIAS.get(key, key)


def evidence_for(c, items, conflicts, table, u, today):
    """The reports that may change this card: recent, from a listed outlet, naming this conflict, about fighting or a
    ceasefire. Statements, votes and analysis do not count."""
    out, seen = [], set()
    for x in items or []:
        url = str(x.get("url") or "")
        title = str(x.get("title") or "").strip()
        tier = u.tier_of(url)
        when = u.parse_pub_date(x.get("published_date") or x.get("published") or "")
        d = when.date() if when else u.extract_date_from_url(url)
        key = url.split("?")[0].rstrip("/")
        if not url.startswith("http") or key in seen or tier is None or not d or not 0 <= (today - d).days <= MAX_AGE_DAYS:
            continue
        body = str(x.get("content") or "")[:1500]      # read for dates only (attack_days)
        content = str(x.get("content") or "")[:300]
        if not names_conflict(title, c, conflicts, table, content):
            continue
        if rss_sources.report_kind({"title": title, "summary": content}) == "fighting":
            kind = "fighting"
        elif event_kind.CEASE.search(title) and TRUCE_DONE.search(title):
            kind = "ceasefire"
        else:
            continue
        seen.add(key)
        out.append({"title": title, "url": url, "content": content, "body": body, "date": d.isoformat(), "tier": tier,
                    "outlet": outlet_key(x), "kind": kind,
                    "name": re.sub(r"\s*\(.*?\)", "", str(x.get("outlet") or "")) or re.sub(r"^https?://(www\.)?([^/]+).*", r"\2", url)})
    out.sort(key=lambda e: e["date"], reverse=True)
    out.sort(key=lambda e: e["tier"])
    per, top = {}, []
    for e in out:
        per[e["outlet"]] = per.get(e["outlet"], 0) + 1
        if per[e["outlet"]] <= 2:
            top.append(e)
    return top[:10]


def independent(reports):
    """How many outlets tell it in their own words: a wire story reprinted under the same headline counts once."""
    words = lambda t: set(re.findall(r"[a-z0-9]+", t.lower()))
    stories, outlets = [], set()
    for r in reports:
        w = words(r["title"])
        if any(w and s and len(w & s) / len(w | s) >= 0.8 for s in stories):
            continue
        stories.append(w)
        outlets.add(r["outlet"])
    return len(outlets)


def confirmed_kinds(ev):
    return sorted(k for k in ("fighting", "ceasefire")
                  if independent([e for e in ev if e["kind"] == k]) >= 2 and any(e["kind"] == k and e["tier"] <= 2 for e in ev))


# ------------------------------------------------------------------ when is a card checked
FOUGHT = re.compile(r"\b(air ?strikes?|strikes?|struck|attacked|attacks|clash\w*|fighting|offensive|shell(?:ed|ing)|"
                    r"bomb(?:ed|ing|ings)|combat)\b", re.I)


# only "nothing has happened yet" wording: a "pause" or "lull" after fighting can be perfectly true
NOT_BEGUN = re.compile(r"\b(no (?:combat|fighting|hostilities|armed)|not yet established|threats? of|threatens? (?:invasion|to))\b", re.I)


def unanswered(c):
    """A line that still reads as if nothing had happened, with no word of any fighting in it."""
    return any(NOT_BEGUN.search(s) and not FOUGHT.search(NOT_BEGUN.sub(" ", s)) for s in (str(c.get(k) or "") for k in LINES))


def contradicts(c, kinds):
    return "fighting" in kinds and bool(QUIET.search(" ".join(str(c.get(k) or "") for k in LINES)))


def due(c, ev, kinds, today):
    """-> priority (lower first) or None."""
    if not kinds:
        return None
    card = c.get("card") or {}
    checked = card.get("checked")
    reference = c.get("live") is False
    if not checked:
        return (0 if contradicts(c, kinds) and not reference else 1, "")
    if checked == today.isoformat():
        return None
    if not reference and "fighting" in kinds and unanswered(c):
        return (0, checked)              # asked again every day until the card says what happened; no newer report needed
    newest = max(e["date"] for e in ev)
    age = (today - date.fromisoformat(checked)).days
    new_kind = bool(set(kinds) - set(card.get("kinds") or []))
    if newest <= str(card.get("seen") or ""):
        return None
    if not reference and contradicts(c, kinds):
        return (0, checked)
    return (2, checked) if new_kind or age >= RECHECK_DAYS else None


# ------------------------------------------------------------------ prompts
def _listing(ev):
    return "\n".join(f"[{i}] {e['date']} | {e['outlet']} | {e['title']} — {e['content']}" for i, e in enumerate(ev, 1))


def _head(c, today, lines):
    return (f"Today is {today.isoformat()}.\nMap card \"{c['name']}\" (id {c['id']}). Parties: {c.get('who', '')}\n"
            + "".join(f"{k}: {c.get(k, '')}\n" for k in lines))


def writer_prompt(c, ev, today):
    if c.get("live") is False:
        return (_head(c, today, ("what", "how")) + f"""
Reports:
{_listing(ev)}

This is a background entry. In one neutral sentence (max {LATEST_MAX} characters), with the date (not a weekday), say what these reports
say has happened recently in THIS conflict. Use only the reports. No casualty figures.
"same_conflict" is false if the reports are about another conflict or other parties.
Return ONLY JSON: {{"same_conflict": true, "outdated": true, "latest": "...", "reports": {{"latest": [1, 2]}}}}""")
    return (_head(c, today, LINES) + f"""
Reports:
{_listing(ev)}

Is a line on the card now wrong or out of date because of something these reports say has happened?
Rules:
- Use only these reports and the card. No outside knowledge. Use no name, number or date that is not written there.
- Change a line only if it is out of date. Otherwise return it exactly as it is.
- A line that speaks only of threats, or says nothing has happened yet, is out of date once these reports show fighting.
- Every change must be stated by reports from at least two different outlets.
- Keep the start dates and history on the card that are still right, and add the new development.
- Never write a weekday, "today" or "yesterday".
- Date new attacks as "strikes on December 28, 2026" (full date). The site adds "latest ..." itself if more follow.
- Neutral wording. No casualty figures. Do not say something is ongoing or over unless the reports say so.
- Max characters: what {LINES['what']}, when {LINES['when']}, how {LINES['how']}.
"same_conflict" is false if the reports are about another conflict or other parties.
Return ONLY JSON: {{"same_conflict": true, "outdated": false, "what": "...", "when": "...", "how": "...",
"reports": {{"what": [], "when": [], "how": []}}}}""")


def checker_prompt(c, changes, ev, today):
    shown = "latest" not in changes
    proposed = "".join(f"{k}: {v}\n" for k, v in changes.items())
    return (_head(c, today, LINES if shown else ("what", "how")) + f"""
Proposed new line(s):
{proposed}
Reports:
{_listing(ev)}

You are the second check before this is published; be strict. For each proposed line, list the numbers of the reports
that state its new facts. "ok" is false if any fact in it is in neither the reports nor the card, if it drops a fact
that is still correct, if it overstates what happened, or if it is about other parties.
Return ONLY JSON: {{"same_conflict": true, "lines": {{"<line name>": {{"ok": true, "reports": [1, 2]}}}}}}""")


# ------------------------------------------------------------------ checks in code (no model is taken at its word)
def _cited(numbers, ev):
    out = []
    for n in numbers if isinstance(numbers, list) else []:
        try:
            i = int(n)
        except (TypeError, ValueError):
            continue
        if 1 <= i <= len(ev) and ev[i - 1] not in out:
            out.append(ev[i - 1])
    return out


def _date_words(iso):
    d = date.fromisoformat(iso)
    m = MONTHS[d.month - 1]
    return f"{iso} {d.day} {m} {d.year} {m} {d.day}, {d.year} {m[:3]} {d.day}"


def _norm(text):
    return re.sub(r"\bU\.S\.(A\.)?", "US", str(text or "")).replace("’", "'")


def _full_dates(text):
    return {(m.group(1).lower()[:3], int(m.group(2)), m.group(3)) for m in FULL_DATE.finditer(text or "")}


def problem(name, new, c, cited):
    """Why this new line may not be published, or None."""
    old = str(c.get(name) or "")
    limit = LATEST_MAX if name == "latest" else LINES[name]
    if not new or len(new) > limit:
        return "empty or too long"
    if independent(cited) < 2 or not any(e["tier"] <= 2 for e in cited):
        return "not backed by two outlets (one of them Tier 1 or 2)"
    card = _norm(" ".join(str(c.get(k) or "") for k in ("name", "who", "what", "when", "how")))
    corpus = card + " " + _norm(" ".join(f"{e['title']} {e['content']} {_date_words(e['date'])}" for e in cited))
    low = corpus.lower()
    text = _norm(new)
    figures = lambda s: {n.replace(",", "") for n in re.findall(r"\d+(?:,\d{3})*", s)}
    missing = figures(text) - figures(corpus)
    if missing:
        return f"a number or date that no report gives ({', '.join(sorted(missing))})"
    starts = {m.end() for m in re.finditer(r"(^|[.;:]\s+|[—–]\s*)", text)}
    for m in re.finditer(r"\b[A-Z][A-Za-z']{2,}", text):           # 'US-Israeli' is checked part by part
        word = re.sub(r"'s$", "", m.group(0))
        if m.start() not in starts and word.lower() not in low:
            return f"a name that no report gives ({word})"
    if TOLL.search(new) and not TOLL.search(old):
        return "casualty figures do not belong in a card line"
    loaded = {w.lower() for w in LOADED.findall(new)} - {w.lower() for w in LOADED.findall(old)}
    if loaded:
        return f"loaded wording ({', '.join(sorted(loaded))})"
    if name == "when" and not _full_dates(old) <= _full_dates(new):
        return "drops a date that was on the card"
    return None


def _clean(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def check_card(c, ev, kinds, today, ask):
    """One card. -> (lines changed, note). Raises when the models could not be asked (try again next run)."""
    reference = c.get("live") is False
    taken = set()
    proposal, _ = ask("B", writer_prompt(c, ev, today), taken)
    card = dict(c.get("card") or {})
    card.update(checked=today.isoformat(), seen=max(e["date"] for e in ev), kinds=kinds)
    changes = {}
    if proposal.get("same_conflict") is True and proposal.get("outdated") is True:
        for name in (("latest",) if reference else LINES):
            new = day_words.dated(_clean(proposal.get(name)), [], today)     # card lines stay on: no weekdays
            old = card.get("latest") if name == "latest" else c.get(name)
            if new and new != _clean(old) and not (name == "what" and WAR_WATCH_MARK in str(old)):
                changes[name] = new
    if not changes:
        c["card"] = card
        return [], ("reports are about something else" if proposal.get("same_conflict") is not True else "still accurate")

    verdict, _ = ask("A", checker_prompt(c, changes, ev, today), taken)      # another model family (`taken`)
    c["card"] = card
    if verdict.get("same_conflict") is not True:
        return [], "rejected: second model says the reports are about something else"
    accepted, used, why = {}, [], []
    lines = verdict.get("lines") if isinstance(verdict.get("lines"), dict) else {}
    cites = proposal.get("reports") if isinstance(proposal.get("reports"), dict) else {}
    for name, new in changes.items():
        v = lines.get(name) if isinstance(lines.get(name), dict) else {}
        first, second = _cited(cites.get(name), ev), _cited(v.get("reports"), ev)
        if v.get("ok") is not True:
            why.append(f"{name}: not confirmed by the second model")
            continue
        if independent(second) < 2:
            why.append(f"{name}: second model found only one outlet")
            continue
        bad = problem(name, new, c, first)
        if bad:
            why.append(f"{name}: {bad}")
            continue
        accepted[name] = new
        used += [e for e in first if e not in used]
    if not accepted:
        return [], "rejected: " + "; ".join(why)
    before = {}
    for name, new in accepted.items():
        if name == "latest":
            card["latest"] = new
        else:
            before[name] = c.get(name)
            c[name] = new
    used.sort(key=lambda e: e["tier"])
    pick, outlets = [], set()
    for e in used:
        if e["outlet"] not in outlets:
            outlets.add(e["outlet"])
            pick.append({"label": f"{e['name']}: {e['title']}"[:160], "url": e["url"]})
    card.update(updated=today.isoformat(), sources=pick[:3])
    if before:
        card["before"] = before
    return sorted(accepted), "not changed: " + "; ".join(why) if why else ""


# ------------------------------------------------------------------ statements that fighting has made false
# "no combat yet" is untrue once two outlets report fighting. Removing it adds nothing, so no model is asked.
NOT_YET = re.compile(r"\s*[;,]?\s*\bno (?:combat|fighting|hostilities)(?: has (?:begun|started|occurred))? (?:yet|so far)\b"
                     r"(?=\s*(?:[;,.)]|$))", re.I)       # only a whole statement, never part of a longer one
# hand-written wording that was wrong from the start; replaced once, only while the line is still exactly this
WRONG_LINES = {("cuba", "when", "2024 (threats announced); no combat yet"):
               "Threats from January 2026; US military strikes on December 28, 2026"}


def drop_false(c, ev, kinds, today):
    """-> names of the lines corrected. The card shows the reports of the fighting as its sources."""
    if "fighting" not in kinds or "ceasefire" in kinds:      # after a truce "no fighting so far" may well be true
        return []
    fixed = {}
    for name in LINES:
        old = str(c.get(name) or "")
        new = WRONG_LINES.get((c.get("id"), name, old)) or NOT_YET.sub("", old).strip(" ;,")
        if new and new != old:
            fixed[name] = new
    if not fixed:
        return []
    card = c.setdefault("card", {})
    card["before"] = dict(card.get("before") or {}, **{name: c.get(name) for name in fixed})
    c.update(fixed)
    pick, outlets = [], set()
    for e in sorted(ev, key=lambda e: e["tier"]):
        if e["outlet"] not in outlets:
            outlets.add(e["outlet"])
            pick.append({"label": f"{e['name']}: {e['title']}"[:160], "url": e["url"]})
    card.update(updated=today.isoformat(), sources=pick[:3])
    return sorted(fixed)


# ------------------------------------------------------------------ one day of attacks, or a continuing campaign?
def follow_attacks(c, ev, table, today):
    """Word "When" after the days on which attacks are confirmed (scripts/attack_days.py). -> True if it changed."""
    old = str(c.get("when") or "")
    if not attack_days.LINE.search(old):
        return False
    words = (table.get(c.get("id")) if isinstance(table, dict) else None) or _name_parts(c.get("name"))
    days = attack_days.confirmed([e for e in ev if e["kind"] == "fighting"], _phrase([w.lower() for w in words]),
                                 today, independent)
    card = dict(c.get("card") or {})
    new = attack_days.word_line(old, card, days, today)
    if days:
        print(f"  [card] {c['name']}: attack days two outlets date: {', '.join(d.isoformat() for d in sorted(days))}")
    changed = new != old and len(new) <= LINES["when"]
    if changed:
        c["when"] = new
        card["before"] = dict(card.get("before") or {}, when=old)
        card["updated"] = today.isoformat()
        pick = {r["outlet"]: {"label": f"{r['name']}: {r['title']}"[:160], "url": r["url"]}
                for d in sorted(days) for r in days[d]}
        if pick:
            card["sources"] = list(pick.values())[-3:]
    if card:
        c["card"] = card
    return changed


# ------------------------------------------------------------------ the run
def run(conflicts, gathered, u, feeds, table, today, started=None, radar_path="data/radar.json"):
    """gathered: conflict id -> the reports this run already read. -> number of cards changed. Never raises."""
    changed = 0
    try:
        flagged = set()
        try:
            with open(radar_path, encoding="utf-8") as f:
                radar = json.load(f)
            if (today - date.fromisoformat(str(radar.get("updated"))[:10])).days <= 2:
                flagged = {r.get("conflict") for r in radar.get("places", [])
                           if r.get("status") == "reference" and r.get("fighting", 0) >= 2 and r.get("outlets", 0) >= 2}
        except (OSError, ValueError, TypeError):
            pass
        late = lambda: started is not None and time.monotonic() - started > u.RUN_SOFT_DEADLINE_S + EXTRA_SECONDS
        queue, read = [], []
        for c in conflicts:
            card = c.get("card") or {}
            if card.get("latest") and (today - date.fromisoformat(card["updated"])).days > LATEST_KEEP_DAYS:
                card.pop("latest")
                card.pop("sources", None)
            if c.get("live") is False:
                if c.get("name") not in flagged or card.get("checked") == today.isoformat() or late():
                    continue
                words = {c["id"]: [p.lower() for p in _name_parts(c.get("name"))]}
                items = rss_sources.items_for(c, feeds, words) if feeds is not None else []
                items += candidates.ddg_results(f"{c['name']} fighting attack", u.tier_of)
                for x in items:
                    if x.get("tier_override"):
                        u.TIER_OVERRIDES[x["url"]] = x["tier_override"]
                ev = evidence_for(c, items, conflicts, {}, u, today)
            else:
                ev = evidence_for(c, gathered.get(c.get("id")), conflicts, table, u, today)
            kinds = confirmed_kinds(ev)
            if c.get("live") is not False:
                read.append((c, ev))
            if c.get("live") is not False:
                wrong = drop_false(c, ev, kinds, today)
                if wrong:
                    changed += 1
                    print(f"  [card] {c['name']}: removed wording that fighting has made false ({', '.join(wrong)})")
            rank = due(c, ev, kinds, today)
            if rank is not None:
                queue.append((rank, len(queue), c, ev, kinds))
        queue.sort(key=lambda q: q[:2])
        for n, (_, _, c, ev, kinds) in enumerate(queue):
            if n >= MAX_PER_RUN or late():
                print(f"Card check: {len(queue) - n} card(s) wait for the next run")
                break
            try:
                lines, note = check_card(c, ev, kinds, today, u.run_researcher)
            except Exception as e:
                print(f"  [card] {c['name']}: not checked, will retry ({str(e)[:120]})")
                continue
            if lines:
                changed += 1
                print(f"  [card] {c['name']}: updated {', '.join(lines)} from {len(c['card']['sources'])} outlet(s)"
                      + (f" ({note})" if note else ""))
                for name in lines:
                    print(f"  [card]   {name}: {c['card']['latest'] if name == 'latest' else c[name]}")
            else:
                print(f"  [card] {c['name']}: {note}")
        for c, ev in read:                      # last, so a line a model has just written is checked too
            if follow_attacks(c, ev, table, today):
                changed += 1
                print(f"  [card] {c['name']}: when -> {c['when']}")
    except Exception as e:
        print(f"WARN card check skipped: {e}")
    return changed
