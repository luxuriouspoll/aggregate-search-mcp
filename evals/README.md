# Offline retrieval evaluation

The 34 cases in `cases.json` are manually constructed response snapshots. They cover long-page tail sections, GitHub features/releases, Chinese primary-source targets, reprints, independent-page comparisons, tight shared excerpt budgets, and numeric/boundary `focus` localization. URLs identify acceptable sources, while `FIXTURE_FACT` markers denote synthetic expectations. These snapshots make no claims about the current contents of the linked websites.

Each case records query, category, acceptable sources, expected facts, ranked provider results, document text, and recorded upstream cost/latency (plus optional `focus`, `start_index`, `settings`, `fetch_facts`, and `search_facts`). Replaying a fixed snapshot measures presentation and ranking behavior. Live source reliability requires separate online measurements.

```sh
python scripts/eval_search.py --output eval-run.tmp --compare evals/result-0.5.4.json
```

The runner creates a temporary configuration directory, strips ambient account/proxy environment variables before importing the app, enforces `SEARCH_NO_ACCOUNT_KEYS=true`, and blocks HTTP calls. When `--compare` is passed, `eval_search.py` verifies matching `fixture_sha256` and case IDs and fails with a non-zero exit code if any per-case `top5_hit`, `fact_retention`, or `search_fact_retention` regresses.

The current runner invokes `web_search` and `web_fetch` with simulated upstream responses. Top-5 hit rate counts acceptable URLs among the first five numbered citations actually shown after response budgeting. First rank is one-based, with zero indicating no displayed hit. A search fact must occur in an excerpt for an acceptable source. Matches in the query, title or URL alone do not count. Fetched content is scored separately. Keyed requests and recorded upstream milliseconds come from the snapshot. Replay milliseconds measure local execution only.

The new search character count includes the complete tool response, including the request audit. Older reports used a synthetic heading. For comparable lengths, replay both checkouts with the same current runner. Use a separate temporary file for each output. Passing the comparison file as output or selecting a missing source checkout is an error.

```sh
python scripts/eval_search.py --source-root /path/to/baseline-checkout --output baseline-run.tmp
python scripts/eval_search.py --output eval-run.tmp --compare baseline-run.tmp
```

Against the expanded 34-case `v0.5.3` snapshot baseline (`evals/baseline-0.5.3-expanded.json`, captured at `2ad822e`), `v0.5.4` keeps Top-5 hit rate at `34/34` (`100%`), raises focused document fact retention from `28/34` to `34/34`, and raises search fact retention from `32/34` to `34/34`.

The reserved `--live` switch exits with an explicit explanation until a separately budgeted live recorder is configured. Offline evaluation never silently sends a network request. These fixtures and reports are excluded from the runtime distributions.

## Ranking stress cases

Most of the original snapshots have fewer than five candidates. Run this additional suite to check queries where seven candidates compete for three positions.

```sh
python scripts/eval_ranking.py --check
```

The ranking script calls `web_search` with synthetic provider results. It measures the target URL at rank one and in the top three, checks for the expected excerpt on that URL, and verifies a coverage warning for a no-answer control. Use `--source-root PATH` without `--check` to inspect another checkout. The cases exercise deliberately chosen failure modes and do not estimate live search accuracy.
