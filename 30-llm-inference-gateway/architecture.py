import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
from lanes import build

TITLE = "Design an LLM serving platform"
SUB = "Gateway for auth, quotas and routing · batching GPU servers · cache and fallback"
lanes = [
 {"name": "REQUEST PATH", "color": "#1a73e8",
  "nodes": [("Client apps", "user", "actor", "chat · API · agents"),
            ("Gateway", "lb", "network", "auth · per-tenant token\nquota · rate limit"),
            ("Cache", "bolt", "data", "exact + prefix cache"),
            ("Router", "policy", "compute", "model, region, priority;\nfallback on failure"),
            ("GPU inference pool", "sparkle", "ai", "continuous batching,\nstreams tokens back")],
  "edges": [(0, "request", "Requests carry tenant, model name and max tokens; responses stream over SSE"),
            (1, "allowed", "Quota is counted in tokens, not requests, because cost scales with tokens"),
            (2, "miss", "Identical deterministic requests (per tenant) hit the response cache; shared system-prompt prefixes reuse the KV cache on the GPU"),
            (3, "route", "Interactive traffic goes to a latency-optimised pool (prefer replicas already holding the prompt prefix); batch jobs to cheaper idle capacity")]},
 {"name": "CAPACITY", "color": "#00897b",
  "nodes": [("Queue depth + GPU util", "chart", "ops", "time-to-first-token,\ntokens/s"),
            ("Autoscaler", "run", "compute", "scales on queue,\nnot CPU"),
            ("Model registry", "registry", "data", "versions · canary %")],
  "edges": [(0, "signal", "Queue depth and time-to-first-token drive scaling; GPUs start slowly, so keep warm headroom"),
            (1, "deploy", "New model versions roll out as a canary with quality and latency checks before full traffic")]},
]
NOTES = ["Two latency numbers matter: time to first token (queueing + prompt processing) and tokens per second (decode)",
         "Throughput comes from continuous batching and KV-cache memory management, not from more requests per GPU process",
         "Overload policy: shed batch traffic first, then degrade to a smaller model, never queue interactive requests unboundedly"]
build(os.path.join(os.path.dirname(__file__), "architecture.svg"), TITLE, SUB, lanes, notes=NOTES)
