# Design Twitter

**Source:** [Twitter system design mock interview (with Senior Software Engineer)](https://www.youtube.com/watch?v=3yW856jAbZA) · IGotAnOffer: Engineering · 55 min
**Interviewee:** Eugene (senior engineer and manager since 2010; runs the Crushing Tech Education channel). Interviewer: Tom.

![architecture](architecture.png)

## Scope

- **In:** post a tweet (text, links, photos, video), **home timeline** (followees' tweets + own + ads) and **user timeline** (own tweets), follow / unfollow. Search only if time allows.
- **Assumptions:** read-heavy (about 1:10-1:20 writes to reads); **eventual consistency of 30-60 s** is fine; recent data dominates, but old tweets must stay searchable.

## Estimates

| | |
|---|---|
| Users | 1B active, ~200M daily, ~100M tweet per day, ~200 followers on average (20 used for fan-out maths) |
| Tweet size | ≤ 280 chars (text is small); ~200 KB average including media |
| Writes | 100M ÷ 86,400 ≈ **1.2k/s**, peak ×5-10 = **6-12k/s** |
| Fan-out | ~12k/s × 20 followers ≈ **~100k timeline inserts/s** as stated. Note: 12k × 20 = 240k/s at peak (≈24k/s average); either way the order of magnitude is 10⁵ at peak. Note: the same table says the average user has ~200 followers but uses 20 for the maths. With 200 the average fan-out is 1.2k × 200 = **~240k inserts/s** and ~1.2M/s at peak, which is why the celebrity cut-off and in-memory timelines matter |
| Storage | 100M × 200 KB = **20 TB/day** (the video states 10 TB/day, which is a slip) |

## API

- `POST /v1/tweets {user_id, content, media}` (media uploaded through a **separate endpoint**, only links stored in the tweet)
- `POST /v1/users/{id}/follow` and `DELETE /v1/users/{id}/follow`
- `GET /v1/timelines/home?page&page_size` and `GET /v1/timelines/user/{id}?page&page_size`; the caller id comes from the header

## Data model

- `tweet(tweet_id, user_id, created_at, content)`; media links live inside content.
- `user_relation(follower_id, followee_id)`: many-to-many, 2 rows per follow in the naive version. Improvement: split into **followers** and **followees** tables, scaled separately (at the cost of two writes that can briefly disagree).
- `user` table (standard).

## Components

| Component | Role |
|---|---|
| **Tweet processor** | Receives tweets, calls the **asset service** for media (object store + CDN, returns a media UID) and optionally a **URL shortener**, writes to the DB, returns success, then publishes to Kafka |
| **Cassandra** | Tweet store: wide rows sorted by time, so the latest N tweets of a user can be read without touching old data. **Redis** cache beside it (write-through; cache failures never block the user). Note: a wide row means one partition key with many rows ordered by a clustering column. "Latest tweets of a user" needs `user_id` as the partition key and `tweet_id` (time-sortable) as the clustering key. That conflicts with partitioning by tweet id in the deep dive below; keep a second table for "tweet by id" and a per-user table for timelines of own tweets. Also keep one user's partition bounded (e.g. bucket by month), since Cassandra partitions are best kept under roughly 100 MB |
| **Kafka** | Hub for all downstream consumers: timeline generation, search indexing, analytics. Partitioned by **tweet id** (not user id) so celebrities do not create hot partitions |
| **Fan-out consumers** | For each tweet, read the author's followers from the **user graph service** (key-value DB) and emit a tuple `(author, follower, tweet id)` per follower |
| **Redis channels** | One per user (queue-like); timeline writers listen and push the id into that user's timeline. Note: Redis Pub/Sub is fire-and-forget (at-most-once, nothing stored), so a writer that is offline misses tuples. Keep Kafka as the durable source and let the timeline writers consume Kafka directly (or use Redis Streams) if you cannot lose inserts |
| **Redis timelines** | `user → doubly linked list` of ~500 recent tweets. Insert and delete at the ends are O(1), and it all stays in memory, so reads are instant. Note: in real Redis this is a List (internally a linked list of compact blocks); `LPUSH` is O(1) and `LTRIM` to 500 costs only as many elements as it removes, so one trim per push is cheap |
| **Timeline service** | Reads Redis; on a miss (inactive user) asks the user graph for followees, pulls their tweets through the **tweet service** and builds the timeline on demand |

The whole hot path is kept in RAM: Kafka → Redis channels → Redis timelines.

## Deep dive: partitioning tweets

| Option | Result |
|---|---|
| By **user id** | A user's tweets on one server and easy reads, but hot users overload a server |
| By **tweet id** | Even distribution (the main entity is the tweet), but a user timeline must query every partition |
| **Double hashing** (user then tweet id) | Spreads load while keeping some locality, but moving partitions is complex, so "questionable" |

He settled on tweet id, possibly with double hashing.

## Improvements

- **Popular users:** this pipeline is for normal accounts (< ~10k-50k followers). For a user with 80M followers creating 80M tuples would stall the system, so mark popular users and **pull their tweets at read time** and merge into the timeline.
- **Globally unique, time-sortable IDs:** 64-bit Snowflake-style: 1 sign bit + 41-bit timestamp + 10-bit worker id + 12-bit sequence (4,096 IDs per worker per millisecond). Note: 41 bits of milliseconds lasts about 69 years from a chosen start date, and the 10 worker bits allow 1,024 generators. Time-ordered ids let Cassandra serve "last 20/100/500" without scanning history.
- Split the follower/followee tables as above.
- Search and analytics are extra consumers on the same Kafka stream.

## Coach feedback noted in the video

- Reduce the question to the main workflows, confirm functional and non-functional assumptions, then check adjacent features.
- Estimate capacity, then API, then main entities, then the architecture.
- Pub/sub (Kafka) to decouple publishing from processing was called out as a good decision.
- Walk the diagram a second time out loud; it catches things you missed.
- Finish with corner cases: uneven traffic from popular users, and the DB as the usual bottleneck, with several approaches and their trade-offs.

## Today (2026)

- Home timelines are now typically ranked, not just reverse-chronological: fan-out supplies in-network candidates, then an ML ranker (often embedding-based retrieval for out-of-network "For You" content) orders them.
- Redis timelines would hold candidate tweet ids; ranking and ad insertion happen in the timeline service at read time.

## Extra depth (my additions, not from the video)

### API examples

```
POST /v1/tweets  Idempotency-Key: 6c1e...
{"text":"hello","media_ids":["m_77"]}                      -> 201 {"tweet_id":"1735...","created_at":"..."}

GET /v1/timelines/home?limit=20&cursor=1735000000000000001  -> 200 {"tweets":[...],"next_cursor":"1734..."}
DELETE /v1/tweets/1735...                                   -> 204
```

Cursor = the last tweet id seen. Because ids are time-sortable, "older than this id" is stable even while new tweets arrive (page numbers are not).

### Worked example: one tweet, one follower

1. Alice (500 followers) posts. The processor assigns id `T=1735...` (time-sortable), writes it to Cassandra, replies 201, publishes `{T, alice}` to Kafka (~tens of ms).
2. A fan-out consumer reads Alice's 500 follower ids from the user graph and emits 500 tuples `(alice, f_i, T)`.
3. Each tuple reaches a timeline writer, which does `LPUSH timeline:f_i T` then `LTRIM timeline:f_i 0 499`.
4. Bob (a follower) opens the app: the timeline service reads `LRANGE timeline:bob 0 19` (20 ids), fetches the 20 tweets from cache/Cassandra by id, merges in celebrity tweets and ads, and returns the page.

Memory for timelines: 500 ids x 8 B = 4 KB per user. For 200M daily users that is **~0.8 TB** (build timelines only for active users), so a modest Redis cluster holds it. The 20 TB/day of tweet+media storage is what needs object storage and tiering, not the timelines.

### Cases the video left open

- **Delete a tweet:** remove from Cassandra, then publish a delete event; timelines hold only ids, so readers skip ids whose tweet no longer exists (lazy cleanup) instead of editing every follower list.
- **Unfollow:** takes effect for new tweets at once; old ids already in the list can be filtered at read time by checking the follow set.
- **Follow:** backfill the new followee's last ~20 tweets into the follower's timeline, or merge them at read time.
- **Edit/retweet:** a retweet is a new tweet id pointing at the original; counts (likes, retweets) are kept in a separate counter store, not in the timeline.

### Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Fan-out consumers lag | followers see tweets late (beyond the 30-60 s target) | autoscale on Kafka lag; alert on lag; prioritise normal accounts over bulk backfills |
| Redis timeline node lost | those users' timelines empty | rebuild on demand from followees' tweets (the miss path); replicas for hot shards |
| Cassandra node lost | reads served by other replicas | replication factor 3, quorum reads/writes where needed |
| Kafka partition hot | slow downstream processing | partition by tweet id (as in the video) |
| Celebrity tweets | fan-out storm | the read-time merge path (above) |

### What is expected at each level

- **Mid:** post and read paths, SQL or NoSQL choice, simple cache, knows fan-out-on-write vs on-read.
- **Senior:** estimates, Kafka decoupling, timeline cache, celebrity hybrid, partitioning trade-offs.
- **Staff+:** fan-out cost with realistic follower skew, cache memory sizing, delete/unfollow semantics, ranking and ad insertion, multi-region.
