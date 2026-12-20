# Design YouTube

**Source:** [FAANG system design interview: Design YouTube (with FAANG Senior SWE)](https://www.youtube.com/watch?v=hqa2sfoGRlI) · IGotAnOffer: Engineering · 46 min
**Interviewee:** Ravi, senior software engineer at a FAANG company, ~11 years in distributed systems and backends. Interviewer: Tom.

![architecture](architecture.png)

## Scope

- **In:** upload video, watch video, search video.
- **Out:** likes, dislikes, comments.
- **Non-functional:** high availability, scalability (demand spikes on viral videos), **reliability** (an uploaded video must stay intact), **low latency / no buffering**. He kept referring back to these.

## Estimates

| | |
|---|---|
| Users | 2B total, **500M daily active** |
| Views | 500M × 5 videos/day = **2.5B views/day**, a read-heavy system |
| Uploads | 100M creators × 2 videos = **200M uploads/day** |
| Storage | 200M × ~100 MB = **~20 PB/day** (20,000 TB). Hence blob storage and compression. Note: 100M creators uploading twice a day is far above reality (YouTube receives on the order of hundreds of hours of video per minute); at this assumed rate 20 PB/day is ~7 EB/year, so treat it as a deliberately extreme upper bound. Cross-check: YouTube has stated ~500 hours of video uploaded per minute (≈720,000 hours/day). At an assumed 1-4 GB per hour of raw upload that is roughly 1-3 PB/day, about 10x below the 20 PB/day above |

The coach's remark: tie the numbers to the design choices explicitly (e.g. blob storage *because* of media volume), and aim to spend about 5 minutes on clarification.

## API

- **Upload:** `user_id`, `video_id`, `title`, plus optional tags/location; returns 200 on success or an error.
- **Watch:** `user_id`, `video_id`, `offset` (resume point for chunked playback), `resolution`; returns the **video chunks**.
- (The coach noted the API could have been discussed straight after the estimates.)

## Architecture

**Front door:** API gateway (authN/Z, routing) plus load balancer (distribution, health checks). Order between them is a subjective choice.

### Storage choices

| Data | Store | Why |
|---|---|---|
| Raw and transcoded video | **Blob storage (S3-style)** | media/static content, no hierarchy, very reliable, supports parallel/multipart upload |
| Metadata (video id, title, user id, location, tags; user table with name, email, address) | **SQL** | fixed schema, not changing often. The coach suggests also naming NoSQL as the alternative and when it would win |

### Upload and transcoding

1. The upload service records user id, size and device details.
2. The **raw** video goes straight to blob storage first (durability).
3. A **queue** smooths bursts so users are not blocked; **transcoder** workers pick up the raw file. Multi-step transcoding uses further queues, one per step, and worker nodes.
4. **Transcoded** variants (formats, resolutions, device types) go to a second blob store. Also **chunking** (video split into pieces, enabling resume at an offset) and compression.

### Watch

1. The watch service captures device metadata (screen size, resolution, bandwidth) and selects the rendition.
2. A **CDN** brings content close to the user. A **video controller** decides whether the video is popular and, using a key-value map from user location to nearest CDN, routes to it.
3. On a CDN miss, fetch from the transcoded blob store and populate the CDN.
4. **Replication / leader-follower CDNs:** one CDN acts as source of truth, others copy from it, so watch traffic can be spread. Note: real CDNs are usually tiered (edge cache, then a regional or "origin shield" cache, then the origin store); the shield merges many edge misses into one origin fetch, which is the practical form of this idea.

### Varying network conditions

Use **adaptive bitrate streaming** (MPEG-DASH-style protocols; he was candid he is not sure of specifics): monitor the user's bandwidth continuously and pick the best resolution so a slow connection never receives 4K.

Note: in DASH and HLS the *player* makes this decision, not the server. The video is cut into short segments (typically 2-10 s) at each quality level, a manifest file lists them, and the player requests the next segment at whatever quality its measured download speed allows. The servers and CDN just serve static files, which is what makes CDN caching so effective.

### Multiple device formats

The API gateway forwards by device, and the **transcoder** produces all needed formats ahead of time.

### Search

- On upload, **extract keywords** from metadata (title, channel name, description, tags), stored as JSON.
- A **key-value store** (Redis or DynamoDB) maps `keyword → [video ids]`; rank by how often each keyword is searched.
- **Fuzzy search** handles misspellings (like Google's "did you mean"). Note: a keyword-to-ids map is a simplified inverted index. Production search uses a search engine (Elasticsearch/Lucene-style) that scores relevance (term match, recency, quality), not only how often a keyword is searched.
- A **queue enables lazy loading**: return the first 10 results immediately and stream the rest in the background as the user scrolls.

## Scalability and availability

Load balancing, queues, replicas of services, read replicas, multiple CDNs, and cross-region replication of CDN content.

## Coach feedback noted in the video

- Keep clarifications focused on functional and non-functional requirements; rule items out of scope after checking with the interviewer.
- Do approximations only; check in with the interviewer; focus on storage and network bandwidth.
- A simple high-level diagram is fine, but add the data stores; discuss API endpoints either right after the estimates or later.
- When you choose a technology, mention the alternative (SQL vs NoSQL) and where it would fit better.
- Respond to the interviewer's probing questions without losing the thread; the replication story (leader/follower, queues) was called out as good.

## Today (2026)

- Delivery codecs have moved on: AV1 (and HEVC/VP9) renditions are now standard in the transcoding ladder alongside H.264, usually with per-title encoding, trading heavy transcode compute for lower storage and bandwidth. ABR is usually DASH or HLS over CDN-cached segments.
- Search and recommendations are embedding-based (semantic retrieval plus learned ranking), not just a keyword to video-id map.

## Extra depth (my additions, not from the video)

### API examples

```
POST /v1/videos {title, description, tags, size_bytes}   -> 201 {video_id:"v_42", upload_urls:[{part:1,url:"https://blob.../p1?sig=..."}, ...]}
PUT  <upload_url>  (each part, ~8-64 MB, retried independently)
POST /v1/videos/v_42/complete {etags:[...]}               -> 202 {status:"processing"}
GET  /v1/videos/v_42/manifest.mpd                         -> manifest listing every quality and segment URL
GET  /v1/search?q=cats&cursor=...                         -> 200 {results:[{video_id,title,thumb}], next_cursor}
```

The client uploads parts **directly** to blob storage using short-lived signed URLs, so the huge bytes never pass through the API servers. Part-level retry is what makes a 2 GB upload on a bad connection survivable.

### Worked numbers (illustrative, my assumptions)

**Transcoding one 1-hour 1080p upload** (typical H.264 bitrates, rounded):

| Rendition | Bitrate | Size for 1 h |
|---|---|---|
| 1080p | 5 Mbps | 2.25 GB |
| 720p | 2.5 Mbps | 1.1 GB |
| 480p / 360p / 240p / 144p | 1 / 0.6 / 0.3 / 0.15 Mbps | 0.45 / 0.27 / 0.14 / 0.07 GB |

Total about **4.3 GB** of renditions (1 hour x 3,600 s x 9.55 Mbps / 8). With 4-second segments that is 900 segments x 6 renditions = **5,400 objects** per video. Transcoding is parallel by segment, so a 1-hour video can finish in minutes rather than hours.

**Egress (the number that dominates):** 2.5B views/day x 5 min x 2.5 Mbps = 2.5B x 300 s x 312 KB/s = **~230 PB/day, about 2.7 TB/s** (~22 Tbps) on average. Compare to storage of ~20 PB/day: delivery bandwidth is 10x larger, which is why the CDN is the centre of the design and why a high cache hit rate (popular videos) matters more than the origin's speed. Long-tail videos nobody watches should live on cheap cold storage.

### Pipeline correctness

- **Upload state machine:** `uploading -> processing -> ready -> (failed | removed)`. Show the video only when `ready`.
- **Retries:** transcoding steps are idempotent (same input segment gives the same output key), so a crashed worker's job can simply run again.
- **Poison videos:** corrupt files go to a dead-letter queue after N tries; the creator sees an error.
- **Deduplication:** hash the file to catch identical re-uploads; separate content checks (copyright matching, abuse screening) run before publishing.
- **View counts:** do not update a SQL row per view. Count in a stream (Kafka to an aggregator) and write totals periodically; the count may lag by seconds or minutes.

### Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Transcoder backlog after an upload spike | videos stay "processing" | autoscale workers on queue depth; transcode the lowest renditions first so the video can go live early |
| CDN edge down | buffering for that region | DNS/anycast steers to the next edge; multiple CDNs |
| Viral video, cold cache | origin overload | origin shield, request coalescing, pre-warm edges for videos trending in the first minutes |
| Blob store region loss | videos unavailable | cross-region replication of originals (11-nines durability is per-object design, not a backup) |
| Metadata DB failure | cannot start playback | replicas and failover; cache hot video metadata |

### What is expected at each level

- **Mid:** upload, blob storage, CDN for delivery, simple search.
- **Senior:** transcoding pipeline, ABR, estimates tied to design choices (egress), CDN miss path.
- **Staff+:** segment-level parallel transcoding, tiered storage by popularity, origin shielding, cost modelling, view-count pipeline, abuse and copyright checks.
