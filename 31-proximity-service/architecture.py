import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
from lanes import build

TITLE = "Design a proximity service (Yelp / nearby drivers)"
SUB = "Geohash index for 'what is near me' · cache hot cells · separate the write-heavy moving case"
lanes = [
 {"name": "SEARCH NEARBY (read-heavy)", "color": "#1a73e8",
  "nodes": [("User", "user", "actor", "lat, lng, radius"),
            ("Search service", "run", "compute", "lat/lng → geohash cell\n+ 8 neighbours"),
            ("Cell cache", "bolt", "data", "cell → business ids"),
            ("Business DB", "db", "data", "details · replicas")],
  "edges": [(0, "search", "Request carries a location and a radius"),
            (1, "cells", "Convert to a geohash prefix of matching precision and include neighbouring cells, which fixes the border problem"),
            (2, "ids", "Candidates are filtered by exact distance and ranked; details come from a read replica")]},
 {"name": "MOVING OBJECTS (write-heavy)", "color": "#00897b",
  "nodes": [("Driver app", "user", "actor", "location every 5 s"),
            ("Location service", "run", "compute", "WebSocket / UDP\ningest"),
            ("In-memory grid", "db", "data", "Redis GEO per region;\nstale entries swept"),
            ("Nearby-drivers query", "filter", "compute", "GEOSEARCH BYRADIUS,\nnearest 10")],
  "edges": [(0, "update", "Frequent writes go to memory, not the main database"),
            (1, "upsert", "Latest position only (older timestamps ignored); history is optional and goes to a log"),
            (2, "read", "A rider asks for the nearest drivers within a radius; only this region's shard is queried")]},
]
NOTES = ["Static places (restaurants) change rarely: a geohash or quadtree index plus caching is enough; 100M places fit comfortably",
         "Moving objects change constantly: keep only the latest position in memory and shard by region",
         "Geohash is simple and prefix-searchable; a quadtree adapts to dense cities; say which and why"]
build(os.path.join(os.path.dirname(__file__), "architecture.svg"), TITLE, SUB, lanes, notes=NOTES)
