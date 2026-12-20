# Design a web crawler

**Source:** [Hello Interview written breakdown: Web Crawler](https://www.hellointerview.com/learn/system-design/problem-breakdowns/web-crawler) (Hello Interview; a video walkthrough of the same question exists on their channel). Summary is from the article.

![architecture](architecture.png)

## Scope

- Crawl from **seed URLs**, extract **text** per page and store it, in this telling to train an LLM (a search engine would also index and rank).
- **Out:** text processing/training, images and video, JavaScript-rendered pages, login-required pages. You can't reach every page ("dark corners").
- **Non-functional:** fault tolerance (resume without losing progress), **politeness** (robots.txt, no overload), efficiency (**10B pages in under 5 days**), scalability. Average ~2 MB per page transferred (HTML alone is ~30 KB).
- Not user-facing, so define the **system interface** (input: seeds; output: text) and the **data flow** instead of an API: take URL → resolve DNS → fetch HTML → extract text → store → extract links → repeat.

## Simple design

Frontier queue (SQS/Kafka/Redis) → crawler → DNS → web server → S3 for text.

## Deep dives

### 1. Fault tolerance: split into pipeline stages

The one fat crawler does DNS + fetch + parse + link extraction, so any failure loses everything and everything scales together. Break it into **URL Fetcher** (store raw HTML in blob storage) and **Text & URL extraction** (parser workers). Add a **Metadata DB** (DynamoDB) with URL status and links to the HTML/text blobs. **Never put big payloads on a queue**: messages carry the URL's id. Bonus: when requirements change (say include image alt text) you re-run parsing without re-fetching the web.

**Retries for failed fetches:**

| Approach | Verdict |
|---|---|
| In-memory timer | Bad: lost if the crawler dies, and the failure rarely clears in seconds |
| Kafka with manual backoff topics | Good but complex to build and maintain |
| **SQS with exponential backoff** (standard queues deliver **at least once**, so a message can arrive twice; make fetch and parse idempotent by checking URL status in the Metadata DB. Visibility timeout is 0 s to 12 h, default 30 s) | **Great, chosen:** use the visibility timeout, adjusting it with `ChangeMessageVisibility` based on `ApproximateReceiveCount`, and a redrive policy that sends the message to a **dead-letter queue** after N tries (5 here) |

**If a crawler dies mid-fetch:** the URL stays in the queue until confirmed (Kafka: the consumer offset isn't advanced; SQS: the message reappears after the visibility timeout; delete only after the HTML is stored). Same for parser workers.

### 2. Politeness: robots.txt and rate limits

- Download and store each domain's **robots.txt** (the format is standardised as RFC 9309, which does not define `Crawl-delay`; per that RFC, a 4xx response means no restrictions, an unreachable/5xx response means assume everything is disallowed, and a cached copy should not be kept more than about 24 hours) (rules: `Disallow`, `Crawl-delay`, which isn't official and Googlebot ignores it, but is polite to follow).
- For each dequeued URL check the rules: disallowed → ack and drop; allowed but crawled too recently → defer with `ChangeMessageVisibility` (`DelaySeconds` only works for newly sent messages).
- Multiple crawlers can race on the same domain, so use an **atomic per-domain lock** (`Redis SET NX` with TTL = crawl delay).
- Cap at **~1 request/second per domain** using a shared Redis counter (sliding window). To avoid crawlers retrying in lock-step, add **jitter**.

### 3. Scale to 10B pages in < 5 days

- I/O-bound. A network-optimised instance (≈200 Gbps) gives 200 Gbps ÷ 8 ÷ 2 MB ≈ 12,500 pages/s in theory; assume 30% usable ≈ **3,750 pages/s**. Time on one machine ≈ 31 days, so **8 machines ≈ 3.9 days**. Validate with load tests in real life.
  - *Note:* the 2 MB figure counts images, scripts and so on, but this crawler stores only HTML (~30 KB). If it truly fetches only HTML, bandwidth is not the limit (3,750 x 30 KB = ~110 MB/s, under 1 Gbps) and the real bottlenecks become connection count, DNS and CPU for TLS/parsing, so the machine count would come from those. The 2 MB assumption is a deliberately conservative upper bound.
- The 1 request/s per-domain cap does not limit throughput, because you crawl millions of domains at once with thousands of concurrent connections per machine.
  - *Note:* true in aggregate, but not per domain: at 1 request/s a single site yields at most 5 days x 86,400 = 432,000 pages. Any domain bigger than that (large forums, marketplaces, Wikipedia-scale sites) cannot finish inside 5 days at that politeness, so accept partial coverage of giants or negotiate a higher rate.
- **Parser workers**: scale on queue depth (Lambda or ECS Fargate).
- **DNS** is an often-missed bottleneck (the article attributes up to ~70% of a thread's time going to lookups to the Mercator crawler research, an old figure from before custom resolvers; treat it as illustrative): cache lookups in crawlers and use several DNS providers round-robin (a staff candidate's practical idea).
- **URL-level dedup:** check the URL table before enqueueing. **Content-level dedup:** hash the fetched content (different URLs and domains can serve identical pages); either an **indexed hash column** in the Metadata DB (the article's preference) or a **Bloom filter** (Redis RedisBloom `BF.ADD/BF.EXISTS`; probabilistic, false positives mean skipping a page that wasn't really seen). The author calls the Bloom filter "a bit overkill" but notes candidates always raise it.
- **Crawler traps** (self-linking or infinite link generators): store link-hop **depth** from the seed and stop beyond a threshold (15-20).

## More deep dives to consider

JavaScript-heavy sites (headless browser such as Puppeteer), monitoring (CPU, queue depth, failure rates), skipping huge files with an HTTP `HEAD` and `Content-Length`, **continuous recrawling** via a URL Scheduler (by last crawl time/popularity), and **priority crawling** (multiple SQS queues or Kafka topics per priority).

## Today (2026)

- Crawling for LLM training is now contested: many sites block AI crawlers by name in `robots.txt` (e.g. GPTBot, CCBot, Google-Extended), so honour per-user-agent rules and identify your crawler clearly.
- CDNs and bot-management vendors (e.g. Cloudflare) block or challenge AI crawlers by default or offer pay-per-crawl, so expect 403/429 responses and plan for opt-outs and licensing rather than assuming open access.
- Training-data pipelines usually add quality filtering and near-duplicate detection (MinHash/SimHash) on top of the exact-hash dedup described above.

## Expected at each level (from the article)

- **Mid:** the data flow, a simple working crawler, basics of politeness.
- **Senior:** politeness in detail, scaling and meeting the 5-day target, queue behaviour.
- **Staff+:** 3+ deep dives with practical depth; the interviewer should learn something.

## Extra depth (my additions, not from the source)

**System interface and records.**

```
input : crawl(seed_urls[], max_depth=20)          output: text blobs in s3://corpus/{domain}/{url_hash}.txt
queue message: {"url_id":"u_81f3","attempt":1}    (never the HTML)
metadata row : url_id (PK), url, domain, status QUEUED|FETCHED|PARSED|FAILED, depth, content_hash (indexed), html_key, text_key, last_crawled
domain row   : domain (PK), robots_txt, robots_fetched_at, crawl_delay_s, next_allowed_at
```

**Worked numbers (derived from the article's inputs plus my assumptions).**

| Item | Math | Result |
|---|---|---|
| Fleet throughput | 8 machines x 3,750 pages/s | 30,000 pages/s |
| Raw HTML storage | 10B x ~30 KB | ~300 TB in S3 (extracted text maybe 5-10x smaller) |
| Metadata DB | 10B rows x ~200 B | ~2 TB; ~30k writes/s sustained is routine for DynamoDB with enough capacity |
| Open connections | 3,750 pages/s x ~1 s average fetch | ~3,750 concurrent connections per machine |
| Domains needed in flight | 30,000 pages/s at 1 page/s/domain | at least 30,000 domains crawled at the same moment |
| Queue depth | 10B URL ids | fine for SQS, but the frontier needs priority/dedup, so keep "seen" state in the Metadata DB |

**Failure modes.**

| What breaks | Effect | Mitigation |
|---|---|---|
| Fetcher dies mid-download | URL reappears after the visibility timeout | delete the message only after the HTML is in S3 |
| Poison URL (always crashes parser) | retried forever | `maxReceiveCount` 5, then dead-letter queue and inspect |
| Site is slow or hangs | ties up connections | hard timeout (say 10 s), cap response size, `HEAD` first |
| Duplicate messages | same page fetched twice | status check in Metadata DB; hashes make the second copy a no-op |
| Redis (domain locks) down | politeness unenforced | fail closed for fetching: pause crawling rather than hammer sites |
| Spider trap | endless URLs | depth limit, per-domain page budget, URL length cap |

**Level expectations.** The source's bar stands; extra signals: explain the per-domain ceiling above, idempotent workers under at-least-once queues, and what you would monitor (queue age, fetch error rate by domain, robots.txt fetch failures).
