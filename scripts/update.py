#!/usr/bin/env python3
"""
Balanced advanced/basic schedule + fuzzy/LLM duplicate handling
+ tier-aware source weighting + perspective and escalation fields.

Duplicate handling layers:
  1. Prompt injection — models see what's already recorded.
  2. LLM merge — same-date near-duplicates and same-incident multi-angle
     accounts are combined into one entry (reviewed in small batches).
  3. Fuzzy prune — high-similarity cross-day repeats are dropped.

Tier-aware trust layers (Options 1+2):
  1. Prompt injection — SOURCE_TIERS + SOURCE_WEIGHTING_RULES tell the
     model how to weight sources when they disagree.
  2. Post-processing — adjust_confidence() enforces a confidence floor:
     no `high` without a Tier 1 source; no `medium` if only Tier 3 cited.

Perspective + Escalation:
  - perspective: descriptive (framing divergence Tier 1 vs Tier 3), no smoothing
  - escalation: the models fill in a checklist (state + position + the event behind it); scripts/escalation.py
    builds the published score from it and from the site's own event log (see that file's docstring)

Date guards (event insertion, applied in this order):
  - URL override: correct dates using article URL paths or Tavily metadata
  - Guard 1 (pre-flight): reject events more than +1 day in the future
    (allows timezone slips). Runs BEFORE Guard 0 so impossible dates never
    consume external verifier (scripts/verify_dates_free.py) queries.
  - Guard 0: queue event to data/pending_dates.json for external verification
    (scripts/verify_dates_free.py) if unquoted AND not rescued by URL override.
  - Guard 2: reject events where even the NEWEST source article was published
    BEFORE the claimed event date (impossible — can't report on something that
    hasn't happened). Tolerates ±1 day for timezone differences.
  - Guard 3: reject stale events older than 14 days (backstop for wrong-month errors)
"""
import email.utils
import json, os, re, sys, time, hashlib, random, requests
from collections import defaultdict
from datetime import date, datetime, timezone, timedelta
from urllib.parse import urlparse

import ceasefire_indicator as cfi  # scripts/ceasefire_indicator.py (same folder)
import warwatch                    # scripts/warwatch.py: War WATCH reference layer (same folder)
import escalation                  # scripts/escalation.py: evidence-anchored escalation score (same folder)
import calendar
import rss_sources                 # scripts/rss_sources.py: news feeds for Tier 1 outlets Tavily cannot return
import candidates                  # scripts/candidates.py: free research of possible new wars; free-search conflicts
import event_kind                  # scripts/event_kind.py: fighting / military / politics / unrelated (rules, free)
import activity                    # scripts/activity.py: UCDP monthly counts for reference-only entries (free)
import card_refresh                # scripts/card_refresh.py: keeps What / When / How true to the news (free)
import claim_check                 # scripts/claim_check.py: separate reading for the two researchers; claim check (free)
import day_words                   # scripts/day_words.py: weekdays become dates or are removed (free)

TAVILY    = os.environ["TAVILY_API_KEY"]
GROQ      = os.environ["GROQ_API_KEY"]
CF_ACCT   = os.environ["CF_ACCOUNT_ID"]
CF_TOKEN  = os.environ["CF_API_TOKEN"]
# Optional: independent fallback model used only when Groq fails. If it is not
# set, the fallback fails gracefully (that run counts as a single-model run).
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")

USAGE_FILE    = "data/tavily_usage.json"
CYCLE_BUDGET  = 1000
SAFETY_BUFFER = 50

# ---------- tiered allowlist ----------
TIER_1_DOMAINS = [
    "reuters.com", "apnews.com", "afp.com", "bbc.com", "bbc.co.uk",
    "theguardian.com", "nytimes.com", "washingtonpost.com", "welt.de",
    "ctvnews.ca", "thestar.com",
]

TIER_2_DOMAINS = [
    "crisisgroup.org", "un.org", "unhcr.org", "cfr.org", "who.int",
    "icrc.org", "hrw.org", "amnesty.org",
    "theamericanconservative.com", "longwarjournal.org", "nationalinterest.org",
    "warontherocks.com", "henryjacksonsociety.org", "worldview.stratfor.com",
]

TIER_3_DOMAINS = [
    "kyivindependent.com", "kyivpost.com", "haaretz.com", "timesofisrael.com",
    "middleeasteye.net", "sudantribune.com", "thehindu.com", "dawn.com",
    "scmp.com", "arabnews.com", "gulfnews.com", "radiosvoboda.org",
    "africanews.com", "allafrica.com", "al-monitor.com", "jpost.com",
    "thediplomat.com", "asiatimes.com", "japantimes.co.jp", "the-japan-news.com",
    "aljazeera.com", "france24.com", "rfi.fr", "dw.com", "channelnewsasia.com",
]

ALLOWED = TIER_1_DOMAINS + TIER_2_DOMAINS + TIER_3_DOMAINS

SOURCE_TIERS = {}
for _d in TIER_1_DOMAINS: SOURCE_TIERS[_d] = 1
for _d in TIER_2_DOMAINS: SOURCE_TIERS[_d] = 2
for _d in TIER_3_DOMAINS: SOURCE_TIERS[_d] = 3

TIER_OVERRIDES = {}      # url -> tier, for feed items whose link does not show the outlet (Google News links)

def tier_of(url):
    if not url or not isinstance(url, str):
        return None
    if url in TIER_OVERRIDES:
        return TIER_OVERRIDES[url]
    try:
        host = urlparse(url).hostname or ''
    except Exception:
        return None
    host = host.lower()
    if host.startswith('www.'):
        host = host[4:]
    for d, t in SOURCE_TIERS.items():
        if host == d or host.endswith('.' + d):
            return t
    return None

def tier_mix(items):
    """'T1=2 T2=0 T3=7 other=1' for a list of dicts that carry a 'url'. Log text only."""
    n = {1: 0, 2: 0, 3: 0, 9: 0}
    for x in items:
        n[tier_of(x.get("url")) or 9] += 1
    return f"T1={n[1]} T2={n[2]} T3={n[3]} other={n[9]}"

def domain_in_tier(url, tier):
    return tier_of(url) == tier

def adjust_confidence(confidence, sources):
    counts = {1: 0, 2: 0, 3: 0, 'unknown': 0}
    for s in sources:
        t = tier_of(s.get('url'))
        if t in (1, 2, 3):
            counts[t] += 1
        else:
            counts['unknown'] += 1

    conf = confidence or 'medium'
    tier1 = counts[1]
    tier2 = counts[2]

    if tier1 == 0 and tier2 == 0:
        if conf != 'low':
            return 'low', f'no Tier 1/2 sources (Tier 3: {counts[3]}, unknown: {counts["unknown"]})'
        return conf, None

    if tier1 == 0 and conf == 'high':
        return 'medium', f'no Tier 1 source (Tier 2: {tier2}, Tier 3: {counts[3]})'

    return conf, None

# ---------- search ----------
# One basic search costs 1 credit whether it returns 10 or 20 results, and the allow-list has ~50 domains of
# which only 11 are Tier 1, so a wider pool is the free way to let Tier 1 reporting reach the models.
TAVILY_MAX_RESULTS = 15

def tavily(query, depth="basic"):
    r = requests.post("https://api.tavily.com/search", json={
        "api_key": TAVILY,
        "query": query,
        "search_depth": depth,
        "max_results": TAVILY_MAX_RESULTS,
        "time_range": "week",
        "include_domains": ALLOWED,
        "include_published_date": True
    }, timeout=60)
    r.raise_for_status()
    return r.json().get("results", [])

# ---------- fuzzy helpers ----------
def _tokens(s):
    if not s or not isinstance(s, str):
        return set()
    s = re.sub(r'[^\w\s]', ' ', s.lower())
    return set(s.split())

def _jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)

_FILLER = {"a", "an", "the", "in", "on", "of", "to", "and", "at", "by", "for", "with", "near", "from", "after", "over"}


def _headline(event):
    return [w for w in re.sub(r"[^\w\s]", " ", str(event.get("title") or "").lower()).split() if w not in _FILLER]


_DENIAL = re.compile(r"\b(?:no|not|den(?:y|ies|ied|ial)|reject(?:s|ed)?|refus\w+|dismiss\w*|false|halt(?:s|ed)?)\b", re.I)


def _counts(event):
    words = re.findall(r"\d[\d,]*|[a-z]+", str(event.get("title") or "").lower())
    return {n for n in map(escalation._to_number, words) if n}


def _contradicts(a, b):
    """Headlines that look alike but say different things. These are never merged: both stay visible."""
    if bool(_DENIAL.search(str(a.get("title") or ""))) != bool(_DENIAL.search(str(b.get("title") or ""))):
        return True                                       # 'agrees ceasefire' / 'rejects ceasefire'
    p, q = _headline(a), _headline(b)
    if p and q and p[0] != q[0] and sorted(p) == sorted(q):
        return True                                       # 'Russia strikes Ukraine' / 'Ukraine strikes Russia'
    m, n = _counts(a), _counts(b)
    if m - n and n - m:
        low, high = sorted((max(m - n), max(n - m)))
        return high > 2 * low                             # '5 killed' / '50 killed'; a toll going 5 -> 7 still merges
    return False


def _is_duplicate_pair(a, b):
    if a.get("source") == "warwatch" or b.get("source") == "warwatch":
        return False  # War WATCH deduplicates by owner and source in its own pass
    if a.get('owner') != b.get('owner') or (a.get('conflict_id') and b.get('conflict_id')
                                              and a['conflict_id'] != b['conflict_id']):
        return False
    if a.get('conflict') != b.get('conflict'):
        return False
    try:
        da = date.fromisoformat(a.get('date', ''))
        db = date.fromisoformat(b.get('date', ''))
    except (ValueError, TypeError):
        return False
    if abs((da - db).days) > 2 or _contradicts(a, b):
        return False
    ta = _tokens(a.get('title', ''))
    tb = _tokens(b.get('title', ''))
    if ta and tb and _jaccard(ta, tb) >= 0.65:
        return True
    da_toks = _tokens(a.get('description', ''))
    db_toks = _tokens(b.get('description', ''))
    if da_toks and db_toks and _jaccard(da_toks, db_toks) >= 0.70:
        return True
    # Same day and one headline is the other with details added at the end ('Drone strikes in Gedaref' /
    # '... kill three civilians'). Anything put in front or in the middle ('No ...', 'Ukraine denies ...') keeps both.
    short, long_ = sorted((_headline(a), _headline(b)), key=len)
    if da == db and len(short) >= 3 and long_[:len(short)] == short:
        return True
    return False

def is_duplicate_event(new_ev, existing_history):
    for ex in existing_history:
        if _is_duplicate_pair(new_ev, ex):
            return True
    return False

def prune_history_duplicates(history):
    if len(history) < 2:
        return history, 0
    indexed = sorted(enumerate(history), key=lambda p: (p[1].get('date', ''), p[0]))
    kept = []
    kept_indices = set()
    for orig_idx, entry in indexed:
        twin = next((k for k in kept if _is_duplicate_pair(entry, k)), None)
        if twin is None:
            kept.append(entry)
            kept_indices.add(orig_idx)
        elif entry.get("support") and not twin.get("support"):      # do not lose the checked source links
            twin.update({k: entry[k] for k in ("support", "outlets") if k in entry})
    removed = len(history) - len(kept)
    return [e for i, e in enumerate(history) if i in kept_indices], removed

# ---------- same-date merge ----------
def find_same_day_groups(history, days_back=21):
    cutoff = datetime.now(timezone.utc).date() - timedelta(days=days_back)
    by_key = defaultdict(list)
    for idx, e in enumerate(history):
        if e.get('source') in ('gemini', 'warwatch'):   # War WATCH entries keep their own provenance; never LLM-merged
            continue
        try:
            ed = date.fromisoformat(e.get('date', ''))
        except (ValueError, TypeError):
            continue
        if ed < cutoff:
            continue
        key = (e.get('conflict_id') or e.get('conflict', ''), e.get('owner'), e.get('date', ''))
        by_key[key].append(idx)
    return [indices for indices in by_key.values() if len(indices) >= 2]

