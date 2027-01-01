"""Free two-model judges for the War WATCH layer.

Two questions are too fuzzy for keyword rules, so two INDEPENDENT free models answer them and a deterministic
rule combines the answers (a model is never trusted alone):

  kind_judge          'what kind of date is this sentence?'  first fighting / reclassification / escalation /
                      occupation / end.  Combined with the keyword rule as a third voice (majority of three).
  same_conflict_judge 'is this War WATCH situation the same conflict as one of OUR entries?'  Both models must
                      name the same entry (or both say none); anything else is left for human review.

The models are update.py's own researcher chain (A: Cloudflare Llama -> Gemini -> Groq gpt-oss, B: Groq Qwen ->
Gemini -> Groq gpt-oss) with the same family rule: A and B never come from the same model family. All of them are
free tiers, so every call is budgeted (MAX_ROUNDS) and paced; whatever the budget does not cover is simply not
judged (rule labels / human review), never guessed.

`update` is imported lazily because it insists on API keys in the environment; tests pass a fake `ask`."""
import os
import json
import re
import time

BATCH = 10                 # items per prompt
MAX_ROUNDS = 40            # model rounds (one round = both models answer one prompt) per judge per run
PAUSE_S = 2.5              # polite pause between rounds (Groq / Gemini free-tier rate limits)

KIND_LABELS = ("first_hostilities", "reclassification", "escalation", "occupation_start", "occupation_end", "end", "ceasefire",
               "other", "unclear")

KIND_PROMPT = """You label dated statements taken from War WATCH (Geneva Academy), a legal database of armed conflicts.
For each item decide what KIND of date the statement gives:
- first_hostilities: when armed violence between the parties FIRST began (the start of the conflict).
- reclassification: when the LEGAL CLASSIFICATION changed (for example a non-international armed conflict became
  international, or the reverse). It is NOT the start of the fighting.
- escalation: a major escalation, new offensive or invasion INSIDE a conflict that already existed.
- occupation_start / occupation_end: when a military occupation began / ended.
- end: the specific armed conflict terminated.
- ceasefire: a truce or ceasefire was signed or took effect. Exclude negotiations and proposals.
- other: a dated event that is none of the above, or a reporting period.
- unclear: the statement alone does not tell.
Use ONLY the statement; no outside knowledge. If the statement does not say which kind it is, answer unclear.
Return ONLY JSON: {"results":[{"i":0,"label":"<one label>"}, ...]} with exactly one entry per item.

Items:
"""

SAME_PROMPT = """Our website lists armed conflicts, one entry each. War WATCH (Geneva Academy) lists legal "situations".
For each item decide whether the War WATCH situation is part of the SAME real-world conflict as ONE of our candidate
entries. Require evidence of the same dispute, opposing parties and historical continuity.
A related front, a common source page or a shared armed group alone is insufficient.
An escalation or a change of legal classification alone does not create a new identity.
Two different wars are NOT the same just because they are in one country or share one state.
Answer with the candidate id, or "none" when no candidate fits. Use ONLY the facts given; no outside knowledge.
Return ONLY JSON: {"results":[{"i":0,"match":"<candidate id or none>","why":"<max 12 words>"}, ...]} with exactly one
entry per item.

Items:
"""


# --------------------------------------------------------------------------- combining answers (pure)

def combine_kind(rule, a, b):
    """Rule label + two model labels (None = that model gave no usable answer) -> (label | None, how).
    None means: drop the entry, do not guess."""
    present = [x for x in (a, b) if x is not None]
    if not present:
        return rule, "rule"
    if len(present) == 2 and a == b:
        return (None, "models") if a in ("unclear", "other") else (a, "models")
    if rule in present and rule not in ("unclear", "other"):
        return rule, "rule+model"
    return None, "disagree"


def combine_same(a, b):
    """Two answers (candidate id / 'none' / None) -> (answer | None, how).
    'models'   both agree;  'single'  only one model answered;  'disagree' they differ;  'none' nobody answered."""
    if a is not None and b is not None:
        return (a, "models") if a == b else (None, "disagree")
    if a is not None or b is not None:
        return (a if a is not None else b), "single"
    return None, "none"


# --------------------------------------------------------------------------- talking to the models

def _results(res):
    if isinstance(res, dict):
        for k in ("results", "items", "labels"):
            if isinstance(res.get(k), list):
                return res[k]
    return res if isinstance(res, list) else []


