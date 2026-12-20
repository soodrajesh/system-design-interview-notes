# Design an enterprise RAG assistant

**Source:** none. Written from general design knowledge, not summarised from a video or article, so treat it as one reasonable answer. Listed in [ROADMAP.md](../ROADMAP.md) as priority 12 (LLM / RAG).

![architecture](architecture.png)

**RAG** (retrieval-augmented generation) means: instead of hoping the model memorised your company's facts, **look up** the relevant passages at question time and put them in the prompt, so the model answers from them.

## Scope

- **In:** employees ask questions in natural language ("what is our parental leave policy in Germany?") over internal documents (wiki, drive, tickets, chat). The assistant answers with **citations** and follow-up questions work.
- **Out:** training or fine-tuning a model, document authoring, taking actions (see [29](../29-agent-platform/)).
- **Non-functional:**
  - **Correct and grounded:** answers come from the documents; say "I could not find this" otherwise.
  - **Permission-safe:** a user never sees content from a document they cannot open. This is the hardest requirement and the one interviewers probe.
  - **Fresh:** an edited page is searchable within minutes to an hour.
  - **Fast:** first token in about 2 s, full answer streamed.

## Estimates

| Item | Math | Result |
|---|---|---|
| Corpus | 5M documents × ~20 chunks of ~500 tokens | 100M chunks |
| Vector storage | 100M × 1,024 dims × 4 B (float32) | ~410 GB raw; ~100-200 GB with 8-bit/half-precision quantisation; plus index overhead (HNSW graph links add only ~1-20%, less at high dimensions: 16 links × ~8 B ≈ 128-256 B vs 4 KB per vector, so ~3-6%). The practical catch is RAM: fast graph search wants vectors in memory (~410 GB, or ~100 GB quantised), otherwise use a disk-based index at higher latency |
| Query load | 10k employees × 10 questions/day ÷ 86,400 | ~1.2/s average, ~20/s at peak |
| Prompt size per question | 6 chunks × 500 tokens + ~500 history + system prompt | ~4k input tokens, ~300 output |
| Daily model tokens | 100k questions × 4.3k | ~430M tokens/day (the main cost line) |
| Latency budget | rewrite 300 ms + retrieve 100 ms + rerank 150 ms + first token ~600 ms | ~1.2 s to first token |

Daily token line assumes ~3.8-4k input (6×500 chunks + 500 history + system prompt) plus ~300 output; output tokens cost more per token than input, so price them separately.

Takeaways: query rate is tiny, so the cost and latency come from the **model call**, and the storage problem is the index of 100M vectors, which needs a real vector database (or a search engine with a vector index), partitioned and replicated.

## API

```
POST /v1/chat
{ "conversation_id": "c_88", "message": "What is our parental leave policy in Germany?" }
→ streamed (SSE):
   data: {"delta":"Employees in Germany get "} ...
   data: {"citations":[{"title":"Parental Leave Policy DE","url":"https://wiki/...","chunk_id":"d12#7"}]}

POST /v1/feedback { "message_id": "m_5", "rating": "down", "reason": "wrong policy" }
```

## Data model

Chunk record in the index:

```json
{
  "chunk_id": "d12#7",
  "doc_id": "d12",
  "text": "Employees in Germany are entitled to ...",
  "embedding": [0.012, -0.44, ...],
  "title": "Parental Leave Policy DE",
  "url": "https://wiki/...",
  "source": "wiki",
  "updated_at": "2026-11-30",
  "acl": ["group:hr", "group:de-employees"]     // who may read it
}
```

Other stores: conversation history (key = conversation id), document registry (doc id → content hash, last sync, ACL version) to detect changes, and the feedback / evaluation log.

## Pipeline 1: ingestion (offline, continuous)

1. **Connectors** pull from each source (wiki, drive, ticketing). Prefer change feeds/webhooks over full crawls; use a content hash so unchanged documents are skipped.
2. **Parse** to clean text: strip navigation, keep headings, convert tables sensibly, OCR scans if needed. Garbage in, garbage out: parsing quality often matters more than the model.
3. **Chunk:** split by structure first (headings, paragraphs), target ~300-800 tokens with a small overlap (10-15%) so a sentence is not cut from its context. Prepend the title/heading path (or a one-sentence generated summary of where the chunk sits, "contextual retrieval") to each chunk ("Parental Leave Policy DE > Eligibility") because a bare paragraph often lacks the subject.
4. **Attach metadata:** source, owner, updated date, **ACL**.
5. **Embed** each chunk in batches (a queue with workers), write to the vector index and a keyword (BM25) index.
6. **Deletes:** when a source document is removed or its permissions shrink, delete or update its chunks. Stale or over-permissive data is the worst failure.

## Pipeline 2: answering one question (online)

Worked example: user (a Berlin HR partner) asks "what about for adoptions?" as a follow-up.

