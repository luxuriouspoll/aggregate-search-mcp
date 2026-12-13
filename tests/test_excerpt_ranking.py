"""Offline checks for excerpts competing for one page's shared budget."""
import unittest

from scripts.offline_env import offline_env

with offline_env():
    from aggregate_search.excerpts import excerpt_plan
    from aggregate_search.providers.base import SearchResult, merge_results
    from aggregate_search.quality import rank_and_assess


class ExcerptRankingTests(unittest.TestCase):
    def test_same_title_prefers_matching_excerpt_without_losing_sources(self):
        url = "https://example.org/status"
        groups = {
            "parallel": [SearchResult("parallel", url, "HTTP 429", "Background only. " * 10)],
            "keenable": [SearchResult("keenable", url, "HTTP 429", "HTTP 429 Too Many Requests")],
        }
        ranked, report = rank_and_assess("HTTP 429", merge_results(groups))
        excerpts = excerpt_plan(ranked, 100)[0]

        self.assertIn("Too Many Requests", excerpts[0]["snippet"])
        self.assertEqual(excerpts[0]["channels"], ["keenable"])
        self.assertIn("Background", excerpts[1]["snippet"])
        self.assertEqual(report.metrics["有效证据"], 2)
        self.assertEqual(report.metrics["相关独立原始页面"], 1)

    def test_number_in_excerpt_counts_when_title_supplies_the_words(self):
        url = "https://example.org/status"
        groups = {
            "parallel": [SearchResult("parallel", url, "HTTP 429", "Ticket 1429. " * 10)],
            "keenable": [SearchResult("keenable", url, "HTTP 429", "429 Too Many Requests")],
            "anysearch": [SearchResult("anysearch", url, "HTTP 429", "429 Retry later")],
        }
        ranked, _ = rank_and_assess("HTTP 429", merge_results(groups))
        first = excerpt_plan(ranked, 100)[0][0]
        self.assertEqual(first["snippet"], "429 Too Many Requests")
