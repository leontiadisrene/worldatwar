#!/usr/bin/env python3
"""Escalation score: evidence-anchored, not a number the AI keeps repeating.

Why this exists
---------------
The old score was one number that the models were shown (the previous score) and told to repeat when nothing
had changed. A wrong first guess therefore stayed forever, and nothing compared it with the site's own events.
Now:

  1. The models only fill in a CHECKLIST (state: frozen / simmering / elevated / high / critical, plus a position
     inside that band and the dated event that proves it). They never see the previous score.
  2. The code measures what the site's own event log shows (violent days, reported deaths, recency) and builds an
     evidence level E from it. It does not count articles, because coverage follows media attention, not intensity.
  3. The published score is the AI's level, limited to a corridor around E: it cannot sit far above what the log
     supports, and cannot sit far below it. Non-violent tension (drills, blockades, failed talks) is allowed up to
     "elevated" without any violence, because a tense standoff is not a war and not a calm either.
  4. Guard rails: a ceasefire in force with no violations caps the score; a watch dot cannot score like a war.
  5. Two models that disagree by more than one band are settled by the evidence, not by an average of guesses.
  6. A direction arrow compares the last 7 days with the conflict's OWN earlier rhythm (only when the log is dense
     enough to know that rhythm).
  7. Every score carries its basis in plain words, so a reader can check it.

Pure functions, no network. `python scripts/escalation.py preview` prints old vs new for every conflict from
the files in the repository (no model calls, writes nothing). `... backtest NAME` replays the evidence level over time.
"""
import json
import math
import os
import re
import sys
from datetime import date, datetime, timezone

try:
    import event_kind
except ImportError:                                     # imported as scripts.escalation
    from scripts import event_kind

METHOD = "evidence-v1"

# ---------------------------------------------------------------- scale (same bands the prompt always used)
BANDS = [("frozen", 0, 20, 10), ("simmering", 21, 40, 30), ("elevated", 41, 60, 50),
         ("high", 61, 80, 70), ("critical", 81, 100, 90)]
STATES = [b[0] for b in BANDS]
POSITION_SHIFT = {"low": -6, "mid": 0, "high": 6}
SINGLE_GAP = 20     # one model alone, further than this from the event log, does not move a level

# ---------------------------------------------------------------- tunable constants (one place)
HALF_LIFE_DAYS = 7.0          # a violent day this many days ago counts half
ACTIVITY_SCALE = 3.0          # decayed active days -> 0..1 (1 - exp(-x/3))
DEATHS_FULL = 250             # reported deaths in 14 days that count as "full" severity
W_ACTIVITY, W_DEATHS = 0.65, 0.35
CORRIDOR_BELOW, CORRIDOR_ABOVE = 20, 15      # AI level may sit this far under / over E
POLITICS_CEILING = 30        # no fighting and no military activity recorded: talk alone stays "simmering"
TENSION_CEILING = 50          # without violence, a score may still reach "elevated" (standoffs, blockades, talks collapse)
CEASEFIRE_CEILING = 40        # ceasefire in force, no violations, no violent day in 14 days
TIER_CEILING = {"watch": 45, "flash": 75}
STEP_WEIGHT, STEP_MAX = 0.6, 15              # move 60% of the way per run, at most 15 points
MAX_DEATHS_PER_EVENT = 500
GENERIC_NOTE_WORDS = 6

# ---------------------------------------------------------------- what counts as a violent event
_KINETIC = re.compile(
    r"\b(?:air ?strikes?|air ?raids?|shell(?:s|ed|ing)|artillery|bombard\w*|bomb(?:s|ed|ing|ings)|gunfire|massacre\w*|"
    r"ambush\w*|firefight\w*|offensive|fighting|clash(?:es|ed)?|water[- ]cannon|shot down|"
    r"(?:drone|missile|rocket|mortar|suicide|car[- ]bomb)\s+(?:strikes?|attacks?|barrages?|hits?|raids?)|"
    r"(?:attacks?|strikes?|barrage|assault|raid)\s+(?:on|in|at|across|near|against|kill\w*)|"
    r"(?:launch(?:es|ed)?|fired?)\s+(?:\w+\s+){0,2}(?:missiles?|rockets?|drones?|shells?)\s+(?:at|on|into|toward\w*))\b", re.I)
