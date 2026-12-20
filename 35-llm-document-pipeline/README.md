# Design a document processing pipeline for LLMs

**Source:** none (original notes), written from general knowledge in my own words, so treat as one reasonable answer. The prompt is listed in Exponent's AI-engineer guide as a Databricks question ([guide](https://www.tryexponent.com/blog/ai-engineer-interview-questions), only the listing was seen in search results). Search snippets of the FineWeb paper (arXiv 2406.17557) confirmed the MinHash setting used in deep dive 3 (5-grams, 112 hashes, 14 buckets of 8); the band maths there is recomputed by me. Everything else (throughputs, costs, OCR speeds, dedup rates, chunk sizes) is an assumption or general practice, not taken from a source. Retrieval side: [28-rag-assistant](../28-rag-assistant/).

![architecture](architecture.png)

**What is it and why is it hard?** Companies own millions of messy files: PDFs with a text layer, scanned PDFs that are only pictures, Word and Excel files, saved web pages. An LLM can only use clean text, so a pipeline must turn each file into cleaned, deduplicated, privacy-safe **chunks** (pieces of a few hundred words) and then **embeddings** (lists of numbers that capture meaning, used for similarity search). The same output feeds two consumers: a **RAG** index (retrieval-augmented generation: look up passages at question time) and a **training or fine-tuning corpus**. It is hard because inputs are hostile and uneven (one 4,000-page scan can take longer than 10,000 emails), the expensive steps need GPUs, a bug in an early stage silently poisons everything later, and files change or must be deleted for legal reasons months after they were processed.

## Scope

- **In:** ingest files from connectors (S3 buckets, SharePoint, Drive, a web crawl, uploads), extract text and structure, clean, dedupe, scrub PII and secrets, identify language, filter quality, chunk, embed, write to a vector plus keyword index and to a data lake; incremental updates, deletes, reprocessing, lineage.
- **Out:** query-time retrieval and answer generation (see 28), permission model design (we only carry ACLs through), model training itself, a UI.
- **Functional:**
  1. Submit a document or a whole source; get a document id and status.
  2. Every file type yields text plus structure (headings, tables, page numbers) or a clear failure reason.
  3. Re-submitting an unchanged file does nothing; a changed file replaces its old chunks; a deleted file disappears from the index and lake.
  4. Export a training corpus as versioned Parquet with filters applied.
- **Non-functional:**
  - **Throughput:** a 10M-document backfill in about a week, with freshness of minutes for new files.
  - **Idempotent and resumable:** a crash at any stage repeats at most that stage for that document.
  - **Isolation:** one poison document or one giant file never stalls the rest.
  - **Traceable:** for any chunk you can say which file, which page, which pipeline and model version produced it.
  - **Cost-aware:** cheap parsers by default, GPUs only where needed.

## Entities

Source (connector, credentials, ACL mapping), Document (a file at a version, keyed by content hash), Page, Element (paragraph, heading, table, figure), Chunk (the unit that is embedded and retrieved), Embedding (vector plus model id), Pipeline run (document, stage, attempt, status), Corpus snapshot (a versioned export for training), Lineage edge (input to output with versions).

## Estimates

All numbers are planning assumptions, not measurements.

| Item | Math | Result |
|---|---|---|
| Backfill size | 10M documents × 15 pages | 150M pages; raw bytes 10M × ~3 MB = ~30 TB |
| Backfill rate | 150M pages ÷ (7 days × 86,400 s = 604,800 s) | ~250 pages/s, ~17 docs/s |
| OCR pages | 40% are scans or image-only | 60M pages ÷ 604,800 s = ~100 OCR pages/s |
| OCR GPUs | at an assumed 5 pages/s per GPU for OCR + layout | ~20 GPUs for a week |
| OCR cost | 1M pages ÷ 5 pages/s = 200,000 s = 55.6 GPU-h × $2/h | ~$110 per million scanned pages (digital pages cost near zero) |
| Text volume | 150M pages × ~700 tokens | ~105B tokens |
| Chunks | 105B ÷ ~500 tokens per chunk | ~210M chunks (about 160M after ~25% dedup, assumed) |
| Embedding cost | 105B tokens ÷ 50k tokens/s per GPU (assumed small model) = 2.1M s = 583 GPU-h × $2 | ~$1.2k per full pass (upper bound: embedding after dedup covers only ~79B tokens, ~$0.9k) |
| Vector storage | 160M × 1,024 dims × 1 B (int8) | ~165 GB (about 650 GB as float32) |
| Incremental load | 2% of 10M docs change per day = 200k ÷ 86,400 | ~2.3 docs/s, trivial next to backfill |
| MinHash signatures | 10M docs × 112 hashes × 8 B | ~9 GB, fits in memory-backed stores |

