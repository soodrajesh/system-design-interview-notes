# Design an AI agent platform

**Source:** none. Written from general design knowledge. Listed in [ROADMAP.md](../ROADMAP.md) as priority 12.

![architecture](architecture.png)

## Scope

- **In:** run model-driven agents that call tools (APIs, search, code execution) to complete a goal; long-running and scheduled runs; human approval for risky actions.
- **Out:** model training, prompt-authoring UI.
- **Non-functional:** bounded cost, safe side effects, resumable, observable.

## Design in one minute

An orchestrator loops: send goal, history and tool list to the model; the model returns a structured tool call; the **tool gateway** checks permissions and arguments (and asks a human for irreversible actions); the tool runs, usually in a sandbox; the result goes back into the history. Each step is written to a run log before the next one starts.

## Deep dives

- **Durability:** persist every step; long runs execute on queue workers; on a crash, resume from the log. Tool calls carry idempotency keys so a retry does not repeat a side effect.
- **Safety:** least-privilege credentials per run, sandboxed code execution with no network by default, treat tool output as untrusted (prompt injection), human approval for payments, deletes and external messages.
- **Limits:** max steps, tokens, spend and wall-clock time per run; detect repeated identical calls.
- **Observability and evals:** trace every step, track success rate, cost and loops, replay logged runs against new prompts or models.
- **Tool protocol:** expose tools through MCP servers behind the gateway so tools are discoverable and swappable; authenticate with per-user, short-lived, scoped tokens (OAuth) rather than a shared service key, and pin or review tool descriptions since they are also prompt input. Agent-to-agent calls (A2A) get the same treatment: treat the other agent as an untrusted tool.
- **Durable execution:** a workflow engine (Temporal and similar) can replace the hand-built run log plus queue; the design requirement (deterministic replay, idempotent side effects) is the same.
- **Context management:** history grows every step, so summarise or compact old turns, truncate large tool outputs and keep large artefacts outside the prompt; delegate sub-tasks to sub-agents with their own fresh context and budget.
- **Simplify first:** a fixed workflow with one or two model calls is cheaper and more reliable; add a free-running loop only where the path cannot be known ahead.
