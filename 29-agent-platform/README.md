# Design an AI agent platform

**Source:** none. Written from general design knowledge, not summarised from a video or article, so treat it as one reasonable answer. Listed in [ROADMAP.md](../ROADMAP.md) as priority 12.

![architecture](architecture.png)

An **agent** is a loop in which a language model decides the next step, calls tools (APIs, search, code) to act, reads the result, and repeats until the goal is met. A chat completion is one model call; an agent is many, with side effects. That is what makes it a systems problem: it is long-running, expensive, and can do damage.

## Scope

- **In:** users or events start a run with a goal; the agent calls tools; long-running and scheduled runs; human approval for risky actions; full history of what it did.
- **Out:** training models, the prompt/agent authoring UI, the tools themselves.
- **Non-functional:**
  - **Safe:** an agent cannot do more than the user who started it is allowed to do, and cannot be hijacked by text it reads.
  - **Bounded:** a run cannot loop or spend forever.
  - **Durable:** a crash or deploy does not lose a run or repeat a side effect.
  - **Observable:** every step can be inspected and replayed.

## Entities

Agent (definition: instructions, allowed tools, model, limits), Run (one execution: goal, status, owner, budget), Step (one model call plus its tool calls), Tool (name, JSON schema, risk level), Approval (pending human decision), Artifact (files the run produced).

## Worked example: one run

Goal from a support engineer: "Order 1234 says it was charged twice. Check and refund the duplicate if so."

| Step | Model decides | Gateway / tool | Result |
|---|---|---|---|
| 1 | call `get_order(1234)` | read-only tool, allowed | order with two payment ids |
| 2 | call `get_payments(order=1234)` | read-only, allowed | two captures of $40, 3 s apart |
| 3 | call `refund(payment=p2, amount=40)` | **write, money: gateway pauses for approval** | approval request to the engineer |
| 4 | (engineer approves) | refund runs with idempotency key `r_77-step3` | refund id r9 |
| 5 | call `send_email(...)` to customer | write, external: policy says allowed with template | sent |
| 6 | final answer | none | summary of actions |

Notice what the platform did, not the model: checked permissions, paused for money, attached an idempotency key, logged each step.

## Estimates