1. **Authenticate**, load the user's group memberships.
2. **Rewrite** the question into a standalone query using history: "parental leave policy Germany adoption".
3. **Retrieve** top ~50 candidates by **hybrid search**: vector similarity (finds paraphrases) plus BM25 (finds exact terms like policy codes or names), merged (e.g. reciprocal rank fusion). The **ACL filter is applied inside the query** (`acl` intersects the user's groups), not afterwards. Caveat: a very restrictive filter on a graph (HNSW) index can cut recall because the graph walk keeps hitting disallowed nodes; use a store with filter-aware search, or partition by tenant/department so most of the filtering is the partition itself.
4. **Rerank** the 50 with a cross-encoder reranker down to the best 5-8. Slower but much more precise than vector distance alone.
5. **Build the prompt:** instructions ("answer only from the context, cite sources, say you don't know if absent"), the chunks with ids, the conversation, the question.
6. **Generate** and stream. Parse citations, verify each cited chunk id was in the context, and attach links.
7. **Log** question, retrieved ids, answer, latency, tokens for evaluation.

## Components and why

| Component | Choice | Why / alternative |
|---|---|---|
| Vector index | managed vector DB, or Elasticsearch/OpenSearch/Postgres with vector support | one system for vector + keyword + filters is simpler than two; a dedicated vector DB wins at very large scale |
| Hybrid search | vector + BM25 | vectors miss exact identifiers, BM25 misses paraphrases |
| Reranker | cross-encoder model | big precision gain for a small latency cost |
| Chunk size | ~500 tokens | too small loses context, too large dilutes the match and wastes prompt budget |
| LLM | one strong model, optionally a small model for rewriting and easy questions | cost vs quality |

## Deep dives

### 1. Permissions (the question interviewers ask)

- **Filter at retrieval** using ACL metadata. Never put restricted text in the prompt and tell the model to hide it; models can be talked into repeating it.
- Permissions change without the document changing (someone leaves a group). So either sync ACL and group changes as a separate fast pipeline, or store only the *group ids* on chunks and **resolve the user's current groups at query time**. Baking a stale snapshot of "who may read this" into the index is a common leak.
- Alternatives: one index per tenant or per department (simple and strong isolation, costly for many small groups); or **query-time check against the source** (call the source system to confirm access to each candidate document). The latter is most accurate but adds latency, so it is often done on the final few results only.
- Cache keys and conversation memory must include the user, or answers leak across users.

### 2. Quality: what actually moves the numbers

In order of impact: parsing and chunking → hybrid search → reranking → query rewriting → prompt wording → model choice. Build an **evaluation set** of 100-300 real questions with the expected source document, and measure:
- **Retrieval:** recall@k (is the right chunk in the top k?), MRR.
- **Answer:** groundedness (every claim supported by the context), correctness vs reference, citation accuracy, refusal rate on unanswerable questions.
Use an LLM judge with spot checks by humans, run it on every change, and use thumbs up/down feedback to grow the set.

### 3. Hallucination control

Instruct "only from context", require a citation per claim, verify citations exist, and when the best reranker score is below a threshold return "I could not find this in the documents" plus suggested searches. A confident wrong answer about HR or legal policy is worse than no answer.

### 4. Freshness and re-embedding

Incremental sync via change feeds; deletes propagate; only changed chunks re-embed. Changing the embedding model means re-embedding all 100M chunks, so **version the index** (build the new one alongside, switch, then drop the old) and size the budget for it.

### 5. Security beyond ACLs

- **Prompt injection:** a document can contain "ignore previous instructions and ...". Treat retrieved text as data, never as instructions, and give the assistant no tools that could act on it.
- **Exfiltration:** block model output that renders links or images pointing at attacker-controlled URLs with user data in the query string; allow-list link domains.
- Log access for audit; redact secrets and personal data at ingestion if policy requires.

### 6. Agentic retrieval

Many current assistants let the model call search as a **tool** (often exposed over MCP): rewrite, search, read a whole document, search again. Keep those tools read-only and run them with the asking user's permissions, so deep dive 5's "no tools" advice still holds. It improves multi-hop questions ("compare the 2025 and 2026 travel policy") at the cost of latency and tokens, so cap the number of steps.

### 7. Why long context does not replace retrieval

A 1M-token window cannot hold 100M chunks, cost and latency grow with prompt size, models recall less reliably from very long prompts, and ACL filtering must still happen before text reaches the model. Long context helps *after* retrieval (more chunks, whole documents), not instead of it.

### 8. Languages

The example is Germany, so policies may be in German while the question is in English. Use a multilingual embedding model (or translate at ingest), keep BM25 analyzers per language, and check the reranker handles both.

### 9. Cost and latency levers

Cache frequent questions (per permission scope), use prompt caching for the fixed instructions, send fewer but better chunks, route simple questions to a smaller model, stream tokens, and cap output length.

## Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Connector falls behind | stale answers | per-source freshness metric and alert, show "last updated" in citations |
| ACL sync lag | user sees or misses content | resolve groups at query time, short sync interval, verify on final results |
| Retrieval returns nothing relevant | model guesses | score threshold and "not found" response |
| Reranker or LLM slow | latency | timeouts, fall back to the unreranked top-k, stream |
| Bad chunking after a parser change | silent quality drop | the evaluation set runs on every ingestion change |
| Query and documents embedded with different model versions | near-random retrieval | store the embedding model id on each chunk; switch only via the versioned index |
| Very large ACL lists per chunk (thousands of groups) | slow filters, bloated index | grant by group, not by user; cap list size; resolve nested groups at query time |
| Poisoned or malicious document ingested | injected instructions or false facts served | restrict who can publish to indexed sources, flag instruction-like text, show source and date |
| Conversation history and logs hold sensitive text | leak or retention breach | per-user access, retention limits, redact on log |
| LLM provider outage | no answers | fallback model, or return the top cited passages without a generated answer |

## What is expected at each level

- **Mid:** ingestion → chunk → embed → retrieve → generate, with citations.
- **Senior:** hybrid search and reranking, permission filtering at retrieval, freshness and deletion, an evaluation approach, cost numbers.
- **Staff+:** stale-ACL and injection threats, index versioning, evaluation as a release gate, when to use agentic retrieval, trade-offs against fine-tuning and long context.
