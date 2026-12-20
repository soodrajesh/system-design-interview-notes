# Design a proximity service (Yelp / nearby drivers)

**Source:** none. Written from general design knowledge. Listed in [ROADMAP.md](../ROADMAP.md) as priority 6. Complements the per-city sharding in [Uber](../07-uber/).

![architecture](architecture.png)

## Scope

- **In:** find businesses within a radius of a location; update positions of moving objects (drivers, couriers).
- **Out:** reviews, routing, ETA.
- **Non-functional:** search under ~100 ms, reads far exceed writes for places, writes dominate for moving objects.

## Estimates

100M places at ~1 KB is 100 GB, small enough to replicate everywhere. 1M drivers sending a position every 5 s is 200k writes/s, which must stay in memory.

## Design in one minute

- **Static places:** index by **geohash**. Convert the search point to a cell prefix of the right precision (5 characters is about 5 km × 5 km, 6 is about 1.2 km × 0.6 km), search that cell and its 8 neighbours (fixes the border problem), filter by exact distance, rank, fetch details from a replica. Cache cell → ids.
- **Moving objects:** write only the latest position to an in-memory geo index (Redis `GEOADD`/`GEOSEARCH` or a sharded grid); shard by region. A Redis key expires as a whole, not per member, so expire stale drivers by keeping one key per region and time bucket, or by sweeping members whose last-seen timestamp is old.

## Deep dives

- **Geohash vs quadtree:** geohash is a plain string prefix and works in any database; a quadtree adapts to dense areas but needs its own service and rebalancing. Hierarchical cell systems such as Google S2 and Uber H3 give more uniform cells (no distortion near the poles, cleaner neighbour lookup) and are common in production.
- **Hot cells:** city centres; cache aggressively and split dense cells to a finer precision.
- **Freshness:** a new business can appear after a minute via a periodic index rebuild; drivers need seconds.
