#!/usr/bin/env python3
"""One-time import of War WATCH's armed conflicts into data/conflicts.json.

  probe    read War WATCH's structure and the pages of one situation (default: Ukraine); print everything; write nothing
  preview  read ALL situations, decide for each one whether it is (a) already one of OUR conflicts, (b) new, or
           (c) unclear; print the full report; write nothing to the repository
  apply    do what the preview said, once: add the new conflicts, merge duplicates, set the dot colours, update the
           "where this page and War WATCH differ" boxes, and leave a marker file so it cannot run twice by accident

Is it the same conflict? Not decided by word overlap. For every War WATCH situation that is not already mapped:
  1. candidate entries are looked up by geography (is our dot inside one of the situation's countries?) and by the
     parties it names (are they mentioned in our entry?);
  2. no candidate at all -> new conflict (nothing to duplicate);
  3. otherwise two independent free models (different families) must name the same entry or both say "none";
  4. the models can be overruled by nothing but "needs review": a disagreement, a single answer, or "none" against
     a candidate that matches the geography AND both sides is never written automatically (it goes to the report,
     and config/warwatch_import_overrides.json settles it).
New conflicts are reference-only (`live:false`): the daily news job does not search for them, which protects the
free Tavily and Cloudflare quotas. They carry War WATCH's classification, parties, background and timeline, and the
page says plainly that no live reporting exists for them.

Nothing here writes a file until the whole result has been computed in memory."""
import argparse
import copy
import hashlib
import json
import math
import os
import re
import sys
from datetime import date, datetime, timezone

import warwatch as w
import warwatch_geo
import warwatch_timeline as tl

CONFLICTS_PATH = "data/conflicts.json"
HISTORY_PATH = "data/history.json"
MARKER_PATH = "data/warwatch_import.json"
BACKUP_DIR = "data/warwatch_import_backup"
OVERRIDES_PATH = "config/warwatch_import_overrides.json"
GEO_PATH = "countries-110m.json"
CACHE_DIR = ".import-cache"
CACHE_WW = CACHE_DIR + "/warwatch.json"
CACHE_PLAN = CACHE_DIR + "/plan.json"
CACHE_REPORT = CACHE_DIR + "/report.md"

PLAN_VERSION = 3
IMPORT_REFRESH_DAYS = 28            # imported situations are re-read about monthly by the weekly job
DEFAULTS = {"tiers": ["war", "flash", "watch"], "ended_within_months": 36, "retier": True, "max_new": 120}
TIER_NAMES = {"war": "Active war", "flash": "Flashpoint", "watch": "Watchlist"}
CAP_NOTE = ("legal status only: War WATCH classifies armed conflicts but does not measure how intense the fighting is, so an entry "
            "without live reporting is shown as a flashpoint at most (promote it with \"tier\" in the overrides file, or make it live)")


def capped(tier):
    return "flash" if tier == "war" else tier


def incomplete(lin):
    """True when the newest page of a situation could not be read in this run (a dropped connection, say)."""
    return w.incomplete_scope([lin], {})
EXIT_DONE, EXIT_TOO_MANY = 3, 4


# --------------------------------------------------------------------------- small helpers

def _parties(lin):
    lv = w.latest_version(lin)
    states, non_state = [], []
    for c in lv.get("conflicts") or []:
        for n in c["state_parties"]:
            if n not in states:
                states.append(n)
        for n in c["non_state_parties"]:
            if n not in non_state:
                non_state.append(n)
    return states, non_state


def usable_conflicts(lin):
    return [c for c in (w.latest_version(lin).get("conflicts") or []) if not c["future"] and (c["types"] or c["title"])]


def short_name(title):
    """'Non-international armed conflict in Syria' -> 'Syria'; 'International armed conflict between the Russian
    Federation and Ukraine' -> 'Russian Federation–Ukraine'. Anything else keeps its full title."""
    t = w.clean_ws(title)
    m = re.match(r"^(?:international|non-international)?\s*armed conflicts?\s+between\s+(?:the\s+)?(.+?)\s+and\s+(?:the\s+)?(.+)$", t, re.I)
    if m:
        return f"{m.group(1).strip()}–{m.group(2).strip()}"
    m = re.match(r"^(?:international|non-international)?\s*armed conflicts?\s+(?:in|within|on|of)\s+(?:the\s+)?(.+)$", t, re.I)
    if m:
        return m.group(1).strip()
    return t


def slug_id(text, taken):
    base = "ww_" + (re.sub(r"[^a-z0-9]+", "_", w.norm_text(text)).strip("_")[:24] or "situation")
    cid, n = base, 2
    while cid in taken:
        cid = f"{base}_{n}"
        n += 1
    return cid


def unique_name(name, taken_names, lin):
    if name.lower() not in taken_names:
        return name
    types = {t for c in usable_conflicts(lin) for t in c["types"]}
    tag = "NIAC" if w.NIAC_LABEL in types and w.IAC_LABEL not in types else "IAC" if w.IAC_LABEL in types else "War WATCH"
    cand = f"{name} ({tag})"
    return cand if cand.lower() not in taken_names else f"{name} ({tag} {lin['key']})"


