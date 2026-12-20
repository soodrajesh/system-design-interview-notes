# Design Robinhood (stock trading app)

**Source:** [System design interview: Design Robinhood (with ex-Google SWE)](https://www.youtube.com/watch?v=Zvr-ffhvw0Y) · IGotAnOffer: Engineering · 43 min
**Interviewee:** Jordan (runs the "Jordan has no life" system-design channel; ex-Google, now at a high-frequency trading firm). Interviewer: Tom.

![architecture](architecture.png)

## Scope and focus

Requirements: send orders, keep track of each customer's positions, and (the part he chose to focus on) **show the correct, current price of a stock or option**. Orders and holdings are deemed "trivial": exchanges have APIs, so it is mostly forwarding plus a couple of databases, sharded if needed.

Capacity given: **100M users × ~100 stocks = 10B positions**.
Note: 100 holdings per user is very high (most retail users hold a handful), so treat 10B as an upper bound. Even so it is only ~500 GB at ~50 B per row, which shards easily.

Design concerns:

1. Keep per-device load minimal. Many connections to many servers would drain battery and data.
2. Keep **exchange connectivity small**, because it costs money.
3. Do not collect or ship more data than necessary.

## Why prices are hard

Exchanges do not publish "Apple = $80". They publish an **order book**: several bids (79, 78.5, 78…) and offers (81, 81.3, 81.6…), and options trade on **16-17 exchanges** at once. Robinhood shows one price, so you must aggregate:

- **NBBO (national best bid and offer)** = highest bid across all exchanges and lowest offer.
- Displayed price = **(best bid + best offer) / 2** (a weighted average is possible but not used).
- Note: the midpoint is a design choice, not what the market "last traded at". Apps commonly show the last trade price and the bid/ask separately, and a midpoint is misleading when the spread is wide (thinly traded options). For brief moments the best bid can equal or exceed the best offer (a "locked" or "crossed" market); the aggregator must not output a negative spread. In the US, NBBO comes from the Reg NMS rules; the SEC has proposed changes to the order-protection part (a proposal as of mid-2026, not adopted).

## Three layers (scale independently)

| Layer | Size | Job |
|---|---|---|
| **Exchange layer** (publishers) | kept as small as possible (paid feeds) | Sharded **by ticker symbol**, so all data for a ticker from every exchange reaches one node. Listens to UDP feeds and computes the NBBO |
| **Routing / communication layer** | independent | **Redis** cache sharded by ticker, holding only the *latest* price per ticker (old values are worthless). Chosen over Kafka even though Kafka's log would help diagnostics. Replicated 3×; a coordination service tracks which shard holds which tickers |
| **User layer** | as large as the device count | Servers that talk to phones. **WebSocket** per device (bidirectional, auto-reconnect, no repeated headers; chosen over server-sent events and long polling). Behind a **round-robin load balancer**, optionally weighted by tickers already being served |

Placing a routing layer between publishers and user servers stops a stock held by 10M users from creating 10M subscriptions on the Apple publisher.

### NBBO algorithm inside a publisher

Keep a **doubly linked list plus hash map** of each exchange's current best bid: when an exchange sends a new best bid, remove its old node in O(1) via the map, then insert the new one in sorted position so the head is always the national best. Same for offers (lowest first). Compute the mid price. (The video states the sorted insert as O(log n) via binary search, but binary search on a linked list is O(n); a heap or balanced tree gives the stated bound. In practice there are at most ~17 exchanges, so even an O(n) scan over 17 entries is trivial; the hash map matters more for the *update rate* than for the size.)

## Fault tolerance

- **Phone ↔ user server:** WebSocket **heartbeats**; if they stop the phone reconnects through the load balancer. Round robin avoids a thundering herd on one survivor; ZooKeeper can confirm a server is truly down rather than the phone being offline.
- **Routing layer:** plain replication.
- **Publishers are stateful**, so a cold backup would have to warm up from the exchanges. Use **state machine replication**: the backup also listens to the exchange feeds directly and holds the same state. If heartbeats from the primary stop, the coordination service confirms and the routing layer switches to the backup.

## Orders and positions

A service behind a load balancer using **consistent hashing** (a user's positions are cached on the same node), forwarding orders to the exchange API and, after a successful response, writing to **MySQL sharded by user id**. A `positions` table stores user id, stock id and metadata such as purchase price. Interaction rates are low, so the database is not the bottleneck.

## Coach feedback noted in the video

- Jordan "gave a textbook performance" in communication: talks through his thinking, checks in often.
- Ask the interviewer the right questions about domains you do not know (exchanges); capacity numbers can come from the interviewer, though estimating them yourself is better.
- He did not start drawing until about 30 minutes in (normally you want to draw after ~20), but the discussion gave a solid foundation. Another interviewer might have wanted earlier visuals.
- Splitting the system into three layers that scale independently while limiting client load was a smart decision.
- Fault tolerance could have been probed more.

## Today (2026)

- Equities settle T+1 (US, since May 2024), and brokers such as Robinhood offer 24-hours-a-day, 5-days-a-week trading (Sunday evening to Friday evening ET) on selected stocks and ETFs, so the price pipeline has no long overnight quiet period.
- Real brokers usually take NBBO from the consolidated SIP feed (or a vendor) rather than computing it from every exchange's direct feed; computing it yourself is the HFT-style approach discussed here.

## Extra depth (my additions, not from the video)

### API and message examples

```
WS  wss://stream.example.com/v1/prices
 client -> {"op":"subscribe","tickers":["AAPL","TSLA"]}
 server -> {"t":"AAPL","bid":79.20,"ask":80.50,"mid":79.85,"seq":881231,"ts":1766236800123}
 server -> {"op":"ping"}      client -> {"op":"pong"}        (heartbeat every ~10 s)

POST /v1/orders  Idempotency-Key: 9d3f...
{"symbol":"AAPL","side":"buy","type":"limit","qty":10,"limit_price":80.00}   -> 202 {"order_id":"o_55","status":"pending"}
GET  /v1/positions                                                          -> 200 [{"symbol":"AAPL","qty":10,"avg_cost":79.60}]
```

The `seq` number lets a client detect a missed message and ask for the latest snapshot. Because only the latest price matters, a lost update is repaired by the next one.

### Worked NBBO example

| Exchange | Best bid (highest price a buyer offers) | Best offer (lowest price a seller asks) |
|---|---|---|
| A | 79.00 | 81.00 |
| B | 78.50 | 80.50 |

NBBO = best bid **79.00** (A), best offer **80.50** (B), mid = (79.00 + 80.50) / 2 = **79.75**, spread 1.50. Now B improves its bid to 79.20: best bid 79.20, mid **79.85**, spread 1.30. Only this one number goes down to Redis. If the new mid equals the old one, skip the publish.

### Sizing the user layer (assumptions, not from the video)

- 2M phones connected at peak (2% of 100M), each screen showing ~5 tickers, each updated at most once per second (the server **coalesces** to the latest value per ticker per interval).
- Fan-out: 2M x 5 = **10M messages/s**, at ~100 B = **~1 GB/s** outbound.
- One server handles roughly 100k connections and ~200k messages/s (rough guide for a tuned server), so messages are the limit: **~50 servers**, not the 20 that connections alone would suggest.
- This is why each user server subscribes to a *ticker* once and fans out locally to its own connections, so Redis sees ~50 subscribers per ticker, not 2M.

### Order safety (the "trivial" part is not quite)

- Writing the position **after** the exchange answers can lose data if the service crashes in between. Safer: write the order as `pending` first, send it, then update on each fill message, and reconcile against the exchange's fill reports at end of day.
- Use the `Idempotency-Key` so a retried tap does not buy twice.
- Check buying power atomically with the order insert (a row lock or a conditional update on the account balance).

### Feed reliability

Exchange UDP feeds can drop or reorder packets. Each message carries a sequence number; on a gap the publisher requests a retransmission or a snapshot from the exchange before trusting its book again. Two feed handlers (A/B lines) are normal practice and fit the primary/secondary design above.

### Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Publisher dies | one ticker range frozen | warm secondary takes over (above); UI greys out a price older than ~5 s |
| Redis shard dies | prices missing for its tickers | replicas; publishers re-send latest on reconnect |
| User server dies | its phones reconnect | round-robin spreads them; jittered back-off so they do not stampede |
| Market open (9:30 ET) burst | connection and message spike | pre-scale before the open; shed non-visible subscriptions |
| Exchange halts a stock | no updates | show "halted" status, not a stale price |

### What is expected at each level

- **Mid:** knows an exchange feeds prices, uses WebSockets or polling, a cache and a DB for positions.
- **Senior:** layered design, ticker sharding, NBBO idea, heartbeats and failover, sizing connections.
- **Staff+:** feed gaps and sequencing, coalescing, order idempotency and reconciliation, market-open load, regulatory data (SIP vs direct feeds) and cost.
