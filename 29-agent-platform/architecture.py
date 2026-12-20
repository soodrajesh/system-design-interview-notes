import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
from lanes import build

TITLE = "Design an AI agent platform"
SUB = "Model plans · tools act · sandbox contains · every step is logged and resumable"
lanes = [
 {"name": "AGENT RUN", "color": "#1a73e8",
  "nodes": [("User / trigger", "user", "actor", "chat, schedule,\nwebhook"),
            ("Orchestrator", "run", "compute", "loop: plan → act →\nobserve; step budget"),
            ("LLM", "sparkle", "ai", "chooses next tool call"),
            ("Tool gateway", "shield", "security", "authz · schema check ·\napproval for risky calls"),
            ("Tools + sandbox", "pod", "compute", "APIs · search · code\nrun in isolated container")],
  "edges": [(0, "task", "A run starts from a user request or an event with a goal and a spending budget"),
            (1, "prompt", "Each loop sends goal, history and tool descriptions to the model"),
            (2, "tool call", "Model output is a structured tool call, never executed directly"),
            (3, "execute", "Gateway checks the caller's permissions, validates arguments and asks a human before irreversible actions")]},
 {"name": "RISKY ACTION  ·  human approval", "color": "#F29900",
  "nodes": [("Tool gateway", "shield", "security", "policy says: needs approval"),
            ("Approval service", "policy", "compute", "run paused; sandbox\nreleased while waiting"),
            ("Human reviewer", "user", "actor", "approves exact\nvalidated arguments"),
            ("Tool call", "pod", "compute", "runs with idempotency\nkey run id + step id")],
  "edges": [(0, "hold", "Money, deletion and external messages never run on the model's say-so"),
            (1, "ask", "Approval request shows what will happen; it times out if nobody answers"),
            (2, "approve", "Only the approved arguments execute; the key makes a retry return the first result")]},
 {"name": "STATE + SAFETY", "color": "#d93025",
  "nodes": [("Orchestrator", "run", "compute", "logs decision before,\nresult after each tool"),
            ("Run log", "db", "data", "every step, input,\noutput, cost"),
            ("Queue + workers", "pipeline", "compute", "resume after crash,\nlong tasks"),
            ("Evals + monitoring", "chart", "ops", "success rate · cost ·\nloops · injection tests")],
  "edges": [(0, "append", "Each step is persisted before the next, so a crashed run resumes instead of repeating side effects"),
            (1, "resume", "Long runs execute on workers; tool calls carry idempotency keys"),
            (2, "metrics", "Replay logged runs against new prompts or models to catch regressions")]},
]
NOTES = ["Treat tool output and web pages as untrusted: they can contain prompt injection, so tools get least privilege and no ambient credentials",
         "Hard limits: max steps, max tokens, max spend, wall-clock timeout; a runaway loop is the most common failure",
         "Start with a fixed workflow and add model-driven branching only where it earns its keep"]
build(os.path.join(os.path.dirname(__file__), "architecture.svg"), TITLE, SUB, lanes, notes=NOTES)
