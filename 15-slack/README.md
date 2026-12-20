# Design Slack

**Source:** [System design expert deep dive: "Design Slack" (ex-Apple engineering manager)](https://www.youtube.com/watch?v=Zk15rDp31fk) · IGotAnOffer: Engineering · 52 min
**Presenter:** Saravanan, ~20 years building large distributed systems and security platforms (LinkedIn, Confluent, Adobe, Apple), now working on AI systems. This is a solo lecture rather than a back-and-forth mock interview.

![architecture](architecture.png)

## Structure he recommends for a design interview

Functional requirements → non-functional requirements (with numbers) → main entities → APIs → high-level design → deep dives (failure modes, scale). Keep requirements to ~12 minutes max; listen to the interviewer's signals about which section to pivot to (entities, high-level design, or estimation). Start with the simplest design: *"complexity should be earned by measured failure."*

## MVP scope (a "Slack-like" prompt is ambiguous; pick 3-4 features)

1. Send messages in one-to-one or group chats.
2. Send **rich media** (images, video, audio, files). This is where interviewers probe your storage choices (structured vs unstructured).
3. Real-time **notifications for offline users**.
4. **Delete** a message, propagated to all users and all of their devices.

Related events listed but not designed: typing indicator, read receipts, presence.

## Non-functional requirements (with numbers)

| | |
|---|---|
| Scale | 1B users (clarify daily vs monthly active), ~100k concurrent chats, ~12k QPS. Note: 12k QPS is low for 1B users (even 1B DAU × 10 messages/day averages ~115k/s), so treat it as the source's illustrative figure and re-derive if asked |
| Latency | < 200 ms per message (beyond 200 ms users notice; above 500 ms fall back to batching) |
| CAP | Partitions are unavoidable, so choose CP or AP. Chat = **availability over consistency**; financial/health data would choose consistency |
| Durability | Persist messages for audit/complaints and disaster recovery (RPO/RTO) |
| Multi-device | One user, several devices (some online, some offline); sends, receives, deletes and presence must sync across them |

## Entities

`user`, `chat` (group or 1:1), `message` (text or media reference), `media` (unstructured payload), `device_session` (active WebSocket or push endpoint per device).

## API: WebSockets, not REST

Request/response REST would force clients to poll. A **WebSocket** gives a persistent bidirectional connection (it starts as HTTP); server-sent events are one-way, so unsuitable. Events with payloads:

| Event | Direction |
|---|---|
| `send_message` | client → server |
| `new_message` | server → clients (the fan-out) |
| `delete_message` / `message_deleted` | client → server / server → clients |
| `typing_started` / `typing_stopped` / `user_typing` | both |
| `read_receipt`, `presence_update` | both |

Payload carries a server-assigned **globally unique message id**, chat id, content and metadata. Also touched on: microservices over SOA, SOLID/single responsibility, gRPC between services, REST/GraphQL externally.

## High-level design, flow by flow

1. **Send/receive:** client → API gateway (also the load balancer, plus auth, rate limiting, TLS) → **chat server** (validate, classify text vs media, generate message id with UUID, insert, optional per-chat sequence)
   - *Note:* a random UUID (v4) has no order, but deep dive 5 below compares ids ("ignore anything older"). Use a time-ordered id instead (UUIDv7 per RFC 9562, ULID, Snowflake) or the per-chat sequence/Kafka offset. → look up active users in the **WebSocket server** registry → push. Tables: `user`, `chat`, `chat_members`, `message` (`message_id`, `chat_id`, `sender_id`, `content`, `parent_message_id` for threads).
2. **Rich media:** client asks the **media server** for a **pre-signed URL** and uploads straight to **S3**; the message then carries `media_id` and `media_url` (a pointer). Polyglot persistence: relational/key-value for text, S3 for blobs.
3. **Offline users:** chat server sees who is not connected, inserts rows into an **`inbox`** table (`user_id`, `message_id`, `created_at`, `delivered_at`) and sends a **push notification** (APNS etc.) that says only "you have a new message". On reconnect the WebSocket server drains the inbox and stamps `delivered_at`; cleanup jobs purge delivered rows.
4. **Delete:** delete the row by message id, send `message_deleted` to online users, push a notification to offline ones; an `is_deleted` flag in the inbox makes sure a deleted message is never delivered later.

## Deep dives

1. **Message ordering.** Client timestamps are unreliable (clock skew). A server-side sequence counter per chat works but needs shared infrastructure and bottlenecks at scale. **Recommended: Kafka partitioned by chat id**, which preserves order within a chat, scales by adding partitions, buffers on failure, and redelivers to recovering consumers.
   - *Note:* Kafka orders only **within one partition**. Adding partitions later changes which partition a chat id hashes to, so plan the partition count up front (or migrate to a new topic). The chat server publishes to Kafka; **fan-out jobs triggered by CDC** (or serverless functions) on the message table take over so the chat server is not the bottleneck.
2. **WebSocket scale and session lookup.** The WebSocket tier must not be a single point of failure. Use **Redis pub/sub** with a channel per chat id; each WebSocket server subscribes only to channels of chats its connected users belong to, so events are not broadcast to every server.
   - *Note:* Redis pub/sub is **at-most-once**: a subscriber that is disconnected or slow never gets the message and Redis does not resend. That is acceptable here only because the message is already saved and the client can fetch missed messages (by last message id or the inbox) on reconnect. Redis Streams or Kafka give replay if you need it.
3. **WebSocket churn.** Users hop between nodes. Subscribing every server to every channel wastes resources; instead **lease subscription ownership with a Redis TTL** (about 10 s), so stale connections expire and no duplicate or ghost deliveries happen.
4. **Backend storage pressure.** Partition horizontally by **chat id** (messages) and **recipient user id** (inbox). **Write locally, read globally** with replicas across regions (the eventual-consistency requirement makes small lag fine). Prefer **NoSQL key-value** (write-optimised) unless you need relational joins. **Cache** rarely-changing lookups (chat members, device sessions, recent message slices), populated via CDC; caching ~10-20% of hot data can absorb ~80-99% of reads (his rule of thumb).
5. **Multi-device duplicates.** The client keeps the last received message id and ignores anything older, so replays after reconnects are harmless.

## Takeaways stated at the end

WebSockets are the heart of a chat design; Kafka for ordering; CDC-driven fan-out and Redis pub/sub to scale; TTL leases for session churn. Interviews typically go deep on two or three areas depending on the role and seniority.

## Extra depth (my additions, not from the source)

**Example payloads (JSON over the WebSocket).**

```
→ {"type":"send_message","client_msg_id":"c-91","chat_id":"ch_7","content":"hi","media_id":null}
← {"type":"new_message","message_id":"01JF...","chat_id":"ch_7","sender_id":"u_3","seq":1842,"content":"hi","ts":1766200000}
→ {"type":"delete_message","message_id":"01JF...","chat_id":"ch_7"}
← {"type":"message_deleted","message_id":"01JF...","chat_id":"ch_7"}
```

`client_msg_id` is chosen by the client so a retry after a dropped connection is recognised as the same message (idempotency) instead of being stored twice.

**Worked numbers (my assumptions, state them out loud in an interview).**

| Item | Math | Result |
|---|---|---|
| Average message rate | 1B DAU x 10 messages/day / 86,400 s | ~115k messages/s (so the source's 12k QPS is for a smaller system) |
| Peak | 3x average | ~350k messages/s |
| Text storage | 10B messages/day x ~200 B | ~2 TB/day, ~730 TB/year before replication (x3 = ~2.2 PB) |
| Open sockets | 20% of 1B online at peak = 200M; ~100k sockets per tuned server | ~2,000 WebSocket servers |
| Fan-out | a message to a 100-member channel = 100 deliveries | group size, not message rate, drives delivery load |

**Data model sketch.** `message` key = (chat_id, message_id), so one chat is read in order from a single partition. `inbox` key = (user_id, message_id), so a reconnecting user reads only their own rows. Both keys are the shard keys named in deep dive 4.

**Failure modes.**

| What breaks | Effect | Mitigation |
|---|---|---|
| WebSocket server dies | its users disconnect | clients reconnect to another server and ask for messages after their last id; the TTL lease on the session entry expires in ~10 s |
| Redis pub/sub drops an event | online user misses a live push | reconnect sync, or a periodic "anything after id X?" poll |
| Kafka partition leader dies | brief write pause for chats on it | replicas; producer retries with `client_msg_id` dedupe |
| Push service (APNS/FCM) down | offline users not alerted | inbox rows are still there; they see messages when they open the app |
| Hot channel (100k members) | fan-out job lags | fan-out in batches by member shard; consider read-time fan-in for huge channels |

**Level expectations (my reading).** Mid: WebSocket send/receive, offline inbox, S3 for media. Senior: per-chat ordering, session lookup, why pub/sub is not durable. Staff+: fan-out cost for huge channels, multi-device sync, idempotent retries, regional read replicas.
