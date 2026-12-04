"""Score-pattern gRPC simulator for ReplayDetection.DetectReplay.

Buffers the client's AudioFrame stream into `ANALYSIS_INTERVAL_S`-long windows
(default 3000 ms — matches the halo-3 replay-detector training config
in aurigin-replay) and emits one `AnalysisResult` per completed window
plus a terminal `FinalResult` at end-of-stream.

By default each window's `score` is a uniform draw from `[0, 1)` — no
correlation to the audio payload. Purpose is to exercise the wire shape +
client-side handling paths (verdict routing, label mapping, threshold
logic) with realistic variance. SIM_SCORE_PATTERN makes the scores
deterministic instead: a preset (genuine, replay, partial, borderline,
flapping — the replay twins of the deepfake simulator's audio_paced_*
scenarios) or a comma-separated list of scores, cycled per window.

No YAML scenarios and no fault injection — deliberately minimal.

Windows are paced by the audio received and the end-of-stream tail is
handled like the real aurigin-replay (shared AudioWindower from
examples/simulator/_shared): a tail of at least MIN_ANALYSIS_DURATION_S
becomes one last, shorter window; a shorter one is dropped / extended /
recomputed per TAIL_STRATEGY. Every frame is decoded to 16 kHz mono first,
so codec / rate changes mid-stream are accepted. The VAD silence gate is
on at 80 % by default, like the real service (VAD_ENABLED=true): windows
over the threshold come back as label_raw="silence" and are left out of
the aggregate. ReplayConfig overrides (analysis_interval_s,
min_analysis_duration_s, tail_strategy, vad_mode, vad_silence_threshold_pct,
decision_threshold) are honoured per session, as the proto documents.

Env vars — names of the real aurigin-replay where it has the setting,
`SIM_` for simulator-only ones:
    GRPC_PORT               gRPC listen port                           (default 50051)
    TLS_MODE                none | tls | mtls; unset = TLS if the example certs exist
    TLS_CERT / TLS_KEY / TLS_CLIENT_CA   PEM paths (default examples/certs/)
    ANALYSIS_INTERVAL_S     window length in seconds                   (default 3.0)
    MIN_ANALYSIS_DURATION_S shortest tail analysed on its own, seconds (default 3.0, as deployed)
    TAIL_STRATEGY           drop | extend | recompute                  (default drop)
    VAD_ENABLED             silence gate on / off                      (default true)
    SILENCE_THRESHOLD_PCT   silence gate threshold, 0-100              (default 80)
    DECISION_THRESHOLD      score >= this → REPLAY, else GENUINE       (default 0.5)
    MODEL_NAME              echoed on CreateSessionResponse            (default "aurigin/replay_detector")
    MODEL_REVISION          echoed as model_version                    (default "sim-<score pattern>")
    SIM_SCORE_PATTERN       random | preset | comma-separated scores, cycled (default random)
    SIM_SILENCE_FLOOR_DBFS  RMS level below which a 20 ms frame is silent (default -50)
"""

from __future__ import annotations

import asyncio
import random
import signal
import sys
import uuid
from pathlib import Path

import grpc
from aurigin.media.v1 import audio_frame_pb2 as af_pb
from aurigin.replay_detection.v1 import replay_detection_pb2 as pb
from aurigin.replay_detection.v1 import replay_detection_pb2_grpc as pb_grpc
from aurigin_simulator_common import (
    AudioWindower,
    CodecUnimplementedError,
    TailStrategy,
    env_bool,
    env_float,
    env_str,
    grpc_port,
    grpc_server_credentials,
    log_incoming,
    log_session,
    log_startup,
    model_revision,
    server_tls,
)
from aurigin_simulator_common import silence_pct as measure_silence_pct

# Default paths resolve to the shared examples/ tree so the same certs
# used by the deepfake + fingerprint simulators are reused here without
# duplication. Walk from the package file:
#   replay_simulator_service/server.py
#     → parents[0] = replay_simulator_service/
#     → parents[1] = src/
#     → parents[2] = replay/
#     → parents[3] = simulator/
#     → parents[4] = examples/
_EXAMPLES_DIR = Path(__file__).resolve().parents[4]
DEFAULT_TLS_DIR = _EXAMPLES_DIR / "certs"