_HARM = re.compile(r"\b(?:kill(?:s|ed|ing)?|killings?|dead|died|slain|casualt\w+|wounded|injur(?:ed|es|ies)|death toll|deaths?)\b", re.I)
_NOT_VIOLENT = re.compile(
    r"\b(?:ebola|cholera|measles|mpox|outbreak|epidemic|pandemic|famine|flood\w*|earthquake|landslide|cyclone|hurricane|"
    r"wildfire|sentenc\w+|verdict|trial|lawsuit|(?:bus|road|traffic|car|train|plane|aircraft|helicopter)\s+(?:crash|accident)|"
    r"crash(?:ed)?\s+(?:in|near|on)|exercises?|drills?|live[- ]fire|maneuvers?|manoeuvres?)\b", re.I)

_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
          "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17,
          "eighteen": 18, "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
          "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100, "dozen": 12, "dozens": 24, "scores": 40,
          "hundreds": 200}
_QUAL = r"(?:at least |nearly |almost |over |more than |about |around |some |up to |least )?"
_NUM = r"(\d[\d,]*|" + "|".join(sorted(_WORDS, key=len, reverse=True)) + r")"
_DEATHS_A = re.compile(r"\b(?:kill(?:s|ed|ing)?|slain|dead|death toll(?:\s+(?:rises|climbs|reaches|stands|rose|hits))?(?:\s+(?:to|at|of))?)\s+"
                       + _QUAL + _NUM + r"\b", re.I)
_DEATHS_B = re.compile(r"\b" + _NUM + r"\s+(?:[\w'-]+\s+){0,2}?(?:were |was |are |have been |reported )?(?:killed|dead|slain|died)\b", re.I)


def is_violent(text):
    """True when the text reports an attack, fighting, strikes or killings by arms - not disease, crashes, trials or drills."""
    t = text or ""
    if _KINETIC.search(t):
        return True
    return bool(_HARM.search(t)) and not _NOT_VIOLENT.search(t)


def _to_number(tok):
    tok = tok.lower().strip(",")
    if tok.replace(",", "").isdigit():
        v = int(tok.replace(",", ""))
        return None if 1990 <= v <= 2100 else v
    return _WORDS.get(tok)


# A running total ("1,783 killed since the ceasefire") is not the toll of the incident, and an age is not a toll.
_TOTAL = re.compile(r"\b(?:since|so far|in total|total of|cumulative|to date|overall|this year|last year|in (?:19|20)\d\d|"
                    r"(?:over|in) the past|bringing the|brings the)\b", re.I)
_AGE = re.compile(r"\b(?:\d{1,3}|" + "|".join(sorted(_WORDS, key=len, reverse=True)) + r")-year-olds?\b|\baged? \d{1,3}\b", re.I)


def incident_text(text):
    """The text with ages and running-total clauses taken out."""
    clauses = re.split(r"(?<=[.!?;])\s+|,\s+|\s+(?=bringing\b|raising\b|taking the\b)", _AGE.sub(" ", event_kind.clean(text)))
    return ". ".join(c for c in clauses if not _TOTAL.search(c))


def parse_deaths(text):
    """Largest death toll the text states for the incident (a lower bound; 0 when no number is given)."""
    best = 0
    for rx in (_DEATHS_A, _DEATHS_B):
        for m in rx.finditer(incident_text(text)):
            v = _to_number(m.group(1))
            if v:
                best = max(best, v)
    return min(best, MAX_DEATHS_PER_EVENT)