def months_since_end(lin, today):
    """None while anything is ongoing (or no end date is known); else months since the MOST RECENT end."""
    confs = usable_conflicts(lin)
    if incomplete(lin) or w.lc.summary(confs, today) != "ended":
        return None
    dates = [w.lc.boundary(c["end_label"], today) for c in confs]
    ago = [(today.year - d.year) * 12 + today.month - d.month for d in dates]
    return min(ago) if ago else None


def _fmt_date(d):
    return d or "?"


# --------------------------------------------------------------------------- candidates

class Entry:
    """What we know about one of OUR conflicts (or one planned new one), reduced to what the matching needs."""
    def __init__(self, cid, name, who, what, when, lat, lon, tier, geo, virtual=False, point=None, text_codes=None, extra_text=""):
        self.id, self.name, self.who, self.what, self.when, self.tier, self.virtual = cid, name, who, what, when, tier, virtual
        text = " ".join([name, who, what, extra_text])
        self.tokens, self.norm = set(w.words(text)), " " + " ".join(w.words(text)) + " "
        if point is not None:
            self.point = set(point)                       # a planned new conflict: its dot country, and every country it involves
            self.text_codes = set(text_codes or point)
        else:
            pt = geo.countries_at(lat, lon, 0.0) if lat is not None and lon is not None else []
            if not pt and lat is not None and lon is not None:
                pt = geo.countries_at(lat, lon, 0.8)
            self.point = set(pt)
            self.text_codes = set(geo.codes_in_text(name + " " + who))
        self.places = sorted({geo.name(c) for c in self.point} or {geo.name(c) for c in self.text_codes})


def entry_of(c, geo):
    return Entry(c["id"], str(c.get("name") or ""), str(c.get("who") or ""), str(c.get("what") or ""), str(c.get("when") or ""),
                 c.get("lat"), c.get("lon"), c.get("tier"), geo)


def candidates_for(lin, entries):
    """Entries that could be the same conflict as the lineage, strongest first. Each has the evidence listed."""
    codes = set(lin["countries"])
    states, non_state = _parties(lin)
    out = []
    for e in entries:
        point = codes & e.point
        text_geo = codes & e.text_codes
        hits = [n for n in states + non_state if w.named_party(n, e.norm)]
        if not (point or (text_geo and hits) or len(hits) >= 2):
            continue
        out.append({"id": e.id, "name": e.name, "virtual": e.virtual, "point": bool(point), "hits": hits[:6],
                    "strong": bool(point) and bool(hits), "very": bool(point) and len(hits) >= 2})
    out.sort(key=lambda c: (not c["very"], not c["strong"], not c["point"], -len(c["hits"]), c["id"]))
    return out[:4]


def decide(cands, ans, how):
    """The deterministic core: candidates + the two models' combined answer -> (action, target, why, method).
    action: new | link | review.   `ans` is a candidate id, 'none' or None; `how` is models | single | disagree | none."""
    if not cands:
        return "new", None, "no existing conflict shares a country with it or names one of its parties", "rules"
    by_id = {c["id"]: c for c in cands}
    very = [c for c in cands if c["very"]]
    if ans not in (None, "none") and ans not in by_id:
        ans, how = None, "none"
    if how == "models":
        if ans == "none":
            if very:
                return ("review", None, f"both models say it is a different conflict, but it lies in the same country as and names "
                        f"both sides of “{very[0]['name']}”", "models")
            return "new", None, "both models say it is a different conflict from every candidate", "models"
        if ans and len(very) == 1 and very[0]["id"] == ans:
            return "link", ans, f"both models and both parties support {by_id[ans]['name']}", "models"
        return "review", None, "agreement lacks a unique match on geography and parties", how
    if how == "single":
        return "review", None, "only one independent answer", how
    why = "the two models disagree" if how == "disagree" else "no model answered and the evidence is not decisive"
    return "review", None, f"{why}; candidates: " + ", ".join(f"“{c['name']}”" for c in cands), how


def lineage_facts(lin, geo, today):
    states, non_state = _parties(lin)
    confs = usable_conflicts(lin)
    return {"title": lin["title"], "classification": sorted({t for c in confs for t in c["types"]}),
            "status": w.lc.summary(confs, today),
            "state_parties": states[:6], "non_state_parties": non_state[:6],
            "countries": [geo.name(c) for c in lin["countries"] if geo.name(c)][:8], "summary": (lin.get("glance") or "")[:240]}


def entry_facts(e):
    return {"id": e.id, "name": e.name, "who": e.who[:160], "what": e.what[:120], "place": e.places[:3]}


# --------------------------------------------------------------------------- the plan

def load_overrides(path=OVERRIDES_PATH):
    d = w.load_json(path, {}) or {}
    return {"ignore": {str(x) for x in d.get("ignore") or []}, "new": {str(x) for x in d.get("new") or []},
            "link": {str(k): str(v) for k, v in (d.get("link") or {}).items()},
            "tier": {str(k): str(v) for k, v in (d.get("tier") or {}).items() if str(v) in TIER_NAMES}}