What it implies: scans dominate the bill and need a separate GPU pool; embedding is cheap per pass but a model change means redoing all 160M chunks, so lineage must make re-embedding a routine job; steady-state load is tiny, so size for the backfill and then shrink.

## API

```
POST /v1/sources
{ "name": "hr-sharepoint", "type": "sharepoint", "acl_mapping": "inherit", "schedule": "5m" }
→ 201 {"source_id": "src_7"}

POST /v1/documents            (or the connector calls this per file)
{ "source_id": "src_7", "uri": "s3://raw/hr/policy-2026.pdf", "version": "etag-9ac1",
  "acl": ["group:hr"], "profile": "rag" }          // profile: rag | training | both
→ 202 {"doc_id": "d_51e", "status": "queued", "dedupe": "new"}    // or "unchanged" if same hash

GET /v1/documents/d_51e
→ {"status": "indexed", "stages": {"extract": "done", "dedup": "done", "pii": "done", "embed": "done"},
   "pages": 42, "ocr_pages": 38, "chunks": 96, "pipeline_version": "2026.12.3", "embed_model": "emb-v4"}

DELETE /v1/documents/d_51e    → 202 (tombstone; removal from index, lake, derived corpora is tracked)
POST /v1/corpora {"name": "ft-2026-12", "filters": {"lang": ["en"], "min_quality": 0.6, "pii": "dropped"}}
→ 202 {"snapshot_id": "c_12", "manifest": "s3://lake/corpora/c_12/manifest.json"}
```

## Data model

| Store | Key and shape | Why |
|---|---|---|
| Raw store (object storage) | `raw/{sha256}` original bytes, never modified | replay any stage; dedupe identical uploads for free |
| Run-state table | `(doc_id, stage) → status, attempt, input_hash, stage_version, lease_until, error` | skip finished stages, find stuck work |
| Stage outputs (object storage) | `parsed/{doc_id}/{stage_version}/pages.jsonl`, one object per stage | cheap intermediate artifacts: rerun later stages without redoing OCR |
| Chunk record in index | `{chunk_id: "d_51e#17", doc_id, page: 9, text, vector, acl, lang, source, doc_version, embed_model}` | chunk id derived from doc id plus position, so a retry overwrites instead of duplicating |
| Lake (Parquet, partitioned by date and source) | one row per chunk or document with quality score, lang, hashes, flags | training exports and analytics |
| Dedup index | exact: `sha256 → canonical_doc_id`; near: LSH bucket → doc ids | decide duplicates at scale |
| Lineage table | `(output_id, input_id, stage, stage_version, model_version)` | deletes, audits, re-embedding |

## Worked example: a 42-page scanned HR policy

1. **Ingest.** The connector sees `policy-2026.pdf` (etag `9ac1`) and calls `POST /documents`. The service hashes the bytes (SHA-256), stores `raw/ab12…`, and writes run-state `extract: pending`. Never seen before, so `dedupe: new`. Queue message carries only ids.
2. **Detect and route.** Magic bytes say PDF. A quick probe finds 38 of 42 pages have no text layer (they are images). Four pages have text and go to the cheap PDF parser; 38 pages go to the GPU queue.
3. **Extract.** A GPU worker pulls 16 pages as one batch, runs layout detection (headings, paragraphs, tables, headers/footers), OCR on text regions and a table-structure model on tables. A leave-entitlement table comes out as rows and columns (written as Markdown/HTML table), not as a jumbled line. Output `pages.jsonl` is saved. 38 pages ÷ 5 pages/s ≈ 8 s of GPU time.
4. **Clean.** Page headers ("ACME Confidential, page 9 of 42") appear on 90% of pages, so they are removed; hyphenated line breaks are joined; Unicode is normalised.
5. **Dedup.** Exact hash of cleaned text: no match. MinHash of word 5-grams: 92% similar to the 2025 version of the same policy. Policy is to keep both (different `doc_version`, the old one is superseded in the index) and flag them as near-duplicates in the lake so a training export keeps only the newest.
6. **Scrub.** Detectors find an HR contact email and a sample employee id. For `profile: rag` internal contact emails stay (the ACL protects them) but IDs are masked; for training both are replaced by placeholders such as `[EMAIL]`.
7. **Language and quality.** Language ID: English 0.99. Quality score 0.82 (well-formed sentences, not boilerplate).
8. **Chunk.** Split by headings, then by size: dense pages (~900 tokens each, ~38k tokens in all) give 96 chunks of ~400 tokens, tables kept whole with the heading as a prefix. Each chunk stores page 9 and its heading path.
9. **Embed and write.** 96 chunks go to a GPU batch of 256; vectors and text are upserted to the index by `chunk_id`, and Parquet rows go to the lake. Run-state flips to `indexed`; lineage rows link `raw/ab12…` to all 96 chunks.
10. **Later.** The file is edited (etag `b77e`): the new version flows through, old chunks `d_51e#*` of the previous version are deleted by lineage after the new ones are live, so search never sees a gap.

