"""Tests for the evidence and LLM steps of the worker, with fakes for the LLM API, SSM and every search API."""

import json
import os
import re
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "check_worker"))
from fakes import ClientError, FakeS3, FakeTable, FakeTextract  # noqa: E402
import claim as claim_rules  # noqa: E402
import evidence  # noqa: E402
import lambda_function as worker  # noqa: E402
import gate as gate_module  # noqa: E402
import llm  # noqa: E402

llm.RETRY_DELAY_SECONDS = 0  # retries happen at once in tests
llm.BUSY_WAITS = (0, 0, 0)

USER, CHECK = "44b8a418-d021-70bf-86aa-875bc10aeb8c", "1790380000000-abcdef12"
LINES = ["Jane Doe", "@janedoe . 2h", "BREAKING: Drinking two cups of coffee a day cures the flu, doctors say."]
CLAIM = "Drinking two cups of coffee a day cures the flu."
GOOGLE_PARAM, NEWSAPI_PARAM = "/cloudlens/google-factcheck-api-key", "/cloudlens/newsapi-key"
NVIDIA_PARAM = "/cloudlens/nvidia-api-key"


def review(site, rating, url=None, claimed=CLAIM, title="Does coffee cure the flu?"):
    return {"text": claimed, "claimReview": [{
        "publisher": {"name": site.split(".")[0].title(), "site": site},
        "url": url or f"https://{site}/coffee-flu", "title": title, "textualRating": rating}]}


def seed_sources():
    return evidence.TrustedSources(evidence.load_seed())


class FakeLLM:
    """Stands in for llm._post: answers the claim and judge calls with canned JSON,
    shaped like an OpenAI-compatible chat completion."""

    def __init__(self, claim=None, stances=None, strength=0.9, reason="Two fact-checkers rated this claim false.",
                 claim_finish="stop", judge_finish="stop", wrap=lambda text: text):
        self.claim = claim or {"kind": "claim", "claim": CLAIM, "search_query": "coffee cures flu"}
        self.stances, self.strength, self.reason = stances, strength, reason
        self.claim_finish, self.judge_finish, self.wrap = claim_finish, judge_finish, wrap
        self.calls = []

    def __call__(self, body, timeout=None):
        self.calls.append(body)
        assert body["temperature"] == 0 and body["chat_template_kwargs"] == {"enable_thinking": False}
        system, user = body["messages"][0]["content"], body["messages"][1]["content"]
        if system == llm.CLAIM_SYSTEM:
            return self._reply(self.claim, self.claim_finish)
        n = len(re.findall(r"^\[\d+\] ", user, re.M))
        stances = self.stances or ["REFUTES"] * n
        return self._reply({"sources": [{"index": i + 1, "stance": s, "strength": self.strength}
                                        for i, s in enumerate(stances)],
                            "reason": self.reason}, self.judge_finish)

    def _reply(self, payload, finish):
        return {"choices": [{"message": {"content": self.wrap(json.dumps(payload))}, "finish_reason": finish}]}


class GateTable:
    """Stands in for the CloudLensLLM table: slot counters with a condition, and stored answers."""

    def __init__(self):
        self.items = {}

    def get_item(self, Key):
        item = self.items.get(Key["key"])
        return {"Item": dict(item)} if item else {}

    def put_item(self, Item):
        self.items[Item["key"]] = dict(Item)

    def update_item(self, Key, UpdateExpression, ConditionExpression, ExpressionAttributeValues):
        item = self.items.setdefault(Key["key"], {"key": Key["key"]})
        if item.get("calls", 0) >= ExpressionAttributeValues[":limit"]:
            raise ClientError("ConditionalCheckFailedException")
        item["calls"] = item.get("calls", 0) + 1


class GateTest(unittest.TestCase):
    def setUp(self):
        self.now, self.slept = 1000.0, []

    def gate(self, table, rpm=26):
        def sleep(seconds):
            self.slept.append(seconds)
            self.now += seconds
        return gate_module.Gate(table, rpm=rpm, clock=lambda: self.now, sleep=sleep)

    def test_at_most_four_calls_in_ten_seconds_then_wait_for_the_next_window(self):
        g = self.gate(GateTable())
        self.assertTrue(all(g.acquire(deadline=2000) for _ in range(4)))
        self.assertEqual(self.slept, [])
        self.assertTrue(g.acquire(deadline=2000))  # the 5th waits for the next window
        self.assertAlmostEqual(self.slept[0], 10.05)

    def test_gives_up_when_no_slot_frees_before_the_deadline(self):
        g = self.gate(GateTable())
        for _ in range(4):
            g.acquire(deadline=2000)
        self.assertFalse(g.acquire(deadline=self.now + 2))
        self.assertEqual(self.slept, [])

    def test_a_broken_counter_never_blocks_a_check(self):
        class Broken(GateTable):
            def update_item(self, **kwargs):
                raise ClientError("ProvisionedThroughputExceededException")
        self.assertTrue(self.gate(Broken()).acquire(deadline=0))

    def test_answers_are_stored_and_expire(self):
        table = GateTable()
        g = self.gate(table)
        key = g.key("model", "system", "user", 512)
        self.assertIsNone(g.cached(key))
        g.remember(key, {"kind": "claim", "strength": 0.9})
        self.assertEqual(g.cached(key), {"kind": "claim", "strength": 0.9})
        self.assertEqual(table.items[key]["expiresAt"], 1000 + 30 * 86400)


class FakeSSM:
    def __init__(self, values):
        self.values = values

    def get_parameter(self, Name, WithDecryption):
        if Name not in self.values:
            raise ClientError("ParameterNotFound")
        return {"Parameter": {"Value": self.values[Name]}}


