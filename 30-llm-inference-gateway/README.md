# Design an LLM serving platform

**Source:** none. Written from general design knowledge, not summarised from a video or article, so treat it as one reasonable answer. The per-token and per-GPU figures are planning assumptions to show the method; real numbers depend on the model, hardware and software, so measure. Listed in [ROADMAP.md](../ROADMAP.md) as priority 12.

![architecture](architecture.png)

## Scope

- **In:** an internal platform serving several language models to many product teams ("tenants") through one API: streaming responses, per-tenant quotas, routing and fallback, autoscaling, safe rollout of new model versions.
- **Out:** training and fine-tuning, the products built on top, prompt engineering.
- **Non-functional:**
  - **Latency:** time to first token (TTFT) under ~1 s for interactive chat; steady streaming after that.
  - **Throughput and cost:** GPUs are the expensive resource, so keep them busy.
  - **Fairness:** one tenant's burst cannot starve others.
  - **Availability:** survive a bad GPU node, a bad model version, or an overloaded region.

## Why this is not an ordinary web service

- A request is **long and variable**: 200 ms or 60 s depending on output length.
- Cost scales with **tokens**, not requests.
- A GPU holds **state per request** (the KV cache), and that memory, not compute, often limits how many requests run at once.
- Capacity is **slow and scarce**: a replica loads tens of GB of weights and takes minutes to start.

## Two phases of every request

| Phase | What happens | Bottleneck | User sees |
|---|---|---|---|
| **Prefill** | the model reads the whole prompt in parallel, builds the KV cache | compute | time to first token (TTFT) |
| **Decode** | generates one token at a time, each reading the whole KV cache and the weights | memory bandwidth | time per output token (TPOT); its inverse is tokens per second |

Both belong in the SLO, for example "p95 TTFT < 1 s, p95 > 30 tokens/s". Long prompts hurt TTFT, long answers occupy memory for longer.

## Estimates (worked, with assumptions)

Assume a 70B-parameter model.

