import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
from lanes import build

TITLE = "Design an enterprise RAG assistant"
SUB = "Index documents once · retrieve the right chunks per question · answer with citations"
lanes = [
 {"name": "INGEST (offline)", "color": "#00897b",
  "nodes": [("Sources", "cloud", "data", "wiki · drive · tickets"),
            ("Parse + chunk", "filter", "compute", "split ~500 tokens,\nkeep ACLs + metadata"),
            ("Embedding model", "sparkle", "ai", "text → vector"),
            ("Vector + keyword index", "db", "data", "chunks · vectors · ACLs")],
  "edges": [(0, "sync", "Connectors pull changes incrementally and delete removed documents so stale answers disappear"),
            (1, "chunks", "Documents are split into overlapping chunks; each keeps source, owner and permission metadata"),
            (2, "embed", "Chunks are embedded in batches (and also written to the keyword index); re-embed only changed chunks")]},
 {"name": "ANSWER (online)", "color": "#1a73e8",
  "nodes": [("User", "user", "actor", "asks a question"),
            ("Chat service", "run", "compute", "auth · history ·\nguardrails"),
            ("Retriever", "filter", "compute", "hybrid search, filter by\nuser permissions, rerank"),
            ("LLM", "sparkle", "ai", "prompt = question +\ntop chunks"),
            ("Answer + citations", "policy", "compute", "stream tokens,\nlink sources")],
  "edges": [(0, "question", "Question arrives with the user's identity and the conversation so far"),
            (1, "query", "The service rewrites follow-ups into a standalone query"),
            (2, "top-k", "Vector plus keyword search, restricted to documents this user may read, then a reranker keeps the best few chunks"),
            (3, "generate", "The model answers only from the supplied chunks and says so when they do not contain the answer")]},
]
NOTES = ["Permissions are enforced at retrieval time (filter on ACL metadata), never by trusting the model to withhold text",
         "Quality levers in order: chunking, hybrid search, reranking, then model choice; measure with a fixed question set (recall@k, groundedness)",
         "Cost and latency: cache frequent questions, stream the answer, cap context size; retrieve ~100 ms + rerank ~150 ms, first token ~1.2 s total, generation dominates"]
build(os.path.join(os.path.dirname(__file__), "architecture.svg"), TITLE, SUB, lanes, notes=NOTES)
