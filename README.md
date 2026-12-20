# Where the world is at war
# or WorldAtWar
An interactive map of fifteen active wars, high-tension flashpoints and
watchlist conflicts — each entry backed by cited wire reporting and a
visible confidence level.

**Live site:** https://leontiadisrene.github.io/worldatwar/

---

## What this is

A single-page, dependency-light conflict tracker. It shows:

- **Map tab** — every conflict plotted on a world map, colour-coded by
  severity (active war / flashpoint / watchlist). Tap a marker for a
  current briefing, the parties involved, key dates, and a full source
  list.
- **History tab** — a calendar of dated developments per conflict. Days
  with recorded events carry coloured dots; tap one to read what
  happened.

The page is static HTML + JavaScript. No framework, no build step, no
server. The data lives in two JSON files that a scheduled job refreshes
twice a day.

---

## How it stays current

A GitHub Actions workflow runs at **00:17 and 12:17 UTC** and executes
`scripts/update.py`. For each of the fifteen conflicts:

1. **Search** — queries Tavily, restricted to an allowlist of wire
   services and institutional trackers (AP, Reuters, AFP, BBC, Al
   Jazeera, The Guardian, NYT, Washington Post, France 24, ICG, UN, UNHCR,
   CFR, WHO, ICRC). Only reporting from the last 10 days is returned.
2. **Two independent researchers** — the *same* search results are sent
   to two models on two different providers:
   - Cloudflare Workers AI — `@cf/meta/llama-3.3-70b-instruct-fp8-fast`
   - Groq — `qwen/qwen3.8-27b`

   Both are asked for the same JSON schema: a short `current` paragraph,
   3–5 `sources` with verbatim URLs, any new dated `events`, and a
   `confidence` value.
3. **Structural comparison** — the two outputs are diffed on
   `confidence`, the set of source URLs, and the set of event dates. Any
   mismatch raises a flag.
4. **Conditional review** — only when a flag is raised does a third model
   run: Groq `openai/gpt-oss-120b`. It receives the raw search results
   plus both drafts and is instructed to decide which claims the
   evidence actually supports, repairing anything unsupported.
5. **Source gate** — every URL in the winning output is checked with a
   live HEAD request. Anything that doesn't resolve is dropped. A
   conflict left with fewer than two live citations is skipped entirely
   for that run, keeping its previous verified text rather than
   publishing something unverifiable.
6. **Calendar append** — new developments are added to
   `data/history.json`, deduplicated by a hash of
   `conflict + date + title`, so re-runs never duplicate.

The workflow commits the updated JSON files back to the repository. If
the site is served from GitHub Pages or Cloudflare Pages, that commit is
the deployment — no further action is needed.

---

## Escalation score (how the 0-100 bar is built)

The bar is **not** a number the models repeat. Each run:

1. **The models answer a checklist, not a number:** a state (`frozen` / `simmering` / `elevated` / `high` / `critical`, the same bands as before: 0-20, 21-40, 41-60, 61-80, 81-100), a position inside it, and the dated event that justifies it. They are never shown the previous score, so an old guess cannot anchor a new one. An old-style numeric answer is still accepted and read as its band.
2. **The code measures the site's own event log** (`scripts/escalation.py`): violent days (not articles, so heavily covered wars do not score higher just for being covered), reported deaths parsed from the event text (a lower bound), and recency (a violent day loses half its weight every 7 days). That gives an evidence level.
3. **The published score is the models' level, limited to a corridor around that evidence:** at most 15 above it and 20 below it. Without any violence a score may still reach 50 (a tense standoff, blockade or collapsed talks is not calm), but no further. Guard rails: a ceasefire in force with no violations and no violent day in 14 days caps at 40; a `watch` dot caps at 45 and a `flash` dot at 75. If the log shows heavy violence on a `watch` dot, the basis line says to check the tier instead of hiding it.
4. **Two models that disagree by more than one band** are settled by the evidence (the answer closer to it wins), not averaged.
5. **Every conflict is re-checked on every run**, also those the models skipped, so a stale or inflated score comes down by itself when the violence stops. Moves are gradual (60% of the way, at most 15 points per run).
6. **The arrow** compares the last 7 days with the conflict's own earlier 2-month rhythm; it only appears when the log is dense enough to know that rhythm.
7. **The basis line** under the bar says in plain words what the number rests on, and generic notes ("Violence continues") are replaced by the latest recorded violent event.

