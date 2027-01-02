"""Free research of possible NEW wars found by the world scan (scripts/rss_sources.py), and the step that puts one on the map.

No Tavily credits are used anywhere in this file:
  evidence  = the news-feed items the world scan collected for the place  +  a free DuckDuckGo news search, kept only if
              the outlet is on the site's allow-list (same trust rules as every other source);
  research  = the same two independent researchers and conditional referee as the 15 tracked conflicts;
  result    = a CANDIDATE record in data/candidates.json. A candidate never reaches the map by itself.

  status 'ready'  two live sources, at least one Tier 1 or 2, and the models describe real fighting (elevated or above)
  status 'weak'   anything less (kept, shown in the log, re-checked later)

Adding a candidate to the map is a human decision: the 'Add candidate to map' workflow calls `approve` below. It adds the
place as a normal conflict (tier Flashpoint, never Active war), with its news keywords and War WATCH rule. It then shares
the monthly Tavily credits evenly with the other conflicts (see tavily_share in update.py); the total spent does not grow.

CLI:  python scripts/candidates.py approve "Mozambique" """
import json
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import day_words  # noqa: E402
import rss_sources  # noqa: E402

CANDIDATES_FILE = "data/candidates.json"
WARWATCH_MAP_FILE = os.path.join(HERE, "..", "config", "warwatch_map.json")
MAX_PER_RUN = 2             # free-tier model quotas are shared with the daily run
RESEARCH_EVERY_DAYS = 3     # a place is re-researched at most this often
KEEP_DAYS = 21              # a candidate that is no longer on the radar for this long is dropped


def ddg_results(query, tier_of, limit=15):
    """Free news search; only outlets on the allow-list survive. Returns Tavily-shaped dicts. Never raises."""
    try:
        try:
            from ddgs import DDGS
        except ImportError:
            from duckduckgo_search import DDGS
        out = []
        with DDGS() as d:
            for r in d.news(query, max_results=limit, timelimit="w"):
                url = r.get("url") or ""
                if not url or tier_of(url) is None:
                    continue
                out.append({"title": r.get("title") or "", "url": url, "content": (r.get("body") or "")[:500],
                            "published_date": r.get("date") or "", "origin": "ddg"})
        return out
    except Exception as e:
        print(f"  free search failed for {query!r}: {str(e)[:120]}")
        return []


def merge_results(*lists):
    seen, out = set(), []
    for lst in lists:
        for r in lst:
            key = (r.get("url") or "").split("?")[0].rstrip("/")
            if key and key not in seen:
                seen.add(key)
                out.append(r)
    return out


def research_place(place, results, u, radar_row=None):
    """Two researchers + conditional referee over `results`. Returns a candidate record, or None if no model answered."""
    results = sorted(results, key=lambda x: u.tier_of(x.get("url")) or 9)[:15]
    for r in results:
        if r.get("tier_override"):
            u.TIER_OVERRIDES[r["url"]] = r["tier_override"]
    pseudo = {"id": re.sub(r"\W+", "-", place.lower()).strip("-"), "name": place, "tier": "flash"}
    prompt = u.research_prompt(pseudo, results, "None recorded yet (new place).", None, "")
    taken, a, b, a_src, b_src = set(), None, None, None, None
    try:
        a, a_src = u.run_researcher("A", prompt, taken)
    except Exception as e:
        print(f"  candidate {place}: researcher A failed: {e}")
    try:
        b, b_src = u.run_researcher("B", prompt, taken)
    except Exception as e:
        print(f"  candidate {place}: researcher B failed: {e}")
    if a is None and b is None:
        return None
    if a is not None and b is not None:
        verified = f"{a_src}+{b_src}"
        final = a
        flags = u.compare(a, b)
        if flags:
            try:
                final, rev = u.groq_with_fallback_src("openai/gpt-oss-120b", u.review_prompt(pseudo, results, a, b, flags, "None", None),
                                                      max_tokens=4000, json_mode=False)
                verified += f"+{rev}-review"
            except Exception as e:
                print(f"  candidate {place}: referee failed ({e}); using A")
    else:
        final, verified = (a or b), f"{a_src or b_src}-only"
    if not isinstance(final, dict) or "current" not in final:
        return None
    urls = [x["url"] for x in results if x.get("url")]
    live = [s for s in final.get("sources", []) if isinstance(s, dict) and s.get("url") and u.url_valid(s["url"], urls)]
    live.sort(key=lambda s: u.tier_of(s.get("url")) or 9)
    conf, _ = u.adjust_confidence(final.get("confidence") or "low", live)
    if conf == "high":
        conf = "medium"                      # a candidate is never "high": it has had no daily re-checks
    esc = u.escalation.parse_checklist(final.get("escalation")) or {}
    good_src = any((u.tier_of(s["url"]) or 9) <= 2 for s in live)
    real_fighting = esc.get("state") in ("elevated", "high", "critical")
    ready = len(live) >= 2 and good_src and real_fighting and a is not None and b is not None
    summary = day_words.dated(str(final["current"]), results, datetime.now(timezone.utc).date(), u)
    return {"place": place, "status": "ready" if ready else "weak", "current": summary[:600],
            "sources": live[:4], "confidence": conf, "state": esc.get("state"), "verified_by": verified,
            "researched": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "reports": (radar_row or {}).get("items"), "outlets": (radar_row or {}).get("outlets")}


