# Design an LLM serving platform

**Source:** none. Written from general design knowledge. Listed in [ROADMAP.md](../ROADMAP.md) as priority 12.

![architecture](architecture.png)

## Scope

- **In:** serve several hosted models to many internal tenants through one API with streaming, quotas and fallback.
- **Out:** training, fine-tuning pipelines.
- **Non-functional:** low time-to-first-token, high GPU utilisation, fair sharing, graceful overload.

## Design in one minute

A **gateway** authenticates, enforces per-tenant token quotas and rate limits; a **cache** serves repeated prompts; a **router** picks model, region and pool and falls back on failure; **GPU servers** use continuous batching and stream tokens back over SSE. An autoscaler watches queue depth and time-to-first-token.

## Deep dives

- **Metrics:** time to first token (queueing plus prompt processing) and tokens per second (decode); both belong in the SLO.
- **Throughput:** continuous batching and KV-cache memory (paged attention in vLLM, SGLang, TensorRT-LLM) dominate; prefix caching helps when many requests share a long system prompt. Quantisation (FP8 and lower) and speculative decoding raise tokens per GPU.
- **Prefill vs decode:** prefill is compute-bound and sets time to first token, decode is memory-bandwidth-bound and sets tokens per second. Large deployments disaggregate them into separate pools and move the KV cache between them.
- **Routing:** route by KV-cache affinity (send a request to the replica already holding its prefix) rather than plain round-robin; the Kubernetes Gateway API Inference Extension and llm-d / Dynamo-style routers do this.
- **Caching:** a response cache is only safe for deterministic requests (temperature 0) and must be keyed per tenant; prefix and KV caches must also be tenant-isolated, since shared caches leak through timing.
- **Quotas:** count tokens (input plus output cap), since cost scales with tokens, not requests.
- **Overload:** shed batch traffic first, degrade to a smaller model, never queue interactive requests without bound.
- **Rollout:** canary a new model version with quality and latency checks; keep the old one warm for rollback.
- **Scaling:** GPUs start slowly, so scale on queue depth and keep headroom rather than reacting to CPU.
