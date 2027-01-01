"""What kind of event is this?  Free, rule-based: no search credits and no AI calls.

  fighting  - armed violence. The ONLY kind that counts toward scores and death figures.
  military  - ceasefires, drills, deployments, standoffs, displacement. Shown, never counted.
  politics  - diplomacy, statements, courts, elections, sanctions, economy. Shown behind the "Politics" button.
  unrelated - weather, natural disasters, disease, traffic accidents, sport. Not shown.

When a rule is unsure it chooses 'politics' (still visible, never counted), never 'unrelated'.
"""
import re
from datetime import date

_DASH = re.compile("[\u2010-\u2015]")
_NUMW = r"(?:\d[\d,]*|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|dozens|scores|hundreds)"


def _r(p):
    return re.compile(p, re.I)


UNRELATED = _r(r"\b(?:avalanches?|snow(?:fall|storm)?|flood(?:s|ed|ing)?|earthquakes?|landslides?|cyclone|hurricane|typhoon|"
               r"(?:tropical |snow|sand|rain|winter )storms?|storm (?:kills?|hits?|batters?|in|damages?)|wildfires?|heatwave|ebola|cholera|measles|mpox|epidemic|outbreak of (?:disease|fever)|"
               r"(?:road|traffic|bus|train) (?:accident|crash)|flights? cancel\w*|ski resort|tourism|"
               r"gather(?:s|ed)? for christmas|film festival|football|cricket|olympics?)\b")
WEAPON = _r(r"\b(?:air ?strikes?|drones?|missiles?|rockets?|shell(?:s|ed|ing)|bomb\w*|gunfire|gunmen|militants?|rebels?|"
            r"ambush\w*|clash\w*|attack\w*|fighting|offensive|troops|soldiers?|military strike)\b")
STRONG = _r(r"(?:\b(?:strikes?|attacks?|shelling|gunfire|raids?|fire|bombings?|blasts?)\b.{0,30}?\bkill(?:s|ed)?\b)|"
            r"(?:\bkill(?:s|ed)? (?:at least |up to |over |more than )?" + _NUMW + r"\b)|"
            r"(?:\b(?:air ?strikes?|drone strikes?|missile strikes?|missile attacks?|drone attacks?)\b)|"
            r"(?:\b(?:says?|said) (?:it|they) (?:hit|struck|shot|attacked|killed)\b)|"
            r"(?:\b" + _NUMW + r" (?:[\w'-]+ ){0,2}?(?:were |was )?killed\b)|"
            r"(?:\b(?:missiles?|drones?|rockets?) hits?\b)|"
            r"(?:\bdeath toll\b.{0,40}\b(?:strikes?|attacks?|raids?|bombings?|shelling)\b)|"
            r"(?:\b(?:strikes?|attacks?|raids?|bombings?|shelling)\b.{0,60}\bdeath toll\b)|"
            r"(?:\b(?:gangs?|gunmen|militants|rebels|jihadists|insurgents)\b.{0,80}?\b(?:dead|killed|kills?)\b)")
# A title led by one of these is about words, courts or diplomacy, even when it mentions violence.
TALK = _r(r"\b(?:says?|said|warns?|warned|warning|vows?|urges?|calls? (?:for|on)|accus\w+|condemn\w*|complain\w*|threaten\w*|"
          r"den(?:y|ies|ied)|talks?|summit|meets?|meeting|visit\w*|statement|remarks|comment\w*|election\w*|vote[sd]?|"
          r"veto\w*|parliament|sanction\w*|court|warrants?|convict\w*|trial|charges|sentenc\w*|pardon\w*|amnesty|"
          r"mandate|resolution|protests?|concern|rift|diplomat\w*|summon\w*|investigat\w*|probe|survey|poll|endors\w*|"
          r"tariff\w*|oil|gas|coal|gold|econom\w*|markets?|investors?|strategy|budget|spending|plans?|diplomacy|interview|"
          r"address\w*|briefing|council|arrives?|inspects?|extends?|adopts?|approves?|traffick\w*|migrants?)\b")