# ---------------------------------------------------------------- evidence from the site's own event log
def _age(d, today):
    try:
        return (today - date.fromisoformat(str(d)[:10])).days
    except (ValueError, TypeError):
        return None


# Extra local names, on top of config/rss_keywords.json.
_ALSO = {"kashmir": ["jammu", "j&k", "srinagar", "anantnag"], "horn": ["baidoa", "mogadishu", "gedaref", "gallabat"]}


def place_words(c):
    """For a flashpoint or watchlist dot: the names a fighting story must mention to count (stories from elsewhere are
    sometimes filed under it). Wars are not filtered: their reports often name only a town."""
    if c.get("tier") == "war":
        return []
    try:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config", "rss_keywords.json"),
                  encoding="utf-8") as fh:
            words = json.load(fh).get(c.get("id")) or []
    except (OSError, ValueError, AttributeError):
        return []
    return [w.lower() for w in words + _ALSO.get(c.get("id"), [])] if words else []


def conflict_events(history, name, today, places=()):
    out = []
    for e in history or []:
        if e.get("conflict") != name or e.get("source") == "warwatch":
            continue
        age = _age(e.get("date"), today)
        if age is None or age < 0:
            continue
        txt = f"{e.get('title') or ''}. {e.get('description') or ''}"
        v = event_kind.kind(e.get("title"), e.get("description")) == "fighting"
        if v and places and not any(w in txt.lower() for w in places):
            v = False
        military = event_kind.kind(e.get("title"), e.get("description")) == "military"
        out.append({"military": military, "date": str(e["date"])[:10], "age": age, "title": str(e.get("title") or ""),
                    "description": str(e.get("description") or ""), "violent": v, "deaths": parse_deaths(txt) if v else 0})
    return out


def deaths_once(events):
    """Deaths over a list of violent events, counting an incident that was logged several times only once."""
    counted = []
    for e in sorted(events, key=lambda e: e["date"]):
        if e["deaths"] and not any(event_kind.same_incident(e, k) for k in counted):
            counted.append(e)
    return sum(e["deaths"] for e in counted)


def features(history, name, today, places=()):
    evs = conflict_events(history, name, today, places)
    viol = [e for e in evs if e["violent"]]
    days = lambda lo, hi: {e["date"] for e in viol if lo <= e["age"] <= hi}
    act = sum(0.5 ** (_age(d, today) / HALF_LIFE_DAYS) for d in days(0, 30))
    a7, a14, a30 = len(days(0, 6)), len(days(0, 13)), len(days(0, 29))
    deaths14 = deaths_once([e for e in viol if e["age"] <= 13])
    last = min(viol, key=lambda e: e["age"]) if viol else None
    base_events = [e for e in evs if 7 <= e["age"] <= 66]
    base_known = len(base_events) >= 8 and (max(e["age"] for e in base_events) - min(e["age"] for e in base_events)) >= 14
    base_days = len(days(7, 66))
    return {"military_30": sum(1 for e in evs if e["military"] and e["age"] <= 29),
            "events": len(evs), "violent_30": sum(1 for e in viol if e["age"] <= 29), "active7": a7, "active14": a14,
            "active30": a30, "act": act, "deaths14": deaths14, "last": last,
            "base_known": base_known, "rate_recent": a7 / 7.0, "rate_base": base_days / 60.0,
            "strength": "strong" if a30 >= 8 else "moderate" if a30 >= 3 else "thin"}


def evidence_level(f):
    a = 1.0 - math.exp(-f["act"] / ACTIVITY_SCALE)
    d = min(1.0, math.log10(1 + f["deaths14"]) / math.log10(1 + DEATHS_FULL))
    return int(round(100 * (W_ACTIVITY * a + W_DEATHS * d)))


def trend(f):
    """'up' / 'down' / 'steady' against the conflict's own earlier rhythm; None when the log is too thin to know it."""
    if not f["base_known"]:
        return None
    rr, rb = f["rate_recent"], f["rate_base"]
    if f["active7"] >= 3 and rr >= 1.6 * max(rb, 0.05):
        return "up"
    if rb >= 0.12 and rr <= 0.5 * rb:
        return "down"
    return "steady"


