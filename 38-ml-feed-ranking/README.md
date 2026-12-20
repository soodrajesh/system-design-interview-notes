# Design a personalised social feed ranking system (Facebook / Instagram feed, ML view)

**Source:** none (original notes). Written in my own words from general practice, so treat as one reasonable answer. I confirmed (via search summaries) the main points of Meta's January 2021 post [How machine learning powers Facebook's News Feed ranking algorithm](https://engineering.fb.com/2021/01/26/ml-applications/news-feed-ranking/): separate predictions per engagement type combined into one score, survey input on what people find meaningful, a lightweight first pass that narrows to about 500 posts, and a final contextual pass for diversity. I did not read it in full and found no newer Meta post; everything else (weights, thresholds, volumes, latencies) is my own planning assumption, not Meta's numbers. The storage and fan-out side is in [11-instagram](../11-instagram/) and [12-twitter](../12-twitter/); ads in the feed are in [37-ad-click-prediction](../37-ad-click-prediction/); this note is the ranking model.

![architecture](architecture.png)

**What this is and why it is hard.** A user follows hundreds of accounts, which together post thousands of items a day, and the platform may also recommend posts from accounts they do not follow. The feed decides which ~25 to show first. A **ranking model** predicts, for each candidate post, how likely this user is to like, comment, share, watch, hide or report it, and a **value score** combines those predictions into one number to sort by. It is hard because "engagement" is not the same as "good": optimising clicks alone promotes outrage and clickbait, labels are partly missing or delayed, the model changes what people see and so changes its own future training data, and everything must run in a few hundred milliseconds.

## Scope

- **In:** candidate generation, multi-task prediction, value scoring, re-ranking (diversity, integrity, creators), training data and labels, serving, evaluation, cold start.
- **Out:** post storage and fan-out (11, 12), ads in feed (37), content moderation classifiers themselves (we consume their scores), the UI.
- **Business objective:** long-term user value: sessions people return to and report as worthwhile, not raw minutes. Success = online time spent **and** meaningful interactions up, hides/reports/complaints not up, 28-day retention not down (measured with a long-term holdout).
- **Functional:** (1) return a page of ranked posts for a user; (2) pagination without repeats; (3) log impressions and actions; (4) retrain and roll out models; (5) enforce safety and diversity rules.
- **Non-functional:** ranking p99 ~300 ms (assumption); a fresh post is eligible within seconds to minutes; graceful fallback to reverse-chronological if ranking fails.

## Entities

User, Author (account or creator), Post (type: photo, video, text; age; author), Follow edge, Impression (post shown to user, with position and request id), Action (like, comment, share, dwell, hide, report), Model version, Feature, Experiment.

## Estimates (planning assumptions)

| Item | Math | Result | Implication |
|---|---|---|---|
| Feed requests | 1B DAU × 10 loads/day = 10B ÷ 86,400 | ~115k/s avg, ~350k/s peak (×3 at evening) | stateless ranking fleet, autoscaled |
| Candidates scored | 115k/s × 2,000 (light) | ~230M cheap scores/s | light model must be tiny or precomputed |
| Heavy scores | 115k/s × 500 | ~57M heavy scores/s | GPU/accelerator serving, batching, caching |
| Impressions logged | 10B requests × ~25 posts = 250B/day × ~300 B | ~75 TB/day | log compactly, sample negatives (then recalibrate, dive 4), tier storage |
| Embeddings | 1.5B users + authors + recent/active posts (assumed) × 64 dims × 2 B (fp16) | ~190 GB | sharded embedding service or hashed tables |
| Latency | 300 ms budget | candidates 50 + features 50 + light 30 + heavy 100 + rerank 20 = 250 ms, 50 ms slack for network and tail | each stage gets a deadline |

## API

```
GET /v1/feed?cursor=eyJ...&limit=25        (Authorization: user token)
→ 200 { "items":[ {"post_id":"p_9","author_id":"a_4","source":"followed","score":0.55,"impression_id":"imp_31"},
                  {"post_id":"p_5","author_id":"a_81","source":"recommended","score":0.05,"impression_id":"imp_32"} ],
        "next_cursor":"eyJ...", "model":"feed-v88" }
POST /v1/events { "impression_id":"imp_31", "type":"dwell", "ms":14200 }       # like/comment/share/hide/report likewise
```
Pagination uses a **cursor holding the ranking snapshot** (list of ranked post ids or the request id), so page 2 does not reshuffle or repeat page 1.

## Data model

Training example (one per impression, with one label per task):
```json
{ "impression_id":"imp_31", "user_id":"u_1", "post_id":"p_9", "ts":"2026-12-20T09:00:00Z", "position":3,
  "labels":{ "like":1, "comment":0, "share":0, "dwell_30s":1, "hide":0, "report":0 },
  "features":{ "user_age_bucket":"25-34", "user_likes_7d":41, "author_follow_age_d":380,
    "user_author_likes_30d":9, "post_age_min":42, "post_type":"video", "post_like_rate_10m":0.11,
    "author_posts_7d":5, "user_session_hour":9, "text_embedding_id":"e_7731" } }
```
Features: **user** (history, interests, embedding), **author** (quality, posting rate), **post** (type, age, early engagement, content embedding), **user-author affinity** (past interactions; usually the strongest), **context** (time, device, network). The **feature store** serves these online and keeps history for offline training from the same definitions.

## Worked example: value score

The model outputs probabilities per action. Weights (assumptions) encode value: a share is worth more than a like; a hide or report is strongly negative.

| Action | Weight | Post X | Post Y (clickbait) | Post Z (friend update) |
|---|---|---|---|---|
| like | 1 | 0.12 | 0.20 | 0.05 |
| comment | 5 | 0.02 | 0.01 | 0.04 |
| share | 8 | 0.01 | 0.002 | 0.03 |
| dwell > 30 s | 0.5 | 0.30 | 0.45 | 0.20 |
| hide | −20 | 0.01 | 0.03 | 0.002 |
| report | −100 | 0.002 | 0.001 | 0 |
| **Score** | | 0.12+0.10+0.08+0.15−0.20−0.20 = **0.05** | 0.20+0.05+0.016+0.225−0.60−0.10 = **−0.21** | 0.05+0.20+0.24+0.10−0.04−0 = **0.55** |

Order: **Z, X, Y**. Y has the most likes and dwell but the most hides, so it sinks; a model optimising only likes would have put it first. Because the score is a weighted sum, changing the weights (say comment 5 → 8) changes the product's behaviour **without retraining**; weights are tuned by A/B tests and user surveys about what felt meaningful.

**One request end to end.** User u_1 opens the app at 09:00. Sources return ~2,000 posts (1,400 followed, 500 recommended, 100 resurfaced). The light ranker keeps 500. The heavy ranker scores them (about 100 ms on batched accelerators). The value model sorts; the integrity pass removes 2 posts and demotes 5; the diversity pass spreads 3 posts from one prolific author across the page; 25 posts are returned and the ranked list of ~100 is stored under the cursor for pages 2-4.

## Components and why

| Component | Choice | Why / alternative |
|---|---|---|
| Candidate sources | followed-account recent posts (from the fan-out store), two-tower ANN retrieval of recommended posts, resurfaced unseen posts | recall from several sources; alternative: one source, misses discovery |
| Light ranker | small multi-task net or GBDT on cheap features | 2,000 → ~500 in ~30 ms |
| Heavy ranker | shared bottom + task heads (MMoE-style) | one network serves all tasks, shares learning between common and rare actions; alternative: one model per task, 6× cost, no sharing |
| Value model | linear weighted sum, config-driven | explainable, tunable without training; alternative: learned from long-term outcomes, harder to debug |
| Re-ranker | rules + greedy diversity pass | enforces policy that scores cannot |
| Feature store | online KV + offline lake | skew prevention |
| Logging | impression log with features, position, scores | training data and audits |

## Deep dives

### 1. Candidate generation
Goal is recall at low cost. Sources: (a) followed accounts' recent posts, capped per author so a prolific account cannot flood; (b) **recommended**: two-tower model (an encoder for the user, one for posts; nearest posts by dot product via ANN index); (c) posts from friends' engagement ("your friend commented"); (d) unseen posts from last session. Merge, dedupe, drop already-seen and blocked authors. Mix ratio (e.g. 70% followed / 30% recommended) is a tunable product choice, checked in A/B tests.

### 2. Multi-task model
Shared lower layers learn user and content representations once; each task has a head with its own loss (binary cross-entropy). Rare tasks (report: ~0.05%) borrow strength from common ones (like), but tasks can conflict, so **MMoE** (mixture-of-experts with per-task gates) gives each head its own blend of experts. Heads must be **calibrated** because the value score adds probabilities: a head that outputs 3× too high for share changes the effective weight 3×. Dwell is turned into a binary "> 30 s" label, since raw seconds favour long videos.

### 3. Combining into a value score
Options: single "engagement" label (ignores negatives, rewards clickbait); weighted sum (chosen); constrained optimisation (maximise one metric subject to floors on others). Weights come from experiments and surveys: users say comments and shares from friends are meaningful, passive views less. Add small terms for non-engagement goals (creator reach, freshness). Per-user weights (e.g. a user who never comments) are an extension, not the baseline.

### 4. Training data and delayed labels
An impression is a positive for like only if a like follows. Likes arrive in seconds, comments in minutes, **dwell** is measured at the client and uploaded in batches, hides/reports can come later still. Wait ~1 hour (assumption) before finalising labels, and for slower signals use a correction pass. Non-shown posts have **no label** (you do not know if the user would have liked them): that selection bias is the main weakness, handled by the exploration slots in dive 7. Split by time; train on the last N days; sample impressions with no action (most) at e.g. 20% and reweight, or **recalibrate** afterwards (undersampling inflates predicted probabilities, and the value score adds probabilities). **Position bias:** items near the top get more likes just for being there, so log `position` and either feed it as a feature that is set to a constant at serving time or weight examples by inverse examination probability (details in [39-search-ranking](../39-search-ranking/) dive 5).

### 5. Funnel and budgets
2,000 → 500 (light ranker) → ~100 (best by value score, kept in the snapshot) → 25 per page. The first two cuts are separate models, each with its own latency budget; a stage that exceeds its deadline returns its input order. Cache per-user features and user embeddings (valid for minutes), and precompute author and post embeddings. Rule: early stages protect recall, late stages protect precision. Pages beyond the first reuse the same ranked list (snapshot) rather than re-scoring.

### 6. Re-ranking: diversity, integrity, creators
After scoring, a pass enforces constraints: no more than 2 posts from one author in 10; no 4 videos in a row; demote or remove borderline content (integrity classifiers' scores run on every candidate before ranking, hard policy violations are removed entirely, borderline ones demoted by a factor); creator fairness: guarantee a share of impressions to small or new creators via a boost, capped so quality does not collapse. Implement as greedy selection: repeatedly pick the highest-score post that keeps the constraints satisfied (a simple form of maximal marginal relevance).

### 7. Exploration, cold start, feedback loops
**New post:** no engagement history, so use author quality, content embedding, and a short **exploration phase**: show to a small audience, measure early like rate, then expand (budgeted, e.g. ≤ 2% of impressions). **New user:** no history, so use signup interests, locale, device, popular posts, and who they follow; learn fast from the first 20 interactions via fresh session features. **Feedback loop:** the model only learns from what it showed, so it narrows toward what the user already likes (filter bubble). Counter with exploration slots, an interest-diversity term, and 1-2% randomised traffic for unbiased evaluation data.

### 8. Metrics
Offline, per task: AUC and log loss, calibration per task, and **NDCG** (a ranking score that gives more credit to relevant items placed higher) on logged sessions. Offline gains must be confirmed online: A/B test time spent, meaningful interactions (comments/shares), negative feedback rate (hide/report), creator-side metrics, latency. **Time spent** is easy to raise by being addictive; so track satisfaction surveys and use a **long-term holdout**: a small group (e.g. 1%) kept on the old ranking for months to see retention and well-being. Guardrails: report rate, integrity prevalence, p99 latency.

### 9. Serving architecture
Ranking service fans out feature fetches in parallel (user, author, post features from the feature store, with a local cache), calls the model server in batches, then runs the value model and re-ranker. Fallback chain: heavy ranker fails → light ranker order; features fail → defaults; everything fails → reverse-chronological from the fan-out store. Models ship as versioned artifacts with canary (1% of traffic), then ramp.

## Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Feature store outage | defaults make everyone's feed generic | cached user features, fallback to light ranker, alert on default rate |
| Stale model | quality drifts, new content under-ranked | model-age alert, rollback, daily retrain |
| Training-serving skew | strong offline, weak online | log served features, compare distributions |
| One head miscalibrated | value score distorted | per-head calibration monitor, clamp score contribution |
| Integrity service slow | unsafe content may pass | fail closed for known-bad lists, deadline then conservative demotion |
| Candidate source down | feed lacks recommended posts | other sources fill, alert |
| Cursor snapshot evicted or expired | page 2 reshuffles or repeats | keep snapshot ~1 h, on a miss re-rank and drop already-served ids (client sends last-seen ids) |
| Label or logging bug (e.g. position missing, late actions dropped) | model silently learns the wrong thing | schema checks, label-rate dashboards per task, compare against the previous day |
| Feedback-loop narrowing | repetitive feed, churn | exploration quota, diversity term, holdout |

## Common mistakes

- Optimising a single engagement label (clicks or time) and calling it value.
- Random train/validation split, or labelling too early so late actions look like negatives.
- Putting safety rules inside the model only; put hard rules after scoring.
- Not calibrating heads, then adding their probabilities.
- Declaring success from short-term time spent with no retention holdout.

## What is expected at each level

- **Mid:** candidate generation, a model predicting engagement, features, a funnel, AUC, A/B test.
- **Senior:** multi-task heads and value score, delayed labels, calibration, diversity and integrity re-rank, cold start, feature store and skew, latency budgets.
- **Staff+:** objective design (time spent vs meaningful interactions vs long-term retention), feedback loops and filter bubbles, creator ecosystem effects, holdout methodology, accelerator cost of the funnel, experiment interference between users.

**45 minutes:** 5 clarify objective; 8 funnel and estimates; 10 model, labels, features (use the score table); 8 re-ranking, exploration, cold start; 7 metrics and long-term holdout; 7 serving, failures.
