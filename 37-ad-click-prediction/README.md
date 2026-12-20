# Design an ad click-through-rate (CTR) prediction and ad ranking system

**Source:** none (original notes), written from general knowledge in my own words, so treat as one reasonable answer. Only search-result snippets were read, no full pages: [How machine learning powers Facebook's News Feed ranking](https://engineering.fb.com/news-feed) (multi-stage ranking) and an [ad prediction system write-up](https://janofsun.github.io/2023/12/25/Ad-prediction-System) (recalibration formula, 3-phase ad selection). Snippets about He et al. 2014, "Practical Lessons from Predicting Clicks on Ads at Facebook" (negative downsampling, calibration, normalised entropy) and Meta's and Google's auction help pages were used for the checks below; I also re-derived the calibration formula from odds (kept-negative odds scale by 1/w). Volumes, latencies and thresholds are assumptions, not any company's numbers. Click counting is in [06-google-ads](../06-google-ads/) and [21-ad-click-aggregator](../21-ad-click-aggregator/); not repeated here.

![architecture](architecture.png)

**What this is and why it is hard.** Every time a page loads, the platform has thousands of ads that could be shown and room for one to four. A model predicts, for each ad, the probability the user clicks it (**CTR**, click-through rate; the prediction is called **pCTR**) and sometimes the probability they later buy (**pCVR**, conversion rate). An auction then multiplies those probabilities by what advertisers bid, so the model's numbers directly set who wins and what they pay. It is hard because (1) the model must output a **true probability**, not just a good ordering, since money is computed from it; (2) clicks are rare (~1%), so training data is hugely imbalanced; (3) inputs are enormous sparse categorical IDs (user, ad, advertiser, site); (4) the ad inventory changes hourly; (5) the whole thing must finish in tens of milliseconds.

## Scope

- **In:** predict pCTR/pCVR for candidate ads, turn them into an auction ranking and a price, train and refresh the model, serve it at low latency, evaluate it.
- **Out:** advertiser UI, fraud detection (see 21), click counting and billing pipelines (06, 21), creative generation.
- **Business objective:** maximise long-run platform revenue **subject to** user experience (ad load, relevance) and advertiser value (they get the clicks/conversions they pay for). Success = online revenue per 1,000 requests up with CTR, user retention and advertiser ROI not down.
- **Functional:** (1) given a request, return the ranked ads with prices; (2) log what was shown and the features used; (3) retrain and ship models continuously; (4) respect budgets and pacing.
- **Non-functional:** model budget ~30 ms inside a ~100 ms ad call (assumption); calibrated probabilities; graceful fallback if the model or features fail; new ads get a fair chance.

## Entities

User, Ad (creative, landing page, category), Advertiser/Campaign (budget, bid, targeting), Request context (page/query, device, time, geo), Impression (one ad shown, with an id), Click, Conversion, Model version, Feature (a named input with a definition and owner).

## Estimates (all planning assumptions)

| Item | Math | Result | Implication |
|---|---|---|---|
| Ad requests | 500M DAU × 20 ad slots/day = 10B/day ÷ 86,400 | ~115k/s avg, ~230k/s peak (×2) | many stateless serving replicas |
| Heavy-model scores | 230k/s × 300 candidates | ~69M scores/s | this is why a cheap stage must precede the big model; batch per request, GPU or CPU with quantised weights |
| Click rate | ~1% of impressions | 100M clicks/day vs 9.9B non-clicks | heavy imbalance, downsample negatives |
| Training rows | 10B/day; keep all clicks + 10% of non-clicks = 0.1B + 0.99B | ~1.1B rows/day (≈ 11%) | 9× cheaper training, needs recalibration |
| Logs | 10B impressions × ~500 B (features + scores) | ~5 TB/day | log features once, at serving time; sample or compress |
| Embedding table | 1B ids × 64 dims × 2 B (fp16) | ~128 GB | too big for one GPU; shard or hash, see deep dive 3 |

## API

```
POST /v1/ads/rank                      # called by the ad server, not the browser
{ "request_id": "r_88f1", "user_id": "u_123", "slots": 2, "page": {"url_cat":"cooking","position_hint":[1,2]},
  "device": "ios", "ts": "2026-12-20T10:15:00Z" }
→ 200 { "model": "ctr-v412",
  "ads": [ {"ad_id":"a_77","slot":1,"impression_id":"imp_9c1","pctr":0.030,"ecpm":24.0,"price_per_click":0.67},
           {"ad_id":"a_12","slot":2,"impression_id":"imp_9c2","pctr":0.010,"ecpm":20.0,"price_per_click":1.50} ] }
```
Click beacon (counted per 06/21): `GET /click?impression_id=imp_9c1&sig=...`. The `impression_id` is the join key between what we predicted and what happened.

## Data model

Training example (one per impression):
```json
{ "impression_id":"imp_9c1", "ts":"2026-12-20T10:15:01Z", "label_click":1, "label_conv":0,
  "position":1, "sample_weight":1.0,
  "features":{ "user_id":"u_123", "user_age_bucket":"25-34", "user_topics_7d":["cooking","travel"],
    "ad_id":"a_77", "advertiser_id":"adv_5", "ad_ctr_1h":0.028, "ad_impr_1h":4120, "ad_age_h":6,
    "ctx_device":"ios", "ctx_hour":10, "user_x_advertiser_clicks_30d":2 } }
```
Feature groups: **user** (demographics, interests, history), **ad/advertiser** (id, category, creative, recent CTR), **context** (device, time, page), and **cross features** (user × advertiser interaction counts; the model can also learn crosses itself). An **embedding** is a learned vector (say 64 numbers) for an id; similar ids end up with similar vectors, which lets the model generalise from sparse data. The **feature store** is a service that holds feature values for online lookup and history for offline training, from one set of definitions.

## Worked example: auction

Three candidates after calibration, CPC (cost-per-click) bids. **eCPM** (expected revenue per 1,000 impressions) = bid × pCTR × 1000.

| Ad | Bid (per click) | pCTR | eCPM | Rank |
|---|---|---|---|---|
| B | $0.80 | 3.0% | 0.80 × 0.03 × 1000 = **$24.0** | 1 |
| A | $2.00 | 1.0% | 2.00 × 0.01 × 1000 = **$20.0** | 2 |
| C | $5.00 | 0.3% | 5.00 × 0.003 × 1000 = **$15.0** | 3 |

C has the highest bid but loses: a $5 bid on an ad nobody clicks earns less than a $0.80 bid on a relevant one. Pricing, **generalised second-price (GSP)**: each winner pays just enough to beat the next ad's eCPM (this simple form assumes the CTR ratio between slots is the same for every ad). If an advertiser bids per conversion instead of per click, eCPM = bid × pCTR × pCVR × 1000. B pays 20.0 ÷ (0.03 × 1000) = **$0.67 per click**; A pays 15.0 ÷ (0.01 × 1000) = **$1.50**. Prices only make sense if pCTR is calibrated: if the model says 3% but the truth is 1.5%, B is ranked and priced on a number twice the truth, and the platform earns half of what it expected.

Calibration after downsampling: keep w = 10% of non-clicks. The model trained on that shifted data outputs p = 0.10 for some impression. Corrected: q = p / (p + (1 − p)/w) = 0.10 / (0.10 + 0.9/0.1) = 0.10 / 9.10 ≈ **1.1%**. Without the fix the auction would treat it as 10%. (Derivation: dropping negatives multiplies the odds p/(1−p) by 1/w, so the true odds are w times the model's odds; solving for the probability gives the formula.)

**Real auctions are richer than this.** Google documents that Ad Rank combines the bid with auction-time quality signals (expected CTR, ad relevance, landing-page experience) and minimum thresholds; Meta says its auction picks the ad with the highest total value from the bid, estimated action rates and ad quality, and does not publish the formula. Treat "bid × pCTR" as the core of the idea, with extra quality or user-value terms, reserve prices and (at Meta, as commonly described) VCG pricing on top.

## Components and why

| Component | Choice | Why / alternative |
|---|---|---|
| Candidate retrieval | inverted indexes on targeting + budget filter, in memory | microseconds, thousands out. Alternative: embedding ANN retrieval, adds recall but is harder to guarantee targeting rules |
| Light ranker | small model (logistic regression or 2-layer net) on few features | cuts 3,000 to ~300 at ~5 ms. Alternative: rank by bid × historical CTR, cheaper, weaker |
| Heavy ranker | deep model: embeddings + cross network or DNN, multi-task heads (click, conversion), followed by a calibration layer | accuracy is revenue; alternative GBDT, simpler but weak on sparse ids |
| Feature store | online KV (Redis/in-memory) + offline tables, shared definitions | prevents training-serving skew |
| Training | daily full retrain + incremental fine-tune every few minutes | balances stability and freshness |
| Model serving | stateless replicas, batched inference, versioned | rollbacks in minutes |
| Logging | Kafka-style log of impression + served features + score + position | exact training data and debugging |

## Deep dives

### 1. Retrieval then ranking funnel
Scoring 100k ads with a deep model for each request is impossible (69M scores/s is already heavy at 300). Stage 1 uses targeting rules, budget and frequency caps to reach ~3,000. Stage 2 (light) cuts to ~300. Stage 3 (heavy) scores those. Illustrative shape (not a law): each stage has roughly 10× fewer candidates and a model roughly 10× more expensive per candidate. Danger: a good ad dropped early never gets scored, so measure **recall of the light ranker against the heavy ranker's top 10**.

**Latency budget for the ~30 ms model slice (assumption):** feature fetch ~8 ms (parallel online-store reads), light ranker ~5 ms, heavy ranker ~14 ms (batched, 300 ads), calibration and auction ~3 ms = 30 ms. Candidate retrieval (~5 ms) and the rest of the ~100 ms call (network, targeting, logging) sit outside it.

### 2. Features and embeddings
IDs such as `ad_id` have billions of values; one-hot is infeasible, so each id maps to an embedding row. Options for table size: full table (accurate, ~128 GB, needs sharded parameter servers or model parallelism), **hashing** ids into e.g. 100M buckets (small, collisions blur rare ids), or frequency cut-off (ids seen < 5 times share an "unknown" row). Choose hashing plus cut-off for the long tail, full rows for top ids. Dense features (recent CTR) are normalised. Cross features matter in ads: "this user × this advertiser" is the strongest signal; DeepFM/DCN-style cross layers learn them automatically.

### 3. Training data: labels, delay, downsampling
Clicks arrive seconds after the impression, but conversions can arrive **days** later. Options: wait for a fixed window (simple, stale), or emit a provisional label 0 and a correction later (fresh, complex, needs the model to account for "not yet converted"). Chosen: clicks use a ~30 minute window; conversions use delayed-feedback handling for the most recent days. **Negative downsampling** (keep 10% of non-clicks) cuts cost 9× but biases the model upward; correct with the formula above, or train with sample weight 1/w on kept negatives. **Split by time**, never at random: train on days 1-6, validate on day 7, because a random split leaks the future and overstates quality.

### 4. Calibration and position bias
Calibration means "of ads predicted at 2%, about 2% were clicked". AUC (area under the ROC curve: the chance a random clicked impression scores above a random unclicked one) only checks ordering, so a model can have great AUC and bad money. Metrics: **log loss** (penalises wrong probabilities), calibration ratio = sum(pCTR) ÷ sum(clicks), per segment (per country, per advertiser size, per position). Fix with a post-hoc calibrator (isotonic regression or Platt scaling) trained on the latest day and applied after the model. Calibration drifts when traffic changes, so alert on ratios outside 0.95-1.05.

**Position bias (a second distortion).** Ads in slot 1 get clicked more only because they are seen more. If the model learns "slot 1 ads are great", it over-credits whatever was shown there. Options: (a) feed `position` as a training feature and set it to a fixed value at serving; (b) a separate examination-probability tower multiplied in; (c) randomise a tiny traffic share for unbiased data. Pick (a) for simplicity, add (c) at ~0.5% traffic to measure bias.

### 5. Freshness and online learning
New ads appear constantly and their performance changes within hours. Daily retraining alone is too slow. Two layers: **real-time features** (`ad_ctr_1h`, from a stream aggregator) and **incremental training** that fine-tunes the model on the last few minutes of data and ships a delta. Guard against feedback loops and bad batches: validate the delta on a held-out slice before promotion, and keep the last good daily model to roll back.

### 6. Cold start and exploration
A new ad has no history so the model guesses low and it never gets impressions. Fixes: use content features (category, advertiser history, creative embedding) for a prior; give new ads a bonus (e.g. Thompson sampling or UCB: rank using an optimistic estimate of CTR when impressions are few); reserve ~1-2% of impressions for exploration with a cost cap. Report the exploration cost in lost revenue.

### 7. Budget pacing and guardrails
An advertiser with $1,000/day should not burn it by 9 am. A pacing controller computes a throttle probability per campaign from spend-so-far vs a target curve and multiplies it into the ad's participation, or scales its bid. Guardrails: cap ad load per user, minimum quality threshold (pCTR floor), frequency caps, brand-safety and policy filters before ranking.

### 8. Training-serving skew
Same feature computed differently in training and serving (different timezone, stale cache, missing value default) quietly wrecks calibration. Prevent by: one feature definition shared, **logging the served features** and training on them (not recomputing), and monitoring the distribution of each feature online vs the last training set.

### 9. Evaluation
Offline: AUC and log loss on the newest day, calibration per segment, **normalised entropy** (log loss relative to predicting the base rate). Offline gains of 0.1% AUC are often quoted as meaningful at this scale, but only an online **A/B test** counts: revenue per 1,000 requests, CTR, advertiser conversions, user retention, latency. Guardrails: ad load, complaints/"hide ad" rate, p99 latency. Run at least a full week to cover weekday effects.

## Common mistakes

- Random train/validation split (leaks the future) or reporting only AUC.
- Downsampling negatives and forgetting to correct pCTR before the auction.
- Recomputing features for training instead of logging the ones actually served.
- Ignoring position, so the model learns "slot 1" instead of "good ad".
- Treating exploration as free; it has a revenue cost you must budget and report.

## Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Feature store outage | missing features, bad scores | default values + fallback to light model; alert on missing rate |
| Stale model (pipeline stuck) | calibration drifts, revenue falls | model age alert, auto-rollback to last good |
| Training-serving skew | AUC fine offline, bad online | log served features, compare distributions |
| Heavy model times out | slow ad call | per-stage deadline; return light-ranker order |
| Label pipeline delay | trained on mostly "no click" recent data | wait window, exclude last window, monitor click rate |
| Bad incremental update | pCTR inflated, advertisers overcharged | validate delta, auto-halt, rollback |
| Budget service lag | overspend | local spend estimate + hard cap |
| Calibrator not refit after a pricing or UI change | systematic over- or under-pricing | calibration ratio alerts per segment, refit on latest day, hold changes behind a flag |
| Feedback loop: only shown ads get labels | model entrenches its own choices | exploration traffic, unbiased holdout slice, inverse-propensity weighting for offline evaluation |
| Position or slot layout changes | learned position effect wrong | retrain with new layout flagged, keep randomised slice |
| Pacing throttle misbehaves | campaign under- or overspends | cap throttle change rate, compare spend to target curve, alert on deviation |

## What is expected at each level

- **Mid:** funnel (retrieve, rank), features, logistic regression or deep model, eCPM ranking, AUC and log loss, why time-based split.
- **Senior:** negative downsampling with recalibration, calibration metrics, position bias, delayed labels, feature store and skew, latency budget per stage, A/B guardrails.
- **Staff+:** auction design (GSP vs VCG, reserve price, advertiser incentives), pacing as a control problem, exploration cost, embedding table infrastructure, incremental-learning safety, long-term effects of ad load on retention.

**45 minutes:** 5 clarify objective and metrics; 5 funnel and estimates; 10 data, labels, features; 10 model, calibration, auction (use the worked example); 8 serving, freshness, skew; 7 evaluation, failure modes, cold start and pacing.