# ---------------------------------------------------------------- AI checklist
def band_of(score):
    for name, lo, hi, _mid in BANDS:
        if score <= hi:
            return name
    return "critical"


def level_from(state, position="mid"):
    for name, lo, hi, mid in BANDS:
        if name == state:
            return max(lo, min(hi, mid + POSITION_SHIFT.get(position, 0)))
    return None


def parse_checklist(esc):
    """-> {'level', 'state', 'position', 'note', 'evidence'} from a model's escalation object, or None.
    Old-style answers that still carry a plain number are read as that number's band (nothing breaks)."""
    if not isinstance(esc, dict):
        return None
    state = str(esc.get("state") or "").strip().lower()
    position = str(esc.get("position") or "mid").strip().lower()
    level = level_from(state, position) if state in STATES else None
    if level is None:
        try:
            level = max(0, min(100, int(esc.get("score"))))
            state, position = band_of(level), "mid"
        except (ValueError, TypeError):
            return None
    ev = esc.get("evidence") if isinstance(esc.get("evidence"), dict) else {}
    return {"level": level, "state": state, "position": position if position in POSITION_SHIFT else "mid",
            "note": str(esc.get("note") or "").strip()[:200],
            "evidence": {"date": str(ev.get("date") or "")[:10], "what": str(ev.get("what") or "")[:160]}}


def pick_level(levels, E):
    """One level from the models' levels. Close answers are averaged; answers more than a band apart are settled by
    the evidence (the one closer to E), never by splitting the difference. -> (level, agreement)"""
    levels = [l for l in levels if isinstance(l, (int, float))]
    if not levels:
        return None, None
    if len(levels) == 1:
        return int(levels[0]), "single"
    lo, hi = min(levels), max(levels)
    if hi - lo <= 20:
        return int(round(sum(levels) / len(levels))), "agree"
    return int(min(levels, key=lambda l: abs(l - E))), "split"


def is_generic(note):
    """'Violence continues' / 'Tensions remain high': short, no number, no named place or actor beyond the first word."""
    words = re.findall(r"[\w'’-]+", note or "")
    if not words:
        return True
    if len(words) > GENERIC_NOTE_WORDS or re.search(r"\d", note):
        return False
    caps = sum(1 for w in words[1:] if w[:1].isupper())
    return caps == 0


def auto_note(f):
    if f["last"] and f["last"]["age"] <= 29:
        return f"Latest recorded violence {f['last']['date']}: {f['last']['title']}"[:200]
    return "No violent events recorded in the last 30 days."


_US = re.compile(r"\bU\.?S\.?(?![a-z])|\b(?:United States|American)\b")


def _names(party, text):
    name = re.sub(r"\s*\(.*?\)", "", party).strip()
    if name.lower().startswith("united states"):
        return bool(_US.search(text))
    return name.lower() in text.lower()


def renewed_between(c, history, today):
    """For a red (war) dot whose war between states War WATCH lists as ended: fighting entries of the last 30 days that
    name both sides (a drug-boat strike or a crime story in the same country is not that war). None otherwise."""
    if c.get("tier") != "war":
        return None
    rows = [r for r in (c.get("reference") or {}).get("conflicts") or [] if isinstance(r, dict) and not r.get("separate")]
    if not rows or any(r.get("status") != "ended" or len(r.get("state_parties") or []) < 2 for r in rows):
        return None
    out = 0
    for e in conflict_events(history, c.get("name"), today):
        text = f"{e['title']}. {e['description']}"
        if e["violent"] and e["age"] <= 29 and any(all(_names(p, text) for p in r["state_parties"]) for r in rows):
            out += 1
    return out