# Score per window, cycled (window 1 → first value, …). Replay twins of the
# deepfake simulator's audio_paced_* scenarios; windows are 3 s here, so
# `flapping` uses 2-window blocks (6 s) where deepfake uses 10 s.
SCORE_PRESETS: dict[str, tuple[float, ...] | None] = {
    "random": None,                         # uniform [0, 1) per window (default)
    "genuine": (0.10,),                     # every window genuine
    "replay": (0.92,),                      # replay from the first window
    "partial": (0.10, 0.92),                # alternating genuine / replay
    "borderline": (0.55, 0.45, 0.52, 0.48), # around 0.5, confidence <= 0.10
    "flapping": (0.92, 0.92, 0.10, 0.10),   # replay / genuine in 2-window blocks
}


def parse_score_pattern(raw: str | None) -> tuple[float, ...] | None:
    """SIM_SCORE_PATTERN → scores to cycle per window, or None for random.

    Accepts a preset name or a comma-separated list of scores in [0, 1]."""
    raw = (raw or "").strip().lower()
    if not raw:
        return None
    if raw in SCORE_PRESETS:
        return SCORE_PRESETS[raw]
    try:
        scores = tuple(float(part) for part in raw.split(",") if part.strip())
    except ValueError:
        raise SystemExit(
            f"SIM_SCORE_PATTERN={raw!r}: use one of {sorted(SCORE_PRESETS)} or comma-separated scores in [0, 1]"
        ) from None
    if not scores or any(not 0.0 <= v <= 1.0 for v in scores):
        raise SystemExit(f"SIM_SCORE_PATTERN={raw!r}: scores must be in [0, 1]")
    return scores


def _synthetic_score(window_index: int, pattern: tuple[float, ...] | None) -> float:
    """Score for the window at `window_index` (0-based, in stream order).

    No dependency on the audio payload. With no pattern the simulator emits
    uniform random values so clients see realistic per-window variance;
    with SIM_SCORE_PATTERN it cycles through the pattern."""
    if pattern is None:
        return random.random()
    return pattern[window_index % len(pattern)]


def _label_for(score: float, threshold: float) -> tuple[int, str]:
    """Map (score, threshold) → (ReplayLabel enum, raw string).

    Matches the halo-3 model output convention: below threshold =
    genuine, at-or-above = replay. Mirrors the proto's `label` +
    `label_raw` fields — clients that consume label_raw stay
    forward-compatible with future model revisions emitting new
    string labels ("silence" / "error") we don't produce here.
    """
    if score >= threshold:
        return pb.REPLAY_LABEL_REPLAY, "replay"
    return pb.REPLAY_LABEL_GENUINE, "genuine"


# Simulated model time per scored window, for FinalResult.wall_ms / rtf.
_SIM_INFERENCE_MS = 25
_TAIL_BY_ENUM = {1: TailStrategy.DROP, 2: TailStrategy.EXTEND, 3: TailStrategy.RECOMPUTE}
_VAD_MODE_ON, _VAD_MODE_OFF = 1, 2


