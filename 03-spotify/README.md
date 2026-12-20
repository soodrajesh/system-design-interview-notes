# Design Spotify

**Source:** [Google system design interview: Design Spotify](https://www.youtube.com/watch?v=_K-eupuDVEc) · IGotAnOffer: Engineering · 42 min
**Interviewee:** Mark, ex-Google engineering manager

![architecture](architecture.png)

## Scope

- **In:** finding music and playing music from a phone app.
- **Out:** playlists, podcasts, artists pages, recommendations.
- Scale given: **1B users, 100M songs**.
  - Note: the "real Spotify ≈ 80M" figure is dated (it was ~82M in 2021). Spotify now publicly says "over 100 million tracks" and reported 713M monthly active users in Q3 2025, so the video's numbers are close to today's.

## Back-of-envelope

| Item | Estimate |
|---|---|
| Audio per song | ~5 MB (MP3 around 128 kbps). Check: 128 kbps × 3.5 min ≈ 3.4 MB, so 5 MB (≈5 min) is a slightly generous average |
| Raw audio | 100M × 5 MB ≈ **500 TB** |
| With 3× replication | **~1.5 PB** (Note: S3 already stores copies across several data centres inside the one price, so the 3× only applies to extra cross-region copies) |
| Song metadata | ~100 B-1 KB each → **10-100 GB** |
| User metadata | ~1 KB × 1B ≈ **1 TB** |

The coach's note: the missing number was traffic (songs streamed/sec), which drives web-server count and bandwidth. It did not change the high-level design, so skipping it was acceptable.

## Key decision: split storage by access pattern

| Store | Holds | Why |
|---|---|---|
| **S3 (blob store)** | MP3 files | immutable, read-mostly, half a petabyte, scales linearly |
| **RDS / MySQL** | songs, users, artists, playback position | queried (genre/artist), updated, ~TB range |

The coach pointed out the *why* should be said up front, not after being asked.

## Flows

1. **Find:** app → load balancer → web server → SQL query on the metadata DB → list of songs. Audio is never touched.
2. **Play:** app → web server → look up `audio_link` → read the ~5 MB MP3 from S3 into server memory → stream chunks to the app. Reading it fully first avoids stalls mid-stream and avoids a long-lived WebSocket to the database tier.
   - Note: in practice audio is served as ranged/segmented HTTP (or adaptive-bitrate streams) straight from the CDN/object store; web servers do not need to buffer whole files. Buffering whole files also costs memory: 10,000 concurrent plays × 5 MB = 50 GB of RAM per fleet.

## Bottleneck: a hot song

A new release from a hugely popular artist means millions of simultaneous requests for the same file, which can overload S3 and saturate web-server bandwidth.

**Multi-layer caching:**

1. **Phone**: frequently played songs stored locally.
2. **CDN (e.g. CloudFront)**: web servers keep a heat map of recent requests; once a song is hot they tell the CDN to pull it. The client then gets a redirect (or checks the CDN first) and streams from the nearest edge.
3. **Web-server memory**: whole-file reads double as a local cache; a shared cache across servers is a further option.
4. **S3**: origin of record.

## Load balancing

CPU-based balancing is the wrong default for streaming. Balance on **network bandwidth, open streams or outstanding requests**, since a server can be network-bound with idle CPU and would then cause skips.

## Global refinement

Replication is for availability *and* locality. Place replicas of regionally popular music (and its metadata) near the users who play it, so playback does not cross an ocean.

## Interview technique called out in the video

- Constrain a giant product to two use cases before drawing anything.
- If you know the product, share what you know; the interviewer will correct you.
- Draw while talking; start simple (app → LB → servers → DB) and split components out later.
- Walk a use case end to end to find bottlenecks (this is how the hot-song problem surfaced).
- Be honest about the limits of your knowledge (load balancing, CDN internals).
- Finish by tying back to requirements and thinking one dimension bigger (geo-aware placement).

## Today (2026)

- Search is typically hybrid: lexical matching plus embedding-based retrieval, with LLM-assisted query understanding (e.g. natural-language prompts such as "music for a rainy run").
- Playback uses fixed quality tiers rather than 128 kbps MP3s. Spotify documents Ogg Vorbis at 96/160/320 kbps, AAC (128/256 kbps) for web, and a Lossless tier (FLAC up to 24-bit/44.1 kHz) rolled out from late 2025. The client prefetches the next tracks.

---

## Extra depth (my additions, not from the video)

### API with concrete examples

```
GET /v1/search?q=daft+punk&type=track&limit=20&offset=0
→ {"tracks":[{"id":"t_91","title":"Get Lucky","artist":"Daft Punk","duration_s":369}], "total":412}
POST /v1/play {"track_id":"t_91","quality":"normal"}
→ {"stream_url":"https://cdn.example/a/t_91/160.ogg?sig=...&exp=1766203600","expires_in":3600}
```

The play call returns a **signed CDN URL** (a link with a signature and expiry), not bytes. The app then reads it with HTTP `Range` requests (e.g. `Range: bytes=0-262143` = first 256 KB) so playback starts after the first chunk and seeking works without downloading the file.

### Data model

| Table | Columns | Index |
|---|---|---|
| `track` | id, title, artist_id, album_id, duration_s, audio_key (per quality) | `(artist_id)`, `(album_id)` |
| `artist`, `album` | id, name, ... | name search index |
| `user` | id, plan, country | |
| `playback_position` | `(user_id, track_id)` → seconds, updated_at | written every ~10-30 s while playing |

Note: `WHERE title LIKE '%get lucky%'` cannot use a normal B-tree index and scans 100M rows. Real search uses a text index (Elasticsearch/OpenSearch or a trigram index), fed from the SQL tables.

### Worked example: the traffic number the video skipped (my assumptions)

20% of 1B users listen daily = 200M; 25 songs each = 5B plays/day ≈ **58k plays/s** (÷ 86,400), peak ~3× ≈ 175k/s. Listening time = 5B × 3.5 min = 17.5B min/day ÷ 1,440 = **~12M streams at once**. At 128 kbps that is 12M × 0.128 Mbit/s ≈ **1.6 Tbit/s** average, ~5 Tbit/s at peak. This is why audio must come from a CDN: no web-server fleet carries 5 Tbit/s.

Hot song: a big release gets, say, 1M plays in the first minute ≈ 17k reads/s of one object. S3 documents at least 5,500 GET/s per prefix (AWS pages have also listed higher figures), so one hot key can exceed it, and a CDN or pre-warming is needed, as the video says.

### Deep dives

1. **Streaming protocol.** Options: (a) progressive download of one file with Range requests (simple, what this design implies); (b) segmented streams (HLS/DASH, 2-10 s chunks) that let the player switch bitrate when the network drops. (b) costs more files per track (tiers × segments) but avoids stalls.
2. **Offline mode.** The app downloads encrypted files; a licence check is needed every ~30 days. Mention DRM (digital rights management) only briefly.
3. **Play counts and royalties.** Each play emits an event to a log (Kafka-style); a batch job aggregates per track. Count a play only after ~30 s, and make events idempotent so retries do not double-pay.
4. **Resume position.** Writing the position on every second would be 12M writes/s; write every 10-30 s plus on pause.

### Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| CDN edge down | plays in one region fail | DNS/anycast to the next edge; client retries another host |
| Metadata DB primary down | search and play lookups fail | standby promotion, read replicas, cache `track_id → audio_key` (never changes) |
| Hot release | origin overload | pre-warm CDN before release time, request coalescing at the CDN |
| Signed URL expires mid-song | playback stops | player requests a fresh URL when <5 min remain |
| Lossy network | stalls | prefetch next 1-2 tracks; lower bitrate tier |

