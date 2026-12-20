# Design a phone company billing system

**Source:** [Amazon system design mock interview (with Senior SWE)](https://www.youtube.com/watch?v=i_RCwKflp3I) · IGotAnOffer: Engineering · 50 min
**Interviewee:** Tim, ~30 years of software engineering, two years at AWS on its routing platform, now embedded router development. The question was "How would you design a phone company billing system?"

![architecture](architecture.png)

## Scope

- **In:** work out which calls a customer made in a billing period and **generate the basis for a bill**; show where bill generation plugs in.
- **Out:** value-added services (caller ID, voicemail), data usage, the payment transaction itself, the call control framework and customer management.
- A national carrier with **50M subscribers**, a "budget plan" so assume **10 billable calls/day per customer** (deliberately high). Plans differ per customer.
- Bills must be available **within 24 hours** of a customer's cycle ending. Cycles are **staggered** by start date (a plan started on the 13th ends on the 12th), which spreads the load but unevenly.

## Numbers

| | |
|---|---|
| Calls/day | 50M × 10 = **500M** |
| Calls/month | ≈ **15B** (the transcript's spoken figures were inconsistent; 500M × 30 gives 15B) |
| Bills/month | **50M** |
| Calls per bill | ~**300** records to find among billions |

Non-functional: scalability, availability, performance, security. Not real-time (24 h window), which is "pretty forgiving".

## Architecture

1. **Inputs taken as given:** a **call records database** (from number, to number, start time, duration, …) written by the call control framework, and a **customer database** (name, address, plan, lines/numbers). The billing service mostly only reads them. Arrows show information flow rather than who initiates.
2. **Billing service** runs periodically (conceptually a cron job): find customers whose cycle has ended, read their calls from the call DB, combine with plan/business rules, and write a **bill** to a billing database.
3. **Billing database** holds both the upcoming bill and indefinite history: calls made, per-call charges, base plan cost, services.
4. Two consumers: a **customer billing portal** (view/pay) and a **bill generation service** (email, PDF, printed mail).

## Decisions

- **Billing DB = NoSQL document store.** Each bill is a self-contained blob per customer per month, easy to scale and to render straight into a PDF.
- **Sharding the call records** (the biggest data set): by **phone number**. Area code gives geographic locality; subdivide big area codes by exchange (next three digits) and merge sparse ones into one shard. Where numbers have no geography (e.g. UK mobiles) **hash the whole number**. Questions from the interviewer: uneven shard sizes and area codes not existing in Europe.
  Note: shard on the **calling (originating) number**, because that is the number that gets billed. Area-code locality is only a convenience: with number portability and mobile numbers, an area code no longer tells you where the customer is.
- **Scaling the billing service:** an **orchestrator** estimates the day's workload (number of bills due), fills a **queue** of bills to generate, and **elastic workers** drain it; scale workers with queue depth. Sizing is found empirically (see the throughput numbers in the extra section below). Whether 24 h is a hard or soft target decides how aggressive scaling must be. One billing service instance per shard group (e.g. per area code) keeps reads local.

## Follow-up questions

- **Availability:** at least two copies of every shard including the billing DB; multiple orchestrators and workers that are replaceable, so no single point of failure; monitoring of the orchestrator.
- **Security:** the whole system except the portal is internal behind firewalls (PII-heavy); encrypt long-term storage; harden the portal with a reverse proxy and firewalling so it cannot be a pivot into the backend.

## Coach feedback noted in the video

- Ask clarifying questions to set functional and non-functional requirements; ballpark calls/sec but do not get stuck on numbers.
- Check in with the interviewer at the end of the high-level design.
- Practise the whiteboard tool beforehand.
- Drill into the component you know best; look for bottlenecks and address them proactively.
- Do a self-check against the original requirements.
- Stay on firm ground, and admit gaps honestly (Tim did not name a specific queue/service-bus product). For a security-focused role, expect to go deeper on security.
- At large companies the role or team may be unclear, so ask the recruiter what to prepare.

## Extra depth (my additions, not from the video)

### Data examples

A **CDR** (call detail record, the telecom word for one call record):

```
{"cdr_id":"c_91f3","from":"+14155550101","to":"+442071234567","start":"2026-11-14T09:02:11Z","duration_s":263,"type":"intl","source_switch":"sw-sfo-3"}
```

One bill document (money kept as integer cents, never floats):

```
{"bill_id":"b_5521-2026-11","customer_id":"cu_5521","cycle":["2026-10-13","2026-11-12"],"plan":"budget-v3",
 "lines":[{"number":"+14155550101","calls":300,"minutes":1200,"overage_cents":400}],
 "base_cents":3000,"tax_cents":272,"total_cents":3672,"generated_at":"...","version":1}
```

### Worked example and throughput

Plan: $30 base, 1,000 minutes included, $0.02 per extra minute. The customer made 300 calls averaging 4 minutes = 1,200 minutes. Overage = 200 min x 2 cents = 400 cents. Subtotal $34.00; at 8% tax (example rate) $3,400 + 272 = **$36.72**.

| Item | Math | Result |
|---|---|---|
| Bills per day (staggered cycles) | 50M / 30 | ~1.7M/day, ~19/s |
| Skewed day (say 10x the average, e.g. many plans start on the 1st) | 17M bills / 86,400 s | ~200/s |
| Data read per bill | 300 CDRs x ~100 B | ~30 KB |
| Daily read volume | 1.7M x 30 KB | ~50 GB/day |
| CDR storage | 500M x ~100 B | ~50 GB/day, ~18 TB/year |

The compute is small. The hard parts are **correctness** and **finding 300 rows in billions**, which is why CDRs are indexed by `(from_number, start_time)`. A 24 h window is generous: a few hundred workers at ~1 bill/s each would finish in minutes.

### Correctness issues the video did not cover

- **Idempotency:** a worker can crash mid-bill and the job be retried. Key each bill by `(customer_id, cycle)` and write it with "insert if absent", so a retry cannot create a second bill.
- **Late CDRs:** records from roaming partners can arrive days after the call. Either hold the cycle open for a grace period before billing, or bill the late call in the next cycle.
- **Plan changes mid-cycle:** rate each call with the plan that was active when it was made, so keep plan history with effective dates.
- **Time zones:** define the cycle boundary in one zone (UTC or the customer's billing zone) and store CDR times in UTC.
- **Corrections:** never edit an issued bill. Issue a credit or adjustment line on the next bill (`version` or a new document).
- **Money type:** integer cents (or a decimal type). Floating point gives wrong totals.
- **Ledger vs document store:** the document store suits the bill as a read-only snapshot. The record of what a customer owes and has paid is a ledger and needs transactions, so it usually sits in a relational database.

### Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Worker dies mid-bill | one bill missing | queue visibility timeout re-delivers; idempotent write |
| Orchestrator dies | no new jobs queued | standby orchestrator; alarm if "bills due" minus "bills done" is not shrinking |
| Call DB shard down | bills for those numbers stall | replica takes over; retry later within the 24 h window |
| Poison record (bad CDR) | the same bill fails forever | dead-letter queue, alert, bill the rest and flag the customer |
| Duplicate CDR from the switch | customer charged twice | dedupe on `cdr_id` when ingesting |

### What is expected at each level

- **Mid:** gets calls/month and bills/month right, proposes a batch job reading two databases.
- **Senior:** sizes the load per day, shards by number, adds queue plus workers, discusses idempotency and availability.
- **Staff+:** late and duplicate CDRs, plan history, ledger consistency, audit and regulatory retention, backfills and re-rating.
