# Design a notification system (push / SMS / email)

**Source:** none. Written from general design knowledge, not summarised from a video or article, so treat it as one reasonable answer, not a reference. Listed in [ROADMAP.md](../ROADMAP.md) as priority 1.

![architecture](architecture.png)

## Scope

- **In:** other internal services ask the platform to notify a user over push, SMS or email. The platform applies user preferences, schedules, delivers through third-party providers, retries, and records status.
- **Out:** the template editor UI, an in-app inbox, campaign analytics dashboards, building our own SMTP/SMS gateway.
- **Functional:**
  1. Send one notification to one user (transactional: OTP, "order shipped", password reset).
  2. Send one message to a large audience (marketing: 50M users).
  3. Users set per-channel and per-category preferences and can opt out.
  4. Callers can query delivery status.
- **Non-functional:**
  - Accepting a request is fast and never blocked by a slow provider.
  - Delivery is reliable: no message is lost once accepted.
  - A user never gets the same message twice (best effort, see deep dive 1).
  - An OTP arrives in seconds even while a marketing blast is running.
  - A provider outage degrades one channel, not the whole system.

## Entities

User (id, timezone, locale), Device (user, platform, push token, last seen), Preference (user, channel, category, enabled, quiet hours), Template (id, channel, locale, body with placeholders), Notification (one message to one user on one channel), Campaign (one template + an audience), Delivery attempt (per provider call).

## Estimates

| Item | Math | Result |
|---|---|---|
| Steady load | 10M notifications/hour ÷ 3,600 | ~2.8k/s |
| Campaign spike | 50M users in a 30-minute window ÷ 1,800 s | ~28k/s, about 10× steady |
| Status storage | 10M × 24 h = 240M/day × ~200 B = 48 GB/day; 30 days | ~1.4 TB |
| Queue backlog if a campaign were enqueued all at once | 50M × ~1 KB payload | ~50 GB sitting in queues; the planner in deep dive 3 pages instead, so the real backlog is a few pages (10k × 1 KB = 10 MB each) |

What the numbers say: ~28k/s is easy for a partitioned log or managed queue, but the **real limit is the providers' rate limits**, not our hardware. A campaign therefore finishes at the speed the providers let us send, and the design must let a backlog build safely instead of dropping or hammering. Status data is write-heavy and key-addressed, so a sharded key-value store (Cassandra/DynamoDB-style) fits better than one SQL instance.

## API

Send one (called by internal services):

```
POST /v1/notifications
Idempotency-Key: order-8841-shipped
{
  "user_id": "u_123",
  "template_id": "order_shipped",
  "params": {"order_id": "8841", "eta": "Dec 22"},
  "category": "transactional",          // transactional | marketing | security
  "priority": "high",                   // high | normal | low
  "channels": ["push", "email"],        // preference order; first allowed wins, or send all
  "send_at": null                       // optional ISO time to schedule
}
→ 202 Accepted  {"notification_id": "n_9f2c", "status": "queued"}
```

Send a campaign: `POST /v1/campaigns {template_id, audience_id, category:"marketing", send_window:{start,end}, rate_limit_per_s}` → `202 {campaign_id}`.

Status: `GET /v1/notifications/n_9f2c` → `{"status":"delivered","channel":"push","attempts":[{"provider":"fcm","result":"ok","at":"..."}]}`.

Preferences: `PUT /v1/users/u_123/preferences {"marketing":{"email":false,"push":true},"quiet_hours":{"start":"22:00","end":"07:00","tz":"Europe/Berlin"}}`.

Why `202`, not `200`: the work is only queued. The caller must not assume delivery.

## Data model

| Store | Shape | Why |
|---|---|---|
| Preferences | key `user_id` → JSON (per channel/category flags, quiet hours); cached in Redis | read on every send, rarely written |
| Devices | `(user_id, device_id) → token, platform, last_seen` | a user has several devices; tokens go stale |
| Templates | `(template_id, channel, locale) → body, version` | versioned so a rollback is possible |
| Notification status | key `notification_id`; also index by `(user_id, created_at)` | status lookups and "what did we send this user?" |
| Dedupe | Redis `SET dedupe:{key} NX EX 86400` | atomic "have I seen this key", expires itself |
| Campaign progress | `campaign_id → cursor into audience, counters` | resume after a crash |

