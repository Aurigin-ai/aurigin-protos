"""Per-session scenario runner.

Two modes, chosen by the scenario's `backend_simulation.pacing`:

- **audio** (`_run_audio_paced`): behaves like aurigin-deepfake — one
  AnalysisResult per analysis interval of audio *received*, the tail at
  stream close per tail_strategy, measured-silence gate, DetectionConfig
  overrides honoured. No audio, no results.
- **scheduled** (default, everything below): replays a wall-clock
  timeline from session start, independent of the audio received.

The scheduled mode drives a single DetectDeepfake bidi RPC from a Scenario:
- emits CreateSessionResponse with a generated session_id,
- schedules curve samples + explicit events along the scenario's timeline,
- applies network latency/jitter on each emission,
- aborts the stream with the configured gRPC status if grpc.terminate_at_ms is set,
- drains the client's audio chunks in the background (content ignored),
- emits FinalResult on stream close (with the last computed score and the
  scenario's chosen label).
"""

from __future__ import annotations

import asyncio
import os
import random
import sys
import uuid
from dataclasses import dataclass, field
from statistics import mean
from typing import Any

import grpc
from aurigin.deepfake_detection.v1 import deepfake_detection_pb2 as pb
from aurigin.media.v1 import audio_frame_pb2 as af_pb
from aurigin_simulator_common import (
    AudioWindower,
    CodecUnimplementedError,
    TailStrategy,
    Window,
    model_revision,
)
from aurigin_simulator_common import silence_pct as measure_silence_pct

from . import curves
from .loader import Scenario

# Per-window label sentinels — kept as bare literals so the sim has no
# runtime dependency on a producer enum module.
_LABEL_SILENCE = "silence"
_LABEL_BONAFIDE = "bonafide"
_LABEL_SPOOFED = "spoofed"
_LABEL_PARTIALLY_SPOOFED = "partially_spoofed"
_LABEL_UNKNOWN = "unknown"
_LABEL_ERROR = "error"

# Simulated model time per scored window, for FinalResult.wall_ms / rtf
# (aurigin-deepfake sums each window's inference time; silence adds 0).
_SIM_INFERENCE_MS = 40
# aurigin-deepfake's TARGET_SAMPLE_RATE: every frame is resampled to it.
_TARGET_SAMPLE_RATE = 16000

# Session-level decision threshold matching deepfake-service's default.
_DECISION_THRESHOLD = 0.5


def _aggregate_final(
    actionable_scores: list[float],
    analysis_count: int,
    threshold: float = 0.5,
) -> tuple[float, str]:
    """Aggregate the session over actionable windows only.

    Mirrors the deepfake-service aggregator (A1 rule): silence
    sentinels are excluded from the mean so their 0.0 scores don't
    bias the result toward bonafide; a session with both a spoofed-
    side and bonafide-side actionable window emits ``partially_spoofed``.
    """
    overall_score = float(mean(actionable_scores)) if actionable_scores else 0.0
    if analysis_count == 0:
        return overall_score, _LABEL_UNKNOWN
    if not actionable_scores:
        return overall_score, _LABEL_SILENCE
    has_spoof = any(s >= threshold for s in actionable_scores)
    has_bona = any(s < threshold for s in actionable_scores)
    if has_spoof and has_bona:
        return overall_score, _LABEL_PARTIALLY_SPOOFED
    return overall_score, _LABEL_SPOOFED if has_spoof else _LABEL_BONAFIDE

_STATUS_CODE_BY_NAME = {code.name: code for code in grpc.StatusCode}

# Opt-in per-emission logging. Always-on logs (start / fault / end) are below
# in run_session — this flag only gates the (potentially noisy) one-line-per-
# AnalysisResult output.
_LOG_ANALYSES = os.environ.get("SIM_LOG_ANALYSES", "").lower() in ("1", "true", "yes")


def _log(session_id: str, message: str) -> None:
    """Prefix every server-side log line with the session id for grep-ability.

    Writes to sys.stderr (not stdout) and bypasses Python's print() so
    process-manager wrappers (uv, hatch entry-point shims, just) can't
    silently buffer the destination. The startup line in server.py works
    the same way for the same reason.
    """
    sys.stderr.write(f"[{session_id}] {message}\n")
    sys.stderr.flush()

# Sentinel marking the end of the scheduled timeline. Consumed by the
# main generator loop to know it can stop pulling from the queue.
_TIMELINE_DONE = object()

