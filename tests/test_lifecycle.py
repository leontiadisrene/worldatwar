"""Offline cross-layer regressions. Node runs the functions shipped in index.html."""
import copy
import json
from datetime import date
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import warwatch as w
import warwatch_import as imp
import warwatch_timeline as tl

TODAY = date(2026, 12, 19)


def visual(entries, history=()):
    page = (ROOT / "index.html").read_text(encoding="utf-8")
    js = page[page.index("  var CONFLICTS ="):page.index("  var GEMINI_KEY_STORAGE")]
    js += page[page.index("  var MF_GROUPS"):page.index("  function mfGroupFn")]
    js += """
const [rows,history,today] = JSON.parse(require('fs').readFileSync(0,'utf8'));
console.log(JSON.stringify(rows.map(c=>{
  CONFLICTS=[c];
  let s=STATES[c.id]=visualState(c,new Date(today),history);
  DORMANT[c.id]=s.ended;
  return {...s, radius:dotRadius(c),fill:pillColours(c).bg,label:stateLabel(c),
          calendar:historyColours({conflict_id:c.id}).bg,
          filters:MF_GROUPS.filter(group=>group[2](c)).map(group=>group[0])};
})));
"""
    return json.loads(subprocess.check_output(["node", "-e", js], text=True,
                      input=json.dumps([entries, history, TODAY.isoformat()])))


def fixture(states, members=None, live=False, tier="flash"):
    rows = []
    for i, status in enumerate(states):
        rows.append(w.norm_conflict({"id": str(i+1), "title": f"State vs Group {i+1}",
                    "types": ["niac"], "state_parties": ["State"], "non_state_parties": [f"Group {i+1}"],
                    "is_ended": {"ongoing": False, "ended": True, "undated": True}.get(status),
                    "status_end_label": f"Ended March {2020+i%5}" if status == "ended" else ""}))
    version = {"id": "v", "title": "Situation", "url": "https://warwatch.ch/situations/example/",
               "conflicts": rows, "page": {"updated": "2026-01-02"}}
    lin = {"key": "L", "latest": "v", "title": "Situation", "countries": ["001", "002"],
           "versions": {"v": version}, "timeline": tl.build_timeline([], [version], TODAY), "events": []}
    world = {"meta": {"retrieved": str(TODAY)}, "lineages": {"L": lin}}
    entry = {"id": "a", "name": "Entry", "live": live, "tier": tier, "who": "State vs Group 1"}
    rule = {"lineages": ["L"]}
    if members is not None:
        rule["members"] = {"L": members}
    return entry, world, rule


def reference(entry, world, rule):
    return dict(entry, reference=w.build_reference(entry, world, rule, TODAY))


