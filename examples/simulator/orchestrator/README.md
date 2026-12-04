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
| Each leg's first audio | `notification` INFO `recording started`, attributes `event_type=recording_started`, `consumer=recorder`, `recording_id=rec-…`, `planned_blob_uri=file://recordings/<ts>_<call>_<rec>.wav` (no leg attributes) | orchestrator relaying recorder-service, which runs per leg |
| Each leg's first audio | `notification` INFO `deepfake-backend session opened (aurigin/fake_or_real sim-bonafide)`, attributes `event_type=consumer_session_opened`, `consumer`, `consumer_session_id=pre-…`, `model_name`, `model_version`, `started_at` (`2026-…T…:….123456+00:00`), `endpoint`, `track_id`, `call_uuid` | orchestrator relaying the deepfake consumer's session open |
| Every `SIM_ANALYSIS_INTERVAL_S` (5 s) of audio on a leg | `verdict`: offset / duration in **audio time**, `silence_pct`, `endpoint` / `track_id` of the leg. Windows over 80 % silence → `silence` (confidence = silence share); others take the next label of `SIM_LABEL_PATTERN`. Scores: bonafide 0.05, spoofed 0.92, partially_spoofed 0.7; `confidence = \|score − 0.5\| × 2`. | aurigin-deepfake via the orchestrator |
| Alert rule met (`SIM_ALERT_ON_RESULT` set) | `notification` ACTION_FIRED right after that verdict, message = `SIM_ALERT_MESSAGE` or `<label> detected by <consumer>`, attributes `rule_name`, `result`, `consumer`, `prediction_id`, `score`, `audio_offset_ms`, `endpoint`, `track_id`, `call_uuid` | orchestrator `alert` action rule |
| Half-close | per leg: the tail window (if ≥ 1 s), `deepfake-backend session closed (<label>)` with `overall_label`, `overall_score`, `analysis_count`, `wall_ms`, `rtf`, then `recording complete (<ms> ms)` with `recording_id`, `blob_uri`, `duration_ms`, `bytes`, `sha256`, `codec`, `sample_rate_hz`; then `final_result` | orchestrator |

`final_result` has `total_audio_ms` **summed over all legs** and one
`ConsumerFinalResult` **per consumer**, like the orchestrator: the legs
of `deepfake-backend` are merged (counts summed, `silence_pct_mean` over
all its verdicts, label and score from the most severe leg — spoofed >
partially_spoofed > bonafide, score breaking ties), and `recorder` is
always listed with `analysis_count` 0 and no label. Each leg's label is
aurigin-deepfake's aggregate: `partially_spoofed` when both sides of 0.5
appear, `silence` when only silence, `unknown` with no windows. No audio
at all → just an empty `final_result`, no notifications.

A leg is an (`endpoint`, `track_id`) pair from `ClientAudioFrame`; raw
`AudioFrame`s form one unattributed leg (no `endpoint` attribute on its
notifications).

**Ordering and delivery.** Here the order above is fixed and every
message arrives. In production, `recording started` and `session opened`
race each other, and everything after the client's half-close (tail
verdicts, `session closed`, `recording complete`) is best effort: the
orchestrator waits 500 ms for it before sending `final_result`. Don't
make a client depend on those messages or on their order.

**Audio the orchestrator accepts.** A frame with an unknown codec
(`UNSPECIFIED`, `OPUS`), rate 0 or channels 0 isn't rejected: it falls
back to s16le / 8000 Hz / mono, as in the orchestrator (a wrong codec is
then mis-decoded). A codec or rate change mid-stream continues on the
same timeline.

### Alert rule

Off unless `SIM_ALERT_ON_RESULT` is set. The settings are the fields of
an `actions[]` entry with `type: alert` in the orchestrator's
`consumers.yaml`:

| consumers.yaml | Simulator |
|---|---|
| `name` | `SIM_ALERT_NAME` |
| `on_result` | `SIM_ALERT_ON_RESULT` |
| `on_source` | `SIM_ALERT_ON_SOURCE` |
| `on_ingress` | `SIM_ALERT_ON_INGRESS` |
| `trigger.min_confidence` | `SIM_ALERT_TRIGGER_MIN_CONFIDENCE` |
| `trigger.matches` / `trigger.of_last` | `SIM_ALERT_TRIGGER_MATCHES` / `SIM_ALERT_TRIGGER_OF_LAST` |
| `cooldown_s` | `SIM_ALERT_COOLDOWN_S` |
| `message` | `SIM_ALERT_MESSAGE` |

`on_ingress` and `trigger` are being added to the orchestrator
(platform-backend-services) with exactly this behaviour; the simulator
already has it.

- **Which calls:** `on_source` / `on_ingress` (comma-separated; empty =
  any) filter on the call. For client.v1 the source is the session's
  `platform` attribute (`macos`, `windows`, `ios`, `android`; anything
  else `aurigin_client`) and the ingress is always `aurigin_client`.
- A verdict is a **hit** when its label is in `on_result` and its
  confidence ≥ `trigger.min_confidence` (when set).