FIGHT = _r(r"\b(?:strikes?|struck|attack\w*|shell(?:s|ed|ing)|bombard\w*|bomb(?:s|ed|ing|ings)?|gunfire|shoot(?:ing|s)|"
           r"kill(?:s|ed|ing|ings)?|clash\w*|skirmish\w*|fighting|offensive|counter-?attack\w*|ambush\w*|raids?|"
           r"massacre\w*|barrage|assault\w*|repel\w*|shot down|explosion|assassinat\w*|seizes?|seized|captur\w*|"
           r"advances?|hit by mines|tankers? hit|downed|downs (?:\w+ ){0,2}(?:drones?|jets?|missiles?|aircraft)|"
           r"erupts?|hostilities|exchanges? of fire|overr[au]n\w*|gunned down|"
           r"(?:militants|rebels|jihadists|gangs|gunmen|troops|soldiers|forces) (?:[\w-]+ )?storm\w*)\b")
CEASE = _r(r"\b(?:cease-?fire|truce|peace (?:deal|agreement|accord))\b")
MILITARY = _r(r"\b(?:cease-?fire|truce|peace (?:deal|agreement|accord)|drills?|exercises?|manoeuvres|maneuvers|patrols?|"
              r"deploy\w*|reinforce\w*|troops?|warships?|carrier|navy|naval|military|army|fighter jets?|missiles?|nuclear|"
              r"water[- ]cannon|coast ?guard|maritime|border|blockade|build-?up|displac\w*|refugees?|flee\w*|fled|"
              r"prisoners?|hostages?|kidnap\w*|abduct\w*|rescu\w*|peacekeep\w*|defen[cs]e|withdraw\w*|drives? away|"
              r"expels?|intercepts?|vessels?|airspace|jets|icbm|ballistic)\b")
# Narrower list for a title that says nothing by itself: "Mali's military government" must not make a story military.
MILITARY_BODY = _r(r"\b(?:cease-?fire|truce|drills?|exercises?|deploy\w*|reinforce\w*|troops|warships?|patrols?|displac\w*|"
                   r"refugees?|prisoner (?:swap|exchange)|kidnap\w*|abduct\w*|blockade|missile (?:test|launch))\b")
# Things a military visibly does; these stay military even when the title also reports a warning.
ACTION = _r(r"water[- ]cannon|\b(?:launch\w*|conducts?)\b.{0,40}?\b(?:operation|drills?|exercises?|missiles?|patrols?|icbm)\b")


# Violence that is only feared, planned or talked about: it has not happened.
SPECULATIVE = _r(r"\b(?:fears? of|threat of|possible|potential|weigh\w*|consider\w*|planning|prepar\w+ for|braces? for|could|might)\b"
                 r".{0,30}\b(?:strikes?|attacks?|offensive|invasion|war|military action)\b")
OPINION = _r(r"^(?:why|how|what|what's|opinion|analysis|explainer)\b|\bshould\b|\?\s*$")
# A strike by workers, or a shooting that is a crime: not the war.
CIVIL = _r(r"\b(?:teachers?|workers?|doctors?|nurses?|unions?|pilots?|hunger|public sector)\b.{0,20}\bstrikes?\b|\bon strike\b|"
           r"\bstrikes? (?:over pay|action|ballot)\b|\bmass shooting\b|"
           r"\bshooting (?:at|in) (?:a |an |the )?(?:[\w-]+ ){0,3}?(?:school|temple|church|mall|nightclub|university|campus|store|supermarket|gurdwara)\b")


# Political unrest (protests, stones at a campaign) is part of the political situation, not of an armed conflict.
UNREST = _r(r"\b(?:protest(?:er)?s?|demonstrators?|rally|supporters)\b.{0,40}\b(?:clash\w*|attack\w*|scuffl\w*)\b|"
            r"\b(?:clash\w*|scuffl\w*)\b.{0,40}\b(?:protest(?:er)?s?|demonstrators?)\b|"
            r"\bstones? (?:were )?(?:thrown|hurled)\b")
