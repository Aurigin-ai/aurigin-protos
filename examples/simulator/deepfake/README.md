# deepfake-simulator-service

Scenario-driven gRPC simulator for `aurigin.deepfake_detection.v1.DeepfakeDetection.DetectDeepfake`.

Reads YAML scenarios at startup, validates them against
`examples/scenarios/scenario.schema.json`, and replays the chosen
scenario's timeline for every session. Clients select a scenario per
call via the `x-scenario-id` request metadata header; missing/unknown
ids fall back to `SCENARIO_DEFAULT`.

Extracted from `examples/python/server.py` (which no longer exists) so
the same simulator drives both the Python and TypeScript example clients
and any downstream integration test that needs a stand-in for the real
deepfake service.

## Timing: wall clock, not audio

Verdicts follow the scenario's **wall-clock** timeline from session
start. Each `AnalysisResult` fires at its scheduled time whether or not
the client has sent audio, and the windows are bounded by the
scenario's `stream.duration_ms`, not by the audio actually received.
Incoming audio is only counted for `FinalResult.total_audio_ms`.

So a client that sends one second of audio and then idles still gets a
verdict every analysis interval, each claiming a further window
(`audio_offset_ms` 5000, 10000, …). The real aurigin-deepfake only emits
once it has buffered a full window of audio.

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

Default port `50051`; override with `PORT=…`. Scenarios resolve to
`../../scenarios` relative to the package, so running from the repo
tree picks up the shared example scenarios without extra config.

With `uv`, TLS is **on by default**: the committed self-signed pair in
`examples/certs/` is picked up automatically. Set `TLS_CERT= TLS_KEY=`
(empty) to serve plaintext. The startup line says which one you got
(`transport=insecure …` or `transport=TLS …`).

## Run — behind a local orchestrator (platform-backend-services)

The orchestrator dials its `deepfake-backend` consumer in plaintext at
`DEEPFAKE_GRPC_URL` (`localhost:50053` in the platform's local `.env`)
and holds `:50051` itself for the SDK stream. So run the simulator in
plaintext on `:50053`:

```bash
# from examples/python/
just sim-deepfake                              # scenario `default`
just sim-deepfake fake_detected_rising_curve   # another scenario

# or directly
cd examples/simulator/deepfake
PORT=50053 TLS_CERT= TLS_KEY= SCENARIO_DEFAULT=default uv run deepfake-simulator-service
```

The orchestrator never sends `x-scenario-id`, so `SCENARIO_DEFAULT`
decides the scenario for every call. On the orchestrator side, the
`deepfake-backend` consumer must be enabled (`DEEPFAKE_BACKEND_ENABLED=true`
in the platform's `.env`, or `enabled: true` in its `consumers.yaml`).
The simulator logs one `[incoming]` line per call once the consumer
connects: the connection opens when a call starts, not when the
orchestrator boots.

## Configuration

| Env | Default | Purpose |
|---|---|---|
| `PORT` | `50051` | gRPC listen port. |
| `SCENARIOS_DIR` | `<repo>/examples/scenarios` (dev), `/scenarios` (Docker) | Directory of `*.yaml` scenarios. Each file must validate against `scenario.schema.json`. |
| `SCENARIO_DEFAULT` | `default` | Fallback scenario when the client either omits `x-scenario-id` or names an unknown id. Must exist in `SCENARIOS_DIR`. |
| `TLS_CERT` / `TLS_KEY` | `<repo>/examples/certs/server.{crt,key}` | Server TLS keypair. Both files present → TLS; otherwise insecure. Set them empty (`TLS_CERT= TLS_KEY=`) to force plaintext. |
| `TLS_CLIENT_CA` | `<repo>/examples/certs/client.crt` | Client-cert trust anchor when `MTLS=1`. |
| `MTLS` | (unset) | `1` / `true` / `yes` → require client cert chaining to `TLS_CLIENT_CA`. |

## Wire

Accepts both wire shapes on `DetectDeepfakeRequest.oneof request`:

- `audio` — Twilio-vendored `AudioBuffer` (deprecated as of aurigin-protos 0.3.0)
- `audio_frame` — Aurigin-native `AudioFrame` (recommended; self-describing codec + rate + channels)

The simulator drains the audio and counts its duration for
`FinalResult.total_audio_ms`, but does not decode it, and the amount
received does not affect when verdicts fire (see "Timing" above).
Verdicts come from the loaded scenario, not the audio.

## Scenario shape

See `examples/scenarios/scenario.schema.json` and `examples/scenarios/default.yaml`.
Scenarios describe:

- A per-window score curve (linear, cosine, step, exponential-decay, etc.).
- Explicit inline events (analysis results at specific timestamps).
- Final label + score at stream close.
- Optional gRPC-level fault injection (mid-stream abort with a specific status).
- Optional network-latency simulation (base + jitter per outbound message).
- Optional `backend_simulation`: aurigin-deepfake's own windowing over
  `stream.duration_ms` (`analysis_interval_ms`, `min_analysis_duration_ms`,
  `tail_strategy: drop | extend | recompute`, `silent_windows` emitted as
  `silence` sentinels).

The full list of bundled scenarios (14) is in `examples/README.md`;
`just scenarios` (from `examples/python/`) prints them with descriptions.

## Ports

Standard gRPC listen port `:50051`. Consumers configure their client
target as `localhost:50051` (dev) or `<host>:50051` (compose network /
Kubernetes service).
