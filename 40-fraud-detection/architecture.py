import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
from lanes import build

TITLE = "Design a real-time fraud detection system"
SUB = "Score before approval in ~100 ms · rules + model · fresh features · late, biased labels"
lanes = [
 {"name": "DECISION PATH (synchronous, p99 < 100 ms)", "color": "#d93025",
  "nodes": [("Payment service", "run", "compute", "auth request"),
            ("Risk API", "lb", "network", "timeout budget\nfail-open policy"),
            ("Feature fetch", "bolt", "data", "online store +\nlive request fields"),
            ("Rules + model", "sparkle", "ai", "hard rules, then\nGBM score"),
            ("Decision engine", "policy", "compute", "approve · step-up ·\nreview · decline"),
            ("Decision log", "pipeline", "data", "features + score\n+ rule hits")],
  "edges": [(0, "score", "Payment service calls the risk API with the transaction before it approves"),
            (1, "fetch", "Pull precomputed velocity and history features by card, device and IP key, in parallel, with a per-call timeout"),
            (2, "evaluate", "Hard rules (blocklists, impossible travel) run first, then the model scores the full feature vector"),
            (3, "decide", "Score and rule hits map to an action using cost-based thresholds per segment"),
            (4, "log", "Every decision is stored with the exact feature values used, for audit, training and replay")]},
 {"name": "LEARNING PATH (asynchronous)", "color": "#1a73e8",
  "nodes": [("Event stream", "pipeline", "compute", "transactions, logins,\nchargebacks"),
            ("Stream jobs", "run", "compute", "1 min / 1 h / 24 h\nsliding aggregates"),
            ("Feature store", "db", "data", "online (KV) +\noffline (lake)"),
            ("Training + eval", "chart", "ai", "point-in-time join,\nlate labels"),
            ("Shadow / canary", "shield", "ops", "champion vs\nchallenger")],
  "edges": [(0, "aggregate", "Streaming jobs keep rolling counts and sums per entity"),
            (1, "write", "Same feature definitions write to the online store (serving) and the offline store (training)"),
            (2, "train", "Training reads features as they were at decision time, joined to labels that arrive weeks later"),
            (3, "promote", "New model runs in shadow, then on a small share of traffic, before replacing the champion")]},
]
NOTES = ["Scale: 3,000 tx/s peak, fraud ~0.1%; one wrong decline costs margin plus a customer, one missed fraud costs the full amount plus fees",
         "Labels (chargebacks) arrive weeks to months late and only exist for what you approved: log the decision features and keep a small random holdout",
         "Fail-open vs fail-closed is a per-segment policy decision, not a default: low-value approve with a flag, high-value step-up"]
build(os.path.join(os.path.dirname(__file__), "architecture.svg"), TITLE, SUB, lanes, notes=NOTES)
