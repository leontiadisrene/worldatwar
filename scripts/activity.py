"""Is there fighting now in a reference-only entry?  Checked against UCDP's monthly counts.

UCDP Candidate Events (Uppsala University, CC BY 4.0): free CSV downloads, no key, no search credits, no AI.
War WATCH says whether a conflict legally exists; a legal status alone never makes a war. A reference entry is shown
as an Active war when UCDP records at least MIN_DEATHS battle-related and civilian deaths, in at least two of its
newest three months. Anything wrong (site down, format changed) leaves every dot as it was.
"""
import csv
import io
import re
import urllib.request
from datetime import date, datetime, timedelta, timezone

PAGE = "https://ucdp.uu.se/downloads/"
BASE = "https://ucdp.uu.se/downloads/candidateged/"
MIN_DEATHS = 25            # UCDP's own yearly threshold for an active conflict, here asked of three months
MONTHS = 3
REFRESH_DAYS = 7           # the files change monthly
STALE_MONTHS = 5           # counts older than this say nothing about "now"
NEEDED = ("id", "country", "side_a", "side_b", "date_start", "best")

# Entry name -> UCDP country name(s). Anything not listed matches its own name.
COUNTRY = {"Yemen": ("Yemen (North Yemen)", "Yemen"), "DR Congo": ("DR Congo (Zaire)",),
           "Myanmar": ("Myanmar (Burma)",), "Morocco–Western Sahara": ()}
# Entries that are a fight between two states: only fighting between those two governments counts.
STATES = {"ww_georgia_russian_federati": ("Georgia", "Russia"), "ww_moldova_russian_federati": ("Moldova", "Russia"),
          "ww_cyprus_turkiye": ("Cyprus", "Turkey"), "ww_ethiopia_sudan": ("Ethiopia", "Sudan")}
SIDES = {"ww_morocco_western_sahara": "POLISARIO"}


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "worldatwar (public conflict map)"})
    with urllib.request.urlopen(req, timeout=120) as r:
        return r.read().decode("utf-8-sig", "replace")


def file_links(page):
    # the same page also lists protest files (vpp/GEDEvent_...), which are not in the candidate folder
    names = re.findall(r"(?<!vpp/)GEDEvent_v\d+(?:_\d+)+\.csv", page or "")
    return [BASE + n for n in dict.fromkeys(names)]


def read_rows(text):
    reader = csv.DictReader(io.StringIO(text))
    missing = [c for c in NEEDED if c not in (reader.fieldnames or [])]
    if missing:
        raise ValueError(f"UCDP file is missing columns {missing}; got {reader.fieldnames}")
    return list(reader)


def recent(rows):
    """-> (rows of the newest MONTHS months, 'YYYY-MM' of the newest), each event once."""
    rows = list({r["id"]: r for r in rows if re.match(r"\d{4}-\d{2}", r.get("date_start") or "")}.values())
    if not rows:
        return [], None
    months = sorted({r["date_start"][:7] for r in rows})[-MONTHS:]
    return [r for r in rows if r["date_start"][:7] in months], months[-1]


def _matches(c, row):
    cid, sides = c.get("id"), f"{row.get('side_a')} | {row.get('side_b')}"
    if cid in STATES:
        return all(f"Government of {s}" in sides for s in STATES[cid])
    if cid in SIDES:
        return SIDES[cid] in sides.upper()
    name = c.get("name") or ""
    return row.get("country") in COUNTRY.get(name, (name,))


def count(c, rows):
    mine = [r for r in rows if _matches(c, r)]
    deaths = sum(int(float(r.get("best") or 0)) for r in mine)
    months = len({r["date_start"][:7] for r in mine if float(r.get("best") or 0) > 0})
    return {"events": len(mine), "deaths": deaths, "active": deaths >= MIN_DEATHS and months >= 2}


def _too_old(through, today):
    y, m = int(through[:4]), int(through[5:7])
    return (today.year - y) * 12 + today.month - m > STALE_MONTHS


def _legally_ongoing(c):
    rows = (c.get("reference") or {}).get("conflicts") or []
    return any(isinstance(r, dict) and r.get("status") == "ongoing" and not r.get("separate") for r in rows)


def apply(conflicts, today=None, fetch=_get, log=print):
    """Set tier and c['activity'] on reference entries. -> number of dots that changed."""
    today = today or datetime.now(timezone.utc).date()
    refs = [c for c in conflicts if c.get("live") is False and _legally_ongoing(c)]
    if not refs:
        return 0
    week_ago = (today - timedelta(days=REFRESH_DAYS)).isoformat()
    if all((c.get("activity") or {}).get("checked", "") > week_ago for c in refs):
        return 0
    links = file_links(fetch(PAGE))
    if not links:
        raise ValueError("no UCDP candidate files found on the downloads page")
    rows = []
    for url in links:
        rows += read_rows(fetch(url))
    rows, through = recent(rows)
    if not through or _too_old(through, today):
        raise ValueError(f"newest UCDP data is from {through}; too old to describe the present")
    if len(rows) < 500:                    # the world records thousands of events a quarter: this would be a broken file
        raise ValueError(f"only {len(rows)} UCDP events in {MONTHS} months; not trusted")
    changed = 0
    for c in refs:
        n = count(c, rows)
        c["activity"] = {"source": "UCDP", "through": through, "months": MONTHS, "events": n["events"],
                         "deaths": n["deaths"], "checked": today.isoformat()}
        tier = "war" if n["active"] else "flash"
        if c.get("tier") != tier:
            changed += 1
            c["tier"] = tier
        log(f"  [ucdp] {c.get('name')}: {n['deaths']} deaths in {n['events']} events to {through} -> {tier}")
    return changed
