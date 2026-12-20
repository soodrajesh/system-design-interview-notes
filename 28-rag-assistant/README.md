# Design an enterprise RAG assistant

**Source:** none. Written from general design knowledge. Listed in [ROADMAP.md](../ROADMAP.md) as priority 12 (LLM / RAG).

![architecture](architecture.png)

## Scope

- **In:** answer questions over company documents with citations, respecting each user's permissions; follow-up questions in a conversation.
- **Out:** model training, document authoring.
- **Non-functional:** answers grounded in sources, no data leakage across users, first token under ~2 s, freshness within minutes to hours.

## Design in one minute

- **Offline:** connectors sync sources, documents are split into chunks with metadata (source, owner, ACL), chunks are embedded, and both vectors and keywords are indexed.
- **Online:** rewrite the question, run hybrid (vector + keyword) search filtered by the user's permissions, rerank, put the top chunks in the prompt, stream the answer with citations.

## Deep dives

- **Permissions:** filter at retrieval using ACL metadata (or per-tenant indexes). Never rely on the prompt to hide text. Permissions change without the document changing, so sync ACL and group changes separately (or resolve group membership at query time) instead of baking a stale snapshot into the index.
- **Quality:** chunk size and overlap, hybrid search, reranking and query rewriting move quality more than the model does. Keep a labelled question set and track recall@k and groundedness.
- **Freshness:** incremental sync, deletions propagate, re-embed only changed chunks; a model change means a full re-embed, so version the index.
- **Hallucination:** instruct the model to answer only from context, require citations, return "not found" when retrieval is weak.
- **Cost and latency:** cache frequent questions, cap context, stream tokens, route easy questions to a smaller model.
- **Security:** documents can contain injected instructions; treat retrieved text as data and do not let it trigger actions. Also block exfiltration paths such as rendering model-generated links or images from untrusted text.
- **Agentic retrieval:** current assistants often let the model call search as a tool (rewrite, search again, read a full document) rather than a single fixed retrieve-then-generate pass. It lifts quality on multi-hop questions at the cost of latency and tokens, so cap the number of search steps.
- **Long context does not remove retrieval:** cost and latency grow with prompt size, recall degrades on very long prompts, and ACL filtering still has to happen before text reaches the model.