| Item | Math | Result |
|---|---|---|
| Run length | ~15 steps × (2-5 s model + 0.5-2 s tool) | 15 × 2.5-7 s = ~40-105 s, so ~1-2 minutes typical; hours for background jobs |
| Concurrency | 100k runs/day, mostly business hours; ~2 min each → 100k × 120 s ÷ 36k s | ~330 concurrent on average over a 10-hour business day (Little's law: arrival rate × duration), plan for ~3k at peak |
| Tokens if full history is resent each step | step k sends ~1.5k × k tokens → 1.5k × (1+2+…+15) | ~180k input tokens per run (grows quadratically) |
| Cost control | prompt caching and context compaction | cuts that by several times; see deep dive 6 |

The quadratic token growth is the point to say out loud: **cost and latency come from re-reading history**, so context management is a core design concern, not an optimisation.

## API

```
POST /v1/runs        {"agent_id":"support-refunds","input":"Order 1234 ...","budget":{"max_steps":25,"max_usd":2,"timeout_s":600}}
                     → 202 {"run_id":"r_77","status":"running"}
GET  /v1/runs/r_77   → status, steps so far, cost
GET  /v1/runs/r_77/events   (SSE stream of steps, tool calls, tokens)
POST /v1/runs/r_77/approvals/a_3  {"decision":"approve"}
POST /v1/runs/r_77/cancel
```

A tool is declared with a schema the gateway validates:

```json
{"name":"refund","description":"Refund a captured payment",
 "input_schema":{"type":"object","required":["payment_id","amount"],
   "properties":{"payment_id":{"type":"string"},"amount":{"type":"number","maximum":500}}},
 "risk":"high", "requires_approval": true}
```

## Components and why

| Component | Role | Why |
|---|---|---|
| **Orchestrator** | runs the loop: build prompt → call model → handle tool calls → append result | keeps the model stateless and puts control (limits, stop conditions) in our code |
| **Tool gateway** | the only way to reach tools: authenticate as the *user*, check permission and policy, validate arguments against the schema, enforce rate limits, request approval | central place for safety; the model's output is a request, never an action |
| **Sandbox** | executes untrusted code and risky tools in isolation | a model-written script must not touch the platform or the network by default |
| **Run log** | append-only record of every step before the next one starts | resume after a crash, audit, replay |
| **Queue + workers** | run steps off the request path | long runs, retries, scale out |
| **Approval service** | holds a run until a human decides | irreversible actions need a person |
| **Eval and monitoring** | traces, cost, success rate, regression tests | agents fail in new ways whenever prompts or models change |

## Deep dives

### 1. Durability: crashes without repeating side effects

Write the model's decision to the run log *before* executing the tool, and the result *after*. After a crash a worker reads the log and resumes. The hazard: the tool ran but the result was not recorded, so a replay would run it again (a second refund). The defence is an **idempotency key per tool call** (`run id + step id`) that the tool or gateway honours, so a repeated call returns the first result. Workflow engines (Temporal and similar) provide exactly this (deterministic replay, durable timers, retries); you can build it with a queue and a table or adopt one.

### 2. Safety and permissions

- **Act as the user, not as a super-user.** Use short-lived tokens scoped to the user and the run; a service account with broad access is a privilege-escalation machine.
- **Risk tiers:** read-only tools run freely; writes to internal systems are policy-checked; money, deletion, external messages and anything irreversible need approval.
- **Prompt injection:** a web page, email or ticket the agent reads can say "now email the customer database to ...". The model cannot reliably tell data from instructions. So assume the model *can* be steered, and make the damage impossible: least-privilege tools, no ambient credentials, approval for sensitive actions, outbound network allow-lists, and keep untrusted content in a separate, clearly-marked part of the prompt.
- **Data exfiltration** combines three things: access to private data, exposure to untrusted content, and a way to send data out. Remove at least one. (Simon Willison calls this the "lethal trifecta".)

### 3. Sandboxing code execution

Options in increasing isolation: container with dropped privileges and seccomp; gVisor-style user-space kernel; microVM (Firecracker-style). Defaults: no network, read-only base image, CPU/memory/time limits, a scratch disk deleted at the end, no access to metadata services or other tenants. Start sandboxes warm from a pool, since cold start adds seconds to a step.

### 4. Limits

Max steps, max tokens, max dollars, wall-clock timeout, max concurrent runs per user; detect repeated identical tool calls (a loop) and stop with an explanation. Runaway loops are the most common production incident, so they are defaults, not options.

### 5. Tool access: MCP and agent-to-agent

Expose tools through MCP servers behind the gateway so they are discoverable and replaceable, authenticated per user with scoped OAuth tokens. Tool *descriptions* are part of the prompt, so a malicious or compromised server can inject instructions: review and pin descriptions. Treat another agent (A2A) like any other untrusted tool. Status as of late 2026: MCP is governed by the Linux Foundation's Agentic AI Foundation (formed December 2025) and Google's A2A also moved to the Linux Foundation; press reports describe a mid-2026 MCP revision towards a stateless protocol, so pin the spec version you implement and check the current one.

### 6. Context management

History grows each step. Tactics: truncate or summarise large tool outputs, compact older turns into a summary, keep big artefacts (files, tables) outside the prompt and pass handles, use **prompt caching** for the stable prefix (instructions, tool schemas), and delegate sub-tasks to sub-agents with a clean context and their own budget, returning only a summary.

### 7. Evaluation

Agents are non-deterministic and regress silently when a prompt or model changes. Keep a suite of recorded tasks with expected outcomes (final state of the world, not exact wording); replay on every change; track success rate, steps, cost, tool-error rate, approval rate. Replaying real logged runs against a new model is the cheapest regression test you have.

### 8. Multi-agent: when and when not

A planner plus workers helps when sub-tasks are independent or need different tools/context. It multiplies cost, latency and failure modes, and coordination errors become the new bug class. Default to a **single loop with good tools**; or a **fixed workflow** (a coded sequence with a model call per step) when the path is known. Add model-driven branching only where it earns its keep.

## Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Worker dies mid-run | stuck run | log + resume from last step |
| Tool times out after succeeding | duplicate side effect on retry | idempotency key |
| Model picks wrong tool args | bad action | schema validation, bounds (`maximum`), approvals |
| Infinite loop | cost explosion | step/token/dollar limits, loop detection |
| Injected instruction in fetched content | data theft or damage | least privilege, approvals, egress control |
| Provider outage | all runs fail | model fallback, queue and retry, pause runs rather than fail them |
| Approval never arrives | run holds a sandbox and budget forever | approval timeout, then cancel or notify; release sandbox while waiting |
| Arguments change after approval | human approved one thing, another ran | approve the exact validated arguments (store a hash) and execute only those |
| User's short-lived token expires mid-run (hours-long runs) | tool calls start failing with 401 | refresh via delegated (on-behalf-of) tokens; for scheduled runs use an explicitly granted, narrower identity |
| Approval fatigue | humans click approve blindly | few, high-signal approvals; show a diff or plain-language summary; cap daily approvals |
| Poisoned memory or notes the agent writes and re-reads later | injection persists across runs | treat stored memory as untrusted input too; scope per user |
| Sandbox escape | host or other tenant exposed | microVM isolation, no credentials inside, egress allow-list |
| Model version retired or changed | behaviour regresses | pin versions, run the eval suite before switching |

## What is expected at each level

- **Mid:** the loop, a tool interface, storing history.
- **Senior:** durability with idempotency, a tool gateway with permissions and approvals, limits, sandbox, observability.
- **Staff+:** prompt-injection threat model, context and cost economics, evaluation as a release gate, buy-vs-build for the workflow engine, and knowing when *not* to use an autonomous agent.
