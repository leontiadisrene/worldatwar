"""Pure rules for War WATCH legal rows. No network, model calls or writes."""
import calendar
import hashlib
import re
from datetime import datetime

from warwatch_geo import NAME_ALIASES


def boundary(label, today):
    """Upper bound for a month, never a claim about the exact day."""
    text = re.sub(r"^ended\s+", "", str(label or "").strip(), flags=re.I)
    if not re.fullmatch(r"(?:[0-9]{4}-[0-9]{2}(?:-[0-9]{2})?|(?:[0-9]{1,2} )?[a-zA-Z]+ [0-9]{4})", text):
        return None
    for fmt in ("%Y-%m-%d", "%d %B %Y", "%Y-%m", "%B %Y"):
        try:
            d = datetime.strptime(text, fmt).date()
        except ValueError:
            continue
        if "%d" not in fmt:
            d = d.replace(day=calendar.monthrange(d.year, d.month)[1])
        return d if d <= today else None


def legal(row, today):
    if row.get("future"):
        return "upcoming"
    if row.get("ended") is False:
        return "ongoing"
    if row.get("ended") is True and boundary(row.get("end_label"), today):
        return "ended"
    return "unknown"


def aggregate(states):
    states = list(states)
    if "ongoing" in states:
        return "ongoing"
    return "ended" if states and set(states) == {"ended"} else "unknown"


def identity(lin, row):
    return str(lin["key"]) + "/" + str(row["id"]) if row.get("id") else None


def named_party(name, text):
    base = re.sub(r"\(.*?\)", "", name).lower().strip()
    variants = {base, NAME_ALIASES.get(base, base)}
    variants.update(k for k, v in NAME_ALIASES.items() if v == base)
    variants.update(a.lower() for a in re.findall(r"\(([A-Z0-9-]{2,})\)", name))
    for variant in variants:
        phrase = " ".join(re.findall("[a-z0-9]+", variant))
        if phrase and " " + phrase + " " in text:
            return True
    return False


def event_key(lin, event):
    """Stable across ordering and classifier changes. New evidence needs new review."""
    fields = [lin["key"], event.get("date"), event.get("heading"), event.get("quote") or event.get("text")]
    return hashlib.sha256("\n".join(str(v or "") for v in fields).encode()).hexdigest()[:24]


def attribute(lin, event, rule=None):
    """Resolve against the full situation BEFORE filtering to the entry.
    A heading, a location or one shared actor alone is insufficient.
    """
    rows = lin["versions"][lin["latest"]]["conflicts"]
    quote = event.get("quote") or event.get("text") or ""
    key = event_key(lin, event)
    decisions = (rule or {}).get("event_owners", {})
    if key in decisions:
        hits = [r for r in rows if identity(lin, r) == decisions[key]
                and (not event.get("source_id") or event["source_id"] == r["id"])]
    elif event.get("source_id"):
        hits = [r for r in rows if str(r.get("id")) == str(event["source_id"])]
    elif event.get("basis") == "data":
        hits = [r for r in rows if r.get("title") and quote == r["title"] + ": " + r["end_label"]]
    else:
        hits = [r for r in rows if r.get("title") and quote.startswith(r["title"] + ":")]
        # A mention of two actors in a situation summary can describe a third
        # conflict. Require the exact row heading too, even on single-row pages.
        if not hits:
            text = " " + " ".join(re.findall("[a-z0-9]+", quote.lower())) + " "
            for row in rows:
                parties = set(row["state_parties"] + row["non_state_parties"])
                if (row["title"] and row["title"] == event.get("heading") and len(parties) == 2
                        and all(named_party(n, text) for n in parties)):
                    hits.append(row)
    owner = identity(lin, hits[0]) if len(hits) == 1 else None
    if event.get("basis") == "data" and owner and event.get("kind") == "end":
        row = hits[0]
        end = boundary(row.get("end_label"), datetime.max.date())
        if not row.get("ended") or not end or end.isoformat()[:7] != str(event.get("date"))[:7]:
            owner = None
    version = lin["versions"].get(event.get("version")) or lin["versions"][lin["latest"]]
    result = dict(event, event_key=key, lineage=lin["key"], owner=owner, url=event.get("url") or version.get("url"))
    if result.get("kind") == "end" and result.get("basis") != "data":
        if re.search(r"cease-?fire|truce|armistice|peace agreement", quote, re.I):
            result.update(kind="ceasefire", label="Ceasefire reference")
        else:
            result.update(label="Reported end (unconfirmed)")
    return result


def validated_events(lin, rule=None):
    return [attribute(lin, e, rule) for e in lin.get("timeline") or []]


def summary(rows, today, incomplete=False):
    states = [legal(c, today) for c in rows]
    if incomplete:
        states.append("unknown")
    return aggregate(states)
