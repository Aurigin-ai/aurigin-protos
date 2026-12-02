# asr-simulator-service

Deterministic gRPC simulator for
`aurigin.asr.v1.Transcription.Transcribe`.

Buffers the client's `AudioFrame` stream and emits one
`TranscriptTurn` every `TURN_MS` of audio (default 2000 ms) plus a
terminal `FinalResult` at end-of-stream.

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
docker compose up --build
```

Listens on `localhost:50051` insecurely (no `./certs` volume mounted).

## Run — directly with `uv` (dev)

```bash
cd examples/simulator/asr
uv sync
uv run asr-simulator-service
```

Default port `50051`; override with `PORT=…`. Auto-detects
`examples/certs/server.{crt,key}` for TLS-by-default when running from
the repo tree — the same committed self-signed certs the sibling
simulators use. Set `TLS_CERT= TLS_KEY=` (empty) to serve plaintext,
which is how a locally running orchestrator dials its consumers:

```bash
# from examples/python/ — plaintext on :50055
just sim-asr
```

## Configuration

| Env | Default | Purpose |
|---|---|---|
| `PORT` | `50051` | gRPC listen port. |
| `TURN_MS` | `2000` | Audio duration per emitted `TranscriptTurn`, in ms. Simulates the turn cadence a real VAD would produce. |
| `MODEL_NAME` | `parakeet-sim` | Value echoed on `CreateSessionResponse.model_name`. |
| `MODEL_VERSION` | `0.0.0-sim` | Value echoed on `CreateSessionResponse.model_version` and `FinalResult.model_version`. |
| `TLS_CERT` | `examples/certs/server.crt` | Server certificate for TLS. Set it (and `TLS_KEY`) empty or to a non-existent path to force insecure mode. |
| `TLS_KEY` | `examples/certs/server.key` | Server private key for TLS. |
| `MTLS` | unset | When `1` / `true`, requires client certificates signed by `TLS_CLIENT_CA`. |
| `TLS_CLIENT_CA` | `examples/certs/client.crt` | CA bundle used to verify client certs when `MTLS=1`. |

## What it does NOT simulate

- **Real VAD / turn-cutting.** Turns are emitted every `TURN_MS` of
  buffered audio regardless of speech content, so silence still
  produces text. The real `aurigin-asr` uses Silero VAD + the
  handover's turn-cutter state machine (`pause_ms=800`,
  `max_turn_ms=10000`, `min_speech_ms=300`, `pre_roll_ms=200`).
- **End-of-stream flush.** Buffered audio shorter than `TURN_MS` at
  stream close is dropped. The real service flushes the speech it has
  buffered as a last turn.
- **Empty-text skip.** Real ASR drops turns whose transcription came
  back empty; the simulator always emits non-empty text, so the
  consumer's "skip empty" branch is not exercised here.
- **Confidence variance.** Fixed `confidence=0.95`. Add a scenario
  system when consumer tests need it.

`silence_pct=0.0` on every turn (and `silence_pct_mean=0.0`) matches
the real service today: its turn-cutter doesn't score silence inside a
turn, so aurigin-asr also reports 0.0.
