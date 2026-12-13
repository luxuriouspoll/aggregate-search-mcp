"""Offline replay counts what a caller can read after response budgeting."""
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from scripts import eval_search
from scripts.offline_env import offline_env


class ReplayCommandTests(unittest.TestCase):
    def run_script(self, script, *args):
        path = eval_search.ROOT / "scripts" / script
        return subprocess.run([sys.executable, "-X", "utf8", "-B", str(path), *args],
                              capture_output=True, encoding="utf-8", timeout=30)

    def test_source_root_must_contain_an_importable_package(self):
        with offline_env():
            package = Path("incomplete/aggregate_search")
            package.mkdir(parents=True)
            (package / "server.py").touch()
            for script, args in (("eval_search.py", ["--output", "report.json"]), ("eval_ranking.py", [])):
                with self.subTest(script=script):
                    result = self.run_script(script, "--source-root", "incomplete", *args)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("--source-root", result.stderr)
            self.assertFalse(Path("report.json").exists())

    def test_compare_file_cannot_also_be_the_output(self):
        original = (eval_search.ROOT / "evals" / "result-0.5.4.json").read_bytes()
        with offline_env():
            baseline = Path("baseline.json")
            baseline.write_bytes(original)
            result = self.run_script("eval_search.py", "--compare", "baseline.json",
                                     "--output", str(baseline.resolve()))
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertIn("--compare", result.stderr)
            self.assertEqual(baseline.read_bytes(), original)


class ReplayTests(unittest.IsolatedAsyncioTestCase):
    async def test_query_title_and_link_are_not_search_excerpts(self):
        url = "https://example.org/URLONLY"
        case = {
            "id": "markers", "kind": "excerpt", "query": "QUERYONLY", "body": "VISIBLE",
            "facts": ["QUERYONLY", "TITLEONLY", "URLONLY", "VISIBLE"],
            "keyed_requests": 0, "recorded_elapsed_ms": 0, "acceptable_sources": [url],
            "results": [{"source": "parallel", "url": url, "title": "TITLEONLY", "snippet": "VISIBLE"}],
        }
        with offline_env(), patch("socket.socket.connect", side_effect=AssertionError("offline only")):
            report = await eval_search.replay([case])
        self.assertEqual(report["cases"][0]["search_fact_retention"], 0.25)

    async def test_only_delivered_links_count_and_html_entities_round_trip(self):
        hidden = "https://example.org/" + "a" * 4000
        shown = "https://example.org/article?a=1&b=2"
        case = {
            "id": "hidden", "kind": "budget", "query": "MCP", "body": "FACT",
            "facts": ["FACT"], "keyed_requests": 0, "recorded_elapsed_ms": 0,
            "settings": {"SEARCH_RESPONSE_MAX_BYTES": 1024},
            "acceptable_sources": [hidden],
            "results": [
                {"source": "parallel", "url": hidden, "title": "MCP", "snippet": "FACT", "rank": 0},
                {"source": "parallel", "url": shown, "title": "MCP", "snippet": "VISIBLE", "rank": 1},
            ],
        }
        visible = dict(case, id="shown", acceptable_sources=[shown], facts=["VISIBLE"])
        with offline_env(), patch("socket.socket.connect", side_effect=AssertionError("offline only")):
            report = await eval_search.replay([case, visible])
        omitted, delivered = report["cases"]
        self.assertFalse(omitted["top5_hit"])
        self.assertEqual(omitted["first_rank"], 0)
        self.assertEqual(omitted["search_fact_retention"], 0)
        self.assertTrue(delivered["top5_hit"])
        self.assertEqual(delivered["first_rank"], 1)
        self.assertEqual(delivered["search_fact_retention"], 1)