def find_incident_groups(history, days_back=21):
    """The same incident logged on neighbouring days (same conflict, same death figure, same place): reviewed by the
    same merge step as same-day groups. -> list of index lists."""
    cutoff = datetime.now(timezone.utc).date() - timedelta(days=days_back)
    rows = []
    for idx, e in enumerate(history):
        if e.get('source') in ('gemini', 'warwatch') or str(e.get('date', '')) < cutoff.isoformat():
            continue
        deaths = escalation.parse_deaths(f"{e.get('title') or ''}. {e.get('description') or ''}")
        if deaths:
            rows.append(dict(idx=idx, key=(e.get('conflict_id') or e.get('conflict', ''), e.get('owner')),
                             date=e.get('date', ''), title=e.get('title', ''),
                             description=e.get('description', ''), deaths=deaths))
    groups = []
    for row in sorted(rows, key=lambda r: r['date']):
        for g in groups:
            if g[0]['key'] == row['key'] and event_kind.same_incident(g[0], row):
                g.append(row)
                break
        else:
            groups.append([row])
    return [[r['idx'] for r in g] for g in groups if len({r['date'] for r in g}) >= 2]

# The merge prompt used to carry EVERY same-day group in a single call. With
# dozens of groups the reply came back cut off / malformed, the whole merge
# failed, and the groups piled up run after run. They are now reviewed in
# small batches so one bad reply only costs one batch.
MERGE_BATCH_SIZE = 8       # same-day groups sent to the model per merge call
MERGE_BATCH_PAUSE = 15.0   # seconds between merge calls: Groq's free tier limits TOKENS per minute, and one batch
                           # is several thousand tokens, so 3 s apart guaranteed 429 errors after the first batch
MERGE_MAX_BATCHES = 3      # batches per run; the rest of a backlog waits for the next run (newest groups first)
MERGE_REVIEWED_FILE = "data/merge_reviewed.json"
MERGE_REVIEWED_DAYS = 45   # how long a "reviewed, keep separate" answer is remembered

def group_signature(history, indices):
    """Same entries -> same signature. A new event added to the group changes it, so the group is reviewed again."""
    ids = sorted(str(history[i].get("id") or f"{history[i].get('title','')}|{history[i].get('date','')}") for i in indices)
    return hashlib.sha1("|".join(ids).encode()).hexdigest()[:16]

def load_reviewed(path=MERGE_REVIEWED_FILE):
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}

def save_reviewed(reviewed, path=MERGE_REVIEWED_FILE, today=None):
    today = today or datetime.now(timezone.utc).date()
    keep = {}
    for sig, day in reviewed.items():
        try:
            if (today - date.fromisoformat(str(day))).days <= MERGE_REVIEWED_DAYS:
                keep[sig] = day
        except ValueError:
            continue
    return save_if_changed(path, keep)

def _merge_batch(groups, history, label=""):
    """Review ONE batch of same-day groups. Returns a list of merges (possibly
    empty), or None if the model call or its reply could not be used. Group
    ids in the prompt are local to the batch (0..n-1)."""
    groups_data = []
    for i, indices in enumerate(groups):
        entries = [history[idx] for idx in indices]
        groups_data.append({
            "group": i,
            "conflict": entries[0].get('conflict', ''),
            "date": entries[0].get('date', ''),
            "entries": [
                {"title": e.get('title', ''), "description": e.get('description', '')}
                for e in entries
            ],
        })

    prompt = f"""You are consolidating a conflict-tracker's event log.
Below are groups of events recorded on the same or neighbouring days for the SAME conflict.
Some groups contain duplicates or opposing/different-side accounts of the SAME
incident; others contain genuinely distinct events that happened on the same day.

For each group:
- If ALL entries describe the SAME event — including different angles, sides,
  claims, or counter-claims regarding the SAME underlying incident on that
  day — output merge=true with a single merged entry combining unique factual
  details and perspectives from all of them, with clear attribution ("X said",
  "Y reported") where claims differ. Do NOT invent facts.
  Max 80 chars for title, 1-3 sentences for description.
- If entries describe genuinely DISTINCT incidents on the same day (different
  underlying events/locations/actions) → output merge=false for the whole group.

Return ONLY a JSON array in this exact shape:
[
  {{"group": 0, "merge": true, "title": "...", "description": "..."}},
  {{"group": 1, "merge": false}}
]

Groups:
{json.dumps(groups_data, indent=2, ensure_ascii=False)}
"""

    try:
        result = groq_with_fallback(
            "openai/gpt-oss-120b", prompt, max_tokens=2500, json_mode=False
        )
    except Exception as e:
        print(f"  merge LLM failed{label}: {e}")
        return None

    if isinstance(result, dict):
        for key in ("results", "merges", "groups"):
            if key in result and isinstance(result[key], list):
                result = result[key]
                break
    if not isinstance(result, list):
        print(f"  merge LLM returned unexpected type{label}: {type(result).__name__}")
        return None

    merges = []
    for item in result:
        if not isinstance(item, dict):
            continue
        if not item.get("merge"):
            continue
        gi = item.get("group")
        if not isinstance(gi, int) or gi < 0 or gi >= len(groups):
            continue
        merges.append({
            "group": gi,
            "indices": groups[gi],
            "title": (item.get("title") or "").strip(),
            "description": (item.get("description") or "").strip(),
        })
    return merges

def merge_groups_with_llm(groups, history, reviewed=None):
    """Review same-day groups, MERGE_BATCH_SIZE at a time. A batch that fails is reported and skipped; the other
    batches still go ahead. With `reviewed` (signature -> date, updated in place) a group the model has already
    answered about is not asked again, and at most MERGE_MAX_BATCHES batches are sent per run (newest first)."""
    if not groups:
        return []
    if reviewed is not None:
        today = datetime.now(timezone.utc).date().isoformat()
        fresh = [g for g in groups if group_signature(history, g) not in reviewed]
        fresh.sort(key=lambda g: max(history[i].get("date", "") for i in g), reverse=True)
        limit = MERGE_MAX_BATCHES * MERGE_BATCH_SIZE
        print(f"  merge: {len(groups) - len(fresh)} group(s) already reviewed, {len(fresh)} new"
              + (f"; sending {limit} now, the rest next run" if len(fresh) > limit else ""))
        groups = fresh[:limit]
        if not groups:
            return []
    n_batches = (len(groups) + MERGE_BATCH_SIZE - 1) // MERGE_BATCH_SIZE
    merges = []
    failed = 0
    for b in range(n_batches):
        chunk = groups[b * MERGE_BATCH_SIZE:(b + 1) * MERGE_BATCH_SIZE]
        if b > 0:
            time.sleep(MERGE_BATCH_PAUSE)
        got = _merge_batch(chunk, history, label=f" (batch {b + 1}/{n_batches})")
        if got is None:
            failed += 1
        else:
            merges.extend(got)
            if reviewed is not None:      # a usable answer = reviewed (merged or kept apart); a failure is retried
                for g in chunk:
                    reviewed[group_signature(history, g)] = today
    if failed:
        print(f"  merge: {failed} of {n_batches} batch(es) FAILED - "
              f"those groups were not reviewed this run")
    return merges

def apply_merges(history, merges):
    remove_indices = set()
    for m in merges:
        indices = m["indices"]
        entries = [history[idx] for idx in indices]

        def time_score(e):
            v = e.get('time_verified')
            tier = 2 if v == 'verified' else 1 if v == 'approximate' else 0
            try:
                cnt = int(e.get('time_source_count') or 0)
            except (ValueError, TypeError):
                cnt = 0
            return (tier, cnt)

        best = max(entries, key=time_score)
        final_title = m["title"] or best.get('title', '')
        final_desc = m["description"] or best.get('description', '')

        merged = {
            "id": hashlib.sha1(
                f"{best.get('conflict','')}|{best.get('date','')}|{final_title}".encode()
            ).hexdigest()[:12],
            "date": best.get('date', ''),
            "conflict": best.get('conflict', ''),
            "tier": best.get('tier', 'war'),
            "title": final_title,
            "description": final_desc,
            "source": "merged",
            **{k: best[k] for k in ("conflict_id", "owner") if k in best},
        }
        if best.get('time') and best.get('time_verified'):
            merged["time"] = best["time"]
            merged["time_verified"] = best["time_verified"]
            if best.get('timezone'):
                merged["timezone"] = best["timezone"]

        links = {}                          # the merged entry keeps the reports its parts were checked against
        for e in [best] + entries:
            for s in e.get("support") or []:
                links.setdefault(s.get("outlet"), s)
        if links:
            merged["support"] = list(links.values())[:3]
            merged["outlets"] = max([len(links)] + [int(e.get("outlets") or 0) for e in entries])

        print(f"  merged {len(indices)} entries → \"{final_title[:70]}\"")
        history[indices[0]] = merged
        for idx in indices[1:]:
            remove_indices.add(idx)

    return [e for i, e in enumerate(history) if i not in remove_indices]

def recent_events_for_prompt(history, conflict_name, days=21):
    cutoff = datetime.now(timezone.utc).date() - timedelta(days=days)
    rows = []
    for h in history:
        if h.get('conflict') != conflict_name:
            continue
        try:
            hd = date.fromisoformat(h.get('date', ''))
        except (ValueError, TypeError):
            continue
        if hd >= cutoff:
            rows.append(f"- {h['date']}: {h.get('title', '')}")
    return "\n".join(rows) if rows else "(none recorded recently)"

def parse_pub_date(v):
    """Parse a search-result publication date into an aware UTC datetime, or None.

    Tavily returns RFC-2822 ('Wed, 25 Nov 2026 18:53:38 GMT'); other sources use
    ISO-8601 ('2026-11-25T18:53:38Z') or a bare date ('2026-11-25'). All three are
    accepted. Anything else returns None (never raises)."""
    if not v or not isinstance(v, str):
        return None
    v = v.strip()
    try:
        dt = datetime.fromisoformat(v.replace('Z', '+00:00'))
    except ValueError:
        try:
            dt = email.utils.parsedate_to_datetime(v)
        except (TypeError, ValueError, IndexError):
            try:
                dt = datetime.combine(date.fromisoformat(v[:10]), datetime.min.time())
            except ValueError:
                return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def latest_source_time_from_results(results, now=None):
    """Newest published_date among the Tavily results.

    This is what the page shows as "Last update" (field `latest_source_time`) and
    what Guard 2 compares event dates against: an event cannot be newer than the
    newest article reporting it. Dates more than 1 day in the future are treated
    as bad metadata and ignored.
    Returns (datetime_utc_or_None, source_metadata_or_None)."""
    now = now or datetime.now(timezone.utc)
    latest = None
    latest_meta = None
    for r in results:
        dt = parse_pub_date(r.get('published_date') or r.get('published') or '')
        if dt is None or dt > now + timedelta(days=1):
            continue
        if latest is None or dt > latest:
            latest = dt
            latest_meta = {
                "url": r.get('url', ''),
                "title": (r.get('title') or '')[:100],
            }
    return latest, latest_meta

def extract_date_from_url(url):
    """Extract YYYY-MM-DD from news URL paths (e.g. /2026-11-16/)."""
    if not url or not isinstance(url, str):
        return None
    m = re.search(r'/(\d{4})-(\d{2})-(\d{2})/', url)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    return None

# ---------- usage tracking ----------
def load_usage():
    now = datetime.now(timezone.utc)
    cycle_key = now.strftime("%Y-%m")
    try:
        with open(USAGE_FILE) as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}
    if data.get("cycle") != cycle_key:
        data = {
            "cycle": cycle_key,
            "cycle_budget": CYCLE_BUDGET,
            "credits_used": 0,
            "advanced_days_done": 0,
            "last_advanced_date": None,
            "last_updated": now.isoformat(),
            "paid": {},
        }
    data.setdefault("advanced_days_done", 0)
    data.setdefault("last_advanced_date", None)
    return data

def save_usage(usage):
    usage["last_updated"] = datetime.now(timezone.utc).isoformat()
    with open(USAGE_FILE, "w") as f:
        json.dump(usage, f, indent=2)

