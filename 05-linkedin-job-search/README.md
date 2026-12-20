# Design LinkedIn (job search)

**Source:** ["Design LinkedIn" - System design mock with Senior SWE at Amazon](https://www.youtube.com/watch?v=ICu8g9auh8E) · IGotAnOffer: Engineering · 53 min
**Interviewee:** a senior software engineer at Amazon (7 years, ~2,000 interviews conducted). **Interviewer:** Mark, ex-Google EM.

![architecture](architecture.png)

## Scope

- **In:** a *job seeker* finds relevant jobs; results are personalised with AI. Back-end API only.
- **Out:** employer-side features beyond posting jobs, feed/posts/comments, chat messaging, front end.
- **Non-functional:** backend latency **< 200 ms** (so perceived < 1 s), high availability and fault tolerance, **eventual consistency** acceptable (a new job may show up in the next results page).

## Scale

- 100M daily active users, ~40% (40M) come to search for jobs, ~4 searches each → ~160M searches/day. Check: 160M ÷ 86,400 s ≈ **1.9k QPS average**; at a 5-10× peak ≈ 10-20k QPS (the candidate's arithmetic wandered between 2k and 20k; the point was "peak = several × average").
- ~10M active jobs.

## API

`GET /jobs/search` with optional filters (location, role, organisation). The user's profile is already available server-side, so filters can be omitted. Response: list of jobs (id, organisation, role, experience, skills) with a status code. Includes:

- **pagination** (popular roles return many hits). Note: Elasticsearch refuses `from + size` beyond 10,000 hits by default (`index.max_result_window`); deep pages use `search_after` (a cursor of the last hit's sort values),
- validation and exception handling,
- **authentication** by token or client id, which also enables **throttling** against abuse/denial of service.

## Architecture

| Component | Role |
|---|---|
| **API gateway** | auth, rate limiting, load balancing |
| **Search jobs service** | orchestrates: find → rank → decorate |
| **Jobs data store (DynamoDB)** | source of truth for every job (any status, all fields incl. apply link, images). Written by the employer-facing **job manager service**. Unstructured and large, so managed NoSQL |
| **Elasticsearch** | holds only **active** jobs and only **searchable tags** (job id, location, role, organisation). Synced from the jobs store; expired/deleted jobs removed. Read-heavy, so it is the scaling hot spot |
| **User profile DB** | profile and history; changes rarely |
| **Ranking service** | orders candidate ids |
| **Personalization service** | LLM/ML model producing a relevance score per job from clicks, views, applies, profile |

The interviewer asked the key clarifying question: *why two job stores?* Answer: the NoSQL store is the complete record; the search index is a small projection optimised for multi-field queries. Search first retrieves ids from Elasticsearch and then decorates them from the NoSQL store.

### Ranking

Start simple (posted date, click count, same for every user), then add personalization. Behavioural signals are weighted: *applied to this company* is stronger than *viewed*. **Fallback:** if the personalization service is down, rank by simple rules instead of failing the request.

## Performance and availability

- **Cache the user profile** (changes rarely): only the textual fields that matter (~1 KB each); ~50M users active within the 15-30 minute cache lifetime (TTL) ≈ 50M × 1 KB = **50 GB**.
- **Cache hot search keywords** (e.g. "AI") in front of Elasticsearch, still personalised afterwards. For active jobs the estimate was ~10 GB per... (stated loosely) ≈ **100 GB**.
  - Note: the unit was not clear in the summary. As a check, 10M jobs × 1 KB of tags = 10 GB; 100 GB means ~10 KB per job (e.g. job text included). Either way it fits a small cluster: Elastic suggests shards of roughly 10-50 GB, so this index is a handful of shards, and the reason to add replicas is query rate and availability, not size.
- Replicas for every store, multi-AZ.
- **Regional data stores**: different scales per geography, and compliance (e.g. GDPR data residency) keeps impact local.

## Extensions explored

- **LLM-first architecture:** gateway → search service → an in-house AI engine that already knows jobs and user activity; the same engine behind a chatbot assistant. Trained on LinkedIn's own data (in-house, not the public cloud model), with implicit feedback (clicks, applies) in a feedback loop.
- **"I'm feeling lucky" / auto-apply:** no parameters, just the user id; the AI picks and applies to the top 10 matches.

## Interview technique called out in the video

- State the approach and say you will take notes before diving in.
- Scope out a huge product (LinkedIn) to one persona and one use case, and confirm it.
- Separate back-end latency from user-perceived latency.
- Write down the API even if trivial; mention auth, pagination, throttling.
- Justify each data store with an example of what goes in it, plus its scale (read-heavy vs. write-light).
- For the refinement phase pick the components that benefit most (caches, replication) and be ready for sizing questions with actual numbers.
- If the interviewer pushes beyond the problem, brainstorm at a high level instead of getting lost in details.

## Today (2026)

- Job retrieval is commonly hybrid: Elasticsearch/OpenSearch keyword and filter matching combined with embedding (vector) retrieval of jobs and member profiles, then a learned re-ranker.
- LLMs handle natural-language queries ("remote data roles near me, no relocation") by rewriting them into structured filters, and power job-fit explanations and assistants.

---

## Extra depth (my additions, not from the video)

### API with concrete examples

```
GET /v1/jobs/search?role=data+engineer&location=Berlin&cursor=eyJzIjoxMjN9&limit=25
Authorization: Bearer <token>
→ 200 {"jobs":[{"job_id":"j_5521","org":"Acme","role":"Data Engineer","location":"Berlin","posted":"2026-12-18","score":0.91}],
       "next_cursor":"eyJzIjoxNDh9"}
→ 429 {"error":"rate_limited","retry_after_s":2}
```

Use a **cursor** (opaque token holding the last sort position), not page numbers, because new jobs arrive between requests and page numbers would repeat or skip results.

### Data model

| Store | Record |
|---|---|
| Jobs (DynamoDB) | PK `job_id`; title, description, org_id, location, salary, apply_url, status (`active`/`closed`), posted_at, expires_at |
| Search index (Elasticsearch) | document `{job_id, title, org, location (geo_point), skills[], posted_at}` for active jobs only |
| User profile | PK `user_id`; headline, skills[], titles held, location, preferences |
| Events | `(user_id, job_id, type, ts)` for view/click/apply, feeding the ranker |

### Worked example: a 200 ms backend budget

Query "data engineer, Berlin", profile cached. My assumed split: gateway + auth 10 ms, profile cache 5 ms, Elasticsearch query (top 500 candidates) 40 ms, personalization scoring of 500 ids 60 ms, batch fetch of the top 25 job records from DynamoDB 20 ms, serialization and network 20 ms = **155 ms**, leaving 45 ms headroom. Scoring only the top few hundred (not all matches) is what makes the budget work. Fallback: if scoring exceeds 80 ms, return the ES order (posted date), as the video suggests.

### Deep dives

1. **Keeping the index in sync.** Options: (a) job manager writes to both stores (fails halfway, drifts); (b) DynamoDB Streams or an outbox table feeds an indexer that upserts into Elasticsearch (recommended: one source of truth, indexer retries are idempotent); (c) periodic full rebuild as a safety net. Elasticsearch search is near real time (new documents become searchable within about a second or a few seconds), consistent with the "eventual consistency is fine" requirement.
2. **Expiry.** Jobs close or expire. Store `expires_at` and filter on it in the query, in addition to the indexer's delete, so a missed delete never shows a dead job.
3. **Two-stage ranking.** Retrieval (cheap, recall-focused) then ranking (expensive, precision-focused). Features: title match, skills overlap, distance, recency, past applies. Add a diversity rule so one employer does not fill page 1.
4. **Cache key.** Cache `(normalized query, filters)`, not user id, then personalise after. Hot keys like "software engineer" are shared by thousands of users.
5. **Reposts and duplicates.** The same job posted by two recruiters should collapse (hash of org + title + location).

### Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Elasticsearch node lost | fewer replicas | replicas on other AZs; queries keep working |
| Indexer lags | new jobs invisible, closed jobs visible | alert on lag; query-time `expires_at` filter |
| Personalization down | generic ranking | fallback rules (already in the design) |
| Profile cache miss storm after restart | DB overload | stagger TTLs (jitter), warm cache, request coalescing |
| DynamoDB throttled on decorate | slow pages | batch get of 25 ids; cache hot job records |
| Abusive scraper | load, data theft | per-token rate limits at the gateway |

