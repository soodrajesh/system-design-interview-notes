# Design a ChatGPT-style conversational service

**Source:** none (original notes), written from general knowledge in my own words, so treat as one reasonable answer. Only search-result snippets were read (no full pages): [Educative's ChatGPT system design](https://www.educative.io/blog/chatgpt-system-design) and [System Design Newsletter's ChatGPT piece](https://newsletter.systemdesign.one/p/chatgpt-system-design), listed as further reading, not as the basis. Snippets of the WHATWG server-sent events spec, nginx buffering guides and provider prompt-caching docs (OpenAI, Together, Cloudflare, Fireworks) were used to check the streaming and prefix-cache claims. Traffic, token and per-replica figures are planning assumptions, not measurements.

![architecture](architecture.png)

## What is this and why is it hard

A chat product lets millions of people hold long conversations with a language model that answers word by word. The hard part is that **the model itself remembers nothing**: every request must carry the whole conversation so far, so "memory" is something our service builds, stores and pays for on every turn. On top of that, answers take 5-60 seconds (so connections stay open), each answer costs real GPU money, and both what users type and what the model says must be checked for safety. The GPU serving layer is covered in [30-llm-inference-gateway](../30-llm-inference-gateway/README.md); this note is about everything around it.

**Terms used below.** **SSE** (server-sent events): one long-lived HTTP response the server keeps writing `event:`/`data:` lines to. **Token:** a word fragment, the unit models read and write. **Prefill:** the model reading the whole prompt before it can emit anything; **TTFT** (time to first token) is dominated by it. **KV cache:** the model's saved internal state for tokens it has already read, which a later request can reuse if its prompt starts with the same tokens.

## Scope

- **In:** create/continue/list/delete conversations, streamed answers, regenerate and stop, history and long-term memory, safety filtering, per-user and per-tenant limits, usage metering.
- **Out:** model training, the inference engine (see note 30), tools/agents (see 29-agent-platform), file and image pipelines.
- **Functional:** the user sends a message and sees tokens appear within ~1 s; can stop generation; can reopen a conversation on another device and see it unchanged.
- **Non-functional:** first token under ~1 s p95 (excluding queueing under overload); no lost or duplicated messages; one tenant cannot read or starve another; harmful content is blocked; cost per message is tracked.

## Entities

- **Tenant / user:** an org (or a consumer account) and its members, with a plan (free, paid, enterprise).
- **Conversation:** an ordered list of messages with a title and model choice.
- **Message:** role (system, user, assistant, tool), content, token count, status (streaming, complete, stopped, blocked).
- **Memory item:** a durable fact about the user ("prefers metric units") extracted from past chats.
- **Summary:** a compressed version of old turns.
- **Usage record:** tokens in/out per request for billing and limits.

## Estimates (assumptions)

| Item | Math | Result and implication |
|---|---|---|
| Messages | 50M daily users × 10 messages | 500M/day ≈ 5.8k/s average, ~17k/s peak (3x) |
| Output tokens | 5.8k/s × 400 tokens | ~2.3M tokens/s average (~7M at peak); at an assumed ~3k tokens/s of batched throughput per replica that is ~770 replicas at average load (~2,300 at peak, unless peak is absorbed by queueing and shedding), so GPU cost dominates everything else |
| Open streams | 5.8k/s × 15 s per answer | ~87k concurrent SSE connections (~260k at peak): gateways must be cheap per connection |
| Prompt tokens | turn 8 resends ~3k tokens of history | without reuse: 5.8k/s × 3k = ~17M tokens/s of prefill (7x the output rate), which is why prefix caching and summaries matter |
| Storage | 500M messages × ~2 KB | ~1 TB/day, ~365 TB/year: partition by conversation, archive cold chats |
| Read vs write | opening a chat reads many messages, sending writes 2 | the sidebar list must be a cheap indexed read |

## API

```
POST /v1/conversations/{cid}/messages            (cid omitted = create a new conversation)
Authorization: Bearer <token>   Idempotency-Key: 7f3c-...
{"content":"Explain CAP theorem simply","model":"chat-large","parent_message_id":"m_41"}

→ 200 text/event-stream
   event: meta     data: {"conversation_id":"c_9","message_id":"m_42"}
   event: delta    data: {"text":"CAP says that when"}
   event: delta    data: {"text":" a network splits, you must choose..."}
   event: done     data: {"usage":{"in":1830,"out":212},"finish":"stop"}
→ 429 {"error":"message limit reached","retry_after":3600}
→ 200 event: blocked data: {"reason":"policy"}      (output filter ended the stream)

POST /v1/messages/{mid}/stop                 stop generation
GET  /v1/conversations?cursor=...            sidebar list, newest first
GET  /v1/messages/m_42/stream     Last-Event-ID: 17     resume a dropped stream (replay after event 17, then live)
```

## Data model

```
conversations(conv_id PK, tenant_id, user_id, title, model, created_at, updated_at, deleted_at)
messages(conv_id PK, seq PK, message_id, parent_id, role, content, tokens, status, created_at)
summaries(conv_id PK, covers_up_to_seq, text, tokens)
memories(user_id PK, memory_id PK, text, source_conv_id, updated_at)      -- user can view and delete
usage(tenant_id, day, user_id, tokens_in, tokens_out, cost)               -- aggregated from events
```

Messages are **append-only and keyed by (conv_id, seq)**, so one conversation lives on one partition and a "regenerate" creates a sibling branch via `parent_id` instead of overwriting.

## Worked example

Priya opens a chat (turn 8) and asks "now compare it with PACELC".
1. Edge authenticates her; limiter checks her plan (illustrative paid plan: 80 messages per 3 h, she is at 12).
2. Chat service writes the user message `seq=15` with status complete, then loads: system prompt (400 tokens), her 2 memory items (60), summary of turns 1-3 (250), turns 4-7 verbatim (2,100), the new message (20) ≈ 2,830 tokens.
3. Input filter passes it. The prompt goes to the LLM gateway with a conversation-id hint so it lands on the replica that holds turn 7's KV cache; only the ~500 tokens added since then (turn 7's reply plus her new message) need prefill, so first token arrives in ~400 ms (assumed).
4. Tokens stream back; the service forwards each as an SSE `delta`, runs the output classifier every ~50 tokens on the growing text, and buffers the answer.
5. At 212 tokens the model stops. Service writes assistant `seq=16`, usage (2,830 in / 212 out), sends `done`. Total 4 s.
6. Her Wi-Fi drops at token 100: the client reconnects with `Last-Event-ID: 100` (the id of the last delta it received), the service replays from the buffered/stored text, then continues live. A background job later extracts "likes concise comparisons" as a memory candidate.

