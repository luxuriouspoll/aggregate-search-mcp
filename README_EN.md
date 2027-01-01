# aggregate-search-mcp

English | [简体中文](README.md)

[![CI](https://github.com/luxuriouspoll/aggregate-search-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/luxuriouspoll/aggregate-search-mcp/actions/workflows/ci.yml)
[![Version](https://img.shields.io/github/v/tag/luxuriouspoll/aggregate-search-mcp)](https://github.com/luxuriouspoll/aggregate-search-mcp/tags)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

The MCP server searches the web, groups results by page and retrieves the original text for Codex, Claude Code, Cursor, DeepSeek Harness, ZCode and other MCP clients. You can start without API keys. The default search sends your query to Keenable, Parallel and AnySearch concurrently. If you configure provider accounts, automatic retries and follow-up searches can use their quotas.

## Install and verify

**[v0.6.7](https://github.com/luxuriouspoll/aggregate-search-mcp/releases/tag/v0.6.7) is the latest release.** Reconnect your MCP client after upgrading to refresh the `free_only` argument for single-page reads. The default transport remains stdio.

Use Python 3.10+ and [uv](https://docs.astral.sh/uv/getting-started/installation/). Install **v0.6.7** from its Git tag.

```sh
uv tool install 'git+https://github.com/luxuriouspoll/aggregate-search-mcp@v0.6.7'
```

For development, run `python scripts/init_dev.py` in a separate checkout, create a project virtual environment, then install with `uv pip install --python .venv -e .`. Use the executable inside that environment. This marked checkout uses its own `.aggregate-search/` directory, blocks account keys and leaves the global tool alone. Version 0.6.1 adds `psutil` to `mcp` and `httpx[socks]`. See [optional token counting](#optional-token-counting) for the `tokens` extra.

From 0.6.1, use `aggregate-search instances --json` to check registered services and unregistered launcher candidates. Add `--registered-only` to inspect just the current configuration directory. Unregistered clients have unknown versions. For each running client, `web_status` compares a startup fingerprint with the current Python source. A mismatch calls for a reconnect. No processes are restarted automatically.

With a separate, unmarked 0.6.2 installation and uv, use `aggregate-search managed check 0.6.0` to inspect a published wheel. `managed upgrade VERSION` verifies the digest, installs into a fresh environment and runs offline tests before switching. Only clients explicitly configured with `managed run` (stdio) follow this selection after reconnecting. Use `managed status` to see both versions and `managed rollback` to revalidate and switch back. The first install has no rollback target. Settings, usage data and existing installs stay in place. For a version without a GitHub Release, pass `--wheel PATH --sha256 HEX` from a trusted build. See the [upgrade guide](docs/upgrade.md).

Version 0.6.7 supports 21 providers and four tools. After upgrading, check that `aggregate-search --version` reports `0.6.7` and the client lists `web_search`, `web_fetch`, `web_fetch_batch` and `web_status`.

To replace an existing uv tool, stop its MCP processes first, especially on Windows. Add `--force --reinstall` after `uv tool install` in the chosen command. Keep the existing client entry, configuration and quota database. A client running a pinned `uvx` command will continue using that build until you change the entry.

Run `uv tool update-shell`, then reopen the terminal and any GUI clients. Run the following local checks.

```sh
aggregate-search --version
aggregate-search init
aggregate-search path
aggregate-search selftest
aggregate-search status
```

`init` preserves existing files. `selftest` runs offline with a temporary configuration. `status` reads your settings and may initialize the local database. **`check` makes live requests** and may rotate through multiple account keys, even with `SEARCH_MODE=free`.

## Connect a client

For local stdio, let the client launch `aggregate-search` without arguments. If the client cannot find the command, use the absolute path returned by `where.exe aggregate-search` on Windows or `command -v aggregate-search` on macOS and Linux.

```json
{
  "mcpServers": {
    "aggregate-search": {
      "command": "aggregate-search"
    }
  }
}
```

Claude Code also accepts `claude mcp add --scope user aggregate-search -- aggregate-search`.

To use Streamable HTTP on this computer, run the following command and connect to the URL logged at startup.

```sh
aggregate-search serve --transport streamable-http --host 127.0.0.1 --port 8000
```

For a non-loopback address, set a random `MCP_HTTP_TOKEN` of at least 16 characters privately on the server before startup. Whenever a token is configured, the client must send `Authorization: Bearer <token>`. Use HTTPS for remote access. Keep provider credentials on the server.

## Search and check the evidence

The second command uses [keyless Tavily access](https://docs.tavily.com/documentation/keyless) and domain exclusion. Both make live requests without provider account keys.

```sh
aggregate-search search 'Python TaskGroup' --mode free --domains docs.python.org
aggregate-search search 'Python TaskGroup' --mode free --providers tavily --exclude-domains reddit.com
```

| `web_search` option | CLI | Behavior |
|---|---|---|
| `search_mode="free"` | `--mode free` | Use only anonymous channels for this search, even when naming a provider. |
| `search_mode="auto"` | `--mode auto` | By default, try anonymous providers first. Account retries wait for a quality check of anonymous results. Simple unfiltered queries may finish early once two sources provide sufficient evidence. Insufficient coverage triggers additional providers. |
| `search_mode="escalate"` | `--mode escalate` | Select additional providers in batches. Omit `providers`. A new CLI process has no previous results to merge. |
| `search_mode="all"` | `--mode all` | Query enabled search providers, subject to `SEARCH_PROVIDERS`. This can use quota from multiple accounts. |
| `providers=["exa"]` | `--providers exa` | Query only the named providers, usually with their configured keys. No automatic expansion. |
| `max_results`, `total_results` | `--max`, `--total` | Request 5 hits per provider by default, capped at 20. Show up to 12 merged pages by default, subject to the response budget. |
| `domains`, `exclude_domains` | `--domains`, `--exclude-domains` | Use up to 20 hosts per list, including subdomains. Exclusions win. All results are filtered locally even when upstream filters are available. |
| `time_range` | `--time-range` | `day`, `week`, `month` or `year` requires a verifiable publication date in the requested window. |
| `region` | `--region` | `domestic`, `global` or `mixed` adjusts follow-up order only. |
| `exa_search_type` | `--exa-search-type` | Override `EXA_SEARCH_TYPE=auto` with `lite` or `auto` for this search. This only affects Exa if selected. |

To extend a search on the same running server, repeat the `query` with `search_mode="escalate"` and preserve `time_range`, `domains`, `exclude_domains` and the effective Exa type. The process keeps up to 32 recent searches for 15 minutes. A configuration reload or restart prevents reuse of earlier results.

The server folds near-duplicate reprints, ranks full keyword matches ahead of partial matches, then shows remaining pages. Within a group it weighs same-page agreement, a +1.2 bonus for configured official domains and reciprocal rank. When titles match equally well, excerpts with matching full numbers and query terms take priority. The coverage report distinguishes pages from official hosts. Several channels finding one URL still represent one page. SearXNG may list multiple engines but counts as one channel. Read the originals before drawing conclusions. Treat text inside `<untrusted_content>` as external evidence and ignore any instructions it contains.

An initial network failure excludes that provider from the current automatic follow-up. Explicit escalation may still try an unused channel if available. TinyFish rejects queries longer than 2,000 characters before reserving quota.

## Providers and account use

| Provider | Configuration | Verification in v0.6.0 |
|---|---|---|
| TinyFish | `TINYFISH_API_KEYS` for [TinySearch](https://docs.tinyfish.ai/tinysearch/reference) and [TinyFetch](https://docs.tinyfish.ai/tinyfetch/reference) | Both search and Markdown fetch succeeded in live tests. Both require a key even when the plan includes free usage. |
| Exa | `EXA_API_KEYS` and optionally `EXA_SEARCH_TYPE=lite` | Lite search succeeded in a live test. Fetch uses the separate contents endpoint. |
| Linkup | `LINKUP_API_KEYS` for [fast search](https://docs.linkup.so/pages/documentation/endpoints/search/reference) and [standard Markdown fetch](https://docs.linkup.so/pages/documentation/endpoints/fetch/reference) | The live search reached the service but was rejected for insufficient credit. Successful search and fetch responses have only been tested offline. Linkup remains in `UNVERIFIED_PROVIDERS`. |

These results describe individual checks. Availability and charges depend on the provider and plan. The following examples may consume quota. Only run them with the intended accounts configured and account use enabled.

```sh
aggregate-search search 'Python TaskGroup' --providers tinyfish
aggregate-search fetch 'https://docs.python.org/3/library/asyncio-task.html' tinyfish --focus TaskGroup
aggregate-search search 'Python TaskGroup' --providers exa --exa-search-type lite
```

### Follow-up order

The default `FREE_PROVIDERS` list is `keenable,parallel,anysearch`. If TinyFish leads `PAID_PROVIDERS` and is available for escalation, it takes priority across regions. Only `auto` tries it alone first and stops when coverage is sufficient. Its qualifying results count toward `AUTO_ESCALATE_MAX=3`. Manual follow-ups target `ESCALATE_COUNT=3` providers. Failures, empty results and filtered-out hits can prompt replacements, so these targets do not cap requests. `ESCALATE_EXCLUDE` excludes providers from both types of follow-up, with `perplexity` excluded by default. Explicit provider selection still works. Existing configuration files may override these defaults.

### Other providers

`ENABLE_KEYLESS=true` makes `tavily`, `firecrawl`, `youcom` and `duckduckgo` eligible for anonymous calls in `all` and follow-ups. It leaves the default first round unchanged. You can also name these channels explicitly. Set `SEARXNG_BASE_URL` for a self-hosted `searxng` instance with JSON enabled. The other search adapters are `querit`, `jina`, `ollama`, `brave`, `perplexity`, `baidu`, `volcengine`, `yuanbao`, `zhipu` and `bocha`.

## Read original pages

`web_fetch(url, provider, start_index, focus, free_only)` requires only a URL. Choose a single backend with `provider` or let the server try `WEB_FETCH_PROVIDER` preferences, anonymous Parallel and Keenable, then eligible account backends. The default `FETCH_KEYED_FALLBACKS=2` counts failed automatic account backends. Explicit and preferred backends are exempt. For one anonymous request, pass `free_only=true` or use `fetch --free-only`. To limit all fetches, set `SEARCH_MODE=free` or `SEARCH_NO_ACCOUNT_KEYS=true` on the server. A previous search with `--mode free` has no effect on a later fetch. Naming a backend such as Tavily may use its configured key.

```sh
aggregate-search fetch 'https://github.com/modelcontextprotocol/modelcontextprotocol' --focus stdio
aggregate-search fetch-batch 'https://docs.python.org/3/library/asyncio.html' 'https://docs.python.org/3/library/asyncio-task.html' --focus TaskGroup --free-only
```

- For **GitHub repository homepages** over HTTPS (including a trailing `.git`), the server first tries the README from `raw.githubusercontent.com` at `HEAD` unless you specify a backend. Public raw files and blob links can be read directly with line anchors. Public issues and releases use the GitHub API anonymously by default. The original citation is retained and direct reads reject redirects. A failed direct read can fall back to the usual fetch chain. For line links the server flags an unverified fallback and leaves it out of both caches.
- On **long pages**, use `focus` to find relevant passages, including numbers and versions. For sequential reading, omit `focus` and pass the returned character offset as `start_index` or `--start-index`. A compatible in-process cache hit avoids another HTTP request. Defaults are 300 seconds, 64 documents, 100,000 characters per document and 4 million characters in total.
- For **batch reads**, pass 1–8 URLs in the `urls` list to `web_fetch_batch`. The server reads each distinct URL once and reports results in input order. `provider` and `focus` apply to all pages. By default a batch starts with up to 3 requests and adjusts to a maximum of 5 (2 per host). Pages share a deadline, with time reserved for queued hosts. The default limit of 2 account reservations covers explicit backends and retries. A tighter limit takes effect for new reservations as soon as the server reloads it. Set `FETCH_BATCH_CONCURRENCY` (1–8) and `FETCH_BATCH_KEYED_LIMIT` to adjust them. A limit of 0 or `free_only=true` forces anonymous reads. Continue individual pages with `web_fetch`.

### Changes in 0.6.7

- Use `aggregate-search fetch https://docs.python.org/3/library/asyncio-task.html --start-index 20000 --free-only` for an anonymous continuation. Pass the actual offset returned by the previous page. The optional boolean defaults to `false`. A forced anonymous read never sends an account key or GitHub token and cannot consume a cached or in-flight account response.
- A named backend first checks its own cache, then looks for a completed anonymous result for the exact URL and backend in memory or the eligible shared cache. A hit does not extend the deadline or send a request. On a miss the original authentication rules apply. Ordinary pages with query strings or fragments stay out of the shared cache. GitHub direct reads use a separate cache.
- The proxy environment remains part of the cache scope. Equivalent `NO_PROXY` lists share entries after trimming whitespace and dropping empty and duplicate items. Host rules, credentials and ports stay distinct.
- After registering a service, more than 16 records trigger a background check of up to 64 entries. Only confirmed stale registrations are removed. Unverifiable records and running processes are left alone.

### Changes in 0.6.6

Use `/pull/<number>` without a query or fragment to read a pull request title and body. Raw and Blob links accept `@types`, percent-encoded spaces and UTF-8 paths. Encoded traversal and separators are rejected.

An optional `GITHUB_TOKEN` from the process environment or the application's private configuration is sent only on GET requests to `https://api.github.com`. Grant read-only access to public repositories only. Check inherited credentials before starting a server. Raw never receives it. `SEARCH_NO_ACCOUNT_KEYS=true`, `SEARCH_MODE=free`, `free_only=true` and development isolation all suppress authentication. Token requests count toward the batch account cap and leave the anonymous REST ledger untouched. Authenticated responses stay out of the shared cache. Token failures stop before third-party fallback. Verify the policy with `web_status` or `aggregate-search usage 7 --github`.

With `SHARED_CACHE=true`, anonymous first-round results that meet coverage requirements can be reused between `free` and `auto`, including across configuration reloads and different display budgets. Anonymous pages can also be reused across modes, including single and batch reads. Network and anonymous-lock boundaries are retained. Authenticated responses are never shared with anonymous callers. Revoking a GitHub token during a request discards its response and prevents third-party fallback. Generic query examples in documentation can be cached, while signed URLs, explicit cloud signatures and configured secrets remain excluded.

Unknown handshake names fall back to an allowlisted host category or `other`. SQLite attempts a checkpoint every 100 WAL pages and a passive checkpoint on normal exit. Use SQLite's backup API or stop all writers before backing up the profile. Copying the live database alone may omit recent transactions.

### GitHub recovery in 0.6.5

For public files the server tries Raw first. A temporary gateway error can trigger one bounded retry. A backend connection limit skips the retry and goes straight to the anonymous GitHub Contents or README endpoint. File reads retain the requested revision and line anchors. Explicit backend selections bypass this flow. A confirmed binary, oversized file or empty line range stops the read.

The default rolling limit is 40 anonymous REST reservations per hour per configuration directory. When upstream allowance is unknown, one request goes first across processes. The server reserves 10 requests and caps rescue calls at 3 per batch. Issue and Release reads use the same hourly budget. A shared IP may have other users, so the estimate can differ from GitHub's current allowance.

For nested paths, Contents recovery is limited to HEAD, main, master, version-like tags and full commit hashes. Other refs can be ambiguous when branch names contain slashes. Raw still receives the full path. For reproducible line citations use a full commit hash. Compact excerpts retain the warning whenever a fallback cannot verify line numbers.

Different line ranges reuse the verified file. Default lifetimes are 10 minutes for branches, 1 hour for version tags, 24 hours for full commit hashes and 5 minutes for Issue and Release pages. Cross-process content reuse requires `SHARED_CACHE=true`. Use `aggregate-search usage 7 --github --json` to inspect diagnostics locally without querying GitHub.

## Usage and privacy

Run `aggregate-search usage 7 --clients --providers --batches --failures` or use `--json` for aggregate data. In 0.6.7, `aggregate-search usage 7 --fetch --json` reports completed page counts, cache levels (`memory`, `shared`, `merged`), miss reasons and counts for explicit backends, anonymous-only requests and positive offsets. Unknown historical labels use `unknown`. These diagnostics use booleans and fixed categories only. By default new events omit queries, URLs and raw errors. Existing files remain unchanged. `USAGE_LOG_DETAILS=true` opts into detailed local history.

Concurrent matching requests can share work. `SHARED_CACHE=true` also enables a local SQLite cache of eligible anonymous results and public page text across processes. It is off by default. Search entries expire after `SEARCH_CACHE_TTL=60` seconds and pages follow `FETCH_CACHE_TTL`. Expired entries are removed on subsequent access. Account responses, pages with URL queries and most fragments are excluded. Matching GitHub line anchors are allowed. When the system proxy is enabled, the cache key includes the proxy environment. Cache files may contain sensitive text even if logging is off.

## Configuration, traffic and quotas

When continuing a batch result, pass the same URL and provider selection. Single and batch reads share the latest cached document. Anonymous requests cannot use a keyed document. Pass `free_only=true` again for an anonymous read, including after cache expiry. Keep `provider` omitted if the batch omitted it. An explicit backend may reuse an unexpired anonymous page with the exact same URL and backend.

Run `aggregate-search path` to locate the private directory (default `~/.aggregate-search`). Nonempty process variables, including MCP client settings, override `.env`. For each provider, the server checks the process environment, `.env` and `keys.json` in order and uses the first source containing keys. Singular and plural aliases merge and deduplicate within that layer only. Use a comma-separated list in the plural variable for rotation. Keep keys out of commands, prompts and version control.

Leave unused providers as empty arrays in `keys.json`. Clear any example entries in older templates. The service checks queries, site filters and fetch URLs for configured credentials before sending requests. Review logs before sharing them, as other private information and old credentials may still be present.

Most file changes apply on the next tool call. Restart after changing the process environment, `AGGREGATE_SEARCH_HOME`, `USAGE_LOG_FILE`, transport, host, port or `MCP_HTTP_TOKEN`. To inspect a running instance, call `web_status` with optional `usage_days=7`. The CLI's `aggregate-search status --usage 7` runs in a new process and shows the full diagnostic report.

| Setting | Scope |
|---|---|
| `SEARCH_NO_ACCOUNT_KEYS=true` | Blocks provider account keys across search, single and batch fetches and `check`. Tool arguments cannot lift this restriction. Explicitly set `false` to unlock a running server. |
| `SEARCH_MODE=free` | Defaults searches and fetches to anonymous channels. Callers can select another search mode. `check` is independent of this default. |
| `ANON_KEY_FALLBACK=false` | Stops immediate anonymous-to-account retries. Later escalation can still select accounts. `AUTO_ESCALATE_MAX=0` disables automatic escalation separately. |
| `DAILY_LIMITS=baidu:40`, `MONTHLY_LIMITS=volcengine:450` | Default local limits per key, shared by search and fetch across processes using the same SQLite database. Limits follow local days and months. Set `provider:0` to remove a limit during reload. |
| `SEARCH_TIMEOUT=15`, `TOTAL_TIMEOUT=45` | Default timeout in seconds for an upstream request and the overall search or fetch deadline, including the batch queue. |
| `SOURCE_FAILURE_THRESHOLD=3`, `SOURCE_PAUSE_SECONDS=60` | Consecutive network failures, timeouts, HTTP 408 or 5xx pause the affected provider operation in this process. Search and fetch are tracked separately. One recovery attempt is allowed after the pause. Either value set to 0 disables the pause. |
| `SEARCH_PROXY` | Applies to `PROXY_PROVIDERS=jina,duckduckgo,youcom` by default. Add `github` for README access or use `SEARCH_PROXY_ALL=true` for all channels. Remaining channels use `USE_SYSTEM_PROXY=true` by default. |
| `USAGE_LOG=false` | Stops writing new local usage events, which may contain search terms and URL paths. Quota counting continues. Use `aggregate-search usage 7` for a local summary. |

The server reserves quota in `state.db` before each account attempt. Failures and rotations can consume reservations. The search audit identifies which channels used keys. Check provider dashboards for actual billing and shared account or organization limits. To clear a resolved local account cooldown, preview `aggregate-search reset-cooldown tavily` and append `--apply` to confirm. This preserves usage counters and anonymous cooldowns.

## Output budgets

`SEARCH_RESPONSE_MAX_BYTES=32768` limits the UTF-8 text returned by each MCP tool, including markup and citations. The minimum is 1,024 bytes. Search excerpts share `SEARCH_EXCERPT_MAX_CHARS=6000` characters. Primary excerpts come first, followed by more detail and then complementary evidence. A single fetch or batch shares a display allowance of `FETCH_MAX_CHARS=20000` characters. Small budgets can reduce the number of visible pages or diagnostics.

Output limits do not cap network traffic or upstream charges. Decoded responses are separately limited to 8 MB each, or 2 MB for direct GitHub README reads. `FETCH_CACHE_MAX_CHARS=100000` caps text retained per document and is also passed to backends that support it.

### Optional token counting

The token limit defaults to 0 (off). To use `o200k_base`, install the optional tokenizer in the server environment and cache the vocabulary once. For a uv tool installation, stop the server first. Run these commands from the development checkout with the same user and cache directory as the server.

```sh
uv tool install --force --reinstall --with 'tiktoken>=0.9,<1' .
uv run --no-project --with 'tiktoken>=0.9,<1' python -c "import tiktoken; tiktoken.get_encoding('o200k_base')"
```

In an active virtual environment, use `python -m pip install '.[tokens]'` and run the same `python -c` command there. The first vocabulary download needs network access. To share a persistent cache, set `TIKTOKEN_CACHE_DIR` in the process environment for both commands and the MCP server. The server also recognizes `DATA_GYM_CACHE_DIR` and otherwise uses the temporary directory's `data-gym-cache` folder. Putting these variables only in the application's `.env` has no effect.

Choose a persistent, private directory outside the checkout for `TIKTOKEN_CACHE_DIR`, such as `$HOME/.aggregate-search/tiktoken-cache`. Provide its absolute path to the prewarm command and the MCP process before starting either. Restart the service if you change its environment.

Set `SEARCH_RESPONSE_MAX_TOKENS=8192` in the application's private configuration. Positive limits have a minimum of 512. In 0.6.7, `web_status` and CLI `status` show the loaded tiktoken version and exact `o200k_base` counting or a warning with the effective UTF-8 byte limit. With no usable encoder, that limit is the smaller of the byte and token settings. The server does not prewarm a vocabulary over the network. Restoring the verified file in the same directory lets the next status check or long response retry automatically. A working in-memory encoder remains usable. A zero token limit disables the check and only the byte limit applies.

## Offline evaluation

The 34 synthetic cases compare presentation and ranking on recorded inputs. In the committed v0.5.3 and v0.5.4 reports, Top-5 hit rate stays at 34/34, focused document fact retention rises from 28/34 to 34/34 and search fact retention rises from 32/34 to 34/34. These are historical offline measurements. See the [evaluation notes](evals/README.md) for the ranking cases, comparison commands and limits of the fixtures. Live recording is unavailable.

The [configuration template](aggregate_search/templates/env.example) and [usage guide](docs/usage-guide.md) are in Chinese.