def sync_usage(usage):
    """Tavily's own meter (asking it is not a search) also sees what the counter cannot: a cancelled run, a manual
    check. The higher number wins, so the monthly limit holds. An implausible answer is ignored."""
    try:
        r = requests.get("https://api.tavily.com/usage", headers={"Authorization": f"Bearer {TAVILY}"}, timeout=15)
        r.raise_for_status()
        real = r.json()["key"]["usage"]
    except Exception as e:
        print(f"Tavily meter not read ({str(e)[:80]}); using the run counter")
        return usage
    if isinstance(real, int) and usage["credits_used"] < real <= usage["cycle_budget"]:
        print(f"Tavily meter says {real} used (counter had {usage['credits_used']}); using {real}")
        usage["credits_used"] = real
    else:
        print(f"Tavily meter: {real}; counter: {usage['credits_used']}")
    return usage

def compute_advanced_this_run(usage, now, is_second_run, searches_per_run):
    if not is_second_run:
        return 0, {"reason": "first run of day → mandatory all-basic"}
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    next_month = (month_start.replace(year=now.year + 1, month=1)
                  if now.month == 12
                  else month_start.replace(month=now.month + 1))
    seconds_in_month = (next_month - month_start).total_seconds()
    progress = (now - month_start).total_seconds() / seconds_in_month
    tomorrow = (now.replace(hour=0, minute=0, second=0, microsecond=0)
                + timedelta(days=1))
    full_days_after = max(0, (next_month - tomorrow).days)
    runs_remaining = 1 + full_days_after * 2
    budget_left = usage["cycle_budget"] - SAFETY_BUFFER - usage["credits_used"]
    min_future_cost = runs_remaining * searches_per_run
    spare = max(0, budget_left - min_future_cost)
    max_possible = full_days_after + 1
    advanced_days_total = min(spare // searches_per_run, max_possible)
    advanced_done = usage.get("advanced_days_done", 0)
    last_adv_date = usage.get("last_advanced_date")
    today_str = now.date().isoformat()
    if advanced_done >= advanced_days_total:
        return 0, {"reason": f"all {advanced_days_total} advanced days already used",
                   "progress": progress, "spare": spare,
                   "advanced_days_total": advanced_days_total}
    next_threshold = (advanced_done + 1) / (advanced_days_total + 1)
    if progress >= next_threshold and last_adv_date != today_str:
        upgrades = min(searches_per_run, spare)
        usage["advanced_days_done"] = advanced_done + 1
        usage["last_advanced_date"] = today_str
        return upgrades, {
            "reason": f"ADVANCED DAY #{advanced_done + 1} of {advanced_days_total} "
                      f"(threshold {next_threshold*100:.0f}%, progress {progress*100:.0f}%)",
            "progress": progress, "spare": spare,
            "advanced_days_total": advanced_days_total,
        }
    return 0, {
        "reason": (f"basic day — next advanced at {next_threshold*100:.0f}% "
                   f"(now {progress*100:.0f}%)"),
        "progress": progress, "spare": spare,
        "advanced_days_total": advanced_days_total,
    }

def runs_remaining(now):
    """Scheduled runs left this month, this one included (two a day, before and after 12:00 UTC)."""
    days_after = calendar.monthrange(now.year, now.month)[1] - now.day
    return days_after * 2 + (1 if now.hour >= 12 else 2)

def tavily_share(usage, now, ids):
    """The conflicts that get a Tavily search this run. What is left of the month is split evenly over the runs
    that remain; when that is fewer searches than there are conflicts, they take turns (longest without one first).
    The others are still updated, from free search and the news feeds."""
    left = max(0, usage["cycle_budget"] - SAFETY_BUFFER - usage["credits_used"])
    n = min(len(ids), left // runs_remaining(now))
    done = usage.setdefault("paid", {})          # conflict id -> paid searches this month
    floor = min(done.values(), default=0)
    for i in ids:
        done.setdefault(i, floor)                # a conflict added mid-month starts level with the rest
    return sorted(ids, key=lambda i: done[i])[:n]

ONGOING = re.compile(r"\b(continu\w+|ongoing|remains?|persist\w*)\b", re.I)


def backstop_event(c, checklists, live, url_to_pub_date, history, today):
    """The models saw fighting but listed no event for it: log the incident they cite, but only when the sources back
    it (two working links, one Tier 1 or 2, one of them dated within a day of the incident). -> event or None."""
    if len(live) < 2 or not any((tier_of(s.get("url")) or 9) <= 2 for s in live):
        return None
    dated = []
    for s in live:
        u = str(s.get("url") or "")
        d = extract_date_from_url(re.sub(r"/(20\d\d)/(\d\d)/(\d\d)/", r"/\1-\2-\3/", u)) or url_to_pub_date.get(u.split("?")[0].rstrip("/"))
        if d:
            dated.append(d)
    for x in checklists:
        ev = x.get("evidence") or {}
        what = str(ev.get("what") or "").strip()
        try:
            d = date.fromisoformat(str(ev.get("date")))
        except ValueError:
            continue
        if x.get("state") not in ("elevated", "high", "critical") or not 0 <= (today - d).days <= 14:
            continue
        if ONGOING.search(what):          # "airstrikes continue" describes a situation, not an incident on a day
            continue
        if event_kind.kind(what) != "fighting" or not any(abs((p - d).days) <= 1 for p in dated):
            continue
        near = [h for h in history if h.get("conflict") == c["name"] and h.get("source") != "warwatch"
                and abs((date.fromisoformat(str(h["date"])[:10]) - d).days) <= 2
                and event_kind.kind(h.get("title"), h.get("description")) == "fighting"]
        if near:
            return None
        return {"id": hashlib.sha1(f"{c['id']}|{d}|{what[:140]}".encode()).hexdigest()[:12], "date": d.isoformat(),
                "conflict": c["name"], "conflict_id": c["id"], "tier": c["tier"], "title": what[:140],
                "description": what, "source": "auto"}
    return None

# ---------- tolerant JSON parse ----------
def parse_json(text):
    if isinstance(text, dict):
        return text
    if not isinstance(text, str):
        raise ValueError(f"expected str or dict, got {type(text)}")
    s = text.strip()
    if s.startswith("```"):
        s = s.split("```", 2)
        s = s[1] if len(s) > 1 else s[0]
        if s.startswith("json"):
            s = s[4:]
        s = s.strip()
    try:
        return json.loads(s)
    except json.JSONDecodeError:
        depth, end = 0, None
        for i, ch in enumerate(s):
            if ch == "{": depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0: end = i + 1
        if end:
            return json.loads(s[:end])
        raise

# ---------- time helpers ----------
def parse_time_string(s):
    if not s or not isinstance(s, str):
        return None
    s = s.strip().upper()
    if s.count(':') == 2:
        s = s.rsplit(':', 1)[0]
    m = re.match(r'^(\d{1,2}):(\d{2})\s*(AM|PM)?$', s)
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2))
    ampm = m.group(3)
    if ampm:
        if ampm == 'PM' and h < 12: h += 12
        if ampm == 'AM' and h == 12: h = 0
    if h > 23 or mi > 59:
        return None
    return (h, mi)

def normalize_event_time(ev):
    if not isinstance(ev, dict):
        return ev
    raw_time = ev.get("time")
    try:
        count = int(ev.get("time_source_count") or 0)
    except (ValueError, TypeError):
        count = 0
    # A variance of 0 is valid (sources agree exactly), so only fall back to
    # 999 when the value is missing -- `or 999` would turn 0 into 999.
    raw_variance = ev.get("time_variance_minutes")
    try:
        variance = int(raw_variance) if raw_variance is not None else 999
    except (ValueError, TypeError):
        variance = 999
    parsed = parse_time_string(raw_time)
    if not parsed:
        ev["time"] = None
        ev["time_verified"] = None
        ev.pop("time_source_count", None)
        ev.pop("time_variance_minutes", None)
        return ev
    h, mi = parsed
    time_str = f"{h:02d}:{mi:02d}"
    if count >= 2 and variance <= 25:
        ev["time"] = time_str
        ev["time_verified"] = "verified"
    elif count >= 2 and variance <= 60:
        ev["time"] = time_str
        ev["time_verified"] = "approximate"
    else:
        ev["time"] = None
        ev["time_verified"] = None
    ev.pop("time_source_count", None)
    ev.pop("time_variance_minutes", None)
    return ev

# ---------- models ----------
# Free fallback: Google Gemini, a model family independent of both Cloudflare's
# Llama (researcher A) and Groq's models (researcher B). It is used only after
# Groq retries are exhausted. It must NOT be the same model as researcher A: if
# it were, one model answering twice would look like two models agreeing in the
# ceasefire indicator. Its output passes through the same downstream
# validation as the primary model.
FALLBACK_PROVIDER = "gemini"
# Gemini models are tried in this order; each has its own free-tier quota, and one that is
# retired, not available to this key, or out of quota is skipped for the rest of the run.
# gemini-2.5-flash is last because Google now serves it only to accounts that used it before.
# Override without a code change: set the GEMINI_MODELS repository variable/env (comma-separated).
GEMINI_MODELS = [m.strip() for m in (os.environ.get("GEMINI_MODELS") or
    "gemini-3.8-flash,gemini-3.6-flash,gemini-3.5-flash-lite,gemini-2.5-flash").split(",")
    if m.strip()]
FALLBACK_MODEL = GEMINI_MODELS[0]
GEMINI_MIN_OUTPUT_TOKENS = 4096   # Gemini counts hidden "thinking" tokens inside maxOutputTokens

GROQ_MAX_ATTEMPTS = 5          # 1 initial request + 4 retries
GROQ_INITIAL_BACKOFF = 2.0     # seconds
GROQ_MAX_BACKOFF = 60.0        # seconds
GROQ_GIVE_UP_AFTER = 120.0     # Retry-After beyond this means the free daily quota is spent: waiting cannot help
_GROQ_DEAD = {}                # model -> reason; skipped for the rest of the run
GROQ_CALL_TIMEOUT = 120        # seconds
GROQ_TOTAL_DEADLINE = 420      # seconds across all attempts

GEMINI_MAX_ATTEMPTS = 3        # 1 initial request + 2 retries (429 / 5xx only)
GEMINI_MAX_WAIT = 20.0         # seconds; cap on any single Gemini retry wait


def _backoff_seconds(attempt, retry_after=None):
    """Exponential backoff with jitter. Honours the Retry-After header when
    present."""
    if retry_after is not None:
        try:
            base = max(0.0, float(retry_after))
        except (TypeError, ValueError):
            base = GROQ_INITIAL_BACKOFF * (2 ** attempt)
    else:
        base = GROQ_INITIAL_BACKOFF * (2 ** attempt)
    jitter = random.uniform(0.85, 1.15)
    return min(GROQ_MAX_BACKOFF, base * jitter)


class PromptTooLarge(RuntimeError):
    """Groq answered HTTP 413 "request too large" (its tokens-per-minute limit counts the prompt PLUS max_tokens).
    `limit` and `requested` are read from Groq's own message when it gives them."""
    def __init__(self, message, limit=None, requested=None):
        super().__init__(message)
        self.limit, self.requested = limit, requested

    @property
    def over(self):
        """How many tokens too large the request was (None when Groq did not say)."""
        if self.limit and self.requested and self.requested > self.limit:
            return self.requested - self.limit
        return None


