import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
from lanes import build

TITLE = "Design typeahead / search autocomplete"
SUB = "Precompute top-K per prefix · serve from memory · overlay trends · keep it under 100 ms"
lanes = [
 {"name": "ONLINE SUGGEST PATH (<100 ms)", "color": "#1a73e8",
  "nodes": [("Search box", "user", "actor", "debounce · cancel ·\nlocal prefix cache"),
            ("Edge cache / CDN", "globe", "network", "prefix + lang + region\n~70% hit"),
            ("Suggest service", "run", "compute", "sharded by prefix\nsnapshot in memory"),
            ("Merge + filter", "filter", "compute", "trending · personal ·\nblocklist"),
            ("Top 8 suggestions", "sparkle", "ai", "netflix · new york ·\nnews ...")],
  "edges": [(0, "GET /suggest", "Client waits about 100-150 ms after the last key, cancels stale requests and asks for the current prefix"),
            (1, "miss", "Short and popular prefixes are answered at the edge; only misses reach the origin"),
            (2, "lookup", "Replica holds the prefix to top-K table for its shard in RAM; lookup is about 1 ms"),
            (3, "rank", "Trending overlay and the user's recent queries are merged; blocked or sensitive items are removed"),]},
 {"name": "OFFLINE BUILD PATH (hourly)", "color": "#188038",
  "nodes": [("Query logs", "pipeline", "dev", "1B searches/day\nplus selections"),
            ("Batch aggregation", "chart", "compute", "30-day decay · min count\nPII + blocklist filter"),
            ("Prefix builder", "run", "compute", "emit each query to all\nprefixes, keep top K"),
            ("Snapshot store", "bucket", "data", "immutable versioned\nfiles + checksum"),
            ("Suggest replicas", "run", "compute", "load beside old,\natomic pointer swap")],
  "edges": [(0, "aggregate", "Logs are normalised, bots removed, rare queries dropped, counts decayed with a roughly 7-day half-life"),
            (1, "expand", "Each surviving query is emitted under every prefix and the best K per prefix are kept"),
            (2, "publish", "A new snapshot is written with a manifest and checksum"),
            (3, "swap", "Servers load the new snapshot beside the old one and swap atomically; the old one stays for instant rollback")]},
 {"name": "STREAMING TRENDING OVERLAY (minutes)", "color": "#f9ab00",
  "nodes": [("Search events", "bolt", "data", "Kafka: queries and\nselections"),
            ("Trend stream", "bolt", "compute", "1-15 min windows,\nspike + blocklist test"),
            ("Overlay map", "db", "data", "prefix to few trending\nqueries, ~1 h expiry")],
  "edges": [(0, "count", "A streaming job counts recent queries per window and compares them with their baseline"),
            (1, "overlay", "Queries that pass the spike test and blocklist are pushed to servers every minute and merged at request time")]},
]
NOTES = ["Estimate: 1B searches/day x ~6 requests each = ~70k req/s average, ~210k peak; prefix table about 100 GB, sharded and replicated in RAM",
         "Never walk a trie subtree at request time: store top-K per prefix and rebuild offline, then swap atomically",
         "Personalised responses must not be edge-cached publicly; global suggestions need a minimum distinct-user count"]
build(os.path.join(os.path.dirname(__file__), "architecture.svg"), TITLE, SUB, lanes, notes=NOTES)