## Components and why

| Component | Choice | Why / alternative |
|---|---|---|
| Orchestration | durable workflow engine (Temporal-style) per document, or a queue per stage with a state table | durable timers, retries and visibility for free. Alternative: Airflow/Spark for batch only; fine for the backfill, weak for per-document low-latency updates |
| Queues | one per stage (partitioned log or managed queue) | separate scaling and backpressure per stage; cheap and GPU stages never share a pool |
| Parsers | text-layer parsers for digital PDF/Office/HTML; OCR + layout model for scans | OCR on every page costs far more (assume an order of magnitude or more) and is often less accurate than reading a real text layer |
| OCR / layout | GPU service with dynamic batching (open OCR + layout models, or a managed document API) | batch pages to keep GPU busy. Alternative: a vision-language model for hard pages only (slower, costlier, can hallucinate) |
| Dedup | SHA-256 exact, then MinHash + LSH | cheap first, approximate second |
| PII / secrets | pattern + checksum rules (card numbers, keys), NER model for names/addresses | rules are precise, models give recall; combine |
| Index | vector DB or search engine with vector + BM25 fields | hybrid retrieval, ACL filter (see 28) |
| Lake | object storage + Parquet + table format with snapshots (Iceberg/Delta) | versioned corpus exports, time travel |
| State and lineage | a transactional store (Postgres/DynamoDB) | small, hot, needs conditional writes for leases |

## Deep dives

### 1. Idempotent, resumable stages

Each stage is a pure function: output depends only on `(input_hash, stage_version, config)`. Run-state records those three. Before working, a worker takes a **lease** (`UPDATE ... WHERE status='pending' OR lease_until < now()`), so two workers cannot do the same stage, and a crashed worker's lease expires. Outputs are written to a path containing the stage version, then the state row is flipped (write the data first, flip the flag second). If a stage reruns it overwrites the same keys, so a retry never duplicates chunks. Bump `stage_version` when you change a parser or cleaner and you can reprocess only what is stale.

### 2. Extraction: choose the cheapest parser that works

| Input | Route | Notes |
|---|---|---|
| PDF with text layer | text extractor with layout (reading order, columns) | check the text is real: garbage characters or a text layer that is a bad old OCR means treat as scan |
| Scanned PDF, photo, TIFF | GPU OCR + layout + table model | deskew and denoise first; keep word boxes and confidence |
| Word, PowerPoint, Excel | native parsers (OOXML), not PDF conversion | spreadsheets: one chunk per sheet region with header row repeated |
| HTML | main-content extraction, drop nav/ads | boilerplate removal matters more than OCR here |
| Archives, nested attachments | unpack with depth and size limits | zip bombs are a real attack |

Page-level routing beats document-level: the example had 4 digital and 38 scanned pages. Tables are the main quality risk; store both the flat text and a structured form, and prefer chunks that keep a table whole. Keep intermediate artifacts per page so a failed page can be retried alone.

### 3. Deduplication: exact and near

Exact copies: hash normalised text; the first writer becomes canonical, later ones just add a "also seen at" pointer. Near duplicates (same report with a new date, mirrored web pages, email threads quoting each other): break text into overlapping 5-word **shingles**, compute a **MinHash** signature (a short list of hash minima; two documents agree on each entry with probability equal to their Jaccard similarity, the shared fraction of shingles). Use 112 hash functions split into 14 bands of 8, the setting FineWeb reports, and **LSH** (locality-sensitive hashing: documents whose 8 values match in any one band land in the same bucket and become candidates). The chance a pair becomes a candidate is 1 − (1 − s^8)^14, where s is their similarity: 5% at s=0.5, 21% at 0.6, 77% at 0.75, 92% at 0.8, ~100% at 0.9, so the effective cut-off is soft and sits near 0.72. Candidates are then confirmed (exact Jaccard on signatures, keep ≥ ~0.75, a tunable assumption), clustered, and one is kept; the worked example's 92% pair is certain to be found. Trade-off: for **training**, dedup aggressively (duplicates cause memorisation and skew); for **RAG**, do not delete near-duplicates blindly, since a policy v2 and v1 differ in one clause that matters. So mark clusters and let the profile decide. Do dedup at document level first, optionally at paragraph level for boilerplate.

### 4. PII and secrets

Layers: regex plus validation (Luhn for card numbers, IBAN checksums), secret scanners (key prefixes, high-entropy strings next to words like "token"), and an NER model for names and addresses. Actions differ by consumer: RAG keeps data the user is allowed to see (access control does the protecting) but masks secrets; training masks or drops all of it because model weights cannot honour a later deletion. Precision costs: over-masking destroys useful text; sample and measure detector recall on a labelled set per language. Log counts, never the matched values.

