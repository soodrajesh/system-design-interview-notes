import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
from lanes import build

TITLE = "Design a ChatGPT-style conversational service"
SUB = "Stateless model · state lives in our service · stream tokens · filter both ways"
lanes = [
 {"name": "SEND A MESSAGE (STREAMED)", "color": "#1a73e8",
  "nodes": [("Browser / app", "user", "actor", "one SSE stream\nper answer"),
            ("Edge + auth", "lb", "network", "tenant · plan limits"),
            ("Chat service", "run", "compute", "stateless · owns the\nconversation logic"),
            ("Context builder", "pipeline", "compute", "system prompt · memory ·\nrecent turns + summary"),
            ("Safety filters", "shield", "security", "input check · output\nstream check"),
            ("LLM gateway", "bolt", "ai", "see 30-llm-inference-\ngateway")],
  "edges": [(0, "POST message", "Client sends one message with an idempotency key; the server replies with an SSE stream"),
            (1, "authed", "Tenant, user and plan limits are checked before any GPU work is reserved"),
            (2, "load state", "The service loads history and memory by conversation id; no state sticks to a server"),
            (3, "prompt", "The builder fits the prompt into the context window, keeping recent turns verbatim"),
            (4, "screened", "Input is screened before the model; output is screened while it streams, with a kill switch")]},
 {"name": "STATE AND RESUME", "color": "#188038",
  "nodes": [("Stream buffer", "pipeline", "data", "Redis stream per answer;\nresume by event id"),
            ("Message store", "db", "data", "append-only per\nconversation"),
            ("Memory + summaries", "registry", "data", "long-term facts · rolling\nsummary of old turns")],
  "edges": [(0, "persist", "Tokens are buffered for resume, and the finished (or stopped) answer is written to the message store"),
            (1, "compact", "A background job summarises old turns and extracts memories so the prompt stays small")]},
 {"name": "COST", "color": "#f9ab00",
  "nodes": [("LLM gateway", "bolt", "ai", "routes by conversation id"),
            ("Prefix KV cache", "chart", "ai", "reuse previous turn's\nGPU state"),
            ("Usage + quotas", "money", "ops", "tokens per tenant,\nper plan")],
  "edges": [(0, "reuse", "Routing to the replica holding the last turn skips re-reading the history"),
            (1, "meter", "Real token counts (fresh vs cached) from the gateway feed billing and rate limits")]},
]
NOTES = ["The model is stateless: every request re-sends the full prompt, so 'memory' is something we assemble and pay for each turn",
         "Persist the user message before generation and the answer as it completes; a dropped stream must be resumable from the store",
         "Prefix caching makes turn N+1 cheap only if its prompt starts with exactly turn N's prompt; reordering or editing history breaks it"]
build(os.path.join(os.path.dirname(__file__), "architecture.svg"), TITLE, SUB, lanes, notes=NOTES)
