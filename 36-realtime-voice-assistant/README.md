# Design a real-time voice AI assistant

**Source:** none (original notes), written from general knowledge in my own words, so treat as one reasonable answer. Only search-result snippets were read, no full pages: [Deepgram's voice agent pipeline guide](https://deepgram.com/blog/voice-agent-architecture-stt-llm-tts-pipeline-design) (latency budget, streaming, turn detection), [LiveKit's pipeline types docs](https://docs.livekit.io/agents/models/pipeline-types/) (cascaded vs realtime models, SIP) and [Exponent's AI engineer questions](https://www.tryexponent.com/blog/ai-engineer-interview-questions) (lists this prompt). Snippets of LiveKit's turn-detector docs and of RFC 7587 / RFC 8854 (Opus bitrates and FEC) were used to check those claims. All latency, capacity and per-worker numbers are planning assumptions, not measurements.

![architecture](architecture.png)

## What is this and why is it hard

A voice assistant lets someone talk to an AI and hear it answer, like a phone call or a smart speaker. People expect a reply roughly a second after they stop speaking; a longer pause feels broken. A simple approach (record, upload, transcribe, ask the model, synthesize, play) takes 4-6 seconds, so every stage must **stream and overlap**. It is also hard because deciding when the user has finished speaking is a guess, the user can interrupt mid-sentence ("barge-in"), and each call is a long-lived, stateful audio connection, which scales differently from stateless HTTP.

## Scope

- **In:** two-way live audio from browser, mobile app or phone call; streaming speech recognition (ASR, speech to text); end-of-turn detection; LLM reasoning with tool calls; streaming text to speech (TTS); interruption; call recording and transcript.
- **Out:** training the models, wake word on device, music or multi-party meetings, video.
- **Functional:** natural back-and-forth conversation, user can interrupt, bot can call tools ("book a table"), phone-number access.
- **Non-functional:**
  - **Latency:** under ~1 s from user stopping to bot audio starting (p50 ~0.8 s, p95 under ~1.5 s).
  - **Audio quality:** no gaps or robotic jitter; tolerate lossy mobile networks.
  - **Availability:** a worker crash should cost one call, not a region.
  - **Compliance:** consent for recording, redaction of sensitive data.

## Entities

- **Session (call):** id, user or phone number, transport, state (listening, thinking, speaking), start/end.
- **Audio track:** a stream of 20 ms frames in one direction.
- **Turn:** one user utterance plus the bot's reply.
- **Transcript segment:** text, speaker, timestamps, whether the bot was cut off.
- **Agent config:** voice, language, system prompt, tools, model choices.
- **Agent worker:** a process that runs the pipeline for one or a few sessions.

## Estimates (assumptions)

| Item | Math | Result and implication |
|---|---|---|
| Raw audio | 16 kHz × 16 bit × mono | 32 KB/s (256 kbps); Opus carries speech at roughly 16-32 kbps (RFC 7587 suggests about 16-20 kbps for wideband speech, more for fullband), which is why we use it on the wire |
| Packets | 1 frame / 20 ms | 50 packets/s per direction per call, so media servers are packet-rate bound, not bandwidth bound |
| Peak calls | assume 100k concurrent | 100k × 32 kbps ≈ 3.2 Gbps each direction, ~5M packets/s each way |
| Agent workers | assume ~100 sessions per 8-vCPU worker (VAD, mixing, orchestration) | ~1,000 workers; sessions, not requests, are the scaling unit |
| ASR | assume ~100-200 live streams per GPU | ~500-1,000 GPUs of streaming ASR (or hosted API) |
| LLM | 1 turn per ~10 s per call × 100k | ~10k LLM requests/s, short replies (~60 tokens) so ~600k tokens/s; prompt grows with history, so prefix caching (note 30) matters |
| TTS | speaking ~40% of the time | ~40k live synthesis streams; also GPU-bound, scale like ASR |
| Latency | sum of stages, see below | each 100 ms must be earned, so everything colocates in one region |

## API

```
POST /v1/voice/sessions                     {"agent":"support-bot","transport":"webrtc","user_id":"u_77"}
→ {"session_id":"s_91","room":"r_91","token":"<short-lived join token>","ice_servers":[...]}

# Client joins the room over WebRTC with that token; audio flows both ways as Opus.
# Control and text events travel on a WebRTC data channel (or a WebSocket):
 ← {"type":"transcript.partial","text":"book a tab"}
 ← {"type":"transcript.final","text":"book a table for two at 7"}
 ← {"type":"agent.state","value":"thinking"}
 ← {"type":"tool.call","name":"search_restaurants","args":{"party":2,"time":"19:00"}}
 ← {"type":"agent.interrupted","heard_text":"Sure, I found three plac"}
 → {"type":"interrupt"}    {"type":"mute","value":true}

Phone: SIP INVITE sip:+15551230000@voice.example.com → trunk → same room model, caller is a SIP participant.
```

## Data model

```
sessions(session_id PK, agent_id, tenant_id, transport, caller, worker_id, state, started_at, ended_at)
turns(session_id PK, turn_no PK, user_text, bot_text_planned, bot_text_heard, user_started_ms, user_ended_ms, bot_first_audio_ms, interrupted bool)
recordings(session_id, object_key, consent bool, redacted bool)     -- audio in object storage
agents(agent_id PK, voice, language, system_prompt, tools[], asr_model, llm_model, tts_model)
```

`bot_text_heard` matters: after an interruption the LLM history must contain only what the user actually heard, not what was planned.

## Worked example

Sam calls a clinic bot from his phone at 07:00 and says "I need to move my appointment to Friday".
1. Carrier sends SIP INVITE; the SIP gateway authenticates the trunk, creates room `r_91`, the dispatcher assigns worker `w_12` (it has free slots) and the call is answered; audio becomes 20 ms frames.
2. Bot greets (pre-synthesized and cached, 0 ms). Sam talks for 2.4 s; ASR emits partials every ~100 ms ("I need to move my appoint...").
3. Sam stops at t=0, measured when his last audio reaches the worker (the ~40 ms capture and uplink is not counted here). VAD sees silence; the turn detector sees a grammatically complete sentence, so it declares end of turn after ~200 ms. ASR finalizes at +260 ms.
4. LLM starts at 260 ms, first token at ~510 ms, first sentence "Sure, which Friday?" complete at ~570 ms (it asked for the calendar via a tool earlier; this reply needs none).
5. TTS receives that sentence at 570 ms, first audio chunk at ~670 ms, reaches Sam at ~750 ms. He hears the answer ~0.75 s after his audio arrived, so ~0.79 s after he actually stopped, matching the budget total below.
6. While the bot says "I have 9 am or 2 pm", Sam says "9". The worker detects 120 ms of confident speech, the handler cancels the LLM and TTS stream, flushes queued audio and truncates history to "I have 9 am". Turn restarts.

## Components

| Choice | Why | Alternative |
|---|---|---|
| WebRTC (SFU such as LiveKit, mediasoup) for apps | UDP, jitter buffer, echo cancellation, congestion control built in | WebSocket with raw audio (simpler, but TCP head-of-line blocking hurts on bad networks) |
| SIP gateway/trunk for phones | bridges PSTN to the same room model | CPaaS webhook media streams (faster to ship, less control) |
| Opus on the wire, 16 kHz PCM inside | small, loss tolerant; models want PCM | G.711 on phone legs (8 kHz, lower quality) |
| Streaming ASR | partials in ~100 ms, final shortly after speech ends | batch transcription (adds seconds) |
| VAD + semantic end-of-turn model | fewer early cut-ins than silence timers | fixed silence timeout (simple, either slow or rude) |
| Streaming LLM, small/fast model | low first-token time | large model (smarter, slower) |
| Streaming TTS per sentence | first audio before the reply is complete | whole-reply synthesis |
| Agent worker per session pool | keeps state in memory | stateless functions (state reload costs latency) |

## Deep dives

### 1. Latency budget
| Stage | Budget |
|---|---|
| Capture + uplink | ~40 ms |
| End-of-turn wait | ~200 ms |
| ASR finalization | ~60 ms |
| LLM first token | ~250 ms |
| First sentence + TTS first audio | ~160 ms |
| Downlink + jitter buffer | ~80 ms |
| **Total** | **~790 ms** |
**Speculative start:** the pipeline can begin LLM generation on the final transcript before the turn is confirmed and throw the result away if the user keeps talking (LiveKit documents this as "preemptive generation"); this trades wasted compute for latency. The big levers are not faster models alone: **overlap** (ASR runs during speech, TTS starts on the first sentence), **colocation** (ASR, LLM, TTS in one region, no cross-internet hops), keep connections warm, and trim tool calls (a slow tool can add more than every other stage; say "let me check that" and speak while it runs).

### 2. Cascaded pipeline vs speech-to-speech
| | Cascaded (ASR, LLM, TTS) | Speech-to-speech (audio in, audio out) |
|---|---|---|
| Latency | ~0.7-1.2 s | often lower, tends to be faster |
| Control | swap each model, exact scripts, text guardrails | less steerable |
| Tools / audit | mature function calling, full text transcript | tool calling and transcripts less mature |
| Expressiveness | depends on TTS | natural prosody, can hear tone |
| Cost | three bills | one |
Default to cascaded for regulated or tool-heavy flows (booking, banking); use speech-to-speech where naturalness matters most; keep the interface so you can swap per agent config.

### 3. Turn detection
Silence alone is wrong both ways: 300 ms cuts off "I want to... um, think" and 1.5 s feels dead. Combine **VAD** (voice activity detection: is there speech energy?) with a small **end-of-turn model** that reads the transcript so far (and sometimes prosody): "my number is 555" is incomplete, "book it" is complete. Use a short wait when confident, a longer one when not. Track false cut-ins and dead-air time as metrics and tune per language.

### 4. Barge-in (interruption)
Steps: detect user speech during bot playback, **confirm** (a higher bar than normal turn detection, ~100-200 ms of speech, to ignore coughs and "mm-hm"), cancel LLM generation and TTS, **flush** queued audio on the server and in the client's jitter buffer (otherwise the bot talks for another second), then record how much the user heard. Without **echo cancellation** the bot hears its own voice and interrupts itself; use acoustic echo cancellation on the client and keep a "bot is speaking" signal for the detector.

### 5. Transport: WebRTC vs WebSocket
WebRTC runs over UDP: a lost packet is skipped, not waited for, and it brings jitter buffering, echo cancellation, NAT traversal (STUN/TURN servers; TURN relays when direct paths fail) and adaptive bitrate. WebSocket is TCP, so one lost packet delays all later audio (head-of-line blocking), but it is easy for server-to-server legs and prototypes. Use WebRTC client-to-edge, then plain internal streams between the edge and models.

### 6. Telephony / SIP variant
Phones speak SIP for signalling and RTP for audio, usually G.711 at 8 kHz. A SIP gateway terminates the trunk (carrier or provider), transcodes to Opus/PCM and joins the caller to a room as an ordinary participant, so the agent code does not change. Extras: DTMF digits ("press 1"), call transfer to a human, caller ID, outbound dialling, concurrency limits per trunk, and region choice near the carrier. 8 kHz audio lowers ASR accuracy, so use telephony-tuned ASR models.

### 7. Scaling stateful sessions
A call holds in-memory state (buffers, VAD, conversation) for minutes, so there is no "retry on another node". Design: a **dispatcher** assigns each new call to a worker with free capacity (capacity measured in sessions, plus CPU), pins it there, and autoscales on **active sessions** and ASR/TTS queue time, not CPU alone. Deploy by **draining**: stop new calls, let existing ones finish. Keep a warm buffer of idle workers because starting a call cannot wait for model loading. Shed load gracefully (busy tone or "call back later") rather than degrading every call.

### 8. Cost and model serving
ASR and TTS GPUs are held while the user merely listens or thinks. Batch many streams per GPU, share pools across calls, skip ASR during bot speech when safe (but not if barge-in must work), cache greetings and fixed prompts as audio, and use a small LLM first with escalation for hard turns. LLM prefix caching helps as history grows (see note 30).

### 9. Recording, privacy, observability
Announce and log consent before recording; redact card numbers from transcripts (and mute recording during payment capture). Measure per turn: time to first audio (p50/p95/p99), end-of-turn delay, interruption rate and success, ASR word error rate on samples, packet loss/jitter, call drop rate. Averages hide the bad calls, so alert on percentiles.

## Failure modes

| What breaks | Effect | Mitigation |
|---|---|---|
| Agent worker crashes | call drops | quick reconnect to a new worker with transcript state from the store; say "sorry, I lost you for a moment" |
| ASR/LLM/TTS provider slow or down | silence | per-stage timeouts, fallback provider, filler phrase, graceful hang-up |
| Network loss or jitter | choppy audio | Opus FEC/packet-loss concealment, jitter buffer, lower bitrate |
| Bot hears itself | self-interruption loop | echo cancellation, stricter barge-in threshold while speaking |
| Background noise or second speaker | false turns | noise suppression, require speech confidence |
| Long tool call | dead air | filler speech, timeouts, async tools |
| Region overload | refused or laggy calls | per-region capacity limits, route new calls to another region |
| Stale audio after interrupt | bot keeps talking | flush server and client buffers on cancel |
| Direct UDP blocked (corporate firewall) | call cannot connect | TURN relay, including TURN over TCP/TLS on port 443 as last resort |
| LLM reply written for the eye (lists, markdown, URLs, long numbers) | TTS reads symbols aloud | spoken-style system prompt, text normaliser before TTS, short sentences |
| ASR mishears names, numbers, accents | wrong booking or action | read back critical values, domain vocabulary hints, confirm before side effects |
| SIP trunk or carrier outage | no inbound calls | multiple trunks across carriers, per-trunk concurrency limits, failover routing |
| Speculative generation wasted on false end-of-turn | extra GPU spend | cap retries per turn, skip speculation on long utterances |

## What is expected at each level

- **Mid:** capture audio, stream to ASR, LLM, TTS, play back; know why streaming and WebSocket/WebRTC are used.
- **Senior:** latency budget by stage, overlapping stages, VAD plus end-of-turn, barge-in with flushing, cascaded vs speech-to-speech trade-off, session-pinned workers with draining.
- **Staff+:** capacity maths (packets, sessions per worker, GPU streams), telephony/SIP and codec effects on accuracy, tail-latency and turn-quality metrics, provider fallback, consent and redaction, cost levers (batching, caching, model tiers).
