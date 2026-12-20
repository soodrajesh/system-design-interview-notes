import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
from lanes import build

TITLE = "Design a document processing pipeline for LLMs"
SUB = "Detect · extract · clean · dedupe · scrub · chunk · embed · index, idempotent per document"
lanes = [
 {"name": "EXTRACT", "color": "#1a73e8",
  "nodes": [("Source connectors", "cloud", "network", "S3 · crawl · uploads"),
            ("Ingest queue", "pipeline", "compute", "content hash\nbackpressure"),
            ("Raw store", "bucket", "data", "immutable originals"),
            ("Type router", "filter", "compute", "magic bytes,\nnot file extension"),
            ("Extractors", "bolt", "compute", "parser · OCR on GPU\nlayout + tables")],
  "edges": [(0, "submit", "Connectors push files with a source id and a version or last-modified marker"),
            (1, "store", "The original bytes are saved once, keyed by SHA-256, so every later step can be replayed"),
            (2, "route", "The router sniffs the real type and picks a parser: text layer, Office, HTML, or scan"),
            (3, "extract", "Digital files use cheap parsers; scans and image-only pages go to GPU OCR plus layout and table models")]},
 {"name": "CLEAN + ENRICH", "color": "#188038",
  "nodes": [("Clean + normalise", "filter", "compute", "headers · boilerplate\nUnicode"),
            ("Dedup", "filter", "compute", "exact hash ·\nMinHash near-dupes"),
            ("PII + secret scrub", "shield", "security", "mask · drop"),
            ("Language + quality", "policy", "ai", "lang ID · quality\nclassifier"),
            ("Chunk + embed", "sparkle", "ai", "structure-aware\nGPU batches"),
            ("Index + lake", "db", "data", "vector · keyword ·\nParquet")],
  "edges": [(0, "clean", "Strip repeated headers, page numbers and boilerplate; fix encoding; keep structure (headings, tables)"),
            (1, "dedupe", "Drop exact copies by hash and near copies by MinHash similarity, keeping one canonical document"),
            (2, "scrub", "Detect emails, IDs, keys and secrets; mask for RAG, drop or mask for training"),
            (3, "filter", "Identify language and score quality; low-quality text is excluded from training, kept or flagged for RAG"),
            (4, "write", "Chunks and vectors are upserted by chunk id into the index; cleaned text goes to the lake")]},
 {"name": "CONTROL", "color": "#d93025",
  "nodes": [("Orchestrator", "pipeline", "ops", "workflow engine\nper-doc state"),
            ("State store", "db", "data", "stage · attempt ·\ninput hash"),
            ("Retry + DLQ", "registry", "data", "poison documents")],
  "edges": [(0, "checkpoint", "Each stage records done or failed with its input hash and a lease, so a rerun skips finished work"),
            (1, "fail", "After N failures or a timeout, a document is parked in the dead-letter queue with its error")]},
 {"name": "LINEAGE + DELETES", "color": "#f9ab00",
  "nodes": [("Outputs", "bucket", "data", "chunks · vectors ·\nParquet rows"),
            ("Lineage catalog", "registry", "ops", "doc → chunk → vector\npipeline version"),
            ("Delete + reindex", "run", "compute", "tombstones ·\nmodel upgrades")],
  "edges": [(0, "record", "Every output records source file, stage versions and model versions"),
            (1, "propagate", "A source delete or a new embedding model walks lineage to remove or rebuild exactly the affected outputs")]},
]
NOTES = ["Every stage is a pure function of (input hash, stage version): safe to retry, skip or replay",
         "GPU stages (OCR, embedding) run as batch pools fed by queue depth; CPU stages scale separately",
         "One pipeline, two sinks: RAG gets masked text in a live index, training gets filtered, deduped Parquet in the lake"]
build(os.path.join(os.path.dirname(__file__), "architecture.svg"), TITLE, SUB, lanes, notes=NOTES)
