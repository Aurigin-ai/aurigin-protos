# orchestrator-simulator-service

gRPC simulator for `aurigin.client.v1.AudioVerification` — the SDK-facing
surface that macOS / Windows / TypeScript SDKs + developer API-key
streaming clients target.

By default (`SIM_PACING=audio`) a session looks like one through
platform-backend-services' orchestrator with a deepfake backend and the
recorder enabled: verdicts paced by the audio you send, the same
`Notification`s the orchestrator relays, an optional `alert` action
rule, and a per-consumer `FinalResult`. `SIM_PACING=wallclock` keeps the
historical canned behaviour (a BONAFIDE verdict every 5 s of wall-clock
time, no notifications).

## What a session looks like (`SIM_PACING=audio`)

| When | Message | Mirrors |
|---|---|---|
| `CreateSessionRequest` | `create_session_response`, `session_id = call-<32 hex>` | orchestrator |
| Call's first audio | `notification` INFO `recording started`, attributes `event_type=recording_started`, `consumer=recorder`, `recording_id=rec-…`, `planned_blob_uri=file://recordings/<ts>_<call>_<rec>.wav` | orchestrator relaying recorder-service |
| Each leg's first audio | `notification` INFO `deepfake-backend session opened (apollo-sim 0.0.0-sim)`, attributes `event_type=consumer_session_opened`, `consumer`, `consumer_session_id=pre-…`, `model_name`, `model_version`, `started_at`, `endpoint`, `track_id`, `call_uuid` | orchestrator relaying the deepfake consumer's session open |
| Every `SIM_WINDOW_MS` (5000) of audio on a leg | `verdict`: offset / duration in **audio time**, `endpoint` / `track_id` of the leg. Windows over 80 % silence → `silence` (confidence = silence share); others take the next label of `SIM_LABEL_PATTERN`. Scores: bonafide 0.05, spoofed 0.92, partially_spoofed 0.7; `confidence = \|score − 0.5\| × 2`. | aurigin-deepfake via the orchestrator |
| Alert rule met (`SIM_ALERT_ON` set) | `notification` ACTION_FIRED, message = `SIM_ALERT_MESSAGE` or `<label> detected by <consumer>`, attributes `rule_name`, `result`, `consumer`, `prediction_id`, `score`, `audio_offset_ms`, `endpoint`, `track_id`, `call_uuid` | orchestrator `alert` action rule |
| Half-close | the tail window of each leg (if ≥ 1 s), then per leg `notification` INFO `deepfake-backend session closed (<label>)` with `overall_label`, `overall_score`, `analysis_count`; then `recording complete (<ms> ms)` with `recording_id`, `blob_uri`, `duration_ms`, `bytes`, `sha256`, `codec`, `sample_rate_hz`; then `final_result` | orchestrator |

`final_result.total_audio_ms` is the longest leg's audio; `per_consumer`
has one `ConsumerFinalResult` per consumer **leg** (like the
orchestrator), with aurigin-deepfake's aggregate: mean of non-silence
scores, `partially_spoofed` when both sides of 0.5 appear, `silence`
when only silence, `unknown` with no windows. No audio at all → no
verdicts and no notifications.

A leg is an (`endpoint`, `track_id`) pair from `ClientAudioFrame`; raw
`AudioFrame`s form one unattributed leg (no `endpoint` attribute on its
notifications).

### Alert rule

Off unless `SIM_ALERT_ON` is set. Same semantics as the orchestrator's
`alert` action:

- A verdict is a **hit** when its label is in `SIM_ALERT_ON` and its
  confidence ≥ `SIM_ALERT_MIN_CONFIDENCE` (when set).
- `silence` / `error` / `unknown` verdicts don't count; any other label
  takes a slot in the window as a non-hit.
- The alert fires when ≥ `SIM_ALERT_MATCHES` of the last
  `SIM_ALERT_OF_LAST` counted verdicts **on the same leg** are hits; the
  leg's window then resets.
- `SIM_ALERT_COOLDOWN_S` (10, like `INJECT_COOLDOWN_S`) applies per rule
  for the whole call; a suppressed alert still resets the window.

Example — two of the last three windows spoofed, with confidence ≥ 0.6:

```bash
SIM_LABEL_PATTERN=bonafide,spoofed,spoofed,bonafide \
SIM_ALERT_ON=spoofed,partially_spoofed SIM_ALERT_MIN_CONFIDENCE=0.6 \
SIM_ALERT_MATCHES=2 SIM_ALERT_OF_LAST=3 SIM_ALERT_COOLDOWN_S=30 \
SIM_ALERT_NAME=deepfake-warning SIM_ALERT_MESSAGE="Possible deepfake on this call" \
  uv run orchestrator-simulator-service
```

