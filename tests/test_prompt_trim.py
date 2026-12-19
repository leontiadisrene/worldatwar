"""When Groq says "request too large" (its free tier allows about 8,000 tokens per request), the pipeline resends a
slightly shorter prompt instead of dropping to the fallback model. A normal request must be sent exactly as before.
No network, no keys. Run: python -m unittest discover -s tests -v"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "scripts"))
for k in ("TAVILY_API_KEY", "GROQ_API_KEY", "CF_ACCOUNT_ID", "CF_API_TOKEN"):
    os.environ.setdefault(k, "test")
os.environ["CEASEFIRE_FETCH"] = "0"
os.environ["RSS_FEEDS"] = "0"

import update  # noqa: E402

T1 = sorted(update.TIER_1_DOMAINS)[:7]
T3 = sorted(update.TIER_3_DOMAINS)[:14]


def make_results():
    out = []
    for i, d in enumerate(T1):
        out.append({"title": f"Tier one story {i}", "content": ("Fighting reported near the city. " * 20)[:600],
                    "url": f"https://www.{d}/world/story-{i}"})
    for i, d in enumerate(T3):
        out.append({"title": f"Tier three story {i}", "content": ("Locals describe the situation. " * 20)[:600],
                    "url": f"https://www.{d}/news/story-{i}"})
    return out


CONFLICT = {"name": "Iran", "tier": "war"}
RESULTS = make_results()


def build(rs, sn):
    return update.research_prompt(CONFLICT, rs, "- none", {}, "", snippet=sn)


class FakeResponse:
    def __init__(self, status, text="", body=None):
        self.status_code, self.text, self._body = status, text, body
        self.ok = 200 <= status < 300
        self.headers = {}

    def json(self):
        return self._body


def too_large(limit=8000, requested=8774):
    return FakeResponse(413, '{"error":{"message":"Request too large for model `openai/gpt-oss-120b` in organization '
                             '`org_x` service tier `on_demand` on tokens per minute (TPM): Limit %d, Requested %d, '
                             'please reduce your message size and try again."}}' % (limit, requested))


def ok(content='{"current": "x"}'):
    return FakeResponse(200, body={"choices": [{"message": {"content": content}}]})


class PromptTooLargeFromGroq(unittest.TestCase):
    def setUp(self):
        self.saved = update.requests.post

    def tearDown(self):
        update.requests.post = self.saved

    def test_413_reads_the_numbers_from_groqs_message(self):
        update.requests.post = lambda *a, **k: too_large(8000, 8774)
        with self.assertRaises(update.PromptTooLarge) as cm:
            update.groq("openai/gpt-oss-120b", "p", retries=0)
        self.assertEqual((cm.exception.limit, cm.exception.requested, cm.exception.over), (8000, 8774, 774))
        self.assertIn("HTTP 413", str(cm.exception))          # same text the logs showed before

    def test_413_without_numbers_still_raises_the_same_kind(self):
        update.requests.post = lambda *a, **k: FakeResponse(413, "payload too large")
        with self.assertRaises(update.PromptTooLarge) as cm:
            update.groq("m", "p", retries=0)
        self.assertIsNone(cm.exception.over)

    def test_other_client_errors_are_unchanged(self):
        update.requests.post = lambda *a, **k: FakeResponse(400, "bad")
        with self.assertRaises(RuntimeError) as cm:
            update.groq("m", "p", retries=0)
        self.assertNotIsInstance(cm.exception, update.PromptTooLarge)


class Trimming(unittest.TestCase):
    def test_keeps_every_tier_1_and_2_and_only_drops_the_tail(self):
        kept = update.trim_results(RESULTS, 9)
        self.assertEqual(len(kept), 9)
        self.assertTrue(all(r in kept for r in RESULTS[:7]), "all Tier 1 articles stay")
        self.assertEqual(kept, [r for r in RESULTS if r in kept], "original order kept")
        self.assertEqual(update.trim_results(RESULTS, 3), RESULTS[:7], "never below the number of Tier 1/2 articles")
        self.assertEqual(update.trim_results(RESULTS, None), RESULTS)

    def test_snippet_length_is_the_only_thing_that_changes_for_the_default(self):
        full = update.research_prompt(CONFLICT, RESULTS, "- none", {}, "")
        same = update.research_prompt(CONFLICT, RESULTS, "- none", {}, "", snippet=350)
        self.assertEqual(full, same)
        self.assertLess(len(build(RESULTS, 180)), len(full))

    def test_review_prompt_takes_the_same_option(self):
        a = b = {"current": "x"}
        full = update.review_prompt(CONFLICT, RESULTS, a, b, ["f"], "- none", {})
        short = update.review_prompt(CONFLICT, RESULTS, a, b, ["f"], "- none", {}, snippet=180)
        self.assertLess(len(short), len(full))

    def test_small_overage_takes_the_gentlest_step_big_overage_goes_deeper(self):
        shrink = update.make_shrinker(build, RESULTS)
        full = build(RESULTS, 350)
        small, lvl_small = shrink(full, 200, 0)
        big, lvl_big = shrink(full, 1500, 0)
        self.assertEqual(lvl_small, 1)
        self.assertGreater(lvl_big, 1)
        self.assertLess(len(big), len(small))
        # the step is big enough: estimated saving covers the overage with a margin
        self.assertGreaterEqual((len(full) - len(small)) / update.CHARS_PER_TOKEN, 200 * 1.1)
        # titles and links are never cut
        for r in RESULTS[:7]:
            self.assertIn(r["title"], big)
            self.assertIn(r["url"], big)

    def test_unknown_overage_takes_the_first_step(self):
        shrink = update.make_shrinker(build, RESULTS)
        _, lvl = shrink(build(RESULTS, 350), None, 0)
        self.assertEqual(lvl, 1)

    def test_runs_out_of_steps(self):
        shrink = update.make_shrinker(build, RESULTS)
        self.assertIsNone(shrink(build(RESULTS, 350), 5000, len(update.TRIM_LEVELS)))


class GroqFit(unittest.TestCase):
    def setUp(self):
        self.saved = update.requests.post
        self.sent = []
        update.TRIM_STATS["calls"] = 0

    def tearDown(self):
        update.requests.post = self.saved
        update.TRIM_STATS["calls"] = 0

    def script(self, *responses):
        queue = list(responses)

        def post(url, headers=None, json=None, timeout=None):
            self.sent.append(json["messages"][0]["content"])
            return queue.pop(0)
        update.requests.post = post

    def test_a_normal_request_is_sent_exactly_as_built(self):
        full = build(RESULTS, 350)
        self.script(ok())
        out = update.groq_fit("m", full, shrink=update.make_shrinker(build, RESULTS), max_tokens=900)
        self.assertEqual(out, {"current": "x"})
        self.assertEqual(self.sent, [full])
        self.assertEqual(update.TRIM_STATS["calls"], 0)

    def test_too_large_is_resent_shorter_and_succeeds(self):
        full = build(RESULTS, 350)
        self.script(too_large(8000, 8774), ok())
        out = update.groq_fit("m", full, shrink=update.make_shrinker(build, RESULTS), max_tokens=2500, retries=0)
        self.assertEqual(out, {"current": "x"})
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[0], full)
        self.assertLess(len(self.sent[1]), len(self.sent[0]))
        self.assertEqual(update.TRIM_STATS["calls"], 1)

    def test_still_too_large_goes_one_step_deeper_then_gives_up(self):
        full = build(RESULTS, 350)
        self.script(*[too_large(8000, 9500)] * 6)
        with self.assertRaises(update.PromptTooLarge):
            update.groq_fit("m", full, shrink=update.make_shrinker(build, RESULTS), max_tokens=2500, retries=0)
        sizes = [len(p) for p in self.sent]
        self.assertEqual(sizes, sorted(sizes, reverse=True))
        self.assertLessEqual(len(self.sent), len(update.TRIM_LEVELS) + 1)

    def test_without_a_shrinker_it_fails_as_before(self):
        self.script(too_large())
        with self.assertRaises(update.PromptTooLarge):
            update.groq_fit("m", "prompt", max_tokens=900, retries=0)
        self.assertEqual(len(self.sent), 1)

    def test_fallback_to_gemini_still_happens_when_trimming_cannot_help(self):
        saved = update.gemini_chain
        update.gemini_chain = lambda p, max_tokens=900, json_mode=True: {"current": "gemini"}
        try:
            self.script(*[too_large(8000, 20000)] * 6)
            res, src = update.groq_with_fallback_src("m", build(RESULTS, 350), max_tokens=900,
                                                     shrink=update.make_shrinker(build, RESULTS))
        finally:
            update.gemini_chain = saved
        self.assertEqual((res, src), ({"current": "gemini"}, "gemini"))

    def test_the_referee_path_trims_too(self):
        full = build(RESULTS, 350)
        self.script(too_large(8000, 8453), ok('{"current": "ref"}'))
        res, src = update.groq_with_fallback_src("m", full, max_tokens=4000, json_mode=False,
                                                 shrink=update.make_shrinker(build, RESULTS))
        self.assertEqual((res, src), ({"current": "ref"}, "groq"))
        self.assertLess(len(self.sent[1]), len(full))


class ResearcherB(unittest.TestCase):
    def setUp(self):
        self.saved = (update.cloudflare, update.groq, update.gemini_chain)
        update.CF_STATE.update({"dead": "", "calls": 0, "tokens_in": 0, "tokens_out": 0})
        update.TRIM_STATS["calls"] = 0

    def tearDown(self):
        update.cloudflare, update.groq, update.gemini_chain = self.saved
        update.CF_STATE.update({"dead": "", "calls": 0, "tokens_in": 0, "tokens_out": 0})
        update.TRIM_STATS["calls"] = 0

    def test_qwen_too_large_is_retried_on_groq_not_given_to_gemini(self):
        seen = []

        def groq(m, p, max_tokens=900, json_mode=True, retries=2, total_timeout=None):
            seen.append(len(p))
            if len(seen) == 1:
                raise update.PromptTooLarge("Groq HTTP 413", 6000, 6600)
            return {"current": "qwen"}
        update.groq = groq
        update.gemini_chain = lambda *a, **k: (_ for _ in ()).throw(AssertionError("Gemini must not be used"))
        full = build(RESULTS, 350)
        res, src = update.run_researcher("B", full, set(), shrink=update.make_shrinker(build, RESULTS))
        self.assertEqual((res, src), ({"current": "qwen"}, "groq"))
        self.assertLess(seen[1], seen[0])

    def test_existing_three_argument_call_still_works(self):
        update.groq = lambda *a, **k: {"current": "qwen"}
        self.assertEqual(update.run_researcher("B", "p", set())[1], "groq")


if __name__ == "__main__":
    unittest.main()