## Walkthrough of three requests

**1. "Your order shipped" (transactional, push + email).** The order service posts with `Idempotency-Key: order-8841-shipped`. The API validates, then in one database transaction inserts the notification (status `queued`) with a unique `(caller, idempotency_key)` and an outbox row; a relay publishes to `push.normal` and the API returns 202 in a few milliseconds. (Doing `SET NX` first and publishing afterwards is a trap: if the API crashes between the two, the caller's retry is dropped as a duplicate and nothing is ever sent. Redis `SET NX` is a fast pre-check only.) A push worker loads the template, fetches the device token, calls FCM/APNs, and records `sent`. If the provider later reports an invalid token, the worker deletes that device.

**2. OTP (security, high priority).** Same path but the message goes to `sms.high`, which has its own workers and capacity, ignores marketing opt-outs and quiet hours, and has a short expiry: an OTP that waits five minutes in a queue is worthless, so a message older than its TTL is dropped, not sent.

**3. Black Friday campaign to 50M users.** The campaign service does **not** enqueue 50M messages in one go. A planner pages through the audience (say 10k users per page), checks preferences, writes a cursor, and enqueues each page into `email.low` at the allowed rate. The workers drain at provider speed. If the planner crashes, it restarts from the cursor. Transactional queues are untouched.

## Components and why

| Component | Choice | Why / alternative |
|---|---|---|
| Intake | stateless API behind a gateway | scale horizontally; only validates and enqueues |
| Queues | partitioned log or managed queue, one per channel × priority | isolates failures and priorities. Alternative: one queue with priority field, rejected because workers cannot starve low priority fairly and a slow SMS vendor would block everything |
| Workers | stateless, autoscaled on queue lag | add capacity when backlog grows |
| Providers | FCM and APNs (push), an SMS aggregator, an email service | build a thin adapter interface so a second vendor can be added per channel |
| Retry | separate delay queues (or a timestamped retry topic) | keeps retries from blocking fresh traffic |
| Status store | key-value, TTL 30-90 days | write-heavy, key lookups |

## Deep dives

### 1. Not sending the same message twice

Queues deliver **at least once**, so a worker can crash after calling the provider but before acknowledging, and the message is redelivered. Defences, in layers:
- **Intake dedupe:** the caller's idempotency key stops double submissions (e.g. the order service retried a timeout). Enforce it with a unique constraint written atomically with the enqueue (outbox), so a crash cannot leave a key recorded but nothing queued.
- **Worker dedupe:** before sending, `SET sent:{notification_id} NX`; skip if present. Set it *before* the provider call for "at most once", *after* for "at least once". Pick by cost: a duplicate marketing email is mild, a duplicate OTP is harmless, a duplicate "payment received" push is confusing but tolerable; a **lost** OTP is worse than a duplicate. So the default is at-least-once with dedupe, and you say out loud that **exactly-once to a third party is impossible** because the provider call and our acknowledgement cannot be made atomic.
- Some providers accept their own idempotency or collapse keys (push collapse keys replace an older undelivered message with the same key).

### 2. Priority and isolation

Put transactional, security and marketing in **separate queues with separate worker pools and separate provider quotas**. A single shared pool fails the "OTP during a blast" requirement even with priorities, because a worker stuck on a slow call is a worker not serving OTPs. Weighted consumption inside a pool is a cheaper compromise: take 8 high messages for every 2 normal and 1 low, so low priority is never fully starved.

### 3. Fan-out of a large campaign

Campaign = job, not message. Page the audience, apply suppression (opt-outs, bounced addresses, quiet hours per user time zone), enqueue with a **token bucket per provider** so you never exceed their rate. Time zones matter: "send at 9am local" means the campaign rolls across 24 hours, so the planner schedules each user's `send_at` and a scheduler (sorted set by time, or delay queue) releases them.

### 4. Retries done properly

Classify the failure first:
| Failure | Action |
|---|---|
| Timeout, 5xx, rate limited (429) | retry with exponential backoff and jitter (e.g. 1 s, 2 s, 4 s … up to a cap), honour `Retry-After` |
| Invalid or unregistered token, hard bounce, invalid number | **do not retry**; mark the address bad, remove the token |
| Content rejected / spam block | do not retry; alert, it needs a human |
After N attempts or the message TTL, move to the **dead-letter queue** and optionally fall back to another channel (push failed → email). Jitter matters: without it a provider recovering from an outage is hit by a synchronized retry wave and falls over again.

### 5. Provider outage

Track error rate per provider in a sliding window. A **circuit breaker** opens when errors exceed a threshold, traffic switches to the secondary vendor, and a probe request tests recovery before closing it. Sending the same OTP through two vendors at once is a deliberate duplication you may choose for security messages only.

### 6. Preferences and compliance

Check preferences **at send time**, not just at intake, since a user may opt out while their message sits in a queue. Category matters: users can disable marketing but not security. Rules that bite in practice: bulk email needs SPF/DKIM/DMARC and one-click unsubscribe (`List-Unsubscribe` plus `List-Unsubscribe-Post`, RFC 8058). Gmail and Yahoo enforce this since February 2024 for senders above ~5,000 messages/day to them, and Outlook.com/Hotmail added authentication requirements for the same threshold from May 2025 (sources disagree on whether Microsoft strictly requires one-click, so treat it as required). US SMS over 10-digit local numbers needs brand and campaign registration (A2P 10DLC); toll-free numbers use a separate verification, and every channel must honour STOP; consent, quiet hours and data-residency differ by region. Store consent history, not just the current flag.

### 7. Device tokens

Use the FCM HTTP v1 API (the legacy FCM API was shut down in 2024; v1 authenticates with OAuth tokens, not a server key). Push tokens change (app reinstall, OS restore). Update on every app launch, prune tokens the provider reports invalid, and fan out to all active devices of a user unless the caller targets one. Cap devices per user.

### 8. Status and observability

Every state change is an event: `queued → sent → delivered | failed | bounced`. Delivered/opened events come back asynchronously through provider webhooks, which can be duplicated or arrive late, so make the handler idempotent and accept out-of-order updates (never move a status backwards from `delivered` to `sent`). Alert on **queue age** (time the oldest message has waited), per-provider error rate and dead-letter growth. Queue length alone is misleading during a campaign.

## Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Worker crashes mid-send | redelivery → possible duplicate | worker dedupe key |
| Provider down | one channel's backlog grows | circuit breaker, secondary vendor, queue holds messages |
| Preference service down | cannot check opt-outs | cached copy; for marketing fail closed (don't send), for security fail open |
| Planner crashes mid-campaign | partial send | cursor, resume without re-sending earlier pages |
| Queue full or lagging | OTP delayed | separate high-priority queue and capacity, TTL drops stale messages |
| API crashes between recording the key and enqueueing | notification silently never sent | transactional outbox: key, status and event commit together |
| SMS pumping (bots request OTPs to premium-rate numbers) | large bills, SMS budget exhausted | rate-limit per phone, IP and device; restrict destination countries; watch the verified-to-sent ratio per country; CAPTCHA before OTP |
| Provider recovers after an outage | synchronized retry wave | jitter, ramp the send rate up gradually, keep the breaker half-open |
| Poison message (bad template or params) crashes workers | repeated crash loop, blocks a partition | validate at intake, max attempts, DLQ |
| Provider webhook forged or replayed | fake "delivered" or "unsubscribe" | verify signatures, idempotent handler |
| Redis dedupe store lost | a burst of duplicates | DB unique constraint as the source of truth; accept rare duplicates over losses |
| Tokens never pruned | wasted sends, provider throttles bad-token rates | delete on invalid-token responses and after N days unseen |

## Common mistakes

- One queue for everything.
- Treating the provider's "accepted" as "delivered".
- Retrying permanent failures forever.
- Enqueuing a whole campaign in one transaction.
- Forgetting that preferences can change after enqueue.

## What is expected at each level

- **Mid:** the send path, a queue, retries, a status table, basic dedupe.
- **Senior:** channel and priority isolation, backoff with jitter and DLQ, provider failover, preference handling, campaign fan-out with rate limits.
- **Staff+:** reasons about exactly-once honestly, the transactional outbox, abuse such as SMS pumping (and whether SMS OTP should be replaced by passkeys or app-based codes, since SMS is weak against SIM-swap), compliance by region, queue-age SLOs, cost of the providers, and how to roll out a vendor change safely.
