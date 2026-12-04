# asr-simulator-service

Deterministic gRPC simulator for
`aurigin.asr.v1.Transcription.Transcribe`.

Cuts the client's `AudioFrame` stream into `TranscriptTurn`s, then sends
a terminal `FinalResult` at end-of-stream. Two ways to cut, chosen by
`SIM_TURN_MODE`:

| `SIM_TURN_MODE` | Turns | Use it for |
|---|---|---|
| `fixed` (default) | One turn every `SIM_TURN_MS` (2000 ms) of audio received, regardless of content. | Predictable wire-shape tests. |
| `vad` | Cut on **pauses in speech**, like the real aurigin-asr. Silence gives no turns. | Seeing what the real service would send for the audio you stream. |

Each turn's `text` is drawn deterministically from a fixed vocabulary
cycled by turn index — repeated runs over the same audio produce
identical transcripts. Purpose is to exercise the wire shape +
client-side handling paths (turn routing, text extraction, FinalResult
aggregation) with realistic cadence, not to actually transcribe audio.
Point a real `aurigin-asr` instance at your client when you need real
STT output.

Intentionally slim: **no scenarios, no YAML, no fault injection.** Add
a scenario system if / when transcript-behaviour tests need it.

## Run — Docker (recommended)

```bash
cd examples/simulator/asr
docker compose up --build                 # SIM_TURN_MODE=fixed
SIM_TURN_MODE=vad docker compose up --build   # cut turns on pauses, like aurigin-asr
```

Listens on `localhost:50051` insecurely (no `./certs` volume mounted).
With plain Docker: `docker run -e SIM_TURN_MODE=vad -p 50055:50051 aurigin/asr-simulator-service:local`.

## Run — directly with `uv` (dev)

```bash
cd examples/simulator/asr
uv sync
uv run asr-simulator-service
SIM_TURN_MODE=vad uv run asr-simulator-service
```

Default port `50051`; override with `GRPC_PORT=…`. Auto-detects
`examples/certs/server.{crt,key}` for TLS-by-default when running from
the repo tree — the same committed self-signed certs the sibling
simulators use. Set `TLS_MODE=none` to serve plaintext,
which is how a locally running orchestrator dials its consumers:

```bash
# from examples/python/ — plaintext on :50055
just sim-asr                # SIM_TURN_MODE=fixed
just sim-asr-vad            # SIM_TURN_MODE=vad
```

## `SIM_TURN_MODE=vad` — like the real service

Same rules and defaults as aurigin-asr's turn cutter (aurigin-core
`TurnCutter`), via the shared [`../_shared`](../_shared/README.md)
`TurnSegmenter`:

- Audio is scored in 32 ms frames; a frame is speech when its speech
  probability is ≥ `VAD_THRESHOLD` (0.5).
- A turn opens at the first speech frame, including up to `PRE_ROLL_MS`
  (200) of audio before it; `t0_ms` is that start.
- It closes after `PAUSE_MS` (800) of non-speech; `t1_ms` includes that
  closing silence.
- At `MAX_TURN_MS` (10000, pre-roll included) it is cut at the quietest
  frame of the last `CUT_SEARCH_MS` (1500); the rest opens the next turn.
- Turns with less than `MIN_SPEECH_MS` (300) of speech are dropped
  (coughs, clicks).
- At stream end the open turn is flushed by the same rules.
- `confidence = 1.0` and `silence_pct = 0.0`, which is what aurigin-asr
  reports today (no per-turn confidence from the model; the turn cutter
  doesn't score silence inside a turn).
- **Per-session overrides** in `CreateSessionRequest.config`
  (`TranscriptionConfig`): `pause_ms`, `max_turn_ms`, `min_speech_ms`,
  `pre_roll_ms`, `vad_threshold`, `cut_search_ms` take precedence over
  the env defaults, like the real service. The `start` log line shows
  the effective values.

Example: 1 s silence, 1.5 s speech, 1.5 s silence, 1 s speech, 1.5 s
silence → two turns, ≈ 800–3330 ms and ≈ 3800–5820 ms (each starts
200 ms before its speech and ends 800 ms after it, rounded to 32 ms
frames).

The one substitution: the real service asks **Silero VAD** for the
speech probability; the simulator derives it from frame energy
(`0.5 + (level_dbfs − SIM_SPEECH_FLOOR_DBFS) / 20`, clamped to [0, 1]). It
tells speech from silence or quiet line noise, but counts loud
non-speech noise as speech.

## Configuration

| Env | Default | Purpose |
|---|---|---|
| `GRPC_PORT` | `50051` | gRPC listen port. |
| `SIM_TURN_MODE` | `fixed` | `fixed` or `vad` (see above). |
| `SIM_TURN_MS` | `2000` | `fixed` mode: audio duration per emitted `TranscriptTurn`, in ms. |
| `PAUSE_MS` | `800` | `vad` mode: non-speech that closes a turn. |
| `MAX_TURN_MS` | `10000` | `vad` mode: longest turn, pre-roll included. |
| `MIN_SPEECH_MS` | `300` | `vad` mode: shortest amount of speech kept as a turn. |
| `PRE_ROLL_MS` | `200` | `vad` mode: audio kept before the first speech frame. |
| `CUT_SEARCH_MS` | `1500` | `vad` mode: window searched for the quietest frame at a max-length cut. |
| `VAD_THRESHOLD` | `0.5` | `vad` mode: speech-probability threshold, 0–1. |
| `SIM_SPEECH_FLOOR_DBFS` | `-40` | `vad` mode: frame level scoring exactly 0.5 (speech at the default threshold). |
| `MODEL_NAME` | `parakeet-tdt-0.6b-v3` | `CreateSessionResponse.model_name` (aurigin-asr's setting). |
| `MODEL_REVISION` | `sim-<SIM_TURN_MODE>` (`sim-fixed` / `sim-vad`) | `CreateSessionResponse.model_version` and `FinalResult.model_version`. |
| `TLS_MODE` | unset | `none` \| `tls` \| `mtls`, as in the real services. Unset: TLS when the example certs exist, else plaintext. |
| `TLS_CERT` / `TLS_KEY` | `<repo>/examples/certs/server.{crt,key}` | Server keypair for `tls` / `mtls`; missing files stop the simulator at start-up. |
| `TLS_CLIENT_CA` | `<repo>/examples/certs/client.crt` | CA that client certificates must chain to (`mtls`). |

## What it does NOT simulate

- **Speech recognition.** Turn text comes from a fixed vocabulary.
- **Silero VAD** (`vad` mode uses energy instead, see above). In
  `fixed` mode there is no speech detection at all: silence produces
  turns too, and buffered audio shorter than `SIM_TURN_MS` at stream close
  is dropped.
- **Empty-text skip.** Real ASR drops turns whose transcription came
  back empty; the simulator always emits non-empty text, so the
  consumer's "skip empty" branch is not exercised here.
- **Confidence variance.** `fixed` mode always sends `confidence=0.95`,
  `vad` mode `1.0` (the real service's value).

`silence_pct=0.0` on every turn (and `silence_pct_mean=0.0`) matches
the real service today: its turn-cutter doesn't score silence inside a
turn, so aurigin-asr also reports 0.0.
