"""Did the attacks stop after the first day, or did they go on?

The event log cannot answer this: a later article about one strike is often logged under the article's date. So a day
counts only when two outlets each have a sentence that names the place, reports an attack AND dates it to that day.
Looking back ("after Monday's strike"), reactions, threats and denials do not count.

The card's wording follows the confirmed days; no model chooses it:
  "strikes on D"               no other day is confirmed (true whether or not more follows)
  "strikes from D, latest D2"  attacks confirmed on more than one day; D is the earliest, D2 the newest
Free: no model, no search."""

import re
from datetime import date, timedelta

import day_words

MONTHS = day_words.MONTHS
RECENT = 45          # a start older than this that was never tracked is history: left as written
KEEP = 14            # confirmed days remembered per card (the first one and the newest)

_MONTH = (r"(Jan(?:uary|\.)?|Feb(?:ruary|\.)?|Mar(?:ch|\.)?|Apr(?:il|\.)?|May|June?|July?|Aug(?:ust|\.)?|"
          r"Sep(?:tember|t\.|\.)?|Oct(?:ober|\.)?|Nov(?:ember|\.)?|Dec(?:ember|\.)?)")
EXPLICIT = re.compile(rf"\bon\s+(?:{_MONTH}\s+(\d{{1,2}})\b|(\d{{1,2}})\s+{_MONTH})", re.I)
ATTACK = re.compile(r"\b(?:struck|strikes?|airstrikes?|attack(?:s|ed)?|bomb(?:s|ed|ing|ings)?|shell(?:ed|ing)|"
                    r"raid(?:s|ed)?|hit|fired)\b", re.I)
# the sentence is about an earlier, possible or denied attack, not a new one
NOT_NEW = re.compile(
    r"\b(?:no|not|if|might|could|would|will|after|since|following|earlier|(?-i:may)|plan(?:s|ned|ning)?|"
    r"(?:condemn|critici[sz]|denounc|react|respond|discuss|detain|protest|investigat|anniversar|aftermath|response|"
    r"defend|mourn|inspect|treat|reopen|repair|tour(?:s|ed)?\b|footage|video|image|photo|meet|vot(?:e|ed|es|ing)\b|"
    r"threat|warn|vow|expect|fear|den(?:y|ies|ied))\w*|last (?:week|month))\b", re.I)
# the date must hang on the attack itself, not on whatever else happened that day
_VERB = r"(?:struck|bombed|hit|attacked|shelled|raided|pounded|targeted|fired)"
_NOUN = r"(?:airstrikes?|strikes?|attacks?|raids?|shelling|bombing|barrage)"
DID = re.compile(rf"\b(?:{_VERB}|(?:launched|carried out|conducted|unleashed)\b[^,.;]{{0,40}}?\b{_NOUN})\b(?P<gap>[^,.;]{{0,60}})$", re.I)
TOLL = re.compile(rf"\b(?:killed|wounded|injured|dead)\b[^.;]{{0,60}}\b{_NOUN}\b[^,.;]{{0,40}}$", re.I)
NAMED = re.compile(rf"\b{_NOUN}\b(?P<gap>[^,.;]{{0,40}})$", re.I)
THEN = re.compile(r"\s*,?\s*(?:has |have )?(?:killed|hit|struck|wounded|targeted|destroyed)\b", re.I)
FIRST = re.compile(rf"\s*,?(?P<gap>[^.;]{{0,60}}?)\b{_VERB}\b", re.I)          # "On Friday, jets struck"
OTHER = re.compile(r"\b(?:was|were|is|are|been|being|has|have|had|show\w*|taken|said|says|visit\w*|held|met|gathered|"
                   r"released|published|spoke|reported|confirmed|described)\b", re.I)
NOW = re.compile(r"\b(overnight|today|this morning|yesterday)\b", re.I)
GOOD_LEADS = {"on", "early", "late", "early on", "late on", "overnight into", "overnight on", "in the early hours of"}
LINE = re.compile(r"\b((?:air)?strikes?|attacks|bombings?)\s+(on|from|since)\s+((?:%s) \d{1,2}, \d{4})"
                  r"(?:, latest ((?:%s) \d{1,2}, \d{4}))?" % ("|".join(MONTHS), "|".join(MONTHS)))


