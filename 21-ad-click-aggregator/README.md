# Design an ad click aggregator

**Source:** [Hello Interview written breakdown: Ad Click Aggregator](https://www.hellointerview.com/learn/system-design/problem-breakdowns/ad-click-aggregator) (Hello Interview; the page links a video walkthrough). Summary is from the article. A good companion to [06 Google Ads](../06-google-ads/), which tackles the click-score feedback loop instead.

![architecture](architecture.png)

## Scope

- **In:** a user clicks an ad and is redirected to the advertiser; advertisers query click metrics at **≥ 1-minute granularity**.
- **Out:** ad targeting and serving, cross-device tracking, offline channels, fraud detection, geo/demographic profiling, conversion tracking.
- **Scale:** 10M active ads, **peak 10k clicks/s** (average ~1k/s, ~100M clicks/day).
- **Non-functional:** scalable, **sub-second analytics queries**, fault tolerant with **no lost clicks**, as real-time as possible, **idempotent** (one click counted once).
- Interface: input = ad clicks; output = ad click metrics.

## Redirecting

- **Client-side** (ad carries the target URL; browser also POSTs to `/click`): simple, but clicks can bypass tracking.
- **Server-side (chosen):** the click hits your `/click` endpoint, you record it, then respond with a **302** to the advertiser. Every click is observed, and you can add tracking parameters. Cost: extra latency and load to handle.

## Aggregating the data

| Approach | Verdict |
|---|---|
| One database for raw events and `GROUP BY` queries | Bad: won't give low latency at 10k writes/s |
| Event store (Cassandra, LSM-tree based and write-optimised) + **Spark batch** every N minutes + **OLAP** store (Redshift/Snowflake/BigQuery) | Good: pre-aggregated reads are fast. Delay of minutes; a spike can make the next batch run longer than its interval and fall further behind |
| **Stream** (Kafka/Kinesis) → **Flink** → OLAP | **Great:** event-time windows, watermarks for late/out-of-order events, exactly-once guarantees, fault-tolerant state. Windowed counts flush every few seconds |

Notes from the article:
- Why Flink and not plain consumers with an in-memory count? You'd have to rebuild event-time semantics, watermarks, exactly-once and state recovery yourself.
- The latency of batch vs stream is similar if both use 1-minute windows, but you can shrink Flink's flush interval to seconds, whereas running Spark jobs that often is impractical.
- 300 MB per 5-minute batch (~3M events at the 10k/s peak, ~100 bytes each) is small enough for one machine; Spark is used because it distributes if data grows and is easy to explain.
- Why OLAP and not a time-series DB: high-cardinality ad ids and future slicing by device, geography, campaign. A TSDB is reasonable only for simple time-range queries.

## Deep dives

1. **Scale to 10k clicks/s.** Click processor scales horizontally behind a load balancer. The stream is sharded by **AdId** (Kinesis shards cap at 1 MB/s or 1,000 records/s, so 10k clicks/s peak needs at least 10 shards, more with headroom). One Flink job per shard.
   - *Note:* in practice one Flink job reads all shards with parallelism matched to the shard count, which achieves the same thing with one deployment to operate. OLAP: managed warehouses scale automatically; self-managed (ClickHouse) shard by advertiser id.
   - **Hot shards:** a viral ad overloads its shard. Append a random suffix to the key for popular ads (`AdId:0..N`), and have Flink strip it before upserting with SUM.
   - *Note:* a SUM upsert is **not idempotent**: if a window is recomputed after a failure or replay and added again, clicks double count. Make each write overwrite its own key instead, e.g. rows keyed `(ad_id, minute, suffix)` that are replaced, then sum the suffixes at query or rollup time, or use a transactional sink.
2. **No lost clicks.** Streams replicate across brokers/AZs and retain data (e.g. 7 days) so a failed processor can replay. (Kafka's default retention is 7 days; Kinesis defaults to 24 hours and can be raised to 7 days or up to 365 days at extra cost, so 7 days is a setting you must choose.) Flink checkpointing is usually unnecessary for 1-minute windows: you lose at most a minute and can replay (pushing back on reflexive "checkpoint it" answers is a seniority signal). Note: Flink's exactly-once guarantee itself relies on checkpointing, so skipping it means at-least-once processing with replay and reconciliation covering the gap. Add **reconciliation**: dump raw events to a data lake (S3 via Kafka Connect/Firehose) and have a periodic Spark batch re-aggregate and compare. This combination is the **Lambda architecture** (speed layer for latency, batch layer for correctness).
3. **Idempotency / abuse.**
   - Bad: dedupe on `userId + adId` (needs login; also wrong for retargeting where the same user legitimately sees the ad repeatedly).
   - **Great:** the Ad Placement Service issues a unique **impression id** per display; the click carries it and you dedupe on it. De-dupe **before** the stream (Flink windows can't dedupe across minute boundaries; Flink could dedupe with keyed state plus a TTL, but that state grows large, so a cache in front is simpler). Prevent forged ids by signing `impressionId + adId` with an **HMAC**; verifying costs microseconds. Order matters: verify → check cache → **write to stream first** → add to cache, so cache failure causes at most a duplicate (caught in reconciliation), never a lost click. Cache size is tiny (100M × 16 bytes ≈ 1.6 GB of raw ids; Redis per-key overhead makes it several times that, still about 5-10 GB, and set a TTL such as 24 h); use Redis Cluster with replica and persistence.
4. **Low-latency queries.** Mostly solved by pre-aggregation. For long ranges (weeks, years) add rollup tables (hourly, daily, weekly) built nightly, trading storage for speed, like a cache.

## Expected at each level (from the article)

- **Mid:** recognise the need for pre-aggregation and propose at least batch processing; reason about idempotency and DB choice with prompting.
- **Senior:** contrast real-time with batch, justify technologies, pick a few deep dives.
- **Staff+:** weigh batch vs stream trade-offs in depth, a fault-tolerant design, storage strategy implications; teach the interviewer something.

## Extra depth (my additions, not from the source)

**APIs and storage.**

```
GET /click?imp=imp_8f2a&sig=3b9c...&ad=ad_42   -> 302 Location: https://advertiser.example/landing?utm_source=...
GET /v1/ads/ad_42/metrics?start=2026-12-20T09:00Z&end=2026-12-20T10:00Z&granularity=minute
  -> {"buckets":[{"ts":"2026-12-20T09:00Z","clicks":132},...]}
OLAP table: clicks_by_minute(ad_id, minute_ts, advertiser_id, suffix, clicks)   PRIMARY KEY (ad_id, minute_ts, suffix)
```

**Worked example: event time, watermarks, late clicks.** *Event time* is when the click happened; *processing time* is when Flink sees it. A **watermark** is Flink's claim "no events older than T are still expected". Set it to the newest event time minus 10 s of allowed lateness. Window 12:00:00-12:01:00 closes when an event stamped 12:01:10 arrives. A click stamped 12:00:58 that arrives at 12:01:03 is counted (watermark is only 12:00:53). One stamped 12:00:40 that arrives after the window closed is **late**: drop it or send it to a side output, and the nightly reconciliation corrects the total. Checkpointing (Flink's periodic state snapshot) gives exactly-once state; exactly-once into the OLAP store also needs a transactional or overwrite-style sink.

| Item | Math | Result |
|---|---|---|
| Kinesis shards | 10k/s peak / 1,000 records/s per shard | >= 10, plan ~16 for skew |
| Stream volume | 10k/s x ~100 B at peak; 1k/s x 100 B x 86,400 s per day | ~1 MB/s peak, ~9 GB/day average |
| OLAP rows | 10M ads x 1,440 minutes = 14.4B (upper bound, if every ad were clicked every minute) | most ads get few clicks; store only non-zero minutes |
| Dedup cache | 100M ids/day x ~50-100 B in Redis | ~5-10 GB |

**Failure modes.**

| What breaks | Effect | Mitigation |
|---|---|---|
| Click processor crashes after stream write, before cache write | duplicate click on retry | accepted: reconciliation removes it |
| Redis dedup cache lost | duplicates for a while | rebuild from recent stream; reconciliation |
| Flink job restarts without checkpoint | up to ~1 minute of windows recomputed | replay from stream offset; overwrite-style writes |
| Hot ad saturates a shard | lag for that shard's ads | key salting `ad:0..N`, add shards |
| Forged click ids | fraud inflation | HMAC check; rate-limit per IP; fraud detection is out of scope here |
| OLAP node down | queries fail | managed warehouse or replicas; rollups on object storage |

**Level expectations.** The source's bar stands; extra signals: name the double-count risk of SUM on replay, explain watermarks plainly, and size the shard count from the per-shard limit.
