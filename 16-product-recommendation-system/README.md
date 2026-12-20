# Design a product recommendation system

**Source:** ["Design a product recommendation system": Amazon Principal Engineer aces ML system design interview](https://www.youtube.com/watch?v=mh0i-vtONi8) · IGotAnOffer: Engineering · 51 min
**Presenter:** Evan Zang, principal engineer, ~15 years across AI/NLP, telecom, fintech, advertising and retail, 9 years at Amazon (mostly as a Bar Raiser). A solo walkthrough on Excalidraw rather than a back-and-forth mock.

![architecture](architecture.png)

## 1. Requirements: put a product hat on first

Questions to ask, in three groups:

- **Product / functional:** what kind of recommendations (similar items on an e-commerce site vs a social feed)? Any filtering?
- **Scale:** how many users and items?
- **Data:** how fresh must recommendations be?

Answers used:

| | |
|---|---|
| Type | **Item-to-item** (similar items) plus **user-personalised** recommendations on an e-commerce site |
| Scale | **50M daily active users**, **100M products** |
| Freshness | Reflect recent behaviour within **5 minutes** |
| Filters | Remove **out-of-stock** and **already purchased** items |

## 2. Back-of-envelope numbers

| | |
|---|---|
| Requests | 50M × 20 page views ÷ 86,400 s ≈ **11k req/s** average, ~**35k** peak |
| Events | 50M × 50 events ÷ 86,400 s ≈ **29k events/s** average (the video says "almost 100,000/s", which overstates it) |
| Embedding index | 100M items × 256 dimensions × 4 bytes ≈ **100 GB**, so keep it off the service boxes, in dedicated infrastructure or cache. (Raw vectors only: an ANN graph index adds overhead on top, and compression can shrink it.) |

A recommendation prompt is the cue to size the ML components too.

## 3. Evolving the design from simple

His philosophy: **start simple, trace one request end to end, and let the bottleneck drive the next step.**

1. **v1:** user → API gateway (+ load balancer) → recommendation service (serverless Lambdas, chosen for low ops overhead) → item catalog DB + user history → heuristic recommendation. *Bottleneck:* fetching items and comparing with history on every request is expensive, and relevance is unknown.
2. **Add Redis cache** of recommendations per user (performant, local plus distributed, daily snapshot backups). *Miss path needs something better than v1.*
3. **Add an online user feature store** (keyed by user id) returning a vector of the latest viewed/purchased items, instead of the full history.
4. **Add an embedding store with nearest-neighbour search.** Embeddings are vectors representing similarity between products or behaviours; a dot-product against the item matrix finds similar items quickly.
   - *Note:* a dot-product against all 100M items on every request is far too slow (100M x 256 multiplications). Real systems use an **approximate nearest-neighbour (ANN)** index (HNSW graph, IVF, often compressed with product quantization) that checks a small fraction of items and returns most of the true neighbours ("recall" is commonly tuned to above 0.95), at the price of extra memory for the index.
5. **Split responsibilities (single responsibility principle).** The recommendation service becomes an **orchestrator**; a separate **ranker** orders candidates for a business objective and applies **filters** (out-of-stock, purchased). Beware an "uber service".
6. A dotted line writes the result back to the cache (and says when the cache is refreshed).

## 4. Data pipeline behind the ML pieces

- **Near-real-time:** services emit events (views, orders, payments, returns) → event collector → **Kafka** (open source and no vendor lock-in, even though API Gateway/Lambda chose AWS; **Kinesis** is the managed alternative) → **Flink** stream processing, enriching events from a metadata cache and transforming them into the online feature vector → online feature store.
- **Offline batch:** the same stream is duplicated to **Spark** jobs running hourly/daily on snapshots plus an **offline feature store** of event sequences that led to purchases. The model is trained and validated against history (precision, accuracy, area under the curve); passing weights produce the next **embedding snapshot** to publish.

## 5. Deep dives

- **APIs and schemas.** `GET /recommendations` keyed by a pseudonymised user id, with a contextual id for the current item, plus pagination. Event payload: `user_id, item_id, event_type, timestamp, session_id`. Choose the primary key deliberately (user id vs session id for anonymous users); handle hyper-active users with finer partitioning to avoid hot partitions, or change the key.
- **Freshness vs cost trade-off.** The 5-minute requirement means not recomputing per request: lean on caching. Pick a batch cadence (hourly, six-hourly, daily, weekly) by comparing cost and measured business impact; a weekly run over a week of data may be infeasible, not cheaper.
- **Cache refresh on a hit.** Refresh the cache on **hits** as well as misses: a hit means the user is active, and the online features keep changing.
- **Unhappy paths / graceful degradation.** Cold start, logged-out user, cache not updating, feature store empty: fall back to **contextual signals** (category of the current page, device type, geolocation, trending or weather-appropriate items).
- **Testing ML in production.** Offline metrics are not enough: **A/B test** the old vs new model with traffic splitting and group labelling in logs. Track **business metrics** (click-through, purchase attribution) by joining recommendation logs with later clicks. Do not get pulled into designing another whole system while discussing this.

## Today (2026)

- The embedding + nearest-neighbour design is now the default retrieval stage (two-tower models, managed vector indexes), followed by a learned ranker.
- Teams increasingly add LLM-based components: LLM-generated item/query embeddings, sequence models over user history, and LLM re-ranking or explanations on a small candidate set (latency and cost limit it to the final stage).

## Closing patterns he calls out

- Present both a **precomputed** side and a **fast request-serving** side, and both **offline batch** and **real-time** pipelines.
- Show **graceful degradation**.
- Clarify product requirements, not only technical ones.
- Pressure-test unhappy paths, not only the ideal path.

## Extra depth (my additions, not from the source)

**API example.**

```
GET /v1/recommendations?user=u_hash9&context_item=i_552&limit=20&cursor=...
-> 200 {"items":[{"item_id":"i_901","score":0.83,"reason":"similar_to:i_552"}],
        "model_version":"emb-2026-12-19","next_cursor":"..."}
POST /v1/events  {user_id, item_id, event_type:"view|cart|purchase|return", ts, session_id}
```

Returning `model_version` lets A/B analysis and debugging tie every result to the model that made it.

**Worked numbers (my assumptions).**

| Item | Math | Result |
|---|---|---|
| Cache size | 50M users x 20 item ids x 8 B | ~8 GB of payload, ~16 GB with Redis overhead |
| Cache misses | 11.5k req/s x (1 - 90% hit rate) | ~1.2k/s reach the feature store and ANN index |
| Feature store | 50M users x ~200 B (last 20 items, counters) | ~10 GB, one Redis/DynamoDB-class store |
| Event bytes | 29k events/s x ~100 B | ~3 MB/s, ~250 GB/day into the data lake |
| ANN index | ~100 GB raw vectors, split into e.g. 4-8 shards | each query fans out to all shards and merges the top results |

**Failure modes.**

| What breaks | Effect | Mitigation |
|---|---|---|
| Cache cold or flushed | every request takes the slow path (about 10x the load) | warm from the last snapshot, rate-limit misses, serve a popularity list as fallback |
| Stale or missing user vector | recommendations look old | fall back to contextual signals; alert on feature age above 5 min |
| **Training-serving skew:** new embedding snapshot published while user vectors come from the old model | similarity scores are meaningless | version both with the same `model_version`; switch them together |
| Item goes out of stock after caching | user sees an unbuyable item | apply the stock filter at serve time, never bake it into the cache |
| Hot partition (one very active user or bot) | Kafka partition lags | salt the key or cap events per user per second |

**Level expectations (my reading).** Mid: cache plus candidate generation plus ranking, and why. Senior: feature store, event pipeline, freshness vs cost, cold start. Staff+: offline/online consistency, A/B and guardrail metrics, ANN trade-offs, cost of each batch cadence.
