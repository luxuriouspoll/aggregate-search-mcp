"""Offline configuration and provider checks. All values below are synthetic."""
import json
import unittest
from unittest.mock import patch

import httpx

from scripts.offline_env import offline_env

with offline_env():
    from aggregate_search import cli, config, providers


class CredentialPrivacyTests(unittest.IsolatedAsyncioTestCase):
    def test_unused_entries_in_copied_key_template_are_inactive(self):
        template = json.loads(cli._template("keys.example.json"))
        self.assertEqual({k for k in template if not k.startswith("_")}, set(config.get_settings().API_KEYS))
        self.assertFalse(any(v for k, v in template.items() if not k.startswith("_")))

    def test_misplaced_credentials_do_not_appear_in_spelling_warnings(self):
        secret = "Mock-Only-Value-For-A-Provider"
        with (config.use_settings(API_KEYS={"exa": (secret,)}, FREE_PROVIDERS=(secret.lower(), "paralel"),
                                  FETCH_PREFERRED=(secret,)), patch.object(config, "WARNINGS", []),
              patch.object(config, "log") as logged):
            problems = config.check_provider_names(json_keys={secret: []})
            self.assertIn("paralel", str(problems))
            for message in [str(problems), str(config.WARNINGS), str(logged.call_args_list)]:
                self.assertNotIn(secret.lower(), message.lower())

    async def test_snippet_and_engine_limits_redact_before_truncation(self):
        secret = "local-demo-credential-for-test"
        def block(limit):
            return "x" * (limit - 10) + secret

        url = "https://example.org/doc"
        cases = {
            "exa": {"results": [{"url": url, "highlights": [block(600)]}]},
            "jina": {"data": [{"url": url, "content": block(600)}]},
            "keenable": {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {
                "results": [{"url": url, "snippets": [block(1200)]}]}}},
            "parallel": {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {
                "results": [{"url": url, "excerpts": [block(900)]}]}}},
            "perplexity": {"search_results": [{"url": url, "snippet": block(1200)}]},
            "youcom": {"results": {"web": [{"url": url, "snippet": block(900)}]}},
            "searxng": {"results": [{"url": url, "engines": [block(80)]}]},
        }
        with config.use_settings(API_KEYS={"exa": (secret,)}, SEARXNG_BASE_URL="https://example.org"):
            for name, response in cases.items():
                def handle(request):
                    return httpx.Response(200, json=response)

                with self.subTest(name=name):
                    async with httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False) as client:
                        rows = await providers.REGISTRY[name][0](client, secret, "Example", 1)
                    shown = rows[0].snippet + " ".join(rows[0].engines)
                    self.assertNotIn(secret[:10], shown)
                    self.assertIn("***", shown)
