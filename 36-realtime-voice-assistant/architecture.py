import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))
from lanes import build

TITLE = "Design a real-time voice AI assistant"
SUB = "Stream everything · overlap the stages · stop talking the instant the user does"
lanes = [
 {"name": "ONE TURN (TARGET UNDER 1 S)", "color": "#1a73e8",
  "nodes": [("Mic / phone", "user", "actor", "20 ms Opus frames"),
            ("Media edge", "globe", "network", "WebRTC · SIP gateway"),
            ("Streaming ASR", "sparkle", "ai", "partial words as\nthe user speaks"),
            ("Turn detector", "filter", "compute", "VAD + 'are they done?'\nmodel"),
            ("LLM", "bolt", "ai", "streams tokens;\ntools if needed"),
            ("Streaming TTS", "sparkle", "ai", "speak per sentence")],
  "edges": [(0, "audio up", "Audio is sent continuously in small frames, never as a finished file"),
            (1, "PCM", "The edge decodes and denoises and feeds the agent worker for this session"),
            (2, "words", "Interim transcripts arrive while the user is still talking"),
            (3, "end of turn", "The LLM answer is committed when the turn detector decides the user is done (a speculative early start can be cancelled)"),
            (4, "sentences", "First complete sentence goes to TTS at once; the rest follows")]},
 {"name": "SESSION AND BARGE-IN", "color": "#d93025",
  "nodes": [("Dispatcher", "lb", "network", "pins a call to a worker"),
            ("Agent worker", "pod", "compute", "one per call; holds\nstate in memory"),
            ("Barge-in handler", "policy", "compute", "user speaks over bot:\ncancel + flush"),
            ("Session store", "db", "data", "transcript · call state")],
  "edges": [(0, "assign", "Dispatcher picks a worker with free capacity and keeps the call on it"),
            (1, "interrupt", "On confirmed speech during playback, cancel LLM and TTS and drop queued audio"),
            (2, "log", "Transcript and what the user actually heard are saved for recovery and audit")]},
]
NOTES = ["Budget (assumption): ~40 ms uplink + ~200 ms end-of-turn wait + ~60 ASR + ~250 LLM first token + ~160 first sentence + TTS first audio + ~80 downlink = ~0.8 s",
         "Cascaded (ASR, LLM, TTS) is controllable and auditable; a speech-to-speech model is faster and more expressive but harder to steer",
         "Sessions are stateful and long-lived: scale by concurrent calls, drain instead of kill, never route audio through a plain HTTP load balancer"]
build(os.path.join(os.path.dirname(__file__), "architecture.svg"), TITLE, SUB, lanes, notes=NOTES)