def _place_new(base, taken):
    """Nudge a dot that would sit on top of another one: deterministic ring search, 4 then 8 degrees out."""
    lat, lon = base
    for r in (0, 4.0, 8.0):
        for k in range(0, 6 if r else 1):
            ang = math.radians(60 * k + 30)
            la, lo = lat + r * math.sin(ang), lon + r * math.cos(ang) / max(0.35, math.cos(math.radians(lat)))
            if -80 <= la <= 80 and all((la - a) ** 2 + (lo - b) ** 2 >= 3.5 ** 2 for a, b in taken):
                return round(la, 2), round(((lo + 180) % 360) - 180, 2), r > 0
    return round(lat, 2), round(lon, 2), False


def build_draft(cid, name, lins, tier, reasons, geo, taken_pos, today, ww_date):
    """The new conflict object. Every text field says where it came from; nothing is invented."""
    lead = lins[0]
    confs = [c for l in lins for c in usable_conflicts(l)]
    states, non_state = [], []
    for l in lins:
        s, n = _parties(l)
        states += [x for x in s if x not in states]
        non_state += [x for x in n if x not in non_state]
    types = []
    for c in confs:
        for t in c["types"]:
            if t not in types:
                types.append(t)
    codes = sorted({c for l in lins for c in l["countries"]})
    loc = geo.location_code(lead["title"], codes)
    cen = geo.centroid(loc) if loc else None
    lat, lon, moved = _place_new(cen, taken_pos) if cen else (0.0, 0.0, False)
    taken_pos.append((lat, lon))
    owners = {w.lc.identity(l, c) for l in lins for c in usable_conflicts(l)} - {None}
    timeline = sorted([e for l in lins for e in w.lc.validated_events(l)
                       if len(owners) == 1 and e["owner"] in owners and
                       (e["kind"] != "end" or e["basis"] == "data")], key=lambda e: (e["date"], e["kind"]))
    pick = ([e for e in timeline if e["kind"] == "first_hostilities"][:1] + [e for e in timeline if e["kind"] == "reclassification"][:1]
            + [e for e in timeline if e["kind"] == "escalation"][-1:] + [e for e in timeline if e["kind"] == "end"][-1:])
    seen, parts = set(), []
    for e in pick:
        k = (e["kind"], e["date"])
        if k not in seen:
            seen.add(k)
            parts.append(f"{e['label']} {tl.fmt(e)}")
    when = ("War WATCH: " + " · ".join(parts)) if parts else "See individual legal records for dates"
    reviewed = max([(w.latest_version(l).get("page") or {}).get("updated") or "" for l in lins] or [""]) or None
    how = next((l.get("glance") for l in lins if l.get("glance")), None) or \
        next(((w.latest_version(l).get("page") or {}).get("background") for l in lins if (w.latest_version(l).get("page") or {}).get("background")), None) \
        or "See the War WATCH box below for the legal background."
    status_txt = "; ".join(reasons[:2]) if reasons else "classification unavailable"
    who = "States: " + (", ".join(states[:6]) or "not listed")
    if non_state:
        who += " · Non-state parties: " + ", ".join(non_state[:5]) + (f" (+{len(non_state) - 5} more)" if len(non_state) > 5 else "")
    return {
        "id": cid, "name": name, "lat": lat, "lon": lon, "tier": tier,
        "who": who,
        "what": (" / ".join(types) or "Armed conflict") + " (legal classification by War WATCH)",
        "when": when,
        "how": how if len(how) <= 420 else how[:417].rsplit(" ", 1)[0] + "…",
        "current": (f"Reference entry from War WATCH{' (reviewed ' + reviewed + ')' if reviewed else ''}: {status_txt}. "
                    "This conflict is not covered by the daily news pipeline, so there is no live reporting here."),
        "sources": [{"label": f"War WATCH (Geneva Academy): {l['title']}", "url": w.latest_version(l).get("url")} for l in lins
                    if w.latest_version(l).get("url")][:4],
        "live": False,
        "origin": {"source": "warwatch-import", "lineages": [l["key"] for l in lins], "added": today.isoformat(),
                   "location": ("approximate: " + geo.name(loc) + (" (moved slightly to avoid overlapping another dot)" if moved else "")) if loc else "unknown",
                   "war_watch_retrieved": ww_date},
    }