def _default_ask(log):
    """-> ask(prompt) -> [(family, result), ...] with one entry per model that answered."""
    os.environ.setdefault("TAVILY_API_KEY", "not-needed")   # the judge searches nothing; the weekly job has no key
    import update                              # lazy: needs the API keys of the daily job in the environment

    def ask(prompt):
        taken, out = set(), []
        for role in ("A", "B"):
            try:
                res, src = update.run_researcher(role, prompt, taken)
                out.append((update.FAMILY.get(src, src), res))
            except Exception as e:
                log(f"  judge {role}: no model answered ({str(e)[:140]})")
        return out
    return ask


class Rounds:
    """Budget + pacing shared by one judge."""
    def __init__(self, ask, max_rounds=MAX_ROUNDS, pause=PAUSE_S, sleep=time.sleep, log=print):
        self.ask, self.max_rounds, self.pause, self.sleep, self.log = ask, max_rounds, pause, sleep, log
        self.used = 0
        self.failed = 0

    def round(self, prompt):
        if self.used >= self.max_rounds:
            return None
        if self.used:
            self.sleep(self.pause)
        self.used += 1
        try:
            got = self.ask(prompt)
        except Exception as e:
            self.log(f"  judge round failed ({str(e)[:140]})")
            got = []
        if not got:
            self.failed += 1
        return got


def _per_item(got, n, key, allowed):
    """Two model answers for one batch -> [(answerA, answerB)] per item index (None where unusable). `allowed(i, v)`
    says whether value v is a valid answer for item i. Answers from the same family would not be independent, so
    the second one of a family is ignored."""
    ans = [[None, None] for _ in range(n)]
    seen = set()
    slot = 0
    for fam, res in got or []:
        if fam in seen or slot > 1:
            continue
        seen.add(fam)
        for r in _results(res):
            if not isinstance(r, dict) or not isinstance(r.get("i"), int) or not 0 <= r["i"] < n:
                continue
            v = r.get(key)
            v = v.strip() if isinstance(v, str) else None
            if v is not None and allowed(r["i"], v):
                ans[r["i"]][slot] = v
        slot += 1
    return [tuple(x) for x in ans]


def kind_judge(log=print, ask=None, max_rounds=MAX_ROUNDS, pause=PAUSE_S, sleep=time.sleep):
    """-> judge(items) -> [(label | None, how)], the contract warwatch_timeline.build_timeline expects.
    items: [{'i', 'date', 'precision', 'quote', 'rule'}]. The keyword rule is the third voice (see combine_kind)."""
    rounds = Rounds(ask or _default_ask(log), max_rounds, pause, sleep, log)

    def judge(items):
        out = []
        for s in range(0, len(items), BATCH):
            chunk = items[s:s + BATCH]
            payload = [{"i": j, "date": it["date"], "precision": it["precision"], "statement": it["quote"][:300]}
                       for j, it in enumerate(chunk)]
            got = rounds.round(KIND_PROMPT + json.dumps(payload, ensure_ascii=False, indent=1))
            pairs = _per_item(got, len(chunk), "label", lambda i, v: v in KIND_LABELS) if got else [(None, None)] * len(chunk)
            for it, (a, b) in zip(chunk, pairs):
                out.append(combine_kind(it["rule"], a, b))
        if rounds.failed:
            log(f"  kind judge: {rounds.failed} round(s) without any model answer (their entries kept the rule label)")
        if rounds.used >= rounds.max_rounds and len(items) > rounds.used * BATCH:
            log(f"  kind judge: budget of {rounds.max_rounds} rounds reached; later entries kept the rule label")
        return out
    return judge


def same_conflict_judge(log=print, ask=None, max_rounds=MAX_ROUNDS, pause=PAUSE_S, sleep=time.sleep):
    """-> judge(items) -> [(candidate id | 'none' | None, how)].
    items: [{'ww': {...situation facts...}, 'candidates': [{'id', ...facts...}]}]. The id must be one of the
    item's candidates; anything else counts as no answer."""
    rounds = Rounds(ask or _default_ask(log), max_rounds, pause, sleep, log)

    def judge(items):
        out = []
        for s in range(0, len(items), BATCH // 2 or 1):
            chunk = items[s:s + (BATCH // 2 or 1)]
            payload = [{"i": j, "war_watch_situation": it["ww"], "our_candidates": it["candidates"]} for j, it in enumerate(chunk)]
            got = rounds.round(SAME_PROMPT + json.dumps(payload, ensure_ascii=False, indent=1))
            if not got:
                out += [(None, "none")] * len(chunk)
                continue
            ids = [{str(c["id"]) for c in it["candidates"]} | {"none"} for it in chunk]
            pairs = _per_item(got, len(chunk), "match", lambda i, v: v in ids[i])
            for a, b in pairs:
                out.append(combine_same(a, b))
        return out
    return judge
