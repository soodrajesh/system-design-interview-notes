# Design Ticketmaster

**Source:** [Hello Interview written breakdown: Ticketmaster](https://www.hellointerview.com/learn/system-design/problem-breakdowns/ticketmaster) (Hello Interview, by an ex-Meta staff engineer; there is also a long-running video of the same problem). Summary is from the current article.

![architecture](architecture.png)

## Scope

- **In:** view events, search events, book tickets.
- **Out:** a user's booking history, admin event creation, dynamic pricing.
- **Non-functional:** prioritise **availability for browsing/search** but **consistency for booking** (no double booking); handle 10 million users on one event; search < 500 ms; read-heavy (~100:1).

## Entities

Event, User, Performer, Venue (with a seat map), Ticket (one per seat per event: section/row/seat, price, status), Booking (groups tickets in one order with status and total).

## API

- `GET /events/:eventId` → event + venue + performer + tickets (the tickets render the seat map).
- `GET /events/search?keyword&start&end&pageSize&page`.
- `POST /bookings/:eventId {ticketIds[], paymentDetails}` → `bookingId`. Evolves into reserve + confirm.

## High-level design (built requirement by requirement)

1. **View:** client → API gateway → Event Service → Events DB.
2. **Search:** a Search Service querying the DB (improved later).
3. **Book:** a Booking Service with Bookings and Tickets tables in **Postgres** (ACID; use proper isolation plus row locking or optimistic concurrency control) and Stripe for payment. The initial flaw: a user can fill in payment details and *then* learn the seat is gone. A shared database across services is acceptable here because the data is tightly coupled and needs ACID; don't recite "database per service" as dogma.

## Deep dives

### 1. Reserving a seat while the user pays

| Approach | Verdict |
|---|---|
| Long-running DB lock (`SELECT FOR UPDATE` held for minutes) | **Bad**: strains the DB, deadlocks, locks leak if the app crashes |
| Status + expiry timestamp + cron sweeper | Good, but seats stay unavailable until the sweeper runs, and if the sweeper fails nothing frees up |
| **Implicit status**: ticket is available if `AVAILABLE` or (`RESERVED` and expired); claim it in a short transaction | Great: no dependence on a sweeper; slightly slower reads (use a compound index/materialised view) |
| **Redis distributed lock with TTL** (`SET ticketId userId NX EX 600`) | **Great, chosen**: atomic, auto-expiring, fast. Ticket table then needs only available/booked |

Details worth saying out loud for the Redis approach:
- **Seat-map display:** a plain Redis set of locked ids leaves "ghost" entries when locks expire, so use a **sorted set scored by expiry time**, count only future-dated entries, and trim stale ones lazily. Alternative: write "reserved" through to the DB and sweep periodically.
- *Note:* release a lock only if you still own it (compare the stored `userId` and delete in one Lua script), otherwise a slow client can delete the lock a second user now holds. A single Redis is not a perfect lock (an async failover can drop it), which is exactly why the DB check below is the real safety net; Redlock-style multi-node locks do not remove that need.
- **If the lock service dies:** you still never double book because the DB uses OCC/row locking; users may just get a late error. Better than every ticket looking unavailable.
- **TTL expires mid-payment:** the DB transaction fails for one of the two users; refund the loser via Stripe. Set TTL generously and extend it when payment starts.
- **Flow:** seat click → `POST /bookings` → lock for 10 minutes + in-progress booking → payment page → Stripe.js tokenises the card (PCI) → PaymentIntent → **webhook** → transaction marks ticket sold and booking confirmed. Webhooks retry, so make the handler **idempotent** (bookingId as idempotency key, check current status).

### 2. Scaling the view API for tens of millions of requests

Cache event, venue and performer data in Redis/Memcached (read-through, TTLs by volatility, invalidation on change), keep services stateless and scale horizontally, and use round-robin/least-connections load balancing.

### 3. Good experience for a mega-event

- **Server-sent events** push live seat availability. Fine for moderately popular events, but for a "Taylor Swift" on-sale the seat map empties instantly and users are overwhelmed.
- **Great: virtual waiting queue.** Before they see the seat map, users join a queue (Redis sorted set by arrival time) with a persistent SSE/WebSocket connection pushing their position. Dequeue periodically or as tickets sell and mark users admitted in an `admitted:{event}` set with a TTL. The Booking Service rejects anyone not admitted. Insight: the staff-level answer here is a product/flow fix, not more infrastructure.

### 4. Low-latency search

`LIKE '%Taylor%'` scans the table. Options: indexes and query tuning (limited for partial matches) → **Postgres full-text** (tsvector + GIN) → **Elasticsearch** (inverted index, fuzzy matching for typos), fed from Postgres by **CDC**. Cost: sync complexity and another cluster.

*Note:* Elasticsearch search is near-real-time (new documents become searchable after a refresh, by default about 1 s), and CDC adds more lag, so a just-created event can be missing from search for seconds to minutes. Acceptable here because search favours availability over consistency.

### 5. Repeated search queries

Cache result sets in Redis keyed by every search parameter with a TTL; use Elasticsearch's own shard-level query and request caches; use CDN caching if results are not personalised. Hard part: invalidating cached results when a new event appears.

## Expected at each level (from the article)

- **Mid:** API and data model, functional view/book, and the status + timeout + cron approach.
- **Senior:** speed through the basics; Elasticsearch for search, a distributed lock for reservations, scaling and replication detail.
- **Staff+:** deep dives into 2-3 areas with real-world experience; ideally teaches the interviewer something.

## Extra depth (my additions, not from the source)

**Reserve then confirm (the evolved API).**

```
POST /events/ev_9/reservations {"ticket_ids":["t_1","t_2"]}  -> 201 {"booking_id":"b_5","expires_at":"2026-12-20T10:10:00Z"}   409 if any seat is held
POST /bookings/b_5/pay        {"payment_method":"pm_..."}   -> 202 (final status arrives by Stripe webhook)
GET  /bookings/b_5            -> {"status":"CONFIRMED"}
```

**Data model.** `tickets(ticket_id, event_id, section, row, seat, price, status AVAILABLE|BOOKED, booking_id)` with UNIQUE(event_id, section, row, seat); `bookings(booking_id, user_id, status IN_PROGRESS|CONFIRMED|FAILED, total, payment_intent_id UNIQUE)`. Confirm step, in one transaction: `UPDATE tickets SET status='BOOKED', booking_id=:b WHERE ticket_id IN (...) AND status='AVAILABLE'`; if rows updated is less than the number of seats, roll back. This is **optimistic concurrency control (OCC)**: do not lock up front, check at write time that nobody beat you.

**Worked example: why the queue (my assumptions).** An arena has 60,000 seats and people buy 4 on average, so at most 15,000 bookings exist. 10M users arrive in one minute. If everyone could reach the seat map that is 10M / 60 = ~170k requests/s on the hottest keys. Admit 5,000 shoppers at a time instead: with ~5 minutes average time in checkout (many abandon, the 10-minute hold is a ceiling) that is ~1,000 completions/min, so the event sells out in ~15 minutes while the database sees thousands, not millions, of concurrent users. The cost is that most of the 10M wait or never get in, which is why the product needs honest position/wait messaging.

| Number | Math | Result |
|---|---|---|
| Lock memory | 60k seats x ~100 B | ~6 MB, trivial; the pressure is request rate, not size |
| Read load | 100:1 reads to writes | 15k bookings means roughly 1.5M reads for the booking flow alone, before browsing |

**Failure modes.**

| What breaks | Effect | Mitigation |
|---|---|---|
| Redis lock store down | no new reservations through the lock | DB OCC still prevents double booking; fall back to short DB reservations, degrade gracefully |
| Lock expires during payment | two users can pay for one seat | extend TTL when payment starts; OCC makes one fail; refund the loser |
| Duplicate webhook | seat "confirmed" twice | idempotent handler keyed on `booking_id` / `payment_intent_id` |
| Webhook never arrives | seat stuck IN_PROGRESS | reconcile by polling Stripe for pending bookings; free the seat after a deadline |
| Elasticsearch lags | new event missing from search | acceptable; show it on the event page, fix sync |
| Queue Redis lost | users lose their place | persist the queue (AOF/replica) and re-admit in arrival order |

**Level expectations.** The source's list above is the bar; extra things that read as senior: say why OCC is still needed beside the lock, handle webhook idempotency, and explain the waiting room as a product decision.