def make_plan(ww, conflicts, cfg, overrides, geo, same_judge, today, opts, log=print, history=None):
    """Pure: no file is read or written here. -> plan dict (decisions, targets, skipped, review)."""
    opts = dict(DEFAULTS, **(opts or {}))
    rules = cfg.get("conflicts") or {}
    lineages = ww["lineages"]
    mapping = w.wanted_lineages(lineages, rules)
    # A fuzzy country match can nominate candidates, never authorize a link.
    for cid, matched in mapping.items():
        if rules[cid].get("lineages"):
            continue
        entry = next((x for x in conflicts if x["id"] == cid), None)
        mapping[cid] = [k for k in matched if entry and len(usable_conflicts(lineages[k])) == 1
                        and w.split_rows([lineages[k]], w.own_text(entry))[0]]
    by_key = {}
    for cid, keys in mapping.items():
        for k in keys:
            by_key.setdefault(k, []).append(cid)
    entries = [entry_of(c, geo) for c in conflicts]
    existing_ids = {c["id"] for c in conflicts}
    keys = sorted(lineages, key=lambda k: (w._num(k), k))
    decisions, pending = {}, []

    for k in keys:                                   # pass 1: everything that needs no model
        lin = lineages[k]
        d = {"key": k, "title": lin["title"], "countries": [geo.name(c) for c in lin["countries"] if geo.name(c)],
             "versions": len(lin["versions"]), "action": None}
        decisions[k] = d
        confs = usable_conflicts(lin)
        tier, reasons = w.derive_tier([lin], today)
        d["tier_alone"], d["tier_reasons"] = tier, reasons
        d["types"] = sorted({t for c in confs for t in c["types"]})
        if k in overrides["ignore"]:
            d.update(action="skip", why="listed under 'ignore' in config/warwatch_import_overrides.json")
        elif lin.get("forthcoming") and not confs:
            d.update(action="skip", why="War WATCH lists it as forthcoming (not yet an armed conflict)")
        elif not confs:
            d.update(action="skip", why="no usable conflict entry in War WATCH's data")
        elif tier is None and not by_key.get(k):
            d.update(action="review", method="rules", why="missing lifecycle evidence")
        elif incomplete(lin) and not by_key.get(k):
            d.update(action="skip", incomplete=True, why="incomplete situation, run the preview again before adding it")
        elif k in overrides["new"] and by_key.get(k) and not any(
                k in rules[cid].get("lineages", []) for cid in by_key[k]):
            pending.append(k)
        elif k in overrides["link"] and k in rules.get(overrides["link"][k], {}).get("exclude_lineages", []):
            d.update(action="review", method="override", why="explicit exclusion conflicts with link")
        elif k in overrides["link"]:
            tgt = overrides["link"][k]
            if tgt in existing_ids:
                d.update(action="link", targets=[tgt], method="override", why=f"set by config/warwatch_import_overrides.json → {tgt}")
            else:
                d.update(action="skip", why=f"override points to a conflict id that does not exist: {tgt}")
        elif by_key.get(k):
            d.update(action="link", targets=sorted(by_key[k]), method="config",
                     why="already mapped to our conflict in config/warwatch_map.json: " + ", ".join(sorted(by_key[k])))
        else:
            ago = months_since_end(lin, today)
            if k not in overrides["new"] and opts["ended_within_months"] and ago is not None and ago >= opts["ended_within_months"]:
                d["filtered"] = (f"ended {ago} months ago (more than {opts['ended_within_months']} months); "
                                 "raise 'ended_within_months' to include older conflicts")
            elif k not in overrides["new"] and capped(tier) not in opts["tiers"]:
                d["filtered"] = f"would be a {TIER_NAMES.get(capped(tier), tier)} dot, which this run does not add"
            pending.append(k)             # filtered ones are still checked for duplicates of OUR conflicts; they are only never CREATED

    new_items = {}                                   # virtual id -> {"lineages": [...]}
    taken_ids, taken_names = set(existing_ids), {str(c.get("name") or "").lower() for c in conflicts}
    for k in pending:                                # pass 2: candidates, in order, so new ones can absorb later duplicates
        lin = lineages[k]
        d = decisions[k]
        forced_new = k in overrides["new"]
        cands = [] if forced_new else candidates_for(lin, entries)
        cands = [x for x in cands if k not in rules.get(x["id"], {}).get("exclude_lineages", [])]
        d["candidates"] = cands
        if d.get("filtered") and not any(c["strong"] for c in cands):
            d.update(action="skip", why=d["filtered"])                 # not added, and nothing of ours it could duplicate
            continue
        if forced_new or not cands:
            why = "listed under 'new' in config/warwatch_import_overrides.json" if forced_new else decide([], None, "none")[2]
            _commit(d, "new", None, why, "override" if forced_new else "rules", lin, entries, new_items, geo)
            continue
        # One question at a time, in order: an earlier new conflict of this very run can be the candidate for a later one.
        ans, how = (None, "none")
        if same_judge:
            try:
                res = same_judge([{"ww": lineage_facts(lin, geo, today),
                                   "candidates": [entry_facts(next(e for e in entries if e.id == c["id"])) for c in cands]}])
                ans, how = res[0] if res else (None, "none")
            except Exception as e:
                log(f"  same-conflict judge failed for {lin['title']}: {str(e)[:120]}")
        act, tgt, why, method = decide(cands, ans, how)
        if act == "link" and len(usable_conflicts(lin)) != 1:
            act, why = "review", "multiple legal identities need an explicit scope"
        d["models"] = {"answer": ans, "how": how}
        if act == "new" and d.get("filtered"):
            d.update(action="skip", why=d["filtered"] + "; and it is not a duplicate of anything you have")
        elif act == "review":
            d.update(action="review", why=why, method=method)
        else:
            _commit(d, act, tgt, why, method, lin, entries, new_items, geo)

    # tiers, targets and drafts
    targets, taken_pos = [], [(float(c["lat"]), float(c["lon"])) for c in conflicts if c.get("lat") is not None]
    linked = {}
    for k, d in decisions.items():
        if d["action"] == "link":
            for t in d["targets"]:
                if t in existing_ids:
                    linked.setdefault(t, set()).add(k)
    for c in conflicts:
        ks = sorted(linked.get(c["id"], []), key=lambda x: (w._num(x), x))
        if not ks:
            continue
        lins = [lineages[k] for k in ks]
        reference_only = c.get("live") is False
        tier_ww, reasons = w.derive_tier(lins, today, parties_text=None if reference_only else w.own_text(c), rule=rules.get(c["id"]))
        pins = overrides.get("tier") or {}
        forced = pins.get(c["id"]) or next((pins[k] for k in ks if k in pins), None)
        if forced:
            tier, note = forced, "set by config/warwatch_import_overrides.json"
        elif w.incomplete_scope(lins, rules.get(c["id"], {})) or not tier_ww:
            tier, note = c.get("tier"), "kept: page could not be read or membership or status is unresolved"
        elif reference_only:
            tier, note = capped(tier_ww), (CAP_NOTE if tier_ww == "war" else None)
        else:
            selected, _ = w.split_rows(lins, w.own_text(c), rules.get(c["id"]))
            owners = {w.lc.identity(l, r) for l, r in selected}
            violence = w.recent_violence(history, c["name"], today, conflict_id=c["id"], owners=owners)
            tier, note = w.settle_tier(c.get("tier"), tier_ww, violence)
        targets.append({"id": c["id"], "name": c["name"], "new": False, "lineages": ks, "old_tier": c.get("tier"), "tier": tier,
                        "tier_ww": tier_ww, "note": note, "tier_reasons": ([note] if note else []) + reasons,
                        "retier": bool(opts["retier"] and tier and tier != c.get("tier"))})
    dropped = []
    for vid, item in new_items.items():
        lins = [lineages[k] for k in item["lineages"]]
        tier, reasons = w.derive_tier(lins, today)
        forced = bool(set(item["lineages"]) & overrides["new"])
        pins = overrides.get("tier") or {}
        pinned = next((pins[k] for k in item["lineages"] if k in pins), None)
        if pinned:
            tier, reasons = pinned, ["set by config/warwatch_import_overrides.json"] + reasons
        elif tier == "war":
            tier, reasons = "flash", [CAP_NOTE] + reasons
        if tier is None or (tier not in opts["tiers"] and not forced):
            dropped.append((vid, item, f"would be a {TIER_NAMES.get(tier, tier)} dot, which this run does not add"))
            continue
        name = unique_name(short_name(lins[0]["title"]), taken_names, lins[0])
        taken_names.add(name.lower())
        cid = slug_id(name, taken_ids)
        taken_ids.add(cid)
        draft = build_draft(cid, name, lins, tier, reasons, geo, taken_pos, today, str(ww["meta"]["retrieved"])[:10])
        targets.append({"id": cid, "name": name, "new": True, "lineages": item["lineages"], "old_tier": None, "tier": tier,
                        "note": None, "tier_reasons": reasons, "retier": False, "draft": draft, "virtual": vid})
        for d in decisions.values():                      # decisions that merged into this planned conflict now name it
            if d.get("targets") and vid in d["targets"]:
                d["targets"] = [name if x == vid else x for x in d["targets"]]
    for vid, item, why in dropped:
        for k in item["lineages"]:
            decisions[k].update(action="skip", why=why)
            decisions[k].pop("targets", None)

    new_t = [t for t in targets if t["new"]]
    return {"version": PLAN_VERSION, "created": datetime.now(timezone.utc).isoformat(timespec="seconds"), "today": today.isoformat(),
            "opts": opts, "ww_retrieved": ww["meta"]["retrieved"], "base_ids": sorted(existing_ids),
            "decisions": [decisions[k] for k in keys], "targets": targets,
            "counts": {"lineages": len(keys), "new": len(new_t), "linked": sum(1 for d in decisions.values() if d["action"] == "link"),
                       "review": sum(1 for d in decisions.values() if d["action"] == "review"),
                       "skipped": sum(1 for d in decisions.values() if d["action"] == "skip"),
                       "retier": sum(1 for t in targets if t["retier"])}}


