# Design a proximity service (Yelp / nearby drivers)

**Source:** none. Written from general design knowledge, not summarised from a video or article, so treat it as one reasonable answer. Listed in [ROADMAP.md](../ROADMAP.md) as priority 6. The per-city sharding in [Uber](../07-uber/) is the moving-object half of this problem.

![architecture](architecture.png)

## Scope

- **In:**
  1. Search places (restaurants, shops) within a radius of a location, with filters (category, open now, rating).
  2. View a place's details.
  3. Business owners add, edit or remove a place.
  4. Moving objects: drivers or couriers report their position and riders find the nearest ones.
- **Out:** reviews, routing and ETA, maps rendering, ad ranking.
- **Non-functional:** search p99 under ~100 ms; high availability for reads; a new or edited place can take minutes to appear; a driver position must be seconds-fresh; reads far outnumber writes for places, the opposite for drivers.

## Entities

Business (id, name, lat, lng, category, hours, rating), GeoCell (a geohash or S2/H3 cell id → business ids), Driver (id, lat, lng, status, last_seen).

## Estimates

| Item | Math | Result |
|---|---|---|
| Places | 100M × ~1 KB | ~100 GB, fits on one large machine and replicates everywhere |
| Place search | 100M DAU × 5 searches ÷ 86,400 s ≈ 5.8k/s average, ×5 peak | ~30k/s reads |
| Geo index size | 100M entries × (id 8 B + cell ~8 B + overhead) | a few GB, can live in memory |
| Driver updates | 1M drivers online, one update per 5 s | 200k writes/s |
| Driver index size | 1M × ~50 B | ~50 MB, trivial. The **write rate** is the problem, not the size |

Conclusion: places are a **read-heavy, small-data** problem (cache and replicate). Drivers are a **write-heavy, tiny-data** problem (keep only the latest position in memory, shard by region). One design cannot serve both well, which is why the diagram has two lanes.

## API

```
GET /v1/places/nearby?lat=37.7749&lng=-122.4194&radius_m=1500&category=coffee&open_now=true&limit=20&cursor=...
→ 200 {"places":[{"id":"b_42","name":"Blue Bottle","distance_m":310,"rating":4.6}], "next_cursor":"..."}

GET  /v1/places/b_42                       # details, cached
POST /v1/places   {name, lat, lng, category, hours}      # owners
PUT  /v1/drivers/d_7/location {lat, lng, heading, ts}    # every ~5 s (or over a WebSocket)
GET  /v1/drivers/nearby?lat=..&lng=..&radius_m=2000&limit=10
```

## Why a plain SQL query fails

`WHERE sqrt((lat-?)^2 + (lng-?)^2) < r` cannot use a B-tree index, so it scans 100M rows. An index on `lat` and one on `lng` separately does not help much: a latitude band across the whole world is still millions of rows and must be intersected with a longitude band. We need a **single index that keeps nearby points close together**. That is what geohash, quadtrees and S2/H3 provide.

## The three index options

| Option | How it works | Good | Bad |
|---|---|---|---|
| **Geohash** | interleaves lat/lng bits into a base-32 string; longer shared prefix = closer (mostly) | works in any DB or Redis (prefix match on a string), trivial to shard by prefix | cell shape varies with latitude; neighbours across a cell edge can have totally different prefixes |
| **Quadtree** | recursively splits the map into 4 until a cell has ≤ N places | adapts to density: small cells downtown, big ones at sea | a stateful in-memory structure you must build, rebuild and replicate; updates need care |
| **S2 / H3** | hierarchical cell ids on a sphere (S2: squares, H3: hexagons) | near-uniform cells, clean neighbour lookup, handles poles and the antimeridian | needs a library; slightly harder to explain. S2 cell areas vary by up to ~2x across the globe, and H3 has 12 pentagon cells per resolution, so neither is perfectly uniform |

Common interview answer: **geohash for simplicity, quadtree if the interviewer pushes on uneven density**, and mention S2/H3 as what production systems often use. State the choice and why.

## How a geohash search works (worked example)

Geohash precision sets cell size (approximate, at the equator; east-west width shrinks with latitude, e.g. a 5-character cell in San Francisco is ~3.9 km wide, not 4.9 km):

| Characters | Cell size |
|---|---|
| 4 | ~39 km × 20 km |
| 5 | ~5 km × 5 km |
| 6 | ~1.2 km × 0.6 km |
| 7 | ~150 m × 150 m |

Search: "coffee within 1.5 km of 37.7749, -122.4194" (central San Francisco).

1. Pick the precision whose cell is at least as large as the radius: 1.5 km → 5 characters (~5 km).
2. Compute the cell for the point (it starts `9q8yy`).
3. Compute the **8 neighbour cells**. Needed because the user may stand next to a cell edge, and places a few metres away across it would have a different prefix. This is the classic boundary bug.
4. Look up `cell → business ids` for those 9 cells (cached in Redis, or a DB index on the `geohash5` column).
5. For each candidate compute the exact distance (haversine), drop anything beyond 1.5 km.
6. Apply filters (category, open now), sort by distance or rating, return a page.

