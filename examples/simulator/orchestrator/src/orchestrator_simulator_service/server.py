"""grpc.aio server hosting aurigin.client.v1.AudioVerification.

Stands in for platform-backend-services' orchestrator on the SDK-facing
surface. By default (`SIM_PACING=audio`) a session looks like one through
the real orchestrator with a deepfake backend and the recorder enabled:

- `create_session_response` with a `call-<32 hex>` session id.
- Per leg (endpoint, track_id) on its first audio: `recording started` and
  `<consumer> session opened` INFO Notifications (the recorder and the
  deepfake consumer both run per leg in the orchestrator). In production
  these two race; here recording comes first.
- One `Verdict` per `SIM_ANALYSIS_INTERVAL_S` of audio *received* on each
  leg (5 s, like aurigin-deepfake; offsets in audio time), with its
  `silence_pct`. Windows over the silence threshold come back as `silence`;
  others take their label from `SIM_LABEL_PATTERN` (default `bonafide`).
- Optional `alert` action rule (`SIM_ALERT_*`, same fields as an
  `actions[]` entry in the orchestrator's consumers.yaml): an ACTION_FIRED
  Notification right after the verdict that meets it.
- At stream close: per leg the tail verdict, `<consumer> session closed`,
  `recording complete`; then `FinalResult` with `total_audio_ms` summed over
  legs and one `ConsumerFinalResult` per consumer (legs merged by label
  severity, like the orchestrator), `recorder` included with count 0. In
  production everything after the client's half-close is best effort: the
  orchestrator waits 500 ms for it, so these can be missing or reordered.
- Like the orchestrator: a frame with an unknown codec, rate 0 or channels
  0 falls back to s16le / 8000 Hz / mono, a format change mid-stream is
  accepted, and `ClientMetadata` sent before the first audio is dropped.

`SIM_PACING=wallclock` restores the historical behaviour: a canned
BONAFIDE verdict (score 0.5) per observed endpoint every 5 s of wall-clock
time while the stream is open, no Notifications.

Auth: every call must carry `authorization: Bearer <token>`; unknown tokens
get UNAUTHENTICATED. In production Traefik's forwardAuth does this check
(and the error text comes from the proxy). Demo tokens: SIM_JWT /
SIM_API_KEY; SIM_AUTH_ENABLED=false accepts everything.

`Verify` returns UNIMPLEMENTED (as the orchestrator).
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
from pathlib import Path

import grpc
from aurigin.client.v1 import audio_verification_pb2 as pb
from aurigin.client.v1 import audio_verification_pb2_grpc as pb_grpc
from aurigin.common.v1 import endpoint_pb2 as ep_pb
from aurigin.common.v1 import result_pb2 as result_pb
from aurigin_simulator_common import (
    AlertRule,
    AlertWindow,
    AudioWindower,
    bytes_per_sample,
    duration_ms,
    env_bool,
    env_float,
    env_int,
    env_str,
    grpc_port,
    grpc_server_credentials,
    model_revision,
    server_tls,
    silence_pct,
)

log = logging.getLogger("orchestrator_simulator_service")

# Wall-clock mode (historical) cadence + canned verdict.
_VERDICT_INTERVAL_S = 5.0
_CANNED_CONSUMER_NAME = "deepfake"
_CANNED_WINDOW_MS = int(_VERDICT_INTERVAL_S * 1000)

# examples/certs (TLS_MODE=tls / mtls); parents[4] = examples/.
DEFAULT_TLS_DIR = Path(__file__).resolve().parents[4] / "certs"

# Audio mode: what the orchestrator relays from aurigin-deepfake.
_DECISION_THRESHOLD = 0.5
_SIM_INFERENCE_MS = 40  # simulated model time per scored window (wall_ms / rtf)
_TARGET_SAMPLE_RATE = 16000  # aurigin-deepfake resamples every frame to this
_INGRESS_PATH = "aurigin_client"  # every client.v1 call
# client.v1 `source`: the session's `platform` attribute, else aurigin_client.
_SOURCE_BY_PLATFORM = {"macos": "macos", "windows": "windows", "ios": "ios", "android": "android"}
# Orchestrator fallbacks for an unusable frame (grpc_server.py peek loop).
_FALLBACK_CODEC, _FALLBACK_RATE, _FALLBACK_CHANNELS = 1, 8000, 1  # s16le / 8 kHz / mono
# FinalResult merge across legs: the orchestrator's label severity.
_LABEL_SEVERITY = {"spoofed": 3, "replay": 3, "partially_spoofed": 2, "bonafide": 0, "genuine": 0}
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
    # Same as the orchestrator: isoformat() → 2026-12-04T10:11:12.345678+00:00.
    # timezone.utc, not datetime.UTC: the latter needs Python 3.11; simulators support 3.10.
    return datetime.now(timezone.utc).isoformat()  # noqa: UP017


def _source_for_platform(platform: str | None) -> str:
    return _SOURCE_BY_PLATFORM.get((platform or "").strip().lower(), "aurigin_client")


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
    """`SIM_*` settings for the audio-paced mode.

    The deepfake-backend settings carry aurigin-deepfake's names behind the
    `SIM_` prefix (they configure the simulated backend, not the
    orchestrator); the alert fields are the consumers.yaml `actions[]` keys.
    """

    analysis_interval_ms: int = 5000
    min_analysis_ms: int = 1000
    consumer: str = "deepfake-backend"
    label_pattern: tuple[str, ...] = ("bonafide",)
    silence_threshold_pct: float | None = 80.0
    model_name: str = "aurigin/fake_or_real"
    model_version: str = "sim-bonafide"
    recorder: bool = True
    recorder_output_dir: str = "recordings"
    alert: AlertRule | None = None

    @classmethod
    def from_env(cls) -> AudioSimConfig:
        pattern = tuple(p.strip().lower() for p in env_str("SIM_LABEL_PATTERN", "bonafide").split(",") if p.strip())
        unknown = [p for p in pattern if p not in _SCORE_BY_LABEL]
        if unknown or not pattern:
            raise SystemExit(f"SIM_LABEL_PATTERN labels must be among {sorted(_SCORE_BY_LABEL)} (got {unknown or pattern})")
        consumer = env_str("SIM_CONSUMER", "deepfake-backend")
        vad = env_bool("SIM_VAD_ENABLED", True)
        alert = None
        on_result = env_str("SIM_ALERT_ON_RESULT")
        if on_result:
            min_conf = env_str("SIM_ALERT_TRIGGER_MIN_CONFIDENCE")
            try:
                alert = AlertRule.of(
                    on_result,
                    on_source=env_str("SIM_ALERT_ON_SOURCE"),
                    on_ingress=env_str("SIM_ALERT_ON_INGRESS"),
                    name=env_str("SIM_ALERT_NAME", f"{consumer}:alert"),
                    message=env_str("SIM_ALERT_MESSAGE"),
                    min_confidence=float(min_conf) if min_conf else None,
                    matches=env_int("SIM_ALERT_TRIGGER_MATCHES", 1),
                    of_last=env_int("SIM_ALERT_TRIGGER_OF_LAST", 1),
                    # Orchestrator default when a rule has no cooldown_s:
                    # ORCHESTRATOR_INJECT_COOLDOWN_S = 10.
                    cooldown_s=env_float("SIM_ALERT_COOLDOWN_S", 10.0),
                )
            except ValueError as exc:
                raise SystemExit(f"SIM_ALERT_*: {exc}") from None
        return cls(
            analysis_interval_ms=int(round(env_float("SIM_ANALYSIS_INTERVAL_S", 5.0) * 1000)),
            min_analysis_ms=int(round(env_float("SIM_MIN_ANALYSIS_DURATION_S", 1.0) * 1000)),
            consumer=consumer,
            label_pattern=pattern,
            silence_threshold_pct=env_float("SIM_SILENCE_THRESHOLD_PCT", 80.0) if vad else None,
            model_name=env_str("SIM_MODEL_NAME", "aurigin/fake_or_real"),
            # SIM_MODEL_REVISION, else sim-<label pattern> (sim-bonafide, sim-bonafide+spoofed).
            model_version=model_revision(env_str("SIM_MODEL_REVISION"), "+".join(pattern)),
            recorder=env_bool("SIM_RECORDER_ENABLED", True),
            recorder_output_dir=env_str("SIM_RECORDER_OUTPUT_DIR", "recordings"),
            alert=alert,
        )


@dataclass
class _Recording:
    """One recorder session — the orchestrator runs the recorder per leg."""

    recording_id: str
    planned_blob_uri: str
    hasher: object = field(default_factory=hashlib.sha256)
    n_bytes: int = 0
    fmt: tuple[int, int, int] | None = None  # (codec, rate, channels) of the first frame


@dataclass
class _Leg:
    """One (endpoint, track_id) leg: its consumer session + windowing."""

    endpoint: int
    track_id: str
    prediction_id: str
    windower: AudioWindower
    recording: _Recording | None = None
    index: int = 0  # non-silent windows labelled so far (pattern cursor)
    count: int = 0
    scores: list[float] = field(default_factory=list)
    silence_pct_total: float = 0.0
    label: str = ""   # backend aggregate, from consumer_session_closed
    score: float = 0.0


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
                "least one accepted token. Set SIM_AUTH_ENABLED=false to bypass auth (dev only).",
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
                "(see SIM_JWT / SIM_API_KEY env vars).",
            )
            return

        # 1. Handshake — first message must be CreateSessionRequest.
        try:
            first_req = await anext(request_iterator)
        except StopAsyncIteration:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "empty request stream")
            return
        which = first_req.WhichOneof("request")
        if which != "create_session_request":
            await context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                f"first message must be CreateSessionRequest, got {which!r}",
            )
            return
        config = first_req.create_session_request.config
        source = _source_for_platform(config.attributes.get("platform") if config else None)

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
            async for response in self._stream_audio(request_iterator, context, session_id, source):
                yield response

    # ─── audio-paced (default) ────────────────────────────────────────

    async def _stream_audio(self, request_iterator, context, session_id: str, source: str):
        cfg = self._cfg
        legs: dict[tuple[int, str], _Leg] = {}
        rule_applies = cfg.alert is not None and cfg.alert.applies(source, _INGRESS_PATH)
        alerts = AlertWindow(cfg.alert) if rule_applies else None
        metadata_count = 0
        dropped_metadata = 0
        verdict_count = 0

        def _notice(n_type: int, message: str, attributes: dict[str, str]) -> pb.StreamResponse:
            return pb.StreamResponse(notification=pb.Notification(type=n_type, message=message, attributes=attributes))

        def _verdict(leg: _Leg, window) -> list[pb.StreamResponse]:
            nonlocal verdict_count
            gate = cfg.silence_threshold_pct
            codec, rate, channels = leg.windower.format
            # aurigin-deepfake reports silence_pct 0 when its VAD is off.
            measured = silence_pct(window.data, codec=codec, sample_rate_hz=rate, channels=channels) if gate is not None else None
            if gate is not None and measured is not None and measured > gate:
                label, score, confidence = "silence", 0.0, measured / 100.0
            else:
                label = cfg.label_pattern[leg.index % len(cfg.label_pattern)]
                leg.index += 1
                score = _SCORE_BY_LABEL[label]
                confidence = abs(score - 0.5) * 2.0
                if label not in ("error", "unknown"):
                    leg.scores.append(score)
            leg.count += 1
            leg.silence_pct_total += measured or 0.0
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
                        silence_pct=measured or 0.0,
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
                    if not legs:
                        # The orchestrator's peek loop drains everything that
                        # isn't audio until the first frame: metadata sent
                        # before any audio is lost.
                        dropped_metadata += 1
                        continue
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
                # Unusable codec / rate / channels → the orchestrator's fallbacks
                # (it doesn't reject the frame; a wrong codec is mis-decoded).
                codec = frame.codec if bytes_per_sample(frame.codec) is not None else _FALLBACK_CODEC
                rate = frame.sample_rate_hz or _FALLBACK_RATE
                channels = frame.channels or _FALLBACK_CHANNELS

                leg = legs.get(key)
                if leg is None:
                    leg = _Leg(
                        endpoint=key[0],
                        track_id=key[1],
                        prediction_id=f"pre-{uuid.uuid4().hex}",
                        windower=AudioWindower(
                            cfg.analysis_interval_ms,
                            min_analysis_ms=cfg.min_analysis_ms,
                            resample_to=_TARGET_SAMPLE_RATE,
                        ),
                    )
                    legs[key] = leg
                    if cfg.recorder:
                        recording_id = f"rec-{uuid.uuid4().hex}"
                        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")  # noqa: UP017
                        leg.recording = _Recording(
                            recording_id=recording_id,
                            planned_blob_uri=f"file://{cfg.recorder_output_dir}/{ts}_{session_id}_{recording_id}.wav",
                        )
                        yield _notice(
                            _INFO,
                            "recording started",
                            _attrs(
                                event_type="recording_started",
                                consumer="recorder",
                                recording_id=recording_id,
                                planned_blob_uri=leg.recording.planned_blob_uri,
                            ),
                        )
                    yield _notice(
                        _INFO,
                        f"{cfg.consumer} session opened ({cfg.model_name} {cfg.model_version})",
                        _attrs(
                            event_type="consumer_session_opened",
                            consumer=cfg.consumer,
                            consumer_session_id=leg.prediction_id,
                            model_name=cfg.model_name,
                            model_version=cfg.model_version,
                            started_at=_now_iso(),
                            endpoint=_endpoint_name(leg.endpoint),
                            track_id=leg.track_id,
                            call_uuid=session_id,
                        ),
                    )
                if leg.recording is not None:
                    leg.recording.fmt = leg.recording.fmt or (codec, rate, channels)
                    leg.recording.hasher.update(frame.payload)
                    leg.recording.n_bytes += len(frame.payload)
                # Each frame is resampled to 16 kHz mono, so format changes
                # mid-stream simply continue, as in the orchestrator.
                for window in leg.windower.feed(frame.payload, codec=codec, sample_rate_hz=rate, channels=channels):
                    for response in _verdict(leg, window):
                        yield response
        except asyncio.CancelledError:
            # Client went away mid-stream (no half-close): no tail / closing
            # notifications can be delivered.
            log.info("stream cancelled: session=%s verdicts=%d legs=%d", session_id, verdict_count, len(legs))
            raise

        if not legs:
            # Half-close before any audio: the orchestrator answers with an
            # empty FinalResult and no notifications.
            yield pb.StreamResponse(final_result=pb.FinalResult(total_audio_ms=0))
            log.info("stream closed before audio flowed: session=%s dropped_metadata=%d", session_id, dropped_metadata)
            return

        # Stream closed (best effort in production): per leg the tail,
        # consumer_session_closed and recording_complete, then FinalResult.
        for leg in legs.values():
            for window in leg.windower.flush():
                for response in _verdict(leg, window):
                    yield response
            leg.label, leg.score = _aggregate(leg.scores, leg.count)
            leg_ms = leg.windower.total_ms
            wall_ms = len(leg.scores) * _SIM_INFERENCE_MS
            yield _notice(
                _INFO,
                f"{cfg.consumer} session closed ({leg.label})",
                _attrs(
                    event_type="consumer_session_closed",
                    consumer=cfg.consumer,
                    consumer_session_id=leg.prediction_id,
                    overall_label=leg.label,
                    overall_score=leg.score,
                    analysis_count=leg.count,
                    wall_ms=wall_ms,
                    rtf=(wall_ms / leg_ms) if leg_ms else 0.0,
                    endpoint=_endpoint_name(leg.endpoint),
                    track_id=leg.track_id,
                    call_uuid=session_id,
                ),
            )
            rec = leg.recording
            if rec is not None and rec.fmt is not None:
                rec_ms = duration_ms(rec.n_bytes, codec=rec.fmt[0], sample_rate_hz=rec.fmt[1], channels=rec.fmt[2])
                yield _notice(
                    _INFO,
                    f"recording complete ({rec_ms} ms)",
                    _attrs(
                        event_type="recording_complete",
                        consumer="recorder",
                        recording_id=rec.recording_id,
                        blob_uri=rec.planned_blob_uri,
                        duration_ms=rec_ms,
                        bytes=rec.n_bytes,
                        sha256=rec.hasher.hexdigest(),
                        codec=rec.fmt[0],
                        sample_rate_hz=rec.fmt[1],
                    ),
                )

        yield pb.StreamResponse(
            final_result=pb.FinalResult(
                # The orchestrator sums the audio of every leg.
                total_audio_ms=sum(leg.windower.total_ms for leg in legs.values()),
                per_consumer=self._per_consumer(legs.values()),
            )
        )
        log.info(
            "stream closed: session=%s verdicts=%d endpoints_seen=%d client_metadata=%d dropped_metadata=%d",
            session_id,
            verdict_count,
            len(legs),
            metadata_count,
            dropped_metadata,
        )

    def _per_consumer(self, legs) -> list[pb.ConsumerFinalResult]:
        """One ConsumerFinalResult per consumer, as the orchestrator sends: legs
        merged (count and silence summed; label / score from the most severe
        leg, score breaking ties), every configured consumer present —
        `recorder` with count 0 and no label."""
        cfg = self._cfg
        legs = list(legs)
        worst = max(legs, key=lambda leg: (_LABEL_SEVERITY.get(leg.label, -1), leg.score))
        count = sum(leg.count for leg in legs)
        silence_total = sum(leg.silence_pct_total for leg in legs)
        out = [
            pb.ConsumerFinalResult(
                consumer_name=cfg.consumer,
                overall_label=_LABEL_ENUM.get(worst.label, result_pb.RESULT_LABEL_UNSPECIFIED),
                overall_label_raw=worst.label,
                overall_score=worst.score,
                analysis_count=count,
                silence_pct_mean=(silence_total / count) if count else 0.0,
            )
        ]
        if cfg.recorder:
            out.append(pb.ConsumerFinalResult(consumer_name="recorder"))
        return out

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
    jwt = _token_env("SIM_JWT", _DEFAULT_DEMO_JWT)
    if jwt:
        tokens.add(jwt)
    api_key = _token_env("SIM_API_KEY", _DEFAULT_DEMO_API_KEY)
    if api_key:
        tokens.add(api_key)
    return tokens


def _token_env(name: str, default: str) -> str:
    """Unset → the demo token; set to empty → that flavour is disabled."""
    return os.environ.get(name, default).strip()


async def serve(port: int | None = None) -> None:
    port = grpc_port(50053) if port is None else port
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    auth_enabled = env_bool("SIM_AUTH_ENABLED", True)
    accepted = _load_accepted_tokens() if auth_enabled else set()
    if auth_enabled:
        log.info(
            "auth ENABLED — %d accepted token(s), JWT(%s) API_KEY(%s)",
            len(accepted),
            "on" if _token_env("SIM_JWT", _DEFAULT_DEMO_JWT) else "off",
            "on" if _token_env("SIM_API_KEY", _DEFAULT_DEMO_API_KEY) else "off",
        )
    else:
        log.warning(
            "auth DISABLED (SIM_AUTH_ENABLED=false) — every request accepted. "
            "Dev / smoke-test only; never disable in a shared or public deployment.",
        )

    pacing = env_str("SIM_PACING", "audio").lower()
    if pacing not in ("audio", "wallclock"):
        raise SystemExit(f"SIM_PACING must be 'audio' or 'wallclock' (got {pacing!r})")
    audio_config = AudioSimConfig.from_env()
    if pacing == "audio":
        rule = audio_config.alert
        log.info(
            "pacing=audio interval=%gs min_tail=%gs consumer=%s model=%s@%s labels=%s silence_gate=%s recorder=%s alert=%s",
            audio_config.analysis_interval_ms / 1000,
            audio_config.min_analysis_ms / 1000,
            audio_config.consumer,
            audio_config.model_name,
            audio_config.model_version,
            ",".join(audio_config.label_pattern),
            "off" if audio_config.silence_threshold_pct is None else f">{audio_config.silence_threshold_pct:g}%",
            "on" if audio_config.recorder else "off",
            (
                f"{rule.name} on_result={','.join(sorted(rule.on_result))}"
                f" on_source={','.join(sorted(rule.on_source)) or 'any'}"
                f" on_ingress={','.join(sorted(rule.on_ingress)) or 'any'}"
                f" trigger={rule.matches}-of-{rule.of_last} min_confidence={rule.min_confidence}"
                f" cooldown={rule.cooldown_s:g}s"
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
    # Real default TLS_MODE=none (TLS is terminated by Traefik in front).
    tls = server_tls(DEFAULT_TLS_DIR, auto_tls=False)
    creds = grpc_server_credentials(tls)
    bound = server.add_secure_port(bind, creds) if creds is not None else server.add_insecure_port(bind)
    log.info("orchestrator simulator listening on %s (bound port %d, tls_mode=%s)", bind, bound, tls.mode)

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
