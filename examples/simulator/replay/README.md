# replay-simulator-service

Score-pattern gRPC simulator for
`aurigin.replay_detection.v1.ReplayDetection.DetectReplay`.

Buffers the client's `AudioFrame` stream into fixed-size windows
(default 3000 ms — matches the halo-3 replay-detector training config
in `aurigin-replay`) and emits one `AnalysisResult` per completed
window plus a terminal `FinalResult` at end-of-stream.

By default each window's `score` is a uniform draw from `[0, 1)` — no
dependency on the audio payload — to exercise the wire shape and
client-side handling (verdict routing, label mapping, threshold logic)
with realistic per-window variance. Set **`SIM_SCORE_PATTERN`** for
deterministic scores instead (see [Score patterns](#score-patterns)).

Intentionally slimmer than the deepfake simulator: **no YAML scenarios,
no fault injection.**

## Score patterns

`SIM_SCORE_PATTERN` picks each window's score, cycling per window (window 1 →
first value, …). Presets are the replay twins of the deepfake simulator's
`audio_paced*` scenarios:

| `SIM_SCORE_PATTERN` | Scores per 3 s window | Use it for |
|---|---|---|
| `random` (default) | uniform `[0, 1)` | realistic variance |
| `genuine` | 0.10 | a clean call |
| `replay` | 0.92 | replay from the first window: fires alert rules right away |
| `partial` | 0.10, 0.92, … | alternating genuine / replay: 2-of-3 alert rules |
| `borderline` | 0.55, 0.45, 0.52, 0.48, … | labels flip but confidence ≤ 0.10: `min_confidence` filtering |
| `flapping` | 0.92, 0.92, 0.10, 0.10, … | replay / genuine in 6 s blocks: alert reset and cooldown |
| `0.2,0.8,0.6` | your list, cycled | anything else |

```bash
SIM_SCORE_PATTERN=partial just sim-replay                     # from examples/python/
SIM_SCORE_PATTERN=0.2,0.8 docker compose up --build           # from this directory
```

Unlike aurigin-deepfake there's no `partially_spoofed`: the final
`overall_label` is `replay` as soon as one window is replay (the real
service's rule), so `partial`, `borderline` and `flapping` end `replay`.
Silence windows (gate on) still count for the cycle, so the pattern stays
aligned with audio time. An unknown preset or a score outside `[0, 1]`
stops the simulator at start-up with a message naming `SIM_SCORE_PATTERN`.

## Run — Docker (recommended)

```bash
cd examples/simulator/replay
docker compose up --build
```

Listens on `localhost:50051` insecurely (no `./certs` volume mounted).

## Run — directly with `uv` (dev)

```bash
cd examples/simulator/replay
uv sync
uv run replay-simulator-service
```

Default port `50051`; override with `GRPC_PORT=…`. Auto-detects
`examples/certs/server.{crt,key}` for TLS-by-default when running from
the repo tree — the same committed self-signed certs the deepfake +
fingerprint simulators use. Set `TLS_MODE=none` to serve
plaintext, which is how a locally running orchestrator dials its
consumers:

```bash
# from examples/python/ — plaintext on :50054
just sim-replay
```

## Configuration

| Env | Default | Purpose |
|---|---|---|
| `GRPC_PORT` | `50051` | gRPC listen port. |
| `ANALYSIS_INTERVAL_S` | `3.0` | Window length in seconds, as in aurigin-replay. The halo-3 model is trained on 3.0-s windows; changing this silently degrades accuracy for anything but simulator-side stream tests. |
| `MIN_ANALYSIS_DURATION_S` | `3.0` | Shortest end-of-stream tail analysed on its own, in seconds. The deployed dev / test / staging value (the code default is 1.0). |
| `TAIL_STRATEGY` | `drop` | Tail shorter than `MIN_ANALYSIS_DURATION_S`: `drop` (default, like the real service), `extend`, `recompute` — same semantics as aurigin-deepfake. |
| `VAD_ENABLED` | `true` | Silence gate on / off, like the real service. Off: every window is scored and `silence_pct` is 0. |
| `SILENCE_THRESHOLD_PCT` | `80` | Windows with more measured silence than this are reported as `label_raw: "silence"`. |
| `DECISION_THRESHOLD` | `0.5` | `score >= this` → `REPLAY_LABEL_REPLAY`, below → `REPLAY_LABEL_GENUINE`. |
| `MODEL_NAME` | `aurigin/replay_detector` | `CreateSessionResponse.model_name` (aurigin-replay's setting). |
| `MODEL_REVISION` | `sim-<score pattern>` (`sim-random`, `sim-partial`, … `sim-custom`) | `CreateSessionResponse.model_version` and `FinalResult.model_version`. |
| `SIM_SILENCE_FLOOR_DBFS` | `-50` | RMS level below which a 20 ms frame counts as silent (the simulator measures energy; the real service runs Silero VAD). |
| `SIM_SCORE_PATTERN` | `random` | `random`, a preset (`genuine`, `replay`, `partial`, `borderline`, `flapping`) or comma-separated scores in `[0, 1]`, cycled per window. See [Score patterns](#score-patterns). |
| `TLS_MODE` | unset | `none` \| `tls` \| `mtls`, as in the real services. Unset: TLS when the example certs exist, else plaintext. |
| `TLS_CERT` / `TLS_KEY` | `<repo>/examples/certs/server.{crt,key}` | Server keypair for `tls` / `mtls`; missing files stop the simulator at start-up. |
| `TLS_CLIENT_CA` | `<repo>/examples/certs/client.crt` | CA that client certificates must chain to (`mtls`). |

## Wire

Accepts `DetectReplayRequest.oneof request`:

- `create_session_request` — session id `rep-<32 hex>`, like
  aurigin-replay. Audio before it aborts with `FAILED_PRECONDITION`.
- `audio_frame` — Aurigin-native `AudioFrame` (self-describing codec +
  rate + channels). Supported codecs: `S16LE`, `S16BE`, `S24LE`,
  `S32LE`, `F32LE`, `PCMU`, `PCMA`, each decoded to 16 kHz mono first, so
  codec / rate changes mid-stream continue. `OPUS` returns
  `UNIMPLEMENTED`; an unspecified codec, rate 0 or channels 0
  `INVALID_ARGUMENT` (matches the real service).

Emits `DetectReplayResponse.oneof response`:

- `create_session_response` — once, after `create_session_request`.
- `analysis_result` — one per completed `ANALYSIS_INTERVAL_S` (3 s) of audio, plus the tail window. `score` in
  `[0, 1)` (or from `SIM_SCORE_PATTERN`), `label_raw` in `{"genuine", "replay", "silence"}`, `label` mirrors as
  the `ReplayLabel` enum. `confidence` is `|score − 0.5| × 2`, like aurigin-replay.
- `final_result` — once, at stream close. Aggregates over scored
  (non-silence) windows, as the proto documents: mean score
  (`overall_score`), worst-case label (`overall_label` — REPLAY wins);
  `overall_label_raw` is `silence` when every window was silent and
  `unknown` with no windows. `analysis_count` counts every result,
  silence included. `silence_pct_mean` averages all results; `wall_ms` /
  `rtf` come from a simulated 25 ms of model time per scored window.

Results are paced by the **audio received**: one `analysis_result` per
completed `ANALYSIS_INTERVAL_S` of audio. No audio, no results.

**End of stream**, like the real aurigin-replay: a tail of at least
`MIN_ANALYSIS_DURATION_S` (3 s) is analysed as one last, shorter window; a
shorter tail is handled per `TAIL_STRATEGY`. With 7.5 s of audio and the
defaults: (0, 3000), (3000, 3000), and the 1.5 s tail dropped (the `end`
log line reports `tail_dropped=1500ms`).

**Silence:** the VAD gate is **on by default** at 80 %, like the
deployed aurigin-replay (`VAD_ENABLED=true`). A window over the threshold
comes back as `label_raw: "silence"`, `label: REPLAY_LABEL_UNSPECIFIED`
(there's no SILENCE enum value), score 0, confidence `silence_pct / 100`,
and is left out of `overall_score` / `overall_label`. With
`VAD_ENABLED=false` (or the session's `vad_mode: VAD_MODE_OFF`) every
window is scored and `silence_pct` is 0.

Two known differences: aurigin-replay currently counts silence windows
in its aggregate and ignores `ReplayConfig.decision_threshold`. Both are
bugs on the service side; the simulator follows the proto.

**Per-session overrides:** `CreateSessionRequest.config` (`ReplayConfig`)
`analysis_interval_s`, `min_analysis_duration_s`, `tail_strategy`,
`vad_mode`, `vad_silence_threshold_pct` and `decision_threshold` take
precedence over the env defaults. The `start` log line shows the
effective values and which ones the client set.

The windowing and silence measurement live in the shared
[`../_shared`](../_shared/README.md) package.

## Ports

Standard gRPC listen port `:50051` (matches every other Aurigin
consumer service — in production each pod binds `50051` in its own
network namespace). Override with `GRPC_PORT=…` for local runs that need
to coexist with something else on the loopback.

### Running side-by-side with the deepfake / fingerprint simulators

All three sims default to `:50051`. Change the host-side port mapping
in `docker-compose.yml` (`- "50053:50051"`) or override the internal
port with `GRPC_PORT=50053 docker compose up --build`, and point your
client at the new port via `--target localhost:50053`.
