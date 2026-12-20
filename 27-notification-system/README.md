# Design a notification system (push / SMS / email)

**Source:** none. Written from general design knowledge, not summarised from a video or article. Listed in [ROADMAP.md](../ROADMAP.md) as priority 1.

![architecture](architecture.png)

## Scope

- **In:** send push, SMS and email on behalf of other services; user preferences; retries; delivery status.
- **Out:** building the content editor, in-app inbox, analytics dashboards.
- **Non-functional:** accept fast, deliver reliably, never send the same message twice, isolate channels from each other.

## Estimates

10M notifications/hour is about 3k/s average, so plan for 30k/s during a campaign. Storing 30 days of status at ~200 bytes each is about 1.5 TB: a sharded key-value store, not a single SQL box.

## API

`POST /v1/notifications {user_id, template_id, params, channel_hint, priority, idempotency_key}` returns `202` with a notification id. `GET /v1/notifications/{id}` returns status.

## Design in one minute

1. Accept, validate, dedupe on the idempotency key, return 202.
2. Check preferences and quiet hours; transactional messages (OTP, receipts) skip marketing opt-outs.
3. Put the message on a per-channel, per-priority queue.
4. Workers render the template and call the provider within its rate limit.
5. Failures retry with exponential backoff and jitter, then go to a dead-letter queue.
6. Every state change is recorded; provider callbacks update delivered/failed.

## Deep dives

- **Duplicates:** at-least-once queues plus a dedupe key per `(user, template, window)`. Exactly-once to a third-party provider is impossible; say so.
- **Priority:** separate queues so a marketing blast cannot delay an OTP.
- **Fan-out to millions:** a campaign becomes a job that pages through the audience and enqueues in batches, throttled.
- **Provider outage:** fail over to a second provider or channel; circuit-break the failing one.
- **Decoupling:** keep the accept path independent of the slowest provider; the API only writes to the queue and the status store.
- **Channel rules that bite in practice:** push needs per-device tokens (prune invalid ones on provider feedback; FCM HTTP v1 and APNs token auth); bulk email needs SPF/DKIM/DMARC and one-click unsubscribe (Gmail, Yahoo and Microsoft enforce these for bulk senders); US SMS needs A2P 10DLC registration and honours STOP replies; consent and quiet hours differ by region.
