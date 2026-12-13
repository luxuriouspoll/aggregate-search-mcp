"""Exercise Exa search modes through web_search with an offline HTTP transport."""
import asyncio
import json
import unittest
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
from scripts.offline_env import offline_env

with offline_env():
    from aggregate_search import config, providers, server, store


@contextmanager
def exa_response(*items):
    payloads = []

    def respond(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(200, json={"results": list(items)})

    settings = replace(config.get_settings(), SEARCH_NO_ACCOUNT_KEYS=False,
                       API_KEYS={"exa": ("offline-test",)}, ADAPTIVE_ROUTING=False, USAGE_LOG=False)
    with (
        patch.object(config, "_SETTINGS", settings),
        patch.object(providers, "client_for", side_effect=lambda _: httpx.AsyncClient(
            transport=httpx.MockTransport(respond)
        )),
        patch.dict(providers._POOLS, clear=True),
        patch.dict(server._RECENT, clear=True),
        patch.object(store, "reserve_key", side_effect=lambda _, keys, limits: keys[0]),
    ):
        yield payloads


class ExaModes(unittest.IsolatedAsyncioTestCase):
    async def test_lite_preserves_highlights_and_filters(self):
        today = datetime.now(timezone.utc).date()
        item = {"url": "https://docs.example.org/guide", "title": "Search guide",
                "publishedDate": today.isoformat(), "highlights": ["First passage", "Second passage"]}
        with exa_response(item, dict(item, url="https://ads.example.org/ad")) as payloads:
            answer = await server.web_search("Search guide", providers=["exa"], max_results=3,
                                             exa_search_type="lite", time_range="week",
                                             domains=["example.org"], exclude_domains=["ads.example.org"])
        self.assertEqual(payloads, [{
            "query": "Search guide", "type": "lite", "numResults": 3, "contents": {"highlights": True},
            "startPublishedDate": (today - timedelta(days=7)).isoformat(), "includeDomains": ["example.org"],
        }])
        self.assertIn("First passage", answer)
        self.assertIn("Second passage", answer)
        self.assertNotIn("https://ads.example.org/ad", answer)

    async def test_override_is_local_to_the_request(self):
        with exa_response() as payloads:
            await asyncio.gather(
                server.web_search("Default", providers=["exa"]),
                server.web_search("Quick", providers=["exa"], exa_search_type="lite",
                                  exclude_domains=["ads.example.org"]),
            )
            with config.use_settings(EXA_SEARCH_TYPE="lite"):
                await server.web_search("Balanced", providers=["exa"], exa_search_type="auto")
                await server.web_search("Configured", providers=["exa"])
        sent = {p["query"]: p for p in payloads}
        self.assertEqual({q: p["type"] for q, p in sent.items()}, {
            "Default": "auto", "Quick": "lite", "Balanced": "auto", "Configured": "lite",
        })
        self.assertEqual(sent["Quick"]["excludeDomains"], ["ads.example.org"])

    async def test_escalation_reuses_only_matching_exa_results(self):
        item = {"url": "https://example.org/cached", "title": "Cached", "text": "Lite evidence"}
        with (
            exa_response(item) as payloads,
            config.use_settings(ESCALATE_EXCLUDE=frozenset(providers.REGISTRY)),
        ):
            await server.web_search("Cached", providers=["exa"], exa_search_type="lite")
            same = await server.web_search("Cached", search_mode="escalate", exa_search_type="lite")
            other = await server.web_search("Cached", search_mode="escalate", exa_search_type="auto")
        self.assertEqual(len(payloads), 1)
        self.assertIn("Lite evidence", same)
        self.assertNotIn("Lite evidence", other)

    async def test_unsupported_type_and_free_mode_send_no_request(self):
        with exa_response() as payloads:
            invalid = await server.web_search("Invalid", providers=["exa"], exa_search_type="deep")
            await server.web_search("Free", providers=["exa"], search_mode="free", exa_search_type="lite")
        self.assertIn("exa_search_type", invalid)
        self.assertEqual(payloads, [])
