# Design typeahead / search autocomplete

**Source:** none (original notes). Written in my own words from general practice, so treat as one reasonable answer. Checked via search summaries (not read in full): several typeahead write-ups such as [techinterview.org](https://techinterview.org/system-design-typeahead-autocomplete/) and [aman.ai](https://aman.ai/sysdes/typeahead/), which broadly agree on top-K stored per trie node or prefix, an offline rebuild with an atomic swap, and client debounce (they disagree on the window: 100-200 ms), and Elastic's description of the completion suggester (a prefix-only lookup over an in-memory finite state transducer built per segment). These are interview write-ups, not production benchmarks; all volumes and sizes here are my planning assumptions.

![architecture](architecture.png)

When you type "ne" into a search box, a dropdown shows "netflix", "new york", "news" before you finish. That is typeahead (autocomplete): suggest likely full queries from what has been typed so far, on every keystroke. It is hard because it must feel instant (the list must arrive before the next key press), it receives several requests per search rather than one, the candidate set is every query ever typed, and the suggestions must be fresh enough to catch a breaking event, safe (no offensive text) and private (no leaking one user's searches to another).

## Scope

- **In:** suggestions for a prefix, ranking, the pipeline that builds them from query logs, trending, light personalisation, blocklist, typo tolerance, multiple languages.
- **Out:** the search results page itself, spell-correcting a finished query (see [39-search-ranking](../39-search-ranking/)), voice input, product-name autocomplete from the catalog.
- **Functional:** return the top 5-10 completions for a prefix; update as the user types; respect language/region; optionally show personal recent searches.
- **Non-functional:** p99 under ~100 ms from the user's device (so ~20-30 ms at the server); very high availability, but suggestions may be slightly stale; popular-query changes visible in under an hour, breaking trends in minutes; zero offensive suggestions.

## Entities

Query string (normalised: lowercase, trimmed), Prefix (any leading substring), Query stats (query, count per time bucket, last seen), Suggestion (text, score, source: global/trending/personal), Blocklist entry, User history (recent queries, opt-in), Snapshot (a versioned, immutable build of the prefix → suggestions data).

## Estimates (assumptions, not measurements)

| Item | Math | Result | Implication |
|---|---|---|---|
| Searches | 200M DAU × 5 = 1B/day ÷ 86,400 | ~11.6k searches/s | the easy part |
| Typeahead requests | each search sends ~6 requests after debounce (a ~12-char query typed fast would be 12) → 6B/day ÷ 86,400 ≈ 70k/s; peak ×3 | ~210k/s | typeahead traffic is ~6× search traffic, so it must be cheap and cacheable |
| Cache hit | prefixes of length 1-3 are only ~18k distinct values (26 + 26² + 26³ = 18,278 for letters) and, with popular longer prefixes such as "new york", dominate traffic; assume a 70% edge/CDN hit rate (an assumption, measure it) | origin ~63k/s at peak | short and head prefixes are the hot keys |
| Distinct queries | 1B searches/day, long tail; keep queries seen ≥ 5 times in 30 days → ~200M | ~200M queries | pruning the tail shrinks storage by ~10× |
| Prefix table | 200M queries × ~20 chars; assume ~1B distinct prefixes (long prefixes of tail queries are mostly unique) × (key ~20 B + 10 ids × 4 B + overhead ≈ 100 B) | ~100 GB | fits in RAM across 8 shards of ~12 GB, each replicated 3×; capping prefix length (say 20) and skipping prefixes with ≤ K completions shrinks it further |
| Query log | 1B × ~100 B | ~100 GB/day | batch pipeline territory |

## API

```
GET /v1/suggest?q=ne&lang=en&region=US&limit=8
Headers: X-Session: s_81 (optional, for personalisation)
→ 200 Cache-Control: public, max-age=300   (private, max-age=60 if personalised)
{ "prefix": "ne", "snapshot": "2026-12-20T10", "suggestions": [
   {"text":"netflix",   "score": 9.1, "source":"global"},
   {"text":"new york",  "score": 7.4, "source":"global"},
   {"text":"news",      "score": 3.3, "source":"global"},
   {"text":"new york marathon route", "score": 2.9, "source":"trending"} ] }

POST /v1/search-log {"q":"new york","selected_suggestion":2,"typed":"ne","ts":...}   // feeds the pipeline
```

Typeahead is a plain cacheable GET, so a CDN or edge cache can answer without touching our servers. The log call is fire-and-forget (204) so it never slows the UI.

## Data model

Three ways to hold prefix → suggestions:

| Structure | How it works | Verdict |
|---|---|---|
| Trie (prefix tree), walk and collect | each node is one character; to answer, walk to the prefix node and search its whole subtree | too slow: a node like "s" has millions of descendants |
| Trie with **top-K stored at every node** | each node keeps its best K completions, so the answer is just the node's list | fast reads (O(length of prefix)), costly updates |
| **Prefix hash table** `prefix → [top-K]`, rebuilt offline | same data flattened into key → value, no tree walking | simplest to shard, cache, ship as a file; chosen |

Example of the table (counts are monthly search counts, illustrative):

| Prefix | Top suggestions (score) |
|---|---|
| `n` | netflix 9.1M, new york 7.4M, nfl 6.0M, nike 4.2M |
| `ne` | netflix 9.1M, new york 7.4M, news 3.3M, nest 1.1M, new balance 1.0M |
| `new` | new york 7.4M, news 3.3M, new balance 1.0M, new yorker 0.6M |
| `new y` | new york 7.4M, new yorker 0.6M, new york times 0.5M |

Each node holds ids of queries rather than copies of text; a `query_id → text, score, flags` table stores text once. Because "new york" is in the lists of `n`, `ne`, `new`, `new `, `new y` and so on, space is multiplied by the query length, which the ~100 GB estimate already includes. Live stats are kept separately: `query_stats(query, day, count)` in the lake.

## Walkthrough: typing "new york"

1. The user types **n**. The client has debounce (wait ~100-150 ms of no typing) and min length 1. After the pause, it asks for `q=n`; the edge cache has it (single letters are the hottest keys) and replies in 15 ms. Dropdown: netflix, new york, nfl, nike.
2. User types **e**, then quickly **w** within 80 ms. Debounce cancels the `ne` request; the client sends only `new`. Cache hit; reply: new york, news, new balance, new yorker. The client keeps the `n`, `ne` responses in memory, so backspacing is instant.
3. User types **" y"**. `new y` is rarer, edge miss. The request reaches the shard that owns the `new` prefix, which looks up the table in memory (1 ms), merges **trending** (a 1-minute stream says "new york marathon route" is spiking) and the user's **personal** history ("new york pizza" they searched yesterday), applies the blocklist, and returns 8 items in ~12 ms server time, ~45 ms end to end.
4. The user picks "new york" at position 1. The search is logged with `typed="new y"`, which tells us suggestion quality: how many characters the user saved.

## Components and why

| Component | Choice | Why / alternative |
|---|---|---|
| Edge cache / CDN | cache GET by (prefix, lang, region) | removes ~70% of load; alternative: none, but then 210k/s hits origin |
| Suggestion service | stateless, holds the snapshot in memory (or a local Redis) | sub-ms lookups; alternatives: a Redis cluster as a shared store (adds a network hop), or the Elasticsearch/OpenSearch completion suggester (prefix-only lookup over an in-memory FST built per index segment; good when you already run it and have modest scale, but you give up control of the ranking formula, trending overlay and atomic whole-snapshot swaps) |
| Snapshot builder | Spark/Flink batch every ~1 hour from query logs | simple, rebuildable; alternative: updating the live trie in place, rejected (locking, drift) |
| Trending layer | stream job (Kafka + Flink) with 1-15 min windows | catches breaking news the hourly snapshot misses |
| Personalisation | small per-user store (recent queries) merged at request time | cheap, private |
| Blocklist | filter applied both at build time and serve time | defence in depth |
| Logging | Kafka topic of queries and selections | source for aggregation and quality metrics |

## Deep dives

### 1. Ranking: popularity, recency, trending, personalisation

Base score is a **time-decayed count**: score = Σ over days of count_day × 0.5^(age_days / half-life), with a half-life of about 7 days, so last week's query matters more than last year's without dropping evergreen queries. Example: 1,000 searches today count 1,000; the same 1,000 searches 14 days ago count 1,000 × 0.5² = 250; a day 30 ago counts 1,000 × 0.5^(30/7) ≈ 51. A steady 100 searches/day for 30 days scores about 100 × (1 − 0.5^(30/7)) / (1 − 0.5^(1/7)) ≈ 100 × 0.95 / 0.094 ≈ 1,000, so an evergreen query keeps a stable score while a one-day spike fades. Then: a **trending boost** where recent count (last 15 min) is much higher than its baseline (say ratio > 5 and a minimum absolute count, so 3 searches vs 0 does not trend); a light **personal boost** for queries the user searched before; and a **quality signal**: the fraction of times a suggestion, when shown, is picked. Keep it as a simple additive formula or a small learned model over these features, because it runs on every key press and K is tiny.

### 2. Offline aggregation pipeline

Steps (hourly): read the last 30 days of logs → normalise (lowercase, collapse spaces, strip punctuation) → drop bots and queries below a minimum count (privacy and noise) → aggregate counts with decay → filter blocklist and PII patterns (emails, card numbers) → for each query emit it to **every one of its prefixes** (map step), then for each prefix keep the top K (reduce step) → write an immutable, versioned snapshot file to object storage with a manifest and checksum. Servers download the new snapshot, load it beside the old one, then **swap an atomic pointer**; keep the previous one for instant rollback. Never mutate the serving data in place.

### 3. Freshness vs update frequency

| Layer | Latency to appear | Cost |
|---|---|---|
| Daily batch | ~1 day | cheapest |
| Hourly snapshot | ~1-2 hours | moderate, chosen for the base |
| Streaming trending overlay | 1-5 minutes | needs stream infra, small data |

The overlay is a small in-memory map `prefix → few trending queries`, refreshed every minute and merged with the snapshot list at request time. It only holds queries that passed a spike test and the blocklist, and each entry expires after ~1 hour. Cached responses must have a short TTL (1-5 min), otherwise the edge cache hides trends; the trade-off is a lower hit rate.

### 4. Serving: sharding, replication, caching, latency budget

Shard by **prefix**, not by query, so one request is answered by exactly one shard (each prefix's top-K list is self-contained, so no scatter-gather). Hash the full prefix to spread keys evenly; do not shard by first character, which makes `s` and `th` far hotter than `q`. A single hot key (`s`, `new`) cannot be split by hashing, so absorb it with the edge cache and extra replicas of that shard. If the whole table fits on one host (about 100 GB here, so it does not comfortably fit a typical host with replicas of the trending and personal layers), sharding is optional and every replica can hold everything. Replicate each shard 3× across zones; every replica holds the entire snapshot slice, so any replica can answer. Budget: client debounce 100 ms is separate; network 30-50 ms, edge cache or load balancer 5 ms, server lookup + merge + filter 10 ms, serialisation 5 ms, leaving margin under 100 ms. Short prefixes (1-2 chars) can be preloaded into the app itself.

### 5. Client behaviour

The cheapest request is the one never sent. **Debounce** 100-150 ms; **cancel** in-flight requests when new text arrives and ignore out-of-order replies (tag each with the typed prefix, drop it if it no longer matches the box); **cache** by prefix in memory for the session; reuse the longer prefix's list to filter locally when a response had fewer than K items; do not request below a minimum length for languages where one character carries a word; with IME (Chinese/Japanese input) wait for composition end rather than firing on every pinyin letter. Use HTTP/2 or keep-alive to avoid reconnect costs.

### 6. Typos and multiple languages

For typos, first try the exact prefix; if it yields fewer than K items, fall back to a **fuzzy** lookup (edit distance 1 on the prefix using a precomputed "delete one character" index) or show a "did you mean" correction. Typos are never added as suggestions by their own count unless frequent. Multi-language: build **separate tables per language/region** (`en-US`, `de-DE`, `ja-JP`), choose by the user's locale and keyboard rather than guessing from the characters, normalise Unicode (NFKC, strip accents optionally), and for languages without spaces (Chinese, Japanese) use character-level or dictionary-based segmentation for prefixes.

### 7. Personalisation and privacy

Rank global suggestions first and **re-rank on top** with the user's own recent queries; do not build per-user tries. Personal history is stored per user id with a TTL (e.g. 90 days), is editable/deletable and off for logged-out or opted-out users. Responses that include personal items must be `Cache-Control: private` or not edge-cached, otherwise one user's history is served to another, the classic leak. Global suggestions require a **k-anonymity threshold** (a query must come from at least, say, 50 distinct users) so a rare private search never becomes a public suggestion.

### 8. Safety: blocklist and offensive suggestions

Layers: a maintained blocklist and classifier applied at build time; again at serve time (so urgent removals take effect without waiting for a new snapshot, via a small shared deny set refreshed every few seconds); stricter rules for suggestions than for search itself (a user may search a term, we should not proactively suggest it); prefix-level suppression for sensitive names or attacks ("why does [person]..." completions); a manual take-down tool with audit logs; legal removal requests by region. Also keep an eye on **suggestion poisoning**: coordinated bot searches to push a phrase, countered by distinct-user counts and rate-limiting per IP.

## Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Suggestion service down | no dropdown (search still works) | client fails silently; edge serves stale cache (`stale-if-error`) |
| Bad snapshot (empty/corrupt) | missing suggestions | validate counts vs previous, checksum, canary, instant rollback |
| Stream job lags | trends delayed | the hourly base still works; alert on lag |
| Hot prefix shard | high latency for "s" | edge cache, more replicas for that shard |
| Blocklist update missed | offensive suggestion shown | serve-time deny set with seconds-level refresh |
| Personal data cached publicly | privacy leak | `private` cache header, tests on response headers |

## What is expected at each level

- **Mid:** a trie or prefix table with top-K, why not DFS, an offline job, caching.
- **Senior:** estimates (requests per search), snapshot build and atomic swap, trending overlay, sharding by prefix, debounce, blocklist.
- **Staff+:** freshness vs cost trade-offs, k-anonymity and cache privacy, hot-prefix handling, quality metrics (keystrokes saved, selection rate, mean reciprocal rank of the picked suggestion), multi-language and abuse/poisoning.