# ---------------------------------------------------------------- flashpoint <-> war, from the event log
WAR_DAYS, WAR_DEATHS = 3, 25          # sustained and deadly: fighting on 3 days of the last 14, at least 25 reported dead


def ended_in_law(c):
    """The armed conflict War WATCH lists for this card has ended -> its end label, otherwise None."""
    ref = c.get("reference") or {}
    if ref.get("status") != "ended" or ref.get("incomplete"):
        return None
    ends = [r.get("end") for r in ref.get("conflicts") or [] if not r.get("separate") and r.get("end")]
    return "; ".join(dict.fromkeys(ends)) or "ended"


def ended_in_law(c):
    """The armed conflict War WATCH lists for this card has ended -> its end label, otherwise None."""
    ref = c.get("reference") or {}
    if ref.get("status") != "ended" or ref.get("incomplete"):
        return None
    ends = [r.get("end") for r in ref.get("conflicts") or [] if not r.get("separate") and r.get("end")]
    return "; ".join(dict.fromkeys(ends)) or "ended"


def promote(c, f):
    """A followed flashpoint with sustained, deadly fighting is an Active war; it steps back when the fighting stops.
    One strike is not a war. Reference-only entries are judged by UCDP counts instead (scripts/activity.py)."""
    if c.get("live", True) is False:
        return
    sustained = f["active14"] >= WAR_DAYS and f["deaths14"] >= WAR_DEATHS
    ended = ended_in_law(c)
    c.pop("situation_note", None)
    # A war that has ended is not shown as active again because of the political and security crisis after it.
    # Only new sustained, deadly fighting does that. The legal classification itself is never changed here.
    if ended and not sustained:
        if c.get("tier") == "war":
            if c.get("auto_tier"):
                c["tier"] = c.pop("auto_tier")
            else:
                c["tier"], c["legal_hold"] = "flash", "war"
        c["situation_note"] = (f"War WATCH lists the armed conflict as ended ({ended}). The political and security situation "
                               "is followed separately and does not change that.")
        return
    if c.get("legal_hold"):
        c["tier"] = c.pop("legal_hold")
    if c.get("tier") == "flash" and sustained:
        c["auto_tier"], c["tier"] = "flash", "war"
    elif c.get("tier") == "war" and c.get("auto_tier") and f["violent_30"] < 2:
        c["tier"] = c.pop("auto_tier")


# ---------------------------------------------------------------- the settle step
def _ceasefire(c):
    for i in c.get("indicators") or []:
        if isinstance(i, dict) and i.get("id") == "ceasefire":
            return i.get("state"), bool(i.get("violations"))
    return None, False


def corridor(c, f, E):
    """-> (lo, hi, reasons). hi: the most the evidence and guard rails allow. lo: the least the evidence demands."""
    reasons = []
    quiet = TENSION_CEILING if not f.get("events") or f.get("violent_30") or f.get("military_30", 0) else POLITICS_CEILING
    hi = max(quiet, min(100, E + CORRIDOR_ABOVE))
    lo = max(0, E - CORRIDOR_BELOW)
    cf_state, cf_viol = _ceasefire(c)
    if cf_state == "yes" and not cf_viol and f["active14"] == 0 and hi > CEASEFIRE_CEILING:
        hi = CEASEFIRE_CEILING
        reasons.append(("ceasefire", f"a ceasefire is in force and nothing violent was recorded in 14 days (max {hi})"))
    cap = TIER_CEILING.get(c.get("tier"))
    if cap is not None and hi > cap:
        hi = cap
        reasons.append(("tier", f"a '{c.get('tier')}' dot cannot score like a war (max {cap})"))
    if lo > hi:                      # the log shows far more violence than the dot allows: the dot is what looks wrong
        reasons.append(("tier_mismatch", f"the log shows heavy violence but the dot is '{c.get('tier')}'; check the tier"))
        lo = hi
    return lo, hi, reasons


