"""Offline regressions for the focused document shown by web_fetch."""

import unittest

from scripts.offline_env import offline_env

with offline_env():
    from aggregate_search.reading import document_page


class FocusBudgetTests(unittest.TestCase):
    def test_adjacent_hits_share_one_range_without_losing_body_text(self):
        body = "429\n\n" * 4000
        page = document_page(body, 0, "429", 20_000)
        self.assertLess(len(page), 20_150)
        self.assertTrue(page.endswith("原文区间 [0, 20000)\n" + body))

    def test_disjoint_hits_budget_includes_extra_labels_and_separators(self):
        body = "429\r\n\r\n1429\r\n\r\n" * 500
        page = document_page(body, 0, "429", 1000)
        self.assertGreater(page.count("原文区间 ["), 1)
        self.assertLessEqual(len(page.split(")\n", 1)[1]), 1000)
        self.assertNotIn("1429\r\n", page)
        self.assertEqual(page.count("原文区间 ["), page.count("\n429"))