def load(path=CANDIDATES_FILE):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) and isinstance(d.get("candidates"), list) else {"candidates": []}
    except (OSError, ValueError):
        return {"candidates": []}


def run(radar, u, path=CANDIDATES_FILE, ddg=ddg_results, today=None, sleep=time.sleep):
    """Research up to MAX_PER_RUN 'new' radar places that are due. Saves data/candidates.json. Never raises."""
    try:
        today = today or datetime.now(timezone.utc)
        db = load(path)
        by = {c["place"]: c for c in db["candidates"]}
        evidence = radar.get("_evidence", {})
        rows = {r["place"]: r for r in radar.get("places", []) if r["status"] == "new"}
        due = []
        for place, row in rows.items():
            old = by.get(place)
            if old:
                try:
                    if today - datetime.fromisoformat(old["researched"]) < timedelta(days=RESEARCH_EVERY_DAYS):
                        continue
                except (KeyError, ValueError):
                    pass
            due.append(place)
        for place in due[:MAX_PER_RUN]:
            print(f"  candidate: researching {place} (free: feeds + search)")
            res = merge_results(evidence.get(place, []), ddg(f"{place} war fighting attack", u.tier_of))
            sleep(2.0)
            rec = research_place(place, res, u, rows[place]) if len(res) >= 2 else None
            if rec:
                by[place] = rec
                print(f"  candidate: {place} -> {rec['status']} ({rec['confidence']}, {len(rec['sources'])} source(s))")
        keep = []
        for place, c in by.items():
            if place in rows or today - datetime.fromisoformat(c.get("researched") or today.isoformat()) < timedelta(days=KEEP_DAYS):
                keep.append(c)
        keep.sort(key=lambda c: (c["status"] != "ready", c["place"]))
        u.save_if_changed(path, {"note": "Possible new conflicts found by the world scan and researched with free sources. "
                                          "Not on the map until approved (Actions -> Add candidate to map).",
                                 "candidates": keep})
        return keep
    except Exception as e:
        print(f"WARN candidates skipped: {e}")
        return []


PROFILE_PROMPT = """From the sources below ONLY, describe the armed conflict in {place}. Return ONLY JSON:
{{"who": "the parties, like 'A vs B' (max 90 chars)", "what": "what it is about (max 140 chars)",
 "when": "when it started and key dates (max 140 chars)", "how": "how the fighting is carried out (max 180 chars)"}}
Use "Not yet established" for anything the sources do not support. No outside knowledge, no opinions.

Briefing: {current}
Sources: {sources}"""