def basis_text(f, c, ai, score, lo, hi, reasons, agree):
    parts = []
    if f["active14"]:
        d = f"{f['active14']} violent day{'s' if f['active14'] != 1 else ''} in the last 14"
        if f["deaths14"]:
            d += f", at least {f['deaths14']} deaths reported"
        parts.append(d)
    elif f["violent_30"]:
        parts.append(f"{f['violent_30']} violent event{'s' if f['violent_30'] != 1 else ''} in 30 days, none in the last 14")
    else:
        parts.append("no violent events recorded in 30 days")
    cf_state, cf_viol = _ceasefire(c)
    if cf_state == "yes":
        parts.append("ceasefire in force" + (" with violations" if cf_viol else ""))
    if agree == "held":
        parts.append("only one model rated it, far from the event log, so that rating was not used")
    elif ai is not None and ai != score:
        why = [r for k, r in reasons if k in ("ceasefire", "tier")]
        if not why:
            why = [f"the event log supports at most {hi}"] if score >= hi and ai > hi else \
                  [f"the event log shows at least {lo}"] if score <= lo and ai < lo else ["moving gradually from the last score"]
        parts.append(f"AI judged {ai}; {why[0]}")
    if agree == "split":
        parts.append("the two models disagreed by more than a band, evidence decided")
    for k, r in reasons:
        if k == "tier_mismatch":
            parts.append(r)
    if f["strength"] == "thin" and f["events"]:
        parts.append("thin evidence")
    return "; ".join(parts)[:260]


