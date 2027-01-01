"""War WATCH timeline: is a date the FIRST FIGHTING, a RECLASSIFICATION, an ESCALATION, an OCCUPATION or an END?

Why this exists: War WATCH publishes no start dates in its data (the map API only has 'Ended <month year>'
labels), and the dates in its narrative are of different kinds. '2014' (Russia's intervention, hostilities
begin), 'February 2022' (large-scale invasion, an escalation inside an existing international armed
conflict) and 'mid-2014' (the conflict becomes international) must not be confused: a page that says
"started Feb 24, 2022" has the date of an escalation, not of the first fighting.

How it decides (three independent signals, all keep the sentence they came from as evidence):
  1. TEXT   dated sentences with cue words (began / became international / full-scale invasion / until ...).
  2. HEADINGS  'First phase of conflict (2014-22)', 'Large-scale invasion from 2022', ...
  3. DATA   'Ended <month year>' labels and changes of conflict type or status between page versions.
Optionally a judge (two independent free models that must agree) re-labels the text candidates; a candidate the
models do not agree on is dropped rather than guessed. Without a judge the rule label is kept and marked 'rule'.

Nothing here invents a date: every entry's date is read from its own evidence."""
import re
from datetime import date

import warwatch as w

IAC, NIAC, OCC = "International armed conflict", "Non-international armed conflict", "Military occupation"
KINDS = ("first_hostilities", "reclassification", "escalation", "occupation_start", "occupation_end", "end", "ceasefire", "other")
ABBR = {IAC: "IAC", NIAC: "NIAC", OCC: "occupation"}

_MONTH_RX = "|".join(sorted((m for m in w._MONTHS), key=len, reverse=True))
_APPROX = r"(?:early|mid|late|end of|beginning of|around|about|circa|approximately|c\.)"
_MY = re.compile(r"\b(?:(" + _APPROX + r")[ -]*)?(" + _MONTH_RX + r")\.?\s+((?:19|20)\d{2})\b", re.I)
_RANGE = re.compile(r"\b((?:19|20)\d{2})\s*[–—-]\s*((?:19|20)?\d{2})\b")
_YEAR = re.compile(r"\b(?:(" + _APPROX + r")[ -]*)?((?:19|20)\d{2})\b", re.I)

_RECLASS = re.compile(
    r"re-?classif\w*|became (?:an? )?(?:international|non-international|iac|niac)|transform\w* into|turned into|"
    r"evolved into|converted into|internationali[sz]\w*|ceased to be|no longer (?:an? )?(?:non-)?international|"
    r"chang\w+ (?:in|to|of) (?:its |the )?(?:legal )?classification|"
    r"(?:made|making|rendered|renders) (?:it|the conflict|the situation|the hostilities) (?:an? )?(?:international|non-international)|"
    r"from (?:an? )?non-international(?: armed conflict)? (?:to|into)|"
    r"(?:international|non-international)(?: in character)? (?:from|since)\b", re.I)
_FIRST = re.compile(r"\b(?:began|begun|broke out|erupted|started|commenced|emerged|took up arms|outbreak of|first phase|initial phase|"
                    r"first (?:armed )?(?:clashes|hostilities|attacks))\b", re.I)
_ESCAL = re.compile(r"\b(?:invasion|invaded|full-scale|large-scale|offensive|counter-offensive|escalat\w+|intensif\w+|surge|"
                    r"renewed (?:fighting|hostilities))\b", re.I)
_REGAIN = re.compile(r"\b(?:restor\w+ (?:its |their |the )?(?:control|authority|sovereignty)|regain\w* (?:its |their |the )?(?:control|authority)|"
                     r"retook|recaptur\w+|expelled from|withdr[ae]w\w* from)\b", re.I)
_TRUCE = re.compile(r"\b(?:cease-?fire|truce|armistice|peace (?:agreement|accord|deal|treaty)|(?:brought|bring\w*) (?:the |this )?(?:armed )?conflict to an end)\b", re.I)
_TRUCE_DONE = re.compile(r"\b(?:signed|agreed|concluded|took effect|entered into (?:force|effect)|came into (?:force|effect)|brokered|announced|"
                         r"in force)\b|to an end", re.I)
_TRUCE_NOT = re.compile(r"collaps\w+|broke down|violat\w+|breach\w*|resum\w+|reject\w+|propos\w+|talks|negotiat\w+|calls? for|called for|failed|"
                        r"suspend\w+", re.I)