ARMED = _r(r"\b(?:kill\w*|dead|deaths?|gunfire|gunmen|shot|shoot\w*|open(?:ed)? fire|bomb\w*|air ?strikes?|missiles?|"
           r"drones?|troops|militants|rebels|jihadists|insurgents)\b")


def clean(text):
    return _DASH.sub("-", str(text or ""))


def kind(title, description=""):
    t, d = clean(title), clean(description)
    if UNRELATED.search(t) and not WEAPON.search(t + " " + d):
        return "politics" if TALK.search(t) else "unrelated"
    if UNRELATED.search(t) and re.search(r"\b(?:avalanche|snow\w*|flood\w*|earthquake|landslide|storm)\b", t, re.I) \
            and not FIGHT.search(t.replace("hits", "").replace("hit", "")):
        return "unrelated"          # e.g. "Avalanche hits Army post": the army is there, but nobody attacked it
    if CIVIL.search(t) and not WEAPON.search(t):
        return "unrelated"
    if UNREST.search(f"{t}. {d}") and not ARMED.search(f"{t} {d}"):
        return "politics"
    if STRONG.search(t):
        return "fighting"
    if OPINION.search(t):
        return "politics"
    if SPECULATIVE.search(t):
        return "military" if MILITARY.search(t) else "politics"
    if ACTION.search(t):
        return "military"
    if TALK.search(t):
        return "politics"
    if FIGHT.search(t):
        return "fighting"
    if MILITARY.search(t):
        return "military"
    first = re.split(r"(?<=[.!?])\s+", d)[0]
    if STRONG.search(first) and not CEASE.search(first) and not TALK.search(first):
        return "fighting"
    return "military" if MILITARY_BODY.search(first) and not TALK.search(first) else "politics"


# ---------------------------------------------------------------- the same incident, reported more than once
_COMMON = {"israeli", "israel", "russian", "russia", "ukrainian", "ukraine", "sudanese", "sudan", "palestinian",
           "palestinians", "gaza", "iran", "iranian", "army", "forces", "government", "health", "ministry", "the", "rights",
           "group", "emergency", "lawyers", "south", "north", "east", "west", "central", "military", "drone", "drones",
           "strike", "strikes", "missile", "attack", "attacks", "at", "least", "according", "saturday", "sunday",
           "monday", "tuesday", "wednesday", "thursday", "friday", "december", "january", "civilians", "people"}


def _places(text):
    return {w.lower() for w in re.findall(r"\b[A-Z][a-z'\u2019]{3,}\b", clean(text))} - _COMMON


def _words(text):
    return set(re.findall(r"[a-z0-9]+", clean(text).lower()))


def same_incident(a, b):
    """Two entries of one conflict, at most a day apart, that are very likely the same incident.
    a and b: dicts with 'date', 'title', 'description' and 'deaths' (the number each one states)."""
    if not a.get("deaths") or a.get("deaths") != b.get("deaths"):
        return False
    try:
        if abs((date.fromisoformat(a["date"][:10]) - date.fromisoformat(b["date"][:10])).days) > 1:
            return False
    except (KeyError, ValueError, TypeError):
        return False
    ta, tb = _words(a.get("title")), _words(b.get("title"))
    if ta and tb and len(ta & tb) / len(ta | tb) >= 0.5:
        return True
    return bool(_places(f"{a.get('title')}. {a.get('description')}") & _places(f"{b.get('title')}. {b.get('description')}"))


def tag(history):
    """Store 'kind' on every news event (re-worked each run, so a better rule also fixes old entries).
    War WATCH milestones are legal reference entries and are left alone. -> number of entries changed."""
    changed = 0
    for e in history or []:
        if e.get("source") == "warwatch":
            continue
        k = kind(e.get("title"), e.get("description"))
        if e.get("kind") != k:
            e["kind"] = k
            changed += 1
    return changed