def settle(c, history, today, fresh=None, smooth=True):
    """Compute and store the published escalation record for one conflict. `fresh` is the models' parsed checklists
    from this run (list of parse_checklist results); without it the last stored AI judgement is re-checked against
    the newest events. Returns (record, previous_score, ai_level)."""
    old = c.get("escalation") if isinstance(c.get("escalation"), dict) else {}
    scoped = [dict(e, conflict=c.get("name")) if e.get("conflict_id") else e for e in history
              if (not e.get("conflict_id") or e["conflict_id"] == c.get("id"))
              and not e.get("ownership_review")
              and (not e.get("owner") or e["owner"] in (c.get("reference") or {}).get("scope", []))]
    f = features(scoped, c.get("name"), today, place_words(c))
    E = evidence_level(f)
    promote(c, f)
    prev = old.get("score") if old.get("method") == METHOD and isinstance(old.get("score"), (int, float)) else None

    agree = old.get("agree")
    if fresh:
        ai, agree = pick_level([x["level"] for x in fresh], E)
        best = max(fresh, key=lambda x: (not is_generic(x["note"]), len(x["note"])))
        state, position = band_of(ai), "mid"
        for x in fresh:
            if x["level"] == ai:
                state, position = x["state"], x["position"]
        ai_note, ai_ev = best["note"], best["evidence"]
    else:
        ai = old.get("ai") if isinstance(old.get("ai"), (int, float)) else (old.get("score") if isinstance(old.get("score"), (int, float)) else None)
        state, position = old.get("state") or (band_of(ai) if ai is not None else None), old.get("position") or "mid"
        ai_note, ai_ev = old.get("ai_note") or old.get("note") or "", old.get("ai_evidence") or {}

    # One voice far from the log is not used: the level stays, or rises only as far as the log itself does.
    if agree == "single" and ai is not None and prev is not None and abs(ai - E) > SINGLE_GAP:
        ai, agree = int(max(prev, E) if ai > E else prev), "held"
        state, position = band_of(ai), "mid"

    lo, hi, reasons = corridor(c, f, E)
    target = E if ai is None else max(lo, min(hi, int(ai)))
    score = target
    if smooth and prev is not None:
        step = int(round(STEP_WEIGHT * (target - prev)))
        score = int(prev) + max(-STEP_MAX, min(STEP_MAX, step))
    score = max(lo, min(hi, score))

    note = ai_note if ai_note and not is_generic(ai_note) else auto_note(f)
    rec = {
        "score": int(score), "note": note[:200], "updated": old.get("updated") or datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "method": METHOD, "ai": None if ai is None else int(ai), "state": state, "position": position,
        "ai_note": ai_note[:200], "ai_evidence": ai_ev, "agree": agree,
        "trend": trend(f),
        "basis": basis_text(f, c, ai, int(score), lo, hi, reasons, agree),
        "evidence": {"level": E, "violent_days_14": f["active14"], "violent_events_30": f["violent_30"],
                     "deaths_14": f["deaths14"], "last_violent": f["last"]["date"] if f["last"] else None,
                     "strength": f["strength"], "once": True},
        "evaluated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    renewed = renewed_between(c, scoped, today)
    if renewed is not None:
        rec["evidence"]["renewed_30"] = renewed
    if fresh:
        rec["updated"] = rec["evaluated"]
    elif old.get("evaluated") and {k: v for k, v in rec.items() if k != "evaluated"} == {k: v for k, v in old.items() if k != "evaluated"}:
        rec["evaluated"] = old["evaluated"]          # nothing changed: do not rewrite the file just for a timestamp
    c["escalation"] = rec
    return rec, prev if prev is not None else old.get("score"), ai


def settle_all(conflicts, history, today, fresh_by_id=None, log=print):
    """Re-check every conflict that has a score against the newest events (also those the models skipped this run)."""
    changed = 0
    for c in conflicts:
        if not isinstance(c.get("escalation"), dict) and not (fresh_by_id or {}).get(c.get("id")):
            continue
        rec, before, ai = settle(c, history, today, fresh=(fresh_by_id or {}).get(c.get("id")))
        if before != rec["score"]:
            changed += 1
        log(f"  escalation {c.get('name')}: {before if before is not None else 'new'} -> {rec['score']}"
            f" (AI {ai if ai is not None else 'n/a'}, evidence {rec['evidence']['level']}, trend {rec['trend'] or 'n/a'})")
    return changed


# ---------------------------------------------------------------- command line: preview / backtest
def _load(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def preview(root, today, out=print):
    conflicts = _load(os.path.join(root, "data", "conflicts.json"))
    history = _load(os.path.join(root, "data", "history.json"))
    rows = []
    out(f"{'conflict':26}{'dot':7}{'old':>5}{'new':>5}{'E':>5}  {'trend':7}basis")
    for c in conflicts:
        if not isinstance(c.get("escalation"), dict):
            continue
        old = c["escalation"].get("score")
        rec, _b, _ai = settle(dict(c, escalation=dict(c["escalation"])), history, today, smooth=False)[0:3]
        rows.append((c, old, rec))
        out(f"{c['name'][:25]:26}{str(c.get('tier')):7}{old!s:>5}{rec['score']:>5}{rec['evidence']['level']:>5}  {rec['trend'] or '-':7}{rec['basis']}")
    return rows


def backtest(root, name, start, end, step=7, out=print):
    history = _load(os.path.join(root, "data", "history.json"))
    d = start
    out(f"{name}: evidence level E over time (violent days in the 14 days before each date)")
    while d <= end:
        f = features(history, name, d)
        out(f"  {d}  E={evidence_level(f):3d}  violent days 14d={f['active14']:2d}  deaths14>={f['deaths14']:4d}")
        d = date.fromordinal(d.toordinal() + step)


def main(argv):
    root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
    cmd = argv[1] if len(argv) > 1 else "preview"
    if cmd == "preview":
        today = date.fromisoformat(argv[2]) if len(argv) > 2 else datetime.now(timezone.utc).date()
        preview(root, today)
        return 0
    if cmd == "backtest" and len(argv) >= 5:
        backtest(root, argv[2], date.fromisoformat(argv[3]), date.fromisoformat(argv[4]), int(argv[5]) if len(argv) > 5 else 7)
        return 0
    print("usage: escalation.py preview [YYYY-MM-DD] | backtest 'Conflict name' FROM TO [STEP_DAYS]")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
