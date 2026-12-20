# Design a URL shortener (Bit.ly)

**Source:** [Hello Interview written breakdown: Bit.ly](https://www.hellointerview.com/learn/system-design/problem-breakdowns/bitly) (Evan King, Hello Interview; the page also links a video walkthrough). This summary is from the article, not from watching the video.
**Level of the question:** entry-level, but a good test of depth.

![architecture](architecture.png)

## Scope

- **In:** shorten a long URL (optional custom alias, optional expiry), redirect a short URL to the original.
- **Out:** accounts, click analytics, spam/malicious-URL filtering.
- **Non-functional:** unique codes, redirect in under 100 ms, 99.99% availability (**availability over consistency**), 1B URLs and 100M DAU.
- **Key observation:** roughly **1,000 reads for every write**, which drives caching, DB choice and the read/write split.

## API

- `POST /urls {long_url, custom_alias?, expiration_date?}` → `{short_url}`
- `GET /{short_code}` → HTTP **302** redirect (an expired link returns **410 Gone**).

**301 vs 302:** a 301 is cached permanently by browsers, so you lose control (cannot expire/change a link, cannot count clicks). 302 keeps every request flowing through you. (The article's comment section debated this; the consensus is that a URL shortener is an indirection service, so keep control.)

*Note:* per HTTP caching rules (RFC 9110/9111) a 301 is cacheable by default, while a 302 is cached only if the response carries explicit freshness headers (`Cache-Control: max-age`, `Expires`); browsers vary in practice. So "302 is never cached" is the default, not a guarantee: send `Cache-Control: private, max-age=0` (or a short max-age if you deliberately want edge caching of hot links). 307/308 are the method-preserving variants of 302/301 and also fine.

## Making short codes unique

| Approach | Verdict |
|---|---|
| Prefix of the long URL | Bad: different URLs collide |
| **Hash** (SHA-256 on the canonicalised URL, base62-encode, keep 8 chars) | Great, but collisions are possible as the table fills; needs a UNIQUE constraint and bounded retries with a salt (62^8 = 218 trillion codes, so with 1B rows a fresh code collides with probability about 1B / 218T = 0.0005%, rare but real). Deterministic hashing also makes the same long URL map to the same code, which you may not want (separate expiry, analytics, aliases) |
| **Counter + base62** | Great: no collisions. A Redis `INCR` is atomic and single-threaded; 1B ids is only 6 base62 chars (`15ftgG`), and 62⁷ exceeds 3.5 trillion |

Counter caveats: codes become **predictable** (enumeration; also reveals your volume). Mitigate with a reversible shuffle (a fixed-width block cipher or Feistel permutation of the counter; a plain XOR with one secret is weak because a few known pairs reveal the key) or accept it since shortened URLs are usually public. Keep custom aliases from colliding with generated codes by reserving a prefix or namespace.

## Making redirects fast

1. **Index**: short code as primary key (B-tree) instead of a full table scan. Necessary but not enough: 100M DAU x 5 redirects / 86,400 s = ~5.8k/s average, x100 spike allowance = ~600k reads/s, would overwhelm one database.
2. **Redis/Memcached cache** (memory ≈ 100 ns vs SSD ≈ 0.1 ms vs HDD ≈ 10 ms). Use LRU eviction and a TTL no longer than the URL's expiry. Cold start after a restart still hits the DB.
3. **CDN plus edge compute** (Cloudflare Workers, Lambda@Edge): popular redirects never reach the origin. Trade-offs: invalidation across PoPs, cost, function limits, harder debugging.

## Scaling

- Data is small: ~200-500 bytes per row × 1B ≈ **500 GB**, within one SSD-backed Postgres. Writes are ~1/s, so almost any database works ("pick what you know; Postgres if unsure"). Replicate for availability; snapshot backups.
- **Split the read service and the write service** and scale each horizontally.
- Multiple write instances need one source of truth for the counter: central **Redis counter with batching** (each instance reserves e.g. 1,000 values at a time, so Redis is hit rarely and is nowhere near its 100k+ ops/s capacity). Use Sentinel or Cluster for failover. Losing a few values on failover is harmless because only uniqueness is needed and the DB's UNIQUE constraint backs it up.
  - *Note:* the real risk is the opposite of "lost": Redis replicates asynchronously, so a promoted replica can have an older counter and **re-issue values already handed out** (Redis docs: acknowledged writes can be lost on failover). The UNIQUE constraint catches the duplicate insert; handle it by fetching a fresh batch and retrying. Bumping the counter by a safety margin after a failover also works.
- **Multi-region:** give each region a disjoint counter range (region A 0-1B, region B 1B-2B) to avoid cross-region coordination.
- Alternatives raised in the discussion: Postgres sequences or DynamoDB for the counter; Snowflake-style ids (but 11-character codes instead of ~7).

## What each level is expected to show

- **Mid:** working create/redirect flow, a uniqueness strategy, why 302, basic indexing, caching with a nudge.
- **Senior:** drive the conversation, hashing vs counter trade-offs, cache invalidation for expiry, DB choice with justification, read/write split, scaling the counter.
- **Staff+:** see past the textbook; multi-region counter ranges, Redis-failover behaviour, security implications of predictable codes, alias collisions, expiry clean-up, and how it evolves.

## Extra depth (my additions, not from the source)

**API details.**

```
POST /urls {"long_url":"https://example.com/a/very/long/path","custom_alias":"spring-sale","expiration_date":"2027-03-01"}
-> 201 {"short_url":"https://sho.rt/spring-sale"}
-> 409 {"error":"alias_taken"}        400 invalid/blocked URL        429 rate limited
GET /8m0Kx  -> 302 Location: https://example.com/a/very/long/path   (410 if expired, 404 if unknown)
```

**Data model.** `urls(short_code PK, long_url, created_at, expires_at, owner_id NULL)`. Aliases live in the same table (the alias is the `short_code`), which makes alias-vs-generated collisions a plain UNIQUE violation. Reserve a character (say a generated code never contains `-`) so generated codes can never equal a user alias.

**Worked example: counter to code.** Alphabet `0-9a-zA-Z` (62 symbols). Counter value 123,456,789 in base 62: 123,456,789 = 8 x 62^4 + 22 x 62^3 + 0 x 62^2 + 46 x 62 + 33, and the digit values 8, 22, 0, 46, 33 are the symbols `8`, `m`, `0`, `K`, `x` = **`8m0Kx`** (5 characters). 62^5 = 916M, so ids above 916,132,832 need 6 characters, and 6 characters last until 62^6 = 56.8B. At 100k new URLs/day, 1B ids take ~27 years to use up, so 6 characters is plenty for a long time.

| Cache check | Math | Result |
|---|---|---|
| Hot set | 600k/s spike, traffic is skewed (say 1% of codes get 90%) | 10M hot codes x ~500 B = ~5 GB, fits in one Redis |
| Origin load with 95% hit | 600k x 5% | ~30k/s reaches Postgres, still replicas-and-indexes territory |

**Failure modes.**

| What breaks | Effect | Mitigation |
|---|---|---|
| Redis cache down | all reads hit Postgres | replicas for reads, request coalescing, rate-limit; CDN absorbs hot links |
| Redis counter down | cannot create new codes (redirects unaffected) | instances keep using their leased batch; fail over with a counter margin |
| Write instance crashes with an unused batch | up to 1,000 codes skipped | harmless: ids are only for uniqueness |
| Expired link cached by CDN/browser | still redirects after expiry | cache TTL no longer than time-to-expiry; do not allow `max-age` beyond it |
| Abuse (malware, phishing links) | reputation damage | out of scope here; mention URL reputation checks and per-user rate limits |