# Bytes per sample for the wire formats the deepfake-service decoder
# accepts. Used by _drain_audio's defensive duration-from-bytes fallback
# when the AudioBuffer doesn't populate duration_ns, and by the
# AudioFrame branch (which never carries a duration field). Keyed both
# by AudioBuffer.format strings and AudioCodec enum values.
_BYTES_PER_SAMPLE = {
    "S16LE": 2, "F32LE": 4,                           # AudioBuffer.format strings
    af_pb.AUDIO_CODEC_S16LE: 2, af_pb.AUDIO_CODEC_S16BE: 2,
    af_pb.AUDIO_CODEC_S24LE: 3, af_pb.AUDIO_CODEC_S32LE: 4,
    af_pb.AUDIO_CODEC_F32LE: 4,
    af_pb.AUDIO_CODEC_PCMU: 1, af_pb.AUDIO_CODEC_PCMA: 1,
}


@dataclass
class _SessionState:
    session_id: str
    started_at: float                  # asyncio loop time
    accumulated_audio_ms: int = 0
    last_score: float = 0.0
    last_label: str = "bonafide"
    analysis_count: int = 0
    # A1 (see _aggregate_final): scores from actionable windows only —
    # silence sentinels are excluded so they don't bias the final mean.
    actionable_scores: list[float] = field(default_factory=list)
    silence_pct_total: float = 0.0  # sum of every emitted result's silence_pct
    scored_windows: int = 0         # windows the "model" ran on (not silence)

    def now_ms(self, loop: asyncio.AbstractEventLoop) -> int:
        return int((loop.time() - self.started_at) * 1000)


def _make_session_id() -> str:
    # Same shape as aurigin-deepfake: "pre-" (= prediction) + full UUID hex.
    return f"pre-{uuid.uuid4().hex}"


def _make_analysis_result(
    state: _SessionState,
    t_ms: int,
    score: float,
    label: str,
    confidence: float,
    duration_ms: int,
    silence_pct: float | None = None,
) -> pb.DetectDeepfakeResponse:
    state.last_score = score
    state.last_label = label
    state.analysis_count += 1
    # The real service drops windows whose inference failed, so a scripted
    # `error` result never weighs on the aggregate either.
    if label not in (_LABEL_SILENCE, _LABEL_ERROR):
        state.actionable_scores.append(score)
        state.scored_windows += 1
    state.silence_pct_total += silence_pct or 0.0
    result = pb.AnalysisResult(
        audio_offset_ms=t_ms,
        duration_ms=duration_ms,
        score=score,
        label=label,
        confidence=confidence,
    )
    # Only the audio-paced mode measures silence; scheduled scenarios leave
    # the field unset (0), as before.
    if silence_pct is not None:
        result.silence_pct = silence_pct
    return pb.DetectDeepfakeResponse(analysis_result=result)


async def _apply_network(network, rng: random.Random) -> None:
    delay_ms = network.base_latency_ms
    if network.jitter_ms:
        delay_ms += rng.randint(-network.jitter_ms, network.jitter_ms)
    if delay_ms > 0:
        await asyncio.sleep(delay_ms / 1000)