_SINCE = re.compile(r"\bsince(?:\s+(?:early|mid|late|the (?:beginning|start) of))?[ -]*$", re.I)
_OCC_RX = re.compile(r"\b(?:occup\w+|annex\w+|seized control|took control|captured)\b", re.I)
_CONFLICTWORD = re.compile(r"conflict|hostilit|fighting|\bwar\b|insurgen|rebel|clash|violence|armed|attack|offensive|operation|"
                           r"uprising|militar|invasion|invad|forces|troops", re.I)
_END_BEFORE = re.compile(r"(?:until|till|ended|ending|through|\bto|regain\w*|retook|recaptur\w+|liberat\w+|withdr\w+|"
                         r"ceased|ceasefire|expelled|restor\w+ (?:control|authority))(?:\W+(?:control|in|on|by|at|of|for|after))*\W*$", re.I)
_SKIP_SENT = re.compile(r"reporting period|data cut-?off|classification period|covers? the period|during the period|"
                        r"statistics|methodolog|key developments \(", re.I)

_HEAD_FIRST = re.compile(r"first phase|initial phase|first stage|origins?|outbreak|beginnings?", re.I)
_HEAD_ESCAL = re.compile(r"large-scale|invasion|escalation|offensive", re.I)
_HEAD_OCC = re.compile(r"occupation", re.I)
_HEAD_SPAN = re.compile(r"\(?\b((?:19|20)\d{2})\s*[–—-]\s*((?:19|20)?\d{2}|present|ongoing)\b\)?|\bfrom\s+((?:19|20)\d{2})\b", re.I)


# --------------------------------------------------------------------------- dates with precision

def _clamp(y, today):
    return 1990 <= y <= today.year


