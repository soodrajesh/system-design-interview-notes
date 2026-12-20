# Design Google Drive / Dropbox

**Source:** [Design file-sharing system like Google Drive / Dropbox](https://www.youtube.com/watch?v=4_qu1F9BXow) · IGotAnOffer: Engineering · 48 min
**Interviewee:** Alex, ex-Shopify engineering manager (10 years)

![architecture](architecture.png)

## Scope

| | |
|---|---|
| **In** | upload, download, sync across devices, change notifications |
| **Out** | previews/thumbnails, in-app editing, sharing links, version history/restore |
| **Clients** | mobile, web, desktop |
| **Non-functional** | simplicity, trust (never lose data), high availability, fast, low bandwidth |

## Back-of-envelope numbers

- 100M signed-up users, 1M DAU, 1 file/day each, 5 MB average, 10 GB max file, 15 GB quota per user.
- Storage ≈ 100M × 15 GB, said in the video as **1.5 PB** worst case.
  - Note: the arithmetic is off by 1000×. 100M × 15 GB = 1.5 × 10⁹ GB = **1.5 EB** (EB = exabyte, 1,000 PB). Real usage is far lower since few users fill their quota. A better estimate is new data: 1M uploads/day × 5 MB × 365 ≈ **1.8 PB/year**, still PB-scale, which only strengthens the case for S3.
- ~1M uploads/day ≈ **11 QPS**, peak ≈ 20 QPS. Traffic ≈ 5 TB/day.
- Takeaway: nothing exotic. The design is driven by *file size and trust*, not request rate.

## API

| Endpoint | Behaviour |
|---|---|
| `POST /upload` | Resumable (S3 multipart). Returns a pre-signed URL; the client sends bytes straight to S3. |
| `GET /download/{file_id}` | Returns a **redirect** to a temporary signed URL, so API servers never stream file bytes. |
| `GET /revisions/{file_id}` | List of changes + timestamps so a long-offline client can reconcile. |

## Components and why

- **Client does the heavy lifting**: talks to S3 directly, handles login/credentials, **compresses** (spends cheap local CPU instead of expensive bandwidth; tunable per device, e.g. battery on phones) and can **encrypt client-side**.
- **Load balancer + stateless API servers**: application logic only; scale horizontally.
- **S3** for blobs: resumable multipart uploads, signed temporary URLs, built-in versioning, familiar to every engineer (no training cost).
- **MySQL on RDS** for metadata: consistency over availability (CAP), simple, widely known.
- **Pub/sub (SNS)**: API publishes a change; other devices of that user get a notification and then pull.
  - Note: "a topic per user" does not scale on SNS. The default quota is 100,000 standard topics per account (raisable), far below 100M users. Real systems keep one persistent connection per device (WebSocket or long poll) or use mobile push, and route by user id. See deep dive 1 below.

### Schema

| Table | Fields |
|---|---|
| `user` | id (**bigint**, avoids the "YouTube integer overflow" problem), email, password_hash, last_sign_in |
| `file` | id, path, file_hash, owner_id, is_folder, created/updated |
| `file_version` | id, file_id, version |
| `device` | id, user_id (needed to know *which* device is out of sync) |

## Flows

1. **Upload:** client → LB → API → pre-signed URL → client uploads to S3 → client confirms → API writes metadata → API publishes to pub/sub.
2. **Sync/download:** pub/sub notifies other devices → device calls the API → gets a redirect → downloads from CDN/S3.

## Deep-dive improvements discussed

- **Regionalise**: treat everything except S3/CDN as a box that can be duplicated per region. Gives lower latency and a failover target; S3 and CDN are already global.
- **S3 key prefixes**: S3 partitions hot prefixes in the background and can throw errors while it does. Put a short random string before the user id to spread keys.
  - Note: dated. Since 2018 S3 scales automatically to at least 3,500 writes/s and 5,500 reads/s *per prefix* (a prefix is the key path before the object name; AWS pages have also listed higher read figures, so check the current docs). At ~20 uploads/s this limit is irrelevant, so random prefixes are rarely needed now.
- **CDN in front of S3** for read-heavy and shared files; cheaper and regionally faster.
- **Versioning**: S3 offers it almost for free, so a paid "restore old versions" tier is cheap to add.
- **Database HA**: primary + standby + read replicas; separate read path (replicas + metadata service + CDN) from the write path since read traffic dominates.
- **Folders**: add an `is_folder` flag; a path alone is ambiguous.
- **Compression** only helps compressible data (documents, text). JPEG, MP4 and ZIP are already compressed, so skip it for them to save phone battery.
- **Conflicts**: two devices upload the same filename at once. Never drop either; keep both, with a timestamp suffix on the loser.

## Interview technique called out in the video

- Do not stall on requirements. Of ten numbers you could ask, only two or three shape the design (DAU, files/day, file size). Ask "anything else before I move on?" and let the interviewer steer.
- Start with the simplest end-to-end flow (client → LB → API → storage) and let that flow dictate the next component.
- Justify every component (e.g. "S3 because it's common, supports multipart and signed URLs").
- Start the deep dive around minute 15.
- It is fine to say "I haven't used X, my understanding is Y." Over-claiming hurts more.
- Wrapping boxes in a "region" is a cheap way to show scalability without redrawing the diagram.

---

## Extra depth (my additions, not from the video)

### API with concrete examples

```
POST /upload            {"path":"/docs/plan.pdf","size":104857600,"file_hash":"sha256:9f2c..."}
→ 200 {"upload_id":"u_77","part_size":10485760,"parts":[{"n":1,"url":"https://bucket.s3.../plan.pdf?partNumber=1&X-Amz-Expires=900&..."}, ...]}
(client PUTs each part to its URL, keeps each part's ETag)
POST /upload/u_77/complete {"etags":["a1..","b2.."]}   → 200 {"file_id":"f_12","version":4}
GET  /changes?cursor=8812  → {"changes":[{"file_id":"f_12","version":4,"op":"update"}],"cursor":8813}
```

Pre-signed URL = a normal S3 URL with a signature and an expiry (here 15 min), so the client needs no AWS credentials. S3 multipart limits (checked against AWS docs): 5 MiB minimum part (except the last), at most **10,000 parts**, so the 10 GB cap in the video needs parts of at least ~1 MB; AWS now documents a far larger maximum object than the old 5 TiB.

### Data model: add blocks (what Dropbox does)

Dropbox's engineering blog says files are cut into **4 MB blocks**, each hashed with SHA-256; a file is an ordered list of hashes (a "blocklist"). Add tables: `block(hash PK, s3_key, refcount)` and `file_version(file_id, version, block_hashes[])`.

**Worked example.** A user edits one paragraph of a 100 MB file. It has 25 blocks; only 1 changes. The client hashes all 25, asks the server "which of these do you lack?", and uploads **4 MB instead of 100 MB** (96% less). If another user already stored an identical block, even that upload is skipped (dedupe). Trade-off: cross-user dedupe can leak whether someone else holds a file (hash probing), so many services dedupe only inside one account.

Upload time check: 10 GB at 10 Mbit/s = 80,000 Mbit ÷ 10 = 8,000 s ≈ **2.2 hours**. That is why resumable parts matter: a dropped connection loses one 10 MB part (~1 s), not the whole file.

### Deep dive 1: how do other devices find out?

| Option | How | Good | Bad |
|---|---|---|---|
| Topic per user (video) | SNS/pub-sub topic per user | simple to explain | topic quota; 100M topics |
| Persistent connection | device holds WebSocket to a gateway; server pushes "cursor moved" | instant, cheap per event | many open connections (1M DAU is fine; 100M needs a gateway fleet) |
| Polling `GET /changes?cursor=` | every 30-60 s | trivial, stateless | up to a minute stale, wasted calls |

Best answer: push a tiny "something changed" hint, then the device pulls `/changes` with its **cursor** (last change id it saw). The cursor makes lost hints harmless, since the next pull catches up. This also fixes the long-offline device: it just asks from its old cursor.

### Deep dive 2: conflicts and failure modes

Conflict example: laptop and phone both edit `plan.pdf` from version 4 offline. The first upload becomes version 5. The second sends `base_version=4`, the server sees 5 exists, and stores it as `plan (conflicted copy, Alice phone, 2026-12-20).pdf`. Nothing is overwritten.

| What breaks | Effect | Mitigation |
|---|---|---|
| Client dies mid-upload | half-uploaded parts cost money | resume with `upload_id`; S3 lifecycle rule aborts incomplete multipart uploads after N days |
| Upload finished but `complete` call lost | S3 has bytes, DB has no row | client retries `complete` (idempotent by `upload_id`); a sweeper deletes orphans |
| DB primary fails | writes pause | promote standby (seconds); reads continue on replicas |
| Pub/sub hint lost | device stale | periodic cursor pull every few minutes |
| Replica lag | device pulls but sees old metadata | read the change feed from the primary, or retry until version matches |
| Shared file deleted while a signed URL is live | URL still works until expiry | short expiry (minutes), re-check permission on each `GET /download` |