class Lifecycle(unittest.TestCase):
    def test_matrix(self):
        cases = [
            (["ongoing"], "ongoing"), (["ongoing", "ongoing"], "ongoing"),
            (["ended", "ended"], "ended"), (["ended", "ongoing"], "ongoing"),
            (["ended", "unknown"], "unknown"), (["ended", "undated"], "unknown"),
            (["undated"], "unknown"), (["unknown"], "unknown"), (["ended"], "ended"),
            (["ended"] * 9 + ["ongoing"], "ongoing"),
        ]
        rows, expected = [], []
        for statuses, result in cases:
            for tier in ("war", "flash", "watch"):
                for live in (True, False):
                    ids = [str(i+1) for i in range(len(statuses))]
                    c = reference(*fixture(statuses, ids, live, tier))
                    ref = c["reference"]
                    self.assertEqual(ref["status"], result)
                    self.assertEqual(set(ref["scope"]), {"L/" + k for k in ids})
                    self.assertEqual([x["status"] for x in ref["conflicts"]],
                                     ["unknown" if x == "undated" else x for x in statuses])
                    self.assertEqual({e["owner"] for e in ref["timeline"]},
                                     {"L/" + i for i, st in zip(ids, statuses) if st == "ended"})
                    for i, row in enumerate(ref["conflicts"]):
                        self.assertEqual(row["end"], f"Ended March {2020+i%5}" if statuses[i] == "ended" else "")
                    rows.append(c)
                    expected.append(result)
        for c, result, state in zip(rows, expected, visual(rows)):
            self.assertEqual(state["tier"], c["tier"])
            self.assertEqual(state["status"], result)
            self.assertEqual(state["dashed"], not c["live"])
            self.assertEqual(state["calendar"], state["fill"])
            self.assertEqual("ref" in state["filters"], not c["live"])
            self.assertEqual("ended" in state["filters"], result == "ended")
            if result == "ended":
                self.assertIn("2021-03" if len(c["reference"]["scope"]) > 1 else "2020-03", state["label"])
                self.assertEqual((state["fill"], state["radius"]), ("#14305C", 3.5))
            else:
                self.assertEqual(state["fill"], {"war": "#B23A2E", "flash": "#C97A3D", "watch": "#C9A227"}[c["tier"]])

    def test_shared_situation_history_and_renewal(self):
        a, world, rule = fixture(["ended", "ended"], ["1"])
        b = dict(a, id="b", name="Second", live=True)
        other = {"lineages": ["L"], "members": {"L": ["2"]}}
        lin = world["lineages"]["L"]
        for i in ("1", "2"):
            lin["events"].append({"date": "2019-01-02", "source_id": i, "text": "The same description."})
        lin["timeline"].append({"date": "2026-01-01", "precision": "day", "kind": "ceasefire",
                                "basis": "text", "quote": "Ceasefire took effect", "source_id": "2"})
        cfg = {"conflicts": {"a": rule, "b": other}}
        events, stats = w.apply([a, b], [], TODAY, ww=world, cfg=cfg)
        self.assertTrue(stats["loaded"])
        self.assertEqual({(e["conflict_id"], e["owner"]) for e in events}, {("a","L/1"), ("b","L/2")})
        self.assertNotIn("ceasefire", [e["kind"] for e in a["reference"]["timeline"]])
        self.assertEqual(events, w.apply([a, b], events, TODAY, ww=world, cfg=cfg)[0])
        events.append({"owner": "L/1", "conflict_id": "a", "date": "2026-01-01", "verified_hostilities": True})
        self.assertEqual([x["status"] for x in visual([a,b], events)], ["renewed", "ended"])
        self.assertEqual(a["reference"]["status"], "ended")  # legal finding remains available
        self.assertEqual(visual([reference(*fixture(["ended", "ended"]))],
                         [dict(events[-1], date="2020-08-01")])[0]["status"], "renewed")

    def test_legacy_and_conflicting_evidence(self):
        timeline = [{"kind": "escalation", "date": "2010-01-01"}, {"kind": "end", "date": "2020-01-01"}]
        c = {"id": "x", "tier": "watch", "reference": {"status": "ended", "timeline": timeline}}
        cases = [c, dict(c, ended="2020-01")]
        for end in ("", "unknown", "2026-02-31", "2030-01", "since March 2020", "2022"):
            cases.append(dict(c, reference=dict(c["reference"], conflicts=[{"status":"ended", "end":end}])))
        cases.append(dict(c, ended="2019-01", reference={"conflicts":[{"status":"ongoing","end":"2020-01"}]}))
        self.assertTrue(all(not s["ended"] for s in visual(cases)))
        self.assertTrue(visual([{"id":"x","tier":"watch","ended":"March 2020"}])[0]["ended"])

    def test_missing_page_and_member_keep_prior_evidence(self):
        a, world, rule = fixture(["ended", "ongoing"], ["1", "2"])
        a = reference(a, world, rule)
        saved = copy.deepcopy(a["reference"]["conflicts"])
        world["lineages"]["L"]["versions"]["v"]["conflicts"].pop()
        h = [{"id":"old","source":"warwatch","date":"2019-01-01","conflict":"Entry","url":"kept"}]
        after, _ = w.apply([a], h, TODAY, ww=world, cfg={"conflicts":{"a":rule}})
        self.assertEqual(a["reference"]["conflicts"], saved)
        self.assertTrue(a["reference"]["incomplete"])
        self.assertEqual(after[0]["url"], "kept")
        self.assertFalse(visual([a])[0]["ended"])
        self.assertIsNone(imp.months_since_end(fixture(["ended","undated"])[1]["lineages"]["L"], TODAY))

    def test_same_id_reclassification_and_escalation(self):
        a, world, rule = fixture(["ongoing"])
        lin = world["lineages"]["L"]
        v = lin["versions"]["v"]
        old = copy.deepcopy(v)
        old["conflicts"][0].update(title="Earlier name", types=[tl.IAC])
        v["updated"] = "2024-01-01"
        lin["timeline"] = tl.version_diff_entries([old, v]) + [
            {"source_id":"1", "kind":"escalation", "date":"2024-02-01", "basis":"text", "quote":"Escalated"}]
        ref = reference(a, world, rule)["reference"]
        self.assertEqual([e["owner"] for e in ref["timeline"]], ["L/1","L/1"])
        self.assertEqual(ref["scope"], ["L/1"])
        self.assertEqual(ref["status"], "ongoing")

    def test_actual_india_yemen(self):
        # Freeze the audited source so a later genuine change cannot break CI.
        snapshot = json.loads((ROOT / "tests/fixtures/lifecycle.json").read_text(encoding="utf-8"))
        entries, ww, cfg = snapshot["entries"], snapshot["warwatch"], snapshot["rules"]
        cases = []
        for cid in ("ww_india", "ww_yemen"):
            c = next(x for x in entries if x["id"] == cid)
            rule = cfg[cid]
            lin, = w.matching_lineages(rule, ww)
            raw = w.latest_version(lin)["conflicts"]
            obj = reference(c, ww, rule)
            cases.append(obj)
            ref = obj["reference"]
            self.assertEqual(len(raw), len(ref["conflicts"]))
            for row, source in zip(ref["conflicts"], raw):
                self.assertEqual(row["end"], source["end_label"])
                self.assertEqual(row["state_parties"], source["state_parties"])
                self.assertEqual(row["non_state_parties"], source["non_state_parties"])
            if cid == "ww_india":
                self.assertTrue(any("Manipur" in e["quote"] for e in ref["review"]))
                self.assertFalse(any("Manipur" in e["quote"] for e in ref["timeline"]))
                self.assertTrue(all(r["ended"] and r["end_label"] for r in raw))
            else:
                self.assertGreater(len(raw), 1)
                self.assertTrue(any(r["ended"] is False for r in raw))
                self.assertTrue(all(e["owner"] in ref["scope"] for e in ref["timeline"]))
        india, yemen = visual(cases)
        self.assertTrue(india["dashed"] and yemen["dashed"])
        self.assertTrue(india["ended"])
        self.assertEqual(yemen["status"], "ongoing")

    def test_undated_page_is_distinct_from_missing_page(self):
        c, ww, rule = fixture(["ended"])
        version = w.latest_version(ww["lineages"]["L"])
        version["page"] = {"updated": None, "title": "Page text has no review date"}
        self.assertEqual(reference(c, ww, rule)["reference"]["status"], "ended")
        version["page"] = None
        self.assertEqual(reference(c, ww, rule)["reference"]["status"], "unknown")

    def test_reviewed_event_cannot_cross_membership_or_survive_changed_quote(self):
        c, ww, rule = fixture(["ended", "ongoing"], ["1"])
        lin = ww["lineages"]["L"]
        e = {"date":"2026-01-01", "kind":"escalation", "quote":"Unclear parties", "basis":"text", "verified":"models"}
        lin["timeline"].append(e)
        key = w.lc.event_key(lin, e)
        rule["event_owners"] = {key:"L/2"}
        self.assertEqual(visual([reference(c, ww, rule)])[0]["status"], "ended")
        rule["event_owners"][key] = "L/1"
        self.assertEqual(visual([reference(c, ww, rule)])[0]["status"], "renewed")
        e["quote"] = "Different evidence"
        result = reference(c, ww, rule)
        self.assertEqual(result["reference"]["review"][0]["quote"], e["quote"])
        self.assertEqual(visual([result])[0]["status"], "ended")

    def test_isolated_duplicate_and_ambiguous_decisions(self):
        candidate = {"id":"a","name":"A","very":False,"strong":False,"point":True,"hits":[]}
        for how in ("none","single","models","disagree"):
            self.assertEqual(imp.decide([candidate], "a", how)[0], "review")
        strong = dict(candidate, very=True, strong=True, hits=["A","B"])
        self.assertEqual(imp.decide([strong,dict(strong,id="b")], "a", "models")[0], "review")
        self.assertEqual(imp.decide([strong], "a", "models")[:2], ("link","a"))

    def test_same_month_different_owners_and_conflicting_flags(self):
        c, ww, rule = fixture(["ended", "ended"])
        lin = ww["lineages"]["L"]
        rows = w.latest_version(lin)["conflicts"]
        rows[1]["end_label"] = rows[0]["end_label"]
        events = tl.build_timeline([], [w.latest_version(lin)], TODAY)
        self.assertEqual({e["source_id"] for e in events}, {"1", "2"})
        rows[1]["ended"] = False
        ref = reference(c, ww, rule)["reference"]
        self.assertEqual(ref["status"], "ongoing")
        self.assertTrue(ref["conflicts"][1]["review"])

    def test_country_and_slug_cannot_erase_distinct_lineages(self):
        variants = {k: {"slug":"same", "lineage":k, "countries":["001"], "conflicts":[{"id":k}]}
                    for k in ("110","220")}
        self.assertEqual(set(w.group_lineages(variants)), set(variants))