Look before you trust it: run **Escalation score preview** (Actions tab). It reads the files in the repository, makes no model calls and writes nothing; it prints old score, new score, evidence level, arrow and basis for every conflict. Locally: `python scripts/escalation.py preview` and `python scripts/escalation.py backtest "Thai–Cambodia border" 2025-05-01 2026-12-01 10` (the evidence level over time, to see whether it peaks when the fighting did).

Limits: the evidence is only what the searches found, so counts are used as a corridor, not as the score; death tolls are only counted when the text states a number.

---

## War WATCH reference layer (legal classification)

[War WATCH](https://warwatch.ch) (Geneva Academy of International Humanitarian
Law and Human Rights, licensed **CC BY 4.0**) classifies armed conflicts under
international humanitarian law, names the parties and publishes a reviewed
legal background. It is revised periodically, not daily, so it is used as the
**reference for classification, parties, start dates and background** and never
as the source for "what happened today". Authority is scoped: War WATCH is
final for classification, parties, start date and background; for the current
state and news the newest Tier 1 reporting still wins; where the two disagree
the page shows both openly.

| Part | What it does |
|---|---|
| `.github/workflows/warwatch.yml` | Weekly (Mondays 03:41 UTC) and on demand. Runs `scripts/warwatch.py`, which discovers **every** situation and every dated version of it from War WATCH's own public data (`all-map-data`, `map-data/<year>`, the "other versions" links on each page), groups the versions of one situation into a *lineage*, reads every tab politely (robots.txt crawl delay, honest User-Agent, no site-wide "unchanged" shortcuts) and writes `data/warwatch.json`. **Fail-static**: if the site blocks the runner or its structure changed, nothing is written and the last good file stays in use. |
| `config/warwatch_map.json` | Which War WATCH lineages belong to which of your conflicts (`match` words, or explicit `lineages` ids). Empty `match` = not covered (Taiwan, Korea, South China Sea are not armed conflicts under IHL). |
| `scripts/warwatch_timeline.py` | Decides, for every dated statement, whether it is the **first fighting**, a **reclassification** (the legal label changed, e.g. NIAC to IAC), an **escalation** inside an existing conflict, an occupation start/end, or an end. Keyword evidence, version-to-version differences and, when available, two independent free models vote; disputed classifications are retained for review. Each entry shows its quote. |
| `scripts/warwatch_import.py` + `.github/workflows/warwatch-import.yml` | The **one-time import**: adds the conflicts War WATCH lists that you do not have yet, merges duplicates into your existing entry, and re-tiers dots (war / flashpoint / watchlist) from War WATCH's latest status. See below. |
| `scripts/warwatch_geo.py`, `scripts/warwatch_llm.py` | Helpers: point-in-polygon country lookup on the map's own TopoJSON, and the two-model judges (same free model chain `update.py` already uses; never the same model family twice). |
| `warwatch.apply()` in `scripts/update.py` | Used by the scheduled update and the import. Adds `reference` to each covered conflict (shown as the **Legal classification (War WATCH)** box with its timeline and versions), marks history events War WATCH corroborates and, if `add_events` is true, adds its day-precise dated developments to the calendar (`source: "warwatch"`). |

**The 67% rule** is kept only for calendar events: two events count as the same
when the overlap of their meaningful words is at least 67% of the shorter one,
they share at least four meaningful words and their dates are within three
days. A match only *marks* your event "Confirmed by War WATCH" (nothing is
overwritten, no duplicate is added).

**Duplicate detection in the import is not word overlap.** A situation is a
candidate for one of your conflicts when its countries/parties point at the
same place (point-in-polygon on the map) or its party names appear in your
entry. Two independent free models then answer "is this the same real-world
conflict as one of these entries?"; automatic linking requires agreement on one unique candidate
supported by geography and at least two party names. Disagreement, a single vote
or contradictory evidence goes to **needs review**. Manual decisions take precedence. Your decisions go into
`config/warwatch_import_overrides.json`.