def groq(model, prompt, max_tokens=900, json_mode=True,
         retries=GROQ_MAX_ATTEMPTS - 1, total_timeout=GROQ_TOTAL_DEADLINE):
    """Call Groq with resilient handling for transient 429/5xx/network errors.

    Permanent client errors (for example 401, 403, 404, and 422) are not
    retried. Rate-limit responses honour the API's Retry-After header when
    present; otherwise they use exponential backoff with jitter.
    """
    if model in _GROQ_DEAD:
        raise RuntimeError(f"Groq {model} skipped: {_GROQ_DEAD[model]}")
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1,
        "max_tokens": max_tokens,
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}

    headers = {
        "Authorization": f"Bearer {GROQ}",
        "Content-Type": "application/json",
    }
    deadline = time.monotonic() + total_timeout
    last_error = None

    for attempt in range(retries + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break

        try:
            r = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers=headers,
                json=payload,
                timeout=(10, min(GROQ_CALL_TIMEOUT, max(1, int(remaining)))),
            )
        except (requests.Timeout, requests.ConnectionError) as e:
            last_error = e
            if attempt < retries:
                wait = _backoff_seconds(attempt)
                print(f"  {model} network error, waiting {wait:.1f}s "
                      f"(attempt {attempt + 1}/{retries + 1}): {e}")
                time.sleep(wait)
                continue
            raise RuntimeError(f"Groq {model} network error after "
                               f"{retries + 1} attempts: {e}") from e

        if r.status_code == 429:
            retry_after = r.headers.get("retry-after") or r.headers.get("Retry-After")
            try:
                long_wait = float(retry_after) > GROQ_GIVE_UP_AFTER
            except (TypeError, ValueError):
                long_wait = False
            if long_wait:
                _GROQ_DEAD[model] = f"quota spent (asks to wait {retry_after}s)"
                raise RuntimeError(f"Groq {model} rate-limited: {_GROQ_DEAD[model]}")
            if attempt < retries:
                wait = _backoff_seconds(attempt, retry_after)
                print(f"  {model} 429, waiting {wait:.1f}s "
                      f"(attempt {attempt + 1}/{retries + 1})")
                time.sleep(wait)
                continue
            raise RuntimeError(
                f"Groq {model} rate-limited after {retries + 1} attempts "
                f"(last Retry-After: {retry_after})"
            )

        if 500 <= r.status_code < 600:
            last_error = RuntimeError(
                f"Groq {model} HTTP {r.status_code}: {r.text[:200]}"
            )
            if attempt < retries:
                wait = _backoff_seconds(attempt)
                print(f"  {model} HTTP {r.status_code}, waiting {wait:.1f}s "
                      f"(attempt {attempt + 1}/{retries + 1})")
                time.sleep(wait)
                continue
            raise last_error

        if r.status_code == 413:
            m = re.search(r"Limit\s+(\d+),\s*Requested\s+(\d+)", r.text or "")
            raise PromptTooLarge(f"Groq {model} HTTP 413: {r.text[:200]}",
                                 *((int(m.group(1)), int(m.group(2))) if m else ()))

        if not r.ok:
            # Do not retry permanent request/model errors.
            raise RuntimeError(f"Groq {model} HTTP {r.status_code}: {r.text[:200]}")

        try:
            content = r.json()["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError, ValueError) as e:
            last_error = e
            if attempt < retries:
                wait = _backoff_seconds(attempt)
                print(f"  {model} malformed response, waiting {wait:.1f}s "
                      f"(attempt {attempt + 1}/{retries + 1})")
                time.sleep(wait)
                continue
            raise RuntimeError(f"Groq {model} returned an unreadable response") from e

        return parse_json(content)

    raise RuntimeError(
        f"Groq {model} failed after {retries + 1} attempts: {last_error}"
    )


CF_MODEL = "@cf/meta/llama-3.3-70b-instruct-fp8-fast"
CF_DAILY_NEURONS = 10000                  # Workers AI free allocation per day
CF_NEURONS_PER_M = (26668, 204805)        # neurons per 1M input / output tokens for CF_MODEL (Cloudflare pricing page)
CF_STATE = {"dead": "", "calls": 0, "tokens_in": 0, "tokens_out": 0}


def _cf_quota_error(text):
    t = (text or "").lower()
    return "daily free allocation" in t or '"code":4006' in t.replace(" ", "")


def cloudflare_neurons_used():
    return (CF_STATE["tokens_in"] * CF_NEURONS_PER_M[0] + CF_STATE["tokens_out"] * CF_NEURONS_PER_M[1]) / 1e6


def cloudflare(model, prompt, max_tokens=1200):
    """Cloudflare Workers AI (researcher A). Once Cloudflare says the daily free allocation is
    used up, it is not called again in this run (the caller falls back to another model family)."""
    if CF_STATE["dead"]:
        raise RuntimeError(f"Cloudflare skipped: {CF_STATE['dead']}")
    last = None
    for attempt in range(3):
        try:
            r = requests.post(
                f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCT}/ai/run/{model}",
                headers={"Authorization": f"Bearer {CF_TOKEN}", "Content-Type": "application/json"},
                json={"messages": [{"role": "user", "content": prompt}], "max_tokens": max_tokens},
                timeout=120,
            )
        except (requests.Timeout, requests.ConnectionError) as e:
            last = RuntimeError(f"Cloudflare network error: {e}")
        else:
            if not r.ok and _cf_quota_error(r.text):
                CF_STATE["dead"] = (f"daily free allocation ({CF_DAILY_NEURONS:,} neurons) used up; "
                                    f"not used again this run, resets 00:00 UTC")
                raise RuntimeError(f"Cloudflare HTTP {r.status_code}: {r.text[:200]}")
            if r.status_code == 429 or 500 <= r.status_code < 600:
                last = RuntimeError(f"Cloudflare HTTP {r.status_code}: {r.text[:200]}")
            elif not r.ok:
                raise RuntimeError(f"Cloudflare HTTP {r.status_code}: {r.text[:200]}")
            else:
                body = r.json()
                if not body.get("success"):
                    raise RuntimeError(f"CF error: {body.get('errors')}")
                try:
                    u = (body.get("result") or {}).get("usage") or {}
                    CF_STATE["calls"] += 1
                    CF_STATE["tokens_in"] += int(u.get("prompt_tokens") or 0)
                    CF_STATE["tokens_out"] += int(u.get("completion_tokens") or 0)
                except (TypeError, ValueError):
                    pass
                result = body["result"]["response"]
                if isinstance(result, (dict, list)):
                    return result
                return parse_json(result)
        if attempt < 2:
            wait = _backoff_seconds(attempt)
            print(f"  cloudflare transient error, waiting {wait:.1f}s (attempt {attempt + 1}/3): {last}")
            time.sleep(wait)
    raise last


def gemini(model, prompt, max_tokens=900, json_mode=True):
    """Google Gemini free tier. Used only as the independent fallback when
    Groq fails -- it must be a DIFFERENT model from both Cloudflare
    (researcher A) and Groq (researcher B) so the ceasefire indicator's
    two-model agreement check stays honest.

    Free tier: no billing account, no credit card. Limits are shown in
    AI Studio -> Rate limits per project (not published per-model)."""
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY not set")
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": max_tokens,
        },
    }
    # JSON MIME type is set only when the caller wants a JSON *object*
    # (json_mode=True). For array-returning prompts (merge step) we let
    # the model reply with plain text; parse_json() strips any code fence.
    if json_mode:
        payload["generationConfig"]["responseMimeType"] = "application/json"

    r = None
    for attempt in range(GEMINI_MAX_ATTEMPTS):
        r = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": GEMINI_API_KEY,
            },
            json=payload,
            timeout=120,
        )
        transient = (r.status_code == 429 or 500 <= r.status_code < 600)
        if transient and attempt < GEMINI_MAX_ATTEMPTS - 1:
            wait = min(GEMINI_MAX_WAIT,
                       _backoff_seconds(attempt,
                                        r.headers.get("Retry-After")
                                        or r.headers.get("retry-after")))
            print(f"  gemini {model} HTTP {r.status_code}, waiting {wait:.1f}s "
                  f"(attempt {attempt + 1}/{GEMINI_MAX_ATTEMPTS})")
            time.sleep(wait)
            continue
        break
    if not r.ok:
        raise RuntimeError(f"Gemini HTTP {r.status_code}: {r.text[:200]}")

    data = r.json()
    cand = (data.get("candidates") or [{}])[0]
    parts = (cand.get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts)
    if not text:
        # Some Gemini responses carry only a finishReason / safety block.
        raise RuntimeError(
            f"Gemini returned empty response: {json.dumps(cand)[:200]}"
        )
    return parse_json(text)


_GEMINI_DEAD = {}   # model -> reason; models unusable for the rest of this run


def gemini_chain(prompt, max_tokens=900, json_mode=True):
    """Try each model in GEMINI_MODELS until one answers. A model that is retired / not available to
    this key (403/404) or still rate-limited after its retries (429) is skipped for the rest of the run."""
    if not GEMINI_API_KEY:
        raise RuntimeError("GEMINI_API_KEY not set")
    errors = []
    for m in GEMINI_MODELS:
        if m in _GEMINI_DEAD:
            continue
        try:
            out = gemini(m, prompt, max_tokens=max(GEMINI_MIN_OUTPUT_TOKENS, max_tokens), json_mode=json_mode)
            print(f"  gemini answered with {m}")
            return out
        except Exception as e:
            msg = str(e)
            errors.append(f"{m}: {msg[:120]}")
            if re.search(r"HTTP (403|404|429)\b", msg):
                _GEMINI_DEAD[m] = msg[:120]
    raise RuntimeError("all Gemini models failed (" + "; ".join(errors) + ")" if errors
                       else "all Gemini models were unavailable earlier in this run")


# ---------- shorter prompt when Groq says "request too large" ----------
# Groq's free tier limits ONE request to about 8,000 tokens (prompt + the answer space we ask for). A normal request is
# sent exactly as before. Only when Groq answers 413 do we rebuild the prompt a little shorter and send it again,
# trying these steps in order and stopping at the first one that is small enough:
#   (characters kept of each article's text, most articles kept). Titles and links are never cut, and every
#   Tier 1 and Tier 2 article is always kept; only the lowest-ranked Tier 3 articles can be left out.
TRIM_LEVELS = [(250, None), (180, None), (180, 12), (150, 9)]
CHARS_PER_TOKEN = 4.0          # typical for English text; if it is off, Groq's next answer says so and we go one step deeper
TRIM_STATS = {"calls": 0}


def trim_results(results, keep):
    """Keep at most `keep` articles: all Tier 1/2 first, then the best-ranked others, in the original order."""
    if not keep or len(results) <= keep:
        return list(results)
    strong = {i for i, r in enumerate(results) if tier_of((r or {}).get("url")) in (1, 2)}
    room = max(keep, len(strong)) - len(strong)
    chosen = set(strong)
    for i in range(len(results)):
        if room <= 0:
            break
        if i not in chosen:
            chosen.add(i)
            room -= 1
    return [r for i, r in enumerate(results) if i in chosen]


def make_shrinker(build, results):
    """build(results, snippet_chars) -> prompt. Returns shrink(prompt, over_tokens, level) -> (shorter_prompt, next_level)
    or None when nothing shorter is left to try."""
    def shrink(prompt, over, level):
        while level < len(TRIM_LEVELS):
            snippet, keep = TRIM_LEVELS[level]
            level += 1
            cand = build(trim_results(results, keep), snippet)
            saved = (len(prompt) - len(cand)) / CHARS_PER_TOKEN
            enough = over is None or saved >= over * 1.1
            if (enough or level == len(TRIM_LEVELS)) and len(cand) < len(prompt):
                return cand, level
        return None
    return shrink


def groq_fit(model, prompt, shrink=None, **kw):
    """groq(), but when Groq says the request is too large and a `shrink` function is given, send a shorter prompt."""
    level = 0
    while True:
        try:
            return groq(model, prompt, **kw)
        except PromptTooLarge as e:
            got = shrink(prompt, e.over, level) if shrink else None
            if not got:
                raise
            shorter, level = got
            TRIM_STATS["calls"] += 1
            print(f"  [trim] {model}: request too large"
                  + (f" by {e.over} tokens" if e.over else "")
                  + f"; retrying with shorter article text ({len(prompt):,} -> {len(shorter):,} characters)")
            prompt = shorter


def groq_with_fallback_src(model, prompt, max_tokens=900, json_mode=True, shrink=None):
    """Like groq_with_fallback() but returns (result, source) with source 'groq' or 'gemini', so the
    published provenance label names the model that actually answered."""
    try:
        return groq_fit(model, prompt, shrink=shrink, max_tokens=max_tokens, json_mode=json_mode), "groq"
    except Exception as e:
        print(f"  groq {model} failed: {e}; trying Gemini fallback")
        try:
            return gemini_chain(prompt, max_tokens=max_tokens, json_mode=json_mode), "gemini"
        except Exception as fallback_error:
            raise RuntimeError(
                f"Primary model {model} failed ({e}); Gemini fallback "
                f"also failed ({fallback_error})"
            ) from fallback_error