def _parse(text):
    month, day, year = re.match(r"(\w+) (\d+), (\d+)", text).groups()
    return date(int(year), MONTHS.index(month) + 1, int(day))


def _write(d):
    return f"{MONTHS[d.month - 1]} {d.day}, {d.year}"


def _attached(before, after):
    """Is the date between `before` and `after` the date of the attack itself?"""
    if TOLL.search(before):                                               # "5 were killed in strikes on Gaza <day>"
        return True
    did = DID.search(before)
    if did and not OTHER.search(did["gap"]):
        # "the yard hit by strikes <day>" dates whatever was done to the yard; "was hit by" is the attack
        return not did["gap"].startswith(" by ") or bool(re.search(r"\b(?:was|were|been)\s+$", before[:did.start()]))
    named = NAMED.search(before)
    if named and not OTHER.search(named["gap"]) and THEN.match(after):    # "strikes on Kyiv <day> killed"
        return True
    first = FIRST.match(after)
    return not before.strip() and bool(first) and not OTHER.search(first["gap"])


def _days_in(sentence, published):
    """-> the days this sentence puts an attack on."""
    if not ATTACK.search(sentence) or NOT_NEW.search(sentence):
        return set()
    dated_by = lambda m: _attached(sentence[:m.start()], sentence[m.end():])
    found, has_date = set(), False
    for m in day_words.PHRASE.finditer(sentence):
        has_date = True
        lead = " ".join((m["lead"] or "").lower().split())
        if m["own"] or m["rel"] or (lead not in GOOD_LEADS and not m["part"]) or not dated_by(m):
            continue
        back = (published.weekday() - day_words.DAYS.index(m["day"].lower())) % 7
        if back != 6:
            found.add(published - timedelta(days=back))
    for m in EXPLICIT.finditer(sentence):
        has_date = True
        name, number = (m[1], m[2]) if m[1] else (m[4], m[3])
        month = next(i for i, full in enumerate(MONTHS, 1) if full.lower().startswith(name.lower()[:3]))
        try:
            d = date(published.year, month, int(number))
            d = d if d <= published else d.replace(year=d.year - 1)
        except ValueError:
            continue
        if dated_by(m):
            found.add(d)
    if not has_date:
        for m in NOW.finditer(sentence):
            if dated_by(m):
                found.add(published - timedelta(days=1 if m[1].lower() == "yesterday" else 0))
    return {d for d in found if 0 <= (published - d).days <= 14}       # older dates are history


def confirmed(reports, names, today, independent):
    """-> {day: the reports that date an attack to it}, only days that two outlets give (one of them Tier 1 or 2)."""
    days = {}
    for r in reports:
        published = date.fromisoformat(r["date"])
        text = f"{r['title']}. {r.get('body') or r.get('content') or ''}"
        for s in re.split(r"(?<=[.!?])\s+(?=[A-Z\"'\u201c])|\n+", text):       # not at "Dec. 28"
            if names.search(s):
                for d in _days_in(s, published):
                    if d <= today and r not in days.setdefault(d, []):
                        days[d].append(r)
    return {d: rs for d, rs in days.items() if independent(rs) >= 2 and any(r["tier"] <= 2 for r in rs)}


def word_line(line, card, days, today):
    """-> the "When" line rewritten to match the confirmed days, or the line unchanged. Updates the card's memory."""
    m = LINE.search(line or "")
    if not m:
        return line
    stated = _parse(m[3])
    kept = {date.fromisoformat(d) for d in card.get("attack_days") or []}
    if not kept and (today - stated).days > RECENT:
        return line
    kept |= set(days)
    if kept:
        ordered = sorted(kept)
        card["attack_days"] = [d.isoformat() for d in (ordered if len(ordered) <= KEEP else ordered[:1] + ordered[1 - KEEP:])]
    known = kept | {stated} | ({_parse(m[4])} if m[4] else set())
    first, last = min(known), max(known)
    phrase = f"{m[1]} on {_write(first)}" if first == last else f"{m[1]} from {_write(first)}, latest {_write(last)}"
    return line[:m.start()] + phrase + line[m.end():]
