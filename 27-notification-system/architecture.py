import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
from lanes import build

TITLE = "Design a notification system (push / SMS / email)"
SUB = "Accept once · fan out per channel · retry with backoff · never send twice"
lanes = [
 {"name": "SEND PATH", "color": "#1a73e8",
  "nodes": [("Producer service", "run", "compute", "order shipped,\nOTP, marketing"),
            ("Notification API", "lb", "network", "validate · dedupe key"),
            ("Preference check", "policy", "compute", "opt-out · quiet hours"),
            ("Channel queues", "pipeline", "compute", "per channel × priority\n(OTP queue separate)"),
            ("Channel workers", "run", "compute", "template · re-check prefs ·\nrate limit · retry"),
            ("Provider", "globe", "network", "APNs/FCM · Twilio ·\nSES")],
  "edges": [(0, "request", "A producer asks for a notification by user id and template, with an idempotency key"),
            (1, "accept", "The API validates, drops duplicates (same key; unique constraint written atomically with the enqueue) and returns 202 immediately"),
            (2, "allowed?", "Preferences and quiet hours decide whether and when to send; critical alerts (OTP) bypass marketing opt-outs"),
            (3, "enqueue", "One queue per channel and priority isolates a slow SMS vendor from push and email and keeps OTP ahead of marketing"),
            (4, "send", "Workers render the template, respect per-provider rate limits and call the provider")]},
 {"name": "FAILURE + STATUS", "color": "#d93025",
  "nodes": [("Provider", "globe", "network", "callbacks / errors"),
            ("Retry queue", "pipeline", "compute", "exponential backoff\n+ jitter"),
            ("Dead-letter queue", "registry", "data", "after N attempts"),
            ("Status store", "db", "data", "sent · delivered ·\nfailed per message")],
  "edges": [(0, "fail", "Transient errors go to a retry queue with growing delay and jitter"),
            (1, "give up", "After the retry budget the message lands in a dead-letter queue for inspection or fallback channel"),
            (2, "record", "Every state change (sent, delivered, bounced, dead-lettered) is written so support can answer 'was it sent?'; provider callbacks update it")]},
]
NOTES = ["Scale: 10M notifications/hour typical, 10x spikes during campaigns; accept path must stay fast, delivery can lag",
         "At-least-once delivery plus a dedupe key gives 'effectively once' to the user; exactly-once across a third-party provider is not possible",
         "Bulk campaigns go through a separate low-priority path so they cannot starve transactional messages"]
build(os.path.join(os.path.dirname(__file__), "architecture.svg"), TITLE, SUB, lanes, notes=NOTES)
