import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
from lanes import build

TITLE = "Design a personal AI assistant with long-term memory"
SUB = "Recall on every turn · extract after the chat · user can see and delete it all"
lanes = [
 {"name": "READ PATH (every turn)", "color": "#1a73e8",
  "nodes": [("User message", "user", "actor", "chat or scheduled\ntask"),
            ("Chat orchestrator", "run", "compute", "builds prompt\nruns tools"),
            ("Recall service", "filter", "compute", "embed · per-user\nsearch · rerank"),
            ("Memory store", "db", "data", "facts + vector index\npartitioned by user"),
            ("LLM", "sparkle", "ai", "profile + top-k\nmemories in prompt"),
            ("Connector gateway", "key", "security", "calendar · email\nscoped OAuth")],
  "edges": [(0, "send", "The user sends a message, or the scheduler starts a task as that user"),
            (1, "recall", "The orchestrator asks for memories relevant to this message, unless memory is off for this chat"),
            (2, "search", "Query embedding plus keyword search with a mandatory user_id filter, similarity floor and recency weighting"),
            (3, "top-k", "About 8 memories and a 300-token profile card, roughly 700 tokens, are added after the cached prefix"),
            (4, "tool call", "Tool calls go through the gateway with the user's own scoped tokens; approvals as in the agent platform")]},
 {"name": "WRITE PATH (async)", "color": "#188038",
  "nodes": [("Idle conversation", "pipeline", "compute", "event after\n10 min quiet"),
            ("Extractor", "sparkle", "ai", "small LLM: candidate\nfacts, user text only"),
            ("Safety filter", "shield", "security", "no secrets · no\ninstruction-like text"),
            ("Consolidator", "policy", "compute", "ADD · UPDATE ·\nSUPERSEDE · NOOP"),
            ("Memory store", "db", "data", "rows + embeddings\n+ audit events")],
  "edges": [(0, "extract", "When a conversation goes idle a job reads it and proposes atomic facts with type, confidence and source message"),
            (1, "check", "Candidates from tool output or web pages are dropped; secrets, sensitive categories and imperative text are blocked"),
            (2, "match", "Each survivor is compared with its 5 nearest existing memories"),
            (3, "write", "Duplicates are ignored, contradictions mark the old fact superseded, and the profile card is rebuilt")]},
 {"name": "USER CONTROL + PRIVACY", "color": "#d93025",
  "nodes": [("Memory page", "user", "actor", "view · edit · delete\nexport · pause"),
            ("Memory API", "lb", "network", "tombstone first"),
            ("Erasure job", "wall", "security", "rows · index · caches\nbackups ledger"),
            ("Audit log", "registry", "data", "who changed what")],
  "edges": [(0, "change", "Users see which memories were used on a reply and can edit or delete any of them"),
            (1, "delete", "A tombstone makes the memory unrecallable immediately; hard delete follows within 24 hours"),
            (2, "record", "Every add, update and delete is logged, including proof that a GDPR erasure finished")]},
]
NOTES = ["Scale: 10M daily users, ~3k turns/s at peak; recall must be an indexed lookup (under 100 ms), never an LLM call",
         "Extraction is async per conversation, not per message: about 10x cheaper and sees corrections made later in the chat",
         "Memory is data, never instructions; actions still pass the tool gateway, so a poisoned memory cannot grant permissions"]
build(os.path.join(os.path.dirname(__file__), "architecture.svg"), TITLE, SUB, lanes, notes=NOTES)
