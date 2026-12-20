import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
from lanes import build

TITLE = "Design an AI code review bot for pull requests"
SUB = "Dedupe the webhook · gather context · generate, then filter hard · post few good comments"
lanes = [
 {"name": "INTAKE + CONTEXT", "color": "#1a73e8",
  "nodes": [("GitHub / GitLab", "globe", "network", "PR opened or\nnew commit pushed"),
            ("Webhook receiver", "lb", "network", "verify HMAC · unique\ndelivery id · 202"),
            ("Review queue", "pipeline", "compute", "one run per\nrepo + PR + sha"),
            ("Diff + secret scan", "shield", "security", "drop generated files\nredact secrets"),
            ("Context builder", "filter", "compute", "callers · definitions\ntests · repo rules"),
            ("Code index", "db", "data", "symbol graph +\nembeddings")],
  "edges": [(0, "webhook", "The host sends a signed event; duplicate and lost deliveries are expected"),
            (1, "enqueue", "Duplicates are dropped by delivery id and by (repo, PR, head sha); stale runs are cancelled"),
            (2, "pick up", "A worker fetches the diff, ignores configured paths and scans for secrets before any model call"),
            (3, "scan", "Clean hunks go on to context retrieval"),
            (4, "lookup", "Callers, definitions and related tests are ranked and capped at about 10k tokens")]},
 {"name": "REVIEW + FILTER + POST", "color": "#188038",
  "nodes": [("Static analysis", "bolt", "compute", "lint · types ·\nrule scanners"),
            ("LLM reviewers", "sparkle", "ai", "bugs · security ·\nrepo rules"),
            ("Validator", "policy", "ai", "quote evidence\nre-check each finding"),
            ("MicroVM sandbox", "cloud", "security", "optional tests · no\nnetwork · no secrets"),
            ("Dedupe + threshold", "filter", "compute", "fingerprint · confidence\nmax ~5 comments"),
            ("Poster", "run", "compute", "one batched review\n+ summary")],
  "edges": [(0, "findings", "Deterministic tools give near-zero false positives on what they cover; the LLM adds what rules cannot"),
            (1, "candidates", "About 20 raw candidates per run come from focused reviewer prompts"),
            (2, "repro", "For suspected bugs, an optional test run or reproduction (4 min cap) returns text evidence that raises or lowers confidence"),
            (3, "survivors", "Findings without evidence or below the threshold are dropped, roughly 85% of the raw output"),
            (4, "post", "Comments already posted or dismissed earlier are skipped; the head sha is checked before posting")]},
 {"name": "FEEDBACK", "color": "#d93025",
  "nodes": [("PR comments", "globe", "network", "inline comments +\none summary"),
            ("Feedback store", "db", "data", "resolved · dismissed ·\nfixed next commit"),
            ("Eval + tuning", "chart", "ops", "precision of accepted\ncomments")],
  "edges": [(0, "reactions", "Developers resolve, dismiss, react or fix the code in the next commit; each outcome is recorded against the comment fingerprint"),
            (1, "tune", "Outcomes decide per-category thresholds and prompt changes, replayed on 500 past PRs before release")]},
]
NOTES = ["Scale: ~50k review runs/day, ~6/s at peak; cost about $0.10 per run, so a per-PR budget cap is a real control",
         "Precision beats recall: the filter stage removes most raw candidates, because ignored bots get muted",
         "Config is read from the base branch and the bot cannot approve or merge, so a PR cannot disable or hijack its own review"]
build(os.path.join(os.path.dirname(__file__), "architecture.svg"), TITLE, SUB, lanes, notes=NOTES)