def groq_with_fallback(model, prompt, max_tokens=900, json_mode=True):
    """Call the requested Groq model, then use the configured free fallback.

    The fallback is for availability only: the returned result is still
    subjected to the same source, date, duplicate, confidence, and ceasefire
    validation as a primary-model result.
    """
    return groq_with_fallback_src(model, prompt, max_tokens=max_tokens, json_mode=json_mode)[0]


# ---------- researchers A and B ----------
RUN_SOFT_DEADLINE_S = 30 * 60   # stop starting new conflicts after this; data is saved after the loop
QWEN_MODEL = "qwen/qwen3.8-27b"
GPTOSS_MODEL = "openai/gpt-oss-120b"
# Independent model lineages. A and B must come from DIFFERENT families for the same conflict, otherwise
# "both models agree" would just be one model agreeing with itself.
FAMILY = {"cloudflare": "llama", "groq": "qwen", "gemini": "gemini", "gpt-oss": "gpt-oss"}


def run_researcher(role, prompt, taken, shrink=None):
    """Run researcher A or B; returns (result_dict, source). Raises if every option failed.

    A: Cloudflare Llama  -> Gemini        -> Groq gpt-oss
    B: Groq Qwen         -> Gemini        -> Groq gpt-oss
    Families already used for this conflict (`taken`) are skipped, so A and B can never be the same model;
    the chosen family is added to `taken`."""
    gptoss = lambda: groq_fit(GPTOSS_MODEL, prompt, shrink=shrink, max_tokens=2500, json_mode=False, retries=1, total_timeout=90)
    if role == "A":
        steps = [("cloudflare", lambda: cloudflare(CF_MODEL, prompt)),
                 ("gemini", lambda: gemini_chain(prompt, max_tokens=1200)),
                 ("gpt-oss", gptoss)]
    else:
        steps = [("groq", lambda: groq_fit(QWEN_MODEL, prompt, shrink=shrink, max_tokens=900)),
                 ("gemini", lambda: gemini_chain(prompt, max_tokens=900)),
                 ("gpt-oss", gptoss)]
    errors = []
    for src, fn in steps:
        if FAMILY[src] in taken:
            continue
        if src == "cloudflare" and CF_STATE["dead"]:
            errors.append("cloudflare: skipped (daily allocation used up)")
            continue
        try:
            res = fn()
        except Exception as e:
            errors.append(f"{src}: {str(e)[:160]}")
            print(f"  researcher {role}: {src} failed: {str(e)[:200]}")
            continue
        if not isinstance(res, dict):
            errors.append(f"{src}: returned {type(res).__name__}, expected an object")
            print(f"  researcher {role}: {src} returned a non-object; ignored")
            continue
        taken.add(FAMILY[src])
        return res, src
    raise RuntimeError("; ".join(errors) or "no model available")

# ---------- prompts ----------
SCHEMA = """{
  "current": "2-4 sentences on the present situation",
  "sources": [{"label": "Outlet: headline", "url": "https://..."}],
  "events": [
    {"date": "YYYY-MM-DD", "date_quote": "verbatim snippet from an article showing this date",
 "time": "HH:MM or null", "timezone": "UTC or zone or local",
 "time_source_count": 0, "time_variance_minutes": 0,
 "title": "...", "description": "..."}
  ],
  "perspective": {
    "dominant_frame": "2-3 sentences or null",
    "divergence": "low" | "moderate" | "high" | null
  },
  "escalation": {
    "state": "frozen" | "simmering" | "elevated" | "high" | "critical",
    "position": "low" | "mid" | "high",
    "evidence": {"date": "YYYY-MM-DD", "what": "the specific event behind the state"},
    "note": "one short sentence naming the place and the event"
  },
  "ceasefire": {
    "status": "in_force" | "not_in_force" | "unclear" | "not_applicable",
    "evidence_ids": ["E1"]
  },
  "confidence": "high" | "medium" | "low"
}"""

TIME_RULES = """
DATE-QUOTE RULES (strict — apply to every event):
- "date_quote" MUST be the exact phrase from the article that states WHEN
  the event happened. Examples: "on Wednesday", "Thursday morning",
  "overnight", "on 17 November", "two weeks after the 2 November strike".
- The date you write in "date" MUST be resolvable from that quote plus the
  article's publication date. Do NOT use the article's publication date as
  the event date unless the article explicitly says the event occurred on
  the day of publication.
- If no phrase in the article states when the event happened, OMIT the
  event entirely. An omitted event is better than a misdated one.
- DO NOT guess. If two sources give different event dates, use the date
  that appears in at least two sources; note this in "description".

TIME-VERIFICATION RULES (strict):
- Extract the exact date and time the EVENT actually happened, NOT the date the article was published or updated.
- OVERNIGHT & PREVIOUS-EVENING RULE: Morning or next-day articles frequently report attacks or strikes that happened "overnight," "late last night," "previous night," or "yesterday evening." When a source dated on day D reports an overnight or prior-evening strike, set the event date to D - 1 (not D) unless the text explicitly places the strike after midnight on day D.
- RETROSPECTIVE / WRAP-UP RULE: If a recent article (e.g., published on Nov 16) discusses an event that occurred earlier (e.g., "two weeks after the Nov 2 strike" or referencing a past date), you MUST extract the original date the event happened (e.g., 2026-11-02). Never assign a recent report or summary date to an event that happened days or weeks prior.
- Cluster hour:minute values; 2+ sources within 25 min = valid cluster.
- "time" = MEDIAN HH:MM of largest cluster. None → null.
- "time_source_count" = size of cluster.
- "time_variance_minutes" = (max-min). Single source = 0. No cluster = 999.
- "timezone" = reported zone or "local".
- Never fabricate times.
"""

SOURCE_TIERS_PROMPT = (
    "SOURCE TIERS (editorial framework — apply the weighting rules below):\n"
    "Tier 1 (authoritative baseline — prefer for factual claims):\n"
    "  " + ", ".join(TIER_1_DOMAINS) + "\n"
    "Tier 2 (institutional / analysis — use for figures, context, legal framing):\n"
    "  " + ", ".join(TIER_2_DOMAINS) + "\n"
    "Tier 3 (regional specialists — use for perspective and on-the-ground detail):\n"
    "  " + ", ".join(TIER_3_DOMAINS) + "\n"
)

SOURCE_WEIGHTING_RULES = """
SOURCE-WEIGHTING RULES (strict — apply when the results disagree):
- Factual claims about what happened (actions, actors, dates, casualties)
  should be anchored in a Tier 1 source whenever one is available.
- For casualty and displacement figures, prefer Tier 1 or Tier 2 sources.
- Tier 3 sources are valuable for regional perspective and on-the-ground
  detail. When a Tier 3 source makes a factual claim that no Tier 1 source
  confirms, do not state it as fact — attribute it ("according to X") and
  lower your overall confidence by one level.
- If only Tier 3 sources support the entire "current" paragraph, set
  confidence to "low".
- Never average or blend conflicting figures from different tiers — cite
  the range and attribute each end to its source.
"""

PERSPECTIVE_RULES = """
PERSPECTIVE (2-3 sentences — describe framing, do NOT editorialise):
- "dominant_frame": 2-3 sentences describing how the sources in the results
  above are framing this conflict RIGHT NOW. Mention Tier 1 (Western wire /
  broadcaster) framing and Tier 3 (regional specialist) framing if both are
  present. If they agree, say so. If they diverge on what to emphasise or on
  who is responsible, describe both.
- "divergence": one of "low", "moderate", "high" — how much Tier 1 and Tier 3
  sources disagree on framing. Use "low" if all sources tell the same story,
  "moderate" if they emphasise different facts, "high" if they contradict
  each other on material points.
- Base this ONLY on the search results above. Do NOT add your own view of
  the conflict. Do NOT pick a side. Describe what is being said, not what
  is true.
- If the search results are too thin to compare framings, set "dominant_frame"
  to null and "divergence" to null.
"""

ESCALATION_RULES = """
ESCALATION CHECKLIST (do NOT give a number — the system turns your answer into a score
and checks it against the site's own event log):
Judge how violent this conflict is TODAY, on one ABSOLUTE scale shared by every conflict.
A ceasefire that is holding is "frozen" or "simmering" however bloody the past was; do not
carry over an earlier peak. Pick exactly one "state":

  frozen     ceasefire holding or conflict dormant, talks active, no new violence
  simmering  sporadic incidents, negotiations stalled but ongoing, border or sea incidents
  elevated   recurring violence or a tense standoff: failed talks, blockades, large drills, rising threats
  high       sustained offensives or daily strikes, mass displacement, diplomacy collapsed
  critical   full-scale war, mass-casualty events, front lines moving

"position" says where inside that state it sits: "low", "mid" or "high".
"evidence" MUST name one dated event from the search results above (date + what happened)
that justifies the state. If the results show no violence in the last 10 days, do not choose
"high" or "critical"; choose "elevated" only if you can cite the specific standoff or breakdown.
"note": ONE sentence under 120 characters naming the place and the event. Generic notes such as
"Violence continues" or "Tensions remain high" are discarded.
"""

EVENT_NEUTRALITY_RULES = """
EVENT NEUTRALITY & SAME-INCIDENT RULES:
- SAME-INCIDENT RULE: Never split opposing claims or different reporting
  angles of the SAME underlying incident into two separate events. Combine
  both sides into ONE single event entry.
- BOTH-SIDES ATTRIBUTION: In event descriptions involving contested military
  strikes, targets, casualties, interceptions, or responsibility claims,
  explicitly attribute claims ("X claimed", "Y reported", "according to Z")
  and include available counter-claims or denials from the search results
  rather than presenting contested assertions as unattributed fact.
- CONFLICT ONLY: "current" and "events" are about the armed conflict itself.
  Leave out disasters, weather, disease, accidents, sport and market news.
  Judge "escalation" only on fighting and military action: statements, votes, vetoes, sanctions or talks do not count.
- In "current", never write a weekday, "today" or "yesterday". Give a date such as "28 December" only if a
  result or a recorded event states it; otherwise leave the time out.
"""

def legal_line(conflict):
    """Keeps an ended war and the crisis that followed it apart in what the researchers write."""
    ended = escalation.ended_in_law(conflict)
    return (f"\nThe armed conflict here is legally listed as ENDED ({ended}). Describe later political and security "
            "developments as their own situation, never as that war continuing." if ended else "")


def research_prompt(conflict, results, recent_events, previous_escalation, cf_block="", snippet=350):
    ctx = "\n".join(
        f"- {x['title']} — {x.get('content','')[:snippet]} ({x['url']})"
        for x in results
    )
    return f"""Today is {date.today().isoformat()}.
Conflict: {conflict['name']} (tier: {conflict['tier']}). Parties: {conflict.get('who', '')}.{legal_line(conflict)}
Exclude events about other disputes in the same place. Omit uncertain associations.

Verified search results from the last 10 days:
{ctx}

Events ALREADY recorded for this conflict (do NOT re-report these;
if new information refines an existing event, do NOT create a new event):
{recent_events}

Return ONLY valid JSON, exactly this shape:
{SCHEMA}

{TIME_RULES}

{SOURCE_TIERS_PROMPT}

{SOURCE_WEIGHTING_RULES}

{EVENT_NEUTRALITY_RULES}

{PERSPECTIVE_RULES}

{ESCALATION_RULES}

{cf_block}

Other rules:
- Every claim in "current" must be supported by a result above.
- "sources": AT LEAST 3, up to 5. Only URLs from the list above.
- "events": 0-3 items, last 7 days only, appearing in 2+ results,
  not already recorded above. Each title must be a short unique label.
- Every string under 400 characters."""