def _commit(d, act, tgt, why, method, lin, entries, new_items, geo):
    """Record a decision and make a new item visible to later candidate searches."""
    if act == "link":
        if tgt in new_items:                                     # merged into a conflict that this run is creating
            new_items[tgt]["lineages"].append(lin["key"])
            for e in entries:
                if e.id == tgt:
                    s, n = _parties(lin)
                    e.tokens |= set(w.words(" ".join(s + n)))
                    e.norm += " ".join(w.words(" ".join(s + n))) + " "
                    e.text_codes |= set(lin["countries"])
        d.update(action="link", targets=[tgt], why=why, method=method)
        return
    vid = f"new:{lin['key']}"
    new_items[vid] = {"lineages": [lin["key"]]}
    s, n = _parties(lin)
    loc = geo.location_code(lin["title"], lin["countries"])
    e = Entry(vid, short_name(lin["title"]), "States: " + ", ".join(s[:6]), " / ".join(d.get("types") or []), "", None, None, None, geo,
              virtual=True, point=[loc] if loc else [], text_codes=lin["countries"], extra_text=" ".join(n[:6]))
    entries.append(e)
    d.update(action="new", why=why, method=method, virtual=vid)


# --------------------------------------------------------------------------- applying a plan (in memory)

def apply_plan(plan, conflicts, history, cfg, ww, today, log=print):
    """-> (conflicts, history, cfg, stats). Nothing is written; raises if the plan does not fit the current data."""
    ids = {c["id"] for c in conflicts}
    missing = [i for i in plan["base_ids"] if i not in ids]
    if missing:
        raise ValueError(f"the plan was made for a different set of conflicts (missing: {missing[:5]})")
    conflicts, cfg = copy.deepcopy(conflicts), copy.deepcopy(cfg)
    rules = cfg.setdefault("conflicts", {})
    cfg.setdefault("max_events_reference_only", 6)
    by_id = {c["id"]: c for c in conflicts}
    stats = {"new": 0, "retier": 0, "linked": 0}
    for t in plan["targets"]:
        if t["new"]:
            if t["id"] in by_id:
                raise ValueError(f"id {t['id']} already exists")
            conflicts.append(copy.deepcopy(t["draft"]))
            rules[t["id"]] = {"match": [], "lineages": list(t["lineages"]), "refresh_days": IMPORT_REFRESH_DAYS,
                              "members": {key: [c["id"] for c in usable_conflicts(ww["lineages"][key])]
                                          for key in t["lineages"]},
                              "note": "added by the one-time War WATCH import (reference-only, no live news job)"}
            stats["new"] += 1
            continue
        rule = rules.setdefault(t["id"], {"match": []})
        before = {str(x) for x in rule.get("lineages") or []}
        rule["lineages"] = sorted(before | {str(x) for x in t["lineages"]}, key=lambda x: (w._num(x), x))
        stats["linked"] += len(set(rule["lineages"]) - before)
        c = by_id[t["id"]]
        if t["retier"] and t["tier"] and c.get("tier") != t["tier"]:
            c["tier_changed"] = {"from": c.get("tier"), "to": t["tier"], "on": today.isoformat(), "by": "War WATCH import",
                                 "reasons": t["tier_reasons"][:4]}
            c["tier"] = t["tier"]
            stats["retier"] += 1
    history2, ap = w.apply(conflicts, history, today=today, ww=ww, cfg=cfg, log=log)
    if not ap.get("loaded"):
        raise RuntimeError("the War WATCH layer could not be applied to the new data (see the log above)")
    stats["apply"] = ap
    return conflicts, history2, cfg, stats