class ReplayDetectionImpl(pb_grpc.ReplayDetectionServicer):
    def __init__(
        self,
        window_ms: int,
        decision_threshold: float,
        model_name: str,
        model_version: str,
        *,
        min_analysis_ms: int = 3000,
        tail_strategy: TailStrategy = TailStrategy.DROP,
        silence_threshold_pct: float | None = 80.0,
        silence_floor_dbfs: float = -50.0,
        score_pattern: tuple[float, ...] | None = None,
    ) -> None:
        """`silence_threshold_pct` None = VAD_ENABLED=false (no gate)."""
        self._score_pattern = score_pattern
        self._window_ms = window_ms
        self._decision_threshold = decision_threshold
        self._model_name = model_name
        self._model_version = model_version
        self._min_analysis_ms = min_analysis_ms
        self._tail_strategy = tail_strategy
        self._silence_threshold_pct = silence_threshold_pct
        self._silence_floor_dbfs = silence_floor_dbfs

    def _session_settings(self, req) -> tuple[int, int, TailStrategy, float | None, float, list[str]]:
        """(window_ms, min_analysis_ms, tail, silence_threshold_pct,
        decision_threshold, overrides) — server defaults, then ReplayConfig."""
        window_ms, min_ms, tail = self._window_ms, self._min_analysis_ms, self._tail_strategy
        threshold, decision = self._silence_threshold_pct, self._decision_threshold
        overrides: list[str] = []
        if req.HasField("config"):
            cfg = req.config
            fields = cfg.DESCRIPTOR.fields_by_name

            def _has(name: str) -> bool:
                return name in fields and cfg.HasField(name)

            if _has("analysis_interval_s") and cfg.analysis_interval_s > 0:
                window_ms = int(round(cfg.analysis_interval_s * 1000))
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
            elif threshold is not None:
                # Like aurigin-replay: VAD_MODE_ON / a threshold only matter
                # when the server's VAD is enabled.
                if _has("vad_mode") and int(cfg.vad_mode) == _VAD_MODE_ON:
                    overrides.append("vad_mode")
                if _has("vad_silence_threshold_pct"):
                    threshold = float(cfg.vad_silence_threshold_pct)
                    overrides.append("vad_silence_threshold_pct")
            if _has("decision_threshold"):
                decision = float(cfg.decision_threshold)
                overrides.append("decision_threshold")
        return window_ms, min_ms, tail, threshold, decision, overrides

    async def DetectReplay(self, request_iterator, context):  # noqa: N802 - gRPC RPC name
        peer = context.peer() if context else "?"
        session_id: str = ""
        analysis_count: int = 0
        actionable_count: int = 0
        score_sum: float = 0.0
        silence_pct_total: float = 0.0
        # Worst-case aggregate — any REPLAY window wins over GENUINE.
        aggregate_label: int = pb.REPLAY_LABEL_UNSPECIFIED
        aggregate_label_raw: str = ""
        window_ms, min_ms, tail, silence_gate, decision = (
            self._window_ms,
            self._min_analysis_ms,
            self._tail_strategy,
            self._silence_threshold_pct,
            self._decision_threshold,
        )
        windower: AudioWindower | None = None

        def _result(window) -> pb.DetectReplayResponse:
            nonlocal analysis_count, actionable_count, score_sum, aggregate_label, aggregate_label_raw
            nonlocal silence_pct_total
            codec, rate, channels = windower.format
            # With the VAD gate off the real service doesn't measure silence: 0.
            measured = (
                measure_silence_pct(
                    window.data, codec=codec, sample_rate_hz=rate, channels=channels,
                    floor_dbfs=self._silence_floor_dbfs,
                )
                if silence_gate is not None
                else None
            )
            analysis_count += 1
            silence_pct_total += measured or 0.0
            if silence_gate is not None and measured is not None and measured > silence_gate:
                # No SILENCE value in ReplayLabel: forward-compatible label_raw,
                # excluded from the aggregate (like aurigin-deepfake's sentinel).
                return pb.DetectReplayResponse(
                    analysis_result=pb.AnalysisResult(
                        audio_offset_ms=window.offset_ms,
                        duration_ms=window.duration_ms,
                        score=0.0,
                        label=pb.REPLAY_LABEL_UNSPECIFIED,
                        label_raw="silence",
                        confidence=measured / 100.0,
                        silence_pct=measured,
                    ),
                )
            # Index counts every window, silence ones included, so the
            # pattern stays aligned with audio time like the deepfake curves.
            score = _synthetic_score(analysis_count - 1, self._score_pattern)
            label_enum, label_raw = _label_for(score, decision)
            actionable_count += 1
            score_sum += score
            if label_enum == pb.REPLAY_LABEL_REPLAY:
                aggregate_label, aggregate_label_raw = pb.REPLAY_LABEL_REPLAY, "replay"
            elif aggregate_label != pb.REPLAY_LABEL_REPLAY:
                aggregate_label, aggregate_label_raw = pb.REPLAY_LABEL_GENUINE, "genuine"
            return pb.DetectReplayResponse(
                analysis_result=pb.AnalysisResult(
                    audio_offset_ms=window.offset_ms,
                    duration_ms=window.duration_ms,
                    score=score,
                    label=label_enum,
                    label_raw=label_raw,
                    # aurigin-replay: |score − 0.5| × 2, whatever the threshold.
                    confidence=abs(score - 0.5) * 2.0,
                    silence_pct=measured if measured is not None else 0.0,
                ),
            )

        async for req in request_iterator:
            kind = req.WhichOneof("request")

            if kind == "create_session_request":
                # Same shape as aurigin-replay: "rep-" + full UUID hex.
                session_id = f"rep-{uuid.uuid4().hex}"
                window_ms, min_ms, tail, silence_gate, decision, overrides = self._session_settings(
                    req.create_session_request
                )
                log_incoming(peer, sim_score_pattern=self._model_version.removeprefix("sim-"))
                log_session(
                    session_id,
                    "start",
                    analysis_interval_s=window_ms / 1000,
                    min_analysis_duration_s=min_ms / 1000,
                    tail=tail.value,
                    silence_gate="off" if silence_gate is None else f">{silence_gate:g}%",
                    decision_threshold=decision,
                    overrides=",".join(overrides),
                )
                yield pb.DetectReplayResponse(
                    create_session_response=pb.CreateSessionResponse(
                        session_id=session_id,
                        model_name=self._model_name,
                        model_version=self._model_version,
                    ),
                )
                continue

            if kind != "audio_frame":
                # Ignore unknown oneof branches — forward-compat with future
                # request shapes without failing the stream.
                continue

            if not session_id:
                await context.abort(
                    grpc.StatusCode.FAILED_PRECONDITION, "audio received before CreateSessionRequest"
                )
                return
            af = req.audio_frame
            if windower is None:
                log_session(
                    session_id,
                    "audio",
                    codec=af_pb.AudioCodec.Name(af.codec) if af.codec in af_pb.AudioCodec.values() else af.codec,
                    rate=af.sample_rate_hz,
                    channels=af.channels,
                )
                windower = AudioWindower(window_ms, min_analysis_ms=min_ms, tail_strategy=tail, resample_to=16000)
            try:
                # Every full window of audio received → one AnalysisResult. A
                # single frame carrying several windows (offline scan) emits
                # several results at once.
                windows = windower.feed(
                    af.payload, codec=af.codec, sample_rate_hz=af.sample_rate_hz, channels=af.channels
                )
            except CodecUnimplementedError as exc:  # OPUS, like the real service
                await context.abort(grpc.StatusCode.UNIMPLEMENTED, str(exc))
                return
            except ValueError as exc:  # UNSPECIFIED codec, rate / channels <= 0
                await context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
                return
            for window in windows:
                yield _result(window)

        # Stream closed: tail per TAIL_STRATEGY, then the FinalResult.
        tail_windows = windower.flush() if windower is not None else []
        for window in tail_windows:
            yield _result(window)
        total_audio_ms = windower.total_ms if windower is not None else 0
        dropped_ms = windower.dropped_ms if windower is not None else 0
        overall_score = (score_sum / actionable_count) if actionable_count else 0.0
        if not actionable_count:
            # aurigin-replay: nothing analysed → "unknown"; only silence → "silence".
            aggregate_label_raw = "silence" if analysis_count else "unknown"
        wall_ms = actionable_count * _SIM_INFERENCE_MS
        yield pb.DetectReplayResponse(
            final_result=pb.FinalResult(
                total_audio_ms=total_audio_ms,
                overall_score=overall_score,
                overall_label=aggregate_label,
                overall_label_raw=aggregate_label_raw,
                analysis_count=analysis_count,
                wall_ms=wall_ms,
                rtf=(wall_ms / total_audio_ms) if total_audio_ms else 0.0,
                silence_pct_mean=(silence_pct_total / analysis_count) if analysis_count else 0.0,
                model_version=self._model_version,
            ),
        )
        log_session(
            session_id or "rep-anon",
            "end",
            total_audio_ms=total_audio_ms,
            results=analysis_count,
            tail_dropped_ms=dropped_ms,
            label=aggregate_label_raw or "unspecified",
            score=f"{overall_score:.3f}",
        )


