# Design a collaborative document editor (Google Docs)

**Source:** none (original notes). Written in my own words from general practice, so treat as one reasonable answer. Checked via search summaries (not read in full): Google's own 2010 Drive blog posts (["What's different about the new Google Docs"](https://drive.googleblog.com/2010/09/whats-different-about-new-google-docs_22.html)), which say Google Docs merges concurrent edits with operational transformation; and the Yjs internals docs (Yjs adapts the YATA sequence CRDT; deletions are stored compactly, usually as runs; Automerge's text type is RGA). I found no primary source for how Google shards documents or places owners today, so the owner-per-document design, numbers and failure handling here are my own reasoning. I skimmed a [DEV post on OT vs CRDT](https://dev.to/gabrielanhaia/design-a-real-time-collaboration-backend-ot-vs-crdt-step-by-step-2clo) only for the idea that OT needs one ordering point per document. Hello Interview's Google Docs breakdown is paywalled; I have not read it.

![architecture](architecture.png)

Many people type into the same document at the same time and every one of them must see the same final text, with their own keystrokes appearing instantly. The hard part is **concurrency**: two people edit the same place before either has seen the other's edit, and a plain "last write wins" would silently throw one edit away. So the system must merge edits by their *intent* (insert this letter here, delete that one), keep a single agreed order, make typing feel local even on a slow network, and still store the whole history cheaply for millions of documents.

## Scope

- **In:** create/open/edit rich text documents, real-time collaboration, cursors of other users, sharing with view/comment/edit roles, comments and suggestions, version history with restore, reconnect and brief offline editing.
- **Out:** spreadsheets and slides, the rendering and layout engine, import/export converters, full-text search across documents, billing.
- **Functional:**
  1. Several users edit one document and converge to identical content.
  2. Edits appear for others in well under a second.
  3. See collaborators' cursors and selections.
  4. Share by link or user, with roles.
  5. Comment on a text range; suggest edits that others accept or reject.
  6. Browse and restore earlier versions.
- **Non-functional:** a user's own typing never waits for the network; **convergence** (all replicas end identical) is a correctness requirement; no acknowledged edit is lost; opening a document is fast even if it has had millions of edits; availability matters more than anything fancy: an editor that loses text loses trust.

## Entities