# --------------------------------------------------------------------------- report

def render_report(plan, conflicts_after, today):
    L = []
    c = plan["counts"]
    L.append(f"# War WATCH import: PREVIEW ({today.isoformat()})")
    L.append("")
    L.append(f"War WATCH data retrieved {plan['ww_retrieved'][:10]}. {c['lineages']} situation(s) examined: **{c['new']} new conflict(s)**, "
             f"{c['linked']} already ours or merged into ours, **{c['retier']} dot colour change(s)**, {c['review']} need review, {c['skipped']} skipped.")
    L.append("")
    L.append("## 1. Dot colour changes (one-time)")
    rows = [t for t in plan["targets"] if t["retier"]]
    if not rows:
        L.append("None.")
    for t in rows:
        L.append(f"- **{t['name']}**: {TIER_NAMES.get(t['old_tier'], t['old_tier'])} → **{TIER_NAMES.get(t['tier'], t['tier'])}**: "
                 + "; ".join(t["tier_reasons"][:3]))
    same = [t for t in plan["targets"] if not t["new"] and not t["retier"]]
    kept = [t for t in same if t.get("note")]
    if kept:
        L.append("")
        L.append("Looked at, not changed (your newest reporting decides the current state; War WATCH decides the legal status):")
        for t in kept:
            L.append(f"- **{t['name']}** stays {TIER_NAMES.get(t['tier'], t['tier'])}: {t['note']}")
    same = [t for t in same if not t.get("note")]
    if same:
        L.append("")
        L.append("Unchanged: " + ", ".join(f"{t['name']} ({TIER_NAMES.get(t['tier'], t['tier'])})" for t in same))
    L.append("")
    L.append("## 2. Duplicates detected and merged into your existing conflicts")
    merged = [d for d in plan["decisions"] if d["action"] == "link"]
    if not merged:
        L.append("None.")
    for d in merged:
        L.append(f"- [{d['key']}] {d['title']} → **{', '.join(d['targets'])}** ({d['method']}): {d['why']}")
    L.append("")
    L.append("## 3. New conflicts to add (reference-only, no live news job)")
    new = [t for t in plan["targets"] if t["new"]]
    if not new:
        L.append("None.")
    else:
        L.append("Dot colour of these entries: Flashpoint = War WATCH lists it as ongoing, Watchlist = it ended. " + CAP_NOTE[0].upper() + CAP_NOTE[1:] + ".")
    for t in new:
        dr = t["draft"]
        L.append(f"- **{dr['name']}** ({TIER_NAMES.get(t['tier'])}) · {dr['what'].split(' (')[0]} · dot: {dr['origin']['location']} · "
                 f"lineage {', '.join(t['lineages'])}")
        for d in plan["decisions"]:
            if d["key"] in t["lineages"]:
                L.append(f"    - why new: {d['why']}" + (f" · candidates checked: {', '.join(x['name'] for x in d.get('candidates') or [])}" if d.get("candidates") else ""))
    L.append("")
    L.append("## 4. Needs your decision (nothing was written for these)")
    rev = [d for d in plan["decisions"] if d["action"] == "review"]
    if not rev:
        L.append("None.")
    for d in rev:
        L.append(f"- [{d['key']}] {d['title']}: {d['why']}")
    if rev:
        L.append("")
        L.append("Settle each in `config/warwatch_import_overrides.json` (`\"link\": {\"<key>\": \"<our conflict id>\"}`, `\"new\": [\"<key>\"]` or "
                 "`\"ignore\": [\"<key>\"]`) and run the preview again.")
    L.append("")
    L.append("## 5. Skipped")
    for d in plan["decisions"]:
        if d["action"] == "skip":
            L.append(f"- [{d['key']}] {d['title']}: {d['why']}")
    if conflicts_after is not None:
        L.append("")
        L.append("## 6. “Where this page and War WATCH differ” after the import")
        n = 0
        for cc in conflicts_after:
            for dd in (cc.get("reference") or {}).get("disagreements") or []:
                n += 1
                L.append(f"- **{cc['name']}** ({dd['field']}): {dd['text']}")
        if not n:
            L.append("No differences found.")
        L.append("")
        L.append("## 7. Related conflicts (listed next to each other, not merged, never counted twice)")
        n = 0
        for cc in conflicts_after:
            for r in (cc.get("reference") or {}).get("related") or []:
                n += 1
                L.append(f"- **{cc['name']}** ↔ {r['conflict']} ({r['status']}{', ' + r['end'] if r.get('end') else ''}), situation “{r['situation']}”: {r['why']}")
        if not n:
            L.append("None found.")
        L.extend(["", "## 8. Evidence awaiting review"])
        for cc in conflicts_after:
            ref = cc.get("reference") or {}
            if ref.get("incomplete") or ref.get("review") or any(r.get("review") for r in ref.get("conflicts", [])):
                L.append(f"- {cc['id']} · {len(ref.get('review', []))} unassigned dates · "
                         f"scope incomplete {bool(ref.get('incomplete'))} · legal status {ref.get('status')}")

    return "\n".join(L) + "\n"


