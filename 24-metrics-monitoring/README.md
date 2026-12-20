# Design a metrics monitoring and alerting system

**Source:** [Design Metrics Monitoring & Alerting System: System Design Interview](https://www.youtube.com/watch?v=T-8DgGQ7wUo) · TechPrep · ~22 min. Read from the transcript. For a different framing see Hello Interview's [Metrics Monitoring breakdown](https://www.hellointerview.com/learn/system-design/problem-breakdowns/metrics-monitoring) (Premium; only its requirements section is public: 500k servers × 100 metrics/10 s = ~5M metrics/s, ~1 GB/s, alerts under a minute, late/out-of-order data tolerated, high cardinality as a key risk).

![architecture](architecture.png)

## Requirements

- **Functional:** ingest infrastructure and application metrics with tags (CPU, latency; env=production, host=web01); build dashboards that query and aggregate over arbitrary time ranges; configure thresholds (e.g. CPU > 90% for 5 minutes); dispatch alerts to PagerDuty/Slack/email.
- **Non-functional:** **10M+ data points/s**; 99.99% availability on the ingestion path (dropping metrics during an incident blinds the customer); alerts in seconds; dashboards over days in < 1 s; strong compression and downsampling because data grows exponentially.

## Data model

| Store | Use |
|---|---|
| **Time-series DB** (Cassandra or custom HBase, built on an LSM tree) | Raw metrics; append-heavy, immutable. The presenter deliberately avoids an off-the-shelf TSDB such as InfluxDB so he can show the compression and storage internals |
| **Postgres** | Metadata: accounts, orgs, dashboards, alert rules (ACID) |
| **Redis** | Dashboard-query cache, ingestion rate limits and cardinality counters, last-known alert state |
| **Kafka** | Durable ingestion buffer; back-pressure absorber; decouples ingest from storage and alerting |
| **S3** | Cold storage for downsampled history |

## API

- `POST /v1/series`: batch of metrics (name, points of timestamp+value, tags).
- `GET /v1/query?query=…&start=…&end=…`: PromQL-style expression (e.g. average CPU for production by host); returns aggregated series.
- `POST /v1/alerts`: rule with query, threshold, evaluation window, notification targets.

## Architecture

1. Agents on customer infrastructure → load balancer/gateway (TLS) → **ingestion service**, which validates the payload and checks the tenant's quota/cardinality in Redis → **Kafka**.
2. **TSDB writers** consume batches from Kafka, compress and write sequentially to the TSDB.
3. **Spark** background jobs downsample old data and move it to S3.
4. **Flink** alert engine reads the same Kafka stream (not the TSDB) and keeps sliding windows in memory.
5. **Notification service** checks Redis alert state to avoid repeat pages, then calls external channels.
6. **Query engine** routes by time range: recent data from the TSDB, long ranges from rollups in S3.
7. **Metadata service** (CRUD) writes rules to Postgres; **CDC** on its transaction log pushes rule changes to Flink.

## Deep dives

### 1. Time-series storage and compression (Gorilla, from Facebook)

Raw 64-bit timestamps and floats at 10M points/s would be huge. Time series are predictable:

- **Delta-of-delta for timestamps.** Readings at fixed intervals have constant deltas (10, 10, 10, then 12), so the delta of deltas is 0, 0, 2…; zeros store as single bits. Keep one raw base timestamp.
- **XOR encoding for values.** Consecutive values differ little, so XOR with the previous float leaves leading and trailing zeros; store only the meaningful middle bits (and a repeat costs almost nothing).
- Together, about **10-12× compression**.
- **LSM tree / SSTables.** Compress chunks in a memtable, and when it fills (say 64 MB) flush sequentially as an immutable sorted file: no random disk IO, so disk keeps up with the network.

### 2. Real-time alerting

Querying the TSDB every 10 s for millions of rules would crush storage reads. Instead, **bring the rules to the stream**: Flink consumes Kafka, holds every active rule in worker memory (updated by CDC rather than polling Postgres), and keeps sliding windows (e.g. the last 5 minutes of CPU per host). **Watermarks** tell it when it's safe to finalise a window so a delayed packet doesn't falsely resolve an alert. When a threshold is crossed it emits a firing event; the notification service suppresses duplicates using Redis state per rule and host.

### 3. Downsampling and retention

10-second data is needed during an outage, not for a one-year chart. Spark computes min/max/sum/average rollups with tiered retention: raw 10 s for 7 days, 1-minute for 30 days, 1-hour for a year in S3. The query engine rewrites a six-month request to the hourly rollups, cutting millions of points to a few thousand.

### 4. Cardinality and sharding

A series is metric name + tag set. A mis-tagged service (user id or UUID on every request) creates billions of series and exhausts TSDB memory. Defences: shard Kafka and TSDB by `hash(tenant, metric name)` (so one metric lives on one node); Redis counters of unique series per tenant; a circuit breaker returning **429** when a tenant exceeds its contracted active series (e.g. 100k unique tag combinations), protecting everyone from the noisy neighbour.

## Notes

- Compare with Hello Interview's framing: alerts within a minute are sensible because many alerts are on moving averages; they also note some metrics (e.g. time since last order) can be designed to fire almost instantly.
- Note: the arithmetic behind the compression motivation is smaller than "petabytes in days": 10M points/s × 16 B (8 B timestamp + 8 B value) is 160 MB/s, about 14 TB/day, or roughly 5 PB/year raw. Still far too much to store uncompressed, and ~12× Gorilla compression brings it to about 1.2 TB/day.
- Note: Gorilla (Facebook, VLDB 2015) reports about 1.37 bytes per point, roughly 12x versus 16 bytes raw (the abstract rounds to 10x); real workloads vary with how smooth the values are. The 16 B/point maths ignores tag/label bytes, which is why Hello Interview's estimate for the same load is ~1 GB/s.
- Note: sharding by `hash(tenant, metric name)` puts every series of one metric on one node, which is a hot spot for a huge metric such as `cpu` across 500k hosts. Production systems usually shard by the full series identity (metric + tags) and fan queries out, trading local aggregation for even load.
- Note: Gorilla itself was an in-memory store; combining its encodings with an LSM tree, as the video does, is a design choice (Prometheus uses Gorilla-style chunks in its own block format, not an LSM tree).
- Related entries: [21 Ad click aggregator](../21-ad-click-aggregator/) (Flink windows, replay, reconciliation) and [18 Rate limiter](../18-rate-limiter/) (quota and 429).

## Today (2026)

- OpenTelemetry (OTLP) is the default instrumentation and wire format for ingestion; Prometheus 3.x has a native OTLP receiver (opt-in flag, metrics only).
- New builds usually put object storage (S3) under the TSDB (Mimir, Thanos) rather than running Cassandra/HBase for raw series. VictoriaMetrics, often listed with them, keeps live data on local disk and uses S3 only for backups.

## Extra depth (my additions, not from the video)

**Plain words.** *Series* = one metric with one exact tag set (`cpu{host=web01,env=prod}`). *Cardinality* = how many distinct series exist. *Percentile (p99)* = the value 99% of samples are below. *Push* = agents send data to us; *pull* (Prometheus style) = we scrape them.

### Example payloads
```
POST /v1/series  [{"name":"cpu.user","tags":{"host":"web01","env":"prod"},
                   "points":[[1766217600,41.2],[1766217610,43.0]]}]    -> 202
POST /v1/alerts  {"name":"high-cpu","query":"avg(cpu.user{env:prod}) by host","op":">","threshold":90,
                  "for_s":300,"notify":["pagerduty:oncall-web"]}
```
`for_s: 300` means "stay above 90 for 5 minutes", so a one-sample spike does not page. Alert states: OK -> pending (condition true, timer running) -> firing -> resolved.

### Worked numbers
| Item | Math | Result |
|---|---|---|
| Series count | 100 hosts × 50 endpoints × 5 status codes | 25,000 series |
| Same, with `user_id` as a tag | 25,000 × 1M users | 25 billion series; at a few KB of index/RAM per active series this is tens of TB, so the TSDB dies |
| Points per series per day | 86,400 s ÷ 10 s | 8,640 |
| Rollup saving | 1 year raw at 10 s = 3.15M points; hourly = 8,760 | ~360x fewer points |
| Alert rules | 1M rules, each a 5-min window of ~30 points | ~30M points in Flink memory, ~0.5 GB at 16 B each, trivial |

### Gotchas the video skips
- **Averages of averages are wrong.** Rolling up p99 latency by averaging p99s is meaningless. Store `min, max, sum, count` (so averages recombine), and for latency store histogram buckets (e.g. counts per latency range) and compute percentiles from merged buckets.
- **Late and out-of-order points.** Agents buffer when the network blips. Accept points up to some age (say 1 h) into the TSDB; Flink's watermark lag (say 30 s) decides how long alerts wait, so a slow agent delays alerts by that much rather than causing false resolves.
- **"No data" alerts.** If a host dies it sends nothing, so a threshold rule never fires. Support an explicit rule "no points for 5 min" (and a heartbeat alert on the pipeline itself, so you notice when monitoring is down).
- **Duplicates.** Agent retries re-send batches. Writing the same (series, timestamp) twice should overwrite, not double-count; sums in rollups need dedupe at ingest or idempotent writes.
- **Push vs pull.** Pull gives free liveness ("target down") and central control of scrape rate; push suits short-lived jobs and firewalled customers, as in this multi-tenant design.

### Failure modes
| What breaks | Effect | Mitigation |
|---|---|---|
| TSDB or writers down | queries stale | Kafka retains data (days); writers catch up; alerts still work off Kafka |
| Kafka lag grows | alerts late | alert on consumer lag and oldest-event age; scale Flink partitions |
| Flink job restarts | lost in-memory windows | checkpoints to durable storage; replay from the committed Kafka offset |
| Redis alert-state lost | duplicate pages | re-evaluate and dedupe by (rule, host, start time); accept one extra page over a missed one |
| Tenant floods cardinality | noisy neighbour | per-tenant active-series cap, 429, and drop or aggregate offending tags |
| Notification provider down | missed pages | retry, second channel, and escalate if unacknowledged |

### What is expected at each level
- **Mid:** agents, queue, time-series storage, simple threshold alerts, dashboards.
- **Senior:** compression and downsampling maths, stream-based alert evaluation, cardinality limits, sharding.
- **Staff+:** correct rollups for percentiles, late data and watermarks, hot-metric sharding, monitoring the monitor, cost per series, multi-region ingest.