If fewer than N results come back (rural area), **expand**: drop to a shorter prefix (bigger cells) and repeat. If a cell holds thousands of places (Manhattan), use a longer prefix (finer cells) or a quadtree.

## Storage design

- **Business table** (SQL or document store), source of truth: `business_id, name, lat, lng, geohash7, category, hours, ...` with an index on `geohash7` (a prefix `LIKE '9q8yy%'` uses it; in Postgres that needs a `text_pattern_ops` index or the C collation).
- **Geo index** (derived): `geohash5 → [business ids]` in Redis or in memory, rebuilt from the table. Because places change rarely, rebuilding periodically (or on a change event) is fine, and a new place appearing after a minute is acceptable.
- **Details cache** keyed by id (CDN or Redis) so the search call returns ids and the client or a thin layer fetches details.
- **Scaling:** at ~100 GB the whole thing fits on one node, so scale **reads with replicas**, not sharding. Shard (by geohash prefix or region) only for write volume or if data grows far beyond this. Beware of sharding by *business id*: a nearby query would then scatter to every shard.

## Moving objects (drivers, couriers)

The place index is the wrong tool: re-indexing 200k position updates per second is wasteful and queries need the *latest* position only.

- Drivers send a position every ~5 s (HTTP, or a persistent WebSocket/UDP to save connection overhead).
- A location service writes **only the latest position** to an in-memory geo index: Redis `GEOADD drivers:{region} lng lat d_7`, queried with `GEOSEARCH ... BYRADIUS 2 km ASC COUNT 10`.
- **One Redis instance handles on the order of 100k simple ops/s** (a commonly quoted figure; measure it), so 200k writes/s needs several shards. Shard by **region or city** (like Uber), which keeps a nearby query on one shard. A single geo key lives on one shard and is processed by one thread, so a huge city (say 100k drivers, 20k writes/s) is fine, but a megacity needs sub-region keys such as `drivers:{geohash4}`, and a query near a boundary must then ask the neighbouring keys too. Redis GEO only accepts latitudes within about ±85.05 degrees (Web Mercator), which is fine for drivers. Use `GEOSEARCH` (Redis 6.2+); `GEORADIUS` is deprecated.
- **Out-of-order updates:** a delayed packet must not overwrite a newer position, so keep the device timestamp and ignore older ones (a small Lua check or a per-driver sequence number).
- **Stale drivers:** a Redis key expires as a whole, not per member, so a driver who goes offline stays in the set. Options: a key per region *and* time bucket that expires as a whole; or store `last_seen` and ignore/sweep members older than 30 s; or a sorted set scored by last-seen alongside the geo set.
- **History** (for trip replay, analytics) goes through a log (Kafka) to cold storage, not into the hot index.
- Optional: the client sends a position only when it moved more than ~20 m or the heading changed, cutting writes.

## Deep dives

1. **Hot cells:** a stadium or city centre cell has far more traffic and entries. Cache the cell's result, use finer cells there, and replicate hot shards.
2. **Filters like "open now" and rating:** applied after the geo lookup (cheap on a few hundred candidates). "Open now" must use the place's local time zone and daylight-saving rules, and handle hours that cross midnight, so store hours with a time-zone name. If filters are very selective, an Elasticsearch/OpenSearch index with `geo_distance` plus filters does both in one query at the price of another cluster to keep in sync.
3. **Ranking:** pure distance is rarely right; blend distance, rating, popularity and personalisation, after retrieving a few hundred candidates.
4. **Edge cases:** the antimeridian (longitude ±180) and the poles break naive cell math; S2/H3 handle them, geohash libraries need care. Mention you would use a library.
5. **Consistency:** place edits are eventually consistent (minutes); driver positions are AP and approximate; matching a rider to a driver is a separate strongly-consistent step (see Uber).
6. **Privacy:** return rounded locations for users, and rate-limit nearby-driver queries so the API cannot be used to track people.

## Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Geo cache node dies | slower search | replicas, rebuild from the business table |
| Location shard dies | drivers in that region invisible | replica per shard; clients re-send within 5 s so state self-heals |
| Burst after an outage | thundering herd on the DB | cache with jitter on TTL, request coalescing |
| Search at a cell border | missed results | always include the 8 neighbours |
| Out-of-order or duplicate driver updates | driver jumps backwards on the map | compare timestamps, keep the newest |
| One geo key for a megacity gets too hot | slow writes and searches there | split into sub-region keys, query neighbours |
| GPS noise or spoofed locations | drivers appear in the wrong place or fake supply | drop impossible jumps (speed check), smooth positions, flag outliers |
| Business moved or closed but index not rebuilt | users sent to a closed place | change events update the cell index; show last-verified date |
| Rider queries scraped to track drivers | privacy breach | rate-limit, coarsen returned positions, no driver ids in results |

## What is expected at each level

- **Mid:** explains why a naive lat/lng query is slow and uses geohash or a grid.
- **Senior:** neighbour cells, precision choice, caching, separates static places from moving drivers, sizes the write rate.
- **Staff+:** quadtree vs S2/H3 trade-offs, hot-cell handling, shard keys that keep queries local, freshness and privacy concerns.