class FakeWeb:
    """Routes evidence requests by host; anything without canned data fails like a rate limit."""

    def __init__(self):
        self.responses, self.calls = {}, []

    def __call__(self, url, timeout=evidence.TIMEOUT_SECONDS, headers=None, daily_quota=False):
        self.calls.append((url, headers or {}))
        for host, data in self.responses.items():
            if host in url:
                if isinstance(data, Exception):
                    raise data
                return data(url) if callable(data) else data
        raise evidence.EvidenceError("HTTP 429")


class EvidenceTest(unittest.TestCase):
    def setUp(self):
        self.web = FakeWeb()
        self._original = evidence._http_get_json, evidence._http_get_xml
        evidence._http_get_json = evidence._http_get_xml = self.web

    def test_topic_query_finds_fact_checks_of_the_same_story(self):
        hoax = review("politifact.com", "False", claimed="Video proves the moon landing was a hoax.",
                      title="No, the moon landing was not faked")
        self.web.responses = {"factchecktools": lambda url: {"claims": [hoax]} if "hoax" in url else {}}
        items, _ = evidence.find_evidence("1969 Moon landing filmed Hollywood studio NASA insider confirmed",
                                          {"google_fact_check": "G"}, seed_sources(), 8, enabled=[evidence.PRIMARY],
                                          also_try=["The 1969 Moon landing was filmed in a Hollywood studio."],
                                          topic="moon landing hoax")
        self.assertEqual([i["domain"] for i in items], ["politifact.com"])

    def test_an_older_hoax_fact_check_is_outdated_by_later_news(self):
        def item(kind, domain, date):
            return {"kind": kind, "domain": domain, "date": date}
        # "Another hoax claims Queen Elizabeth II is dead" (2021), then her death reported in 2022
        items = [item("fact_check", "politifact.com", "2021-10-21"), item("news", "bbc.com", "2022-09-08"),
                 item("news", "reuters.com", "2022-09-08")]
        self.assertEqual(evidence.outdated_fact_checks(items, ["REFUTES", "SUPPORTS", "SUPPORTS"], [0.8, 1, 1]), {0})
        # One later report is not enough, and weak support does not count
        self.assertEqual(evidence.outdated_fact_checks(items[:2], ["REFUTES", "SUPPORTS"], [0.8, 1]), set())
        self.assertEqual(evidence.outdated_fact_checks(items, ["REFUTES", "SUPPORTS", "SUPPORTS"], [0.8, 0.5, 0.5]),
                         set())
        # "Senate did NOT just confirm..." (2025) about a 2021 confirmation: the fact-check is newer
        sams = [item("fact_check", "leadstories.com", "2025-02-03"), item("news", "nbcnews.com", "2021-11-18"),
                item("news", "pbs.org", "2021-11-19")]
        self.assertEqual(evidence.outdated_fact_checks(sams, ["REFUTES", "SUPPORTS", "SUPPORTS"], [0.8, 1, 1]), set())

    def test_dates_are_read_from_feeds_and_fact_checks(self):
        self.assertEqual(evidence._day("Thu, 08 Sep 2022 17:30:00 GMT"), "2022-09-08")
        self.assertEqual(evidence._day("2021-10-21T00:00:00Z"), "2021-10-21")
        self.assertEqual(evidence._day("not a date"), "")

    def test_fact_checks_about_pictures_of_an_event_are_marked(self):
        claim = "Artemis II astronauts splash down off San Diego."
        self.web.responses = {"factchecktools": {"claims": [
            review("snopes.com", "Misleading", claimed="Viral images show the Artemis II crew splashing down.",
                   title="Artemis II splashdown images are AI-generated"),
            review("politifact.com", "False", url="https://politifact.com/b", title="Artemis II did not splash down",
                   claimed="Artemis II astronauts did not splash down off San Diego.")]}}
        items, _ = evidence.find_evidence("Artemis II astronauts splash down San Diego", {"google_fact_check": "G"},
                                          seed_sources(), 8, enabled=[evidence.PRIMARY], also_try=[claim])
        self.assertEqual({i["domain"]: i["about_media"] for i in items}, {"snopes.com": True, "politifact.com": False})

    def test_fact_checks_leave_places_for_news(self):
        self.web.responses = {
            "factchecktools": {"claims": [review(site, "False", claimed=f"Trump won the 2024 election {site}")
                                          for site in ("snopes.com", "politifact.com", "factcheck.org", "reuters.com",
                                                       "apnews.com", "fullfact.org", "leadstories.com")]},
            "newsapi.org": {"status": "ok", "articles": [
                {"source": {"name": n}, "url": f"https://www.{d}/trump-wins", "title": "Trump won the 2024 election",
                 "description": ""} for n, d in (("BBC", "bbc.com"), ("NPR", "npr.org"), ("CNN", "cnn.com"))]},
        }
        items, _ = evidence.find_evidence("Trump won 2024 election", {"google_fact_check": "G", "newsapi": "N"},
                                          seed_sources(), 8, enabled=[evidence.PRIMARY, "newsapi"])
        self.assertEqual([i["kind"] for i in items], ["fact_check"] * 4 + ["news"] * 3 + ["fact_check"])

    def tearDown(self):
        evidence._http_get_json, evidence._http_get_xml = self._original

    def test_trust_lookup_matches_subdomains_and_respects_disabled_entries(self):
        sources = seed_sources()
        self.assertEqual(evidence.normalize_domain("https://www.Snopes.com/fact-check/x"), "snopes.com")
        self.assertEqual(sources.weight("factcheck.afp.com"), 1.0)
        self.assertEqual(sources.weight("bbc.co.uk"), 0.6)
        self.assertEqual(sources.weight("randomblog.net"), 0.0)
        by_domain = evidence.load_seed()
        by_domain["snopes.com"]["enabled"] = False
        self.assertEqual(evidence.TrustedSources(by_domain).weight("snopes.com"), 0.0)

    def test_providers_are_merged_fact_checks_first_untrusted_dropped(self):
        self.web.responses = {
            "factchecktools": {"claims": [review("usatoday.com", "False"), review("randomblog.net", "False"),
                                          review("snopes.com", "False"), review("snopes.com", "False")]},
            "newsapi.org": {"status": "ok", "articles": [
                {"source": {"name": "Reuters"}, "url": "https://www.reuters.com/a", "title": "Coffee and flu",
                 "description": "Doctors say there is no evidence."}]},
        }
        items, report = evidence.find_evidence("coffee flu", {"google_fact_check": "G", "newsapi": "N"},
                                               seed_sources(), 5)
        self.assertEqual([i["domain"] for i in items], ["snopes.com", "usatoday.com", "reuters.com"])
        self.assertEqual([i["kind"] for i in items], ["fact_check", "fact_check", "news"])
        self.assertEqual(report, {"google_fact_check": "ok", "newsapi": "ok", "guardian": "skipped",
                                  "google_news": "failed", "bing_news": "failed", "wikipedia": "failed"})

    def test_newsapi_key_travels_in_a_header_and_domains_are_trusted_only(self):
        self.web.responses = {"newsapi.org": {"status": "ok", "articles": []}}
        evidence.find_evidence("coffee flu", {"newsapi": "NEWS-KEY"}, seed_sources(), 5, enabled=["newsapi"])
        url, headers = self.web.calls[0]
        self.assertNotIn("NEWS-KEY", url)
        self.assertEqual(headers["X-Api-Key"], "NEWS-KEY")
        self.assertIn("reuters.com", url)
        self.assertNotIn("snopes.com", url)  # fact-checkers are not news domains

    def test_result_count_is_capped(self):
        self.web.responses = {"factchecktools": {"claims": [
            review("snopes.com", "False", url=f"https://snopes.com/{i}", title=f"Coffee and flu, part {i}")
            for i in range(9)]}}
        items, _ = evidence.find_evidence("coffee flu", {"google_fact_check": "G"}, seed_sources(), 5)
        self.assertEqual(len(items), 5)

    def test_errors_never_leak_api_keys(self):
        import urllib.error
        evidence._http_get_json, evidence._http_get_xml = self._original
        original_urlopen = evidence.urllib.request.urlopen

        def boom(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)

        evidence.urllib.request.urlopen = boom
        try:
            with self.assertRaises(evidence.EvidenceError) as ctx:
                evidence.google_fact_check("q", "SECRET-KEY-123", seed_sources(), 5)
        finally:
            evidence.urllib.request.urlopen = original_urlopen
        self.assertNotIn("SECRET-KEY-123", str(ctx.exception))

    def test_busy_provider_is_retried(self):
        import io
        import urllib.error
        evidence._http_get_json, evidence._http_get_xml = self._original
        original = evidence.urllib.request.urlopen, evidence.RETRY_DELAYS
        calls = []

        def busy_once(request, timeout):
            calls.append(1)
            if len(calls) == 1:
                raise urllib.error.HTTPError(request.full_url, 429, "Too Many Requests", {}, None)
            return io.BytesIO(b'{"ok": true}')

        evidence.urllib.request.urlopen, evidence.RETRY_DELAYS = busy_once, (0, 0)
        try:
            self.assertEqual(evidence._http_get_json("https://example.org"), {"ok": True})
        finally:
            evidence.urllib.request.urlopen, evidence.RETRY_DELAYS = original
        self.assertEqual(len(calls), 2)

    def test_used_up_daily_allowance_is_not_retried_and_rests(self):
        import io
        import urllib.error
        evidence._http_get_json, evidence._http_get_xml = self._original
        original = evidence.urllib.request.urlopen, evidence.RETRY_DELAYS
        calls = []

        def used_up(request, timeout):
            calls.append(request.full_url)
            if "newsapi.org" in request.full_url:
                raise urllib.error.HTTPError(request.full_url, 429, "Too Many Requests", {}, None)
            return io.BytesIO(b'{"claims": [], "items": [], "query": {"search": [], "pages": []}}')

        evidence.urllib.request.urlopen, evidence.RETRY_DELAYS = used_up, (0, 0)
        evidence._resting_until.clear()
        try:
            _, report = evidence.find_evidence("q", {"newsapi": "k"}, seed_sources(), 5, enabled={"newsapi"})
            self.assertEqual(report["newsapi"], "failed")
            self.assertEqual(sum("newsapi.org" in u for u in calls), 1)  # asked once, not three times
            _, report = evidence.find_evidence("q", {"newsapi": "k"}, seed_sources(), 5, enabled={"newsapi"})
            self.assertEqual(report["newsapi"], "skipped")  # resting: not asked again
            self.assertEqual(sum("newsapi.org" in u for u in calls), 1)
        finally:
            evidence.urllib.request.urlopen, evidence.RETRY_DELAYS = original
            evidence._resting_until.clear()

    def test_rating_rules(self):
        cases = {"False": "REFUTES", "Pants on Fire!": "REFUTES", "Mostly False": "REFUTES", "Incorrect": "REFUTES",
                 "Not true": "REFUTES", "True": "SUPPORTS", "Mostly True": "SUPPORTS", "Correct": "SUPPORTS",
                 "Didn't Happen": "REFUTES", "Labeled Satire": "REFUTES", "Missing context": "REFUTES",
                 "Unfounded": "REFUTES", "Miscaptioned": "REFUTES",
                 "Half True": "MIXED", "Unproven": "MIXED", "Exaggerated": "MIXED", "": "RELATED"}
        for rating, expected in cases.items():
            with self.subTest(rating=rating):
                self.assertEqual(evidence.fallback_stance({"kind": "fact_check", "rating": rating}), expected)
        # Without a clear rating the headline decides.
        self.assertEqual(evidence.fallback_stance({"kind": "fact_check", "rating": "See article",
                                                   "title": "Fact Check: Spotify Did NOT Remove Ed Sheeran's Songs"}),
                         "REFUTES")
        self.assertEqual(evidence.fallback_stance({"kind": "fact_check", "rating": "See article",
                                                   "title": "Did Spotify remove Ed Sheeran's music?"}), "RELATED")
        off_topic = {"kind": "fact_check", "rating": "False", "claim_match": 0.3}  # reviewed a different claim
        self.assertEqual(evidence.fallback_stance(off_topic), "UNRELATED")

    def test_news_stance_from_how_closely_it_matches(self):
        def news(title, summary=""):
            item = {"kind": "news", "title": title, "summary": summary, "claim_reviewed": "", "rating": ""}
            item["relevance"] = evidence.relevance("Colorado first winter weather advisory snow", item)
            return evidence.fallback_stance(item)

        self.assertEqual(news("Colorado's first winter weather advisory brings snow"), "SUPPORTS")
        self.assertEqual(news("Viral claim about Colorado's first winter weather advisory and snow"), "RELATED")
        self.assertEqual(news("Colorado weather: snow on the way"), "RELATED")
        self.assertEqual(news("Sydney airport incidents investigated"), "UNRELATED")

    def test_relevance_ignores_case_plurals_and_possessives(self):
        item = {"title": "California's ballot count", "summary": "", "claim_reviewed": ""}
        self.assertEqual(evidence.relevance("California ballots", item), 1.0)
        self.assertEqual(evidence.relevance("Florida ballots", item), 0.5)

    def test_relevance_matches_word_forms_short_names_and_synonyms(self):
        item = {"title": "No, 5G does not spread COVID-19", "summary": "",
                "claim_reviewed": "China banned American citizens"}
        self.assertEqual(evidence.relevance("5G towers spreading coronavirus", item), 0.75)
        self.assertEqual(evidence.relevance("China bans US citizens", item), 1.0)

    def test_google_searches_several_phrasings_and_merges_them(self):
        claim = "California Took Over a Month To Count 95% of its Ballots."
        afp = review("factcheck.afp.com", "Missing context", claimed="California took over a month to count ballots")
        politifact = review("politifact.com", "False", claimed="California ballots took a month to count")
        found = {claim: [afp], "California Month Count Ballots": [afp, politifact]}
        queries = []

        def web(url, timeout=None, headers=None):
            parse = evidence.urllib.parse
            q = parse.parse_qs(parse.urlparse(url).query)["query"][0]
            queries.append(q)
            return {"claims": found.get(q, [])}

        evidence._http_get_json = web
        items, _ = evidence.find_evidence("California Took Month Count 95% Ballots", {"google_fact_check": "G"},
                                          seed_sources(), 5, enabled=["google_fact_check"], also_try=[claim])
        self.assertEqual(sorted(queries), sorted(["California Took Month Count 95% Ballots", claim,
                                                  "California Month Count Ballots"]))
        self.assertEqual(sorted(i["domain"] for i in items), ["factcheck.afp.com", "politifact.com"])  # no duplicates

    def test_one_failed_phrasing_does_not_fail_the_search(self):
        def web(url, timeout=None, headers=None):
            if "hantavirus" not in url:
                raise evidence.EvidenceError("HTTP 500")
            return {"claims": [review("fullfact.org", "False", claimed="China bans US citizens over hantavirus")]}

        evidence._http_get_json = web
        items, report = evidence.find_evidence("China bans US citizens enter country outbreaking hantavirus",
                                               {"google_fact_check": "G"}, seed_sources(), 5,
                                               enabled=["google_fact_check"], also_try=["China bans US citizens"])
        self.assertEqual((len(items), report["google_fact_check"]), (1, "ok"))

    def test_news_feeds_find_fact_checks_and_reports(self):
        google = ET.fromstring("""<rss><channel>
            <item><title>Fact Check: China has not banned US citizens over hantavirus - Reuters</title>
                  <link>https://news.google.com/rss/articles/a</link><source url="https://www.reuters.com">Reuters</source></item>
            <item><title>China hasn’t banned US citizens over hantavirus - Full Fact</title>
                  <link>https://news.google.com/rss/articles/b</link><source url="https://fullfact.org">Full Fact</source></item>
            <item><title>China news roundup - Some Blog</title>
                  <link>https://news.google.com/rss/articles/c</link><source url="https://someblog.net">Some Blog</source></item>
        </channel></rss>""")
        bing = ET.fromstring("""<rss xmlns:news="https://www.bing.com/news"><channel>
            <item><title>Did China ban US citizens over hantavirus?</title>
                  <link>http://www.bing.com/news/apiclick.aspx?ref=FexRss&amp;url=https%3a%2f%2fwww.msn.com%2fen-us%2fx</link>
                  <description>No, China has not banned American citizens.</description>
                  <news:Source>Snopes on MSN</news:Source></item>
        </channel></rss>""")
        self.web.responses = {"news.google.com": google, "bing.com": bing}
        items, report = evidence.find_evidence("China bans US citizens hantavirus", {}, seed_sources(), 8,
                                               enabled=["google_news", "bing_news"])
        by_domain = {i["domain"]: i for i in items}
        self.assertEqual(sorted(by_domain), ["fullfact.org", "reuters.com", "snopes.com"])  # blog dropped
        self.assertTrue(all(i["kind"] == "fact_check" for i in items))
        self.assertEqual(by_domain["reuters.com"]["title"], "Fact Check: China has not banned US citizens over hantavirus")
        self.assertEqual([evidence.fallback_stance(by_domain[d]) for d in ("reuters.com", "fullfact.org", "snopes.com")],
                         ["REFUTES"] * 3)  # headline, curly apostrophe, and a question answered by its summary
        self.assertEqual(report, {"google_news": "ok", "bing_news": "ok", "google_fact_check": "skipped",
                                  "newsapi": "skipped", "guardian": "skipped", "wikipedia": "skipped"})

    def test_fact_checks_outrank_keyword_matched_news(self):
        check = {"kind": "fact_check", "rating": "False", "title": "No, 5G does not spread COVID", "relevance": 0.8}
        news = {"kind": "news", "rating": "", "title": "Twitter bans attacks on 5G towers over coronavirus",
                "summary": "", "relevance": 0.75}
        self.assertEqual(evidence.fallback_stance(news), "SUPPORTS")
        self.assertEqual(evidence.fallback_stances([check, news]), ["REFUTES", "RELATED"])
        self.assertEqual(evidence.fallback_stance({**check, "rating": "", "title": "Trump wrong that X equals Y"}),
                         "REFUTES")

    def test_wikipedia_confirms_a_current_fact_but_not_a_past_one(self):
        search = {"query": {"search": [{"title": "Donald Trump"}, {"title": "Joe Biden"}]}}
        pages = {"query": {"pages": [
            {"title": "Donald Trump", "extract": "Donald John Trump (born June 14, 1946) is an American politician "
                                                "who is the 47th president of the United States. He served as the "
                                                "45th president from 2017 to 2021."},
            {"title": "Joe Biden", "extract": "Joseph Robinette Biden Jr. (born November 20, 1942) is an American "
                                             "politician who served as the 46th president of the United States "
                                             "from 2021 to 2025."}]}}

        def web(url, timeout=None, headers=None):
            return search if "list=search" in url else pages

        evidence._http_get_json = web
        for claim, expected in (("The president of the United States is Donald Trump.", "SUPPORTS"),
                                ("Joe Biden is the president of the United States.", "RELATED")):
            query = claim_rules.search_query(claim)
            items, _ = evidence.find_evidence(query, {}, seed_sources(), 8, enabled=["wikipedia"], also_try=[claim])
            subject = query.split()[0] if expected == "RELATED" else "Donald"
            item = next(i for i in items if subject in i["title"])
            with self.subTest(claim=claim):
                self.assertEqual(evidence.fallback_stance(item), expected)
                self.assertEqual((item["kind"], item["domain"]), ("reference", "en.wikipedia.org"))

    def test_copies_of_one_article_are_merged(self):
        self.web.responses = {
            "factchecktools": {"claims": [review("snopes.com", "", url="https://snopes.com/a", title="Coffee and flu?")]},
            "newsapi.org": {"status": "ok", "articles": [
                {"source": {"name": "Snopes"}, "url": "https://snopes.com/b", "title": "Coffee and flu?",
                 "description": "No evidence coffee cures flu."}]}}
        items, _ = evidence.find_evidence("coffee cures flu", {"google_fact_check": "G", "newsapi": "N"},
                                          seed_sources(), 8)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["summary"], "No evidence coffee cures flu.")

    def test_different_sites_come_before_a_second_article_from_one_site(self):
        self.web.responses = {"newsapi.org": {"status": "ok", "articles": [
            {"source": {"name": "CNN"}, "url": f"https://www.cnn.com/{i}", "title": f"Ohio chemical blast evacuations {i}"}
            for i in range(3)] + [{"source": {"name": "PBS"}, "url": "https://www.pbs.org/a",
                                   "title": "Ohio chemical explosion evacuations"}]}}
        items, _ = evidence.find_evidence("Ohio chemical blast evacuations", {"newsapi": "N"}, seed_sources(), 2,
                                          enabled=["newsapi"])
        self.assertEqual([i["domain"] for i in items], ["cnn.com", "pbs.org"])

    def test_matching_news_must_name_the_same_places(self):
        def stance(title):
            item = {"kind": "news", "title": title, "summary": "", "claim_reviewed": "", "rating": ""}
            query = "chemical tank blast Ohio forced evacuations"
            item.update(relevance=evidence.relevance(query, item),
                        core_relevance=evidence.relevance(evidence.short_query(query), item),
                        names_found=evidence.relevance(evidence._names(query), item))
            return evidence.fallback_stance(item)

        self.assertEqual(stance("Ohio chemical tank blast forces evacuations"), "SUPPORTS")
        self.assertEqual(stance("California chemical tank blast forces evacuations"), "RELATED")
        self.assertEqual(stance("Did an Ohio chemical tank blast force evacuations?"), "RELATED")  # asks, not states
        self.assertEqual(stance("Ohio sues chemical company over evacuations"), "RELATED")  # half the words, other story

    def test_news_support_comes_from_the_headline_not_the_summary(self):
        self.web.responses = {"bing.com": ET.fromstring("""<rss xmlns:news="https://www.bing.com/news"><channel>
            <item><title>How much is safe to drink each day</title>
                  <link>http://www.bing.com/news/apiclick.aspx?url=https%3a%2f%2fwww.washingtonpost.com%2fa</link>
                  <description>Drinking two cups of coffee a day is fine; coffee cures nothing.</description>
                  <news:Source>The Washington Post</news:Source></item>
        </channel></rss>""")}
        items, _ = evidence.find_evidence("Drinking two cups coffee day cures flu", {}, seed_sources(), 8,
                                          enabled=["bing_news"])
        self.assertEqual([evidence.fallback_stance(i) for i in items], ["RELATED"])

    def test_off_topic_news_is_dropped(self):
        self.web.responses = {"content.guardianapis.com": {"response": {"status": "ok", "results": [
            {"webUrl": "https://www.theguardian.com/a", "webTitle": "Sydney airport incidents investigated"},
            {"webUrl": "https://www.theguardian.com/b", "webTitle": "California ballot count takes a month"}]}}}
        items, _ = evidence.find_evidence("California ballot count month", {"guardian": "K"}, seed_sources(), 5,
                                          enabled=["guardian"])
        self.assertEqual([i["url"] for i in items], ["https://www.theguardian.com/b"])