Document (id, title, owner, ACL), Operation (one atomic change: insert / delete / format, with the revision it applies on top of), Revision (position in the document's ordered op list), Snapshot (full document content at a revision), Session (one connected client: user, doc, last acked revision), Comment (anchor range, thread, author), Suggestion (a pending change that is not yet applied), Permission (user or link, role).

## Estimates (assumptions, not facts)

| Item | Math | Result | Implication |
|---|---|---|---|
| Open documents | 10M documents with at least one open editor at peak, ~1.5 editors each | ~15M WebSocket connections | at ~100k connections per gateway node: ~150 gateway nodes |
| Edit rate | 15M sessions × 20% typing at once × ~1 batched op/s (client coalesces keystrokes ~500 ms) | ~3M ops/s cluster wide | sounds huge, but it is spread over 10M independent docs: an average document sees well under 1 op/s (3M ÷ 10M), so per-document work is trivial |
| Owner memory | 10M live docs × ~100 KB (text, recent ops, sessions) | ~1 TB | dozens of owner nodes; a document is evicted a few minutes after the last editor leaves |
| Op log growth | 50M docs edited/day × ~500 ops × ~60 B | ~1.5 TB/day before compaction | append-only log in a partitioned store; compact and tier old ops to object storage |
| Hot document | 500 editors, 100 typing at once × 1 op/s, each op fanned out to 500 | ~50k messages/s for one doc | one owner process can still order (cheap), but fan-out needs batching and throttled presence |

What the numbers say: scale is **many small independent problems** (shard by document), not one big one, so a single ordering point per document is affordable. The outliers (hot docs, huge docs) need special handling.

## API

WebSocket `wss://docs.example.com/v1/docs/d_42/session?token=...`. Messages (JSON; real systems use a compact binary encoding):

```
→ {"t":"open","doc":"d_42","last_rev":0}
← {"t":"state","rev":512,"snapshot_rev":500,"ops":[...12 ops...],"you":"s_9","role":"edit"}
→ {"t":"op","base_rev":512,"seq":71,"ops":[{"ins":"!","at":5}]}      // optimistic: already applied locally
← {"t":"ack","seq":71,"rev":515}                                      // to the sender
← {"t":"op","rev":514,"from":"s_3","ops":[{"del":1,"at":0}]}          // to others, already transformed
→ {"t":"cursor","at":42,"len":0}                                       // presence, throttled, not stored
← {"t":"cursor","from":"s_3","at":10,"len":4,"name":"Bob"}
```

REST for everything not latency-critical: `GET /v1/docs/d_42?rev=...` (snapshot + ops), `POST /v1/docs` (create), `PUT /v1/docs/d_42/permissions {"user":"bob@x","role":"comment"}`, `GET /v1/docs/d_42/versions`, `POST /v1/docs/d_42/restore {"rev":300}`, `POST /v1/docs/d_42/comments {"anchor":{"start":20,"end":35,"rev":512},"text":"cite?"}`.

## Data model

| Store | Shape | Why |
|---|---|---|
| Op log | partition key `doc_id`, clustering `rev` → `{op, author, ts, session}` | append-only, ordered per document; wide-column store or a log-structured table |
| Snapshots | object storage key `doc_id/rev` → full content (plus the rev it covers) | fast load without replaying history |
| Document metadata | `doc_id → title, owner, head_rev, snapshot_rev, created` in SQL | small, relational, strongly consistent |
| Permissions | `(doc_id, principal) → role`, plus link settings | checked on connect and on every share change |
| Comments | `comment_id → doc_id, anchor{start,end}, anchor_rev, thread, resolved` | separate from text so edits do not rewrite them |
| Presence | owner process memory only | ephemeral; see deep dive 5 |

## Worked example: why last-write-wins breaks, and how OT fixes it

Document at revision 5: `Hello` (H=0, e=1, l=2, l=3, o=4). Alice appends "!" and, at the same moment, Bob deletes the "H".

**Naive last-write-wins on the whole text.** Alice's client sends the text `Hello!`, Bob's sends `ello`. Whichever arrives last replaces the other: the result is `ello` (Alice's "!" lost) or `Hello!` (Bob's delete lost). A person's work disappears silently. **Naive op replay** is also wrong: if Bob's delete is applied first (`ello`, length 4) and Alice's `insert("!", at 5)` is then replayed unchanged, position 5 is past the end of the text; in other examples it lands in the wrong word.

**With OT and a central server (revision numbers):**

| Step | Alice's client | Server (rev, text) | Bob's client |
|---|---|---|---|
| start | rev 5 `Hello` | rev 5 `Hello` | rev 5 `Hello` |
| 1 | types "!": applies locally, text `Hello!`, sends `ins("!",5) base 5`, keeps it as pending | | deletes "H": local text `ello`, sends `del(0) base 5` |
| 2 | | gets Bob's op first (base 5 equals head 5): append as **rev 6**, text `ello`; ack Bob, broadcast `del(0)` rev 6 | |
| 3 | | gets Alice's op, base 5 but head is 6, so transform it against rev 6's `del(0)`: insert at 5 is after the deleted position, so shift left by 1: `ins("!",4)`. Append as **rev 7**, text `ello!` | |
| 4 | receives `del(0)` rev 6. It still has a pending op, so it transforms both ways: incoming `del(0)` against pending `ins(5)` stays `del(0)`; pending becomes `ins(4)`. Applies delete: `ello!`. Then ack rev 7 arrives: pending cleared | broadcast `ins("!",4)` rev 7 to Bob | Bob applies `ins("!",4)`: `ello!` |

Everyone ends at rev 7 with `ello!`. Same-position tie: if Alice and Bob both insert at 0 concurrently, the order in which the server receives them decides which string goes first, and the transform uses a fixed tie-break rule (for example server-received op goes first), so all replicas agree on the order of the two inserted strings.

## Components and why

| Component | Choice | Why / alternative |
|---|---|---|
| Transport | WebSocket per editing session | low latency, server push; alternative: long polling, more overhead; SSE cannot send edits upstream |
| Gateway | stateless nodes terminating WebSockets, auth, routing by doc id | scale connections independently from logic |
| Document owner | one in-memory process per live doc, found by consistent hashing | single ordering point makes OT simple (deep dive 3) |
| Algorithm | OT with a central server | proven for rich text, tiny metadata; alternative: CRDT (deep dive 1) |
| Op log + snapshots | append-only log, periodic snapshots | history is free, load is fast (deep dive 4) |
| Presence | owner memory, throttled broadcasts | cursors are worthless after a few seconds |
| Metadata and ACL | SQL, cached | small, needs strong consistency for sharing changes |

## Deep dives

### 1. OT versus CRDT

| | OT (server-ordered) | CRDT (e.g. sequence CRDTs) |
|---|---|---|
| Idea | transform concurrent ops against each other so intent is kept | give every character a unique, ordered id so inserts commute and merge needs no transformation |
| Needs a central server | yes, one ordering point per document | no; peers can sync directly or offline |
| Metadata | tiny: just revision numbers | per-character ids, plus tombstones for deletes (mitigated by compaction and run-length encoding) |
| Hard part | transformation functions are subtle and easy to get wrong, especially for rich text and more than two op types | memory growth, garbage collecting tombstones, history and permissions are harder to bolt on |
| Best at | online multi-user editing with a server anyway | offline-first, peer-to-peer, long disconnections |

Choice here: OT with a central server, because we have a server anyway, permissions and history need a total order, and metadata stays small. Say clearly that modern CRDT libraries (Yjs, which adapts the YATA algorithm, and Automerge, which uses an RGA-style text type) are a credible alternative, particularly for offline-heavy products, and that the rest of the design (log, snapshots, ownership, presence) is the same either way. Keep the op set small (insert, delete, attribute change) to limit the number of transform pairs you must get right.

### 2. Server ordering and the client state machine

The server holds the truth: revision numbers 1, 2, 3 ... per document. A client op carries `base_rev` (the revision the client had seen). The server transforms it against every op after `base_rev`, assigns the next revision, persists, then acks and broadcasts. The client keeps three states: **synchronised** (nothing outstanding), **awaiting ack** (one op in flight, none queued) and **awaiting ack with buffer** (new local edits are composed into one buffered op). Sending only one op at a time means the server transforms against a known, short history, and the client only ever rebases a single pending op and one buffer against incoming server ops (the step 4 in the example). Optimistic local apply gives zero-latency typing; the ack is just bookkeeping. If the server rejects an op (permission revoked), the client rolls back to the last server state and replays nothing. **Undo** is per user, not a rewind: undoing your last edit creates an inverse op that is transformed over everyone else's later ops and sent like any other op.

### 3. One owner per document, found by consistent hashing

OT is only correct if one place orders a document's ops, otherwise two servers can transform the same pair differently and replicas diverge. So each live document is **owned by one process**. Gateways route by `hash(doc_id)` on a consistent-hash ring (see [../26-distributed-cache](../26-distributed-cache) for the ring); adding a node moves only ~1/N of documents. A small lease table or coordination service (etcd/ZooKeeper-style) records the current owner so two nodes do not both think they own a doc during a ring change. Failover: if an owner dies, the next node loads the latest snapshot plus log tail and takes over; clients reconnect with their last acked revision. To stay safe if the old owner is merely slow, **append to the log with a condition** ("write rev N+1 only if head is N"): a stale owner's writes fail, a fencing mechanism using the store's own atomicity.

### 4. Persistence: op log plus snapshots

Persist every op to the log **before** acking the sender, so an ack means durable. The log is the source of truth. Replaying 2 million ops to open a document is too slow, so a snapshotter writes a full copy every N ops (say 1,000) or when the doc goes idle, recording `snapshot_rev`. Load = newest snapshot + ops after it. Old ops are kept for version history (they let you rebuild any revision), but cold segments move to cheaper storage, and for very old history you can keep only periodic snapshots ("every day, then every week") at the cost of fine-grained replay. Compaction = writing a snapshot and archiving the covered ops, never rewriting history in place.

### 5. Presence and cursors are ephemeral

Cursors, selections and "Bob is typing" change many times a second and are meaningless after a disconnect. Keep them only in the owner's memory, broadcast with a throttle (about 5-10 per second, only the latest value), expire after a missed heartbeat, and never write them to the log. Cursor positions must be **transformed through each incoming op** just like text positions, otherwise Bob's cursor drifts when Alice types before it. For large rooms send presence for a limited set (recent typists and the visible region) rather than every viewer.

### 6. Reconnect and offline edits

Connection drops are normal (laptop lid, train tunnel). On reconnect the client sends `open` with its last acked revision; the owner replies with the ops since then. The client transforms its unacked pending and buffered ops over them, then resends. Duplicate sends are harmless because each op carries `(session, seq)`; the server ignores a `seq` it has already applied. For a long offline stretch the same logic works, just with a bigger rebase, but the result may be surprising (two people rewrote the same paragraph), which is where **version history** and suggestions are the safety net. A hard cap (for example 24 hours or a very large op count) can force the client to save a local copy and reload.

### 7. Permissions, sharing and version history

Check the role on connect and when ops arrive (a viewer's op is rejected at the owner). Share changes must take effect immediately for live sessions: the owner subscribes to ACL change events for its documents and drops or downgrades sessions. Link sharing ("anyone with the link can comment") is an ACL entry with a random unguessable token, revocable. **Version history** is the op log: to show revision 300, load the nearest earlier snapshot and replay. Group raw ops into named or time-bucketed versions for display (the log is far too granular for humans). **Restore** never rewinds the log: it computes the diff from head to the old content and appends it as new ops, so history stays linear and other editors' clients stay consistent.

### 8. Comments and suggestions anchored to ranges

A comment attaches to text that moves as people edit, so store its anchor `(start, end)` and **transform the anchor through every op** (insert before it shifts it, delete inside it shrinks it, deletion of the whole range orphans the comment, which is kept and shown as "original text deleted"). Anchors live in the comment store but are updated by the same owner as it applies ops (or lazily: keep `anchor_rev` and transform forward on read). A **suggestion** is an op marked "suggested": it is stored as attributed text (green inserted text, struck-through deletions) that other people see, and *accept* converts it into a normal op while *reject* removes it. Both are just document content with attributes, so they get collaboration, history and permissions for free.

### 9. Scale: many docs, hot docs, huge docs

Almost all documents have one to five editors, and the sharded owner model handles millions of them. For a **hot document** (a class of 500 students in one doc), ordering is still cheap, but fan-out is not: batch ops into 50-100 ms frames, send each viewer only changes (not full state), throttle presence aggressively, and put view-only users on read replicas that follow the log rather than on the owner's edit path. Beyond a few thousand viewers, serve a near-live read-only copy. For **huge documents** (hundreds of pages): store the content as a tree or chunked blocks so snapshots and loads are incremental, load only the visible region first, and keep ops local to a block so transforms stay cheap. An absolute cap on size and op rate protects the owner from one abusive client. **Multi-region:** keep each document's owner in one region (near most of its editors) and accept higher latency for distant editors; a region failure is handled like an owner crash, by loading the log and snapshots from replicated storage in another region.

## Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Owner process crashes | editors stall for seconds | new owner loads snapshot + log tail; clients reconnect with last acked rev; unacked ops resent |
| Two owners (ring change, partition) | divergent order | lease plus conditional log append (fencing) |
| Client resends an op | duplicate text | `(session, seq)` dedupe on the owner |
| Log store slow | acks delayed, typing still local | optimistic apply hides it; alert on ack latency; backpressure large pastes |
| Gateway dies | many sessions drop at once | clients reconnect with jitter; stateless gateways, owners keep the state |
| Buggy transform function | replicas diverge silently | periodic hash check of client vs server content, fuzz tests of all op pairs, force a client reload on mismatch |
| Revoked user keeps a socket | unauthorised edits | ACL change events close or downgrade live sessions |
| Snapshot corrupt or missing | document will not open | fall back to an older snapshot and replay more of the log; snapshots are derived data and can be rebuilt |
| Region lost | documents owned there unavailable | owner re-election in another region from replicated log; clients reconnect with last acked revision |

## What is expected at each level

- **Mid:** WebSocket edits, a database, and a recognition that last-write-wins loses data; a simple OT or locking idea.
- **Senior:** the OT example worked through, revision numbers with server ordering, optimistic apply and rebase, op log with snapshots, presence kept out of storage, consistent-hash routing.
- **Staff+:** OT versus CRDT with honest trade-offs, fencing of document ownership, anchors transformed for comments and cursors, hot-doc fan-out and huge-doc chunking, divergence detection, and restore as an appended diff.