**Tiers (dot colours) in the import.** War WATCH decides the *legal* status, your newest reports decide the *current
state*. (1) Only the sub-conflicts that belong to a conflict count for it: War WATCH's Cambodia-Thailand page also holds
the southern Thailand insurgency, which no longer makes the border war an "Active war". (2) An existing conflict is
lowered only when your own reports of the last 30 days do not describe fighting (two or more events with deaths, strikes
or shelling keep the dot where it is), and raised to Flashpoint at most unless they do. (3) Entries without live
reporting are Flashpoint (ongoing) or Watchlist (ended) at most, because War WATCH does not measure intensity; pin an
entry with `"tier"` in `config/warwatch_import_overrides.json` or make it live. (4) A ceasefire alone never terminates a conflict. An unresolved scope or status preserves the existing tier.

**Related, not merged.** One War WATCH page can mix incidents of different wars (Iraq's page holds Iran-war incidents,
the fight against Islamic State and Türkiye/PKK). Such pages stay separate entries (`exclude_lineages` in
`config/warwatch_map.json` keeps Iraq out of Iran). A conflict's box lists, as *related*, other conflicts on its own page
and conflicts elsewhere that involve its main parties or the same armed group (Boko Haram in Nigeria, Cameroon and Chad).
They are links only and are never counted twice.

**Reference-only dots.** Conflicts created by the import have `"live": false`.
`update.py` does not search the news for them (this protects the free
Tavily / Cloudflare quotas); the map shows them with a dashed outline, the
text says where it came from, and you can switch one to live by deleting that
flag.

### Conflict identity and lifecycle

An application ID identifies a tracked entry. A War WATCH lineage identifies a
situation across versions. Each legal row has an `owner` of `lineage/row-id`.
Names, coordinates, classification changes and intensity do not define that ID.
Explicit `lineages` take priority over title matching and `exclude_lineages` still
applies. A reference-only situation can aggregate several separate legal rows.
New imports record their membership. To narrow a mapping, add optional string
IDs to that entry in `config/warwatch_map.json`, for example
`"members":{"L":["1","2"]}`. Missing selected rows block an ended result.
Only after checking a quote and version, an editor can add
`"event_owners":{"<event_key>":"L/1"}`. The key is the first 24 SHA-256 hex
characters of the newline-separated lineage, date, heading and quote or text.
Changed evidence requires fresh review. A decision cannot override a conflicting
source ID or add an excluded row to scope.

`scripts/lifecycle.py` validates the structured flag and end label independently
for each row. Explicitly ongoing wins in an aggregate. Every included row must
have a supported end for the aggregate to end. Missing or invalid evidence
means unknown. Month precision uses the last day as a conservative comparison
boundary, never an asserted historical day. `reference.scope` lists included
owners. `separate` rows provide context. `incomplete`, `unresolved_lineages`,
`scope_review`, `review` and `archived` retain uncertainties outside the
authoritative timeline. `reported_ended` preserves the source flag.
History uses `conflict_id` for the application entry and `owner` where known.
Legacy War WATCH events without an owner stay available for review.

The normal update rebuilds references in place, retaining historical IDs.
The browser reads legacy records too. Its `visualState` checks the legal rows
and uses the latest supported end for colour and radius. A standalone legacy
`ended` date applies only without a reference. Later owned verified hostilities
(`verified_hostilities: true` or model-verified first fighting or escalation)
cancel the ended presentation. Entry-wide later violence blocks blue pending
review without assigning responsibility. Neither changes the legal finding.
`live: false` independently selects a dashed outline. Tier controls non-ended fill.

Run `python scripts/audit_lifecycle.py --as-of YYYY-MM-DD > audit.json` from
the repository root before enabling writes. It compares stored and in-memory
normalized entries. To compare against a prior renderer, add
`--baseline path/to/previous-index.html`. Use only trusted HTML because Node
executes its state functions. Run `python -m unittest discover -s tests` with
Node available. No model or search credentials are required for these checks.

### Using the one-time import (probe, preview, apply)

Open *Actions -> War WATCH one-time import -> Run workflow*.

