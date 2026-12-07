# deepfake-simulator-service

Scenario-driven gRPC simulator for `aurigin.deepfake_detection.v1.DeepfakeDetection.DetectDeepfake`.

Reads YAML scenarios at startup, validates them against
`examples/scenarios/scenario.schema.json`, and replays the chosen
scenario's timeline for every session. Clients select a scenario per
call via the `x-scenario-id` request metadata header; missing/unknown
ids fall back to `SIM_SCENARIO_DEFAULT`.

Extracted from `examples/python/server.py` (which no longer exists) so
the same simulator drives both the Python and TypeScript example clients
and any downstream integration test that needs a stand-in for the real
deepfake service.

## Timing: two modes

A scenario's `backend_simulation.pacing` decides when results are
emitted.

### `pacing: audio` — like the real service

The `audio_paced*` scenarios use it (`audio_paced`, `audio_paced_spoofed`, `audio_paced_fake_rising`, `audio_paced_partial`, `audio_paced_borderline`, `audio_paced_flapping`; see the [scenario table](../../README.md#bundled-scenarios)). The
simulator then behaves like aurigin-deepfake:

- **One `AnalysisResult` per `analysis_interval_ms` of audio received**
  (5 s by default), as soon as that much has arrived. Offsets and
  durations are in audio time. No audio, no results; sending audio faster
  than real time gives results faster.
- **End of stream:** the tail is handled per `tail_strategy` with
  `min_analysis_duration_ms` (`drop` / 1 s by default): a tail of at least
  the minimum becomes one last, shorter window; a shorter one is dropped
  (`drop`), folded into the last window (`extend`) or covered by sliding
  the last window back (`recompute`).
- **Silence gate:** each window's `silence_pct` is measured from the
  audio (share of 20 ms frames below `silence_floor_dbfs`, −50 dBFS).
  Above `silence_threshold_pct` (80) the window is emitted as `silence`:
  score 0, confidence `silence_pct / 100`, excluded from the final
  aggregate. All-zero test audio therefore comes back as `silence`.
- **Scores** come from the scenario's `confidence_curve`, sampled at the
  window's **audio offset**; `confidence = |score − 0.5| × 2`, the real
  service's formula. Every result carries `silence_pct`; `FinalResult`
  carries `silence_pct_mean`.
- **Session overrides** in `CreateSessionRequest.config`
  (`DetectionConfig`) take precedence, as in the real service:
  `analysis_interval_s`, `min_analysis_duration_s`, `tail_strategy`,
  `vad_mode: VAD_MODE_OFF` (disables the silence gate),
  `vad_silence_threshold_pct`.
- `events[].at_ms` are read as audio offsets: an event fires once that
  much audio has arrived. `stream.duration_ms` is ignored.

Energy is a stand-in for the real Silero VAD: it tells speech from
silence or quiet line noise, but counts loud non-speech noise as speech.

### `pacing: scheduled` (default) — wall-clock timeline

Every other bundled scenario. Results follow the scenario's
**wall-clock** timeline from session start. Each `AnalysisResult`
fires at its scheduled time whether or not the client has sent audio,
and the windows are bounded by the scenario's `stream.duration_ms`, not
by the audio actually received. Incoming audio is only counted for
`FinalResult.total_audio_ms`.

So a client that sends one second of audio and then idles still gets a
verdict every analysis interval, each claiming a further window
(`audio_offset_ms` 5000, 10000, …). Useful for scripted client-side
tests (timing, faults, duplicates); use `pacing: audio` to see what the
real service would send for the audio you stream.

## Run — Docker (recommended)

```bash
cd examples/simulator/deepfake
docker compose up --build
```

Listens on `localhost:50051` insecurely. Scenarios come from
`examples/scenarios/` baked into the image; override at runtime by
mounting your own tree over `/scenarios` (see the commented block in
`docker-compose.yml`).

## Run — directly with `uv` (dev)

```bash
cd examples/simulator/deepfake
uv sync
uv run deepfake-simulator-service
```

Default port `50051`; override with `GRPC_PORT=…`. Scenarios resolve to
`../../scenarios` relative to the package, so running from the repo
tree picks up the shared example scenarios without extra config.

With `uv`, TLS is **on by default**: the committed self-signed pair in
`examples/certs/` is picked up automatically. Set `TLS_MODE=none`
to serve plaintext. The startup line says which one you got
(`transport=insecure …` or `transport=TLS …`).

## Run — behind a local orchestrator (platform-backend-services)

The orchestrator dials its `deepfake-backend` consumer in plaintext at
`DEEPFAKE_GRPC_URL` (`localhost:50053` in the platform's local `.env`)
and holds `:50051` itself for the SDK stream. So run the simulator in
plaintext on `:50053`:

```bash
# from examples/python/
just sim-deepfake audio_paced                  # behaves like the real service (recommended here)
just sim-deepfake audio_paced_fake_rising      # same, spoofed after 10 s of audio
just sim-deepfake audio_paced_spoofed          # spoofed from the first window
just sim-deepfake audio_paced_partial          # alternating bonafide / spoofed windows
just sim-deepfake audio_paced_borderline       # scores around 0.5, low confidence
just sim-deepfake audio_paced_flapping         # spoofed / bonafide in 10 s blocks
just sim-deepfake                              # scenario `default` (scheduled, wall clock)

# or directly
cd examples/simulator/deepfake
GRPC_PORT=50053 TLS_MODE=none SIM_SCENARIO_DEFAULT=default uv run deepfake-simulator-service
```

The orchestrator never sends `x-scenario-id`, so `SIM_SCENARIO_DEFAULT`
decides the scenario for every call. On the orchestrator side, the
`deepfake-backend` consumer must be enabled (`DEEPFAKE_BACKEND_ENABLED=true`
in the platform's `.env`, or `enabled: true` in its `consumers.yaml`).
The simulator logs one `[incoming]` line per call once the consumer
connects: the connection opens when a call starts, not when the
orchestrator boots.

## Configuration

| Env | Default | Purpose |
|---|---|---|
| `GRPC_PORT` | `50051` | gRPC listen port. |
| `SIM_SCENARIOS_DIR` | `<repo>/examples/scenarios` (dev), `/scenarios` (Docker) | Directory of `*.yaml` scenarios. Each file must validate against `scenario.schema.json`. |
| `SIM_SCENARIO_DEFAULT` | `default` | Fallback scenario when the client either omits `x-scenario-id` or names an unknown id. Must exist in `SIM_SCENARIOS_DIR`. |
| `MODEL_NAME` | `aurigin/fake_or_real` | `CreateSessionResponse.model_name` (aurigin-deepfake's setting). |
| `MODEL_REVISION` | `sim-<scenario id>` (e.g. `sim-audio_paced`, per session) | `CreateSessionResponse.model_version` and `FinalResult.model_version`. |
| `SIM_LOG_ANALYSES` | off | `1` logs one line per result. |
| `TLS_MODE` | unset | `none` \| `tls` \| `mtls`, as in the real services. Unset: TLS when the example certs exist, else plaintext. |
| `TLS_CERT` / `TLS_KEY` | `<repo>/examples/certs/server.{crt,key}` | Server keypair for `tls` / `mtls`; missing files stop the simulator at start-up. |
| `TLS_CLIENT_CA` | `<repo>/examples/certs/client.crt` | CA that client certificates must chain to (`mtls`). |

Names follow the real aurigin-deepfake wherever it has the setting;
simulator-only settings start with `SIM_`. Scenario files keep their own
fields (`backend_simulation.analysis_interval_ms`, …).

## Wire

Accepts both wire shapes on `DetectDeepfakeRequest.oneof request`:

- `audio` — Twilio-vendored `AudioBuffer` (deprecated as of aurigin-protos 0.3.0)
- `audio_frame` — Aurigin-native `AudioFrame` (recommended; self-describing codec + rate + channels)

Under `pacing: scheduled` the simulator only counts the audio for
`FinalResult.total_audio_ms`; under `pacing: audio` the audio received
drives the windows and their silence measurement (see "Timing" above).
Either way the score comes from the scenario, not from analysing the
voice.

Under `pacing: audio` the messages follow aurigin-deepfake:

- **Session:** `CreateSessionResponse.session_id` is `pre-<32 hex>`. Audio
  before `CreateSessionRequest` aborts with `FAILED_PRECONDITION` ("audio
  received before CreateSessionRequest"); a stream that ends before it
  gets a `FinalResult` with `overall_label: unknown` and no session.
- **Codecs:** `S16LE`, `S16BE`, `S24LE`, `S32LE`, `F32LE`, `PCMU`, `PCMA`,
  on `AudioFrame` and on the legacy `AudioBuffer.format`. Every frame is
  decoded to 16 kHz mono first, so codec / rate / channel changes
  mid-stream simply continue. `OPUS` → `UNIMPLEMENTED`; an unspecified
  codec, rate 0 or channels 0 → `INVALID_ARGUMENT` (same messages).
- **Results:** `confidence = |score − 0.5| × 2`; `silence_pct` is measured
  per window, and 0 when the session turns the VAD off.
- **FinalResult:** `overall_label` from the scored (non-silence, non-error)
  windows, `silence_pct_mean` over all results, and `wall_ms` / `rtf` from
  a simulated 40 ms of model time per scored window.

Set `SIM_LOG_ANALYSES=1` to log one line per result (offset, duration,
score, label, confidence, and `silence` under `pacing: audio`).

## Scenario shape

See `examples/scenarios/scenario.schema.json` and `examples/scenarios/default.yaml`.
Scenarios describe:

- A per-window score curve (linear, cosine, step, exponential-decay, etc.).
- Explicit inline events (analysis results at specific timestamps).
- Final label + score at stream close.
- Optional gRPC-level fault injection (mid-stream abort with a specific status).
- Optional network-latency simulation (base + jitter per outbound message).
- Optional `backend_simulation`: aurigin-deepfake's own windowing
  (`analysis_interval_ms`, `min_analysis_duration_ms`,
  `tail_strategy: drop | extend | recompute`, `silent_windows` emitted as
  `silence` sentinels), plus `pacing: scheduled | audio` and, for
  `pacing: audio`, `silence_threshold_pct` (default 80, `null` = off) and
  `silence_floor_dbfs` (default −50).

Minimal audio-paced scenario:

```yaml
version: 1
scenario: { id: my_audio_paced, description: Real-service pacing. }
stream: { duration_ms: 30000 }          # required by the schema, ignored here
backend_simulation:
  pacing: audio
  analysis_interval_ms: 5000
  min_analysis_duration_ms: 1000
  tail_strategy: drop
  silence_threshold_pct: 80
confidence_curve:
  type: step
  points: [{ at_ms: 0, fake_probability: 0.1 }, { at_ms: 10000, fake_probability: 0.9 }]
```

The full list of bundled scenarios (16) is in `examples/README.md`;
`just scenarios` (from `examples/python/`) prints them with descriptions.

## Packaging

The audio-paced mode uses the shared helpers in
[`../_shared`](../_shared/README.md) (`aurigin-simulator-common`:
windowing, tail strategies, silence measurement), declared as a path
dependency in `pyproject.toml`. The Docker build copies them into the
image (build context `examples/`), so `docker compose up --build` needs
nothing extra. When running from source with only `PYTHONPATH` (as the
smoke tests do), put `examples/simulator/_shared/src` on it next to this
package's `src/`.

## Ports

Standard gRPC listen port `:50051`. Consumers configure their client
target as `localhost:50051` (dev) or `<host>:50051` (compose network /
Kubernetes service).