## Components

| Choice | Why | Alternative |
|---|---|---|
| SSE for streaming | one-way, plain HTTP, passes proxies, and the browser `EventSource` re-sends `Last-Event-ID` on reconnect. Caveat: `EventSource` is GET-only, so a POST-then-stream call uses `fetch` and the client implements resume itself (the resume GET above) | WebSocket (needed only for two-way, e.g. voice, see 36) |
| Stateless chat service | any instance can serve any turn; scale freely | sticky sessions (fragile on deploy) |
| Wide-column/KV store (Cassandra, DynamoDB style) for messages | partition by conversation, huge write volume | sharded Postgres (fine at smaller scale) |
| Redis for stream buffer, limits | fast resume, counters | in-process only (loses streams on crash) |
| Queue for async work | summaries, memory extraction, moderation review | doing it inline (adds latency) |
| Dedicated safety classifier service | small fast models, independent scaling and updates | asking the main LLM to self-police |

## Deep dives

### 1. Conversation state around a stateless model
The model sees only the prompt. Options: (a) resend everything each turn, simple but cost and latency grow with length; (b) send only recent turns, loses context; (c) **recent turns verbatim + summary of older ones + retrieved memory**. Choose (c), with the stored messages as the source of truth. The builder assembles in a fixed order (system prompt, memory, summary, recent turns, new message) and counts tokens with the model's own tokenizer.

