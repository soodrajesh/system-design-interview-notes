# Design a distributed rate limiter

**Source:** [Hello Interview written breakdown: Distributed Rate Limiter](https://www.hellointerview.com/learn/system-design/problem-breakdowns/distributed-rate-limiter) (Hello Interview; the same problem is also covered in their ex-Meta staff engineer video and in ByteByteGo's chapter "Design a Rate Limiter"). Summary is from the article.

![architecture](architecture.png)

## Scope

- Request-level, **server-side** limiter for a social-media API.
- **Functional:** identify clients by user id, IP or API key; enforce configurable rules (e.g. 100 requests/minute/user); reject excess with **HTTP 429** and helpful headers.
- **Out of scope:** analytics on limiter data, long-term persistence, strong cross-node consistency.
- **Non-functional:** < 10 ms added latency, highly available (eventual consistency OK), **1M requests/s across 100M DAU**.
- Interface: `isRequestAllowed(clientId, ruleId) → {passes, remaining, resetTime}`.
- Entities: Rules, Clients, Requests.

## Where to put it

| Placement | Verdict |
|---|---|
| **In-process** (each app server counts locally) | Bad: each server sees only a fraction of traffic; limits drift by the server count |
| **Dedicated service** (app asks "may I?") | Good: global state and rich context (plan tier, endpoint), but adds a network hop to every request and a new failure point |
| **API gateway / load balancer** | **Great, chosen:** blocks at the edge so app servers never see rejected traffic. Limitation: only request data (headers, URL, IP, token) is visible, so encode plan tier in the JWT if needed |

Layered rules are normal (per user, per IP, global, per endpoint); enforce the most restrictive.

## Algorithms

| Algorithm | Notes |
|---|---|
| Fixed window counter | Simplest; boundary bursts (100 at 12:00:59 plus 100 at 12:01:00) |
| Sliding window log | Exact; stores every timestamp, memory-heavy |
| Sliding window counter | Weighted previous + current windows; cheap approximation assuming even traffic |
| **Token bucket (chosen)** | Bucket size = burst allowance, refill rate = sustained rate; state is just `(tokens, last_refill)`. What Stripe uses. Watch the cold-start full bucket |

## State in Redis, and the race

Gateways must share state, so keep each client's bucket in **Redis**: `HMGET` the bucket, compute refill, `HSET` the new values, `EXPIRE` after an hour of inactivity. A `MULTI/EXEC` block alone is **not** enough: the read happens outside the transaction, so two gateways can both see one token and both allow. Fix: do read-compute-write inside **one Lua script**, which Redis runs atomically (widening the atomic boundary to the whole read-modify-write).

*Note:* verified against the Redis docs: a script blocks all other commands while it runs, so it is atomic. In Redis Cluster every key the script touches must be passed as `KEYS` and live in one hash slot; one bucket key per client satisfies that. Take the time from Redis (`TIME`) inside the script rather than from each gateway, so gateway clock skew cannot corrupt the refill maths. Keep scripts short, since they stop the shard while they run.

## Response

Fail fast with **429** rather than queueing (queues eat memory, invite retries, make latency unpredictable). Include `X-RateLimit-Limit`, `X-RateLimit-Remaining`, `X-RateLimit-Reset` and `Retry-After` so clients can back off.

## Deep dives

1. **Scale to 1M req/s.** One Redis does maybe 50-100k checks/s, since each check needs several operations. Shard by client identifier with **consistent hashing**, so each client's state lives on exactly one shard (~10 shards). In practice use **Redis Cluster** (16,384 hash slots) instead of hand-rolled routing.
   - *Note:* Redis Cluster maps keys with a fixed hash-slot table (CRC16 mod 16,384), which is not classic consistent hashing but gives the same property (one owner per key, small moves on resharding). Ten shards at 100k checks/s each leaves no headroom; size for peak plus failover, e.g. 15-20 shards. The article itself says 100M DAU in the requirements and 10M users in the deep dive; the 1M req/s figure is what drives sizing.
2. **Availability and failure mode.** Replicas per shard with automatic promotion. If Redis is unreachable choose: **fail-open** (stays up, but if Redis died because of a traffic spike, you now send all of it downstream: cascading failure) or **fail-closed** (protects the backend, but takes the API offline and invites aggressive retries). For a social platform they choose **fail-closed**; payment systems also tend to. Add monitoring and an alert when fail-open is triggered.
   - *Note:* the article picks fail-closed for a social platform, but many production limiters fail open or fall back to a coarse local per-gateway limit so a limiter outage does not become a full outage. Either is defensible; state the trade-off and the choice. Redis replication is asynchronous, so a failover can lose a few recent counts, which only means a client briefly gets a slightly larger allowance.
3. **Latency.** Connection pooling (avoids 20-50 ms TCP setup) and regional gateways + Redis (tolerate eventual consistency between regions). Local caching of counters, pipelining and batching are possible but risky/unnecessary.
4. **Hot keys.** Legitimate heavy clients: client-side limiting (SDKs that honour the headers), batching, premium tiers. Abuse: auto-block after repeated violations (blocklist in one shard), upstream DDoS protection (Cloudflare, AWS Shield). Set higher per-IP limits because of NATs and shared Wi-Fi.
5. **Dynamic rules.** Poll a config store every ~30 s (simple, delayed) or push via **ZooKeeper**/pub-sub (fast, more complexity; justified for incident response).

## Today (2026)

- LLM and agent APIs commonly rate-limit by **tokens per minute** (plus concurrency), not just requests, so the bucket cost per call varies with the request; the same Redis token-bucket design works with a variable decrement.

## Related reading from the same research

ByteByteGo's chapter walks the same ground with leaky bucket and Redis `INCR`/`EXPIRE` counters, and the Jordan Has No Life and TechPrep videos give shorter takes (see [ROADMAP.md](../ROADMAP.md)).

## Extra depth (my additions, not from the source)

**Rules and example response.**

```
rule: {"id":"user_default","key":"user_id","capacity":100,"refill_per_sec":1.667,"cost":1}   # 100 requests/minute, bursts to 100
HTTP/1.1 429 Too Many Requests
Retry-After: 12
X-RateLimit-Limit: 100   X-RateLimit-Remaining: 0   X-RateLimit-Reset: 1766200060
```

**The atomic script (token bucket, one round trip).**

```lua
-- KEYS[1]=bucket  ARGV[1]=capacity  ARGV[2]=refill per second  ARGV[3]=cost
local t = redis.call('TIME'); local now = t[1] + t[2] / 1e6
local b = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(b[1]) or tonumber(ARGV[1])      -- new client: full bucket
local ts = tonumber(b[2]) or now
tokens = math.min(tonumber(ARGV[1]), tokens + (now - ts) * tonumber(ARGV[2]))
local ok = tokens >= tonumber(ARGV[3])
if ok then tokens = tokens - tonumber(ARGV[3]) end
redis.call('HSET', KEYS[1], 'tokens', tokens, 'ts', now)
redis.call('EXPIRE', KEYS[1], 3600)
return {ok and 1 or 0, math.floor(tokens)}
```

**Worked example.** Capacity 100, refill 100/60 = 1.67 tokens/s. A client sends 100 requests at t=0 (all allowed, bucket 0). At t=30 s the bucket holds 30 x 1.67 = 50 tokens, so 50 more are allowed at once. In any 2-second window the most it can send is 100 + 2 x 1.67 = ~103, whereas a fixed window allows 200 across a boundary. That is the burst-vs-sustained trade-off in numbers.

| Sizing | Math | Result |
|---|---|---|
| Memory | 100M clients x ~150 B per bucket (key + 2 fields) | ~15 GB worst case, spread over shards; idle buckets expire after 1 h |
| Shards | 1M checks/s / ~70k safe checks/s per shard | ~15 shards, plus a replica each |
| Added latency | pooled connection, one EVALSHA, same region | typically 1-3 ms, inside the 10 ms budget |

**Failure modes.**

| What breaks | Effect | Mitigation |
|---|---|---|
| Shard primary dies | its clients unchecked during failover (seconds) | per-shard replica, failure policy above |
| Hot client (one key, one shard) | that shard saturates | client-side limiting, block list, upstream DDoS protection |
| Gateway clock skew | wrong refill | use Redis `TIME` as in the script |
| Rule push lost | some gateways on old limits | version the rules, poll as a backstop |
| Shared NAT (office, school) | many users share one IP limit | higher IP limits, prefer user id or API key when known |

**Level expectations (my reading).** Mid: pick an algorithm, say where it lives, return 429. Senior: Redis atomicity, sharding, fail-open vs fail-closed. Staff+: hot keys, multi-region consistency, rule rollout, protecting the limiter itself.
