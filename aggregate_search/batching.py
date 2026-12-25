"""Diversify sites before giving any host its next slot."""
import asyncio
from collections import Counter
import math
import time
from urllib.parse import urlsplit


def host(url):
    try:
        return (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


async def dispatch(urls, read, deadline, settings, clock=time.monotonic):
    waiting = list(urls)
    sites = {url: host(url) for url in urls}
    busy = Counter()
    started = Counter()
    tasks = {}
    pages = {}
    maximum = settings.FETCH_BATCH_CONCURRENCY
    limit = min(3, maximum)
    peak = 0
    try:
        while waiting or tasks:
            while waiting and len(tasks) < limit:
                candidates = [u for u in waiting if busy[sites[u]] < settings.FETCH_HOST_LIMIT]
                if not candidates:
                    break
                url = min(candidates, key=lambda u: (busy[sites[u]], started[sites[u]]))
                site = sites[url]
                now = clock()
                # Leave time for queued pages, even when all URLs belong to one site.
                waves = max(1, math.ceil((len(waiting) + len(tasks)) / limit),
                            math.ceil((sum(sites[u] == site for u in waiting) + busy[site])
                                      / settings.FETCH_HOST_LIMIT))
                page_end = now + max(0, deadline - now) / waves
                waiting.remove(url)
                tasks[asyncio.create_task(read(url, min(deadline, page_end)))] = (url, site, now)
                busy[site] += 1
                started[site] += 1
                peak = max(peak, len(tasks))
            if not tasks:
                break
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            good = False
            slow = False
            for task in done:
                url, site, start = tasks.pop(task)
                busy[site] -= 1
                pages[url] = task.result()
                if isinstance(pages[url], str) or clock() - start >= settings.FETCH_ATTEMPT_TIMEOUT:
                    slow = True
                else:
                    good = True
            if slow:
                limit = max(min(2, maximum), limit - 1)
            elif good:
                limit = min(maximum, limit + 1)
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
    return pages, peak