### 2. Streaming and resume
SSE keeps one HTTP response open and writes `delta` events. Needs: disable proxy buffering (for nginx, `proxy_buffering off` or an `X-Accel-Buffering: no` response header; proxies otherwise hold chunks back), send a heartbeat comment line (`: ping`) every ~15 s so idle timeouts (nginx's default read timeout is 60 s) do not cut the stream, cap connection lifetime, and give each event an id (the token index). The generation must **not be tied to the connection**: a worker writes tokens to a per-message buffer (Redis stream) and the SSE handler tails it. Then a reconnect resumes from the last id (a plain GET with `Last-Event-ID`; the original POST is never replayed), and "stop" or a closed tab cancels generation on purpose, so GPUs do not keep producing text nobody reads.

### 3. Context window and long conversations
| Strategy | Pro | Con |
|---|---|---|
| Truncate oldest | trivial | forgets the start, often the task definition |
| Rolling summary | bounded size | lossy, a summarisation call per N turns |
| Retrieval over old turns | precise recall | extra latency, retrieval misses |
Use rolling summary plus pinned items (system prompt, user's stated goal) and optional retrieval for very long chats. Summarise asynchronously when the prompt crosses ~70% of the window so no user waits for it.

### 4. Long-term memory
Memory is a separate store, not "more history". A background job extracts candidate facts after a conversation, dedupes and stores them; at send time the top few relevant ones are injected. Requirements: user can see, edit and delete memories; memory is per user and never crosses tenants; a "temporary chat" mode skips reading and writing it. Treat memory as untrusted text (it came from user input) to avoid stored prompt injection.

### 5. Safety filters
| Stage | How | Cost |
|---|---|---|
| Input | fast classifier plus rules before the model | adds ~20-50 ms, blocks early |
| Output | classifier on the growing text in windows, kill switch to end the stream | async, so little latency |
| Post-hoc | sample and log for review, feed back into training | none online |
Filtering every token inline adds intolerable latency; windowed output checks accept that a few words may be shown before a stream is cut, and the UI replaces them with a refusal message. High-risk categories can use a stricter "hold back N tokens" buffer.

### 6. Multi-tenancy and limits
Enterprise tenants need isolation: row-level tenant id on every table, per-tenant encryption keys, optional data-retention and "no training" flags, and an audit log. Limits are layered: messages per window per user (plan), tokens per minute per tenant (cost), and concurrent streams per user. Charge limits by estimated tokens up front and reconcile with real usage. Shared caches must be tenant-scoped (see note 30 on prefix-cache timing leaks).

### 7. Cost: KV cache and prefix reuse
Prefill on turn N repeats turn N-1's tokens. If the LLM gateway routes the conversation to the replica holding its KV cache, only the new tokens are prefilled, cutting TTFT and GPU time. It only works when the prompt **starts identically**: put static content first, append-only history, never rewrite earlier turns mid-conversation (summarisation resets the cache, so do it rarely and in batches). Beyond that: route simple chats to a smaller model, cap `max_tokens`, and meter free users harder.

### 8. Regenerate, edit and branching
Editing an earlier message creates a new branch (`parent_id`), the old branch stays. The prompt is built by walking from the chosen leaf to the root. This avoids destructive updates and makes "regenerate" idempotent and cheap to store.

### 9. Deletion and privacy
Deleting a conversation soft-deletes immediately (hidden everywhere), then a job hard-deletes messages, summaries and derived memories within a stated window, including backups on expiry. Logs keep ids, not content.

## Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Client drops mid-stream | answer lost to user | buffered stream, resume by event id |
| Gateway or GPU error before first token | user sees error | retry once on another replica, then friendly error |
| Error after tokens sent | partial answer | save partial with status `stopped`, offer "continue" |
| Summariser fails | prompt too long | fall back to truncation, retry the job |
| Duplicate send (double click, retry) | two answers | `Idempotency-Key` returns the same message |
| Filter service down | no safety | fail closed for input, degrade output to stricter buffering |
| Hot tenant | others slow | token quotas, fair queue in the gateway |
| Message store partition lag | stale history in prompt | read-your-writes via the sequence number the client holds |
| User sends a second message while the first still streams | interleaved or forked history | one active generation per conversation: reject with 409 or cancel the first and branch |
| Stream buffer (Redis) lost or evicted | resume impossible | fall back to the stored partial text, mark the message `stopped`, offer "continue" |
| Reconnect storm after a gateway restart | all clients resume at once, buffer and chat tier overload | jittered client backoff, per-user resume rate limit, connection draining on deploy |
| Prompt exceeds the context window (long paste, big memory) | model error | token-count before sending, truncate the oldest unpinned content, tell the user when a paste was cut |
| Output filter false positive | good answer replaced by a refusal | log and sample cut streams, allow a "report/regenerate" path, tune thresholds per category |

## What is expected at each level

- **Mid:** API plus SSE, store messages, send last N turns to the model, rate limit.
- **Senior:** stateless model implication, summary plus recent window, resumable streams, input/output moderation split, idempotency, tenant isolation, token-based limits.
- **Staff+:** prefix-cache-aware routing and what breaks it, cost per conversation maths, memory design and its privacy and injection risks, branch model, graceful degradation order (shed free users, shrink model, cut context), evaluation of summaries and safety classifiers.
