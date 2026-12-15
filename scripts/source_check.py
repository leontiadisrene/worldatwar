"""Which allow-listed domains does Tavily actually return articles for?

Costs 1 Tavily credit per domain checked (Tier 1 only = 11 credits). Reads nothing from, and writes nothing to, the
repository's data. Run it from the Actions tab ("Source coverage check").

For each domain it runs ONE basic search restricted to that domain alone, for the last week, and prints how many
articles came back, the newest date and a sample headline. A domain with 0 results is one Tavily cannot (or does not)
serve, however high we rank it: it can never lift a conflict's confidence."""
import os
import sys

REAL_KEY = os.environ.get("TAVILY_API_KEY", "")
os.environ.setdefault("TAVILY_API_KEY", "x")
os.environ.setdefault("GROQ_API_KEY", "x")       # update.py insists on keys at import; none of them is used here
os.environ.setdefault("CF_ACCOUNT_ID", "x")
os.environ.setdefault("CF_API_TOKEN", "x")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import requests  # noqa: E402
import update    # noqa: E402

QUERY = "war attack military strikes ceasefire"


def probe(domain, key):
    r = requests.post("https://api.tavily.com/search", json={
        "api_key": key, "query": QUERY, "search_depth": "basic", "max_results": 10,
        "time_range": "week", "include_domains": [domain], "include_published_date": True}, timeout=60)
    r.raise_for_status()
    return r.json().get("results", [])


def main(which):
    key = REAL_KEY
    if not key:
        sys.exit("TAVILY_API_KEY is not set")
    tiers = {"1": [update.TIER_1_DOMAINS], "2": [update.TIER_2_DOMAINS], "3": [update.TIER_3_DOMAINS],
             "all": [update.TIER_1_DOMAINS, update.TIER_2_DOMAINS, update.TIER_3_DOMAINS]}[which]
    names = {id(update.TIER_1_DOMAINS): 1, id(update.TIER_2_DOMAINS): 2, id(update.TIER_3_DOMAINS): 3}
    rows, dead = [], []
    for group in tiers:
        for d in group:
            try:
                res = probe(d, key)
            except Exception as e:
                rows.append((names[id(group)], d, "ERROR", str(e)[:60], ""))
                continue
            dates = sorted(str(x.get("published_date") or "")[:10] for x in res if x.get("published_date"))
            rows.append((names[id(group)], d, len(res), dates[-1] if dates else "-", (res[0].get("title") or "")[:60] if res else ""))
            if not res:
                dead.append(d)
    print(f"{'tier':<5}{'domain':<30}{'articles':<10}{'newest':<12}sample headline")
    for t, d, n, newest, title in rows:
        print(f"{t:<5}{d:<30}{str(n):<10}{newest:<12}{title}")
    print(f"\nCredits used: {len(rows)}")
    print("Returned NOTHING this week: " + (", ".join(dead) if dead else "none"))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "1")