### 5. Language ID and quality filtering

Language ID (a fast classifier such as fastText) routes to language-specific tokenisation and decides corpus membership. Quality: cheap heuristics first (symbol-to-word ratio, repeated lines, average line length, stop-word fraction), then a small learned classifier trained on "good" versus "junk" examples. Keep the score as a column; the profile picks the threshold. Do not hard-delete: RAG may still need an ugly but unique invoice.

### 6. Chunking

Fixed 500-token windows split sentences and tables. Better: split on document structure (headings, paragraphs, list items), merge small pieces up to a target of ~300-500 tokens, add ~10% overlap only when no natural boundary exists, and prefix each chunk with its heading path ("Leave > Parental leave > Germany") because that context is what makes a chunk findable. Keep a table or code block whole when it fits. Store page numbers for citations. Changing chunking is a `stage_version` bump that rebuilds chunks and embeddings.

### 7. GPU batching, backpressure and poison documents

GPUs are efficient only with full batches: collect pages up to a batch size or a 200 ms timeout, sort by size to limit padding. Autoscale the GPU pool on queue age, not CPU. Backpressure: a bounded queue per stage; when the OCR queue is full, the router stops releasing scans (and the ingest queue absorbs the rest), so memory never explodes. Fair scheduling: per-source quotas so a 5M-file backfill from one tenant does not starve a single urgent upload; a priority lane for "new" over "backfill". **Poison documents** (corrupt PDF, 10,000-page scan, decompression bomb, parser segfault): run parsers in sandboxed subprocesses with CPU, memory, page and wall-clock limits; retry with backoff 2-3 times; then park in the dead-letter queue with the stage and error, count against a per-source failure alert, and continue. Never let a retry loop stay on the hot queue.

### 8. Incremental updates, deletes, reprocessing

Change detection: connector sends etag/modified time; content hash decides if anything really changed. Update = write new chunks with the new `doc_version`, then delete the old ones (new-before-old avoids a search gap). Delete (user removed a file, GDPR request): write a **tombstone**, walk lineage to remove chunks from the index and the lake (table-format delete or rewrite of the affected files), and record which published corpus snapshots contained it, since those need a rebuild or a documented exclusion. Model upgrades: embed into a **new index version** side by side, compare retrieval quality on a golden query set, switch an alias, retire the old index.

### 9. Lineage, versioning and cost control

Every output carries `pipeline_version` and `embed_model`. A corpus snapshot is a manifest of file versions plus filter settings, so a fine-tune can be reproduced and a bad stage version can be rolled back by reprocessing only affected documents. Cost levers: skip OCR for pages with a valid text layer, cache by content hash across tenants, quantise vectors, drop duplicates before the embed step (the most expensive per chunk), and report cost per million pages per stage.

## Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Worker dies mid-stage | stuck "running" document | lease expiry, idempotent rerun |
| Corrupt or huge file | retry storm, blocked workers | sandbox with limits, bounded retries, DLQ |
| OCR model regression after upgrade | silent quality drop | golden-set evaluation before rollout, stage versions, reprocess only affected docs |
| Embedding service slow | queue buildup | backpressure upstream, autoscale on queue age |
| Duplicate delivery | double chunks | chunk id from doc id plus position, upsert |
| Delete missed a copy | legal exposure | lineage walk, periodic reconciliation of index against source |
| Embedding or chunking change half-applied | mixed vector spaces in one index | new index version per embed model, alias switch only when complete |
| Prompt injection inside an ingested document | later RAG answers obey attacker text | treat chunk text as data at query time (see 28), flag instruction-like text, keep source and ACL on every chunk |
| ACL change at the source not propagated | user sees chunks they should not | ACL version on each document, re-sync ACLs on a schedule and on change events, filter at query time |
| Near-dup threshold too loose | v1 and v2 of a policy collapse | clusters are marked, not deleted, for the RAG profile |
| Connector sends the same file at 10 paths | wasted cost | content-hash dedup before extraction |
| PII detector misses a pattern | leaked data in corpus | per-language recall tests, sampling audits, quarantine option |

## What is expected at each level

- **Mid:** the stage list in order, a queue, OCR for scans, chunking and embedding, retries and a status table.
- **Senior:** idempotent per-document state with leases, MinHash dedup, PII scrub, GPU batching with backpressure, poison-document handling, incremental updates and deletes, estimates with cost per million pages.
- **Staff+:** one pipeline serving RAG and training with different policies per profile, lineage-driven deletes and model upgrades with side-by-side indexes, quality evaluation per stage (OCR error rate, table accuracy, detector recall), multi-tenant fairness, and honesty about what cannot be undone once data is in trained weights.
