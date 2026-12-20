"""Read-only inventory of legacy associations. Run from the repository root."""
import argparse
import copy
import json
import subprocess
from collections import defaultdict
from datetime import date
from pathlib import Path
import warwatch as w


def presentation(html, entries, history, today):
    """Run the actual pure state functions from a trusted checkout, offline."""
    page = Path(html).read_text(encoding="utf-8")
    source = page[page.index("  var CONFLICTS ="):page.index("  var GEMINI_KEY_STORAGE")]
    source += """
    const [entries, history, day] = JSON.parse(require("fs").readFileSync(0, "utf8"));
    const today = new Date(day);
    console.log(JSON.stringify(entries.map(c => {
      const current = typeof visualState === "function";
      const s = current ? visualState(c, today, history) : {ended:dormantInfo(c, today)};
      DORMANT[c.id] = s.ended;
      return {id:c.id, blue:!!s.ended, fill:pillColours(c).bg,
              dashed:current ? s.dashed : c.live === false && !s.ended,
              status:s.status, reason:s.ended && s.ended.why};
    })));
    """
    return json.loads(subprocess.check_output(["node", "-e", source], text=True,
                      input=json.dumps([entries, history, today.isoformat()])))


def audit(today, baseline="index.html"):
    def read(path):
        return json.loads(Path(path + ".json").read_text(encoding="utf-8"))

    entries, history, ww, rules = map(read, ("data/conflicts", "data/history", "data/warwatch", "config/warwatch_map"))
    out = defaultdict(list)
    for category in ("unsupported_end", "possible_foreign_end", "fill_review", "missing_dash",
                     "mixed_situations", "unconfirmed_timeline", "scope_review"):
        out[category] = []
    owners, names = defaultdict(set), defaultdict(set)
    rows = 0
    for key, lin in ww["lineages"].items():
        parts = w.latest_version(lin)["conflicts"]
        rows += len(parts)
        for x in parts:
            names[w.norm_text(x["title"])].add(key + "/" + x["id"])
            if x["ended"] and not w.lc.boundary(x["end_label"], today):
                out["unsupported_end"].append([key, x["id"], x["end_label"]])
        for i, e in enumerate(lin["timeline"]):
            matches = [p for p in parts if p["title"] and e.get("basis") == "data"
                       and e["quote"] == p["title"] + ": " + p["end_label"]]
            if len(matches) != 1 and not e.get("source_id"):
                event = {"lineage":key, "index":i, "kind":e["kind"], "date":e["date"], "quote":e["quote"],
                         "heading":e.get("heading"), "event_key":w.lc.event_key(lin, e),
                         "url":w.latest_version(lin).get("url")}
                out["unconfirmed_timeline"].append(event)
                if e["kind"] in ("end", "occupation_end"):
                    out["possible_foreign_end"].append(event)
    for c in entries:
        cid = c["id"]
        ref = c.get("reference") or {}
        rule = rules["conflicts"].get(cid, {})
        lins = w.matching_lineages(rule, ww)
        parts = [x for l in lins for x in w.latest_version(l)["conflicts"] if not x["future"]]
        for l in lins:
            owners[l["key"]].add(cid)
        subs = ref.get("conflicts", [])
        own = [x for x in subs if not x.get("separate")]
        states = {w.lc.legal(x, today) for x in parts}
        if len(states) > 1:
            out["mixed_situations"].append([cid, [[x["id"], x["title"], x["ended"]] for x in parts]])
        if len(parts) != len(subs) or any(x.get("separate") for x in subs):
            out["scope_review"].append([cid, len(parts), len(subs), len(own)])
        if ref.get("status") == "ended" and (not own or any(not w.lc.boundary(x.get("end"), today) for x in own)):
            out["unsupported_end"].append(cid)
        for x in own:
            if x.get("end") and len([p for p in parts if p["title"] == x["title"] and p["ended"]
                                     and p["end_label"] == x["end"]]) != 1:
                out["possible_foreign_end"].append([cid, x["title"], x["end"]])
        for e in ref.get("timeline", []):
            if not any((e["date"], e.get("quote")) == (t["date"], t.get("quote"))
                       for l in lins for t in l["timeline"]):
                out["reference_only_evidence"].append([cid, e])
    preview = copy.deepcopy(entries)
    staged, stats = w.apply(preview, history, today, ww=ww, cfg=rules, log=lambda _: None)
    if not stats["loaded"]:
        raise RuntimeError("could not normalize this snapshot")
    old = presentation(baseline, entries, history, today)
    new = presentation("index.html", preview, staged, today)
    for c, before, after in zip(preview, old, new):
        cid = c["id"]
        ref = c.get("reference") or {}
        if before["blue"] != after["blue"]:
            out["fill_review"].append(cid)
        if after["dashed"] and not before["dashed"]:
            out["missing_dash"].append(cid)
        if ref.get("incomplete"):
            out["unresolved_scope"].append([cid, ref.get("unresolved_lineages")])
        if after["status"] in ("review", "renewed"):
            out["post_end_activity"].append([cid, (c.get("escalation") or {}).get("evidence", {}).get("last_violent")])
        for e in ref.get("review", []):
            out["pending_after_normalization"].append([cid, e.get("event_key"), e["date"], e.get("quote")])
    out["stored_post_end_activity"] = [[c["id"], (c.get("escalation") or {}).get("evidence", {}).get("last_violent")]
                                        for c, state in zip(entries, old)
                                        if (c.get("reference") or {}).get("status") == "ended" and not state["blue"]
                                        and (c.get("escalation") or {}).get("evidence", {}).get("last_violent")]
    out["shared_lineages"] = [[k, sorted(v)] for k, v in owners.items() if len(v) > 1]
    out["duplicate_title_candidates"] = [[k, sorted(v)] for k, v in names.items() if len(v) > 1]
    out["unscoped_history"] = [e["id"] for e in history if e.get("source") == "warwatch" and not e.get("owner")]
    return {"as_of": str(today), "entries": len(entries), "history": len(history), "situations": len(ww["lineages"]),
            "latest_rows": rows, "versions": sum(len(l["versions"]) for l in ww["lineages"].values()),
            "timeline_items": sum(len(l["timeline"]) for l in ww["lineages"].values()),
            "markers": [{"before":a, "preview":b} for a,b in zip(old,new)], "counts": {k: len(v) for k, v in out.items()}, "findings": out}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", default="index.html", help="trusted pre-patch index.html for marker comparison")
    parser.add_argument("--as-of", type=date.fromisoformat, default=date.today())
    args = parser.parse_args()
    print(json.dumps(audit(args.as_of, args.baseline), ensure_ascii=False, indent=2))
