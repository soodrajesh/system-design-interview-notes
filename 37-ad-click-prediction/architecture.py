import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
from lanes import build

TITLE = "Design an ad click-through-rate (CTR) prediction and ad ranking system"
SUB = "Retrieve thousands · light-rank to hundreds · heavy model predicts pCTR · auction ranks bid x pCTR"
lanes = [
 {"name": "ONLINE SERVING (~30 ms for the model)", "color": "#1a73e8",
  "nodes": [("Ad request", "user", "actor", "user, page, device"),
            ("Candidate retrieval", "filter", "compute", "targeting + budget\n~3,000 ads"),
            ("Light ranker", "bolt", "ai", "tiny model\n~3,000 to 300"),
            ("Heavy ranker", "sparkle", "ai", "pCTR, pCVR for 300\nads + calibration"),
            ("Auction + pacing", "money", "compute", "rank bid x pCTR,\nGSP charge"),
            ("Winning ads", "globe", "network", "top 1-4 slots\n+ impression id")],
  "edges": [(0, "request", "The page asks for ads for a user in a context (query or page, device, time)"),
            (1, "match", "Inverted indexes select ads whose targeting matches and whose budget is not exhausted"),
            (2, "trim", "A cheap model (few features, small network) cuts thousands of ads to a few hundred"),
            (3, "score", "The expensive model scores each remaining ad; scores are recalibrated to true probabilities"),
            (4, "rank", "eCPM = bid x pCTR x 1000 orders the ads; pacing throttles ads that would overspend")]},
 {"name": "OFFLINE TRAINING + FEATURES", "color": "#00897b",
  "nodes": [("Impression + click logs", "pipeline", "data", "joined by impression id,\nlabel delay window"),
            ("Training data build", "run", "compute", "downsample negatives,\ntime-based split"),
            ("Trainer", "sparkle", "ai", "embedding tables +\ndense network"),
            ("Model registry", "registry", "ops", "versioned, evaluated,\ncanary then ramp"),
            ("Feature store", "db", "data", "same definitions for\ntraining and serving")],
  "edges": [(0, "join", "Wait for the click window, then label each impression 1 (clicked) or 0"),
            (1, "examples", "Keep every click, keep ~10% of non-clicks (with weights), hold out the latest day"),
            (2, "publish", "Offline AUC, log loss and calibration gate promotion"),
            (3, "ship", "Promoted models go to serving, which reads the same feature definitions the trainer used, which prevents skew")]},
 {"name": "FEEDBACK + LOGGING", "color": "#f9ab00",
  "nodes": [("Impression + click events", "bolt", "data", "log features served,\nscore, position"),
            ("Stream aggregator", "pipeline", "compute", "fresh CTR counters\nper ad / user"),
            ("Online learner", "sparkle", "ai", "incremental updates\nevery few minutes")],
  "edges": [(0, "stream", "Click counting and dedup is covered in notes 06 and 21; here we need the logged features and scores"),
            (1, "update", "Recent ad performance is the strongest signal for new or changing ads")]},
]
NOTES = ["Assumptions: ~115k ad requests/s average (~230k peak), ~3,000 retrieved, ~300 heavy-scored; model budget ~30 ms of a ~100 ms ad call",
         "Downsampled negatives must be corrected: q = p / (p + (1-p)/w), where w is the fraction of negatives kept, or the auction sees inflated pCTR",
         "Log the exact features and position served: training on recomputed features or ignoring position creates skew and bias"]
build(os.path.join(os.path.dirname(__file__), "architecture.svg"), TITLE, SUB, lanes, notes=NOTES)