async def _serve_async(
    port: int,
    window_ms: int,
    decision_threshold: float,
    model_name: str,
    model_version: str,
    *,
    min_analysis_ms: int = 3000,
    tail_strategy: TailStrategy = TailStrategy.DROP,
    silence_threshold_pct: float | None = None,
    silence_floor_dbfs: float = -50.0,
    score_pattern: tuple[float, ...] | None = None,
    score_pattern_label: str = "random",
) -> None:
    server = grpc.aio.server()
    pb_grpc.add_ReplayDetectionServicer_to_server(
        ReplayDetectionImpl(
            window_ms=window_ms,
            decision_threshold=decision_threshold,
            model_name=model_name,
            model_version=model_version,
            min_analysis_ms=min_analysis_ms,
            tail_strategy=tail_strategy,
            silence_threshold_pct=silence_threshold_pct,
            silence_floor_dbfs=silence_floor_dbfs,
            score_pattern=score_pattern,
        ),
        server,
    )

    tls = server_tls(DEFAULT_TLS_DIR)
    creds = grpc_server_credentials(tls)
    if creds is not None:
        server.add_secure_port(f"[::]:{port}", creds)
    else:
        server.add_insecure_port(f"[::]:{port}")
    await server.start()
    log_startup(
        "Replay",
        port,
        tls=f"{tls.mode} ({tls.label})",
        model=f"{model_name}@{model_version}",
        analysis_interval_s=window_ms / 1000,
        min_analysis_duration_s=min_analysis_ms / 1000,
        tail=tail_strategy.value,
        silence_gate="off" if silence_threshold_pct is None else f">{silence_threshold_pct:g}%",
        decision_threshold=decision_threshold,
        sim_score_pattern=score_pattern_label,
    )

    loop = asyncio.get_running_loop()
    shutdown_event = asyncio.Event()

    def _request_shutdown(signame: str) -> None:
        if not shutdown_event.is_set():
            print(f"\nReceived {signame}, shutting down...", file=sys.stderr, flush=True)
            shutdown_event.set()

    for sig, name in ((signal.SIGINT, "SIGINT"), (signal.SIGTERM, "SIGTERM")):
        loop.add_signal_handler(sig, _request_shutdown, name)

    await shutdown_event.wait()
    await server.stop(grace=2.0)
    print("Replay simulator stopped.", file=sys.stderr, flush=True)