async def _drain_audio(request_iterator, state: _SessionState) -> None:
    """Consume audio chunks so the client can finish writing. Content ignored
    by the simulator — the scenario drives output, not the audio bytes."""
    logged_format = False
    async for msg in request_iterator:
        # Accept both wire shapes so the simulator works against clients
        # on either aurigin-protos 0.2.x (AudioBuffer) or 0.3.x+ (AudioFrame).
        if msg.HasField("audio"):
            buf = msg.audio
            if not logged_format:
                _log(
                    state.session_id,
                    f"audio | shape=AudioBuffer | format={buf.format or '?'} | "
                    f"rate={buf.rate} | channels={buf.channels}",
                )
                logged_format = True
            if buf.duration_ns > 0:
                state.accumulated_audio_ms += int(buf.duration_ns // 1_000_000)
            elif buf.rate and buf.channels:
                bps = _BYTES_PER_SAMPLE.get(buf.format, 2)
                state.accumulated_audio_ms += int(
                    len(buf.buffer) / bps / buf.channels / buf.rate * 1000
                )
        elif msg.HasField("audio_frame"):
            frame = msg.audio_frame
            if not logged_format:
                codec_name = af_pb.AudioCodec.Name(frame.codec)
                _log(
                    state.session_id,
                    f"audio | shape=AudioFrame | codec={codec_name} | "
                    f"rate={frame.sample_rate_hz} | channels={frame.channels}",
                )
                logged_format = True
            # AudioFrame has no duration field; derive from bytes when
            # the codec + rate + channels let us. Unknown codecs
            # (UNSPECIFIED, OPUS) are skipped from the accumulator.
            bps = _BYTES_PER_SAMPLE.get(frame.codec)
            if bps and frame.sample_rate_hz and frame.channels:
                state.accumulated_audio_ms += int(
                    len(frame.payload) / bps / frame.channels / frame.sample_rate_hz * 1000
                )


async def _emit_timeline(
    scenario: Scenario,
    state: _SessionState,
    rng: random.Random,
    loop: asyncio.AbstractEventLoop,
    out_queue: asyncio.Queue,
) -> None:
    """Walk the scheduled timeline in order, sleeping between emissions."""
    timeline = _build_timeline(scenario)
    for at_ms, item in timeline:
        sleep_for = (at_ms / 1000.0) - (loop.time() - state.started_at)
        if sleep_for > 0:
            await asyncio.sleep(sleep_for)
        await _apply_network(scenario.network, rng)
        response = _materialise(item, scenario, state, rng, at_ms)
        if response is not None:
            await out_queue.put(response)
    await out_queue.put(_TIMELINE_DONE)


def _build_timeline(scenario: Scenario) -> list[tuple[int, dict[str, Any]]]:
    """Combine emissions (from backend_simulation or curve) + explicit events.

    Two scheduling modes:
      - **backend_simulation** (declarative): emissions are computed from
        (stream.duration_ms, analysis_interval_ms, min_analysis_duration_ms,
        tail_strategy). Mirrors how deepfake-service actually windows a
        finite-length audio stream. Curve still consulted for score values.
      - **curve.emit_every_ms** (scripted): emissions on a fixed wallclock
        grid driven by the curve. Pre-existing behavior; unchanged.

    Events are always overlaid on top.
    """
    items: list[tuple[int, dict[str, Any]]] = []

    bs = scenario.backend_simulation
    if bs is not None:
        items.extend(_emissions_from_backend_simulation(scenario))
    else:
        curve = scenario.confidence_curve
        if curve is not None:
            every = curve.get("emit_every_ms", 1000)
            for t in range(every, scenario.stream.duration_ms + 1, every):
                items.append((t, {"kind": "curve_sample", "at_ms": t}))

    for ev in scenario.events:
        items.append((ev.at_ms, {"kind": "event", "event": ev}))

    items.sort(key=lambda x: x[0])
    return items


def _emissions_from_backend_simulation(
    scenario: Scenario,
) -> list[tuple[int, dict[str, Any]]]:
    """Mirror dfs's window-emission rules over a finite stream.

    Walks the [0, duration_ms] interval in `analysis_interval_ms` steps and
    emits one `computed_emission` per main window. Residual after the last
    main window is handled per `tail_strategy`:

      - drop: residual < min_analysis_duration_ms → silently skipped
              residual ≥ min_analysis_duration_ms → emitted as a short tail
              window with duration_ms = residual
      - extend: residual < min_analysis_duration_ms → folded into the prior
                window (last main emission shifts to t=duration_ms with
                duration_ms = analysis_interval_ms + residual)
                residual ≥ min_analysis_duration_ms → same as drop's else branch
      - recompute: residual < min_analysis_duration_ms → last main emission
                slides back so it ends at end-of-stream (offset shifts to
                duration_ms - analysis_interval_ms, duration stays
                analysis_interval_ms). Mirrors backend-app HTTP
                /predict chunk_audio byte-for-byte. residual ≥
                min_analysis_duration_ms → same as drop's else branch.
    """
    bs = scenario.backend_simulation
    assert bs is not None
    duration_ms = scenario.stream.duration_ms
    interval = bs.analysis_interval_ms
    min_analysis = bs.min_analysis_duration_ms
    silent_set = set(bs.silent_windows)
    n_main = duration_ms // interval
    residual = duration_ms - n_main * interval
    can_absorb_tail = (
        residual > 0
        and residual < min_analysis
        and n_main > 0
        and bs.tail_strategy in ("extend", "recompute")
    )

    items: list[tuple[int, dict[str, Any]]] = []
    for i in range(1, n_main + 1):
        at_ms = i * interval
        window_dur = interval
        if i == n_main and can_absorb_tail:
            if bs.tail_strategy == "extend":
                # Fold residual into the last window: end-of-stream offset,
                # duration grows to cover both pieces.
                at_ms = duration_ms
                window_dur = interval + residual
            else:  # recompute — slide back so the window ends at EOS at
                   # exactly analysis_interval_ms long.
                at_ms = duration_ms
                window_dur = interval
                # at_ms here is the emission's wallclock fire time (== audio
                # offset under the existing simulator convention). For
                # recompute parity with dfs the audio_offset_ms should be
                # (total - interval) — encoded via a separate offset_ms key.
        items.append((at_ms, {
            "kind": "computed_emission",
            "at_ms": at_ms,
            "duration_ms": window_dur,
            "is_silent": i in silent_set,
            "silence_confidence": bs.silence_confidence,
            # recompute slides the offset forward by residual; for every
            # other case offset_ms == at_ms (preserves existing convention).
            "offset_ms": (
                duration_ms - interval
                if i == n_main and can_absorb_tail and bs.tail_strategy == "recompute"
                else at_ms
            ),
        }))

    # Standalone tail emission (only when not folded into the prior window
    # and large enough to clear the min_analysis floor).
    if residual > 0 and not can_absorb_tail and residual >= min_analysis:
        tail_idx = n_main + 1
        items.append((duration_ms, {
            "kind": "computed_emission",
            "at_ms": duration_ms,
            "duration_ms": residual,
            "is_silent": tail_idx in silent_set,
            "silence_confidence": bs.silence_confidence,
            "offset_ms": duration_ms,
        }))

    return items


def _materialise(
    item: dict[str, Any],
    scenario: Scenario,
    state: _SessionState,
    rng: random.Random,
    at_ms: int,
) -> pb.DetectDeepfakeResponse | None:
    # AnalysisResult.duration_ms resolution order, finest grained wins:
    #   per-event payload.duration_ms > curve.analysis_window_ms > stream.chunk_interval_ms
    # Lets one scenario emit windows of varying lengths (e.g. tail_extended_
    # full_coverage where the last window is longer than the rest).
    curve = scenario.confidence_curve or {}
    curve_window_ms = curve.get("analysis_window_ms", scenario.stream.chunk_interval_ms)

    if item["kind"] == "computed_emission":
        # backend_simulation-driven emission. Silent windows skip the curve
        # entirely and emit a sentinel; otherwise curve (if any) computes
        # the score the same way curve_sample does.
        #
        # offset_ms is the AnalysisResult.audio_offset_ms wire value. It
        # usually equals at_ms (fire-wallclock-time == audio-offset under
        # the existing simulator convention), but tail_strategy='recompute'
        # slides it back so the offset reports where the slid window starts
        # rather than where it ended.
        emit_offset = int(item.get("offset_ms", at_ms))
        if item["is_silent"]:
            return _make_analysis_result(
                state,
                t_ms=emit_offset,
                score=0.0,
                label="silence",
                confidence=float(item["silence_confidence"]),
                duration_ms=int(item["duration_ms"]),
            )
        if curve:
            score = curves.evaluate(curve, rng, at_ms)
            label = curves.label_for(curve, score)
        else:
            score = 0.0
            label = "bonafide"
        confidence = round(rng.uniform(0.85, 0.99), 3)
        return _make_analysis_result(
            state,
            t_ms=emit_offset,
            score=score,
            label=label,
            confidence=confidence,
            duration_ms=int(item["duration_ms"]),
        )

    if item["kind"] == "curve_sample":
        score = curves.evaluate(curve, rng, at_ms)
        label = curves.label_for(curve, score)
        confidence = round(rng.uniform(0.85, 0.99), 3)
        return _make_analysis_result(
            state,
            t_ms=at_ms,
            score=score,
            label=label,
            confidence=confidence,
            duration_ms=curve_window_ms,
        )

    ev = item["event"]
    if ev.type in ("STREAM_STARTED", "STREAM_ENDED"):
        # Lifecycle markers are implicit on the wire (session/final messages).
        return None
    if ev.type == "ERROR":
        # Event-level errors are surfaced as a sentinel AnalysisResult with
        # label='error' and score 0; clients should treat label='error' as
        # non-actionable. (Future: dedicated proto message.)
        return _make_analysis_result(
            state,
            t_ms=at_ms,
            score=0.0,
            label="error",
            confidence=0.0,
            duration_ms=ev.payload.get("duration_ms", curve_window_ms),
        )
    # CONFIDENCE_UPDATE or FAKE_DETECTED — both map to AnalysisResult.
    payload = ev.payload
    score = float(payload.get("fake_probability", state.last_score))
    label = payload.get("label", curves.label_for(curve, score))
    confidence = float(payload.get("confidence", round(rng.uniform(0.85, 0.99), 3)))
    return _make_analysis_result(
        state,
        t_ms=at_ms,
        score=score,
        label=label,
        confidence=confidence,
        duration_ms=int(payload.get("duration_ms", curve_window_ms)),
    )


# ─── audio-paced mode (backend_simulation.pacing: audio) ────────────────
#
# Mirrors aurigin-deepfake's servicer instead of replaying a timeline:
# results are produced as audio arrives (one per analysis interval of
# audio received), the tail at stream close follows tail_strategy, each
# window's silence is measured and gated like the real VAD, and the
# session's DetectionConfig overrides are honoured. Scenario curves are
# sampled at each window's *audio* offset, so existing curve shapes keep
# their meaning ("crosses the threshold 12 s into the audio").

_TAIL_BY_ENUM = {1: TailStrategy.DROP, 2: TailStrategy.EXTEND, 3: TailStrategy.RECOMPUTE}
_VAD_MODE_OFF = 2
# Legacy AudioBuffer.format strings → AudioCodec values (every short name
# aurigin-core's decoder accepts). Unknown / empty → UNSPECIFIED, rejected.
_CODEC_BY_FORMAT = {
    "S16LE": af_pb.AUDIO_CODEC_S16LE,
    "S16BE": af_pb.AUDIO_CODEC_S16BE,
    "S24LE": af_pb.AUDIO_CODEC_S24LE,
    "S32LE": af_pb.AUDIO_CODEC_S32LE,
    "F32LE": af_pb.AUDIO_CODEC_F32LE,
    "PCMU": af_pb.AUDIO_CODEC_PCMU,
    "PCMA": af_pb.AUDIO_CODEC_PCMA,
    "OPUS": af_pb.AUDIO_CODEC_OPUS,
}


@dataclass(frozen=True)
class _AudioPacing:
    """Effective audio-paced settings: scenario values, then session overrides."""

    interval_ms: int
    min_analysis_ms: int
    tail_strategy: TailStrategy
    silence_threshold_pct: float | None
    silence_floor_dbfs: float
    overrides: tuple[str, ...]  # DetectionConfig fields the client set


def _audio_pacing(scenario: Scenario, first_request) -> _AudioPacing:
    bs = scenario.backend_simulation
    interval_ms = bs.analysis_interval_ms
    min_ms = bs.min_analysis_duration_ms
    tail = TailStrategy.parse(bs.tail_strategy)
    threshold = bs.silence_threshold_pct
    overrides: list[str] = []
    req = first_request.create_session_request
    if req.HasField("config"):
        cfg = req.config
        fields = cfg.DESCRIPTOR.fields_by_name  # tolerate older aurigin-protos

        def _has(name: str) -> bool:
            return name in fields and cfg.HasField(name)

        if _has("analysis_interval_s") and cfg.analysis_interval_s > 0:
            interval_ms = int(round(cfg.analysis_interval_s * 1000))
            overrides.append("analysis_interval_s")
        if _has("min_analysis_duration_s") and cfg.min_analysis_duration_s > 0:
            min_ms = int(round(cfg.min_analysis_duration_s * 1000))
            overrides.append("min_analysis_duration_s")
        if _has("tail_strategy") and int(cfg.tail_strategy) in _TAIL_BY_ENUM:
            tail = _TAIL_BY_ENUM[int(cfg.tail_strategy)]
            overrides.append("tail_strategy")
        if _has("vad_mode") and int(cfg.vad_mode) == _VAD_MODE_OFF:
            threshold = None
            overrides.append("vad_mode")
        elif _has("vad_silence_threshold_pct"):
            threshold = float(cfg.vad_silence_threshold_pct)
            overrides.append("vad_silence_threshold_pct")
    return _AudioPacing(interval_ms, min_ms, tail, threshold, bs.silence_floor_dbfs, tuple(overrides))


def _frame_of(msg) -> tuple[bytes, int, int, int] | None:
    """(payload, codec, sample_rate_hz, channels) of one request, or None."""
    if msg.HasField("audio_frame"):
        f = msg.audio_frame
        return bytes(f.payload), f.codec, f.sample_rate_hz, f.channels
    if msg.HasField("audio"):  # legacy twilio AudioBuffer
        b = msg.audio
        codec = _CODEC_BY_FORMAT.get((b.format or "").strip().upper(), af_pb.AUDIO_CODEC_UNSPECIFIED)
        return bytes(b.buffer), codec, b.rate, b.channels
    return None


def _window_result(
    window: Window,
    index: int,
    fmt: tuple[int, int, int],
    scenario: Scenario,
    pacing: _AudioPacing,
    state: _SessionState,
    rng: random.Random,
) -> pb.DetectDeepfakeResponse:
    bs = scenario.backend_simulation
    codec, rate, channels = fmt
    measured = measure_silence_pct(
        window.data, codec=codec, sample_rate_hz=rate, channels=channels, floor_dbfs=pacing.silence_floor_dbfs
    )
    if index in bs.silent_windows:
        # Scripted silence wins over the measurement.
        pct = bs.silence_confidence * 100.0
        return _make_analysis_result(
            state,
            t_ms=window.offset_ms,
            score=0.0,
            label=_LABEL_SILENCE,
            confidence=bs.silence_confidence,
            duration_ms=window.duration_ms,
            silence_pct=pct,
        )
    if pacing.silence_threshold_pct is not None and measured is not None and measured > pacing.silence_threshold_pct:
        return _make_analysis_result(
            state,
            t_ms=window.offset_ms,
            score=0.0,
            label=_LABEL_SILENCE,
            confidence=measured / 100.0,
            duration_ms=window.duration_ms,
            silence_pct=measured,
        )
    curve = scenario.confidence_curve or {}
    if curve:
        score = curves.evaluate(curve, rng, window.offset_ms)
        label = curves.label_for(curve, score)
    else:
        score, label = 0.0, _LABEL_BONAFIDE
    return _make_analysis_result(
        state,
        t_ms=window.offset_ms,
        score=score,
        label=label,
        confidence=abs(score - 0.5) * 2.0,  # aurigin-deepfake's _confidence()
        duration_ms=window.duration_ms,
        # With the VAD gate off the real service doesn't measure silence: 0.
        silence_pct=measured if measured is not None and pacing.silence_threshold_pct is not None else 0.0,
    )


async def _run_audio_paced(
    scenario: Scenario,
    request_iterator,
    context,
    first_request,
    state: _SessionState,
    rng: random.Random,
    loop: asyncio.AbstractEventLoop,
    model_version: str,
):
    """Async generator for one audio-paced session (after CreateSessionResponse)."""
    pacing = _audio_pacing(scenario, first_request)
    # Every frame is decoded to 16 kHz mono first, like aurigin-deepfake, so
    # codec / rate changes mid-stream are accepted and keep one timeline.
    windower = AudioWindower(
        pacing.interval_ms,
        min_analysis_ms=pacing.min_analysis_ms,
        tail_strategy=pacing.tail_strategy,
        resample_to=_TARGET_SAMPLE_RATE,
    )
    events = sorted(
        (ev for ev in scenario.events if ev.type not in ("STREAM_STARTED", "STREAM_ENDED")),
        key=lambda ev: ev.at_ms,
    )
    window_index = 0
    gate = "off" if pacing.silence_threshold_pct is None else f">{pacing.silence_threshold_pct:g}%"
    _log(
        state.session_id,
        f"start | scenario={scenario.id} | pacing=audio | analysis_interval_s={pacing.interval_ms / 1000:g} "
        f"| min_analysis_duration_s={pacing.min_analysis_ms / 1000:g} | tail={pacing.tail_strategy.value} "
        f"| silence_gate={gate}"
        + (f" | overrides={','.join(pacing.overrides)}" if pacing.overrides else "")
        + (f" | seed={scenario.random_seed}" if scenario.random_seed is not None else ""),
    )

    async def _emit(response):
        await _apply_network(scenario.network, rng)
        if _LOG_ANALYSES and response.HasField("analysis_result"):
            r = response.analysis_result
            _log(
                state.session_id,
                f"analysis @ {r.audio_offset_ms / 1000:6.2f}s | dur={r.duration_ms}ms | score={r.score:.3f} "
                f"| label={r.label} | confidence={r.confidence:.2f} | silence={r.silence_pct:.0f}%",
            )
        return response

    def _windows_to_results(windows: list[Window]) -> list:
        nonlocal window_index
        out = []
        for w in windows:
            window_index += 1
            out.append(_window_result(w, window_index, windower.format, scenario, pacing, state, rng))
        return out

    fault_task: asyncio.Task | None = None
    if scenario.grpc.terminate_at_ms is not None:
        fault_task = asyncio.create_task(asyncio.sleep(scenario.grpc.terminate_at_ms / 1000))
    iterator = request_iterator.__aiter__()
    logged_format = False
    try:
        while True:
            next_msg = asyncio.ensure_future(iterator.__anext__())
            waiters = {next_msg, fault_task} if fault_task else {next_msg}
            done, _ = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            if fault_task is not None and fault_task in done:
                next_msg.cancel()
                code_name = scenario.grpc.status_code or "INTERNAL"
                code = _STATUS_CODE_BY_NAME.get(code_name, grpc.StatusCode.INTERNAL)
                message = scenario.grpc.status_message or "simulated fault"
                _log(
                    state.session_id,
                    f"fault | at={state.now_ms(loop)}ms | code={code_name} | message={message!r} "
                    f"| analyses_so_far={state.analysis_count}",
                )
                await context.abort(code, message)
                return
            try:
                msg = next_msg.result()
            except StopAsyncIteration:
                break
            frame = _frame_of(msg)
            if frame is None:
                continue
            payload, codec, rate, channels = frame
            if not logged_format:
                _log(
                    state.session_id,
                    f"audio | codec={af_pb.AudioCodec.Name(codec) if codec in af_pb.AudioCodec.values() else codec} "
                    f"| rate={rate} | channels={channels}",
                )
                logged_format = True
            try:
                windows = windower.feed(payload, codec=codec, sample_rate_hz=rate, channels=channels)
            except CodecUnimplementedError as exc:
                await context.abort(grpc.StatusCode.UNIMPLEMENTED, str(exc))
                return
            except ValueError as exc:
                await context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
                return
            for response in _windows_to_results(windows):
                yield await _emit(response)
            # Scripted events fire once that much audio has arrived.
            while events and events[0].at_ms <= windower.total_ms:
                ev = events.pop(0)
                item = _materialise({"kind": "event", "event": ev}, scenario, state, rng, ev.at_ms)
                if item is not None:
                    yield await _emit(item)

        # Client half-closed: tail handling, then the session aggregate.
        for response in _windows_to_results(windower.flush()):
            yield await _emit(response)
        if scenario.grpc.trailing_metadata:
            context.set_trailing_metadata(list(scenario.grpc.trailing_metadata.items()))
        overall_score, overall_label = _aggregate_final(
            state.actionable_scores, state.analysis_count, _label_threshold(scenario)
        )
        _log(
            state.session_id,
            f"end   | total_audio_ms={windower.total_ms} | results={state.analysis_count} "
            f"| tail_dropped_ms={windower.dropped_ms} | label={overall_label} | score={overall_score:.3f}",
        )
        yield pb.DetectDeepfakeResponse(final_result=_final_result(state, windower.total_ms, overall_score, overall_label, model_version))
    finally:
        if fault_task is not None and not fault_task.done():
            fault_task.cancel()


def _label_threshold(scenario: Scenario) -> float:
    curve = scenario.confidence_curve or {}
    return float(curve.get("label_threshold", _DECISION_THRESHOLD))


def _final_result(
    state: _SessionState, total_audio_ms: int, overall_score: float, overall_label: str, model_version: str
) -> pb.FinalResult:
    """FinalResult with aurigin-deepfake's perf fields (simulated model time)."""
    wall_ms = state.scored_windows * _SIM_INFERENCE_MS
    return pb.FinalResult(
        total_audio_ms=total_audio_ms,
        overall_score=overall_score,
        overall_label=overall_label,
        analysis_count=state.analysis_count,
        wall_ms=wall_ms,
        rtf=(wall_ms / total_audio_ms) if total_audio_ms > 0 else 0.0,
        model_version=model_version,
        silence_pct_mean=(state.silence_pct_total / state.analysis_count) if state.analysis_count else 0.0,
    )


async def run_session(
    scenario: Scenario,
    request_iterator,
    context,
    *,
    model_name: str = "",
    model_version: str = "",
):
    """Async generator yielding DetectDeepfakeResponse for one bidi RPC."""
    # Like aurigin-deepfake's MODEL_REVISION, but saying it's a simulator
    # and which scenario: "sim-audio_paced" unless MODEL_REVISION is set.
    model_version = model_revision(model_version, scenario.id)
    loop = asyncio.get_running_loop()
    rng = random.Random(scenario.random_seed) if scenario.random_seed is not None else random.Random()

    # Set initial metadata if configured.
    if scenario.grpc.initial_metadata:
        await context.send_initial_metadata(list(scenario.grpc.initial_metadata.items()))

    # 1. Wait for CreateSessionRequest, like aurigin-deepfake: audio before
    # it is FAILED_PRECONDITION, other messages are ignored, and a stream that
    # ends first gets a FinalResult `unknown` (no CreateSessionResponse).
    request_iterator = request_iterator.__aiter__()
    while True:
        try:
            first = await request_iterator.__anext__()
        except StopAsyncIteration:
            yield pb.DetectDeepfakeResponse(
                final_result=pb.FinalResult(overall_label=_LABEL_UNKNOWN, model_version=model_version)
            )
            return
        kind = first.WhichOneof("request")
        if kind == "create_session_request":
            break
        if kind in ("audio", "audio_frame"):
            await context.abort(grpc.StatusCode.FAILED_PRECONDITION, "audio received before CreateSessionRequest")
            return

    state = _SessionState(session_id=_make_session_id(), started_at=loop.time())
    yield pb.DetectDeepfakeResponse(
        create_session_response=pb.CreateSessionResponse(
            session_id=state.session_id,
            model_name=model_name,
            model_version=model_version,
        ),
    )

    if scenario.backend_simulation is not None and scenario.backend_simulation.pacing == "audio":
        async for response in _run_audio_paced(
            scenario, request_iterator, context, first, state, rng, loop, model_version
        ):
            yield response
        return

    _log(
        state.session_id,
        f"start | scenario={scenario.id} | pacing=scheduled | duration_target_ms={scenario.stream.duration_ms}"
        + (f" | seed={scenario.random_seed}" if scenario.random_seed is not None else ""),
    )  # verb width 5 chars — kept in sync with 'end  ' and 'fault' below

    # 2. Background tasks: drain audio, emit timeline, optional fault.
    out_queue: asyncio.Queue = asyncio.Queue()
    audio_task = asyncio.create_task(_drain_audio(request_iterator, state))
    emit_task = asyncio.create_task(_emit_timeline(scenario, state, rng, loop, out_queue))

    fault_task: asyncio.Task | None = None
    if scenario.grpc.terminate_at_ms is not None:
        fault_task = asyncio.create_task(asyncio.sleep(scenario.grpc.terminate_at_ms / 1000))

    try:
        # 3. Pump queue → wire until the timeline ends, the client closes
        #    its write side, or a fault fires.
        timeline_finished = False
        client_finished = False
        while not (timeline_finished and client_finished):
            queue_get = asyncio.create_task(out_queue.get())
            waiters = [queue_get]
            if not client_finished:
                waiters.append(audio_task)
            if fault_task:
                waiters.append(fault_task)

            done, _pending = await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)

            if fault_task and fault_task in done:
                queue_get.cancel()
                code_name = scenario.grpc.status_code or "INTERNAL"
                code = _STATUS_CODE_BY_NAME.get(code_name, grpc.StatusCode.INTERNAL)
                message = scenario.grpc.status_message or "simulated fault"
                _log(
                    state.session_id,
                    f"fault | at={state.now_ms(loop)}ms | code={code_name} | message={message!r} "
                    f"| analyses_so_far={state.analysis_count}",
                )  # verb width 5 chars — kept in sync with 'start' and 'end  '
                await context.abort(code, message)
                return

            if audio_task in done and not client_finished:
                # Client closed the write side. Stop emitting and finalise.
                client_finished = True
                queue_get.cancel()
                emit_task.cancel()
                break

            item = await queue_get
            if item is _TIMELINE_DONE:
                timeline_finished = True
                continue
            if _LOG_ANALYSES and item.HasField("analysis_result"):
                r = item.analysis_result
                _log(
                    state.session_id,
                    f"analysis @ {r.audio_offset_ms / 1000:6.2f}s | score={r.score:.3f} "
                    f"| label={r.label} | confidence={r.confidence:.2f}",
                )
            yield item

        # 4. If the timeline finished first, still wait for the client to close.
        if not client_finished:
            await audio_task

        if scenario.grpc.trailing_metadata:
            context.set_trailing_metadata(list(scenario.grpc.trailing_metadata.items()))

        total_audio_ms = max(state.accumulated_audio_ms, scenario.stream.duration_ms)
        # A1: aggregate over actionable windows only, matching deepfake-service.
        overall_score, overall_label = _aggregate_final(
            state.actionable_scores, state.analysis_count,
        )
        _log(
            state.session_id,
            f"end   | total_audio_ms={total_audio_ms} | results={state.analysis_count} "
            f"| label={overall_label} | score={overall_score:.3f}",
        )  # 'end  ' padded to verb width 5 — matches 'start' and 'fault'
        yield pb.DetectDeepfakeResponse(
            final_result=pb.FinalResult(
                total_audio_ms=total_audio_ms,
                overall_score=overall_score,
                overall_label=overall_label,
                analysis_count=state.analysis_count,
                model_version=model_version,
            ),
        )
    finally:
        for t in (audio_task, emit_task, fault_task):
            if t is not None and not t.done():
                t.cancel()
