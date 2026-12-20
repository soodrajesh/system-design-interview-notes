# Design WhatsApp / Telegram

**Source:** [System design mock interview: "Design WhatsApp or Telegram"](https://www.youtube.com/watch?v=M6UZ7pVD-rQ) · IGotAnOffer: Engineering · 52 min
**Interviewee:** Mark, ex-Google engineering manager (13 years)

![architecture](architecture.png)

## Scope

| | |
|---|---|
| **In** | send a message, check for new messages, read a message, mark as read. One-to-one text only. |
| **Out** | groups, media, presence. Entry point is the API, not the mobile UI. |
| **Scale** | 10B messages sent/day, doubling within a year (Note: Meta said in 2020 that WhatsApp already delivers ~100B/day, so this is ~10× below the real service) |
| **Latency** | hundreds of ms at p90/p95, not just the average |
| **Availability** | always on |
| **Consistency** | **eventual is fine**: the recipient seeing it a second or two later is acceptable |

## Capacity estimate

- 10B/day ÷ ~100k s/day ≈ **100k msg/s**, peak ≈ **500k/s**, doubling to ~1M/s.
- ~10k req/s per server → ~50 API servers for sends, ~100 once reads are included, with auto-scaling.
  - Note: 10k req/s per server gives ~10 servers at the 100k/s average; ~50 corresponds to the 500k/s peak, and ~100 adds read headroom.
- 100 B per text message → ~**1 TB/day**, ~365 TB/year, ~**1 PB in 3 years**.
  - Note: 10B × 100 B = 1 TB/day is right, but ~1 PB in 3 years assumes no growth. With the stated doubling in year 1 (2 TB/day afterwards) it is ~2 PB. 100 B also ignores ids, timestamps and index overhead, which can double it.

## API (REST)

| Call | Notes |
|---|---|
| `POST /messages/v1` `{sender_id, recipient_id, text}` | 200 on success, 4xx on error; auth token in the header so senders cannot be forged |
| `GET /messages/v1` | list of unread message ids for the caller |
| `GET /messages/v1?message_id=…` | fetch one message |
| mark-read | moves an id from unread to read |

## Components and why

- **Load balancer** (round robin or least-loaded) in front of stateless **API servers**.
- **NoSQL store (DynamoDB)**. A relational DB cannot hold a petabyte on one box and the requirement tolerates eventual consistency. Hosted DynamoDB was chosen because engineer time costs more than infrastructure at the start. Cassandra/MongoDB self-hosted may become cheaper at scale.
- **Consistent hashing** maps a user id to a partition (users are bucketed over N backends). DynamoDB does this internally; named in case a self-run store is needed.
- **Message distributor**: a background job that finds `undelivered` messages and fans them into each recipient's unread list. This is what removes the need for the sender to wait for the recipient.

### Data model

| Table | Fields |
|---|---|
| `messages` | partition key sender/recipient, range key `message_id` (ever-increasing), timestamp, recipient_id, status |
| `users` | user_id, metadata (name, phone), `sent_message_ids`, `unread_message_ids`, `read_message_ids` |

Keeping `unread_message_ids` on the user row makes "check messages" a fast column query rather than a scan.

Note: DynamoDB limits one item to **400 KB** (attribute names included). Three ever-growing id lists on one user row will hit that for a heavy user (a 16-byte id means ~25k ids per 400 KB), and every append rewrites a hot item. A per-recipient inbox table (see below) avoids both. Also, "partition key sender/recipient" is ambiguous: delivery needs messages looked up by *recipient*, so the recipient must lead the key.

## Bottleneck called out

The distributor has to scan an ever-growing message table. Fixes discussed:

- split into **undelivered** and **delivered** tables (the interviewer's feedback singled this out as a good answer),
- or use a DB-level filtered/indexed query,
- run **many distributors partitioned by user space** so one failing does not stop delivery.

Hand-waved and flagged: locking/contention between distributors, and group delivery status (needs more than a single status field).

## Operations

Track average **and** p90/p95 latency, plus availability measured in nines.

## Interview technique called out in the video

- Cut scope early (groups out) and reach a working solution before scaling it out.
- Quick maths only: daily → per-second → bytes, then move on.
- Volunteer the reasoning behind a technology choice (the coach noted Mark should have given the DynamoDB justification without being asked).
- A short detour on load-balancing strategies / consistent hashing is fine; do not spend long on it.
- Use the last minutes to refine: Mark touched on groups, and could have earned more by returning to the locking issue.

## Today (2026)

- Real chat apps do not poll `GET /messages`: recipients hold a persistent connection (WebSocket or similar, plus APNs/FCM push when offline) and the server pushes messages on arrival. The polling distributor is a simplification.
- End-to-end encryption (Signal protocol in WhatsApp) is the default expectation, so servers store ciphertext and delivery state only.

---

## Extra depth (my additions, not from the video)

### API with concrete examples

```
POST /messages/v1
Authorization: Bearer <token>
{"client_msg_id":"7c1e-...","recipient_id":"u_42","text":"running late"}
→ 200 {"message_id":"01JF3Z...","status":"sent","ts":1766200000}      (sender_id comes from the token, never the body)
GET  /messages/v1?after=01JF3Z...&limit=50
→ 200 {"messages":[{"message_id":"01JF40...","sender_id":"u_7","text":"ok","ts":1766200030}]}
POST /messages/v1/01JF40.../read → 204
```

`client_msg_id` is made by the app. If the response is lost and the app retries, the server sees the same id and returns the first result, so no duplicate. Message ids must sort by time (a ULID or Snowflake-style id, i.e. timestamp + counter), so "everything after X" is a range query.

### Simpler data model: one inbox per recipient

| Table | Key | Row |
|---|---|---|
| `inbox` | PK `recipient_id`, SK `message_id` | sender, text/ciphertext, ts, state (`sent`/`delivered`/`read`) |

The sender writes **once straight into the recipient's partition**. Check-messages is a range query on one partition; mark-read is an update of one row; no distributor scan and no growing id lists. Cost: a sent-items view needs a second copy keyed by sender, or an index.

### Worked example: why polling fails

Suppose 100M users are online and the app polls `GET /messages` every 10 s. That is **10M requests/s**, 100× the 100k sends/s, and nearly all return nothing. With a persistent connection, a send costs one push to the recipient's connection: ~100k pushes/s. A connection gateway holds ~100k-1M idle connections per box, so 100M users need roughly 100-1,000 gateway nodes plus a lookup `user_id → gateway` (an in-memory store such as Redis).

### Deep dives

1. **Delivery states (the ticks).** `sent` (server stored it) → `delivered` (recipient device acked) → `read`. Each transition is a small event from the receiver; never move a state backwards.
2. **Ordering.** Per conversation order comes from sorting by `message_id`, not from arrival time. Two phones with skewed clocks must not decide order; the server assigns the id.
3. **Offline recipient.** Message waits in `inbox`; the server sends an APNs/FCM push ("you have a message", no content for privacy). On reconnect the app asks `after=<last id seen>`.
4. **Hot users and groups.** A celebrity group with 1M members turns one send into 1M inbox writes (fan-out on write); alternatives are fan-out on read for huge groups. Left out of the video's scope.
5. **Hash ring detail.** Plain `hash % N` reshuffles almost every key when N changes; a consistent-hash ring moves only ~1/N of keys. Managed DynamoDB hides this.

### Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Distributor crashes mid-batch | some messages stay `undelivered` | status flip is idempotent; next run redoes them; per-user-range workers |
| Two distributors take the same message | duplicate unread id | conditional write (`attribute_not_exists`) or dedupe on `message_id` |
| Hot partition (one very chatty user) | throttling | write-shard the key or split by conversation |
| Client retries after timeout | duplicate send | `client_msg_id` dedupe |
| Region outage | no messages for its users | multi-region table, route users to nearest healthy region; accept short eventual-consistency window |