def serve(port: int | None = None) -> None:
    port = grpc_port(50051) if port is None else port
    # Real aurigin-replay names and defaults; MIN_ANALYSIS_DURATION_S follows
    # the deployed dev / test / staging value (3.0; the code default is 1.0).
    window_ms = int(round(env_float("ANALYSIS_INTERVAL_S", 3.0) * 1000))
    min_analysis_ms = int(round(env_float("MIN_ANALYSIS_DURATION_S", 3.0) * 1000))
    tail_strategy = TailStrategy.parse(env_str("TAIL_STRATEGY", "drop"))
    vad_enabled = env_bool("VAD_ENABLED", True)
    silence_threshold_pct = env_float("SILENCE_THRESHOLD_PCT", 80.0) if vad_enabled else None
    decision_threshold = env_float("DECISION_THRESHOLD", 0.5)
    model_name = env_str("MODEL_NAME", "aurigin/replay_detector")
    silence_floor_dbfs = env_float("SIM_SILENCE_FLOOR_DBFS", -50.0)
    raw_pattern = env_str("SIM_SCORE_PATTERN")
    score_pattern = parse_score_pattern(raw_pattern)
    values = ",".join(f"{v:g}" for v in score_pattern or ())
    preset = raw_pattern.strip().lower()
    score_pattern_label = (
        "random" if score_pattern is None else f"{preset} ({values})" if preset in SCORE_PRESETS else values
    )
    # MODEL_REVISION, else sim-<pattern>: sim-random, sim-partial, sim-custom.
    mode = "random" if score_pattern is None else preset if preset in SCORE_PRESETS else "custom"
    model_version = model_revision(env_str("MODEL_REVISION"), mode)
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(
            _serve_async(
                port,
                window_ms,
                decision_threshold,
                model_name,
                model_version,
                min_analysis_ms=min_analysis_ms,
                tail_strategy=tail_strategy,
                silence_threshold_pct=silence_threshold_pct,
                silence_floor_dbfs=silence_floor_dbfs,
                score_pattern=score_pattern,
                score_pattern_label=score_pattern_label,
            )
        )
    finally:
        loop.close()


if __name__ == "__main__":
    serve()