def add_settings(slug, place, aliases=(), keywords_path=rss_sources.KEYWORDS_FILE, map_path=WARWATCH_MAP_FILE):
    """Give a new conflict its news keywords and War WATCH matching rule. Existing entries are never touched.
    The War WATCH rule matches only a situation named for this place: no box is better than a wrong one."""
    words = list(dict.fromkeys(w.lower() for w in [place, *aliases] if w))
    low = place.lower()
    wanted = ((keywords_path, None, words),
              (map_path, "conflicts", {"match": [[f"armed conflicts in {low}"], [f"armed conflict in {low}"]],
                                       "note": "added with the map entry"}))
    for file, section, value in wanted:
        with open(file, encoding="utf-8") as f:
            text = f.read()
        data = json.loads(text)
        table = data[section] if section else data
        if slug in table:
            continue
        table[slug] = value
        if section:
            new = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        else:                                     # one line per conflict, like the rest of that file
            new = text.rstrip().rstrip("}").rstrip() + f",\n  {json.dumps(slug)}: {json.dumps(value, ensure_ascii=False)}\n}}\n"
        json.loads(new)
        with open(file, "w", encoding="utf-8") as f:
            f.write(new)


def approve(place, u, conflicts_path="data/conflicts.json", path=CANDIDATES_FILE, places_path=None,
            keywords_path=None, map_path=None):
    """Put a 'ready' candidate on the map as a Flashpoint conflict. Returns the new entry. Raises with a clear message."""
    cand = next((c for c in load(path)["candidates"] if c["place"].lower() == place.lower()), None)
    if not cand:
        raise SystemExit(f"'{place}' is not in {path}. Known candidates: " + ", ".join(c["place"] for c in load(path)["candidates"]))
    if cand["status"] != "ready":
        raise SystemExit(f"'{cand['place']}' is only '{cand['status']}': it needs two live sources (one Tier 1 or 2) and real fighting.")
    places = rss_sources.load_json(places_path or rss_sources.PLACES_FILE)
    coords = places.get("coords", {}).get(cand["place"])
    if not coords:
        raise SystemExit(f"No coordinates for '{cand['place']}': add it to coords in config/rss_places.json first.")
    with open(conflicts_path, encoding="utf-8") as f:
        conflicts = json.load(f)
    slug = re.sub(r"\W+", "-", cand["place"].lower()).strip("-")
    if any(c.get("id") == slug or c.get("name", "").lower() == cand["place"].lower() for c in conflicts):
        raise SystemExit(f"'{cand['place']}' is already on the map.")
    prof = u.groq_with_fallback(u.GPTOSS_MODEL, PROFILE_PROMPT.format(
        place=cand["place"], current=cand["current"], sources="; ".join(s.get("label", "") for s in cand["sources"])),
        max_tokens=800, json_mode=False)
    pick = lambda k, n: (str(prof.get(k) or "Not yet established")[:n]) if isinstance(prof, dict) else "Not yet established"
    entry = {"id": slug, "name": cand["place"], "lat": float(coords[0]), "lon": float(coords[1]), "tier": "flash",
             "who": pick("who", 90), "what": pick("what", 140), "when": pick("when", 140), "how": pick("how", 180),
             "current": cand["current"], "sources": cand["sources"], "confidence": cand["confidence"],
             "verified_by": cand["verified_by"] + "+candidate", "updated": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    conflicts.append(entry)
    u.save_if_changed(conflicts_path, conflicts)
    add_settings(slug, cand["place"], places.get("places", {}).get(cand["place"], []),
                 keywords_path or rss_sources.KEYWORDS_FILE, map_path or WARWATCH_MAP_FILE)
    return entry


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "approve":
        import update as _u
        e = approve(sys.argv[2], _u)
        print(f"Added {e['name']} to the map as a Flashpoint ({e['lat']}, {e['lon']}); news keywords and War WATCH rule added.")
        print(json.dumps({k: e[k] for k in ('who', 'what', 'when', 'how')}, indent=1, ensure_ascii=False))
    else:
        print(__doc__)