- `silence` / `error` / `unknown` verdicts don't count; any other label
  takes a slot in the window as a non-hit.
- The alert fires when ≥ `matches` of the last `of_last` counted verdicts
  **on the same leg** are hits; the leg's window then resets.
- `cooldown_s` (default 10, the orchestrator's `INJECT_COOLDOWN_S`)
  applies per rule for the whole call; a suppressed alert still resets
  the window.

Example — two of the last three windows spoofed, with confidence ≥ 0.6:

```bash
SIM_LABEL_PATTERN=bonafide,spoofed,spoofed,bonafide \
SIM_ALERT_ON_RESULT=spoofed,partially_spoofed SIM_ALERT_TRIGGER_MIN_CONFIDENCE=0.6 \
SIM_ALERT_TRIGGER_MATCHES=2 SIM_ALERT_TRIGGER_OF_LAST=3 SIM_ALERT_COOLDOWN_S=30 \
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

Like the orchestrator, `ClientMetadata` sent **before the first audio
frame** is dropped: it isn't logged, only counted as `dropped_metadata=N`
on the close line. Send metadata after audio has started.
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
- **No failure notifications** — no `recording failed` WARNING.
- **`Verify` is UNIMPLEMENTED**, as in the orchestrator — SDK smoke tests
  use `Stream` + half-close.
- **Plaintext by default** — like the orchestrator (`TLS_MODE=none`);
  real deployments terminate TLS in Traefik in front of it. Set
  `TLS_MODE=tls` / `mtls` to serve the example certs.

## Run — Docker (recommended)

```bash
cd examples/simulator/orchestrator
docker compose up --build                                       # audio-paced
SIM_PACING=wallclock docker compose up --build                  # historical
SIM_LABEL_PATTERN=bonafide,spoofed,spoofed SIM_ALERT_ON_RESULT=spoofed \
  SIM_ALERT_TRIGGER_MATCHES=2 SIM_ALERT_TRIGGER_OF_LAST=3 docker compose up --build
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

Default port `50053`; override with `GRPC_PORT=…`.

From `examples/python/`, `just sim-orchestrator` starts it on `:50053`,
the port `just orchestrator-client` targets by default; pass another
port as the argument, e.g. `just sim-orchestrator 50051` to sit where
SDK clients expect the real orchestrator. Prefix `SIM_*` variables to
configure it: `SIM_ALERT_ON_RESULT=spoofed just sim-orchestrator`.

## Auth (mandatory by default)

Every `Stream` (and `Verify`) call MUST carry a Bearer token in gRPC
metadata — same header the real orchestrator will require, per
`aurigin.common.v1.Principal` (both JWT and API-key callers use it):

```
authorization: Bearer <token>
```

Missing / malformed / unrecognised tokens abort with `UNAUTHENTICATED`
BEFORE any application state is allocated. In production the check is
Traefik's forwardAuth to auth-service, so the error text comes from the
proxy: rely on the status code, not the message.

Set `SIM_AUTH_ENABLED=false` to bypass the check entirely — every request
is accepted, no metadata is inspected. Intended for quick local smokes
only; never disable in a shared or public deployment.

The simulator accepts **two** demo tokens out of the box — one JWT-shaped
and one API-key-shaped — so SDK developers can exercise both the
`CALLER_TYPE_USER` (JWT) and `CALLER_TYPE_CLIENT` (API key) code paths
against the same server:

| Env var | Default (baked into the image) | Represents |
|---|---|---|
| `SIM_JWT` | `eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJkZW1vLXVzZXIiLCJ0ZW5hbnQiOiJkZW1vLXRlbmFudCIsImlhdCI6MTcwMDAwMDAwMH0.aurigin-sim-demo-signature-not-verified` | Demo user JWT — `CALLER_TYPE_USER`. Signature is NOT verified — the simulator does exact string matching, not real JWT validation. |
| `SIM_API_KEY` | `sk_test_aurigin_sim_demo_0000000000000000` | Demo API key — `CALLER_TYPE_CLIENT`. Matches the `sk_…` prefix the platform uses for developer keys. |

Override either env var to smoke-test against your own token; set to an
empty string to disable that flavour.

## Configuration

| Env | Default | Purpose |
|---|---|---|
| `GRPC_PORT` | `50053` | gRPC listen port. |
| `SIM_PACING` | `audio` | `audio` (like the real orchestrator) or `wallclock` (historical canned verdicts). |
| `TLS_MODE` | `none` | `none` \| `tls` \| `mtls`, as in the orchestrator; `TLS_CERT` / `TLS_KEY` / `TLS_CLIENT_CA` default to `examples/certs/`. |
| `SIM_ANALYSIS_INTERVAL_S` | `5.0` | Audio per verdict, per leg (aurigin-deepfake's `ANALYSIS_INTERVAL_S`). |
| `SIM_MIN_ANALYSIS_DURATION_S` | `1.0` | Shortest end-of-stream tail that still gets a verdict (aurigin-deepfake's `MIN_ANALYSIS_DURATION_S`). |
| `SIM_VAD_ENABLED` | `true` | Silence gate of the simulated deepfake backend (its `VAD_ENABLED`). Off: no `silence` verdicts, `silence_pct` 0. |
| `SIM_SILENCE_THRESHOLD_PCT` | `80` | Windows with more silence than this are `silence` verdicts (its `SILENCE_THRESHOLD_PCT`). |
| `SIM_MODEL_NAME` / `SIM_MODEL_REVISION` | `aurigin/fake_or_real` / `sim-<label pattern>` | Model reported in `session opened` (the backend's `MODEL_NAME` / `MODEL_REVISION`). |
| `SIM_CONSUMER` | `deepfake-backend` | `consumer_name` on verdicts and notifications (the consumer's `name` in consumers.yaml). |
| `SIM_LABEL_PATTERN` | `bonafide` | Comma-separated labels cycled per non-silent window per leg: `bonafide`, `spoofed`, `partially_spoofed`, `unknown`, `error`. |
| `SIM_RECORDER_ENABLED` | `true` | The `recorder` consumer: `recording_started` / `recording_complete` notifications and its `per_consumer` entry. |
| `SIM_RECORDER_OUTPUT_DIR` | `recordings` | Directory shown in the recording URIs (recorder-service's `OUTPUT_DIR`; nothing is written). |
| `SIM_ALERT_ON_RESULT` | unset (off) | `on_result`: comma-separated labels that are alert hits. Setting it enables the rule. |
| `SIM_ALERT_ON_SOURCE` / `SIM_ALERT_ON_INGRESS` | unset (any) | `on_source` / `on_ingress`: calls the rule applies to. |
| `SIM_ALERT_NAME` | `<consumer>:alert` | `name`, sent as the `rule_name` attribute. |
| `SIM_ALERT_MESSAGE` | `<label> detected by <consumer>` | `message` of the notification. |
| `SIM_ALERT_TRIGGER_MIN_CONFIDENCE` | unset | `trigger.min_confidence`: hits also need confidence ≥ this. |
| `SIM_ALERT_TRIGGER_MATCHES` / `SIM_ALERT_TRIGGER_OF_LAST` | `1` / `1` | `trigger.matches` / `trigger.of_last`: fire when ≥ matches of the last of_last counted verdicts on a leg are hits. |
| `SIM_ALERT_COOLDOWN_S` | `10` | `cooldown_s`: minimum seconds between alerts of the rule on a call. |
| `SIM_AUTH_ENABLED` | `true` | When `false`, the simulator accepts every request unchecked (dev only). |
| `SIM_JWT` | (see above) | Demo JWT accepted in `Bearer` metadata. Empty = disable JWT auth. Ignored when `SIM_AUTH_ENABLED=false`. |
| `SIM_API_KEY` | (see above) | Demo API key accepted in `Bearer` metadata. Empty = disable API-key auth. Ignored when `SIM_AUTH_ENABLED=false`. |

Names: settings of the simulated deepfake backend and recorder carry their
real names behind `SIM_`; the alert settings are the consumers.yaml keys;
`GRPC_PORT` / `TLS_*` are the orchestrator's own. The startup log line
shows the effective settings (`pacing=audio interval=5s … alert=…`).

## Ports

Default listen port `:50053` (`GRPC_PORT`) — distinct from the
analyser simulators' `:50051` so they can run side by side. Note that
`just sim-deepfake` also uses `:50053`; pass another port to run both.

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
NOTICE  | type=INFO message='deepfake-backend session opened (aurigin/fake_or_real sim-bonafide)'
        | call_uuid=call-… consumer=deepfake-backend consumer_session_id=pre-… event_type=consumer_session_opened …
VERDICT | consumer=deepfake-backend offset=0ms label=bonafide score=0.050 confidence=0.900 silence=41%
VERDICT | consumer=deepfake-backend offset=5000ms label=spoofed score=0.920 confidence=0.840 silence=4%
VERDICT | consumer=deepfake-backend offset=10000ms label=spoofed score=0.920 confidence=0.840 silence=7%
NOTICE  | type=ACTION_FIRED message='Possible deepfake on this call'
        | audio_offset_ms=10000 call_uuid=call-… consumer=deepfake-backend … result=spoofed rule_name=deepfake-warning …
…
NOTICE  | type=INFO message='deepfake-backend session closed (partially_spoofed)'
        | analysis_count=5 … overall_label=partially_spoofed overall_score=0.398 rtf=0.0083 wall_ms=200
NOTICE  | type=INFO message='recording complete (23999 ms)'
        | blob_uri=file://recordings/… bytes=… codec=1 consumer=recorder duration_ms=23999 … sha256=…
FINAL   | total_audio_ms=23999
        | consumer=deepfake-backend label=partially_spoofed score=0.398 count=5 silence_mean=22%
        | consumer=recorder label=- score=0.000 count=0 silence_mean=0%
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
