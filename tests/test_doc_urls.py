"""Offline checks for Python documentation links in search results."""
import unittest
from scripts.offline_env import offline_env

with offline_env():
    from aggregate_search.providers.base import SearchResult, merge_results, normalize_url


class PythonDocURLs(unittest.TestCase):
    def test_highlights_merge_into_one_clean_page_with_both_providers(self):
        url = "https://docs.python.org/3/library/asyncio-task.html"
        pages = merge_results({
            "parallel": [SearchResult("parallel", url + "?highlight=coroutine", "Tasks")],
            "keenable": [SearchResult("keenable", url + "?highlight=taskgroup", "TaskGroup")],
        })
        self.assertEqual([page["url"] for page in pages], [url])
        self.assertEqual(pages[0]["consensus_source_count"], 2)
        self.assertEqual([entry["url"] for entry in pages[0]["evidence"]], [url, url])

    def test_doc_versions_languages_and_functional_parameters_are_preserved(self):
        for prefix in ("3", "3.14", "zh-cn/3.14"):
            with self.subTest(prefix=prefix):
                url = f"https://docs.python.org/{prefix}/search.html"
                self.assertEqual(
                    normalize_url(url + "?highlight=a&q=tasks&highlight=b&ref=manual"),
                    url + "?q=tasks&ref=manual",
                )

    def test_highlight_is_preserved_outside_python_documentation_html(self):
        for url in (
            "https://example.org/3/index.html?highlight=tasks",
            "https://docs.python.org.example.org/index.html?highlight=tasks",
            "https://docs.python.org/3/search?highlight=tasks",
        ):
            with self.subTest(url=url):
                self.assertEqual(normalize_url(url), url)