class JudgeTest(unittest.TestCase):
    def setUp(self):
        self._post = llm._post
        llm.set_api_key("NVKEY")

    def tearDown(self):
        llm._post = self._post
        llm.set_api_key(None)

    def test_missing_indexes_count_as_unrelated_and_news_is_described(self):
        fake = llm._post = FakeLLM(stances=["REFUTES"], strength=0.8)
        sources = [{"kind": "fact_check", "publisher": "Snopes", "domain": "snopes.com", "claim_reviewed": CLAIM,
                    "title": "t", "rating": "False"},
                   {"kind": "news", "publisher": "Reuters", "domain": "reuters.com", "title": "Coffee and flu",
                    "summary": "Doctors disagree."}]
        stances, strengths, reason = llm.judge_sources(CLAIM, sources)
        self.assertEqual((stances, strengths), (["REFUTES", "UNRELATED"], [0.8, 0.0]))
        prompt = fake.calls[0]["messages"][1]["content"]
        self.assertIn("News article from Reuters", prompt)
        self.assertIn("Summary: Doctors disagree.", prompt)
        self.assertEqual(fake.calls[0]["model"], llm.DEFAULT_MODEL)

    def test_cut_off_reply_is_an_error(self):
        llm._post = FakeLLM(claim_finish="length")
        with self.assertRaises(llm.LLMError):
            llm.extract_claim(LINES)

    def test_unusable_reply_is_asked_again_once(self):
        replies = iter([""])  # an empty reply first, then a good one
        fake = llm._post = FakeLLM(wrap=lambda text: next(replies, text))
        self.assertEqual(llm.extract_claim(LINES)["claim"], CLAIM)
        self.assertEqual(len(fake.calls), 2)

    def test_busy_api_is_tried_again_a_few_times(self):
        calls = []

        def busy(body, timeout=None):
            calls.append(body)
            raise llm.LLMRateLimited("NVIDIA API returned HTTP 429")
        llm._post = busy
        with self.assertRaises(llm.LLMBusy):
            llm.extract_claim(LINES)
        self.assertEqual(len(calls), 1 + len(llm.BUSY_WAITS))

    def test_busy_api_is_not_tried_again_after_the_deadline(self):
        import time
        calls = []

        def busy(body, timeout=None):
            calls.append(body)
            raise llm.LLMRateLimited("NVIDIA API returned HTTP 429")
        llm._post, original = busy, llm.BUSY_WAITS
        llm.BUSY_WAITS = (5,)
        llm.set_deadline(time.time() + 1)
        try:
            with self.assertRaises(llm.LLMBusy):
                llm.extract_claim(LINES)
        finally:
            llm.set_deadline(None)
            llm.BUSY_WAITS = original
        self.assertEqual(len(calls), 1)

    def test_identical_requests_reuse_the_stored_answer(self):
        table = GateTable()
        llm.gates = {llm.DEFAULT_MODEL: gate_module.Gate(table)}
        try:
            fake = llm._post = FakeLLM()
            first = llm.extract_claim(LINES)
            second = llm.extract_claim(LINES)
        finally:
            llm.gates = {}
        self.assertEqual(first, second)
        self.assertEqual(len(fake.calls), 1)

    def chain(self, post):
        """Runs extract_claim with a main and a fallback model, both gated by one table."""
        os.environ["FALLBACK_MODEL_ID"] = "small-model"
        self.table = GateTable()
        llm.gates = {llm.DEFAULT_MODEL: gate_module.Gate(self.table, name="main"),
                     "small-model": gate_module.Gate(self.table, name="small")}
        llm._post = post
        try:
            return llm.extract_claim(LINES)
        finally:
            del os.environ["FALLBACK_MODEL_ID"]
            llm.gates = {}

    def test_a_rate_limited_main_model_hands_over_to_the_fallback_and_cools_down(self):
        good, used = FakeLLM(), []

        def post(body, timeout=None):
            used.append(body["model"])
            if body["model"] == llm.DEFAULT_MODEL:
                raise llm.LLMRateLimited("NVIDIA API returned HTTP 429")
            return good(body)
        self.assertEqual(self.chain(post)["claim"], CLAIM)
        self.assertEqual(used, [llm.DEFAULT_MODEL, "small-model"])  # no retries on the main model
        self.assertEqual(llm.last_model, "small-model")
        self.assertIn("cool#main", self.table.items)
        # the last-resort model's answer is not stored for the next check
        self.assertFalse([k for k in self.table.items if k.startswith("answer#")])

    def test_a_cooling_main_model_is_skipped(self):
        good, used = FakeLLM(), []

        def post(body, timeout=None):
            used.append(body["model"])
            return good(body)
        import time
        os.environ["FALLBACK_MODEL_ID"] = "small-model"
        table = GateTable()
        main = gate_module.Gate(table, name="main")
        main.cool_down(60)
        llm.gates = {llm.DEFAULT_MODEL: main, "small-model": gate_module.Gate(table, name="small")}
        llm._post = post
        try:
            llm.extract_claim(LINES)
        finally:
            del os.environ["FALLBACK_MODEL_ID"]
            llm.gates = {}
        self.assertEqual(used, ["small-model"])
        self.assertGreater(int(table.items["cool#main"]["until"]), time.time())

    def test_a_backup_model_that_hangs_is_skipped_for_a_while(self):
        good, used = FakeLLM(), []

        def post(body, timeout=None):
            used.append((body["model"], timeout))
            if body["model"] != "small-model":
                raise llm.LLMTimeout("NVIDIA API request timed out")
            return good(body)
        os.environ["FALLBACK_MODEL_ID"] = "gemma,small-model"
        table = GateTable()
        llm.gates = {m: gate_module.Gate(table, name=n) for m, n in
                     ((llm.DEFAULT_MODEL, "main"), ("gemma", "gemma"), ("small-model", "small"))}
        llm._post = post
        try:
            self.assertEqual(llm.extract_claim(LINES)["claim"], CLAIM)
        finally:
            del os.environ["FALLBACK_MODEL_ID"]
            llm.gates = {}
        self.assertEqual(used, [(llm.DEFAULT_MODEL, llm.TIMEOUT_SECONDS), ("gemma", llm.FALLBACK_TIMEOUT_SECONDS),
                                ("small-model", llm.FALLBACK_TIMEOUT_SECONDS)])
        self.assertIn("cool#gemma", table.items)      # a hanging backup is skipped for a while
        self.assertNotIn("cool#main", table.items)    # the main model is not, one slow answer is no pattern

    def test_several_fallback_models_are_tried_in_order(self):
        os.environ["FALLBACK_MODEL_ID"] = "gemma, small-model,gemma"
        try:
            self.assertEqual(llm.models(), [llm.DEFAULT_MODEL, "gemma", "small-model"])
        finally:
            del os.environ["FALLBACK_MODEL_ID"]

    def test_the_main_model_is_used_when_it_answers(self):
        fake = FakeLLM()
        self.chain(fake)
        self.assertEqual([c["model"] for c in fake.calls], [llm.DEFAULT_MODEL])
        self.assertEqual(llm.last_model, llm.DEFAULT_MODEL)

    def test_judge_sees_publication_dates(self):
        fake = llm._post = FakeLLM()
        llm.judge_sources(CLAIM, [{"kind": "news", "publisher": "BBC", "domain": "bbc.com", "title": "t",
                                   "summary": "", "date": "2022-09-08"}])
        self.assertIn("News article from BBC (bbc.com), published 2022-09-08", fake.calls[0]["messages"][1]["content"])

    def test_timeout_is_not_retried(self):
        calls = []

        def slow(body, timeout=None):
            calls.append(body)
            raise llm.LLMTimeout("NVIDIA API request timed out")
        llm._post = slow
        with self.assertRaises(llm.LLMTimeout):
            llm.extract_claim(LINES)
        self.assertEqual(len(calls), 1)

    def test_json_is_found_inside_thinking_and_code_fences(self):
        llm._post = FakeLLM(wrap=lambda text: f"<think>Let me see.</think>```json\n{text}\n```")
        self.assertEqual(llm.extract_claim(LINES)["claim"], CLAIM)

    def test_no_key_means_no_call(self):
        llm.set_api_key(None)
        fake = llm._post = FakeLLM()
        with self.assertRaises(llm.LLMError):
            llm.extract_claim(LINES)
        self.assertEqual(fake.calls, [])


