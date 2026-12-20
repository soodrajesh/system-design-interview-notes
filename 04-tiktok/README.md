# Design TikTok

**Source:** [Google system design interview: Design TikTok](https://www.youtube.com/watch?v=NHqdG-aZxOk) · IGotAnOffer: Engineering · 1 h 09 min
**Interviewee:** Mark, ex-Google (and Uber) engineering manager

![architecture](architecture.png)

## Scope

- **In:** the distributed back end for **video upload** and **streaming/consumption**, including the personalised "For You" feed at a high level.
- **Out:** the mobile app and creation tools (filters, duets, trimming), sign-up / sign-in.
- **Scale:** 1B users in ~150 countries, 1B video views/day, 10B videos uploaded per year.
  - Note: 1B views/day is inconsistent with ~1 hour/day in app at ~10 s per video (~360 views/user/day, so ~100s of billions of views/day). The egress and CDN numbers below are therefore a lower bound.
- **Success metric:** *time in app* (assumed ~1 hour/day). Mark noted a possible future tweak to avoid maximising it during work/school hours.
- **Assumed video:** vertical 1080×1920, ~10 s average, ~**1 MB**.
  - Note: 1 MB over 10 s is 0.8 Mbit/s, low for 1080p. Phone uploads are usually ~3-6 Mbit/s, i.e. 4-7 MB per 10 s clip. At 5 MB the raw storage is ~50 PB/yr and ~500 PB/yr after replication/encodings, and ingress ~40 Gbps at 1k uploads/s. The design does not change; the numbers are 5× larger.
  - Note: public estimates put TikTok at roughly 1.9B monthly users with ~55-95 min/day per user (sources vary and are secondary), so "1B users, ~1 hour/day" is reasonable, while "1B views/day" is the number that is too low.

## Capacity maths

| Quantity | Calculation | Result |
|---|---|---|
| Uploads | 10B/yr ÷ 365 | ~30M/day ≈ **300/s**, ~1k/s peak |
| Ingress | 1k/s × ~10 Mbit | ≈ **10 Gbps** (a single modern NIC) |
| Raw storage | 10B × 1 MB | **10 PB/yr** |
| With replication + per-device encodings (×10) | | **~100 PB/yr** |
| Metadata | 10B × ~1 KB | **~10 TB** |
| Views | 1B/day ÷ 100k s | **~10k/s**, ≈ **100 Gbps** egress (10k × 1 MB × 8 = 80 Gbps) |
| User profiles | 1B × ~10 KB | ~10 TB |

Conclusion: storage volume, not request rate, drives the choices; blobs point at object storage. The coach's note: finish the storage maths (user data) before switching to traffic.

## Storage choices

| Data | Store | Reason |
|---|---|---|
| Video files | **S3-style blob storage** | objects of ~1 MB, huge volume; replicate regionally; **tier old videos to cold storage** (video lifespan is mostly weeks/months) |
| Video metadata (id, URL, creator, created_at, likes, duration, algorithm features) | **NoSQL key-value (DynamoDB)** | ~10 TB, no relational joins between videos |
| User data (profile, following ids, watch history, uploaded video ids, time-in-app, ML profile) | **SQL (RDS / Cloud Spanner)** | social graph links users across regions, so avoid hard-partitioning into separate DBs. ~1 TB fits, but flagged as a future bottleneck
  - Note: the capacity table above gives 1B × ~10 KB ≈ 10 TB for profiles, so "~1 TB" is inconsistent; at 10 TB a single relational DB is a real bottleneck. |

Mark's stated bias: pick hosted services first because engineer time is the expensive resource, and revisit self-hosting once the scale makes it worth it.

## Services

- **Upload service** and **app (content) service** are separate microservices behind a load balancer.
- **Upload flow:** app → upload service → blob storage (+ optional async re-encodes per device, each with its own URL) → write the metadata row.
- **Streaming flow:** app → app service → **"For You" generator** → list of video ids → app service looks up metadata/URLs → returns the small structured payload → the app fetches each video **directly from the CDN**, which falls back to blob storage on a miss.

## The "For You" generator

- Too many variables for hand-written rules, so ML ranking (neural-network style); trained offline on features extracted from every video, then matched to a per-user profile at request time.
- Per-user features: following graph, content/language preferences, history. Per-video features: length, content, location, language.
- **Exclusion profile / guardrails**: ML updates are asynchronous and slow, but "don't show me this user" must take effect immediately. Apply simple deterministic filtering in the app service or generator on top of the ML output.

## Bottlenecks and enhancements

- **User table size** in one database: partition the largest regions if needed.
- **Real-time generator latency**: the app **reads ahead** (requests the next 10-20 videos in the background) so scrolling never waits. Longer term, move part of the model onto the phone (it has GPU headroom), offloading cloud compute. The coach singled this out as a strong idea.
- **Regions**: place data near users; CDN caches naturally become region-specific. Whether to explicitly partition by region/language was left open.
- **Cost**: once the architecture stabilises, replace expensive managed pieces (DynamoDB / RDS) with self-hosted ones if engineering time is now cheaper.
- A "surprise" injection (occasional out-of-interest video, still passing the exclusion filter) was offered as a product enhancement. The coach noted that for an IC role a *system* enhancement would be preferable.

## Interview technique called out in the video

- Narrow scope by asking, and confirm each cut with the interviewer.
- Know your drawing tool; arrows are optional if you narrate the flow.
- If the design touches something outside your expertise (ML here), include it simplified and say so openly instead of skipping it.
- Match depth to the level: engineering-manager answers can weigh cost trade-offs, IC answers need more technical depth.

## Today (2026)

- Recommenders are commonly two-stage: embedding-based candidate retrieval (two-tower models + ANN/vector search over video and user embeddings), then a heavier learned ranker, rather than one monolithic model.
- Video understanding (multimodal embeddings, LLM-generated captions/tags) feeds the per-video features and content moderation at upload time.

---

## Extra depth (my additions, not from the video)

### API with concrete examples

```
POST /v1/videos            {"size":1048576,"duration_s":10,"caption":"hi"}
→ {"video_id":"v_881","upload_url":"https://blob.../raw/v_881?sig=...","status":"uploading"}
POST /v1/videos/v_881/complete → {"status":"processing"}   (becomes "live" after encoding + moderation)
GET  /v1/feed?cursor=c_55&count=10
→ {"items":[{"video_id":"v_12","creator":"u_3","likes":981,"urls":{"720p":"https://cdn/.../v_12_720.mp4"}}],"next_cursor":"c_65"}
POST /v1/videos/v_12/events {"type":"watch","watch_ms":8200,"liked":false}
```

The **events** call matters most: watch time and skips are the training signal for the ranker, and "time in app" is the success metric.

### Data model

| Store | Key | Notes |
|---|---|---|
| Video metadata (DynamoDB) | `video_id` | creator, URLs per rendition, duration, status, features. Like counts live elsewhere |
| User (SQL) | `user_id` | profile; follows as `(follower_id, followee_id)` with indexes both ways |
| Seen/watch history | `(user_id, ts)` | wide-column/KV store; grows fastest, append-only |
| Counters | `video_id` → likes, views | sharded counters: one hot video must not be one hot row |

### Worked example: encoding load (my assumptions)

Peak 1k uploads/s, each re-encoded to 3 renditions = **3k jobs/s**. If encoding a 10 s clip takes ~5 CPU-seconds (a rough figure; depends on codec and hardware), that needs ~**15k cores** at peak. So encoding is a queue plus an autoscaled worker pool, not part of the upload request. The creator sees "processing" for a few seconds.

Read-ahead cost: 360 views/user/day ÷ 10 videos per call = 36 feed calls per user per day. For 1B users that is 36B calls/day ≈ **420k feed calls/s** on average, 40× the 10k/s implied by 1B views/day. This is the clearest consequence of the inconsistent view count above.

### Deep dives

1. **Upload pipeline.** Direct-to-blob upload with a signed URL (as in 01), then an event → queue → workers: virus/moderation scan, transcode to 3 renditions, thumbnails, write metadata, flip `status=live`. Each step must be idempotent so a retry never creates two videos.
2. **Feed: candidates then ranking.** Cheap retrieval picks ~1,000 candidates (followed creators, similar-interest embeddings, trending in region); the ML ranker scores them; filters remove already-seen, blocked and unsafe videos. "Already seen" per user is a Bloom filter (a compact set that can say "maybe seen" but never wrongly "not seen") or a recent-history set.
3. **New video cold start.** A new video has no signals. Show it to a small test audience (say 300 users), measure watch-through, then widen. The video's "surprise" injection is the same idea.
4. **CDN cost.** Egress dominates cost. Long-tail videos (few views) are not worth edge caching; popular ones are. Tiering and per-region caches follow the same split.

### Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Ranker slow or down | empty or stale feed | fall back to cached/trending list per region, serve pre-fetched batch |
| Encoder backlog | uploads stuck in "processing" | autoscale on queue age; publish the highest rendition first |
| Blocked user still shown | trust failure | deterministic filter after ML, checked at serve time |
| CDN miss storm for a viral clip | origin overload | request coalescing, pre-push to edges when views/min cross a threshold |
| Counter hot row | throttled writes | sharded counters, flush totals periodically |

