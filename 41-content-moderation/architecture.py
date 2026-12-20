import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
from lanes import build

TITLE = "Design a content moderation pipeline"
SUB = "Fast checks before publish · deep checks after · humans for the grey zone"
lanes = [
 {"name": "PRE-PUBLISH (FAST, UNDER ~200 MS)", "color": "#1a73e8",
  "nodes": [("User post", "user", "actor", "text · image · video"),
            ("Post API", "lb", "network", "auth · rate limit"),
            ("Fast checks", "bolt", "compute", "hash match · blocklist\nsmall text model"),
            ("Decision", "policy", "compute", "allow · limit · hold · block"),
            ("Publish + event", "pipeline", "compute", "post goes live,\nevent emitted")],
  "edges": [(0, "submit", "The user uploads text, an image or a video clip with the post"),
            (1, "check", "Cheap checks run inline: perceptual hash lookup against known-bad media, term lists, a small text classifier"),
            (2, "decide", "Known-bad is blocked at once; clean is allowed; uncertain is allowed with limits or held, depending on the surface"),
            (3, "emit", "Allowed content is published and an event starts the deep checks")]},
 {"name": "ASYNC DEEP CHECKS", "color": "#188038",
  "nodes": [("Event stream", "pipeline", "compute", "partitioned by\npost id"),
            ("ML classifiers", "sparkle", "ai", "per policy: nudity,\nviolence, spam, hate"),
            ("LLM policy judge", "sparkle", "ai", "borderline cases,\nreads policy text"),
            ("Threshold router", "policy", "compute", "remove · limit reach ·\nreview · allow"),
            ("Enforcement", "shield", "security", "takedown · demote ·\nstrike")],
  "edges": [(0, "score", "Classifiers score each policy category separately for text, frames and audio transcript"),
            (1, "escalate", "Only scores in the uncertain band go to the costlier LLM, which gets the post, context and the policy wording"),
            (2, "route", "Per-category thresholds map scores and severity to an action"),
            (3, "act", "High confidence acts automatically; the rest is sent to humans and the post may be limited meanwhile")]},
 {"name": "HUMANS + FEEDBACK", "color": "#d93025",
  "nodes": [("Reports + appeals", "user", "actor", "users and authors"),
            ("Review queue", "pipeline", "compute", "severity × reach\nregional skills"),
            ("Reviewers", "user", "actor", "wellbeing limits ·\nspot QA"),
            ("Audit log", "db", "data", "who · what · why ·\npolicy version"),
            ("Labels + retrain", "chart", "ai", "decisions become\ntraining data")],
  "edges": [(0, "enqueue", "Reports and appeals enter the same queue as model escalations, with their own priority"),
            (1, "assign", "Items are ranked by severity times audience reach and routed by language and region"),
            (2, "decide", "Every decision is written with its reason and policy version, and is not editable"),
            (3, "learn", "Human labels, appeal reversals and QA disagreements flow into retraining and threshold tuning")]},
]
NOTES = ["Fast path protects against the worst content at low cost; deep path buys accuracy without blocking the user",
         "Thresholds are per category: child safety is tuned for recall, spam for precision, because the cost of error differs",
         "Hash matching only finds known content; classifiers and humans cover new content, and adversaries keep changing it"]
build(os.path.join(os.path.dirname(__file__), "architecture.svg"), TITLE, SUB, lanes, notes=NOTES)