class PipelineTest(unittest.TestCase):
    def setUp(self):
        os.environ.update(CHECKS_TABLE="checks", CACHE_TABLE="cache", SOURCES_TABLE="sources", BUCKET_NAME="bucket",
                          EVIDENCE_ENABLED="true", GDELT_ENABLED="true", MAX_RESULTS="5",
                          FACTCHECK_KEY_PARAM=GOOGLE_PARAM, NEWSAPI_KEY_PARAM=NEWSAPI_PARAM,
                          NVIDIA_KEY_PARAM=NVIDIA_PARAM,
                          GUARDIAN_KEY_PARAM="/cloudlens/guardian-api-key")
        self.checks = FakeTable(["userId", "checkId"])
        self.cache = FakeTable(["imageHash"])
        self.sources = FakeTable(["domain"])
        for entry in evidence.load_seed().values():
            self.sources.put_item(entry)
        self.checks.put_item({"userId": USER, "checkId": CHECK, "imageKey": f"{USER}_a.jpg", "imageHash": "h",
                              "status": "QUEUED"})
        worker._tables = {"checks": self.checks, "cache": self.cache, "sources": self.sources}
        worker._textract = FakeTextract(LINES)
        worker._s3 = FakeS3({f"{USER}_a.jpg": b"not an image"})  # the light-text reading fails and is skipped
        worker._ssm, worker._keys, worker._sources = FakeSSM({GOOGLE_PARAM: "GKEY", NVIDIA_PARAM: "NVKEY"}), {}, None
        self._post = llm._post
        self.web = FakeWeb()
        self.web.responses = {"factchecktools": {"claims": [
            review("snopes.com", "False"), review("politifact.com", "Pants on Fire"), review("randomblog.net", "False")]}}
        self._original = evidence._http_get_json, evidence._http_get_xml
        evidence._http_get_json = evidence._http_get_xml = self.web

    def tearDown(self):
        evidence._http_get_json, evidence._http_get_xml = self._original
        llm._post = self._post
        llm.set_api_key(None)

    def run_check(self, fake_llm):
        llm._post = fake_llm
        worker.lambda_handler({"userId": USER, "checkId": CHECK}, None)
        return self.checks.items[(USER, CHECK)]

    def test_two_refuting_fact_checkers_give_false(self):
        fake = FakeLLM()
        item = self.run_check(fake)
        self.assertEqual((item["status"], item["verdict"], item["score"]), ("DONE", "FALSE", 5))
        # What went into the score is kept with the result.
        self.assertEqual((item["judgedBy"], item["certainty"]), (llm.DEFAULT_MODEL, 89))
        self.assertEqual([(x["weight"], x["strength"]) for x in item["sources"]], [(100, 90), (100, 90)])
        self.assertEqual(item["claim"], CLAIM)
        self.assertEqual(item["reason"], "Two fact-checkers rated this claim false.")
        self.assertEqual([s["domain"] for s in item["sources"]], ["snopes.com", "politifact.com"])
        self.assertNotIn("randomblog", fake.calls[1]["messages"][1]["content"])  # untrusted never sent
        self.assertEqual(item["providers"]["google_news"], "failed")  # unavailable, but not needed
        self.assertIn(("h",), self.cache.items)  # the main source worked, so the result is cached

    def test_two_supporting_wire_services_give_true(self):
        self.web.responses = {"factchecktools": {"claims": [review("apnews.com", "True"),
                                                            review("reuters.com", "Correct")]}}
        item = self.run_check(FakeLLM(stances=["SUPPORTS", "SUPPORTS"], reason="Two sources confirm it."))
        self.assertEqual((item["verdict"], item["score"]), ("TRUE", 95))

    def test_one_fact_check_of_the_same_claim_is_enough(self):
        self.web.responses = {"factchecktools": {"claims": [review("snopes.com", "False")]}}
        item = self.run_check(FakeLLM())
        self.assertEqual((item["verdict"], item["score"]), ("FALSE", 16))

    def test_one_loosely_matching_fact_check_is_not_enough(self):
        self.web.responses = {"factchecktools": {"claims": [
            review("snopes.com", "False", claimed="Coffee shortages hit cafes", title="Coffee shortage claims")]}}
        item = self.run_check(FakeLLM())
        # It reviewed a different claim, so it is left out instead of deciding anything.
        self.assertEqual((item["verdict"], item["score"], item["sources"]), ("UNVERIFIED", 50, []))

    def test_without_the_llm_ratings_still_give_a_verdict(self):
        item = self.run_check(FakeLLM(claim_finish="length", judge_finish="length"))
        self.assertEqual((item["verdict"], item["score"]), ("FALSE", 4))
        self.assertIn("coffee", item["claim"])  # found by the rules
        self.assertEqual(item["reason"], "2 trusted fact-checks rated this claim false or misleading. " + worker.RULES_NOTE)
        self.assertEqual(self.cache.items, {})  # fallbacks are never cached

    def test_opinions_are_not_searched(self):
        item = self.run_check(FakeLLM(claim={"kind": "opinion", "claim": "", "search_query": ""}))
        self.assertIn("opinion", item["reason"])
        self.assertIsNone(item["score"])  # nothing to score
        self.assertEqual(self.web.calls, [])
        self.assertIn(("h",), self.cache.items)

    def test_missing_google_key_with_no_other_sources(self):
        worker._ssm = FakeSSM({})
        item = self.run_check(FakeLLM())
        self.assertIn("not configured", item["reason"])
        self.assertEqual(self.cache.items, {})

    def test_news_provider_works_without_the_google_key(self):
        worker._ssm = FakeSSM({NEWSAPI_PARAM: "NKEY", NVIDIA_PARAM: "NVKEY"})
        self.web.responses = {"newsapi.org": {"status": "ok", "articles": [
            {"source": {"name": "AP"}, "url": "https://apnews.com/a", "title": "No, coffee does not cure flu",
             "description": "Health experts say the viral claim is false."},
            {"source": {"name": "Reuters"}, "url": "https://www.reuters.com/b", "title": "Fact check: coffee flu",
             "description": "The claim is false."}]}}
        item = self.run_check(FakeLLM())
        self.assertEqual([s["kind"] for s in item["sources"]], ["news", "news"])
        self.assertEqual(item["verdict"], "FALSE")
        self.assertEqual(self.cache.items, {})  # the main source was missing

    def test_google_failure_with_no_other_sources(self):
        self.web.responses = {"factchecktools": evidence.EvidenceError("HTTP 500")}
        item = self.run_check(FakeLLM())
        self.assertIn("could not be completed", item["reason"])
        self.assertEqual(self.cache.items, {})

    def test_disabled_source_in_the_table_is_ignored(self):
        self.sources.items[("snopes.com",)]["enabled"] = False
        item = self.run_check(FakeLLM())
        self.assertEqual([s["domain"] for s in item["sources"]], ["politifact.com"])

    def test_source_added_to_the_table_is_trusted(self):
        self.sources.put_item({"domain": "randomblog.net", "name": "Random Blog", "category": "fact_checker",
                               "weight": 1.0, "enabled": True})
        item = self.run_check(FakeLLM())
        self.assertIn("randomblog.net", [s["domain"] for s in item["sources"]])

    def test_no_evidence_gives_a_neutral_score(self):
        self.web.responses = {"factchecktools": {}}
        item = self.run_check(FakeLLM())
        self.assertEqual((item["verdict"], item["score"], item["sources"]), ("UNVERIFIED", 50, []))
        self.assertIn("were found yet", item["reason"])

    def test_without_the_llm_matching_news_never_backs_a_claim_up(self):
        worker._ssm = FakeSSM({GOOGLE_PARAM: "GKEY", NEWSAPI_PARAM: "NKEY"})
        self.web.responses = {"factchecktools": {}, "newsapi.org": {"status": "ok", "articles": [
            {"source": {"name": "AP"}, "url": "https://apnews.com/a",
             "title": "Two cups of coffee a day cures the flu, study finds"},
            {"source": {"name": "Reuters"}, "url": "https://www.reuters.com/b",
             "title": "Drinking two cups of coffee cures flu, doctors report", "description": "A new study."},
            {"source": {"name": "BBC"}, "url": "https://www.bbc.com/c", "title": "Flu season starts early"}]}}
        item = self.run_check(FakeLLM(claim_finish="length", judge_finish="length"))
        # Shared keywords are not support ("Vaccines do not cause autism"), so the rules
        # show matching news as related and leave the claim unverified; off-topic news is hidden.
        self.assertEqual([s["stance"] for s in item["sources"]], ["RELATED", "RELATED"])
        self.assertEqual((item["verdict"], item["score"]), ("UNVERIFIED", 50))
        self.assertTrue(item["reason"].endswith(worker.RULES_NOTE))
        self.assertEqual(self.cache.items, {})

    def test_stages_still_run_in_order(self):
        self.run_check(FakeLLM())
        stages = [h["status"] for h in self.checks.history]
        self.assertEqual(stages, ["READING_TEXT", "FINDING_CLAIM", "SEARCHING_SOURCES", "SCORING", "DONE"])

    def test_timings_queries_and_every_judged_source_are_recorded(self):
        item = self.run_check(FakeLLM())
        self.assertEqual(set(item["timings"]), {"ocrMs", "claimMs", "searchMs", "judgeMs", "llmWaitMs", "totalMs"})
        self.assertEqual(item["searchQuery"], "coffee cures flu")
        self.assertEqual({j["domain"] for j in item["judged"]}, {"snopes.com", "politifact.com"})
        self.assertNotIn("timings", next(iter(self.cache.items.values())))  # not part of the shared result


if __name__ == "__main__":
    unittest.main()