With 20 s of (non-silent) audio the client sees verdicts bonafide,
spoofed, spoofed — then the ACTION_FIRED notification — then bonafide.

### ClientMetadata

`ClientMetadata` messages are logged one per line so a single grep walks
the session's state-change timeline:

```
client_metadata: session=call-… emitted_at_ms=1799999999999 attrs={'active_app': 'chrome.exe', 'meeting_state': 'in_meeting', 'active_window_title': 'Weekly Sync | Microsoft Teams'}
client_metadata: session=call-… emitted_at_ms=1800000008123 attrs={'meeting_state': 'idle'}
...
stream closed: session=call-… verdicts=2 endpoints_seen=0 client_metadata=2
```

The session-close line surfaces `client_metadata=N` so operators + test
suites can confirm emissions arrived without parsing the full timeline.
The sim doesn't persist or forward metadata — a real orchestrator writes
to the call-service timeline and fans the event onto the pub/sub bus.

## `SIM_PACING=wallclock` (historical)

Answers `Stream` with a canned `Verdict` (`consumer_name="deepfake"`,
BONAFIDE, score 0.5, confidence 0.5) every 5 s of **wall-clock** time
while the stream is open — one per observed endpoint — whatever the
audio, then a canned `FinalResult` on half-close. No notifications.
Useful when a test needs verdicts without sending audio.

## What it does not do

- **No real analysis or downstream dispatch** — verdict labels come from
  `SIM_LABEL_PATTERN` and the silence gate, not from a model; nothing is
  recorded to disk. For real verdicts, run the real orchestrator in
  platform-backend-services against the analyser simulators
  (`just sim-deepfake audio_paced`, …).
- **No fingerprint / ASR / fraud consumers** — only one verdict consumer
  (`SIM_CONSUMER`) and the recorder.
- **No `session closing` notice** — the orchestrator sends one only for
  server-side closes (idle timeout, shutdown); the simulator never closes
  a session itself.
- **`Verify` is UNIMPLEMENTED** — SDK smoke tests use `Stream` + half-close.
- **No TLS** — insecure. Real deployments terminate TLS at an L7
  gRPC-aware ingress in front of the orchestrator.

## Run — Docker (recommended)

```bash
cd examples/simulator/orchestrator
docker compose up --build                                       # audio-paced
SIM_PACING=wallclock docker compose up --build                  # historical
SIM_LABEL_PATTERN=bonafide,spoofed,spoofed SIM_ALERT_ON=spoofed \
  SIM_ALERT_MATCHES=2 SIM_ALERT_OF_LAST=3 docker compose up --build
```

Listens on `localhost:50053` insecurely. The build context is `examples/`
(two directories up), like the sibling simulators, so the image includes
the shared helpers from [`../_shared`](../_shared/README.md).

## Run — directly with `uv` (dev)

```bash
cd examples/simulator/orchestrator
uv sync
uv run orchestrator-simulator-service
```

Default port `50053`; override with `PORT=…`.

From `examples/python/`, `just sim-orchestrator` starts it on `:50053`,
the port `just orchestrator-client` targets by default; pass another
port as the argument, e.g. `just sim-orchestrator 50051` to sit where
SDK clients expect the real orchestrator. Prefix `SIM_*` variables to
configure it: `SIM_ALERT_ON=spoofed just sim-orchestrator`.

## Auth (mandatory by default)

Every `Stream` (and `Verify`) call MUST carry a Bearer token in gRPC
metadata — same header the real orchestrator will require, per
`aurigin.common.v1.Principal` (both JWT and API-key callers use it):

```
authorization: Bearer <token>
```

Missing / malformed / unrecognised tokens abort with `UNAUTHENTICATED`
BEFORE any application state is allocated.

Set `AUTH_ENABLED=false` to bypass the check entirely — every request
is accepted, no metadata is inspected. Intended for quick local smokes
only; never disable in a shared or public deployment.

The simulator accepts **two** demo tokens out of the box — one JWT-shaped
and one API-key-shaped — so SDK developers can exercise both the
`CALLER_TYPE_USER` (JWT) and `CALLER_TYPE_CLIENT` (API key) code paths
against the same server:

| Env var | Default (baked into the image) | Represents |
|---|---|---|
| `ORCHESTRATOR_SIM_JWT` | `eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJkZW1vLXVzZXIiLCJ0ZW5hbnQiOiJkZW1vLXRlbmFudCIsImlhdCI6MTcwMDAwMDAwMH0.aurigin-sim-demo-signature-not-verified` | Demo user JWT — `CALLER_TYPE_USER`. Signature is NOT verified — the simulator does exact string matching, not real JWT validation. |
| `ORCHESTRATOR_SIM_API_KEY` | `sk_test_aurigin_sim_demo_0000000000000000` | Demo API key — `CALLER_TYPE_CLIENT`. Matches the `sk_…` prefix the platform uses for developer keys. |

