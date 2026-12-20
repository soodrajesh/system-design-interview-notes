# Design a digital wallet (Cash App / PayPal style)

**Source:** [Design Cash App: System Design Interview](https://www.youtube.com/watch?v=lvseC9DYUvE) · TechPrep · ~20 min. Read from the transcript. For a Stripe-style merchant payment flow see Hello Interview's [Payment System breakdown](https://www.hellointerview.com/learn/system-design/problem-breakdowns/payment-system) (Premium; public outline only: initiate payment, pay by card, status updates; deep dives on security, durability/auditability, transaction safety against asynchronous payment networks, 10k+ TPS, webhooks).

![architecture](architecture.png)

## Requirements

- **Functional:** instant internal transfers between users; fund/withdraw via an external bank; balance inquiry; chronological transaction (social) feed.
- **Non-functional:** **strict consistency** (no lost or invented money; CP over AP for movements); **idempotency** (network retries must not double-move funds); 100M+ users and 10k+ TPS at peak; 99.99% availability; < 200 ms for internal transfers.

## Data model (polyglot persistence)

| Store | Use |
|---|---|
| **Relational DB (Postgres)** | Ledger source of truth with row-level locking. Tables: `users`, `wallets` (cached spendable balance reconciled with the ledger), `transfers` (state machine for internal and external movement), `outbox` (for the saga / CDC) |
| **Redis** | Idempotency keys blocked at the edge, rate limits, optional profile cache |
| **Kafka** | Durable event backbone decoupling the ledger from notifications, fraud and feeds |
| **Cassandra** | Append-only transaction history and social feed (chronological, cursor paging) |

## API

- `POST /v1/transfers` with headers `Idempotency-Key`, `Authorization`; body `{to_user, amount, currency, note}` → **201 Created** or **409 Conflict**.
- `POST /v1/funding/deposit`: starts an asynchronous pull from the external bank.
- `GET /v1/accounts/me/balance`; `GET /v1/feed?limit=20&cursor=…`.

## Two core flows

### Internal peer-to-peer transfer
1. The app attaches a unique idempotency key. Gateway authenticates and routes to the **transfer service** (the orchestrator).
2. It checks **Redis** for the key (O(1)) to drop duplicate retries, then synchronously asks the **fraud service** (IP and velocity rules) in milliseconds.
3. In the sender's **ledger** shard: one ACID transaction locks the sender's row, deducts the balance, writes double-entry rows, and inserts the "credit receiver" event into the **outbox table**.
4. **Debezium** (change data capture) detects the outbox row in the write-ahead log and publishes to **Kafka**.
5. Downstream consumers: notification service (APNs/FCM push) and feed service (Cassandra timeline).

### Funding from a bank (asynchronous)
1. Client → gateway → **funding service** writes a transfer in state `created` (shown to the user as pending); the spendable balance does **not** increase yet.
2. A **bank adapter** translates to the bank's format (ISO 8583 or a Stripe call) and submits it; clearing can take days.
3. The bank calls back an HTTP **webhook**, which verifies the cryptographic signature (to stop spoofed deposits) and posts to Kafka.
4. **Reconciliation workers** transition the transfer to `settled` and write ledger rows that raise the balance.

State machine: created → processing → settled or failed.

## Deep dives

1. **Immutable double-entry ledger.** `UPDATE wallet SET balance = balance - 50` is an anti-pattern (corruption leaves no proof of the balance). Money is never created or destroyed: every transfer writes at least two immutable rows sharing a transfer id that **sum to zero** (user A debit 50, user B credit 50). A balance is the sum of its entries; the wallet balance is a cached, reconcilable view.
2. **Deadlock prevention.** If A→B and B→A run concurrently and each locks its own row first, both wait forever. **Always lock in sorted id order** (lowest id first), so one thread waits and they run sequentially.
3. **Cross-shard transfers.** A DB transaction can't span shards, so replace distributed locks with the **saga pattern** and **transactional outbox**: the sender shard deducts and writes the outbox event in one commit; Debezium sends it to Kafka; a **credit worker** credits the receiver on its shard and acks the Kafka message only after its own commit (at-least-once). If the credit is rejected (frozen account), it emits a failure event and a **refund worker** compensates on the sender's shard. Trade-off: slow blocking transactions for highly available eventual consistency with guaranteed rollback.
4. **Asynchronous settlement and reconciliation.** Happy path via signed webhook. Failure path: a dropped webhook leaves a row stuck in `processing`, so a nightly sweeper selects transfers still processing after (say) three days, asks the bank's API for the definitive state, and settles them itself.

## Extra discussion points raised

- **Hot wallets** (a viral charity receives thousands of transfers at once): pessimistic locking on one row exhausts connections, so queue credits in Kafka and let a worker sum them and apply one aggregated credit (write combining).
- **Real-time fraud and AML:** stream interactions to Flink for risk scoring; load completed transactions into a graph DB (e.g. Neo4j) to detect smurfing (many small accounts funnelling to one node) and freeze wallets.
- **Offline payments (NFC/QR):** prefetch a batch of short-lived signed payment tokens into the device's secure enclave; the merchant forwards a token for asynchronous settlement.

## Notes

- Note: the Redis idempotency check is only a fast path. Redis can lose keys (eviction, failover) or race, so the durable guarantee must be a unique constraint on `(user_id, idempotency_key)` in the ledger database, inside the same transaction as the debit.
- Note: on a repeated key the usual API behaviour (Stripe-style) is to return the original response again, not an error; 409 fits "same key, request still in flight" or "same key, different body" (Stripe's docs confirm replay and parameter-mismatch errors, but I could not confirm its exact status code for concurrent requests).
- Note: Debezium to Kafka is at-least-once, so the credit worker must itself be idempotent (e.g. a unique credit row per transfer id), otherwise a redelivery credits twice.
- Note: ISO 8583 is a card-network message format. Bank-account funding in the US normally goes through ACH (NACHA files) or instant rails such as RTP and FedNow, usually via an aggregator or a Stripe-style API; the adapter pattern is the same.

## Related entries

[19 Ticketmaster](../19-ticketmaster/) (idempotent webhooks, refunds when a lock expires), [06 Google Ads](../06-google-ads/) (offset-based idempotency), [23 Job scheduler](../23-job-scheduler/) (at-least-once plus idempotency keys).

## Today (2026)

- FedNow (live since 2023) and RTP give 24/7 instant bank settlement in the US, so for supported banks funding no longer has to take days; keep the async state machine for ACH and failures.
- These rails use ISO 20022 messages, which is also what Fedwire moved to in 2025.
- Purpose-built ledger databases (e.g. TigerBeetle) are an alternative to hand-rolled double-entry tables in Postgres.

## Extra depth (my additions, not from the video)

**Plain words.** *Ledger* = the permanent list of every money movement. *Double-entry* = each movement is written as equal debits and credits so totals always balance. *Saga* = a multi-step business action where each step has an undo step instead of one big transaction. *Outbox* = an events table written in the same DB transaction as the business change, so the event cannot be lost. *CDC* (change data capture) = reading the database's write-ahead log to publish row changes. *Webhook* = the bank calls our URL when something happens.

### Ledger rows for the three cases (amounts in cents)
| Case | Entries (account: debit / credit) | Check |
|---|---|---|
| A pays B $50 | A wallet: debit 5000; B wallet: credit 5000 | sums to 0 |
| Deposit $100 from bank | Bank clearing account: debit 10000; A wallet: credit 10000 (only after settlement) | sums to 0 |
| Refund of the failed credit | A wallet: credit 5000 (compensation, linked to the original `transfer_id`) | original rows stay; nothing is edited |

Wallet balances are liabilities of the company (money owed to users); the clearing account is the matching asset. Fees go to a separate fee account so every row still balances. Never delete or update ledger rows; fix mistakes with new reversing rows.

### API and idempotency example
```
POST /v1/transfers   Idempotency-Key: 6f1c...   {"to_user":"u_2","amount":5000,"currency":"USD"}
-> 201 {"transfer_id":"t_9","status":"completed"}        first call
-> 201 same body (replayed)                              retry with same key and same body
-> 409/422 key reused with a different body              client bug
```
Store `(user_id, key) -> request hash, response` for 24 h or more. Use integer cents, never floats.

### Hot wallet numbers
A viral wallet receiving 5,000 credits/s while each locked update takes ~2 ms can serialise only ~500 updates/s. Batching credits for 100 ms and applying one summed update gives ~10 updates/s, a 500x relief. The cost: the receiver's balance lags by up to ~100 ms, acceptable; the individual ledger rows are still written.

### Failure modes
| What breaks | Effect | Mitigation |
|---|---|---|
| Crash after debit commit, before Kafka publish | money out, never credited | outbox: event is in the same commit, Debezium publishes it later |
| Credit worker crashes after credit, before Kafka ack | redelivery, double credit | unique credit per transfer id |
| Redis down | duplicate retries get through the fast path | DB unique constraint still stops them |
| Bank webhook lost or replayed | stuck or duplicated settlement | signature check, dedupe on bank reference, nightly sweeper |
| Ledger shard down | its users cannot transact | replica promotion; other shards unaffected; sender sees a clear error, never a half-done transfer |
| Ledger and bank statements disagree | silent loss or phantom money | daily reconciliation of ledger totals against bank files; alert on any difference |
| Fraud service slow | transfers slow | tight timeout; policy decides fail-open for small amounts, fail-closed for large |

### What is expected at each level
- **Mid:** wallet table, transfer API, ACID transaction, idempotency key.
- **Senior:** double-entry ledger, lock ordering, saga with outbox for cross-shard, async funding with webhooks and reconciliation.
- **Staff+:** correctness proofs (balance = sum of entries), reconciliation as a first-class system, hot accounts, regulatory limits (KYC, dispute handling), ledger-DB build-vs-buy.
