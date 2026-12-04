# recording-simulator-service

gRPC simulator for `aurigin.recording.v1.Recording.Record` that mirrors
platform-backend-services' **recorder-service**
(`services/recorder-service/src/recorder_service/servicer.py`): same
messages, same ids and URIs, same format locking and errors, same
accounting. It just doesn't write a file.

No scenarios, no YAML, no fault injection.

## Run — Docker (recommended)

```bash
cd examples/simulator/recording
docker compose up --build
```

Listens on `localhost:50051` insecurely (no `./certs` volume mounted).

## Run — directly with `uv` (dev)

```bash
cd examples/simulator/recording
uv sync
uv run recording-simulator-service
```

Default port `50051`; override with `GRPC_PORT=…`. Auto-detects
`examples/certs/server.{crt,key}` for TLS-by-default when running from
the repo tree — the same committed self-signed certs the deepfake +
fingerprint + replay simulators use. Set `TLS_MODE=none`
to serve plaintext:

```bash
# from examples/python/ — plaintext on :50056
just sim-recording
```

## Configuration

| Env | Default | Purpose |
|---|---|---|
| `GRPC_PORT` | `50051` | gRPC listen port. |
| `OUTPUT_DIR` | `recordings` | Directory shown in `planned_blob_uri` / `blob_uri` (like the recorder's `RECORDER_OUTPUT_DIR`). Nothing is written there. |
| `TARGET_CODEC` | unset | `s16le` / `mulaw` / `f32le`: codec of the output file for every session (like `RECORDER_TARGET_CODEC`). Unset = lock on each session's first frame. |
| `TARGET_RATE` | `0` | Output sample rate, Hz (like `RECORDER_TARGET_RATE`). `0` = lock on the first frame. |
| `TLS_MODE` | unset | `none` \| `tls` \| `mtls`, as in the real services. Unset: TLS when the example certs exist, else plaintext. |
| `TLS_CERT` / `TLS_KEY` | `<repo>/examples/certs/server.{crt,key}` | Server keypair for `tls` / `mtls`; missing files stop the simulator at start-up. |
| `TLS_CLIENT_CA` | `<repo>/examples/certs/client.crt` | CA that client certificates must chain to (`mtls`). |

## Wire

What the simulator sends, rule by rule the same as the real recorder:

| Step | Behaviour |
|---|---|
| Stream opens | A `recording_id` is minted: `rec-<32 hex>`. The `x-call-uuid` request metadata (the orchestrator sends it) is read for the file name. |
| `create_session_request` | Reply `create_session_response` with `recording_id` and `planned_blob_uri = file://<OUTPUT_DIR>/<UTC yyyymmddTHHMMSSZ>_<x-call-uuid or recording_id>_<recording_id>.wav`, e.g. `file://recordings/20261202T104413Z_call-8c48…_rec-3c67….wav`. A client that skips this message still gets a recording (no `create_session_response`). |
| First `audio_frame` | Locks the output target. Codec: `RecordingConfig.target_codec` → `TARGET_CODEC` → the frame's codec. Rate: `target_sample_rate_hz` → `TARGET_RATE` → the frame's rate. Channels: always the frame's. The recorder writes **WAV only**, and its WAV writer accepts **S16LE, PCMU (mulaw), F32LE**: any other target codec aborts the stream with **`UNIMPLEMENTED`** (`codec N not supported as a WAV container format — pick one of [1, 5, 6]`). |
| Later frames | A frame in the locked shape is written as is; a frame in another codec / rate / channel count is transcoded to it (logged as `codec change`). A codec that can't be decoded (OPUS) aborts with `INTERNAL` (`transcode failed: …`). |
| Stream closes | Reply `complete`: `recording_id`; `blob_uri` = the planned URI (the recorder doesn't move files); `duration_ms` = audio **received**; `bytes` = audio data written (**excluding** the WAV header); `sha256` of that data; `codec` / `sample_rate_hz` = the locked target (`0` / `0` when no audio arrived). |
| Never | `progress` (reserved on the proto, not sent by the recorder today). `RecordingConfig.container_format`, `blob_key_hint` and `retention_days` are accepted and **ignored**, like the real recorder. |

Log lines follow the recorder's: `session opened`, `recording started`
(target vs first frame), `codec change`, `recording finished`
(frames, fast-path vs transcoded, bytes received vs written, audio ms).

### Differences from the real recorder

- **No file is written**; the URI points nowhere.
- **Transcoded frames:** `bytes` is the size the conversion would
  produce, but `sha256` covers the received payload (the real recorder
  hashes the converted bytes). With one matching audio format, the
  usual case, `bytes` and `sha256` equal the recorder's exactly.

### Recorder behaviour that differs from the proto's documentation

Worth knowing when reading `recording.proto`; the simulator follows
the **recorder**, not the proto comments:

- The proto says PCMU / PCMA / OPUS input is "decoded to S16LE". The
  recorder instead locks the first frame's codec as the WAV format, so
  a stream that **starts** in PCMA, S16BE, S24LE, S32LE or OPUS is
  rejected with `UNIMPLEMENTED` unless a target codec is configured
  (`RecordingConfig.target_codec` or `RECORDER_TARGET_CODEC`).
- `RecordingConfig.container_format` (FLAC / OPUS_OGG), `blob_key_hint`
  and `retention_days` have no effect: output is always WAV on local
  disk.
- `RecordingComplete.bytes` / `sha256` cover the audio data, not the
  whole WAV file (the proto says "final size of the blob" / "SHA-256 of
  the final blob bytes").

### Seeing it from a client

```bash
# from examples/python/
just sim-recording                      # plaintext :50056
TLS_MODE=none uv run recording-client --target localhost:50056 \
    --audio-file ../audio/fixtures/test_call.wav --call-uuid call-demo
```

```
SESSION  | recording_id=rec-7620… | planned_uri=file://recordings/20261202T115653Z_call-demo_rec-7620….wav
COMPLETE | recording_id=rec-7620… | uri=file://recordings/20261202T115653Z_call-demo_rec-7620….wav (= planned)
         | duration=1.00 s | bytes=16000 | format=S16LE 8000 Hz
         | sha256=a5b5a2da…
```

`--target-codec s16le|mulaw|f32le` and `--target-rate HZ` send a
`RecordingConfig`; `test_call_alaw.wav` without `--target-codec` shows
the `ERROR    | code=UNIMPLEMENTED …` path. Behind an orchestrator, the
same events reach an SDK client as `Notification`s (`recording_started`
/ `recording_complete`: INFO, `recording_failed`: WARNING) with these
fields in `attributes`; `orchestrator-client` prints them.

## Ports

Standard gRPC listen port `:50051` (matches every other Aurigin
consumer service — in production each pod binds `50051` in its own
network namespace). Override with `GRPC_PORT=…` for local runs that need
to coexist with something else on the loopback.

### Running side-by-side with the deepfake / fingerprint / replay simulators

The sims all default to `:50051` (`just sim-recording` uses `:50056`). Change the host-side port mapping
in `docker-compose.yml` (`- "50054:50051"`) or override the internal
port with `GRPC_PORT=50054 docker compose up --build`, and point your
client at the new port via `--target localhost:50054`.
