"""grpc.aio server hosting aurigin.client.v1.AudioVerification.

Stands in for platform-backend-services' orchestrator on the SDK-facing
surface. By default (`SIM_PACING=audio`) a session looks like one through
the real orchestrator with a deepfake backend and the recorder enabled:

- `create_session_response` with a `call-<32 hex>` session id.
- Per leg (endpoint, track_id) on its first audio: a `consumer_session_opened`
  INFO Notification (the event the orchestrator also publishes on Kafka).
- On the call's first audio: a `recording_started` INFO Notification.
- One `Verdict` per `SIM_WINDOW_MS` of audio *received* on each leg (5 s,
  like aurigin-deepfake; offsets in audio time). Windows over 80 % silence
  come back as `silence`; others take their label from `SIM_LABEL_PATTERN`
  (default all `bonafide`). End-of-stream tail: kept if >= 1 s, else dropped.
- Optional `alert` action rule (`SIM_ALERT_ON` …): an ACTION_FIRED
  Notification when at least `matches` of the last `of_last` counted
  verdicts on a leg are hits, with a cooldown — the orchestrator's `alert`.
- At stream close: `consumer_session_closed` INFO per leg, then
  `recording_complete` INFO, then `FinalResult` (one ConsumerFinalResult
  per consumer leg, as the orchestrator sends).

`SIM_PACING=wallclock` restores the historical behaviour: a canned
BONAFIDE verdict (score 0.5) per observed endpoint every 5 s of wall-clock
time while the stream is open, no Notifications.

Auth is MANDATORY. Every Stream call must carry `authorization: Bearer
<token>` in gRPC metadata (matches the platform spec — same header for
JWTs and API keys). Missing / malformed / unrecognised tokens abort with
UNAUTHENTICATED before any application state is allocated. Two accepted
tokens by default — one JWT-shaped and one API-key-shaped — so SDK
developers can smoke-test both `CALLER_TYPE_USER` and `CALLER_TYPE_CLIENT`
code paths against the same simulator. Override via the
ORCHESTRATOR_SIM_JWT / ORCHESTRATOR_SIM_API_KEY env vars.

`Verify` returns UNIMPLEMENTED (SDK smoke tests use Stream + half-close).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import signal
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

import grpc
from aurigin.client.v1 import audio_verification_pb2 as pb
from aurigin.client.v1 import audio_verification_pb2_grpc as pb_grpc
from aurigin.common.v1 import endpoint_pb2 as ep_pb
from aurigin.common.v1 import result_pb2 as result_pb
from aurigin_simulator_common import AlertRule, AlertWindow, AudioWindower, bytes_per_sample, duration_ms, silence_pct

log = logging.getLogger("orchestrator_simulator_service")

# Wall-clock mode (historical) cadence + canned verdict.
_VERDICT_INTERVAL_S = 5.0
_CANNED_CONSUMER_NAME = "deepfake"
_CANNED_WINDOW_MS = int(_VERDICT_INTERVAL_S * 1000)

# Audio mode: what the orchestrator relays from aurigin-deepfake.
_MODEL_NAME = "apollo-sim"
_MODEL_VERSION = "0.0.0-sim"
_MIN_TAIL_MS = 1000  # aurigin-deepfake min_analysis_duration_s
_DECISION_THRESHOLD = 0.5
_SCORE_BY_LABEL = {"bonafide": 0.05, "spoofed": 0.92, "partially_spoofed": 0.7, "unknown": 0.5, "error": 0.0}
_LABEL_ENUM = {
    "bonafide": result_pb.RESULT_LABEL_BONAFIDE,
    "spoofed": result_pb.RESULT_LABEL_SPOOFED,
    "partially_spoofed": result_pb.RESULT_LABEL_PARTIALLY_SPOOFED,
    "silence": result_pb.RESULT_LABEL_SILENCE,
    "error": result_pb.RESULT_LABEL_ERROR,
    "unknown": result_pb.RESULT_LABEL_UNKNOWN,
}
_INFO = pb.Notification.NOTIFICATION_TYPE_INFO
_ACTION_FIRED = pb.Notification.NOTIFICATION_TYPE_ACTION_FIRED

# Demo token defaults. NOT real credentials — the simulator does exact
# string matching, not JWT signature verification / API-key DB lookup.
# Real orchestrator delegates both to auth-service. Overridden per
# deployment via env vars below.
_DEFAULT_DEMO_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiJkZW1vLXVzZXIiLCJ0ZW5hbnQiOiJkZW1vLXRlbmFudCIsImlhdCI6MTcwMDAwMDAwMH0."
    "aurigin-sim-demo-signature-not-verified"
)
_DEFAULT_DEMO_API_KEY = "sk_test_aurigin_sim_demo_0000000000000000"


def _mint_session_id() -> str:
    return f"call-{uuid.uuid4().hex}"


def _now_iso() -> str:
    # timezone.utc, not datetime.UTC: the latter needs Python 3.11; simulators support 3.10.
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")  # noqa: UP017


def _endpoint_name(endpoint: int) -> str:
    """ENDPOINT_FAR_END → FAR_END (the orchestrator's event spelling)."""
    try:
        return ep_pb.Endpoint.Name(endpoint).removeprefix("ENDPOINT_")
    except ValueError:
        return str(endpoint)


def _attrs(**values) -> dict[str, str]:
    """Notification attributes: stringified, empty / None / UNSPECIFIED omitted."""
    return {
        k: str(v) for k, v in values.items() if v is not None and v != "" and not (k == "endpoint" and v == "UNSPECIFIED")
    }


def _aggregate(scores: list[float], count: int) -> tuple[str, float]:
    """aurigin-deepfake's session aggregate over actionable (non-silence) windows."""
    if count == 0:
        return "unknown", 0.0
    if not scores:
        return "silence", 0.0
    mean = sum(scores) / len(scores)
    spoof = any(s >= _DECISION_THRESHOLD for s in scores)
    bona = any(s < _DECISION_THRESHOLD for s in scores)
    if spoof and bona:
        return "partially_spoofed", mean
    return ("spoofed" if spoof else "bonafide"), mean


@dataclass(frozen=True)
class AudioSimConfig:
    """`SIM_*` settings for the audio-paced mode."""

    window_ms: int = 5000
    consumer: str = "deepfake-backend"
    label_pattern: tuple[str, ...] = ("bonafide",)
    silence_threshold_pct: float | None = 80.0
    recording: bool = True
    recording_dir: str = "recordings"
    alert: AlertRule | None = None

    @classmethod
    def from_env(cls) -> AudioSimConfig:
        pattern = tuple(p.strip().lower() for p in os.environ.get("SIM_LABEL_PATTERN", "bonafide").split(",") if p.strip())
        unknown = [p for p in pattern if p not in _SCORE_BY_LABEL]
        if unknown or not pattern:
            raise SystemExit(f"SIM_LABEL_PATTERN labels must be among {sorted(_SCORE_BY_LABEL)} (got {unknown or pattern})")
        raw_gate = os.environ.get("SIM_SILENCE_THRESHOLD_PCT", "80").strip()
        consumer = os.environ.get("SIM_CONSUMER", "deepfake-backend")
        alert = None
        alert_on = os.environ.get("SIM_ALERT_ON", "").strip()
        if alert_on:
            min_conf = os.environ.get("SIM_ALERT_MIN_CONFIDENCE", "").strip()
            alert = AlertRule.of(
                alert_on.split(","),
                name=os.environ.get("SIM_ALERT_NAME", f"{consumer}:alert"),
                message=os.environ.get("SIM_ALERT_MESSAGE", ""),
                min_confidence=float(min_conf) if min_conf else None,
                matches=int(os.environ.get("SIM_ALERT_MATCHES", "1")),
                of_last=int(os.environ.get("SIM_ALERT_OF_LAST", "1")),
                cooldown_s=float(os.environ.get("SIM_ALERT_COOLDOWN_S", "10")),
            )
        return cls(
            window_ms=int(os.environ.get("SIM_WINDOW_MS", "5000")),
            consumer=consumer,
            label_pattern=pattern,
            silence_threshold_pct=float(raw_gate) if raw_gate else None,
            recording=_env_bool("SIM_RECORDING", True),
            recording_dir=os.environ.get("SIM_RECORDING_DIR", "recordings"),
            alert=alert,
        )


@dataclass
class _Leg:
    """One (endpoint, track_id) leg: its consumer session + windowing."""

    endpoint: int
    track_id: str
    prediction_id: str
    windower: AudioWindower
    index: int = 0  # non-silent windows labelled so far (pattern cursor)
    count: int = 0
    scores: list[float] = field(default_factory=list)


class AudioVerificationSimulatorServicer(pb_grpc.AudioVerificationServicer):
    def __init__(
        self,
        accepted_tokens: set[str],
        *,
        auth_enabled: bool = True,
        pacing: str = "audio",
        audio_config: AudioSimConfig | None = None,
    ) -> None:
        if auth_enabled and not accepted_tokens:
            raise ValueError(
                "AudioVerificationSimulatorServicer with auth_enabled=True requires at "
                "least one accepted token. Set AUTH_ENABLED=false to bypass auth (dev only).",
            )
        self._accepted = accepted_tokens
        self._auth_enabled = auth_enabled
        self._pacing = pacing
        self._cfg = audio_config or AudioSimConfig()

    def _check_auth(self, context: grpc.aio.ServicerContext) -> str | None:
        """Return the presented token if accepted, else None (caller aborts).

        When auth_enabled=False, returns a sentinel string so callers see
        a truthy value and skip the abort path — no token is inspected.
        """
        if not self._auth_enabled:
            return "(auth-disabled)"
        # invocation_metadata is a sequence of (key, value) pairs; keys are
        # lowercased by grpc-python. Take the first `authorization` header
        # if the client sent multiple (they shouldn't).
        for k, v in context.invocation_metadata():
            if k.lower() != "authorization":
                continue
            if not v.startswith("Bearer "):
                return None
            token = v[len("Bearer ") :].strip()
            if token in self._accepted:
                return token
            return None
        return None

    async def Stream(  # noqa: N802 — grpc-generated method name
        self,
        request_iterator,
        context: grpc.aio.ServicerContext,
    ):
        # 0. Auth — mandatory. Reject BEFORE consuming the request stream.
        token = self._check_auth(context)
        if token is None:
            await context.abort(
                grpc.StatusCode.UNAUTHENTICATED,
                "missing or invalid 'authorization: Bearer <token>' metadata; "
                "the simulator accepts the demo JWT + demo API key by default "
                "(see ORCHESTRATOR_SIM_JWT / ORCHESTRATOR_SIM_API_KEY env vars).",
            )
            return

        # 1. Handshake — first message must be CreateSessionRequest.
        try:
            first_req = await anext(request_iterator)
        except StopAsyncIteration:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "empty request stream")
            return
        if first_req.WhichOneof("request") != "create_session_request":
            await context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                "first message must be CreateSessionRequest",
            )
            return

        session_id = _mint_session_id()
        log.info(
            "stream open: session=%s peer=%s token_prefix=%s pacing=%s",
            session_id,
            context.peer(),
            token[:10],
            self._pacing,
        )
        yield pb.StreamResponse(
            create_session_response=pb.CreateSessionResponse(session_id=session_id),
        )

        if self._pacing == "wallclock":
            async for response in self._stream_wallclock(request_iterator, session_id):
                yield response
        else:
            async for response in self._stream_audio(request_iterator, context, session_id):
                yield response

    # ─── audio-paced (default) ────────────────────────────────────────

    async def _stream_audio(self, request_iterator, context, session_id: str):
        cfg = self._cfg
        legs: dict[tuple[int, str], _Leg] = {}
        alerts = AlertWindow(cfg.alert) if cfg.alert is not None else None
        metadata_count = 0
        verdict_count = 0
        recording_id = f"rec-{uuid.uuid4().hex}"
        planned_blob_uri = ""
        rec_hasher = hashlib.sha256()
        rec_bytes = 0
        rec_format: tuple[int, int, int] | None = None

        def _notice(n_type: int, message: str, attributes: dict[str, str]) -> pb.StreamResponse:
            return pb.StreamResponse(notification=pb.Notification(type=n_type, message=message, attributes=attributes))

        def _verdict(leg: _Leg, window) -> list[pb.StreamResponse]:
            nonlocal verdict_count
            codec, rate, channels = leg.windower.format
            measured = silence_pct(window.data, codec=codec, sample_rate_hz=rate, channels=channels)
            if cfg.silence_threshold_pct is not None and measured is not None and measured > cfg.silence_threshold_pct:
                label, score, confidence = "silence", 0.0, measured / 100.0
            else:
                label = cfg.label_pattern[leg.index % len(cfg.label_pattern)]
                leg.index += 1
                score = _SCORE_BY_LABEL[label]
                confidence = abs(score - 0.5) * 2.0
                if label not in ("error", "unknown"):
                    leg.scores.append(score)
            leg.count += 1
            verdict_count += 1
            out = [
                pb.StreamResponse(
                    verdict=pb.Verdict(
                        consumer_name=cfg.consumer,
                        audio_offset_ms=window.offset_ms,
                        duration_ms=window.duration_ms,
                        label=_LABEL_ENUM[label],
                        label_raw=label,
                        score=score,
                        confidence=confidence,
                        endpoint=leg.endpoint,
                        track_id=leg.track_id,
                    ),
                )
            ]
            if alerts is not None and alerts.observe(label, confidence, leg=(_endpoint_name(leg.endpoint), leg.track_id)):
                rule = alerts.rule
                log.info("alert fired: session=%s rule=%s result=%s", session_id, rule.name, label)
                out.append(
                    _notice(
                        _ACTION_FIRED,
                        rule.message or f"{label} detected by {cfg.consumer}",
                        _attrs(
                            rule_name=rule.name,
                            result=label,
                            consumer=cfg.consumer,
                            prediction_id=leg.prediction_id,
                            score=score,
                            audio_offset_ms=window.offset_ms,
                            endpoint=_endpoint_name(leg.endpoint),
                            track_id=leg.track_id,
                            call_uuid=session_id,
                        ),
                    )
                )
            return out

        try:
            async for req in request_iterator:
                kind = req.WhichOneof("request")
                if kind == "client_metadata":
                    cm = req.client_metadata
                    log.info(
                        "client_metadata: session=%s emitted_at_ms=%d attrs=%s",
                        session_id,
                        cm.emitted_at_ms,
                        dict(cm.attributes),
                    )
                    metadata_count += 1
                    continue
                if kind == "client_audio_frame":
                    caf = req.client_audio_frame
                    frame, key = caf.frame, (caf.endpoint, caf.track_id)
                elif kind == "audio_frame":
                    frame, key = req.audio_frame, (ep_pb.ENDPOINT_UNSPECIFIED, "")
                else:
                    continue
                if bytes_per_sample(frame.codec) is None or not frame.sample_rate_hz or not frame.channels:
                    await context.abort(
                        grpc.StatusCode.INVALID_ARGUMENT,
                        f"unsupported audio frame (codec={frame.codec}, rate={frame.sample_rate_hz}, "
                        f"channels={frame.channels})",
                    )
                    return

                if cfg.recording and not planned_blob_uri:
                    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")  # noqa: UP017
                    planned_blob_uri = f"file://{cfg.recording_dir}/{ts}_{session_id}_{recording_id}.wav"
                    yield _notice(
                        _INFO,
                        "recording started",
                        _attrs(
                            event_type="recording_started",
                            consumer="recorder",
                            recording_id=recording_id,
                            planned_blob_uri=planned_blob_uri,
                        ),
                    )
                if cfg.recording:
                    rec_format = rec_format or (frame.codec, frame.sample_rate_hz, frame.channels)
                    rec_hasher.update(frame.payload)
                    rec_bytes += len(frame.payload)

                leg = legs.get(key)
                if leg is None:
                    leg = _Leg(
                        endpoint=key[0],
                        track_id=key[1],
                        prediction_id=f"pre-{uuid.uuid4().hex}",
                        windower=AudioWindower(cfg.window_ms, min_analysis_ms=_MIN_TAIL_MS),
                    )
                    legs[key] = leg
                    yield _notice(
                        _INFO,
                        f"{cfg.consumer} session opened ({_MODEL_NAME} {_MODEL_VERSION})",
                        _attrs(
                            event_type="consumer_session_opened",
                            consumer=cfg.consumer,
                            consumer_session_id=leg.prediction_id,
                            model_name=_MODEL_NAME,
                            model_version=_MODEL_VERSION,
                            started_at=_now_iso(),
                            endpoint=_endpoint_name(leg.endpoint),
                            track_id=leg.track_id,
                            call_uuid=session_id,
                        ),
                    )
                try:
                    windows = leg.windower.feed(
                        frame.payload, codec=frame.codec, sample_rate_hz=frame.sample_rate_hz, channels=frame.channels
                    )
                except ValueError as exc:  # audio format changed mid-stream on this leg
                    await context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
                    return
                for window in windows:
                    for response in _verdict(leg, window):
                        yield response
        except asyncio.CancelledError:
            # Client went away mid-stream (no half-close): no tail / closing
            # notifications can be delivered.
            log.info("stream cancelled: session=%s verdicts=%d legs=%d", session_id, verdict_count, len(legs))
            raise

        # Stream closed: tails, per-leg consumer_session_closed, recording, FinalResult.
        per_consumer: list[pb.ConsumerFinalResult] = []
        for leg in legs.values():
            for window in leg.windower.flush():
                for response in _verdict(leg, window):
                    yield response
            label, score = _aggregate(leg.scores, leg.count)
            yield _notice(
                _INFO,
                f"{cfg.consumer} session closed ({label})",
                _attrs(
                    event_type="consumer_session_closed",
                    consumer=cfg.consumer,
                    consumer_session_id=leg.prediction_id,
                    overall_label=label,
                    overall_score=score,
                    analysis_count=leg.count,
                    endpoint=_endpoint_name(leg.endpoint),
                    track_id=leg.track_id,
                    call_uuid=session_id,
                ),
            )
            per_consumer.append(
                pb.ConsumerFinalResult(
                    consumer_name=cfg.consumer,
                    overall_label=_LABEL_ENUM[label],
                    overall_label_raw=label,
                    overall_score=score,
                    analysis_count=leg.count,
                    model_version=_MODEL_VERSION,
                )
            )
        total_audio_ms = max((leg.windower.total_ms for leg in legs.values()), default=0)
        if cfg.recording and rec_format is not None:
            rec_ms = duration_ms(rec_bytes, codec=rec_format[0], sample_rate_hz=rec_format[1], channels=rec_format[2])
            yield _notice(
                _INFO,
                f"recording complete ({rec_ms} ms)",
                _attrs(
                    event_type="recording_complete",
                    consumer="recorder",
                    recording_id=recording_id,
                    blob_uri=planned_blob_uri,
                    duration_ms=rec_ms,
                    bytes=rec_bytes,
                    sha256=rec_hasher.hexdigest(),
                    codec=rec_format[0],
                    sample_rate_hz=rec_format[1],
                ),
            )
        yield pb.StreamResponse(final_result=pb.FinalResult(total_audio_ms=total_audio_ms, per_consumer=per_consumer))
        log.info(
            "stream closed: session=%s verdicts=%d endpoints_seen=%d client_metadata=%d",
            session_id,
            verdict_count,
            len(legs),
            metadata_count,
        )

    # ─── wall-clock (historical, SIM_PACING=wallclock) ────────────────

    async def _stream_wallclock(self, request_iterator, session_id: str):
        # Drain audio + emit a canned Verdict every _VERDICT_INTERVAL_S.
        # Two concurrent tasks: one draining request_iterator so the client
        # can stream freely, one ticking on the interval. Whichever finishes
        # first (client half-closes or stream cancelled) tears down the other.
        verdict_count = 0
        # Observed attribution from ClientAudioFrame messages — keyed by
        # endpoint so a session carrying NEAR_END + FAR_END frames gets one
        # verdict per endpoint per tick. Raw AudioFrame sessions get a single
        # untagged verdict per tick.
        seen_tracks: dict[int, str] = {}
        metadata_count = 0

        async def _drain() -> None:
            nonlocal metadata_count
            async for req in request_iterator:
                kind = req.WhichOneof("request")
                if kind == "client_audio_frame":
                    caf = req.client_audio_frame
                    seen_tracks[caf.endpoint] = caf.track_id
                elif kind == "client_metadata":
                    cm = req.client_metadata
                    log.info(
                        "client_metadata: session=%s emitted_at_ms=%d attrs=%s",
                        session_id,
                        cm.emitted_at_ms,
                        dict(cm.attributes),
                    )
                    metadata_count += 1

        drain_task = asyncio.create_task(_drain(), name=f"drain-{session_id}")
        try:
            while not drain_task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(drain_task), timeout=_VERDICT_INTERVAL_S)
                except asyncio.TimeoutError:
                    attributions = list(seen_tracks.items()) if seen_tracks else [(0, "")]
                    for endpoint, track_id in attributions:
                        yield pb.StreamResponse(
                            verdict=pb.Verdict(
                                consumer_name=_CANNED_CONSUMER_NAME,
                                audio_offset_ms=verdict_count * _CANNED_WINDOW_MS,
                                duration_ms=_CANNED_WINDOW_MS,
                                label=result_pb.RESULT_LABEL_BONAFIDE,
                                label_raw="bonafide",
                                score=0.5,
                                confidence=0.5,
                                endpoint=endpoint,
                                track_id=track_id,
                            ),
                        )
                    verdict_count += 1
        finally:
            if not drain_task.done():
                drain_task.cancel()
                try:
                    await drain_task
                except (asyncio.CancelledError, Exception):
                    pass

        yield pb.StreamResponse(
            final_result=pb.FinalResult(
                total_audio_ms=verdict_count * _CANNED_WINDOW_MS,
                per_consumer=[
                    pb.ConsumerFinalResult(
                        consumer_name=_CANNED_CONSUMER_NAME,
                        overall_label=result_pb.RESULT_LABEL_BONAFIDE,
                        overall_label_raw="bonafide",
                        overall_score=0.5,
                        analysis_count=verdict_count,
                    ),
                ],
            ),
        )
        log.info(
            "stream closed: session=%s verdicts=%d endpoints_seen=%d client_metadata=%d",
            session_id,
            verdict_count,
            len(seen_tracks),
            metadata_count,
        )

    async def Verify(  # noqa: N802 — grpc-generated method name
        self,
        _request: pb.VerifyRequest,
        context: grpc.aio.ServicerContext,
    ) -> pb.VerifyResponse:
        # Auth check still applies — same UNAUTHENTICATED behaviour as Stream.
        if self._check_auth(context) is None:
            await context.abort(
                grpc.StatusCode.UNAUTHENTICATED,
                "missing or invalid 'authorization: Bearer <token>' metadata",
            )
            return pb.VerifyResponse()  # unreachable
        await context.abort(
            grpc.StatusCode.UNIMPLEMENTED,
            "Verify is not implemented in this simulator — use Stream + half-close.",
        )
        return pb.VerifyResponse()  # unreachable; satisfies type checker