# --------------------------------------------------------------------------- I/O

def write_text_atomic(path, text):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def inputs_hash(cfg, overrides, opts):
    raw = json.dumps([cfg, {k: sorted(v) if isinstance(v, set) else v for k, v in overrides.items()}, opts], sort_keys=True, default=str)
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


def make_same_judge(log):
    try:
        import warwatch_llm
        return warwatch_llm.same_conflict_judge(log, max_rounds=150)
    except Exception as e:
        log(f"No model judge available ({str(e)[:120]}): duplicates are decided by geography and named parties only; "
            "unclear cases go to review instead of being guessed.")
        return None


def write_all(plan, conflicts, history, cfg, ww, today, log=print):
    """Compute everything first; write only if all of it worked. Returns stats."""
    new_conflicts, new_history, new_cfg, stats = apply_plan(plan, conflicts, history, cfg, ww, today, log)
    if len(new_conflicts) < len(conflicts):
        raise RuntimeError("refusing to write: the result has fewer conflicts than the input")
    os.makedirs(BACKUP_DIR, exist_ok=True)
    for src in (CONFLICTS_PATH, HISTORY_PATH, w.MAP_PATH, w.OUT_PATH):
        if os.path.exists(src):
            with open(src, "rb") as a, open(os.path.join(BACKUP_DIR, os.path.basename(src)), "wb") as b:
                b.write(a.read())
    w.write_json_atomic(w.OUT_PATH, ww)
    w.write_json_atomic(w.MAP_PATH, new_cfg)
    new_history.sort(key=lambda h: h["date"], reverse=True)
    w.write_json_atomic(HISTORY_PATH, new_history)
    w.write_json_atomic(CONFLICTS_PATH, new_conflicts)
    w.write_json_atomic(MARKER_PATH, {
        "done": True, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "war_watch_retrieved": plan["ww_retrieved"],
        "opts": plan["opts"], "counts": plan["counts"], "stats": {k: v for k, v in stats.items() if k != "apply"},
        "created": [{"id": t["id"], "name": t["name"], "tier": t["tier"], "lineages": t["lineages"]} for t in plan["targets"] if t["new"]],
        "retiered": [{"id": t["id"], "from": t["old_tier"], "to": t["tier"]} for t in plan["targets"] if t["retier"]],
        "merged": [{"key": d["key"], "title": d["title"], "into": d["targets"], "method": d["method"]} for d in plan["decisions"] if d["action"] == "link"],
        "review": [{"key": d["key"], "title": d["title"], "why": d["why"]} for d in plan["decisions"] if d["action"] == "review"],
        "backup": BACKUP_DIR,
        "note": "The import ran once. To undo it: restore the files in the backup folder (or git revert the import commit). "
                "To import situations that were left in 'review', settle them in config/warwatch_import_overrides.json and run the import "
                "again with force=true: everything already imported is recognised and left alone.",
    })
    return stats, new_conflicts


def _summary(text):
    p = os.environ.get("GITHUB_STEP_SUMMARY")
    if p:
        try:
            with open(p, "a", encoding="utf-8") as fh:
                fh.write(text + "\n")
        except OSError:
            pass


