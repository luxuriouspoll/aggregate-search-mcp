"""Offline ranking stress cases. Synthetic snippets, not live accuracy estimates."""
import argparse
import asyncio
from pathlib import Path
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))
from scripts.eval_search import numbered_evidence, select_source
from scripts.offline_env import offline_env


# Reuse each seven-page pool across queries, including queries where consensus is
# right. The order in each provider's list is its upstream rank. A second snippet
# on the same page models a provider returning a different part of the document.
POOLS = [
    ({
        "tasks": ("docs.python.org/3/library/asyncio-task.html", "Coroutines and tasks",
                  "TaskGroup provides an implicit await when the context exits.",
                  "取消传播与协程清理，示例使用 try/finally 释放资源。"),
        "events": ("docs.python.org/3/library/asyncio-eventloop.html", "Event loop",
                   "Low-level methods for scheduling callbacks and network I/O."),
        "streams": ("docs.python.org/3/library/asyncio-stream.html", "Streams",
                    "High-level primitives for working with network connections."),
        "groups": ("docs.python.org/3.11/library/exceptions.html", "ExceptionGroup",
                   "Added in 3.11. Multiple exceptions can be raised together."),
        "errors": ("docs.python.org/3.12/library/exceptions.html", "ExceptionGroup",
                   "Python 3.12 exception hierarchy and subclassing guidelines."),
        "threads": ("example.org/threads", "Worker pools", "ThreadPoolExecutor tutorial."),
        "pending": ("example.org/wait", "Waiting for completion", "Pending and done sets."),
    }, [
        ("tasks", "events", "streams", "groups"),
        ("tasks", "streams", "errors", "threads"),
        ("tasks", "events", "pending"),
    ], [
        ("TaskGroup", "tasks", "implicit await"),
        ("ExceptionGroup 3.11", "groups", "Multiple exceptions"),
        ("取消传播", "tasks", "协程清理"),
        ("forkserver", None, None),  # No relevant page. Check the coverage warning separately.
    ]),
    ({
        "retry": ("developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/Retry-After",
                  "Retry-After", "HTTP header with a delay in seconds or a date."),
        "busy": ("developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Status/503",
                 "HTTP 503", "Service Unavailable during temporary overload."),
        "proxy": ("example.org/proxy", "HTTP proxy", "Gateway and upstream error codes."),
        "limit": ("developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Status/429",
                  "HTTP 429", "Too Many Requests in a given time window."),
        "log": ("example.org/log", "HTTP client log", "Ticket 1429: connection reset."),
        "cache": ("example.org/cache", "HTTP 缓存", "条件请求与缓存验证。"),
        "auth": ("example.org/auth", "HTTP 401", "Authentication required."),
    }, [
        ("retry", "busy", "proxy", "cache"),
        ("retry", "proxy", "limit", "log"),
        ("retry", "proxy", "busy", "auth"),
    ], [
        ("Retry-After", "retry", "delay in seconds"),
        ("HTTP 429", "limit", "Too Many Requests"),
        ("HTTP 缓存", "cache", "条件请求"),  # Sharing a generic term can still fool lexical ranking.
    ]),
    ({
        "charge": ("gov.cn/charging", "充电设施", "充电设施建设规划和站点布局。"),
        "overview": ("example.org/auto", "汽车行业动态", "新能源汽车行业发展简报。"),
        "old": ("miit.gov.cn/old", "新能源汽车补贴", "2023 年申报材料清单。"),
        "tax": ("gov.cn/tax", "购置税", "车辆购置税申报流程。"),
        "rules": ("example.org/rules", "新能源汽车补贴", "2024 年补贴申请指南。"),
        "sales": ("example.org/sales", "销量统计", "年度乘用车销量排行。"),
        "battery": ("example.org/battery", "动力电池", "回收网点目录。"),
    }, [
        ("charge", "overview", "old", "sales"),
        ("overview", "charge", "tax", "battery"),
        ("overview", "rules", "old"),
    ], [
        ("充电设施", "charge", "站点布局"),
        ("新能源汽车补贴 2024", "rules", "申请指南"),
        ("购置税 申报流程", "tax", "申报流程"),
    ]),
]


async def replay(check=False):
    from aggregate_search import config, server
    from aggregate_search.providers import CallRecord, SearchResult

    scores = []
    print("Synthetic offline stress cases only | 7 candidates, 3 shown | rank / target excerpt")
    for pages, orders, queries in POOLS:
        groups = {}
        for provider, order in zip(("parallel", "keenable", "anysearch"), orders):
            groups[provider] = []
            for rank, key in enumerate(order):
                path, title, *snippets = pages[key]
                snippet = snippets[-1] if provider == "keenable" else snippets[0]
                groups[provider].append(SearchResult(provider, "https://" + path, title, snippet, rank))
        records = [CallRecord(name, anon_sent=True, ok=True, count=len(rows), results=rows)
                   for name, rows in groups.items()]
        for query, target, fact in queries:
            budget = 120 if query == "取消传播" else 6000
            with config.use_settings(SEARCH_EXCERPT_MAX_CHARS=budget), patch.object(
                server, "run_search", return_value=(groups, {}, records)
            ):
                text = await server.web_search(query, search_mode="free", total_results=3)
            # Only count numbered evidence and its own excerpt, never the query or consensus header.
            evidence = list(numbered_evidence(text))
            urls = [url for url, _ in evidence]
            if len(urls) != 3 or "归并后 **7 个页面**" not in text:
                raise RuntimeError(f"Unexpected result set or output format for {query}")
            if target is None:
                warned = "建议补充搜索" in text
                print(f"{query}: no-answer control, gap reported = {warned}")
                if check and not warned:
                    raise SystemExit("Missing coverage warning on the no-answer control")
                continue
            expected = "https://" + pages[target][0]
            rank = urls.index(expected) + 1 if expected in urls else 0
            hit = bool(rank and any(fact in snippet for snippet in evidence[rank - 1][1]))
            scores.append((rank == 1, bool(rank), hit))
            print(f"{query}: {rank or '>3'} / {'yes' if hit else 'no'}")
    print(" | ".join(f"{name} {sum(values)}/{len(scores)}" for name, values in
                     zip(("Top1", "Top3", "excerpt@3"), zip(*scores))))
    if check and not all(all(row) for row in scores):
        raise SystemExit("Ranking or excerpt regression. See individual cases above.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, default=ROOT)
    parser.add_argument("--check", action="store_true", help="Require the target and excerpt at current baseline quality")
    args = parser.parse_args()
    select_source(parser, args.source_root)
    with (
        offline_env(),
        patch("httpx.AsyncClient.send", side_effect=AssertionError("offline replay attempted HTTP")),
        patch("httpx.Client.send", side_effect=AssertionError("offline replay attempted HTTP")),
    ):
        asyncio.run(replay(args.check))


if __name__ == "__main__":
    main()