def _load_accepted_tokens() -> set[str]:
    """Assemble the set of tokens the simulator will accept.

    Both env vars carry a default so `docker compose up` works with no
    configuration; unset either to skip that auth flavour, or override
    with a real value for smoke-testing against a specific token.
    """
    tokens: set[str] = set()
    jwt = os.environ.get("ORCHESTRATOR_SIM_JWT", _DEFAULT_DEMO_JWT)
    if jwt:
        tokens.add(jwt)
    api_key = os.environ.get("ORCHESTRATOR_SIM_API_KEY", _DEFAULT_DEMO_API_KEY)
    if api_key:
        tokens.add(api_key)
    return tokens


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


async def serve(port: int) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    auth_enabled = _env_bool("AUTH_ENABLED", True)
    accepted = _load_accepted_tokens() if auth_enabled else set()
    if auth_enabled:
        log.info(
            "auth ENABLED — %d accepted token(s), JWT(%s) API_KEY(%s)",
            len(accepted),
            "on" if os.environ.get("ORCHESTRATOR_SIM_JWT", _DEFAULT_DEMO_JWT) else "off",
            "on" if os.environ.get("ORCHESTRATOR_SIM_API_KEY", _DEFAULT_DEMO_API_KEY) else "off",
        )
    else:
        log.warning(
            "auth DISABLED (AUTH_ENABLED=false) — every request accepted. "
            "Dev / smoke-test only; never disable in a shared or public deployment.",
        )

    pacing = os.environ.get("SIM_PACING", "audio").strip().lower()
    if pacing not in ("audio", "wallclock"):
        raise SystemExit(f"SIM_PACING must be 'audio' or 'wallclock' (got {pacing!r})")
    audio_config = AudioSimConfig.from_env()
    if pacing == "audio":
        rule = audio_config.alert
        log.info(
            "pacing=audio window=%dms consumer=%s labels=%s silence_gate=%s recording=%s alert=%s",
            audio_config.window_ms,
            audio_config.consumer,
            ",".join(audio_config.label_pattern),
            "off" if audio_config.silence_threshold_pct is None else f">{audio_config.silence_threshold_pct:g}%",
            "on" if audio_config.recording else "off",
            (
                f"{rule.name} on={','.join(sorted(rule.on_result))} {rule.matches}-of-{rule.of_last} "
                f"min_confidence={rule.min_confidence} cooldown={rule.cooldown_s:g}s"
                if rule
                else "off"
            ),
        )
    else:
        log.info("pacing=wallclock (canned BONAFIDE verdict every %.0fs, no notifications)", _VERDICT_INTERVAL_S)

    server = grpc.aio.server()
    pb_grpc.add_AudioVerificationServicer_to_server(
        AudioVerificationSimulatorServicer(
            accepted, auth_enabled=auth_enabled, pacing=pacing, audio_config=audio_config
        ),
        server,
    )
    bind = f"0.0.0.0:{port}"
    bound = server.add_insecure_port(bind)
    log.info("orchestrator simulator listening on %s (bound port %d)", bind, bound)

    await server.start()

    # Graceful shutdown on SIGINT / SIGTERM — matches deepfake sim behaviour.
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            # Signal handlers unavailable on some platforms (Windows). Fall
            # back to KeyboardInterrupt propagation via wait_for_termination.
            pass

    stop_task = asyncio.create_task(stop_event.wait(), name="stop-waiter")
    term_task = asyncio.create_task(server.wait_for_termination(), name="server-wait")
    done, pending = await asyncio.wait(
        {stop_task, term_task},
        return_when=asyncio.FIRST_COMPLETED,
    )
    for t in pending:
        t.cancel()

    log.info("shutting down")
    await server.stop(grace=5)
    sys.stdout.flush()
