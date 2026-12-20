# Design a real-time fraud detection system (card payments / marketplace)

**Source:** none (original notes). Written in my own words from general practice, so treat as one reasonable answer. Checked via search summaries (not read in full): the [Careem integrity feature platform post](https://blog.careem.com/posts/building-careems-integrity-feature-platform-part-1-the-foundation) (only a small set of critical features, such as ongoing velocity attacks, needs freshness of a few seconds; fetch latency and data freshness are different things) and the [Databricks fraud feature-views post](https://www.databricks.com/blog/real-time-fraud-detection-feature-views) (one feature definition for training and serving to avoid training/serving skew). Card-network and PSD2 rules were checked only against vendor and EBA summaries, not the rulebooks. All volumes, dollar costs and thresholds are my planning assumptions.

![architecture](architecture.png)

Every card payment must be judged **before** it is approved, usually in about 100 ms, and the judge must catch roughly 1 fraud in 1,000 payments without annoying the other 999 honest customers. It is hard for four reasons: the freshest signal ("this card was used 3 times in the last minute") must be computed by a stream job and still be readable in a few milliseconds; the truth (a chargeback) arrives weeks to months later; we only learn the truth about payments we **approved**, so our own decisions bias our training data; and the fraudsters watch what gets blocked and change tactics. We also trade two different costs: money lost to fraud and revenue lost by wrongly declining good customers.

## Scope

- **In:** score each payment authorisation (or marketplace order) synchronously, return an action, log everything needed to audit and retrain, feed analyst review, learn from late labels.
- **Out:** the payment authorisation itself and the ledger (see [../25-digital-wallet](../25-digital-wallet)), account-takeover and login risk (same pattern, different events), KYC/AML reporting, building the card network.
- **Functional:**
  1. `score(transaction)` returns `approve | step_up | review | decline` plus reason codes.
  2. Rules (blocklists, hard limits) and an ML model both contribute; analysts can edit rules without a deploy.
  3. Features: static (amount, merchant category, BIN country), historical aggregates (velocity counts and sums over 1 min / 1 h / 24 h), link features (cards per device, accounts per IP).
  4. Manual review queue with case history; analyst outcomes become labels.
  5. Ingest chargebacks, disputes and refunds as delayed labels.
- **Non-functional:** p99 under 100 ms end to end; availability above the payment service's own (a risk outage must not stop all payments); every decision reproducible for audit and regulators; model changes safe (shadow, canary, rollback); fraud rate and false-decline rate tracked per segment.

## Entities

Transaction (id, card token, merchant, amount, currency, time, device, IP), Entity (the key we aggregate on: card, account, device, IP, email, shipping address), Feature (named value with a window, e.g. `card_tx_count_1h`), Rule (condition + action + version), Model (version, training window, thresholds), Decision (transaction + features used + rule hits + score + action), Case (a review item for an analyst), Label (fraud / legit, source, arrival time).

## Estimates (assumptions, not facts)

| Item | Math | Result | Implication |
|---|---|---|---|
| Volume | 50M payments/day ÷ 86,400 = 580/s average; peak ~5x (holiday evening) | ~3,000/s peak | Stateless scoring tier of a few dozen pods; the feature store, not the model, is the hard part |
| Fraud base rate | 50M × 0.1% | 50k fraud tx/day | Heavy class imbalance: accuracy is meaningless, use precision/recall at a cost-chosen threshold |
| Latency budget | network 10 + features 15 + rules 5 + model 15 + decision/log 5 = 50 ms, 50 ms headroom | p99 < 100 ms | Features must come from a key-value lookup, never from a query over history |
| Online features | ~200M entities (cards, devices, IPs) × ~1 KB of counters | ~200 GB | Sharded in-memory/KV store (Redis-style cluster); 3,000 tx/s × ~6 reads = 18k reads/s, trivial per shard |
| Decision log | 50M × ~2 KB (features, rule hits, score) | ~100 GB/day, ~40 TB for 13 months | Columnar object storage, not the OLTP database |
| Review capacity | one analyst handles ~100 cases/day. Reviewing 0.5% = 250k/day = 2,500 analysts | unaffordable | The review band must be narrow (~0.05% = 25k/day = 250 analysts); push the rest to automated step-up |

## API

```
POST /v1/risk/score            (called by the payment service, deadline 80 ms)
{ "tx_id": "t_77",  "card_token": "tok_9a1", "account_id": "a_5", "amount": 480.00, "currency": "USD",
  "merchant_id": "m_321", "mcc": 5732, "device_id": "d_88", "ip": "203.0.113.9", "ts": "2026-12-20T18:02:11Z" }
→ 200 { "decision": "step_up", "method": "3ds", "score": 0.41, "model": "gbm-2026-12-03",
        "rules_hit": ["R17_device_many_cards"], "reasons": ["device_age=0d", "device_cards_24h=14"],
        "features_version": "fs-v31", "latency_ms": 47 }
```

Other endpoints: `POST /v1/risk/outcome {tx_id, outcome:"chargeback", reason_code:"10.4", at}` (late label), `GET /v1/cases?queue=high_value&status=open`, `POST /v1/cases/{id}/resolve {verdict:"fraud", notes}`, `PUT /v1/rules/R17 {expr, action, mode:"shadow"}`. The score call is **idempotent on `tx_id`**: a retry returns the stored decision instead of re-scoring.

## Data model

| Store | Shape | Why |
|---|---|---|
| Online feature store | key `card:{token}` → `{tx_count_1m, tx_count_1h, tx_count_24h, amount_sum_24h, last_country, ...}`; also `device:{id}` → `{cards_24h, accounts_24h, first_seen}` and `ip:{ip}` | single-key reads in ~1-2 ms |
| Offline feature store | same feature definitions, versioned, in the lake, with event time | training with point-in-time (as-of) joins |
| Decision log | `tx_id, ts, features{...}, rule_hits[], model_version, score, action, thresholds_version` | audit, retraining ("log what you served"), replay |
| Labels | `tx_id, label, source (chargeback / analyst / user_report), arrived_at, matured` | labels are events with their own arrival time |
| Rules | `rule_id, version, expr, action, mode (shadow/live), owner, approved_by` | versioned and reviewable, like code |
| Cases | `case_id, tx_ids[], queue, assignee, verdict, sla_due` | analyst workflow |
| Link graph | edges `card—device`, `account—ip`, with last-seen and counts | "this device has touched 14 cards" |

## Worked example: one transaction

Alice's account (4 years old, usually spends ~$42) tries a **$480** electronics order from a device first seen today, with an IP in Romania and a US billing address. The risk API fetches features in parallel (about 12 ms) and combines them with request fields.

| Feature | Value | Where it comes from |
|---|---|---|
| `card_tx_count_1m / 1h / 24h` | 3 / 7 / 9 | streaming sliding windows (normal is 0 / 0 / 1) |
| `amount_vs_30d_avg` | 11.4x | amount ÷ $42 avg |
| `device_age_days` | 0 | link store |
| `device_cards_24h` | 14 | link store: this device used 14 different cards today |
| `ip_country != billing_country` | true | request + BIN data |

Rules run first (hard, explainable): `R17_device_many_cards` (device with >10 cards in 24 h) **hits**, action "at least step-up"; `R03_geo_mismatch` hits as a soft signal passed to the model. Then the gradient-boosted tree model scores all features: **0.41** (calibrated probability of fraud).

Thresholds come from cost (assumptions: fraud loss = $480 + $15 chargeback fee; false decline = $60 of lost margin and goodwill; step-up costs ~$6 expected friction (15% abandon × $38 margin) and stops ~90% of fraud). Expected cost per action, with p = probability of fraud: approve = 495p; step-up = 6(1−p) + 0.1 × 495p (friction on good customers, plus the 10% of fraud it fails to stop); decline = 60(1−p). Approve = step-up gives 495p = 6 − 6p + 49.5p, so p = 6/451.5 = **1.3%**. Step-up = decline gives 6 − 6p + 49.5p = 60 − 60p, so p = 54/103.5 = **52%**. So: approve below 1.3%, step-up between, decline above 52%, and the review band is only the ambiguous high-value slice. With p = 0.41 and R17 hit, the action is `step_up` (3-D Secure, a bank challenge). Alice (or the fraudster) either passes the challenge, in which case the issuer takes liability and we approve, or fails and the order is declined. A moment later the same device tries a $510 order with a different card: `device_cards_24h` is now 15, score **0.93**, above 52%, so `decline`. Both decisions are logged with all feature values. In about 75 days a chargeback may arrive on an approved one and becomes a label (most arrive within the card networks' dispute windows, commonly up to 120 days from the sale).

## Components and why

| Component | Choice | Why / alternative |
|---|---|---|
| Scoring API | stateless service, strict deadline, parallel feature fetch | scale out; alternative: embed in the payment service, rejected because model/rule releases would be coupled to payment deploys |
| Rules engine | declarative rules (expression + action), versioned, shadow mode | analysts react to a new attack in minutes; alternative: model only, too slow to retrain and unexplainable |
| Model | gradient-boosted trees (XGBoost/LightGBM-style), served in-process | strong on tabular data, ~1-5 ms; alternative: deep nets or graph neural nets, add later for link features, more cost to serve and explain |
| Stream processing | Flink/Kafka Streams-style jobs with sliding windows | counts that are fresh within seconds; alternative: batch hourly, misses bursts of fraud |
| Feature store | online KV + offline lake, one definition registry | same code path for serving and training; alternative: hand-written SQL for training, which causes training/serving skew |
| Decision log | append-only stream to columnar storage | audit and the training set for the next model |
| Case management | queue + UI + decision history | analysts are a scarce resource and a label source |

## Deep dives

### 1. Rules plus model, not either/or

Rules are exact, instant to change, and explainable ("blocked because the card is on a stolen list"), so they cover known attack patterns, compliance blocks (sanctions) and emergency responses. The model covers fuzzy combinations of hundreds of weak signals no human could write. Order: cheap hard rules first (blocklists can short-circuit to decline), then the model, then a decision layer that merges both with a precedence table (a rule can only *raise* risk or force an action, and every rule has an owner, an expiry review date and a shadow mode where it logs what it would have done). Rules that never fire or are dominated by the model are deleted, otherwise they rot.

### 2. Velocity features computed by streaming

"Transactions on this card in the last hour" must be a **sliding** window. A tumbling window (fixed hourly blocks) misses a burst that straddles the boundary. Options:

| Approach | Freshness | Cost | Verdict |
|---|---|---|---|
| Query the history store at score time | exact | far too slow for 100 ms at 3k/s | no |
| Stream job updates counters in the online store | ~1-2 s lag | memory and operational load | **yes** |
| Counters computed inside the scoring request (Redis sorted set of timestamps per card) | exact, including the current tx | write on the hot path | yes for the few features that must include "right now" |

Use bucketed counters (e.g. 1-minute buckets, sum the last 60 for the hour; the window edge is accurate only to one bucket) or a sorted set of event times trimmed on write. Not every feature needs seconds-level freshness: tier them (request-time, seconds, hourly batch) so only a handful pay for streaming. The simple per-key limiter pattern from [../18-rate-limiter](../18-rate-limiter) is the same machinery; here the count is a model input, not a block. Count the current transaction in a way that is idempotent on `tx_id` so retries do not inflate velocity.

### 3. Feature store: online/offline consistency

Training/serving skew is the silent killer: if training computes "tx count in last hour" in SQL and serving computes it in a stream job, they differ at the edges (late events, window alignment) and the model underperforms in production in ways offline metrics never show. Defences: one feature definition used to generate both paths; **log the features actually served** in the decision log and train from that log wherever possible ("log and wait"); for a brand-new feature, backfill with a **point-in-time join** that uses only data with `event_time <= decision_time`, otherwise future information leaks into training and the model looks brilliant offline. Version the feature set (`fs-v31`) and pin it to the model.

### 4. Labels: late, biased, and rare

- **Late:** chargebacks usually arrive weeks to months after the sale (card-network dispute windows are commonly up to 120 days, a few reason codes longer). Training on the last two weeks treats most future-fraud as legit. Use a label horizon (only train on windows older than ~90-120 days for final labels), plus earlier proxy labels (analyst verdicts, customer fraud reports, failed 3-D Secure) to react faster.
- **Biased:** a declined payment never produces a chargeback, so declined fraud looks like "no label" and the model never learns that its blocks were right or wrong. Fixes: a small random **holdout** (e.g. approve 0.1% of would-decline payments under a $50 cap, budgeted as a cost of learning), and inverse-propensity weighting to correct for the selection.
- **Rare:** at 0.1% positives, downsample legit rows for training (say 20:1), then **recalibrate** (isotonic, or the prior correction p = p_s / (p_s + (1 − p_s) × 20) when legit rows were kept at 1 in 20) because cost-based thresholds need real probabilities. Evaluate with precision-recall and cost curves, not accuracy or ROC alone.

### 5. Cost-sensitive decisions and the action ladder

A single "fraud / not fraud" cutoff is wrong. Compute expected cost per action as in the worked example, per segment (amount band, merchant type, new vs returning customer), and pick the cheapest. Typical ladder: approve; **step-up** (3-D Secure / OTP; a fully authenticated 3-D Secure payment generally moves fraud-chargeback liability to the issuer, with exceptions such as attempted authentication, some merchant-initiated and prepaid cases, and the PSD2 transaction-risk-analysis exemption) for the grey zone; **manual review** only for high-value ambiguous cases that can wait (hold the shipment, not the authorisation); decline above the second break-even. In the EEA, PSD2 requires strong customer authentication unless an exemption applies; the low-risk (transaction risk analysis) exemption is only available while the provider's own fraud rate stays under reference levels (13 / 6 / 1 basis points for payments up to EUR 100 / 250 / 500), so a better fraud model directly widens the share of payments that can skip a challenge. Thresholds are config, versioned and changed independently of the model, so risk can tighten during a fraud attack or loosen during a peak sale.

### 6. Fail-open or fail-closed

If the risk service times out at 80 ms, the payment service must still decide. Pure fail-closed (decline) loses all revenue during an incident; pure fail-open (approve) invites fraudsters to induce failures. Use a tiered fallback: first try a degraded path (cached features, rules only, a tiny local model); if even that fails, decide by segment: small amount and returning customer approve and flag for post-hoc review; large amount or new customer step-up. Tell the interviewer you would test this path regularly (chaos drills), and alert on the fallback rate.

### 7. Deploying models safely: shadow, challenger, drift

New model flow: **shadow** (scores live traffic, results logged, no effect), then **champion/challenger** on 5% of traffic, comparing approval rate, step-up rate, and fraud caught on matured labels (so the comparison takes weeks; use early proxy labels to decide faster). Monitor **input drift** (feature distributions, population stability index), **score drift** (share above each threshold per hour), and **outcome** metrics as labels mature. Sudden score drift with no deploy often means a new attack or an upstream data fault (a stream job stalled, so velocity features read zero). Keep one-click rollback of model and thresholds.

### 8. Adversaries adapt

Fraudsters probe: small test charges to see what passes, then scale up; card testing at $1; rotating devices and IPs. Counter: velocity on **entities fraudsters cannot rotate cheaply** (BIN ranges, shipping addresses, email domains), link features and graph clustering (a connected component of accounts sharing devices), rate limiting at the edge ([../18-rate-limiter](../18-rate-limiter)), and not leaking reasons: customers see "could not process", never the rule that fired. Plan for retraining cadence in days during an active attack, and keep the rules engine as the fast lever.

### 9. Explainability, audit and case management

Each decision stores reason codes (top feature contributions, e.g. SHAP values for tree models, and rule ids) because regulators and card schemes can ask why a customer was declined, and some jurisdictions require an adverse-action explanation. Analysts see the transaction, the linked entities, the reason codes and past cases on a single screen; their verdicts feed back as labels with `source=analyst`. Track per-analyst agreement to catch label noise. Apply least-privilege access and masking to card data (tokens, not PANs). Money movement and reversals after a fraud verdict are handled by the ledger design in [../25-digital-wallet](../25-digital-wallet).

## Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Feature store slow or down | cannot fetch velocity features | per-call timeout, rules-only fallback, tiered fail-open/closed |
| Stream job lags or stalls | counters read low, fraud passes | monitor feature freshness lag, alert, treat stale as missing, fall back to request-time counters |
| Model deploy is bad | approval or decline rate jumps | shadow + canary, automatic rollback on score-distribution guardrails |
| Duplicate score calls (retry) | velocity inflated, double decisions | idempotent on `tx_id` |
| Label pipeline delayed | model trains on immature labels | label horizon, label arrival monitoring |
| Training/serving skew in a feature | strong offline, weak online | train from logged served features, feature-distribution diff per release |
| Card-testing burst from one device or BIN | many small approvals before limits trip | entity-level velocity on device, BIN and IP, edge rate limit, temporary step-up for the entity |
| Attack floods the review queue | analysts overwhelmed, SLA missed | cap review band, auto step-up overflow, rate limit entities |
| Rule typo | mass declines | shadow mode first, staged rollout, per-rule decline-rate alert |

## What is expected at each level

- **Mid:** a score API, a rules engine, an ML model, features computed from history, thresholds, a basic latency budget.
- **Senior:** streaming velocity features and an online store, feature consistency, the action ladder with step-up and review, late labels, fail-open design, shadow deployment.
- **Staff+:** cost-based thresholds with real arithmetic, selection bias and the holdout/IPW fix, point-in-time correctness, drift and adversary strategy, review capacity planning, audit and regulatory explainability, and an honest account of what cannot be measured.
