"""Offline checks for configured search order, key budgets and follow-up queries."""
import unittest
import asyncio
from contextlib import contextmanager
from dataclasses import replace
from unittest.mock import patch
import httpx

from scripts.offline_env import offline_env

with offline_env():
    from aggregate_search import config, providers, server, store, usage
    from aggregate_search.providers.base import SearchResult


@contextmanager
def mock_sources(rows, **overrides):
    calls = []
    def source(name):
        async def search(client, key, query, count):
            calls.append((name, bool(key)))
            return [SearchResult(name, f"https://example.org/{name}/{i}", "Python", rank=i)
                    for i in range(rows.get(name, 0))]
        return search

    names = ("tinyfish", "exa", "tavily", "querit", "volcengine", "baidu")
    settings = replace(config.get_settings(), API_KEYS={n: ("offline-" + n,) for n in names},
                       SEARCH_NO_ACCOUNT_KEYS=False, USAGE_LOG=False, ADAPTIVE_ROUTING=False)
    with (
        patch.object(config, "_SETTINGS", replace(settings, **overrides)),
        patch.dict(providers.REGISTRY, {name: (source(name), None) for name in providers.REGISTRY}),
        patch.object(providers, "client_for", side_effect=lambda _: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(500)), trust_env=False)),
        patch.dict(providers._POOLS, clear=True),
        patch.dict(server._RECENT, clear=True),
        patch.object(usage, "count_call"),
        patch.object(store, "reserve_key", side_effect=lambda _p, keys, _limits: keys[0]),
    ):
        yield calls


class SearchPriorities(unittest.IsolatedAsyncioTestCase):
    async def test_opt_in_free_supplement_precedes_any_account(self):
        with mock_sources({"tavily": 4}, ENABLE_KEYLESS=True) as calls:
            reply = await server.web_search("Python", search_mode="auto")
            self.assertIn(("tavily", False), calls)
            self.assertFalse(any(key for _, key in calls))
            self.assertIn("匿名补充", reply)

    async def test_duplicate_auto_calls_share_one_account_attempt(self):
        with mock_sources({"tinyfish": 5}) as calls:
            replies = await asyncio.gather(*(server.web_search("Python") for _ in range(3)))
            self.assertEqual(calls.count(("tinyfish", True)), 1)
            self.assertEqual(len(set(replies)), 1)

    async def test_disabled_limit_retry_does_not_reenter_automatic_queue(self):
        with (mock_sources({}, ANON_KEY_FALLBACK=False, API_KEYS={"parallel": ("fake-key",)}) as calls,
              patch.object(providers, "anon_cooling", side_effect=lambda p: 30 if p == "parallel" else 0)):
            await server.web_search("Python", search_mode="auto")
        self.assertNotIn(("parallel", True), calls)

    async def test_enough_anonymous_evidence_does_not_spend_a_key(self):
        with (mock_sources({"keenable": 3, "anysearch": 3}, API_KEYS={"parallel": ("fake-key",)}) as calls,
              patch.object(providers, "anon_cooling", side_effect=lambda p: 30 if p == "parallel" else 0)):
            reply = await server.web_search("Python", search_mode="auto")
        self.assertFalse(any(key for _, key in calls))
        self.assertIn("没有发送任何账号", reply)

    async def test_fast_return_requires_real_coverage_and_simple_query(self):
        finished = []

        async def slow(*args):
            await asyncio.sleep(.2)
            finished.append(True)
            return []

        with (mock_sources({"keenable": 3, "parallel": 3}, EARLY_RETURN_MS=10, AUTO_ESCALATE_MAX=0),
              patch.dict(providers.REGISTRY, {"anysearch": (slow, None)})):
            reply = await server.web_search("Python", search_mode="free")
            self.assertIn("提前结束", reply)
            self.assertEqual(finished, [])
            await server.web_search("Python 最新", search_mode="free")
            await server.web_search("Python", search_mode="free", domains=["example.org"])
            await server.web_search("Python", search_mode="free", providers=["anysearch"])
        self.assertEqual(len(finished), 3)

    def test_defaults(self):
        cfg = config.get_settings()
        self.assertEqual(cfg.DAILY_LIMITS["baidu"], 40)
        self.assertEqual(cfg.MONTHLY_LIMITS["volcengine"], 450)
        self.assertEqual(cfg.FREE_PROVIDERS, ("keenable", "parallel", "anysearch"))
        self.assertEqual(cfg.DOMESTIC_PROVIDERS[:2], ("baidu", "volcengine"))
        self.assertEqual(cfg.GLOBAL_PROVIDERS[:3], ("exa", "tavily", "querit"))
        self.assertEqual(cfg.EXA_SEARCH_TYPE, "auto")

    async def test_tinyfish_satisfies_gate_before_other_keys(self):
        with mock_sources({"keenable": 2, "tinyfish": 2}) as calls:
            reply = await server.web_search("Python")
            self.assertEqual(calls, [("keenable", False), ("parallel", False),
                                     ("anysearch", False), ("tinyfish", True)])
            self.assertIn("本地门禁通过", reply)
            self.assertNotIn("补搜数量: 目标", reply)
            self.assertIn("tinyfish", reply)
            self.assertIn("动用了 **1 个厂商的账号 key**", reply)

    async def test_tinyfish_counts_towards_target_and_respects_region(self):
        rows = {n: 1 for n in ("tinyfish", "exa", "tavily", "querit", "volcengine", "baidu")}
        for region, expected in (("domestic", ["baidu", "volcengine"]), ("global", ["exa", "tavily"])):
            with self.subTest(region=region), mock_sources(rows) as calls:
                await server.web_search("Python", region=region)
                self.assertEqual([p for p, key in calls if key], ["tinyfish", *expected])

    async def test_sufficient_or_anonymous_never_spends_account_quota(self):
        for rows, options, settings in (
            ({"parallel": 4}, {}, {}),
            ({}, {"search_mode": "free"}, {}),
            ({}, {}, {"SEARCH_NO_ACCOUNT_KEYS": True}),
            ({}, {}, {"AUTO_ESCALATE_MAX": 0}),
        ):
            with self.subTest(options=options, settings=settings), mock_sources(rows, **settings) as calls:
                await server.web_search("Python", **options)
                self.assertEqual(calls, [("keenable", False), ("parallel", False), ("anysearch", False)])

    async def test_excluded_or_empty_tinyfish_does_not_consume_a_slot(self):
        rows = {"exa": 2, "tavily": 2, "querit": 2}
        for excluded in (frozenset({"tinyfish"}), frozenset()):
            with self.subTest(excluded=excluded), mock_sources(rows, ESCALATE_EXCLUDE=excluded) as calls:
                await server.web_search("Python", region="global")
                expected = [] if excluded else ["tinyfish"]
                self.assertEqual([p for p, key in calls if key], expected + ["exa", "tavily", "querit"])

    async def test_only_requested_keyed_provider_and_no_repeat_on_escalation(self):
        with mock_sources({"tinyfish": 4, "exa": 1}, ESCALATE_COUNT=1) as calls:
            await server.web_search("Python", providers=["tinyfish"])
            self.assertEqual(calls, [("tinyfish", True)])
            reply = await server.web_search("Python", search_mode="escalate", region="global")
            self.assertEqual(calls[-1], ("exa", True))
            self.assertEqual(calls.count(("tinyfish", True)), 1)
            self.assertIn("tinyfish: 沿用此前结果", reply)