def review_prompt(conflict, results, a, b, flags, recent_events, previous_escalation, snippet=350):
    ctx = "\n".join(
        f"- {x['title']} — {x.get('content','')[:snippet]} ({x['url']})"
        for x in results
    )
    return f"""Today is {date.today().isoformat()}.
REVIEWER for "{conflict['name']}". Two models disagreed.

Search results:
{ctx}

Model A:
{json.dumps(a, ensure_ascii=False)}

Model B:
{json.dumps(b, ensure_ascii=False)}

Flags: {', '.join(flags)}

Already recorded (do NOT re-report):
{recent_events}

{SOURCE_TIERS_PROMPT}

{SOURCE_WEIGHTING_RULES}

{EVENT_NEUTRALITY_RULES}

{PERSPECTIVE_RULES}

{ESCALATION_RULES}

Output ONLY JSON in this shape:
{SCHEMA}

{TIME_RULES}

If results don't resolve the dispute, confidence = "low"."""

# ---------- perspective: how far sources differ, shown only when it can be backed ----------
def build_perspective(final, a, b, results, today):
    """The models describe the framing; code decides whether a difference level may be shown: the sources must come
    from at least two tiers AND both model answers must give the same level. Nothing is assumed when it is missing."""
    p = final.get("perspective") if isinstance(final, dict) else None
    if not (isinstance(p, dict) and p.get("dominant_frame")):
        return None
    compared, seen = [], set()
    for r in results or []:
        url, title = str(r.get("url") or ""), str(r.get("title") or "")
        tier = tier_of(url)
        outlet = (urlparse(url).hostname or "").lower().replace("www.", "", 1)
        if outlet == "news.google.com" and " - " in title:
            outlet = title.rsplit(" - ", 1)[-1]
        if tier and outlet and outlet not in seen:
            seen.add(outlet)
            compared.append({"outlet": outlet, "tier": tier, "url": url, "title": title[:120]})
    votes = []
    for m in (a, b):
        q = m.get("perspective") if isinstance(m, dict) else None
        v = str(q.get("divergence") or "").strip().lower() if isinstance(q, dict) else ""
        if v in ("low", "moderate", "high"):
            votes.append(v)
    level, why = None, None
    if len(compared) < 2 or len({s["tier"] for s in compared}) < 2:
        why = "sources"
    elif len(votes) < 2:
        why = "one_check"
    elif votes[0] != votes[1]:
        why = "disagree"
    else:
        level = votes[0]
    shown = compared[:4] + [s for s in compared[4:] if s["tier"] not in {x["tier"] for x in compared[:4]}]
    return {"dominant_frame": str(p["dominant_frame"])[:600], "divergence": level, "unmeasured": why,
            "compared": shown[:6], "checked": today.isoformat()}

# ---------- structural comparison ----------
def compare(a, b, separate=False):
    flags = []
    ca, cb = a.get("confidence"), b.get("confidence")
    if ca == "high" and cb == "low" or ca == "low" and cb == "high":
        flags.append("confidence mismatch (large)")
    ea = [e for e in a.get("events", []) if isinstance(e, dict) and e.get("date")]
    eb = [e for e in b.get("events", []) if isinstance(e, dict) and e.get("date")]
    if ea and eb:
        da = {e["date"] for e in ea}
        db = {e["date"] for e in eb}
        if da != db and not (da & db) and not separate:   # different reports naturally give different events
            flags.append("event-date mismatch")
    if separate:                          # two readings that contradict each other are what separate evidence is for
        part = lambda x, k: x.get(k) if isinstance(x.get(k), dict) else {}
        if {part(a, "ceasefire").get("status"), part(b, "ceasefire").get("status")} == {"in_force", "not_in_force"}:
            flags.append("ceasefire mismatch")
        bands = [str(part(x, "escalation").get("state") or "").lower() for x in (a, b)]
        if all(s in escalation.STATES for s in bands) and abs(escalation.STATES.index(bands[0]) - escalation.STATES.index(bands[1])) >= 2:
            flags.append("escalation mismatch")
    return flags

# ---------- validation ----------
def url_alive(url):
    try:
        h = requests.get(url, allow_redirects=True, timeout=6, stream=True,
                         headers={
                           "User-Agent": "Mozilla/5.0 (compatible; ConflictMap/1.0)",
                           "Accept": "text/html,application/xhtml+xml,*/*",
                           "Range": "bytes=0-1024",
                         })
        h.close()
        return h.status_code < 400 or h.status_code == 403
    except Exception:
        return False

def url_valid(url, tavily_urls):
    base = url.split('?')[0].rstrip('/')
    for tu in tavily_urls:
        if tu.split('?')[0].rstrip('/') == base:
            return True
    return url_alive(url)

def save_if_changed(path, data):
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    try:
        with open(path) as f:
            if f.read() == text:
                return False
    except FileNotFoundError:
        pass
    with open(path, "w") as f:
        f.write(text)
    return True

