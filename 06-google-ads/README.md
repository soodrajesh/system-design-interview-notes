# Design Google sponsored ads

**Source:** [Google / Meta system design interview: "Design Google Ads"](https://www.youtube.com/watch?v=efaBYHvNvbA) · IGotAnOffer: Engineering · 38 min
**Presenter:** a senior engineering manager at Atlassian (ex-staff SWE at Meta, ex-principal EM at Microsoft), walking through a question recently asked at a FAANG company.

![architecture](architecture.png)

## Requirements

**Functional**

- Sellers submit ad products (a sponsored ad can hold several products, from one or many sellers).
- A user searches (e.g. "iPhone") and sees sponsored ads; Google earns a referral fee on a click.
- Ranking is simple: **each click adds 5 points** to the ad's score, creating a feedback loop.
- Scale: **100M sellers, 1B products**.

**Non-functional**

| | Target |
|---|---|
| Availability | 4 nines (stretch: 5) for both ad intake and search. "Nines" = share of time up: 99.99% allows 525,600 min/yr × 0.0001 ≈ **53 min** down per year; 99.999% allows ≈ **5 min** |
| Consistency | **eventual**: two users may briefly see different top ads until scores settle |
| Click → score latency | 3 min at p99 |
| Ad render latency | < 200 ms at p99 |
| New-ad processing | 1 min at p99 |
| Durability | no loss of clicks or ad submissions |
| Also | fault tolerant, scalable; cost and security "below the cut line" |

## Back-of-envelope

| | Calculation | Result |
|---|---|---|
| Search | 10M DAU × 10 ÷ 10⁵ s | **1k QPS**, 100× peak = **100k** |
| Ad creation | 100k advertisers × 10 ads ÷ 10⁵ | **10/s**, peak 1k |
| Clicks | 10M × 10 ÷ 10⁵ | ~**1-2k/s**, peak **100k** |
| Storage | 100k × 10 ads × 500 B × 365 × 3 replicas × 10 years | **~5.5 TB** |

The system is **I/O-bound** (network and storage), not compute-bound.

Note: the requirements say 100M sellers and 1B products, but the estimates use 100k advertisers and 10M DAU, a 1,000× gap. At the stated scale, storage is 1B × 500 B = 500 GB, ×3 replicas = 1.5 TB, still small. The "peak = 100× average" factor is also very high (2-10× is typical); it is a deliberately conservative design target. The arithmetic itself checks out: 100k × 10 × 500 B = 500 MB/day; × 365 × 3 × 10 = 5.5 TB.

## Architecture

- **API gateway:** rate limiting (DoS/DDoS), authN/Z, load balancing.
- **Ad creation:** the seller gets a **pre-signed S3 URL** and uploads the thumbnail directly, then sends the payload to the ad service → **Kafka** ad-creation topic → ad processor (validation, default score) → **DynamoDB**.
- **Click path:** click service → Kafka clicks topic (key = ad id) → click processors → batched score update in DynamoDB.
- **Ranking cache:** DynamoDB Streams (a change log kept for 24 hours) triggers a serverless function that updates **Redis sorted sets**, one per product type, holding the top 25. A sorted set is a hash table plus a skip list, so top-N is cheap. Memcache was rejected as too vanilla.
- **Search:** search service reads the Redis top-N, and on a miss queries a DynamoDB **global secondary index (partition = product type, sort = score)**.

### Data model (`ads` table)

`ad_id` (partition key), `product_id`, `product_type`, `title`, `price`, `image`, `seller_id`, `seller_name`, `score`, `message_offset`, metadata, created/updated. Partitioning by `ad_id` rather than `seller_id` avoids hot partitions from large sellers.

Cache sizing: 100k product types × 25 ads × 1 KB ≈ **2.5 GB**.

## Trade-offs discussed

| Decision | Choice and reasoning |
|---|---|
| SQL vs NoSQL | NoSQL (DynamoDB or equivalent): no hard transactional need, only the click processor updates scores |
| Sharding | Data is only ~5.5 TB (shard at ~50 TB), but peak writes of ~100k/s (sharding is warranted above ~10-20k writes/s). Note: DynamoDB splits data into partitions automatically; its real limit is per partition (about 1,000 write units/s, from an AWS blog) and per hot key, which is what click batching solves |
| Ad creation sync vs async | Only ~1k/s, so synchronous is defensible; async chosen so validation (duplicates, trust & safety) does not hold the connection and the seller gets a fast ack |
| Clicks sync vs async | Async: decouples the 100k/s write load from the user-facing path |
| Batching clicks | Use the 3-minute SLO: flush every N seconds (the diagram uses 30 s) or 10k clicks, aggregate (5,000 clicks → +25,000) and write once per ad. Note: DynamoDB's `BatchWriteItem` cannot do updates (puts/deletes only, max 25 per call), so "one batched write" means one conditional `UpdateItem` per ad, issued in parallel |
| Redis vs Memcache | Redis for sorted sets |

## Deep dives

1. **Vague queries ("gifts for a 10 year old"):** tagging ads with every phrase duplicates data and cannot predict queries; instead a **context ML service** maps the query to product types (toy, comic book, stationery); search reads each type's top-N and merges in memory.
2. **No results (e.g. "pencil"):** return nothing.
3. **Cold start / starvation:** give new ads a default score **above the current maximum** for their product type so new sellers get exposure.
   - Note: simple but gameable (post many throwaway ads to always sit at the top) and it pushes proven ads down. Production systems cap exposure (e.g. show each new ad N times, then let its click-through rate decide).
4. **Millions of clicks per minute:** Kafka with N partitions, a pool of consumer instances each owning a fixed set of partitions (e.g. 2:1 mapping, 10 partitions → 5 processors), with a primary and secondaries and ZooKeeper-style failover.
   - Note: Kafka consumer groups already handle partition assignment and failover via group rebalancing; Kafka 4.0 (March 2025) also removed ZooKeeper entirely (brokers use KRaft), so no separate failover layer is needed for consumers. Key by ad id so per-ad ordering holds.
5. **Correctness of scores (exactly-once effect):** a crash after the DB write but before the Kafka offset commit would replay the batch and double-count. Store the last applied `message_offset` on each ad; skip any click event whose offset is ≤ the stored one.
6. Left as an exercise: heavy write load on a single hot product type (e.g. a new iPhone launch).

## Breadth topics

- **Metrics:** CPU, heap, threads, pending Kafka messages, end-to-end latency, cache hit %, plus business metrics (clicks per ad, search latency, seller-facing latency, incidents).
- **Testing:** > 90% line and branch coverage, integration, performance, scale, alpha/beta.
- **Rollout:** dial up 1% → 5 → 10 → 25 → 50 → 70 → 100% with soak periods.

## Staff-level calibration noted in the video

- Lead the interview yet stay collaborative: two or three explicit check-ins.
- A mature, extensible solution, with 2-3 genuine deep dives, and something the interviewer learns.
- Time management, product mindset, ambiguity resolution, back-of-envelope maths that actually drives the design, at least 4-5 trade-offs, and breadth (monitoring, deployment, security, cost).

## Today (2026)

- Ad retrieval and ranking are mostly learned: query/ad embeddings with ANN retrieval, then predicted CTR/conversion models (bid x pCTR in an auction), not a fixed +5 per click.
- LLMs now map vague queries ("gifts for a 10 year old") to products and intents, replacing a hand-built product-type classifier.

---

## Extra depth (my additions, not from the video)

### API with concrete examples

```
POST /v1/ads   {"seller_id":"s_9","product_type":"phone","title":"iPhone 17 case","price":19.99,"image_key":"img/u_9/abc.jpg"}
→ 202 {"ad_id":"ad_5521","status":"pending_review"}        (async: validation runs later)
POST /v1/clicks {"ad_id":"ad_5521","click_id":"c_77f","ts":1766200000}   → 204
GET  /v1/search?q=iphone&limit=4
→ {"ads":[{"ad_id":"ad_5521","title":"iPhone 17 case","score":18040}], "served_from":"cache"}
```

`click_id` lets the click service drop exact duplicates (double-click, retry) before Kafka. Real ad platforms also filter **invalid clicks** (bots, click farms) before scoring, since each click is billed.

### Worked example: batching at a hot ad

One ad gets 20,000 clicks in a 30 s window; the processor adds `20,000 × 5 = +100,000` points in memory and sends **one** conditional update: `SET score = score + 100000, message_offset = 9301 IF message_offset < 9301`. Without batching that is 20,000 writes on one item, far above DynamoDB's roughly 1,000 writes/s per partition. The cost is delay: the score is up to 30 s old, well inside the 3-minute target.

Sizing check: peak 100k clicks/s over 10 partitions = 10k/s each; one consumer owning 2 partitions sees 20k/s = 600k events per 30 s window. Aggregated by ad id that is maybe tens of thousands of distinct ads, so a few thousand updates/s per consumer after batching.

### Deep dives

1. **Why a per-ad offset is safe.** A Kafka offset is only comparable inside one partition. Keying by `ad_id` keeps an ad's clicks in one partition, so "skip if offset ≤ stored" works. If you later change the partition count, keys remap and the stored offsets stop meaning anything. Plan migrations (drain, then switch) or use a click id set instead.
2. **GSI hot partition.** The index with partition key `product_type` puts every ad of a type in one index partition; a popular type (phones) takes all score writes for it. Fix: add a shard suffix (`phone#0..15`) and merge the 16 top-N lists on read.
3. **Cache refresh.** Each score change triggers a Lambda; a viral type could cause thousands of invocations/s. Debounce: update Redis at most once per second per type, and use `ZADD` then `ZREMRANGEBYRANK` to trim to 25 (a sorted set holds members ordered by score).
4. **Ranking is naive.** Click count alone favours old ads and creates a rich-get-richer loop. Add time decay (score × 0.99/day), use click-through rate (clicks ÷ impressions) instead of raw clicks, and track impressions.
5. **Search fallback when Redis is down.** Read the GSI directly (top 25 by score). It is slower but correct; protect it with a rate limit so a cache outage does not take down DynamoDB.

### Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Click processor crashes after DB write, before offset commit | replay | stored offset check (already in the design) |
| Kafka partition leader lost | brief click delay | replication factor 3, producers retry; the 3-min SLO absorbs it |
| Lambda fails on a stream record | stale cache | retry plus failure destination; stream keeps records only 24 h, so alert on iterator age |
| Redis node lost | cache misses → DB load | replicas, fallback to GSI with rate limit |
| Ad processor bug marks good ads invalid | lost revenue | keep rejects in a queue for review, alert on reject-rate jump |
| Click fraud burst | inflated scores | per-ad/IP rate checks and a delayed score for suspicious traffic |

