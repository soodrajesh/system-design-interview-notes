import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
from lanes import build

TITLE = "Design a search ranking system (e-commerce product search)"
SUB = "Understand the query · retrieve ~1.6k candidates · rank in stages · log every impression"
lanes = [
 {"name": "ONLINE QUERY PATH (~200 ms)", "color": "#1a73e8",
  "nodes": [("Shopper", "user", "actor", "wireless headphnes"),
            ("Query understanding", "sparkle", "ai", "spell · synonyms ·\ncategory · entities"),
            ("Hybrid retrieval", "filter", "compute", "BM25 + vector ANN\n~1,600 candidates"),
            ("First-pass ranker", "bolt", "compute", "cheap model\n1,600 to 300"),
            ("LTR ranker", "sparkle", "ai", "GBDT / neural\n300 to 100"),
            ("Re-rank + ads", "policy", "compute", "diversity · stock ·\nsponsored slots")],
  "edges": [(0, "query", "Shopper sends the raw query, locale and optional user id; head queries may be answered from the result cache"),
            (1, "structured", "Corrected text, synonyms, predicted category and extracted brand/size become a structured query"),
            (2, "candidates", "Lexical and embedding retrieval run in parallel across shards and are fused; out-of-stock items are dropped"),
            (3, "1.5k", "A linear or small tree model scores every candidate on about 10 cheap features"),
            (4, "300", "A learning-to-rank model with about 50 features (text, popularity, price, rating, personal) orders the survivors")]},
 {"name": "OFFLINE INDEXING + TRAINING PATH", "color": "#188038",
  "nodes": [("Catalog + events", "pipeline", "dev", "product changes ·\nclicks · purchases"),
            ("Index builder", "run", "compute", "inverted + vector\nsharded segments"),
            ("Search index", "db", "data", "NRT price/stock\nupdates in seconds"),
            ("Feature store", "registry", "data", "popularity · CTR ·\nuser affinity"),
            ("Ranker training", "chart", "ai", "labels + position-bias\ncorrection"),
            ("Evaluation", "shield", "ops", "NDCG · human + LLM\njudges · A/B")],
  "edges": [(0, "stream", "Catalog changes and click/purchase logs stream in; each impression is logged with its position and ranker version"),
            (1, "build", "Text and embeddings are indexed into shard segments; price and stock go to a fast hot-attribute path"),
            (2, "features", "Aggregated behaviour is turned into features with identical definitions for training and serving"),
            (3, "train", "Clicks are reweighted for position bias, purchases weighted higher; LambdaMART or a neural ranker is retrained"),
            (4, "gate", "A model ships only after offline NDCG and judge checks, then a canary A/B on conversion and null rate")]},
]
NOTES = ["Funnel: 300M products to 1.6k candidates to 300 to 100 to 48 shown; each stage costs more per item and sees fewer items",
         "Clicks are biased by the position they were shown in; train with propensity weighting or a randomised slice, not raw CTR",
         "Degrade in order if slow: skip neural stage, then LTR, then rewrite; always return something"]
build(os.path.join(os.path.dirname(__file__), "architecture.svg"), TITLE, SUB, lanes, notes=NOTES)
