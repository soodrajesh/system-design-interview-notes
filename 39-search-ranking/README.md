# Design a search ranking system (e-commerce product search)

**Source:** none (original notes). Written in my own words from general practice, so treat as one reasonable answer. I checked abstracts and summaries (not full texts) of: the Target paper on one learning-to-rank model over several retrieval channels ("Unified Learning-to-Rank for Multi-Channel Retrieval in Large-Scale E-Commerce Search", [arXiv 2602.23530](https://arxiv.org/abs/2602.23530): GBDT reranker, compared against fixed-weight rank fusion such as RRF); the Linear-PAL paper on shortcut learning from position bias in tabular ranking ([arXiv 2602.00013](https://arxiv.org/abs/2602.00013), a travel-activities marketplace, not a general e-commerce result); and Joachims et al., [Unbiased Learning-to-Rank with Biased Feedback](https://arxiv.org/abs/1608.04468) (inverse propensity weighting). All volumes, latencies and counts below are my planning assumptions. The simpler job-search version is in [05-linkedin-job-search](../05-linkedin-job-search/); ads are in [06-google-ads](../06-google-ads/).

![architecture](architecture.png)

A shopper types "wireless headphnes" and expects the best pair of headphones at the top within a fraction of a second. The catalog has hundreds of millions of products, so we cannot score them all with a good model. The system therefore works as a **funnel**: cheap methods pick a few thousand candidates, then progressively more expensive models re-order fewer and fewer items. It is hard because the query is short, misspelled and ambiguous ("apple" the fruit or the phone), "relevant" has no single definition (it mixes text match, price, rating and stock), and our only training signal, clicks, is biased by where we showed the item.

## Scope

- **In:** query understanding, indexing, retrieval, multi-stage ranking, training data and evaluation, zero-result handling, sponsored results.
- **Out:** the catalog ingestion UI, checkout, the ad auction's bidding UI and billing, product detail pages, recommendations.
- **Functional:** free-text search with filters (brand, price, rating, Prime/in-stock), sorting overrides ("price low to high"), pagination, "did you mean", sponsored slots.
- **Non-functional:** end-to-end p99 about 200 ms; ranking quality measurable and improvable; price and stock changes visible in seconds to minutes; the catalog index survives a node loss; graceful degradation (a slow model must not mean no results).

## Entities

Product (id, title, brand, category, attributes, price, stock, rating, image embedding), Query (raw text, normalised text, locale), Search session (user, query, results shown with positions), Impression/click/purchase event, Relevance label (human or LLM grade 0-3 for a query-product pair), Ad campaign (bid, budget, keywords).

## Estimates (assumptions, not measurements)

| Item | Math | Result | Implication |
|---|---|---|---|
| Query rate | 100M DAU × 4 searches = 400M/day ÷ 86,400 ≈ 4.6k/s; peak ×4 | ~18k QPS | Fan-out to index shards multiplies this (40 shards = 720k shard calls/s), so cache and keep per-shard work tiny |
| Catalog | 300M products × ~1 KB of searchable text | ~300 GB, index ~450 GB | Must be sharded; one machine cannot hold it |
| Vector index | 300M × 256 dims × 1 byte (int8) ≈ 77 GB, ×1.5 for graph links | ~115 GB | Memory-resident, sharded and quantised; float32 768-d would be 920 GB |
| Price/stock updates | 5% of catalog changes per day = 15M/day ≈ 175/s, bursts ×10 | ~2k/s | Needs a streaming path, not a nightly rebuild |
| Impression logs | 400M searches × 48 results × ~100 B | ~1.9 TB/day | Log into a data lake; training samples a subset |
| Candidates scored | 1,600 → 300 → 100 per query | see funnel | LTR cost: 300 docs × 50 features ≈ 15k feature reads per query |

## API

```
GET /v1/search?q=wireless+headphnes&page=1&page_size=48&filters=price:50-200;brand:sony&sort=relevance
Headers: X-User-Id (optional), Accept-Language: en-US
→ 200 {
  "query": {"raw":"wireless headphnes","corrected":"wireless headphones","intent":"Electronics>Headphones"},
  "results":[{"product_id":"p_9", "title":"Sony WH-1000XM5", "price":299.0, "rating":4.6,
              "sponsored":false, "rank":1, "request_id":"r_77"}, ...],
  "total": 18420, "did_you_mean": null, "latency_ms": 143 }

POST /v1/events   {"request_id":"r_77","type":"click","product_id":"p_9","position":1}
```

`request_id` ties every click back to the exact result list and ranker version shown, which is the base of training data. Internal: `POST /internal/rank {query_ctx, candidates[]}` returns scores.

## Data model

| Store | Shape | Why |
|---|---|---|
| Inverted index (term → list of product ids with term frequency and positions) | sharded Lucene-style segments (OpenSearch/Elasticsearch or custom) | lexical match, filters via doc values |
| Vector index | HNSW/IVF-PQ graph of product embeddings, sharded like the inverted index | semantic match ("noise cancelling earbuds" ≈ "ANC in-ear") |
| Hot-attribute store | `product_id → {price, stock, rating, sales_7d, ctr_7d}` in Redis or a key-value store | updated in seconds, read at ranking time |
| Feature store | offline-computed (query-category CTR, user affinity) with an online copy | same feature definition for training and serving |
| Event log | Kafka → data lake, `(request_id, query, product, position, event, ts, ranker_ver)` | training and metrics |
| Judgments | `(query, product, grade 0-3, judge)` | offline evaluation set |

An inverted index is like a book's index: for each word, the list of documents containing it. BM25 is the standard scoring formula on top: a term scores higher when it appears often in the document, is rare across the catalog, and the document is not unusually long.

## Walkthrough: "wireless headphnes"

1. **Query understanding (25 ms):** spell-correct to "wireless headphones" (cache hit, this is a common typo). Tokens: [wireless, headphones]. Synonyms: headphones ≈ headset, earphones (down-weighted 0.5). Category classifier: Electronics>Headphones 0.94. No brand entity. Filters: none. Query rewrite is not needed.
2. **Retrieval (40 ms, parallel):** lexical BM25 across 40 shards returns 1,000 (each shard returns its local top ~50, merged); the vector index returns 1,000 nearest by embedding. Overlap is 400, so **1,600 unique candidates**. Out-of-stock and restricted items are dropped: **1,470**.
3. **First-pass ranker (15 ms):** a linear model or tiny tree ensemble on ~10 cheap features cuts to **300**.
4. **LTR model (40 ms):** a gradient boosted tree ranker (LambdaMART) with ~50 features scores the 300 and keeps the top **100**. Sony WH-1000XM5 scores 2.31, a no-name headset 0.40.
5. **Re-rank rules (15 ms):** max 3 per brand in the top 10, push down items with 1-day delivery unavailable, and insert **4 sponsored** items at slots 1, 5, 9, 13 chosen by the ad auction (relevance floor applies). Page 1: **48 items** (44 organic + 4 sponsored).
6. **Hydrate and return (20 ms):** fetch titles, images and live price. Log the 48 impressions with positions and `ranker_ver=ltr-42`.

Candidate counts: 300M → 1,600 → 1,470 → 300 → 100 → 48.

## Components and why

| Component | Choice | Why / alternative |
|---|---|---|
| Search API | stateless service with per-stage deadlines | returns partial but valid results when a stage is slow |
| Query understanding | spell, tokenizer, synonyms, classifier, entity tagger, cached rewrites | cheap models online, heavy LLM work offline |
| Lexical index | sharded inverted index, 2-3 replicas | proven, supports filters; alternative: only vectors, rejected (poor on model numbers, "iphone 15 128gb") |
| Vector index | ANN (HNSW), int8-quantised | catches vocabulary mismatch; alternative IVF-PQ is smaller but less accurate |
| Fusion | reciprocal rank fusion or let LTR see both scores | no score calibration needed |
| First-pass ranker | linear/small GBDT | 1,600 docs in ~15 ms |
| Main ranker | LambdaMART GBDT, optionally a neural ranker on the top 100 | GBDT is fast, debuggable; a neural ranker adds text understanding at higher cost |
| Re-ranker | rules engine | business logic changes daily and must not need retraining |
| Ads | separate ad server and auction | different objective (revenue × relevance) and billing rules |
| Caching | result cache for head queries, feature cache | most traffic is repeated queries |

## Deep dives

### 1. Query understanding

Raw text is rewritten into a structured query. Spell correction uses a dictionary of real queries weighted by frequency plus an edit-distance model ("headphnes" → "headphones"); correct only when confident, else show "showing results for X, search instead for Y". Tokenization handles "128gb" → "128", "gb" and hyphens. Synonyms are mined from reformulations and clicks ("sofa" ≈ "couch"). A classifier predicts the category so a query for "apple" in a phone context boosts Electronics. An entity tagger extracts brand, colour, size and model so "red nike shoes size 10" becomes filters plus keywords. **LLM rewriting** (turn "something to keep coffee hot at my desk" into "mug warmer") is too slow for the online budget at 300 ms or more, so run it **offline on the top tail queries** and cache the result, or use a small distilled model only for queries that would otherwise return few results. Guardrails: never drop a brand or numeric constraint; A/B every rewrite change.

### 2. Indexing, sharding and near-real-time updates

Shard by product id hash (not by category), so every shard has a similar load and a query fans out to all shards; each returns its local top results and the coordinator merges. Replicas serve reads and survive node loss. Text changes rarely, so it is indexed through a stream into small segments that become searchable within seconds to minutes and are merged in the background. **Price and stock change constantly**, and re-indexing a document for each is expensive, so they live in the separate hot-attribute store read at ranking time; only a coarse stock flag (in/out) is also pushed to the index to filter, as a fast update to a doc value. A nightly full rebuild repairs drift and ships new embeddings; swap in via alias.

### 3. Hybrid retrieval (lexical + vector)

| Approach | Strength | Weakness |
|---|---|---|
| BM25 only | exact words, model numbers, brands | misses "earbuds" for "in-ear headphones" |
| Vectors only | meaning, typos, long natural queries | fuzzy on exact specs, costly memory |
| Hybrid | both | need to merge two incomparable score scales |

Run both in parallel and merge. **Reciprocal rank fusion** gives each doc Σ 1/(60 + rank) over the lists it appears in, which ignores raw scores entirely. Better at scale: pass both retrieval scores and ranks as features to the LTR model so it learns when to trust which (the approach in the Target paper's multi-channel model). Vector filters (price, in-stock) are applied during the graph search, not after, or you can end up with 3 of 1,000 left.

### 4. The ranking funnel

Why stages: scoring 1,600 candidates with a 50-feature model costs about 5× more than scoring 300, and 100 with a neural model is affordable while 1,600 is not. Features: **text match** (BM25 per field, title phrase match, embedding cosine), **popularity** (sales and CTR in 7/30 days, smoothed for new items), **price** (relative to category median), **rating** (Bayesian average so 5.0 from 2 reviews does not win), **personalisation** (user's brand/price affinity, past purchases), **freshness** (listing age, but not for books), **availability and delivery speed**. Train LambdaMART, which fits boosted trees to "lambda" gradients: pairwise logistic gradients scaled by how much NDCG (below) would change if two items swapped places, so mistakes near the top cost more. This targets the ranking metric directly, unlike predicting a click per item (pointwise). Some sources call it listwise and others pairwise; the point is that the weighting is NDCG-aware. The business re-rank sits after the model so diversity, sponsored slots and out-of-stock demotion are tunable without retraining.

### 5. Training labels and position bias

Labels come from behaviour: purchase (grade 3), add to cart (2), click with long dwell (1), shown but skipped (0). **Position bias** means items at rank 1 get clicked more simply because they are on top, so naive training teaches the model to reproduce the old ranking. Fixes:

| Method | How | Cost |
|---|---|---|
| Position as feature | train with position, set it to a constant at serving | simple, can overfit |
| Inverse propensity weighting | weight each click by 1 / P(examined at that rank) | needs propensity estimates; high variance |
| Randomisation | shuffle a small slice (~1%) of traffic, measure examination per rank | clean data, small revenue cost |
| Interleaving / exploration | mix old and new ranker results | fast comparisons |

Also correct for selection bias (items never shown never get labels): keep exploration. Clicks are noisy (clickbait images), so weight purchases higher and downweight bounces.

### 6. Evaluation: offline vs online

| Metric | Meaning |
|---|---|
| NDCG@k (normalised discounted cumulative gain) | grade of each result, discounted by position, divided by the ideal ordering; 1.0 is perfect |
| MRR (mean reciprocal rank) | average of 1 / rank of the first good result; for navigational queries |
| Recall@k | share of the relevant items that appear in the first k; used for the **retrieval** stage |

**Worked example.** A query returns 5 products graded by raters (0-3) in the order shown: 2, 0, 3, 1, 0. Using gain 2^grade − 1 and discount log2(position+1): DCG = 3/1 + 0/1.585 + 7/2 + 1/2.322 + 0/2.585 = 3 + 0 + 3.5 + 0.431 + 0 = **6.93**. The ideal order is 3, 2, 1, 0, 0: 7 + 3/1.585 + 1/2 = 7 + 1.893 + 0.5 = **9.39**. NDCG@5 = 6.93 / 9.39 = **0.74**. (Some teams use the raw grade as gain instead of 2^grade − 1; say which.) For MRR, three navigational queries whose first good result is at rank 1, 3 and 2 give (1 + 1/3 + 1/2) / 3 = **0.61**.

Offline: a fixed judgment set (human raters grade query-product pairs 0-3, about 10k queries, stratified into head and tail). Because human labels are slow and costly, add an **LLM judge** prompted with the query, product and a rubric, calibrated against human grades (check agreement, e.g. Cohen's kappa, and re-check each model change); use it for volume, humans for the hard and drifting cases. Online A/B tests watch **conversion rate, revenue per search, null (zero-result) rate, reformulation rate** (user retyped immediately, so the first results failed) and latency. Offline gains that do not move online metrics are discarded.

### 7. Zero-result and low-result handling

Ladder: spell correction → relax matching (require 2 of 3 terms, drop the least informative) → vector-only retrieval → broaden to the predicted category → cached LLM rewrite → "did you mean" and popular items in the category. Track null rate by query type; a rise after an index deploy is usually a bug.

### 8. Sponsored results

Advertisers bid on keywords/categories. A separate ad server returns candidates with `bid × predicted CTR` (often a generalised second-price auction). Only ads above a **relevance floor** are eligible; slots are fixed (e.g. 1, 5, 9, 13) and labelled "Sponsored". Ad clicks and ranks are logged separately, and the position-bias correction in dive 5 matters twice: it is also needed for a fair pCTR. Never mix ad objectives into the organic ranker; do it only at the re-rank step so organic quality can be measured independently. Budget pacing is the ad server's job.

### 9. Latency budget and caching

| Stage | Budget |
|---|---|
| Gateway + auth | 10 ms |
| Query understanding | 25 ms |
| Retrieval (parallel, slowest shard wins) | 40 ms |
| First-pass | 15 ms |
| Feature fetch | 20 ms |
| LTR | 40 ms |
| Re-rank + ads (parallel) | 15 ms |
| Hydrate | 20 ms |
| Total | 185 ms + 15 ms margin |

Tail latency comes from the slowest of 40 shards, so use hedged requests (send a second copy after the p95 time) and a deadline: if a shard misses it, return without it. Cache the final result list for head queries for 1-5 minutes (key: normalised query, locale, filters; not personalised), plus a feature cache. Degrade in order: skip the neural stage, then LTR (use first-pass order), then query rewrite.

## Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| One index shard slow or down | missing results from 1/40 of catalog | replicas, hedging, partial results flagged |
| Feature store down | LTR cannot score | defaults + fall back to first-pass |
| Bad ranker deployed | conversion drops | canary 1%, auto-rollback on online metrics |
| Stale stock | users see unavailable items | stock filter at retrieval, hydrate-time re-check |
| Embedding model upgrade | old and new vectors incomparable | build a new index and cut over, never mix |
| Click logging lag | training uses old data | alert on event freshness |
| Ad server slow or down | sponsored slots empty or page blocked | tight ad deadline (parallel with re-rank); on timeout show organic only |
| LLM judge drifts from human raters | offline metric misleads, bad models ship | re-check agreement on a fixed human-graded slice at each judge or prompt change |

## What is expected at each level

- **Mid:** inverted index, sharding, a ranking function with a few features, caching.
- **Senior:** the funnel with candidate counts, hybrid retrieval, LTR, NDCG vs online metrics, NRT price/stock updates, zero-results.
- **Staff+:** position bias and counterfactual training, LLM judges calibrated to humans, sponsored/organic separation, latency budgeting with degradation, safe model rollout and experiment design.