| Item | Math | Result |
|---|---|---|
| Weights | 70B × 2 B (fp16) | ~140 GB, so at least 2 × 80 GB GPUs; 8-bit quantisation halves it to ~70 GB |
| KV cache per token | 2 (K and V) × 80 layers × 8 KV heads × 128 dims × 2 B = 327,680 B (assumes grouped-query attention, as in Llama-70B-class models) | ~0.33 MB per token (0.31 MiB); with full multi-head attention (64 KV heads) it would be 8x, ~2.6 MB |
| KV cache per request | 4,000 tokens × 0.33 MB | ~1.3 GB |
| Concurrent requests per replica | a 4-GPU replica has 4 × 80 = 320 GB; at ~90% usable = 288 GB, minus 140 GB weights and ~10 GB activations = ~140 GB spare; 140 ÷ 1.3 | ~100 requests at once |
| Load | 500 requests/s × 300 output tokens | 150k output tokens/s |
| Replicas | assume ~3k output tokens/s per 4-GPU replica (measure this) → 150k ÷ 3k | ~50 replicas, ~200 GPUs |
| Cross-check (Little's law) | 500 req/s × 10 s each (300 tokens at 30 tokens/s) = 5,000 requests in flight; ÷ ~100 per replica | ~50 replicas, consistent; also 100 requests × 30 tokens/s = 3k tokens/s per replica |

One long request breaks the average: a 128k-token context needs 128,000 × 0.33 MB ≈ 42 GB of KV cache on its own, so long-context traffic needs its own pool or a context-length cap. Mixture-of-experts or latent-attention models change both the weight and KV maths, so redo it per model.

The lesson: **memory for the KV cache caps concurrency**, which caps throughput, which sets GPU count. Techniques below (paged cache, quantisation, prefix reuse, batching) are all ways of fitting more requests in the same memory.

## API

OpenAI-style chat API, so clients and SDKs work unchanged:

```
POST /v1/chat/completions
Authorization: Bearer <tenant key>
{"model":"assistant-large","messages":[...],"max_tokens":500,"stream":true,"temperature":0.2}

→ 200 text/event-stream
   data: {"choices":[{"delta":{"content":"Hel"}}]}
   ...
   data: {"usage":{"prompt_tokens":1820,"completion_tokens":212}}
→ 429 {"error":"tenant token quota exceeded"}   Retry-After: 7
→ 503 when overloaded and the request was shed
```

## Request path, step by step

1. **Gateway:** authenticate the tenant, check the model is allowed, validate `max_tokens`.
2. **Admission and quota:** reserve `prompt tokens + max_tokens` against the tenant's token-per-minute budget (a token bucket); refund the unused part afterwards. Counting tokens, not requests, matches cost. Over quota → 429.
3. **Cache check** (see deep dive 5).
4. **Router:** choose model, region and pool (interactive vs batch), preferably a replica that already holds this prompt's prefix.
5. **Inference server:** adds the request to the running batch; streams tokens back through the gateway as SSE.
6. **Accounting:** on completion, record real usage for billing and quotas; export metrics.
Client disconnects must cancel generation promptly or you keep paying for tokens nobody reads.

## Deep dives

### 1. Continuous batching

Static batching waits for a full batch and everyone waits for the longest answer. **Continuous batching** adds new requests to the running batch at each decode step and removes finished ones immediately, keeping the GPU busy and TTFT low. It is the single biggest throughput win and comes with modern inference servers (vLLM, SGLang, TensorRT-LLM and similar), so use one, do not build one.

### 2. KV-cache memory

Contiguous per-request allocation wastes memory through fragmentation. **Paged attention** stores the cache in fixed-size blocks allocated on demand, which raises concurrency substantially. Quantising weights and the KV cache (8-bit and lower) and **speculative decoding** (a small draft model proposes tokens, the big model verifies several at once) raise tokens per GPU further. Mention the quality check you would run for any quantisation.

### 3. Prefill vs decode, and disaggregation

Because prefill is compute-bound and decode is bandwidth-bound, one long prompt can stall everyone's decoding on the same GPU. Mitigations: **chunked prefill** (interleave prefill in slices), or **disaggregated serving**: separate prefill and decode pools with the KV cache transferred between them, each scaled and tuned independently. By late 2026 it is a supported mode in open serving stacks (vLLM, SGLang, NVIDIA Dynamo, llm-d), but it needs fast interconnect for the KV transfer, so say so and do not start there.

### 4. Routing

- **By model and priority:** interactive requests to a latency-optimised pool (smaller batches), batch jobs (evaluations, summarising a corpus) to a throughput pool or spare capacity.
- **By cache affinity:** many requests share a long system prompt or document. Send them to the replica that already holds that prefix's KV cache (consistent hashing on the prefix, or a router that tracks cache contents) to skip re-prefill. Plain round-robin throws this away.
- **By load:** route to the replica with the shortest queue or the most free KV memory, not the lowest CPU.
- **Fallback:** on timeout or error, retry on another replica (only before any tokens were sent), then on a smaller model if policy allows. After tokens were sent, the gateway can resume by sending the original prompt plus the text already streamed to another replica (prefix-cached, so cheap) and continuing.

### 5. Caching, and its tenant-safety trap

- **Prefix / KV cache** reuse is a big win for shared system prompts and RAG. But a shared prefix cache can **leak across tenants through timing** (a fast response reveals someone else's prompt was cached; published research from 2024-25 demonstrated this against real API providers, several of which shared caches globally at the time). Scope caches per tenant, or per trusted group.
- **Response cache** only for deterministic requests (temperature 0, identical prompt and parameters), keyed by tenant, with a TTL. Caching sampled outputs returns the same "random" answer to everyone.
- **Semantic cache** (similar, not identical, prompts) risks returning a wrong answer and is generally unsafe for anything that is not an FAQ.

### 6. Autoscaling

CPU is the wrong signal. Scale on **queue depth, KV-cache utilisation and TTFT**. Scale-up is slow (provisioning a GPU node, pulling and loading ~70-140 GB of weights takes minutes), so: keep **headroom** (target 60-70% utilisation), keep a **warm pool**, load weights from a fast local or regional cache, and use schedule-based scaling for predictable daily peaks. Scale-down is cheap but drain in-flight streams first.

### 7. Overload and fairness

When demand exceeds capacity, decide who loses *before* it happens:
1. Shed **batch** traffic first (return 429/503 with `Retry-After`).
2. Then degrade interactive traffic to a smaller or quantised model.
3. Bound queues: a request that has waited longer than the client timeout should be dropped, not served to nobody.
Per-tenant token quotas plus a **weighted fair queue** stop one tenant's burst from taking the whole pool; reserved capacity can be sold to critical tenants.

### 8. Safe rollout of a new model version

Deploy to a small replica set, send ~1-5% of traffic (canary), compare quality and safety metrics (an offline evaluation set plus online signals such as thumbs-down rate and refusal rate) and latency/cost against the old version, ramp up, keep the old version warm for instant rollback. A model change is a behaviour change, not just a binary change, so quality gates matter as much as error rates.

### 9. Observability

TTFT and tokens/s histograms per model and tenant, queue time, KV-cache utilisation, batch size, GPU utilisation and memory, error and shed rates, tokens in/out per tenant (billing), cache hit rate. Alert on TTFT p95 and queue age. GPU failures (ECC errors, a throttling node) are routine at this scale: health-check replicas and evict bad nodes automatically.

## Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| GPU or node fails mid-stream | request lost | client or gateway retries if no tokens were sent; otherwise surface an error with a resume option |
| Replica OOM from long requests | crash, others lost | admission control on `prompt + max_tokens`, cap context length |
| Cold start after a scale-up | latency spike | warm pool, headroom |
| Bad model version | quality regression | canary, automatic rollback on metrics |
| Region outage | capacity loss | multi-region with spare capacity and routing |
| One tenant floods | others slow | token quotas, fair queueing |
| One 100k+ token request | takes ~40 GB of KV cache, evicts or blocks others | per-model context cap, separate long-context pool, admission by KV budget |
| Client disconnects mid-stream | GPU keeps generating unread tokens | detect closed connection, abort the sequence |
| Streaming `usage` lost (connection drops) | under-billing | server-side accounting from the engine's own token counts, not the client stream |
| Tokenizer or model mismatch between gateway and engine | quota counted wrongly | count with the target model's tokenizer; reconcile after completion |
| Many tenants, many fine-tuned adapters | adapter loading thrashes memory | LoRA adapter hot-swap with per-replica adapter caching and affinity routing |

## What is expected at each level

- **Mid:** gateway, load balancer, GPU workers, streaming, rate limiting.
- **Senior:** token-based quotas, continuous batching, KV-cache as the limit, queue-based autoscaling, fallback and overload policy, canary.
- **Staff+:** prefill/decode trade-offs and disaggregation, cache-affinity routing and its tenant-isolation risk, capacity maths per GPU, cost per million tokens, evaluation gates for model changes.
