# Design a distributed cache (Redis / Memcached)

**Source:** [Distributed Cache (Redis): System Design Interview](https://www.youtube.com/watch?v=q7i31S4X8RU) · TechPrep · ~21 min. Read from the transcript. Hello Interview also has a [Distributed Cache breakdown](https://www.hellointerview.com/learn/system-design/problem-breakdowns/distributed-cache) (Premium; public outline only: set/get/delete, TTL, LRU, 1 TB and 100k requests/s peak, < 10 ms, hot-key reads and writes, performance).

![architecture](architecture.png)

## Requirements

- **Functional:** store a value against a key, retrieve by key, delete, support **TTL** and automatic **eviction** when memory is full.
- **Non-functional:** strictly **sub-millisecond** reads and writes; linear scaling to tens of millions of requests/s and terabytes; **high availability, AP in CAP terms** (a node failure must not take down the cluster); minimal data loss during topology changes.

## Core data structure

A **hash table** gives O(1) average lookup/insert/delete. Memory is finite, so combine it with a **doubly linked list** for **LRU**: accessing an item moves it to the head; when full, the tail is unlinked (O(1) because the list is doubly linked) and its key deleted from the hash map (O(1)).

## API

Typically a lightweight binary or custom TCP protocol (e.g. Redis's RESP), not HTTP: `GET key → value | null`, `SET key value [ttlSeconds]`, `DEL key`.

## High-level design

- An **application client** embeds a **cache client SDK**, a "smart router" holding the cluster topology that decides which node owns a key, avoiding an extra hop to a central proxy.
- **Cache nodes** are independent servers, each holding an in-memory hash table for a slice of the keys.
- The skeleton ignores failures and key placement, which the deep dives address.

## Deep dives

### 1. Partitioning: consistent hashing with virtual nodes

- **Modulo hashing** (`hash(key) mod N`) breaks when N changes: with keys 1-5 on 3 nodes, dropping to 2 nodes sent four of the five keys to the wrong node (80%), triggering a **cache-miss storm** that can crush the database the cache protects.
- **Consistent hashing:** hash both nodes (by IP) and keys onto a ring (a 32-bit space using e.g. murmur or SHA-256); a key belongs to the first node clockwise. When a node disappears, only its keys move to the next node; the rest of the cluster is unaffected. (An equivalent lookup uses a balanced BST to find the smallest node hash ≥ the key's hash.)
- **Virtual nodes:** a few physical nodes on a ring give uneven load and ignore differing capacities, so map each physical node to hundreds of virtual nodes (`A#1`, `A#2`, …). The hash function scatters near-identical names far apart, giving even distribution and balanced rebalancing.

### 2. Concurrency inside a node

Multi-threading with locks causes context switching and contention. The three-part answer (what Redis does):

1. **I/O multiplexing** (epoll on Linux, kqueue on macOS): one thread watches thousands of sockets and reports which are ready.
2. A **single-threaded event loop** dequeues ready events, parses the command, executes it against memory, and replies, strictly sequentially, hundreds of thousands of times a second. Scale out by adding nodes, not threads.
3. **Lock-free execution:** because only one command runs at a time, there is nothing to lock, so all CPU time goes to reading and writing data.

### 3. Availability

- **Master/replica topology** per partition: the master takes writes; replicas hold copies and take over on failure.
- **Asynchronous replication:** the master applies the write in RAM, answers the client at once, and streams to replicas in the background: millisecond responses, at the price of eventual consistency and a tiny risk of loss if the master dies before syncing, usually fine for a cache.
- **Gossip protocol:** every node pings a few random peers each second to exchange state; if a master stops responding, healthy nodes share the failure, agree, and **promote a replica** automatically, with no fragile central monitor.
- **Read replicas:** a single master can become a CPU bottleneck, so route read-only commands to replicas and scale reads by adding replicas.

### 4. Hot keys

A celebrity tweet makes millions request one key, overloading its shard regardless of cluster size. **Key salting**: store the value under `key:1 … key:n` so it lands on n nodes, and let clients pick a random suffix on read. Add an **L1 in-process cache** in each application server (a tiny, short TTL such as 5 s) so many requests never reach the cache network.

## Complete flows

- **Write (create profile for user 99):** load balancer → app server; SDK hashes `user99`, consults its ring copy, finds master B; sends SET over TCP; B's multiplexer flags it, the event loop writes to the hash table in O(1) and acknowledges, then streams to replica B in the background. Gossip continues independently.
- **Read:** app server checks L1; on a miss the SDK sends GET to replica B; the event loop returns the value; the app stores it in L1 with a short TTL and returns the HTTP response. Later reads for that key skip the cluster.

## Extra discussion points

- **Cache-aside vs write-through:** cache-aside has the app read the DB on a miss and populate the cache; write-through writes via the cache which synchronously updates the DB (slower writes, higher consistency).
- **Persistence:** Redis can snapshot to disk (RDB) or append to a log (AOF) to rebuild after a total power loss.
- **Thundering herd:** when a hot key expires, thousands of misses hit the database; add **TTL jitter** or **probabilistic early recomputation** to refresh before expiry.

## Notes

- Note: the video's 80% (4 of 5 keys) comes from a 5-key sample. In the long run, going from N to N-1 nodes by modulo hashing moves (N-1)/N of all keys (2 of 3 when 3 becomes 2; 3 of 4 when 3 becomes 4), versus about 1/N with consistent hashing.
- Note: Redis does not keep a true LRU linked list. It approximates LRU (and LFU) by sampling a few random keys (`maxmemory-samples`, default 5) and evicting the worst; the hash-map plus doubly-linked-list design is the textbook version. Memcached uses a segmented LRU. Replicas in Redis Cluster serve reads only after the client sends `READONLY`, and may return stale data.
- Note: real Redis Cluster does not use a hash ring with virtual nodes; it maps keys to 16,384 fixed hash slots (CRC16) that are assigned to masters and migrated between them. The ring is the general technique (Dynamo, Cassandra, Memcached clients). Also, since Redis 6 network I/O can use extra threads, but command execution is still single-threaded; Memcached, by contrast, is multi-threaded.

## Related entries

[17 URL shortener](../17-url-shortener/) and [03 Spotify](../03-spotify/) (cache layers in practice), [18 Rate limiter](../18-rate-limiter/) (Redis sharding and Lua atomicity), [20 Web crawler](../20-web-crawler/).

## Today (2026)

- Valkey (the Linux Foundation fork of Redis 7.2) is offered by AWS (ElastiCache/MemoryDB) and other clouds as the open-source alternative, and is widely the cheaper managed option; I could not confirm it is literally the "default" engine everywhere. Redis 8 returned to an OSI-approved licence option (AGPLv3) after the 2024 licence change.
- Both now offload socket I/O to multiple threads (Valkey 8, Redis 8) while keeping single-threaded command execution, so "single-threaded" is still the right model for correctness reasoning.

## Extra depth (my additions, not from the video)

**Plain words.** *TTL* = time-to-live, after which a key disappears. *LRU* = least recently used, the first thing evicted. *Replica* = a live copy of a master. *Gossip* = nodes tell random peers what they know. *Hot key* = one key receiving a huge share of traffic. *Cache-aside* = the app checks the cache, on a miss reads the database and fills the cache.

### API in practice
```
SET session:42 "{...}" EX 3600     # value expires in 1 hour
GET session:42                      # -> value or (nil)
DEL session:42
```
Cache-aside read: `v = GET k; if v is nil: v = db.read(k); SET k v EX 300+random(0,60)`. The random part is the TTL jitter.

### Sizing
| Item | Math | Result |
|---|---|---|
| Memory | 1B keys × ~300 B (key + value + ~70 B overhead) | ~300 GB; at 75% fill of 64 GB nodes = ~7 masters, ~14 with one replica each |
| Throughput | 10M ops/s ÷ ~100k ops/s per single-threaded node (no pipelining) | ~100 masters, so throughput, not memory, decides node count at this target |
| Virtual nodes | 100 vnodes per node gives per-node load within roughly ±10% (error shrinks like 1/sqrt(vnodes)) | even enough; 1 vnode per node can be 2-3x off |
| Adding a 4th node | consistent hashing moves ~25% of keys; modulo moves 75% | the rest of the cluster keeps its cache |

### Two worked scenarios
- **Hot key.** One key gets 300k reads/s; a node serves ~100k/s. Salt it into n=4 copies (`key:1..4`): ~75k/s each. Cost: a write or invalidation must hit all 4 copies, and they can briefly disagree.
- **Stampede.** A key read 10k times/s expires; the database query takes 50 ms. During that 50 ms about 10,000 × 0.05 = **500** requests all miss and hit the database. **Single-flight** (one request recomputes, the others wait for it) cuts that to 1; serving the stale value while one request refreshes also works.

### Failure modes
| What breaks | Effect | Mitigation |
|---|---|---|
| Master dies with unreplicated writes | the last few ms of writes are lost | acceptable for a cache; for stricter needs use `WAIT` or a database |
| Network partition | old master keeps taking writes until it notices | node timeout, and `min-replicas-to-write` so an isolated master stops accepting writes |
| Cold cache after restart or deploy | all reads hit the database | warm up gradually, rate-limit database fallbacks, keep replicas |
| Huge value or key (say 1 GB) | blocks the single event loop for everyone | cap value size, use `UNLINK` (async delete) and `SCAN`, never `KEYS *` |
| Stale topology in client | requests go to the wrong node | server answers `MOVED`/`ASK`; client refreshes its map |
| Memory full with `noeviction` | writes fail | pick an eviction policy (`allkeys-lru`) for a pure cache |
| Replica reads | stale data | only for data that tolerates it; read from master otherwise |

### What is expected at each level
- **Mid:** hash table plus LRU, TTL, cache-aside vs write-through, why sharding is needed.
- **Senior:** consistent hashing with vnodes, replication and failover, hot keys, thundering herd, sizing for memory and ops/s.
- **Staff+:** slot-based vs ring partitioning, split-brain handling, consistency of invalidation across L1/L2, cost per GB, when to use a database instead.
