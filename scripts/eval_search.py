"""Offline synthetic response replay. Never reads user keys or makes HTTP requests."""
import argparse
import asyncio
import hashlib
from html import unescape
from importlib.util import find_spec
import inspect
import json
from pathlib import Path
import re
import sys
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))
from scripts.offline_env import offline_env


def select_source(parser, root):
    """Fail closed if Python would silently replay another checkout or the installed package."""
    root = root.resolve()
    package = root / "aggregate_search"
    init = package / "__init__.py"
    if not init.is_file() or not (package / "server.py").is_file():
        parser.error("--source-root must point to an aggregate-search-mcp source directory")
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(root))
    spec = find_spec("aggregate_search")
    if not spec or not spec.origin or Path(spec.origin).resolve() != init.resolve():
        parser.error("Could not load aggregate_search from --source-root")


def numbered_evidence(text):
    """Read numbered citations and their excerpts in both full and compact reports."""
    parts = re.split(r'(?m)^\d+\. <untrusted_content [^>]*\burl="([^"]+)">(?=\[.*\]\(https?://)', text)
    for url, block in zip(parts[1::2], parts[2::2]):
        # Full responses wrap each excerpt separately. Compact ones may use the link's wrapper.
        excerpts = re.findall(r'(?m)^   - (?:<untrusted_content [^>]*>)?.+?: (.*)</untrusted_content>$', block)
        yield unescape(url), excerpts


async def replay(cases):
    from aggregate_search import __version__, config, server
    from aggregate_search.providers import CallRecord
    from aggregate_search.providers.base import FetchResult, SearchResult, normalize_url, truncate
    rows = []
    for case in cases:
        started = time.perf_counter()
        groups = {}
        for row in case['results']:
            groups.setdefault(row['source'], []).append(SearchResult(**row))
        records = [CallRecord(name, anon_sent=True, ok=True, count=len(items), results=items)
                   for name, items in groups.items()]

        async def fetch(name, url, anonymous=False):
            return FetchResult(name, url, content=truncate(case['body']), auth='anon')
        server._fetch_cache_clear()
        kwargs = {}
        if 'focus' in inspect.signature(server.web_fetch).parameters:
            kwargs = {'focus': case.get('focus', case['query']), 'start_index': case.get('start_index', 0)}
        with (config.use_settings(**case.get('settings', {})),
              patch.object(server, 'run_search', return_value=(groups, {}, records)),
              patch.object(server, 'run_fetch', side_effect=fetch)):
            rendered = await server.web_search(case['query'], search_mode='free')
            content = await server.web_fetch(case['acceptable_sources'][0], provider='parallel', **kwargs)
        acceptable = {normalize_url(u) for u in case['acceptable_sources']}
        hits = [(rank, excerpts) for rank, (url, excerpts) in enumerate(numbered_evidence(rendered), 1)
                if normalize_url(url) in acceptable]
        rank = hits[0][0] if hits else 0
        snippets = [snippet for _, excerpts in hits for snippet in excerpts]
        fetch_facts = case.get('fetch_facts', case['facts'])
        search_facts = case.get('search_facts', case['facts'])
        rows.append(dict(id=case['id'], kind=case['kind'], top5_hit=1 <= rank <= 5, first_rank=rank,
                         fact_retention=sum(f in content for f in fetch_facts) / len(fetch_facts),
                         search_fact_retention=sum(any(f in s for s in snippets) for f in search_facts) / len(search_facts),
                         search_chars=len(rendered), fetch_chars=len(content), keyed_requests=case['keyed_requests'],
                         replay_ms=round((time.perf_counter()-started)*1000, 2), recorded_upstream_ms=case['recorded_elapsed_ms']))
    return {'fixture_type': 'synthetic, not live quality evidence', 'source_version': __version__,
            'fixture_sha256': hashlib.sha256(json.dumps(cases, sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
            'cases': rows,
            'summary': {key: round(sum(row[key] for row in rows)/len(rows), 3)
                        for key in ('top5_hit', 'first_rank', 'fact_retention', 'search_fact_retention', 'search_chars', 'fetch_chars', 'keyed_requests', 'replay_ms')}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--compare', type=Path)
    parser.add_argument('--source-root', type=Path, default=ROOT, help='Replay the same fixtures against a baseline checkout')
    parser.add_argument('--live', action='store_true', help='Reserved opt-in for a separately budgeted live runner')
    args = parser.parse_args()
    if args.live:
        parser.error('Live evaluation requires a separately configured response recorder; offline replay is available now.')
    if args.compare:
        if not args.compare.is_file():
            parser.error('--compare must point to an existing baseline report')
        if args.output.exists() and args.output.samefile(args.compare):
            parser.error('--output and --compare must be different files')
    select_source(parser, args.source_root)
    with (offline_env(),
          patch('httpx.AsyncClient.send', side_effect=AssertionError('offline evaluation attempted HTTP')),
          patch('httpx.Client.send', side_effect=AssertionError('offline evaluation attempted HTTP'))):
        report = asyncio.run(replay(json.loads((ROOT/'evals/cases.json').read_text(encoding='utf-8'))))
    if args.compare:
        baseline = json.loads(args.compare.read_text(encoding='utf-8'))
        if (baseline.get('fixture_sha256') != report['fixture_sha256']
                or [row['id'] for row in baseline['cases']] != [row['id'] for row in report['cases']]):
            parser.error('Comparison requires reports replayed from the same fixture snapshot.')
        before = baseline['summary']
        report['delta'] = {k: round(v-before[k], 3) for k,v in report['summary'].items()}
        report['regressions'] = [after['id'] for old, after in zip(baseline['cases'], report['cases'])
                                 if any(after[key] < old[key] for key in ('top5_hit', 'fact_retention', 'search_fact_retention'))]
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    print(json.dumps({k:v for k,v in report.items() if k != 'cases'}, ensure_ascii=False, indent=2))
    return int(bool(report.get('regressions')))


if __name__ == '__main__':
    sys.exit(main())
