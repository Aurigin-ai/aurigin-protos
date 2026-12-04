# fingerprint-simulator-service

Deterministic gRPC simulator for
`aurigin.fingerprint.v1.Fingerprint.ExtractFingerprint`.

Buffers the client's `AudioFrame` stream into fixed-size windows
(default 5000 ms — matches the WavLM fine-tune training config in
`aurigin-fingerprint`) and emits one `EmbeddingResult` per completed
window plus a terminal `FinalResult` at end-of-stream.

Embeddings are derived deterministically from the first 64 bytes of the
window payload: `sha256(payload[:64])` seeds a PRNG that fills a 768-d
float32 vector, L2-normalised. Same input → same embedding on any
machine — useful for smoke tests that assert on `fingerprint_code`,
golden-fixture diffs across releases, and client-side integration tests
that exercise the full stream shape without needing a real GPU-backed
backend.

Intentionally slimmer than the deepfake simulator: **no scenarios, no
YAML, no fault injection.** Fingerprint's output is a vector, not a
classification decision, so scenario-shaped behaviour variation isn't
the right tool for embedding-behaviour tests. If we ever need it,
adding a scenario system later is a compatible extension.

## Run — Docker (recommended)

```bash
cd examples/simulator/fingerprint
docker compose up --build
```

Listens on `localhost:50051` insecurely (no `./certs` volume mounted).

## Run — directly with `uv` (dev)

```bash
cd examples/simulator/fingerprint
uv sync
uv run fingerprint-simulator-service
```

Default port `50051`; override with `GRPC_PORT=…`. Auto-detects
`examples/certs/server.{crt,key}` for TLS-by-default when running from
the repo tree — the same committed self-signed certs the deepfake
simulator uses. Set `TLS_MODE=none` to serve plaintext,
which is how a locally running orchestrator dials its consumers:

```bash
# from examples/python/ — plaintext on :50052
just sim-fingerprint
```

## Configuration

| Env | Default | Purpose |
|---|---|---|
| `GRPC_PORT` | `50051` | gRPC listen port. |
| `MODEL_WINDOW_SECONDS` | `5.0` | Window length in seconds, as in aurigin-fingerprint. Change only for testing client-side windowing behaviour. |
| `MIN_ANALYSIS_DURATION_S` | `1.0` | Shortest end-of-stream tail that gets its own (shorter) embedding, in seconds. |
| `TAIL_STRATEGY` | `drop` | What happens to a tail shorter than `MIN_ANALYSIS_DURATION_S`: `drop` (default, like the real service), `extend` (folded into the last window), `recompute` (last window slides back to end-of-stream). |
| `MODEL_HUB_REPO` | `aurigin/wavlm-fingerprint` | `CreateSessionResponse.model_name` (aurigin-fingerprint's setting). |
| `MODEL_HUB_REVISION` | `sim-deterministic` | `CreateSessionResponse.model_version` and `FinalResult.model_version`. |
| `SIM_EMBEDDING_DIM` | `768` | Dimensionality of the returned unit vectors. Matches `microsoft/wavlm-base-plus`. |
| `TLS_MODE` | unset | `none` \| `tls` \| `mtls`, as in the real services. Unset: TLS when the example certs exist, else plaintext. |
| `TLS_CERT` / `TLS_KEY` | `<repo>/examples/certs/server.{crt,key}` | Server keypair for `tls` / `mtls`; missing files stop the simulator at start-up. |
| `TLS_CLIENT_CA` | `<repo>/examples/certs/client.crt` | CA that client certificates must chain to (`mtls`). |

## Wire

Accepts `ExtractFingerprintRequest.oneof request`:

- `create_session_request` — session id `fp-<32 hex>`, like
  aurigin-fingerprint.
- `audio_frame` — Aurigin-native `AudioFrame` (self-describing codec +
  rate + channels). Supported codecs: `S16LE`, `S16BE`, `S24LE`,
  `S32LE`, `F32LE`, `PCMU`, `PCMA`, each decoded to 16 kHz mono first, so
  codec / rate changes mid-stream continue. `OPUS` returns
  `UNIMPLEMENTED`; an unspecified codec, rate 0 or channels 0
  `INVALID_ARGUMENT` (matches the real service). No legacy
  `twilio.AudioBuffer` fork — the fingerprint proto never carried it.

Embeddings are paced by the **audio received**: one `EmbeddingResult`
per completed `MODEL_WINDOW_SECONDS` of audio, with `audio_offset_ms` /
`duration_ms` in audio time. No audio, no embeddings.

**End of stream**, like the real aurigin-fingerprint: a tail of at
least `MIN_ANALYSIS_DURATION_S` (1 s) gets one last, shorter embedding; a
shorter tail is handled per `TAIL_STRATEGY`. With 11 s of audio:
(0, 5000), (5000, 5000), (10000, 1000). With 10.5 s: (0, 5000),
(5000, 5000) and the 0.5 s tail dropped (`drop`), or (5500, 5000) as the
last window (`recompute`), or (5000, 5500) (`extend`).

**Per-session overrides:** `CreateSessionRequest.config`
(`FingerprintConfig`) `tail_strategy` and `min_analysis_duration_s` take
precedence over the env defaults, as in the real service. The `start`
log line shows the effective values and which ones the client set.

Like the real service, the simulator does no silence gating: silent
windows get embeddings too. The windowing lives in the shared
[`../_shared`](../_shared/README.md) package (`AudioWindower`).

## Ports

Standard gRPC listen port `:50051` (matches every other Aurigin
consumer service — in production each pod binds `50051` in its own
network namespace). Override with `GRPC_PORT=…` for local runs that need
to coexist with something else on the loopback.

### Running side-by-side with the deepfake simulator

Both sims default to `:50051`. Two ways to bring them up together:

**Direct (uv):**

```bash
# Terminal 1 — deepfake on the default port
cd examples/simulator/deepfake
uv run deepfake-simulator-service                # :50051

# Terminal 2 — fingerprint on a different port
cd examples/simulator/fingerprint
GRPC_PORT=50052 uv run fingerprint-simulator-service  # :50052

# Clients — point each at its sim's port
cd examples/python
uv run client              --target localhost:50051     # → deepfake
uv run fingerprint-client  --target localhost:50052     # → fingerprint
```

**Docker Compose:**

Change this simulator's `ports:` line to `"50052:50051"` (host-side
50052 → container-internal 50051), leave the deepfake sim on
`"50051:50051"`. Bring both up:

```bash
(cd examples/simulator/deepfake     && docker compose up --build -d)
(cd examples/simulator/fingerprint  && docker compose up --build -d)
```

Neither the client nor the proto cares which port — `--target
HOST:PORT` on any example client points it wherever the sim listens.
