import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
from lanes import build

TITLE = "Design a collaborative document editor (Google Docs)"
SUB = "One server orders every edit · clients apply optimistically and rebase · log + snapshots"
lanes = [
 {"name": "EDIT PATH (WebSocket, one owner per document)", "color": "#1a73e8",
  "nodes": [("Editor client", "user", "actor", "optimistic apply,\npending queue"),
            ("Gateway", "lb", "network", "WebSocket · auth ·\nroute by doc id"),
            ("Document owner", "run", "compute", "assigns revision,\ntransforms ops"),
            ("Op log", "pipeline", "data", "append-only,\nper-doc order"),
            ("Broadcast", "bolt", "network", "ack sender, send\ntransformed op to peers")],
  "edges": [(0, "op @rev", "Client sends an op with the revision it was based on; applies it locally at once"),
            (1, "route", "Consistent hashing sends every connection for a document to the same owner process"),
            (2, "append", "Owner transforms against ops the client has not seen, gives it the next revision, appends it durably"),
            (3, "fan out", "Sender gets an ack; other editors receive the transformed op")]},
 {"name": "SNAPSHOTS + OPEN", "color": "#00897b",
  "nodes": [("Op log", "pipeline", "data", "source of truth"),
            ("Snapshotter", "run", "compute", "every N ops / idle"),
            ("Snapshot store", "bucket", "data", "doc at revision R"),
            ("Document owner", "run", "compute", "on open: snapshot +\nops after it")],
  "edges": [(0, "compact", "Background job folds ops into a full document snapshot and records snapshot_rev"),
            (1, "write", "Snapshots go to object storage; old ops are kept for version history and move to cold tiers"),
            (2, "load", "Opening a document, or a new owner taking over, loads the latest snapshot plus the log tail")]},
 {"name": "PRESENCE (never persisted)", "color": "#f9ab00",
  "nodes": [("Cursor update", "user", "actor", "client sends, throttled\n5-10 per second"),
            ("Owner memory", "bolt", "data", "latest cursor per session,\nexpires on missed heartbeat"),
            ("Throttled fan-out", "bolt", "network", "transformed through ops,\nsent to nearby editors")],
  "edges": [(0, "cursor", "Cursors and selections change many times a second and are meaningless after a disconnect"),
            (1, "broadcast", "Owner sends only the latest value, transformed through each incoming op so cursors do not drift")]},
]
NOTES = ["Scale: millions of documents, but 1-5 concurrent editors on almost all of them; the owner model makes per-doc ordering trivial",
         "OT needs one ordering point per doc; CRDTs drop that need at the cost of per-character metadata and tombstones",
         "Reconnect = send the last acked revision; server replays missed ops, client rebases its pending ops on top"]
build(os.path.join(os.path.dirname(__file__), "architecture.svg"), TITLE, SUB, lanes, notes=NOTES)
