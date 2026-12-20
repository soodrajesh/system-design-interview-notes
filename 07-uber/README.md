# Design Uber

**Source:** [Uber system design: mock interview walk-through with Dima Korolev (ex-Google)](https://www.youtube.com/watch?v=wL-Gx5XE9XE) · IGotAnOffer: Engineering · 48 min
**Interviewee:** Dima Korolev (hired by Google after topping TopCoder's algorithm track; hosts the System Design Meetup channel). He steps out of character for tips. Interviewer: Tom.

![architecture](architecture.png)

## Requirements discussed

Uber is a **two-sided marketplace** (riders and drivers). The interesting problem is *connecting* them.

**Rider:** book a ride from GPS location or a chosen point, now or later; change or cancel; pickup/drop-off points (airports are a whole problem of their own); ratings.
**Driver:** mark themselves available with a car type and capacity (X, Black, Large, pets, kids); receive requests; accept; "going home" mode that biases requests toward their direction without telling them a rider's destination (so riders to unpopular areas are not refused).
**Platform:** price-setting engine with **surge pricing**. Uber sets the price itself; riders do not bid.

**What it optimises:** keep drivers busy. Supply is the scarce side, so driver engagement and the matching algorithm matter most, alongside ratings.

## Matching logic (the "life of a ride")

1. Rider requests a ride.
2. **Do not broadcast** to all nearby drivers; it would create a race and distract drivers.
3. **Instant-book / auto-accept drivers** (like Airbnb instant book) go first and get ~**4 s** to refuse.
4. Otherwise pick the best nearby driver (idle or about to finish) and offer exclusively for ~**7 s**. If no answer, move on to the next.
5. **Pickup mode:** real-time GPS for both phones; either side can cancel. Navigation is a third-party map (or Uber's own); curbside tweaks are a product refinement.
6. **Confirmation** by GPS, manual driver confirmation, or a 4-digit code / QR the rider shows (important where trust is low).
7. In ride → end → payment, rating, tip.

## Architecture

- **Where to deploy** (cloud provider vs own hardware) is stated up front; the design should be agnostic.
- **Load-balancer cluster** (several nodes so one failure does not matter) brings the user's request into the company's own network as early as possible, which is faster and more reliable than the public internet. The public endpoint is something like `api.uber.com` over HTTPS.
- **Per-city sharding:** the request carries GPS coordinates, so the balancer can route it to the right city's servers. This also supports data-residency rules (e.g. German data stays in Germany).
  - Note: the weak spots are rides that cross a boundary (airport outside the city line, intercity trips). Real systems usually index space with a hierarchical grid, e.g. Uber's open-source H3 hexagon grid (each finer level has cells 1/7 the area), and pricing/dispatch cells are finer than a whole city. The 4 s and 7 s timers above are the interviewee's illustrative values.
- **Inside a city, three paths with very different needs:**

| Path | What it does | Consistency and scale |
|---|---|---|
| **Read path** | "How many cars are near me?" | Eventually consistent: 5-30 s stale is fine. Scale with many interchangeable nodes subscribed to a feed (≈ CDN-like): ~5-10 nodes for a mid-size city, ~15 for New York |
| **Write path** | ride state machine: requested → accepted → started → ended/cancelled | **Strongly consistent single source of truth.** Invariant: a driver cannot accept two riders. Well under 1,000 mutating requests/s per city, so it fits one logical authority |
| **Ride-data path** | live location beacons (~every 5 s per driver and rider), the "share my ride" link | 10,000s of QPS but rides never conflict, so **shard by ride id**; losing a node costs ~30 s of position updates, acceptable |

- **Durability of the write path:** run an **odd number (3 or 5) of replicas with leader election** (Raft/Paxos-style consensus). If the leader dies, a new one is elected within moments. A startup could begin with a single machine plus a backup.
  - Note: odd because a write needs a **majority** to agree: 3 nodes tolerate 1 failure (majority 2), 5 tolerate 2 (majority 3). 4 nodes still tolerate only 1, so the extra node adds cost but no safety.

## Coach feedback noted in the video

- Clarify scope first (rides only? Uber Eats? existing Uber or an improved one?) and state assumptions. Dima did not, and went deep on requirements; that suits Uber (very product-first) but at e.g. Google you would move faster to the design.
- At senior level discuss protocols: he mentioned HTTPS but not **WebSockets** (persistent connections for continuous location updates; one API call per update would be wasteful).
- More senior = more product-first; research what the target company values.

## Metrics (answer to "how do you know it works?")

- System: traffic into each city and between internal components; any unexpected drop is an alarm.
- Product: live rides in progress (a daily sine wave; deviations alert), ride length, driver and rider ratings, **average pickup time and rider-to-driver distance**. New matching algorithms are A/B tested on subsets of drivers.

## Takeaways

- The "obvious" high-level diagram is not what Uber actually runs; the value is in reasoning about consistency, data flows and scale per path.
- He deliberately left **database choice** out ("the high-level picture trumps SQL vs NoSQL") and advised candidates *not* to skip it.
- Product-first bonus points: suggest better pickup spots, curbside pickup, and similar.

---

## Extra depth (my additions, not from the video)

### API with concrete examples

Location over the persistent connection (a WebSocket message, not one HTTP call per beacon):
```
→ {"type":"loc","lat":52.5200,"lng":13.4050,"heading":90,"ts":1766200000}       every ~5 s
POST /v1/rides   Idempotency-Key: r-77ab
{"pickup":{"lat":52.52,"lng":13.405},"dropoff":{"lat":52.50,"lng":13.45},"car_type":"X","seats":2}
→ 202 {"ride_id":"r_301","state":"REQUESTED"}
← (push to driver) {"type":"offer","ride_id":"r_301","expires_in_s":7,"pickup_eta_s":240}
POST /v1/rides/r_301/accept {"driver_id":"d_9"}  → 200 {"state":"ACCEPTED"}  |  409 {"error":"already_taken"}
```

### Data model and state machine

| Table | Key | Fields |
|---|---|---|
| `ride` (write path) | `ride_id` | rider_id, driver_id, state, car_type, price, version |
| `driver_state` | `driver_id` | `AVAILABLE`, `OFFERED(ride_id, expires)`, `ON_TRIP`, `OFFLINE` |
| Location index (read path) | grid cell id → set of driver ids | rebuilt from beacons, in memory, seconds old |
| Ride track (ride-data path) | `(ride_id, ts)` | lat, lng |

States: `REQUESTED → OFFERED → ACCEPTED → PICKUP → IN_RIDE → ENDED`, with `CANCELLED` allowed before `IN_RIDE`. The no-double-booking rule is a compare-and-set: `UPDATE driver_state SET state='OFFERED' WHERE driver_id=d AND state='AVAILABLE'`. Only one concurrent request can win; the loser gets 409 and tries the next driver. Because both writes go through one leader, this is a local check, not a distributed lock.

### Worked example: timers and numbers

- Exclusive 7 s offers: if a driver accepts with probability 0.5, expected offers per match = 1 ÷ 0.5 = 2, so on average one failed offer, ~7 s of waiting before the second driver is asked; if the third driver is the one who accepts, two offers failed (14 s) and the rider waits up to 21 s. That is the price of not broadcasting; sending the offer to 3 drivers at once cuts it but creates races and wasted driver attention (the video's reason against it).
- Beacons: 25,000 rides in progress × 2 phones ÷ 5 s = **10,000 updates/s**, consistent with the "10,000s of QPS". At ~50 B each that is 0.5 MB/s, tiny; the cost is connections and fan-out, not bandwidth.
- Finding candidates: look up the rider's grid cell plus its neighbours (e.g. H3 `k-ring` of 1-2 rings) in the in-memory index, then sort the dozens of drivers found by ETA. No scan of all drivers.

### Deep dives

1. **Greedy vs batched matching.** The video's flow is greedy (best driver now). Alternative: collect requests for ~2 s and solve a global assignment (minimise total pickup time). It can beat greedy in busy areas at the cost of up to 2 s latency; treat it as an option, not a claim about Uber.
2. **Surge pricing.** Compute demand (open requests) ÷ supply (available drivers) per grid cell every ~1 minute, map to a multiplier, smooth it to avoid flicker, cap it. Read-path data, so eventual consistency is fine.
3. **Phone loses connection.** A missing heartbeat for ~15-30 s marks the driver `OFFLINE`; an outstanding offer simply expires. On reconnect the app re-fetches current ride state by `ride_id` so the UI recovers.
4. **Leader failover.** During an election (typically seconds) writes pause. Clients retry with the same `Idempotency-Key`, so a request that actually committed is not duplicated.

### Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Consensus leader dies | writes pause a few seconds | election; idempotent retries |
| Two riders get the same driver | invariant broken | compare-and-set on `driver_state` (above) |
| Read-path node lags | rider sees a car that just left | acceptable by design; offer step re-checks availability |
| Whole city cluster down | no rides in that city | stand-by cluster in the same legal region; failover drill |
| GPS drift or spoofing | wrong pickup, fraud | smooth with map matching; flag impossible speeds; PIN/QR check at pickup |
| Beacon flood after outage (everyone reconnects) | overload | jittered reconnect, rate limit at the gateway |

