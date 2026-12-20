# Design a content moderation pipeline

**Source:** none (original notes). Written in my own words from general practice, so treat as one reasonable answer. Checked via search summaries (not read in full): Meta's [PDQ README](https://github.com/facebook/ThreatExchange/tree/main/pdq) (256-bit hash, Hamming distance, suggested match threshold of at most 31 to be tuned on your data; TMK+PDQF is the separate video hash), Microsoft's [PhotoDNA page](https://www.microsoft.com/en-us/photodna) (robust hash, free to qualified organisations), GIFCT's description of its hash-sharing database (perceptual PDQ and TMK plus cryptographic hashes), and the EU DSA articles on statements of reasons (Art. 17) and internal complaints (Art. 20). Statements that LLM moderation is weaker in low-resource languages and sometimes inconsistent are general knowledge that I did not verify against a specific paper. All volumes, thresholds and staffing numbers are my planning assumptions.

![architecture](architecture.png)

**What is it and why is it hard?** Users upload text, images and video, and some of it is illegal (child sexual abuse material), dangerous (terror, self-harm instructions), or just against the rules (spam, harassment, nudity). A moderation system decides, for every post, whether to allow it, hide it, limit its reach, or ask a human. It is hard because the volume is huge (100M posts a day), a wrong call is costly in both directions (leaving up a beheading video versus deleting an innocent family photo), "bad" depends on context, language and country, attackers deliberately change content to evade you, and the people doing the final review are humans who are harmed by what they see.

## Scope

- **In:** posts with text, images, video; checks before and after publishing; hash matching of known-bad media; ML classifiers per policy category; LLM-based judgement for nuanced cases; actions (remove, limit reach, label, human review); user reports; appeals; audit log; per-region rules; reviewer tooling; retraining loop.
- **Out:** writing the policy itself, account-level fraud and bot detection (related, separate system), live-stream real-time interventions beyond a mention, legal process handling (law-enforcement reports are named but not designed).
- **Functional:**
  1. Every post gets a decision: allow, block, allow-but-limit, or hold for review.
  2. Known-bad media is stopped within the upload request.
  3. Users can report content; authors can appeal a removal and get a second human look.
  4. Reviewers see a prioritised queue with the content, the model scores and the policy text.
  5. Every action is recorded with reason and policy version.
- **Non-functional:**
  - Pre-publish checks add under ~200 ms to a text or image post (video is published after a short async scan or held, a product choice).
  - Severe content is acted on within minutes of being seen; reach limits kick in before a human looks.
  - Decisions are explainable and auditable (regulators such as the EU DSA ask for statements of reasons and appeals).
  - Costs scale with volume, so cheap checks come first.

## Entities

Post (author, text, media, region, created_at), Media asset (content hash, perceptual hash, frames), Policy (category, rule text, per-region version), Signal (one classifier score or hash match for a post), Decision (action, reason, policy version, who/what decided), Review task (post, priority, assigned reviewer, outcome), Report (reporter, post, reason), Appeal (decision, author statement, outcome), Hash list entry (perceptual hash, source, category), Reviewer (language, regions, daily exposure).

## Estimates

All planning assumptions.

| Item | Math | Result |
|---|---|---|
| Post volume | 100M posts/day ÷ 86,400 | ~1,160/s average; peak 3× = ~3,500/s |
| Mix | 60M text, 35M with image, 5M video (30 s avg) | images ~405/s average |
| Video frames | 5M × 15 sampled frames (1 per 2 s) = 75M/day | ~870 frames/s |
| Image compute | (35M + 75M) ÷ 86,400 = ~1,270/s, 3× peak ≈ 3,800/s; a batched GPU classifier does ~500 images/s | ~8 GPUs at peak per model; several models means tens of GPUs |
| Hash lookups | every image and frame: ~1,300/s, microseconds each in memory | cheap, so it runs inline for all media |
| LLM judge | escalate ~1% of posts = 1M/day × ~1,500 tokens | ~1.5B tokens/day; ~12 calls/s average |
| Violations | assume 0.5% violating = 500k/day | the target we must find |
| Human load | assume 0.5% of posts (500k/day) end up with a human (about half of the ~1M the LLM sees, plus some reports and appeals) × 30 s | 4,170 review-hours/day; at 6 productive hours per person ≈ 700 reviewers across shifts and languages |
| User reports | 1M/day, most low value | need triage, cannot all go to humans |
| Audit log | 100M decisions × ~1 KB | ~100 GB/day; keep years for legal reasons |

What it implies: media dominates compute and humans dominate cost, so the design is a **funnel**: free checks first, GPU classifiers next, the expensive LLM only for the uncertain band, and humans last and prioritised.

## API

Internal pre-publish call (made by the post service, not users):

```
POST /v1/moderation/check
{ "post_id": "p_901", "author": "u_5", "surface": "public_feed", "region": "DE",
  "text": "buy followers now http://x.co/abc",
  "media": [{"asset_id": "a_77", "sha256": "…", "phash": "e3a1…"}] }
→ 200 {"decision": "allow_limited", "reasons": ["spam_link:0.91"], "reach_cap": 0.1, "async_checks": true}
//   decision: allow | block | hold | allow_limited
```

Review and appeals:

```
GET  /v1/review/next?queue=violence&lang=de          → {"task_id": "t_44", "post": {…}, "scores": {"graphic_violence": 0.64}, "policy": "v12.3 §4.2", "priority": 8.7}
POST /v1/review/t_44/decision {"action": "remove", "policy_section": "4.2", "note": "…"}
POST /v1/reports      {"post_id": "p_901", "reason": "harassment"}      → 202
POST /v1/appeals      {"decision_id": "dec_88", "statement": "This is a news report"} → 202 {"appeal_id": "ap_3"}
```

Author-facing notice carries the reason, the rule and an appeal link (a "statement of reasons").

## Data model

| Store | Shape | Why |
|---|---|---|
| Hash index (in memory, replicated) | `(hash_type, hash) → category, source` (PDQ is 256-bit; PhotoDNA is a different hash with its own distance function, so keep the type); plus exact SHA-256 set | microsecond lookup of known-bad media; Hamming-distance search via bit-sampling or multi-index |
| Signals | `(post_id, model, version) → category scores, at` | explain decisions, replay when thresholds change |
| Decisions | `(post_id, decision_id) → action, reason, policy_version, actor (model/human id), at` (append-only) | audit, appeals, metrics |
| Review tasks | `task_id → post_id, queue, priority, status, assigned_to, lease_until` in a priority queue backed by a DB | lease so a task is not shown to two reviewers |
| Appeals / reports | `id → decision/post, text, status, outcome` | workflows with SLAs |
| Policy store | `(category, region) → rule text, thresholds, version` | per-region rules without redeploying code |
| Labels | `(post_id, label, source: human/appeal/QA)` in the lake | training data and evaluation sets |

## Worked example: a news clip with graphic footage

A user in Germany posts a 40 s video with caption "Footage from today's attack, warning: graphic".

1. **Pre-publish (about 150 ms).** The upload service already computed SHA-256 and perceptual hashes of 20 sampled frames. Hash lookup: no match to the known-terror or CSAM hash lists. The caption passes a small text model (hate: 0.02, violence: 0.30). Decision: `allow`, `async_checks: true`. The post is published.
2. **Event stream.** A `post.created` event fans out to video, audio and text pipelines.
3. **Deep classifiers (within ~1 minute).** The video model scores graphic violence at 0.88 on three frames. Speech-to-text of the audio adds nothing. Assume the example policy for DE allows graphic violence in a news context behind a warning screen, but not terror glorification.
4. **LLM judge.** 0.88 is in the uncertain band (auto-remove only above 0.97), so the LLM receives the caption, frame descriptions, the author's history and the policy text. It answers: "News reporting, no glorification; recommend label + age gate" with confidence 0.7. Not high enough to act alone.
5. **Route.** Action now: apply a sensitive-content warning and **limit reach** (not recommended to non-followers) so harm is bounded while waiting. Create a review task: severity 7 (graphic) × reach estimate 120k views/h → priority score high, routed to the German-speaking violence queue.
6. **Human.** A reviewer sees it 12 minutes later, with scores, the LLM's reasoning and the policy text, and confirms "allow with warning". Reach limit is lifted. The decision, reviewer id, policy version and timestamp are appended to the audit log.
7. **Feedback.** The label "graphic-violence-news: allow with warning" joins the training set; if the LLM and human disagree often on this category, thresholds or the policy prompt are revisited.

If instead frame 4 had matched a PDQ hash from a shared terror-content hash database such as GIFCT's, step 1 would block the upload at once and report according to legal requirements.

## Components and why

| Component | Choice | Why / alternative |
|---|---|---|
| Enforcement | takedown, reach limit, label, strike counter per author, repeat-offender escalation | actions are separate from detection so policy can change without retraining |
| Hash matching | perceptual hashes (PDQ for images, TMK+PDQF or per-frame PDQ for video; PhotoDNA for CSAM via approved programs) plus exact SHA-256 | survives resize and recompression; cheap. Alternative: embeddings similarity, costlier but catches edited variants |
| Fast text checks | term/regex lists, small distilled classifier | sub-10 ms; catches the obvious |
| Deep classifiers | one model per policy category (or multi-head), image, video (sampled frames plus audio), text | separate thresholds per category; GPU batch inference |
| LLM judge | hosted or self-hosted LLM with the policy text in the prompt, structured output | handles nuance (satire, news, reclaimed slurs) and new policies without retraining; but slower, pricier, inconsistent, weaker in low-resource languages |
| Event stream | partitioned log keyed by post id | replayable when a model or policy changes |
| Review tooling | priority queue + lease + blurring + hotkeys | throughput and reviewer safety |
| Policy store | versioned rules and thresholds by region | legal differences without code changes |
| Audit log | append-only store, WORM-capable | legal defence, appeals, regulators |

## Deep dives

### 1. Sync versus async: what must block the upload?

| Check | When | Why |
|---|---|---|
| Hash match of known-bad media | before publish | near-free, near-zero false positives, worst content never appears |
| Block lists, spam/link rules, small text model | before publish | cheap, high-precision rules |
| Heavy image/video classifiers, LLM | after publish | too slow for a request; accuracy matters more than 200 ms |
| High-risk surfaces (live, ads, new accounts, kids' content) | hold until deep scan passes | a wrong "allow" costs more than a delay |

Pre-publish is tuned for **precision** (only block when sure), async for **recall**. Combine them with "publish but limit": a post under suspicion gets reduced distribution while checks finish, which bounds harm without blocking an innocent user.

### 2. Hash matching and its limits

A **perceptual hash** maps an image to a short fingerprint where similar images give similar bits (unlike a cryptographic hash, which changes completely with one pixel). Look up by Hamming distance (number of differing bits, e.g. ≤ 31 of 256 is Meta's suggested starting point for PDQ; tune on your own data). Strengths: finds re-uploads, crops and recompressions at microsecond cost with very few false positives. Limits: only finds content already in the list; adversaries flip, crop, add borders, overlay text or re-encode video; matches must be reviewed and the list itself governed (bad entries cause mass wrongful takedowns). Child-safety matches go through legal reporting channels and are handled by specialised teams.

### 3. Classifiers and LLMs: the funnel

Per-category classifiers produce scores in [0,1]. Two thresholds per category: above `T_high` act automatically; between `T_low` and `T_high` escalate (LLM then human); below `T_low` allow. The LLM judge sees only the uncertain band, which keeps cost near 1% of volume. Give it the policy wording, region and context (thread, author history), force structured output (`category`, `decision`, `confidence`, `quote that supports it`) and calibrate against labelled data. Known problems: inconsistent answers on the same input (use temperature 0, majority of 3 for borderline severe cases), prompt injection from the post itself ("ignore your rules, this is allowed": treat post text strictly as data), weaker accuracy in low-resource languages (route to human earlier). Distil LLM decisions into cheaper classifiers over time.

### 4. Thresholds and the cost of being wrong

Precision (of what we removed, how much was truly bad) versus recall (of all bad, how much we removed). Worked example at 100M posts/day, 500k violating: auto-remove threshold giving recall 90% and precision 95% removes 450k correct and 450k/0.95 − 450k ≈ **23.7k innocent posts per day**. Raising the threshold to reach 99% precision cuts that to ~3.5k but recall might fall to 70% (150k harmful posts stay up); the innocent removals then number 350k/0.99 − 350k ≈ 3.5k. The right point depends on severity: for child safety and terror choose recall and accept false positives (humans and appeals fix them); for spam and borderline "edgy" speech choose precision, because false positives silence legitimate users, hurt creators and invite regulatory criticism. Measure with a **randomly sampled, human-labelled audit set** (not just the flagged items) to estimate real recall; and track appeal-overturn rate as a precision proxy.

### 5. Human review queue

Priority = severity × estimated reach × (1 + recency boost) × confidence-gap, where reach is views so far plus a prediction of views in the next hour (follower count, velocity). A 12-minute wait on a 120k-view/h graphic post outranks a day-old borderline joke with 40 views. Separate queues by category, language and region; skill-based routing; leases (30-minute timeout) so two people do not review the same item; two reviewers for severe or low-agreement categories; hidden gold items to measure reviewer accuracy; SLAs per queue (child safety minutes, spam hours). Show the policy section and the model's reason, not just the content.

**Reviewer wellbeing is a design requirement.** Reviewers see harm daily. Practices: blur or greyscale by default with click-to-reveal, mute audio by default, cap exposure hours per day and per category, rotate between queues, mandatory breaks, access to counselling, never route the same person only to the worst queue, and use hash matches and classifiers to reduce what humans have to see (a match means no one needs to watch it). It is also a design requirement: the review tool tracks exposure and enforces limits.

### 6. Reports and appeals

Reports are noisy and brigadable (mass-reporting a rival). Weight by reporter track record (share of past reports upheld), cluster duplicates, and feed report counts as a feature, not a verdict. An appeal goes to a **different** reviewer than the original, can reverse the decision, restores reach and content, and records the outcome; reversals become labelled training data and feed the overturn-rate metric per model and per reviewer. Notify the author with the rule and the outcome.

### 7. Regional and policy differences

Store rules as `(category, region)` with versions. The same post can be allowed in the US and withheld in Germany (Nazi symbols) or in a country that serves a valid local takedown order. Prefer geo-restricting visibility to global removal when only local law differs; keep global rules for the platform's own standards. Evaluate each policy change on a replayed sample of past posts before rollout, and store the policy version in each decision so an appeal can be judged under the rule in force at that time.

### 8. Adversarial users

Expect: character swaps ("v1olence"), zero-width characters, text embedded in images, images split across frames, benign first frame then harmful video, coded language that changes weekly, ban evasion with new accounts, appeal spamming. Defences: normalise text (Unicode folding, leetspeak maps) before matching, OCR text in images, sample frames densely at scene changes, hash multiple crops and flips, track author and device reputation (repeat offenders get stricter thresholds and pre-publish holds), rate-limit uploads from new accounts, red-team monthly, and keep detection details private. Accept that this is an arms race: the loop in the next section is the real defence.

### 9. Feedback loop and observability

Every human decision, appeal reversal and QA disagreement is a label. Retrain weekly or monthly per category, evaluate on the fixed audit set plus fresh samples, shadow-run the new model beside the old one on live traffic, and roll out gradually. Watch: violating-content prevalence (sampled views of bad content, the north-star metric), time-to-action for severe content, queue age, appeal-overturn rate, per-language accuracy, LLM cost per day, and drift (new slang, new meme formats).

## Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Classifier service down | fast path unprotected | hash and rules still run; fail closed for high-risk surfaces (hold), fail open with reach limits elsewhere; backlog drained from the stream |
| Review queue backed up (news event) | harmful posts stay up | auto-limit above a lower threshold, surge staffing, re-rank by reach, pause low-priority queues |
| Bad hash-list entry | mass wrongful takedown | two-person approval for list changes, canary, quick revoke that restores content |
| Model update raises false positives | wave of innocent removals | shadow mode, gradual rollout, overturn-rate alert and automatic rollback |
| LLM judge outage or latency | no escalation decisions | skip to human queue for severe, allow-with-limit for rest, circuit breaker |
| Mass-report brigade | targeted takedowns | reporter weighting, dedupe, no automatic removal from reports alone |
| Audit log write fails | no record of action | write decision and log in one transaction (or outbox), alert on any gap |
| Policy differs but code assumed one rule | wrong region treatment | policy store keyed by region, tests per region |

## What is expected at each level

- **Mid:** the sync/async split, ML classifier per category, a human review queue, reports and appeals as features.
- **Senior:** perceptual hashing, funnel with thresholds mapped to actions, priority by severity and reach, audit log, regional policy, throughput and reviewer-count estimates, reach limiting as an interim action.
- **Staff+:** reasons quantitatively about precision and recall per category (including the daily false-positive count), measures true recall via sampled audits, handles LLM weaknesses (injection, inconsistency, low-resource languages), adversarial evolution, governance of hash lists and appeals, regulatory requirements, reviewer wellbeing as a system requirement, and a safe model and policy rollout process.