Override either env var to smoke-test against your own token; set to an
empty string to disable that flavour.

## Configuration

| Env | Default | Purpose |
|---|---|---|
| `PORT` | `50053` | gRPC listen port. |
| `SIM_PACING` | `audio` | `audio` (like the real orchestrator) or `wallclock` (historical canned verdicts). |
| `SIM_WINDOW_MS` | `5000` | Audio per verdict, per leg (aurigin-deepfake's `analysis_interval_s`). |
| `SIM_CONSUMER` | `deepfake-backend` | `consumer_name` on verdicts and notifications (the orchestrator's consumer name). |
| `SIM_LABEL_PATTERN` | `bonafide` | Comma-separated labels cycled per non-silent window per leg: `bonafide`, `spoofed`, `partially_spoofed`, `unknown`, `error`. |
| `SIM_SILENCE_THRESHOLD_PCT` | `80` | Windows with more silence than this are `silence` verdicts (aurigin-deepfake's VAD gate). Empty = off. |
| `SIM_RECORDING` | `true` | Send `recording_started` / `recording_complete` notifications. |
| `SIM_RECORDING_DIR` | `recordings` | Directory shown in the recording URIs (nothing is written). |
| `SIM_ALERT_ON` | unset (off) | Comma-separated labels that are alert hits. Setting it enables the rule. |
| `SIM_ALERT_NAME` | `<consumer>:alert` | `rule_name` attribute. |
| `SIM_ALERT_MESSAGE` | `<label> detected by <consumer>` | Notification message. |
| `SIM_ALERT_MIN_CONFIDENCE` | unset | Hits also need confidence ≥ this. |
| `SIM_ALERT_MATCHES` / `SIM_ALERT_OF_LAST` | `1` / `1` | Fire when ≥ matches of the last of_last counted verdicts on a leg are hits. |
| `SIM_ALERT_COOLDOWN_S` | `10` | Minimum seconds between alerts of the rule on a call. |
| `AUTH_ENABLED` | `true` | When `false`, the simulator accepts every request unchecked (dev only). |
| `ORCHESTRATOR_SIM_JWT` | (see above) | Demo JWT accepted in `Bearer` metadata. Empty = disable JWT auth. Ignored when `AUTH_ENABLED=false`. |
| `ORCHESTRATOR_SIM_API_KEY` | (see above) | Demo API key accepted in `Bearer` metadata. Empty = disable API-key auth. Ignored when `AUTH_ENABLED=false`. |

The startup log line shows the effective settings (`pacing=audio window=5000ms … alert=…`).

## Ports

Standard AudioVerification listen port `:50053` — distinct from the
`deepfake` simulator (`:50051`) and `fingerprint` simulator (`:50052`)
so all three can run side-by-side on one host.

## Example client

[`examples/python/orchestrator_client.py`](../../python/orchestrator_client.py)
opens a session, streams synthesised silence (`--duration`), a single
WAV (`--audio-file`), every `*.wav` in a directory (`--audio-dir`), or
per-leg files (`--near-end-file` / `--far-end-file` / `--mixed-file`),
and prints every message. Notifications print as their type name, then
their attributes:

```
SESSION | id=call-…
NOTICE  | type=INFO message='recording started'
        | consumer=recorder event_type=recording_started planned_blob_uri=file://recordings/… recording_id=rec-…
NOTICE  | type=INFO message='deepfake-backend session opened (apollo-sim 0.0.0-sim)'
        | call_uuid=call-… consumer=deepfake-backend consumer_session_id=pre-… event_type=consumer_session_opened …
VERDICT | consumer=deepfake-backend offset=0ms label=bonafide score=0.050 confidence=0.900
NOTICE  | type=ACTION_FIRED message='Possible deepfake on this call'
        | audio_offset_ms=10000 call_uuid=call-… consumer=deepfake-backend … result=spoofed rule_name=deepfake-warning …
FINAL   | total_audio_ms=20000
```

The TypeScript counterpart,
[`examples/typescript/orchestrator_client.ts`](../../typescript/orchestrator_client.ts),
prints the same lines.

    # silence smoke-test (silence → `silence` verdicts)
    uv run orchestrator-client --token sk_test_aurigin_sim_demo_0000000000000000 --tls never

    # real audio (single file)
    uv run orchestrator-client --token <jwt> --target host.example:443 \
        --audio-file ../audio/922.wav

    # iterate the whole sample directory
    uv run orchestrator-client --token <jwt> --target host.example:443 \
        --audio-dir ../audio