# ---------- main ----------
def main():
    with open("data/conflicts.json") as f:
        conflicts = json.load(f)
    for c in conflicts:                         # an older add-candidate step saved coordinates as text
        for k in ("lat", "lon"):
            if isinstance(c.get(k), str):
                try:
                    c[k] = float(c[k])
                except ValueError:
                    pass
    with open("data/history.json") as f:
        history = json.load(f)

    incidents = find_incident_groups(history)
    taken_ids = {i for g in incidents for i in g}          # an entry is only ever in one group
    merge_groups = incidents + [rest for g in find_same_day_groups(history)
                                if len(rest := [i for i in g if i not in taken_ids]) >= 2]
    if merge_groups:
        print(f"Found {len(merge_groups)} same-day group(s) to review for merging")
        reviewed = load_reviewed()
        merges = merge_groups_with_llm(merge_groups, history, reviewed)
        try:
            save_reviewed(reviewed)
        except Exception as e:
            print(f"  merge memory not saved: {e}")
        if merges:
            before = len(history)
            history = apply_merges(history, merges)
            print(f"Merged {before - len(history)} duplicate entr{'y' if before-len(history)==1 else 'ies'}")
        else:
            print("No merges applied from same-day groups "
                  "(check for 'merge LLM failed' lines above)")
    else:
        print("No same-day duplicate groups to merge")

    history, pruned = prune_history_duplicates(history)
    if pruned:
        print(f"Pruned {pruned} cross-day duplicate(s)")

    seen = {h["id"] for h in history}
    # Reference-only conflicts (live:false, added by the one-time War WATCH import) are never searched: they have
    # no news pipeline, and every one of them would cost Tavily credits and Cloudflare neurons for nothing.
    work = [c for c in conflicts if c.get("live", True) is not False]
    if len(work) != len(conflicts):
        print(f"{len(conflicts) - len(work)} reference-only conflict(s) (live:false) are not researched")
    work.sort(key=lambda c: str(c.get("updated") or ""))   # longest-waiting first: a cut-short run never starves the same ones
    searches_per_run = len(work)          # every conflict on the map shares the same monthly credits

    usage = sync_usage(load_usage())
    now = datetime.now(timezone.utc)
    is_second_run = (now.hour >= 12)
    advanced_count, info = compute_advanced_this_run(usage, now, is_second_run, searches_per_run)
    paid = tavily_share(usage, now, [c["id"] for c in work])
    paid_in_order = [c["id"] for c in work if c["id"] in paid]
    advanced_ids = set(paid_in_order[:advanced_count])
    advanced_count = len(advanced_ids)

    print(f"Tavily cycle {usage['cycle']}: {usage['credits_used']}/{usage['cycle_budget']} used")
    print(f"Run type: {'SECOND' if is_second_run else 'FIRST'}")
    print(f"Source tiers: {len(TIER_1_DOMAINS)} Tier 1 / {len(TIER_2_DOMAINS)} Tier 2 / {len(TIER_3_DOMAINS)} Tier 3")
    print(f"Plan: {advanced_count} advanced + {len(paid) - advanced_count} basic "
          f"= {advanced_count + len(paid)} credits; {searches_per_run - len(paid)} conflict(s) use free search this run")
    print(f"Reason: {info['reason']}")
    print("")

    save_usage(usage)

    ok = 0
    skipped_dupes = 0
    confidence_adjustments = 0
    pending_events = []
    date_rejections = 0
    # Diagnostics counters (log only, no effect on the data written):
    logged_tavily_keys = False
    ev_reached_time_check = 0
    ev_model_time = 0
    ev_time_kept = 0
    researcher_counts = {"A": defaultdict(int), "B": defaultdict(int)}
    run_started = time.monotonic()
    fresh_escalation = {}    # conflict id -> parsed model checklists of THIS run
    gathered = {}            # conflict id -> the reports read this run (for the card check)
    held, opinions = [], []  # events the claim check kept off the page; events waiting for a second model's view
    # News feeds for Tier 1 outlets Tavily cannot return (see scripts/rss_sources.py). Off with RSS_FEEDS=0; any
    # failure here only means "no feed items this run".
    rss_feeds, rss_keywords = None, {}
    if os.environ.get("RSS_FEEDS", "1") != "0":
        try:
            rss_feeds = rss_sources.Feeds(rss_sources.load_json(rss_sources.FEEDS_FILE))
            rss_keywords = rss_sources.load_json(rss_sources.KEYWORDS_FILE)
        except Exception as e:
            print(f"RSS feeds disabled for this run: {e}")
            rss_feeds = None
    for i, c in enumerate(work):
        if time.monotonic() - run_started > RUN_SOFT_DEADLINE_S:
            print(f"STOP: time budget of {RUN_SOFT_DEADLINE_S // 60} min reached; the remaining "
                  f"{len(work) - i} conflict(s) keep their previous data (the job timeout is 60 min)")
            break
        use_adv = c["id"] in advanced_ids
        depth = "advanced" if use_adv else "basic"
        try:
            # Load previous escalation score (for stability anchoring)
            prev_escalation = None
            if isinstance(c.get('escalation'), dict):
                try:
                    prev_escalation = int(c['escalation'].get('score'))
                except (ValueError, TypeError):
                    prev_escalation = None

            results = None
            if c["id"] in paid:
                try:
                    results = tavily(f"{c['name']} conflict latest news", depth=depth)
                    usage["credits_used"] += (2 if use_adv else 1)
                    usage["paid"][c["id"]] += 1
                    save_usage(usage)
                except Exception as e:                 # e.g. credits used up elsewhere: the conflict is still updated
                    print(f"  Tavily failed for {c['name']} ({str(e)[:100]}); using free search")
            if results is None:                        # not this conflict's turn: free search + news feeds
                results = candidates.ddg_results(f"{c['name']} war fighting attack", tier_of)

            # A second, differently worded free search plus the news feeds: what researcher B reads (see claim_check.split)
            primary = results
            second = []
            rss_added = 0
            if rss_feeds is not None:
                have = {(x.get("url") or "").split("?")[0].rstrip("/") for x in primary}
                for x in rss_sources.items_for(c, rss_feeds, rss_keywords):
                    if x["url"].split("?")[0].rstrip("/") in have:
                        continue
                    TIER_OVERRIDES[x["url"]] = x["tier_override"]
                    second.append(x)
                    rss_added += 1
            set_a, set_b, separate = claim_check.split(primary, second)
            if not separate:                               # the feeds alone are too thin: one more free search for B
                second = candidates.ddg_results(f"{c['name']} latest ceasefire clashes casualties", tier_of) + second
                set_a, set_b, separate = claim_check.split(primary, second)
            results = candidates.merge_results(primary, second)
            c["separate_evidence"] = separate

            if not results:
                print(f"SKIP {c['name']}: no search results")
                continue

            # Tier 1 first (stable, so Tavily's own order is kept inside a tier): the prompts list the results in
            # this order and the models read the strongest sources first. Nothing is added or removed.
            results.sort(key=lambda x: tier_of(x.get("url")) or 9)
            if separate:
                set_a.sort(key=lambda x: tier_of(x.get("url")) or 9)
                set_b.sort(key=lambda x: tier_of(x.get("url")) or 9)
                print(f"  [sources] {c['name']}: researcher A reads {len(set_a)} report(s), B reads {len(set_b)} different one(s)")
            else:
                set_a = set_b = results
            gathered[c["id"]] = results
            print(f"  [sources] {c['name']}: results {tier_mix(results)}" + (f" (incl. {rss_added} from news feeds)" if rss_added else ""))

            tavily_urls = [x['url'] for x in results if x.get('url')]

            # --- Build map of URL -> publication date from Tavily metadata ---
            url_to_pub_date = {}
            for r in results:
                u = r.get('url')
                pdt = parse_pub_date(r.get('published_date') or r.get('published') or '')
                if u and pdt:
                    url_to_pub_date[u.split('?')[0].rstrip('/')] = pdt.date()

            # Capture the NEWEST source publish time (shown as "Last update"; also used by Guard 2)
            src_time, src_meta = latest_source_time_from_results(results)
            if src_time:
                c["latest_source_time"] = src_time.isoformat(timespec="seconds")
                if src_meta:
                    try:
                        host = urlparse(src_meta.get('url', '')).hostname or ''
                        if host.startswith('www.'):
                            host = host[4:]
                        if host:
                            c["latest_source_domain"] = host
                    except Exception:
                        pass

            # Diagnostics (log only, no behaviour change): why is
            # latest_source_time empty? Shows whether Tavily returns dates at all.
            pub_vals = [p for p in (r.get('published_date') or r.get('published')
                                    for r in results) if p]
            if not logged_tavily_keys and isinstance(results[0], dict):
                logged_tavily_keys = True
                print(f"  [diag] Tavily result fields: {sorted(results[0].keys())}")
            print(f"  [diag] {c['name']}: {len(pub_vals)}/{len(results)} Tavily results "
                  f"carry a published_date; usable={'yes' if src_time else 'no'}"
                  + ("" if (src_time or not pub_vals)
                     else f"; unparsed sample={pub_vals[0]!r}"))

            recent = recent_events_for_prompt(history, c['name'])

            # --- Ceasefire indicator evidence: sentences copied by code from the results above
            #     (+ optional free page downloads). No extra Tavily credits are used. ---
            cf_on = c.get("id") not in cfi.EXCLUDED_CONFLICTS
            cf_entry = cfi.load_baseline("config/ceasefire_baseline.json").get(c.get("id"))  # None -> strict-only mode
            cf_evid, cf_block = [], ""
            if cf_on:
                cf_texts = cfi.fetch_texts(results, tier_of) if os.environ.get("CEASEFIRE_FETCH", "1") == "1" else {}
                cf_evid = cfi.extract_evidence(results, cf_texts, datetime.now(timezone.utc).date(), tier_of,
                                                subject=(cf_entry or {}).get("subject"))
                cf_block = cfi.prompt_block(cf_evid)
            def ask_with(rs):
                return (research_prompt(c, rs, recent, prev_escalation, cf_block),
                        make_shrinker(lambda r, sn: research_prompt(c, r, recent, prev_escalation, cf_block, snippet=sn), rs))
            prompt_a, shrink_a = ask_with(set_a)
            prompt_b, shrink_b = ask_with(set_b)

            # Researchers A and B come from different model families (see run_researcher). If Cloudflare is
            # out of daily quota, A is Gemini (or Groq gpt-oss) instead; the label below names who answered.
            taken = set()
            a, a_src = None, None
            try:
                a, a_src = run_researcher("A", prompt_a, taken, shrink=shrink_a)
                researcher_counts["A"][a_src] += 1
                time.sleep(1.0)
            except Exception as e:
                print(f"  researcher A failed for {c['name']}: {e}")

            b, b_src = None, None
            try:
                b, b_src = run_researcher("B", prompt_b, taken, shrink=shrink_b)
                researcher_counts["B"][b_src] += 1
                time.sleep(8.0)
            except Exception as e:
                print(f"  researcher B failed for {c['name']}: {e}")
                time.sleep(8.0)

            if a is None and b is None:
                print(f"SKIP {c['name']}: both researchers failed")
                continue

            writer = FAMILY.get(a_src)                       # the model family that wrote what is published
            if a is None:
                final, verified, writer = b, f"{b_src}-only", FAMILY.get(b_src)
            elif b is None:
                final, verified = a, f"{a_src}-only"
            else:
                pair = f"{a_src}+{b_src}"
                flags = compare(a, b, separate)
                if flags:
                    print(f"  review {c['name']}: {flags}")
                    try:
                        final, rev_src = groq_with_fallback_src(
                            "openai/gpt-oss-120b",
                            review_prompt(c, results, a, b, flags, recent, prev_escalation),
                            max_tokens=4000,
                            json_mode=False,
                            shrink=make_shrinker(
                                lambda rs, sn: review_prompt(c, rs, a, b, flags, recent, prev_escalation, snippet=sn),
                                results),
                        )
                        time.sleep(8.0)
                        verified = f"{pair}+{rev_src}-review"
                        writer = "gpt-oss" if rev_src == "groq" else FAMILY.get(rev_src)
                    except Exception as e:
                        print(f"  reviewer failed for {c['name']}: {e}; using A")
                        final, verified = a, f"{pair} (no review)"
                else:
                    final, verified = a, pair

            if not isinstance(final, dict) or "current" not in final:
                print(f"SKIP {c['name']}: final output missing 'current'")
                continue

            live = [s for s in final.get("sources", [])
                    if isinstance(s, dict) and s.get("url")
                    and url_valid(s["url"], tavily_urls)]
            # a working link is not enough: a report whose headline is about another card cannot back this one
            by_url = {str(x.get("url") or "").split("?")[0].rstrip("/"): x for x in results}
            hits = [(s, by_url.get(s["url"].split("?")[0].rstrip("/"))) for s in live]
            live = [s for s, x in hits if not x or not claim_check.about_other(
                str(x.get("title") or ""), c, conflicts, rss_keywords, str(x.get("content") or ""))]
            if len(live) < 2:
                print(f"SKIP {c['name']}: fewer than 2 live sources about this conflict")
                continue

            live.sort(key=lambda s: tier_of(s.get("url")) or 9)    # best tier first, so the cut to 4 keeps Tier 1/2
            print(f"  [sources] {c['name']}: cited {tier_mix(live)}")
            raw_confidence = final.get("confidence") or "medium"
            adjusted_conf, adjust_reason = adjust_confidence(raw_confidence, live)
            if adjust_reason:
                confidence_adjustments += 1
                print(f"  confidence adjusted for {c['name']}: "
                      f"{raw_confidence} → {adjusted_conf} ({adjust_reason})")

            # figures in the summary must be in something the models were given
            read = " ".join([f"{x.get('title') or ''} {x.get('content') or ''}" for x in results]
                            + [str(recent), cf_block, str(c.get("current") or ""), str(c.get("who") or ""), str(c.get("what") or "")])
            summary = claim_check.backed_sentences(final["current"], read)
            if summary != str(final["current"]).strip():
                print(f"  claim check {c['name']}: removed a summary sentence with a figure no report gives")
            # a kept older summary is only cleaned: today's reports must not date last week's weekday
            c["current"]    = day_words.dated(summary or c.get("current") or "", results if summary else [],
                                              datetime.now(timezone.utc).date(), sys.modules[__name__])
            c["sources"]    = live[:4]
            c["confidence"] = adjusted_conf
            c["verified_by"] = verified
            c["updated"]    = datetime.now(timezone.utc).isoformat(timespec="seconds")

            # --- Ceasefire indicator: green/red only when BOTH researchers agree and independent
            #     sources confirm it (see scripts/ceasefire_indicator.py); otherwise grey. ---
            if cf_on:
                run_now = datetime.now(timezone.utc)
                cf_a = a.get("ceasefire") if isinstance(a, dict) else None
                cf_b = b.get("ceasefire") if isinstance(b, dict) else None
                if a_src and b_src and FAMILY.get(a_src) == FAMILY.get(b_src):
                    cf_b = None     # one model must never "agree" with itself (cannot happen by construction)
                inds, cf_dec = cfi.build_indicator(c.get("indicators"), cf_a, cf_b, cf_evid,
                                                   run_now.isoformat(timespec="seconds"), run_now.date(),
                                                   baseline=cf_entry)
                c["indicators"] = inds
                cfi.log_decision("data/indicator_log.json", c["id"], cf_dec, cf_a, cf_b,
                                 run_now.isoformat(timespec="seconds"), shown=inds)
                shown = inds[0] if inds else {}
                print(f"  ceasefire indicator for {c['name']}: live={cf_dec.state} ({cf_dec.reason or 'n/a'}, "
                      f"{len(cf_evid)} candidate sentences); shown={shown.get('state', 'hidden')}"
                      f"{' (' + str(shown.get('basis')) + ')' if shown.get('basis') else ''}")

            # --- Perspective: the level is shown only when two checks agree on sources from two tiers ---
            persp = build_perspective(final, a, b, results, datetime.now(timezone.utc).date())
            if persp:
                c["perspective"] = persp

            # --- Escalation: keep the models' CHECKLIST answers (state + position + the event behind it).
            #     The published score is settled after the run, once this run's events are in the log
            #     (scripts/escalation.py): it is limited to what the site's own events support. ---
            fresh = []
            for part in (a, b):
                got = escalation.parse_checklist(part.get("escalation")) if isinstance(part, dict) else None
                if got:
                    fresh.append(got)
            if not fresh:
                got = escalation.parse_checklist(final.get("escalation"))
                if got:
                    fresh.append(got)
            if fresh:
                fresh_escalation[c["id"]] = fresh
            if a is not None and b is not None:          # diagnostic: which model's rating is missing, and what it sent
                for part, src in ((a, a_src), (b, b_src)):
                    sent = part.get("escalation") if isinstance(part, dict) else None
                    if not escalation.parse_checklist(sent):
                        print(f"  rating: no usable one from {src} for {c['name']}: {json.dumps(sent, ensure_ascii=False)[:120]}")

            ok += 1

            # With separate reading, an event only the other researcher found is considered too (two outlets needed).
            proposed = [(e, writer, False) for e in final.get("events", []) or []]
            if separate:
                proposed += [(e, FAMILY.get(src), True) for part, src in ((a, a_src), (b, b_src))
                             if part is not None and part is not final for e in part.get("events", []) or []]
            for ev, ev_writer, one_side in proposed:
                if not isinstance(ev, dict): continue
                if "date" not in ev or "title" not in ev: continue
                if not re.match(r'^\d{4}-\d{2}-\d{2}$', str(ev.get("date", ""))):
                    continue

                run_date = datetime.now(timezone.utc).date()

                # --- Future-Proof Date Override Logic (runs FIRST) ---
                original_date = ev["date"]
                source_pub_date = None
                for s in live:
                    url_str = s.get("url", "")

                    # 1. ALWAYS check the URL path first (most reliable for true article date)
                    d_extracted = extract_date_from_url(url_str)
                    if d_extracted:
                        if 0 <= (run_date - d_extracted).days <= 14:
                            source_pub_date = d_extracted
                            break

                    # 2. Fallback to Tavily metadata only if URL has no date
                    clean_url = url_str.split('?')[0].rstrip('/')
                    if clean_url in url_to_pub_date:
                        d_meta = url_to_pub_date[clean_url]
                        if 0 <= (run_date - d_meta).days <= 14:
                            source_pub_date = d_meta
                            break

                # If LLM fell into recency bias (defaulting to today), correct it using an earlier trusted source date;
                # never push an earlier LLM-extracted event date forward onto a newer article publication date.
                if ev["date"] == run_date.isoformat() and source_pub_date and source_pub_date.isoformat() < ev["date"]:
                    print(f"  correcting event date via URL/metadata for {c['name']}: {ev['date']} → {source_pub_date.isoformat()}")
                    ev["date"] = source_pub_date.isoformat()

                # Track whether the URL override actually rescued the date
                url_rescued = (ev["date"] != original_date)

                # --- Guard 1 (pre-flight): reject far-future events BEFORE queueing ---
                # Runs before Guard 0 so impossible dates never consume external
                # verifier (scripts/verify_dates_free.py) queries.
                try:
                    ev_d_pre = date.fromisoformat(ev["date"])
                except (ValueError, TypeError):
                    continue

                # Guard 1: reject anything more than +1 day in the future
                # (allows legitimate timezone slips for Asia-Pacific timezones)
                if ev_d_pre > run_date + timedelta(days=1):
                    date_rejections += 1
                    print(f"  rejected far-future event for {c['name']}: "
                          f"{ev['title'][:50]} ({ev['date']})")
                    continue

                # --- Guard 0 (post-override): queue for external verification ---
                date_quote = str(ev.get("date_quote", "") or "").strip()
                if not url_rescued and (not date_quote or len(date_quote) < 4):
                    # Do NOT reject — queue for free-API date verification
                    # (scripts/verify_dates_free.py: DDG / GDELT / GNews).
                    pending_events.append({
                        "conflict": c["name"], "conflict_id": c["id"],
                        "tier": c["tier"],
                        "title": ev.get("title", ""),
                        "description": ev.get("description", ""),
                        "llm_date": ev["date"],
                        "llm_time": ev.get("time"),
                        "llm_timezone": ev.get("timezone"),
                        "queued_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                        "status": "pending",
                    })
                    print(f"  queued for date verification: {c['name']} — {ev['title'][:60]}")
                    continue

                # --- Date guards (Guard 2 + 3; Guard 1 handled above) ---
                try:
                    ev_d = date.fromisoformat(ev["date"])
                except (ValueError, TypeError):
                    continue

                # Guard 2: reject if even the NEWEST source article was published
                # BEFORE the claimed event date (impossible — can't report on
                # something that hasn't happened). Tolerates ±1 day for timezone
                # differences. (src_time = newest published_date in the results.)
                if src_time and src_time.date() < (ev_d - timedelta(days=1)):
                    date_rejections += 1
                    print(f"  rejected impossible-date event for {c['name']}: "
                          f"{ev['title'][:50]} (event {ev['date']}, "
                          f"article published {src_time.date()})")
                    continue

                # Guard 3: reject stale events older than 14 days
                if (run_date - ev_d).days > 14:
                    date_rejections += 1
                    print(f"  rejected stale event for {c['name']}: "
                          f"{ev['title'][:50]} ({ev['date']})")
                    continue

                # Diagnostics (log only): what time information did the model give?
                ev_reached_time_check += 1
                if ev.get("time"):
                    ev_model_time += 1
                    print(f"  [diag] model time for {c['name']}: time={ev.get('time')!r} "
                          f"sources={ev.get('time_source_count')!r} "
                          f"variance={ev.get('time_variance_minutes')!r}")
                ev = normalize_event_time(ev)
                if ev.get("time") and ev.get("time_verified"):
                    ev_time_kept += 1
                eid = hashlib.sha1(
                    f"{c['id']}|{ev['date']}|{ev['title']}".encode()
                ).hexdigest()[:12]
                if eid in seen:
                    skipped_dupes += 1
                    continue
                candidate = {
                    "id": eid, "date": ev["date"],
                    "conflict": c["name"], "conflict_id": c["id"], "tier": c["tier"],
                    "title": ev["title"], "description": ev.get("description",""),
                    "source": "auto",
                }
                if ev.get("time") and ev.get("time_verified"):
                    candidate["time"] = ev["time"]
                    candidate["time_verified"] = ev["time_verified"]
                    if ev.get("timezone"):
                        candidate["timezone"] = ev["timezone"]

                if is_duplicate_event(candidate, history):
                    skipped_dupes += 1
                    print(f"  dup skipped for {c['name']}: {ev['title'][:60]}")
                    continue

                proof = claim_check.check(candidate, c, conflicts, rss_keywords, results, sys.modules[__name__], need_two=one_side)
                if not proof["ok"]:
                    claim_check.hold(held, candidate, proof["reason"])
                    print(f"  claim check held {c['name']}: {ev['title'][:60]} ({proof['reason']})")
                    continue
                claim_check.attach(candidate, proof)
                opinions.append((candidate, proof["excerpt"], ev_writer))
                seen.add(eid)
                history.append(candidate)

            extra = backstop_event(c, fresh, live, url_to_pub_date, history, datetime.now(timezone.utc).date())
            if extra and extra["id"] not in seen and not is_duplicate_event(extra, history):
                proof = claim_check.check(extra, c, conflicts, rss_keywords, results, sys.modules[__name__])
                if proof["ok"]:
                    claim_check.attach(extra, proof)
                    opinions.append((extra, proof["excerpt"], writer))
                    seen.add(extra["id"])
                    history.append(extra)
                    print(f"  logged the incident the models cited for {c['name']}: {extra['title'][:60]} ({extra['date']})")
                else:
                    claim_check.hold(held, extra, proof["reason"])

            print(f"OK {c['name']} ({depth}, {len(live)} src, {c['confidence']})")

        except Exception as e:
            print(f"FAIL {c['name']}: {e}")

    # A model that did not write the event reads the report next to it and may veto it. Never blocks the run.
    if opinions and time.monotonic() - run_started < RUN_SOFT_DEADLINE_S + 5 * 60:
        def second_model(prompt, written_by):
            return run_researcher("A" if written_by != "llama" else "B", prompt, {written_by} if written_by else set())[0]
        vetoed = claim_check.second_opinion(opinions, second_model)
        for e, _, _ in opinions:
            if e["id"] in vetoed:
                claim_check.hold(held, e, "a second model says the report does not say this")
                print(f"  claim check vetoed {e['conflict']}: {e['title'][:60]}")
        history = [e for e in history if e.get("id") not in vetoed]
    claim_check.save_held(held)

    history, pruned2 = prune_history_duplicates(history)
    if pruned2:
        print(f"Post-run cleanup: pruned {pruned2} additional duplicate(s)")

    # War WATCH (Geneva Academy) reference layer: attaches c["reference"], marks events it corroborates,
    # adds its dated developments. Leaves everything untouched if data/warwatch.json is missing or invalid.
    history, _ww_stats = warwatch.apply(conflicts, history, dup_fn=_is_duplicate_pair)

    # Escalation scores: re-checked for EVERY conflict that has one (also those the models skipped this run)
    # against the newest events, so a stale or inflated score cannot linger. Never blocks the run.
    try:
        n_esc = escalation.settle_all(conflicts, history, datetime.now(timezone.utc).date(), fresh_escalation)
        print(f"Escalation scores settled against the event log ({n_esc} changed)")
    except Exception as e:
        print(f"WARN escalation settle failed (scores left as they were): {e}")

    # World scan: where do the news feeds report fighting, on or off the map? Written to data/radar.json as a lead list
    # (headlines only, unverified); it never changes a dot. Never blocks the run.
    if rss_feeds is not None:
        try:
            prev_radar = rss_sources.load_json("data/radar.json") if os.path.exists("data/radar.json") else None
            radar = rss_sources.world_scan(rss_feeds, conflicts, rss_keywords, rss_sources.load_json(rss_sources.PLACES_FILE), prev_radar)
            evidence = radar.pop("_evidence", {})
            if radar.get("updated") and radar.get("feeds_ok") == 0:
                print("WARN World scan: no news feed answered; the previous list is kept")
            elif radar.get("updated"):
                save_if_changed("data/radar.json", radar)
                print(f"World scan ran: {radar.get('reports_read')} recent reports read, {len(radar['places'])} place(s) listed; "
                      f"{radar.get('feeds_ok')} feed(s) answered, {len(radar.get('feeds_failed') or [])} failed")
                for u in radar.get("feeds_failed") or []:
                    print(f"  [radar] feed failed: {u[:100]} ({rss_feeds.status.get(u, '')[6:90]})")
                for r in radar["places"][:8]:
                    print(f"  [radar] {r['place']}: {r['status']}, {r['items']} reports from {r['outlets']} outlet(s)"
                          f"{', RISING' if r['rising'] else ''}")
                # possible NEW wars: researched with free sources only (feeds + free search); never put on the map automatically
                candidates.run(dict(radar, _evidence=evidence), sys.modules[__name__])
        except Exception as e:
            print(f"WARN radar skipped: {e}")

    # What each entry is (the page shows politics separately and hides unrelated news). Rules only: costs nothing.
    print(f"Event kinds updated on {event_kind.tag(history)} entr(ies)")
    # Reference-only dots: is there fighting now? UCDP monthly counts, free. Never blocks the run.
    try:
        print(f"UCDP status check: {activity.apply(conflicts)} dot(s) changed")
    except Exception as e:
        print(f"WARN UCDP status check skipped (dots left as they were): {e}")

    # Card lines (What / When / How): changed only when several outlets report something newer and two models of
    # different families agree (scripts/card_refresh.py). No search credits. Never blocks the run.
    print(f"Card check: {card_refresh.run(conflicts, gathered, sys.modules[__name__], rss_feeds, rss_keywords, datetime.now(timezone.utc).date(), started=run_started)} card(s) updated")

    history.sort(key=lambda h: h["date"], reverse=True)
    c_changed = save_if_changed("data/conflicts.json", conflicts)
    h_changed = save_if_changed("data/history.json",   history)
    if pending_events:
        pending_path = "data/pending_dates.json"
        try:
            with open(pending_path) as f:
                existing = json.load(f)
            if not isinstance(existing, list):
                existing = []
        except (FileNotFoundError, json.JSONDecodeError):
            existing = []

        # Fuzzy dedup: skip events already queued with a similar title in
        # the same conflict (Jaccard on title tokens >= 0.65). Catches
        # rephrased re-reports (e.g. "Iran attacks tanker" vs "Iran
        # attacks oil tanker") that would otherwise create duplicates.
        def _already_queued(p, existing_list):
            pt = _tokens(p.get("title", ""))
            for e in existing_list:
                if not isinstance(e, dict):
                    continue
                if e.get("conflict_id") not in (None, p.get("conflict_id")) or e.get("owner") != p.get("owner"):
                    continue
                if e.get("conflict") != p["conflict"]:
                    continue
                et = _tokens(e.get("title", ""))
                if pt and et and _jaccard(pt, et) >= 0.65:
                    return True
            return False

        new_pending = [p for p in pending_events if not _already_queued(p, existing)]
        existing.extend(new_pending)
        with open(pending_path, "w") as f:
            json.dump(existing, f, indent=2, ensure_ascii=False)
            f.write("\n")
        print(f"Queued {len(new_pending)} new event(s) to data/pending_dates.json "
              f"for external verification ({len(pending_events) - len(new_pending)} already queued).")

    # Count total pending entries in the file (for summary footer)
    total_pending_after = 0
    if os.path.exists("data/pending_dates.json"):
        try:
            with open("data/pending_dates.json") as f:
                pd_data = json.load(f)
            if isinstance(pd_data, list):
                total_pending_after = len(pd_data)
        except (FileNotFoundError, json.JSONDecodeError):
            pass

    print(f"\n{ok}/{len(work)} refreshed; "
          f"conflicts {'updated' if c_changed else 'unchanged'}, "
          f"history {'updated' if h_changed else 'unchanged'}")
    print(f"Fuzzy-dedup skips: {skipped_dupes} new event(s) rejected as duplicates")
    print(f"Date-guard rejections: {date_rejections} event(s) rejected (future/impossible/stale)")
    print(f"Pending verification: {total_pending_after} event(s) in data/pending_dates.json")
    print(f"Confidence adjustments: {confidence_adjustments} conflict(s) re-graded by tier floor")
    print(f"Event times: {ev_model_time} of {ev_reached_time_check} event(s) reaching the time check "
          f"had a model-reported time; {ev_time_kept} passed the verification gate")
    print(f"Tavily total: {usage['credits_used']}/{usage['cycle_budget']} credits, "
          f"advanced days done: {usage['advanced_days_done']}")
    for role in ("A", "B"):
        counts = ", ".join(f"{k} {v}" for k, v in sorted(researcher_counts[role].items())) or "none"
        print(f"Researcher {role} answered by: {counts}")
    if TRIM_STATS["calls"]:
        print(f"Prompt trims: {TRIM_STATS['calls']} Groq request(s) were too large and were resent with shorter article text")
    print(f"Cloudflare: {CF_STATE['calls']} call(s), about {cloudflare_neurons_used():,.0f} of "
          f"{CF_DAILY_NEURONS:,} free neurons/day used by this run"
          + (f"; STOPPED: {CF_STATE['dead']}" if CF_STATE["dead"] else ""))
    if _GEMINI_DEAD:
        print("Gemini models skipped this run: " + "; ".join(f"{m} ({r})" for m, r in _GEMINI_DEAD.items()))

if __name__ == "__main__":
    main()