def mentions(text, today):
    """Every date mention in a text: {iso, precision(day|month|year), approx, start, end}. Day mentions win over
    month mentions, which win over bare years, so one date is never counted twice."""
    out, taken = [], []

    def free(a, b):
        return not any(a < y and x < b for x, y in taken)

    def add(m, iso, prec, approx=False):
        taken.append((m.start(), m.end()))
        out.append({"iso": iso, "precision": prec, "approx": approx, "start": m.start(), "end": m.end()})

    for rx, order in ((w._DMY, "dmy"), (w._MDY, "mdy"), (w._ISO, "iso")):
        for m in rx.finditer(text or ""):
            try:
                if order == "dmy":
                    mo = w._MONTHS.get(m.group(2).lower())
                    d = date(int(m.group(3)), mo, int(m.group(1))) if mo else None
                elif order == "mdy":
                    mo = w._MONTHS.get(m.group(1).lower())
                    d = date(int(m.group(3)), mo, int(m.group(2))) if mo else None
                else:
                    d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except (ValueError, TypeError):
                d = None
            if d and _clamp(d.year, today) and d <= today and free(m.start(), m.end()):
                add(m, d.isoformat(), "day")
    for m in _MY.finditer(text or ""):
        mo = w._MONTHS.get(m.group(2).lower())
        y = int(m.group(3))
        if mo and _clamp(y, today) and date(y, mo, 1) <= today and free(m.start(), m.end()):
            add(m, date(y, mo, 1).isoformat(), "month", bool(m.group(1)))
    for m in _RANGE.finditer(text or ""):
        if not free(m.start(), m.end()):
            continue
        y1 = int(m.group(1))
        y2 = int(m.group(2))
        if y2 < 100:
            y2 += (y1 // 100) * 100
        if _clamp(y1, today) and _clamp(y2, today) and y2 >= y1:
            taken.append((m.start(), m.end()))
            out.append({"iso": date(y1, 1, 1).isoformat(), "precision": "year", "approx": False, "start": m.start(), "end": m.end(), "range_start": True})
            out.append({"iso": date(y2, 1, 1).isoformat(), "precision": "year", "approx": False, "start": m.end() - 1, "end": m.end(), "range_end": True})
    for m in _YEAR.finditer(text or ""):
        y = int(m.group(2))
        if _clamp(y, today) and free(m.start(), m.end()):
            add(m, date(y, 1, 1).isoformat(), "year", bool(m.group(1)))
    out.sort(key=lambda x: x["start"])
    return out


def fmt(entry):
    d = date.fromisoformat(entry["date"])
    p = entry.get("precision")
    s = f"{d.day} {d.strftime('%b %Y')}" if p == "day" else d.strftime("%B %Y") if p == "month" else str(d.year)
    return ("c. " if entry.get("approx") else "") + s


# --------------------------------------------------------------------------- candidates

def _to_type(sent, cue_start):
    after = sent[cue_start:].lower()
    if re.search(r"non-international|niac|internal armed", after):
        return NIAC
    if re.search(r"international|\biac\b", after):
        return IAC
    if re.search(r"occupation", sent.lower()):
        return OCC
    return None


def classify_mention(sent, window_before):
    """Rule label for one date mention inside a sentence (None = not a milestone)."""
    low = sent.lower()
    if _SKIP_SENT.search(low):
        return None, None
    occ = bool(_OCC_RX.search(low))
    if _END_BEFORE.search(window_before):
        return ("occupation_end" if occ else "end"), None
    if (_TRUCE.search(low) and _TRUCE_DONE.search(low) and not _TRUCE_NOT.search(low)
            and (window_before.strip().lower() in ("", "on", "in", "by", "from") or _TRUCE.search(window_before))):
        return "ceasefire", None                  # 'On 27 December 2025, a ceasefire agreement was signed' / 'signed a ceasefire on <date>'
    rg = _REGAIN.search(low)                      # 'On 26 April 2025, Russia reported restoring authority over ...'
    if rg and window_before.strip().lower() in ("", "on", "in", "by", "from") \
            and not re.search(r"took control|seized|captured|occupied", low[:rg.start()]):
        return "occupation_end", None             # only when the date opens the sentence: a mid-sentence date has its own cues
    m = _RECLASS.search(sent)
    if m:
        return "reclassification", _to_type(sent, m.start())
    if _FIRST.search(sent) and _CONFLICTWORD.search(sent):
        return "first_hostilities", None
    if occ and re.search(r"annex\w+|incorporat\w+", low):
        return "other", None                      # a legal act of annexation / incorporation is not the start of an occupation
    if occ:
        return "occupation_start", OCC
    if _ESCAL.search(sent) and _CONFLICTWORD.search(sent):
        return "escalation", None
    if _SINCE.search(window_before) and _CONFLICTWORD.search(sent):   # 'Since March 2014 the States have been in armed confrontation'
        return "first_hostilities", None
    return None, None


def label_for(kind, to_type=None):
    if kind == "reclassification":
        return f"Reclassified as {ABBR[to_type]}" if to_type in ABBR and to_type != OCC else "Legal classification changes"
    return {"first_hostilities": "Hostilities begin", "escalation": "Escalation (not a new conflict)",
            "occupation_start": "Occupation begins", "occupation_end": "Occupation ends", "end": "Conflict ends", "ceasefire": "Ceasefire",
            "other": "Dated development"}[kind]


def text_candidates(sections, today):
    cands = []
    for sec in sections:
        for para in sec["paras"]:
            for sent in w.split_sentences(w.clean_note_marks(para)):
                if len(sent) < 30:
                    continue
                ms = [m for m in mentions(sent, today) if not m.get("range_end")]
                for m in ms:
                    kind, to_type = classify_mention(sent, sent[max(0, m["start"] - 45):m["start"]])
                    if not kind:
                        continue
                    cands.append({"date": m["iso"], "precision": m["precision"], "approx": m["approx"], "kind": kind,
                                  "to_type": to_type, "quote": w._cut(sent, 260), "heading": sec["heading"][:80], "basis": "text"})
    return cands


def heading_candidates(sections, today):
    out = []
    for sec in sections:
        h = sec["heading"]
        if not h:
            continue
        m = _HEAD_SPAN.search(h)
        if not m:
            continue
        y = int(m.group(1) or m.group(3))
        if not _clamp(y, today):
            continue
        kind = ("first_hostilities" if _HEAD_FIRST.search(h) else "escalation" if _HEAD_ESCAL.search(h)
                else "occupation_start" if _HEAD_OCC.search(h) else None)
        if kind:
            out.append({"date": date(y, 1, 1).isoformat(), "precision": "year", "approx": False, "kind": kind,
                        "to_type": OCC if kind == "occupation_start" else None, "quote": w._cut(h, 200), "heading": h[:80], "basis": "heading"})
    return out


def end_label_entries(conflicts, today):
    out, seen = [], set()
    for c in conflicts:
        if w.lc.legal(c, today) != "ended":
            continue
        end = w.lc.boundary(c["end_label"], today)
        month = bool(re.fullmatch(r"(?:Ended )?(?:[A-Za-z]+ [0-9]{4}|[0-9]{4}-[0-9]{2})", c["end_label"].strip(), re.I))
        iso = (end.replace(day=1) if month else end).isoformat()
        key = (c.get("id"), c.get("title"), iso)
        if key in seen:
            continue
        seen.add(key)
        out.append({"source_id": c.get("id"), "date": iso, "precision": "month" if month else "day", "approx": False, "kind": "end", "to_type": None,
                    "quote": w._cut(f"{c.get('title') or 'Conflict'}: {c['end_label']}", 200), "heading": "", "basis": "data"})
    return out


def version_diff_entries(versions):
    """versions: [{'id','version_date','updated','conflicts':[{id,types,ended,end_label,title}]}] oldest first.
    A type or status change of the same conflict id between two versions is a reclassification / end that happened
    between those versions' dates (so the date is approximate and says so)."""
    out = []
    vs = [v for v in versions if v.get("conflicts")]
    for old, new in zip(vs, vs[1:]):
        olds = {c["id"]: c for c in old["conflicts"] if c.get("id")}
        when = new.get("version_date") or new.get("updated") or old.get("version_date")
        if not when:
            continue
        for c in new["conflicts"]:
            o = olds.get(c.get("id"))
            if not o:
                continue
            if set(o["types"]) != set(c["types"]):
                core_old, core_new = {t for t in o["types"] if t != OCC}, {t for t in c["types"] if t != OCC}
                quote = w._cut(f"{c.get('title') or 'Conflict'}: types changed from {', '.join(o['types']) or 'none'} to "
                               f"{', '.join(c['types']) or 'none'} between the versions of {old.get('version_date') or '?'} and "
                               f"{new.get('version_date') or '?'}", 260)
                if core_old != core_new:               # IAC <-> NIAC: a change of legal classification
                    to_type = NIAC if NIAC in core_new and IAC not in core_new else IAC if IAC in core_new else None
                    out.append({"source_id": c["id"], "date": when, "precision": "month", "approx": True, "kind": "reclassification", "to_type": to_type,
                                "label": "Classification changed between versions", "quote": quote, "heading": "", "basis": "version-diff"})
                else:                                   # only the occupation label appeared / disappeared
                    added = OCC in c["types"]
                    out.append({"source_id": c["id"], "date": when, "precision": "month", "approx": True, "kind": "occupation_start" if added else "occupation_end",
                                "to_type": OCC if added else None,
                                "label": "Occupation listed between versions" if added else "Occupation no longer listed between versions",
                                "quote": quote, "heading": "", "basis": "version-diff"})
    return out


# --------------------------------------------------------------------------- explicit evidence
# A milestone (began / ended / occupation) is only what the sentence itself says about its own date. A year next to a
# cue word is not enough: anything else stays a "Dated development", which claims nothing.
_NOUN = (r"(?:armed conflicts?|conflicts?|hostilities|fighting|clashes|war|insurgency|rebellion|uprising|"
         r"armed confrontations?|NIACs?|IACs?)")
_RENEWED = re.compile(r"\b(again|renew\w+|resum\w+|re-?erupt\w*|re-?ignit\w*|resurg\w+|flared up|another round)\b", re.I)
_ONSET = re.compile(r"\b(?:began|begun|broke out|erupted|started|commenced|emerged|outbreak|took up arms|"
                    r"first (?:armed )?(?:clashes|hostilities|attacks))\b[^.;]{0,40}$", re.I)
_NOUN_SINCE = re.compile(rf"\b{_NOUN}\b[^.;]*\b(?:since|from at least)\b[^.;]{{0,20}}$", re.I)
_LEADING_SINCE = re.compile(r"\bsince(?: early| mid| late)? *$", re.I)
_ENDED = re.compile(rf"(?:\bEnded(?: early| mid| late| in| on)? *$|\b{_NOUN}\b[^.;]{{0,80}}\b(?:ended|ends|came to an end|"
                    rf"terminated|ceased)\b[^.;]{{0,30}}$)", re.I)
_UNTIL = re.compile(r"\b(?:ended|until)\b[^.;]{0,25}$", re.I)
_NOT_AN_END = re.compile(r"mandate|extended until|reporting period|\bfrom (?:\d{1,2} )?[A-Z]?[a-z]* ?\d{4} (?:to|until)\b", re.I)
_SOMETHING_ELSE_ENDED = re.compile(r"\b(?:period|mandate|mission|deployment|operation|review|term)\b[^.;]{0,25}"
                                   r"\b(?:ended|ends|until)\b[^.;]{0,25}$", re.I)
_CEASE_WORDS = re.compile(r"cease-?fire|truce|armistice|peace (?:agreement|accord|deal)", re.I)
_FIGHT_WORDS = re.compile(r"\b(hostilities|fighting|clashes|offensive|invasion|invaded|strikes?|shelling|attacks?|"
                          r"assaults?|raids?|bombard\w*|armed violence)\b", re.I)
_INTENSIFIES = re.compile(r"\b(escalat\w*|intensif\w*|surge\w*|strikes?|clashes|skirmish\w*|offensive|assaults?|"
                          r"bombard\w*|shelling|attacks?)\b", re.I)
_DEESCALATION = re.compile(r"\bde-?escalat\w*", re.I)
_POLITICAL = re.compile(r"\bpolitical (?:crisis|unrest|turmoil|tensions?|instability)\b", re.I)
_PLACE = re.compile(r"\b(territor\w+|regions?|areas?|parts?|provinces?|cit(?:y|ies)|towns?|districts?|lands?|oblasts?|"
                    r"peninsula|zone|Crimea|Golan|Strip|south\w*|north\w*|eastern|western)\b", re.I)
_HOLDS = re.compile(r"\b(occup\w+|seiz\w+ control|took control|effective control)\b", re.I)
_LEFT = re.compile(r"\b(ended|withdr[ae]w\w*|regain\w*|retook|recaptur\w+|restor\w+|liberat\w+|expelled|until)\b", re.I)
UNCONFIRMED = "Dated development"


def check_milestone(e, today):
    """The same entry, relabelled when its sentence does not explicitly say what the label claims."""
    kind, quote = e.get("kind"), str(e.get("quote") or "")
    if e.get("basis") in ("data", "version-diff") or kind not in ("first_hostilities", "end", "occupation_start",
                                                                 "occupation_end", "escalation"):
        return e
    hit = next((m for m in mentions(quote, today) if m["iso"] == e.get("date")), None)
    before = quote[:hit["start"]] if hit else ""
    after = quote[hit["end"]:hit["end"] + 60] if hit else ""
    trusted = e.get("basis") == "heading" or e.get("verified") == "models"
    other = dict(e, kind="other", to_type=None, label=UNCONFIRMED)
    if kind == "first_hostilities":
        if _RENEWED.search(quote):
            return dict(e, kind="escalation", label="Fighting resumes (not a new conflict)")
        said = (_ONSET.search(before) or _NOUN_SINCE.search(before)
                or (_LEADING_SINCE.search(before) and re.search(rf"^[^.;]{{0,80}}\b{_NOUN}\b", after, re.I)))
        return e if trusted or said else other
    if kind == "end":
        stated = _ENDED.search(before) or (_UNTIL.search(before) and re.search(rf"\b{_NOUN}\b", before, re.I)
                                           and not _NOT_AN_END.search(quote))
        if stated and not _SOMETHING_ELSE_ENDED.search(before):
            return e
        if _CEASE_WORDS.search(quote) and hit:
            return dict(e, kind="ceasefire", label="Ceasefire reference")
        return other
    if kind == "escalation":
        calming = _DEESCALATION.search(quote) and not _INTENSIFIES.search(_DEESCALATION.sub(" ", quote))
        if calming or (_POLITICAL.search(quote) and not _FIGHT_WORDS.search(quote)):
            return other
        return e
    if not _PLACE.search(quote):                       # captured soldiers are not an occupation: it needs ground
        return other
    if kind == "occupation_start":
        if not _HOLDS.search(quote) or re.search(r"\bcontinu\w+ to occupy\b", quote, re.I):
            return other
        dated = re.search(r"\b(?:since|from|in|beginning|as of)\b[^.;]{0,20}$", before, re.I)
        return e if dated or e.get("basis") == "heading" else other
    return e if _LEFT.search(quote) else other


# label prefixes of events already written to the history, including one used by an earlier version
_TITLE_KINDS = {"Hostilities begin": "first_hostilities", "Conflict ends": "end", "Ceasefire or end": "end",
                "Occupation begins": "occupation_start", "Occupation ends": "occupation_end",
                "Escalation (not a new conflict)": "escalation"}


def retitle(event, today, cut):
    """Correct or remove the label at the front of a stored history title when its text does not say it."""
    label, sep, _ = str(event.get("title") or "").partition(": ")
    if not sep or label not in _TITLE_KINDS:
        return False
    text = str(event.get("description") or "")
    got = check_milestone({"kind": _TITLE_KINDS[label], "date": event.get("date"), "quote": text, "basis": "text"}, today)
    if got.get("kind") == _TITLE_KINDS[label] and label != "Ceasefire or end":
        return False
    event["title"] = cut(text if got.get("kind") == "other" else f"{got.get('label') or label_for(got['kind'])}: {text}", 90)
    return True


def recheck(entries, today):
    """Apply check_milestone to stored entries too, and drop an archived copy of a statement that is still listed."""
    live = {(e.get("date"), e.get("quote"), e.get("basis")) for e in entries if not e.get("archived")}
    return [check_milestone(e, today) for e in entries
            if not (e.get("archived") and (e.get("date"), e.get("quote"), e.get("basis")) in live)]


# --------------------------------------------------------------------------- assembling


def _merge(entries):
    """Deduplicate exact evidence only. Two parties can end on the same day."""
    return sorted(_dedupe_candidates(entries), key=lambda x: (x["date"], x["kind"]))


def _dedupe_candidates(cands):
    seen, out = set(), []
    for c in cands:
        key = (c["date"], c["kind"], c.get("source_id"), c.get("heading"), c["quote"])
        if key not in seen:
            seen.add(key)
            out.append(c)
    return out


def build_timeline(sections_list, versions, today, judge=None, log=print, review=None):
    """-> list of timeline entries, oldest first.
    sections_list: the parsed sections of each page version, newest first (a single list of sections is accepted too);
    versions: the version records (oldest first) used for the data-based entries."""
    if sections_list and isinstance(sections_list[0], dict):
        sections_list = [sections_list]
    cands = []
    for secs in sections_list or []:
        for sec in secs:
            chunk = text_candidates([sec], today) + heading_candidates([sec], today)
            if sec.get("version"):
                for event in chunk:
                    event["version"] = sec["version"]
            cands.extend(chunk)
    cands = _dedupe_candidates(cands)
    for c in cands:
        c["verified"] = "rule"
    if judge and cands:
        try:
            res = judge([{"i": i, "date": c["date"], "precision": c["precision"], "quote": c["quote"], "rule": c["kind"]}
                         for i, c in enumerate(cands)])
            if len(res) != len(cands):
                raise ValueError("judge returned the wrong number of answers")
            kept = []
            for c, r in zip(cands, res):
                lab, how = r if isinstance(r, tuple) else (r, "models")
                if lab in (None, "unclear", "other"):
                    if review is not None:
                        review.append(dict(c, verified=how, reason="unconfirmed classification"))
                    continue
                if lab not in KINDS:
                    raise ValueError(f"unknown label {lab!r}")
                if lab != c["kind"]:
                    c = dict(c, kind=lab, to_type=c["to_type"] if lab == "reclassification" else None)
                kept.append(dict(c, verified=how))
            dropped = len(cands) - len(kept)
            if dropped:
                log(f"  timeline: {dropped} dated statement(s) dropped because the checks disagreed or they are not milestones")
            cands = kept
        except Exception as e:                        # judge unavailable: keep the rule labels and say so
            log(f"  timeline judge unavailable ({str(e)[:120]}); keeping rule labels")
    for c in cands:
        c["label"] = label_for(c["kind"], c.get("to_type"))
    cands = [check_milestone(c, today) for c in cands]
    current = next((v for v in versions if v.get("latest")), versions[-1] if versions else {})
    data = end_label_entries(current.get("conflicts", []), today) + version_diff_entries(versions)
    for d in data:
        d["verified"] = "data"
        d.setdefault("label", label_for(d["kind"], d.get("to_type")))
    return _merge(cands + data)


def summarize(entries):
    by = lambda k: [e for e in entries if e["kind"] == k]
    firsts = by("first_hostilities")
    return {
        "first_hostilities": min(firsts, key=lambda e: e["date"]) if firsts else None,
        "reclassifications": by("reclassification"),
        "escalations": by("escalation"),
        "occupations": by("occupation_start") + by("occupation_end"),
        "ends": by("end"),
    }


def kind_of_year(entries, years):
    """Which kind of milestone (other than first hostilities) falls in one of `years` (set of 'YYYY')?"""
    for kind in ("reclassification", "escalation", "occupation_start"):
        for e in entries:
            if e["kind"] == kind and e["date"][:4] in years:
                return kind, e
    return None, None
