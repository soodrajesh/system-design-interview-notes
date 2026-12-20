import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
from lanes import build

TITLE = "Design a personalised social feed ranking system (ML view)"
SUB = "Candidates from many sources · multi-task prediction · weighted value score · re-rank for diversity and safety"
lanes = [
 {"name": "ONLINE RANKING FUNNEL (~300 ms budget)", "color": "#1a73e8",
  "nodes": [("Feed request", "user", "actor", "user, device, session"),
            ("Candidate sources", "filter", "compute", "followed + recommended\n~2,000 posts"),
            ("Light ranker", "bolt", "ai", "cheap model\n2,000 to ~500"),
            ("Heavy ranker", "sparkle", "ai", "multi-task: like, comment,\nshare, dwell, hide"),
            ("Value score", "chart", "compute", "weighted sum of\npredictions"),
            ("Re-rank + policy", "shield", "security", "diversity, integrity,\ncreator caps, ~25 posts")],
  "edges": [(0, "open feed", "The app asks for the next page of the feed with a cursor"),
            (1, "gather", "Pull recent posts from followed accounts plus ML-recommended posts from unconnected accounts"),
            (2, "trim", "A small model keeps the most promising ~500 so the big model runs on fewer posts"),
            (3, "predict", "One shared network with a head per action outputs probabilities"),
            (4, "combine", "Weights reflect what users call meaningful; negative actions subtract"),
            ]},
 {"name": "OFFLINE TRAINING + DEPLOY", "color": "#00897b",
  "nodes": [("Impression + action logs", "pipeline", "data", "what was shown, and what\nthe user did next"),
            ("Label builder", "run", "compute", "per-task labels,\ndelayed actions"),
            ("Multi-task trainer", "sparkle", "ai", "shared layers,\none head per task"),
            ("Model registry", "registry", "ops", "offline eval,\ncanary 1%, A/B ramp"),
            ("Ranking fleet", "run", "compute", "loads versioned model,\nserves heavy ranker")],
  "edges": [(0, "labels", "A post is labelled per task: liked, commented, dwelled 30 s, hid, reported; late actions are waited for"),
            (1, "examples", "Examples are split by time so validation is the newest data; negatives are sampled and recalibrated"),
            (2, "publish", "Per-task AUC and calibration gate the model"),
            (3, "deploy", "Canary on a small share of traffic, then ramp; rollback is one step")]},
 {"name": "FEATURES + EXPERIMENTS", "color": "#f9ab00",
  "nodes": [("Feature store", "db", "data", "user, author, post, affinity;\nonline KV + offline lake"),
            ("Engagement events", "bolt", "data", "log shown features,\nposition, score"),
            ("Long-term holdout", "chart", "ops", "small group on old\nranking for months")],
  "edges": [(0, "log", "Features used at request time are logged with the impression so training sees what serving saw"),
            (1, "measure", "Short A/B tests show time spent; a holdout shows retention and satisfaction months later")]},
]
NOTES = ["Assumptions: ~115k feed requests/s average; ~2,000 candidates then ~500 then ~100 then ~25 shown; ranking budget ~300 ms",
         "The model predicts separate probabilities; the business objective lives in the value-score weights, so it can change without retraining",
         "Safety and diversity rules sit after scoring so they cannot be overridden by a high engagement prediction"]
build(os.path.join(os.path.dirname(__file__), "architecture.svg"), TITLE, SUB, lanes, notes=NOTES)