def run(mode, opts, only=None, limit=None, force=False, no_judge=False, log=print, today=None):
    today = today or datetime.now(timezone.utc).date()
    if mode == "probe":
        return w.run_fetch(probe=True, scope="all", only=only or "ukraine", limit=limit or 2, log=log)
    marker = w.load_json(MARKER_PATH)
    if mode == "apply" and marker and marker.get("done") and not force:
        log(f"REFUSED: the import already ran on {marker.get('at')}. Nothing was changed. "
            "Run it with force=true only to import situations that were left in review.")
        return EXIT_DONE
    conflicts = w.load_json(CONFLICTS_PATH)
    history = w.load_json(HISTORY_PATH)
    cfg = w.load_json(w.MAP_PATH, {}) or {}
    if not isinstance(conflicts, list) or not isinstance(history, list) or not cfg.get("conflicts"):
        log("FAILED: data/conflicts.json, data/history.json or config/warwatch_map.json is missing or unreadable. Nothing written.")
        return 2
    overrides = load_overrides()
    geo = warwatch_geo.load(GEO_PATH)
    h = inputs_hash(cfg, overrides, dict(opts, entries=conflicts, history=history))

    plan = ww = None
    if mode == "apply":                                     # use exactly what the preview showed, when it is still valid
        saved, ww_saved = w.load_json(CACHE_PLAN), w.load_data(CACHE_WW)
        if (saved and ww_saved and saved.get("inputs") == h and saved["plan"].get("version") == PLAN_VERSION
                and set(saved["plan"]["base_ids"]) <= {c["id"] for c in conflicts}):
            plan, ww = saved["plan"], ww_saved
            log(f"Using the plan from the preview made {plan['created']} (same War WATCH data, same settings).")
        else:
            log("No valid saved preview found: the plan is being computed now (it may differ in detail from an earlier preview).")
    if plan is None:
        judge_kind = None if no_judge else w.make_judge(log, max_rounds=120)
        rc = w.run_fetch(scope="all", out_path=CACHE_WW, prev_path=w.OUT_PATH, judge=judge_kind, log=log)
        if rc:
            return rc
        ww = w.load_data(CACHE_WW)
        if not ww:
            log("FAILED: the fetched War WATCH data is not valid. Nothing written.")
            return 2
        plan = make_plan(ww, conflicts, cfg, overrides, geo, None if no_judge else make_same_judge(log), today, opts, log, history=history)
    log(f"Plan: {plan['counts']}")
    try:
        after, _, _, _ = apply_plan(plan, conflicts, history, cfg, ww, today, log=lambda *_: None)
    except Exception as e:
        log(f"FAILED while testing the plan on a copy of the data: {e}. Nothing written.")
        return 2
    report = render_report(plan, after, today).replace("PREVIEW", "APPLIED" if mode == "apply" else "PREVIEW")
    write_text_atomic(CACHE_REPORT, report)
    log(report)
    _summary(report)
    if mode == "preview":
        w.write_json_atomic(CACHE_PLAN, {"inputs": h, "plan": plan})
        log("PREVIEW done: nothing in data/ or config/ was changed. Run again with mode=apply to apply exactly this plan.")
        return 0
    if plan["counts"]["new"] > opts["max_new"]:
        log(f"REFUSED: the plan would add {plan['counts']['new']} conflicts (limit {opts['max_new']}). This usually means the parser "
            "grouped situations wrongly. Nothing written; raise max_new only after reading the preview.")
        return EXIT_TOO_MANY
    stats, _ = write_all(plan, conflicts, history, cfg, ww, today, log)
    log(f"APPLIED: {stats['new']} new conflict(s), {stats['retier']} dot colour change(s), {stats['linked']} situation(s) merged into existing conflicts. "
        f"Marker written to {MARKER_PATH}; backup in {BACKUP_DIR}/.")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="One-time War WATCH import")
    ap.add_argument("mode", choices=("probe", "preview", "apply"))
    ap.add_argument("--only", help="probe: read the pages of situations whose title contains this text (default: ukraine)")
    ap.add_argument("--limit", type=int, help="probe: at most this many situations' pages (default 2)")
    ap.add_argument("--tiers", default=",".join(DEFAULTS["tiers"]), help="which dot colours may be ADDED: war,flash,watch")
    ap.add_argument("--ended-within-months", type=int, default=DEFAULTS["ended_within_months"],
                    help="do not add conflicts that ended more than this many months ago (0 = no limit)")
    ap.add_argument("--no-retier", action="store_true", help="do not change the dot colour of conflicts you already have")
    ap.add_argument("--max-new", type=int, default=DEFAULTS["max_new"])
    ap.add_argument("--force", action="store_true", help="apply even though the import already ran (only imports what is still missing)")
    ap.add_argument("--no-judge", action="store_true", help="no model checks at all (geography and named parties only)")
    a = ap.parse_args(argv)
    tiers = [t for t in (x.strip() for x in a.tiers.split(",")) if t in TIER_NAMES]
    opts = {"tiers": tiers or DEFAULTS["tiers"], "ended_within_months": a.ended_within_months, "retier": not a.no_retier, "max_new": a.max_new}
    return run(a.mode, opts, only=a.only, limit=a.limit, force=a.force, no_judge=a.no_judge)


if __name__ == "__main__":
    import warwatch_import as _canonical     # run as a script: use the importable module (one copy of every helper)
    sys.exit(_canonical.main(sys.argv[1:]))