| Step | mode | What happens |
|---|---|---|
| 1 | `probe` (default) | Reads one situation (`only`, default Ukraine) and prints what the parser saw: tabs, review dates, versions, timeline. **Writes nothing.** Check it first. |
| 2 | `preview` | Reads the whole site (about an hour because of the 10 second crawl delay), judges duplicates and tiers, and publishes the report in the run summary and as the artifact `warwatch-import-report`. **Writes nothing.** |
| 3 | `apply` + `confirm` = `APPLY` | Applies exactly the plan of the preview, backs up `data/conflicts.json` and `history.json` to `data/warwatch_import_backup/`, commits, and writes the lock `data/warwatch_import.json`. |

The import runs **once**: a second `apply` is refused unless `force` is ticked,
and a forced run only adds what is still missing. The weekly *War WATCH
refresh* has a `probe` input (default ticked) for the same dry-run behaviour.
Situations that ended more than 36 months ago are skipped by default
(`ended_within_months`).

---

## Reading the confidence flags

Every conflict panel shows a provenance line beneath its sources:

| `verified_by` value | What it means |
|---|---|
| `cloudflare+groq` | Both researchers agreed. Source gate passed. |
| `cloudflare+groq+groq-review` | Researchers disagreed; the reviewer resolved it against the raw evidence. |
| `gemini+groq`, `cloudflare+gemini`, `gemini+gpt-oss`, ... | Same as above, but one researcher was replaced by an independent fallback model because the usual one was out of free quota. The two researchers are always different model families. |
| `<model>-only` | Only one researcher answered (e.g. `groq-only`). |
| `Manually curated` | Seed entry, not yet refreshed by the pipeline. |

The `confidence` field comes from the model's own assessment of how
cleanly the search results supported its summary:

| Value | Interpretation |
|---|---|
| `high` | Multiple sources agree; no material ambiguity. |
| `medium` | Supported, but some details rest on single-source reporting. |
| `low` | The search results themselves were contradictory. Go read the citations. |

`low` is not an error state. It is the pipeline being honest about the
evidence.

---

## Repository layout

├── index.html
├── countries-110m.json
├── config/
│   ├── ceasefire_baseline.json
│   ├── warwatch_map.json
│   └── warwatch_import_overrides.json   (your decisions for the one-time import)
├── data/
│   ├── conflicts.json
│   ├── history.json
│   ├── warwatch.json            (written by the War WATCH workflow)
│   ├── warwatch_import.json     (lock: written once by the import)
│   └── warwatch_import_backup/  (copies taken before the import)
├── scripts/
│   ├── update.py
│   ├── ceasefire_indicator.py
│   ├── warwatch.py              (fetch, lineages, parsing, apply)
│   ├── warwatch_timeline.py     (first fighting vs reclassification vs escalation)
│   ├── warwatch_import.py       (one-time import, duplicate detection)
│   ├── warwatch_geo.py
│   └── warwatch_llm.py
├── tests/                       (run by .github/workflows/ceasefire-tests.yml)
└── .github/
    └── workflows/
        ├── update.yml
        ├── warwatch.yml
        ├── warwatch-import.yml
        └── ceasefire-tests.yml

---

## Running locally

The page fetches its JSON at runtime, so opening `index.html` directly via
`file://` will fail — browsers block local `fetch()` for security reasons.
Serve it over HTTP instead:

```bash
python -m http.server 8080
# then open http://localhost:8080

Any static server works (npx serve, php -S, a phone app, etc.). The
topology file must sit next to index.html; the JSON files must be under
data/.

Adding a conflict

Append an object to data/conflicts.json:
{
  "id": "unique-slug",
  "name": "Display name",
  "lat": 0.0,
  "lon": 0.0,
  "tier": "war",
  "who": "Party A vs Party B",
  "what": "One-line description of the dispute",
  "when": "Key dates and current phase",
  "how": "How the fighting or standoff manifests",
  "current": "Seed paragraph; the refresh job will overwrite this.",
  "sources": [
    { "label": "Outlet: headline", "url": "https://..." }
  ]
}

tier must be one of war, flash, or watch — those map to the three
legend colours. The next scheduled refresh will start updating the new
entry automatically, as long as its name produces usable search results.

To add a historical milestone to the calendar, append to
data/history.json:

{
  "id": "unique-id",
  "date": "YYYY-MM-DD",
  "conflict": "Display name (must match conflicts.json)",
  "tier": "war",
  "title": "Short headline",
  "description": "One or two sentences.",
  "source": "archive"
}
