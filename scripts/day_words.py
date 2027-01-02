"""Weekdays go stale ("on Thursday" stays on a card for days) and a model can hang one on the wrong act.

A weekday becomes a date only when a report uses the same weekday after the same word, about the same subject, and every
such report gives the same date. Otherwise only the weekday phrase is removed; the sentence stays. "since/until/by
Friday" is left as written when it cannot be dated, because removing it would change the meaning. Free: no model, no
search."""

import re
from datetime import date, timedelta

DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
MONTHS = ("January February March April May June July August September October November December").split()
BOUNDARY = {"since", "until", "till", "into", "by", "before", "after", "from"}
# \s everywhere: summaries often carry non-breaking spaces ("23 December")
PHRASE = re.compile(
    r"(?P<more>\s*,?\s*\b(?:and\s+again|most\s+recently)\s+)?"
    r"(?P<lead>\b(?:overnight\s+into|overnight\s+on|in\s+the\s+early\s+hours\s+of|early\s+on|late\s+on|early|late|on|since|"
    r"until|till|into|by|before|after|from)\s+)?"
    r"(?P<rel>\b(?:last|this|next)\s+)?"
    r"(?<!Good )(?<!Black )(?<!Bloody )(?<!Easter )(?<!Palm )(?<!Ash )(?<!Holy )"
    r"\b(?P<day>(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day)\b(?P<own>['\u2019]s\b)?"
    r"(?P<part>\s+(?:morning|afternoon|evening|night)\b)?", re.I)
# already carries its date, or is a name and not a time
LEAVE = re.compile(r",?\s+(?:\d{1,2}(?:st|nd|rd|th)?\s+(?:%s)|(?:%s)\s+\d)|,?\s+(?:prayers?|mosque|sermon|agreement)\b"
                   % ("|".join(MONTHS), "|".join(MONTHS)), re.I)
# "Friday and Saturday", "Monday to Wednesday", "Thursday into Friday": cutting one half would garble both
_ANY = r"(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day"
PAIR_AFTER = re.compile(rf"\s*(?:and|or|to|through|into|-|\u2013)\s+(?:on\s+)?{_ANY}\b", re.I)
PAIR_BEFORE = re.compile(rf"{_ANY}(?:\s+(?:morning|night))?\s*(?:and|or|to|through|into|-|\u2013)\s*$", re.I)
SAID = re.compile(r"\b(?:said|says|announced|reported|confirmed|told|warned|claimed|added|stated) $", re.I)
AHEAD = re.compile(r"\b(?:will|would|expected|scheduled|set to|due to|plans?|planned|upcoming)\b", re.I)
COMMON = set("that with from after before this have been were their they over into said says about also amid against "
             "more than which while when where".split()) | set(DAYS) | {m.lower() for m in MONTHS}


def _sentences(text):
    return [s for s in re.split(r"(?<=[.!?])\s+|\n+", str(text or "").strip()) if s]


def _subject(sentence):
    return {w[:6] for w in re.findall(r"[a-z]{4,}", sentence.lower()) if w not in COMMON}


def _anchor(sentence, m):
    """The word the weekday hangs on: 'strike on Havana on Thursday' -> havana, 'officials said Thursday' -> said."""
    before = re.findall(r"[a-z]+", sentence[:m.start()].lower())
    if before:
        return before[-1][:6]
    return "^" + (re.findall(r"[a-z]+", sentence[m.end():].lower()) or [""])[0][:6]


def _day_of(x, u):
    try:
        if x.get("date"):
            return date.fromisoformat(str(x["date"])[:10])
        d = u.parse_pub_date(x.get("published_date") or x.get("published") or "")
        return d.date() if d else u.extract_date_from_url(str(x.get("url") or ""))
    except (ValueError, TypeError, AttributeError):
        return None


def _resolve(sentence, m, reports, today):
    """The date this weekday means, or None when the reports do not settle it."""
    if (m["rel"] or "").strip().lower() == "next" or AHEAD.search(sentence[:m.start()]):
        return None
    want, anchor, subject, found = m["day"].lower(), _anchor(sentence, m), _subject(sentence), set()
    for published, text in reports:
        for s in _sentences(text):
            for n in PHRASE.finditer(s):
                if n["day"].lower() != want or _anchor(s, n) != anchor or AHEAD.search(s) or len(subject & _subject(s)) < 3:
                    continue
                back = (published.weekday() - DAYS.index(want)) % 7
                found.add(None if back == 6 else published - timedelta(days=back))   # 6: could be tomorrow elsewhere
    d = found.pop() if len(found) == 1 else None
    return d if d and d <= today else None


def _rewrite(sentence, m, d, today):
    """-> the text that replaces the match, or None to leave it as written."""
    word = " ".join((m["lead"] or "").lower().split())
    lead, part = (word + " " if word else ""), (m["part"] or "").strip().lower()
    when = f"{d.day} {MONTHS[d.month - 1]}" + (f" {d.year}" if d.year != today.year else "") if d else ""
    if m["own"]:                                                  # "Thursday's strike"
        start = "" if sentence[:m.start()].lower().endswith("the ") and not lead else "the "
        return lead + start + (when + " " if when else "")
    if not d:
        if word in BOUNDARY:
            return None
        return "overnight" if word.startswith("overnight") else ""
    if part:
        return (lead if word in BOUNDARY else "on ") + f"the {part} of {when}"
    if word in ("", "on"):
        return f"on {when}"
    if word in ("early", "late"):
        return f"{word} on {when}"
    return lead + when


def _fix(sentence, reports, today):
    pos = 0
    while True:
        m = PHRASE.search(sentence, pos)
        if not m:
            return sentence
        pos = m.end()
        timed = m["lead"] or m["rel"] or m["own"] or m["part"] or SAID.search(sentence[:m.start()])
        before, after = sentence[:m.start()], sentence[m.end():]
        if not timed or LEAVE.match(after) or PAIR_AFTER.match(after) or PAIR_BEFORE.search(before):
            continue
        d = _resolve(sentence, m, reports, today)
        new = _rewrite(sentence, m, d, today)
        if new is None:
            continue
        if d:                                                     # "and again", "most recently" go only with the day
            new = (m["more"] or "") + new
        head, tail = sentence[:m.start()], sentence[m.end():]
        if m["own"]:
            tail = tail.lstrip()
        if not head:
            tail = tail if new else re.sub(r"^[,\s]+", "", tail)
            if new:
                new = new[0].upper() + new[1:]
            else:
                tail = tail[:1].upper() + tail[1:]
        elif not new:
            head = head.rstrip()
            if tail[:1] not in ("", ",", ".", ";", ":", " ", "!", "?", ")"):
                head += " "
            if head.endswith(",") and tail.startswith(","):          # ", on Friday," goes with both commas
                head, tail = head[:-1], tail[1:]
            elif head.endswith("(") and tail.startswith(")"):
                head, tail = head[:-1].rstrip(), tail[1:]
        pos = len(head) + len(new)
        sentence = head + new + tail


def dated(text, items, today, u=None):
    """`text` with weekdays turned into dates where `items` (the reports read) settle them, and removed where not."""
    if not PHRASE.search(str(text or "")):
        return text
    reports = []
    for x in items or []:
        published = _day_of(x, u)
        if published:
            reports.append((published, f"{x.get('title') or ''}. {x.get('content') or ''}"))
    return " ".join(_fix(s, reports, today) for s in _sentences(text))
