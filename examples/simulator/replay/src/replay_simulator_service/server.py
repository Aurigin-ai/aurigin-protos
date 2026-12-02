"""Random-score gRPC simulator for ReplayDetection.DetectReplay.

Buffers the client's AudioFrame stream into `WINDOW_MS`-long windows
(default 3000 ms — matches the halo-3 replay-detector training config
in aurigin-replay) and emits one `AnalysisResult` per completed window
plus a terminal `FinalResult` at end-of-stream.

Each window's `score` is a uniform draw from `[0, 1)` — no correlation
to the audio payload. Purpose is to exercise the wire shape + client-
side handling paths (verdict routing, label mapping, threshold logic)
with realistic variance, not to reproduce fixture-level goldens. Point
the deterministic-fingerprint simulator at a golden diff test instead
if repeatability matters.

Zero scenarios, zero YAML, zero fault injection — deliberately minimal.
Add a scenario system if / when score-behaviour tests need it.

Windows are paced by the audio received and the end-of-stream tail is
handled like the real aurigin-replay (shared AudioWindower from
examples/simulator/_shared): a tail of at least MIN_ANALYSIS_MS becomes
one last, shorter window; a shorter one is dropped / extended /
recomputed per TAIL_STRATEGY. The VAD silence gate is off by default, as
in the real service (replay cues live in the silence around speech);
set SILENCE_THRESHOLD_PCT, or send ReplayConfig.vad_mode=ON, to report
mostly-silent windows as label_raw="silence". ReplayConfig overrides
(analysis_interval_s, min_analysis_duration_s, tail_strategy, vad_mode,
vad_silence_threshold_pct, decision_threshold) are honoured per session.

Env vars:
    PORT                  gRPC listen port                                  (default 50051)
    WINDOW_MS             window length in ms (matches replay-service)      (default 3000)
    MIN_ANALYSIS_MS       shortest tail analysed on its own, in ms          (default 3000, = dev MIN_ANALYSIS_DURATION_S)
    TAIL_STRATEGY         drop | extend | recompute                          (default drop)
    SILENCE_THRESHOLD_PCT silence gate threshold, 0-100; unset = gate off   (default unset)
    SILENCE_FLOOR_DBFS    RMS level below which a 20 ms frame is silent     (default -50)
    DECISION_THRESHOLD    score >= this → REPLAY, else GENUINE              (default 0.5)
    MODEL_NAME            value echoed on CreateSessionResponse             (default "halo3-sim")
    MODEL_VERSION         value echoed on CreateSessionResponse + FinalResult (default "0.0.0-sim")
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import random
import signal
import sys
from pathlib import Path

import grpc
from aurigin.replay_detection.v1 import replay_detection_pb2 as pb
from aurigin.replay_detection.v1 import replay_detection_pb2_grpc as pb_grpc
from aurigin_simulator_common import AudioWindower, TailStrategy, bytes_per_sample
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


def _synthetic_score(_payload: bytes) -> float:
    """Return a random score in [0.0, 1.0).

    No dependency on the audio payload — the simulator emits uniform
    random values so clients see realistic per-window variance. Use the
    fingerprint simulator's deterministic-embedding pattern instead when
    repeatability is what you need (e.g. golden-fixture diffs)."""
    return random.random()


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


def _load_tls() -> tuple[bytes, bytes] | None:
    """Return (key_bytes, cert_bytes) if a usable keypair is present, else None.

    Auto-detect: defaults to examples/certs/server.{crt,key} (committed
    to the repo so the example is TLS-by-default). Override via
    TLS_CERT / TLS_KEY env vars; point them at non-existent paths to
    force insecure mode.
    """
    cert_path = Path(os.environ.get("TLS_CERT", DEFAULT_TLS_DIR / "server.crt"))
    key_path = Path(os.environ.get("TLS_KEY", DEFAULT_TLS_DIR / "server.key"))
    if cert_path.is_file() and key_path.is_file():
        return key_path.read_bytes(), cert_path.read_bytes()
    return None


def _mtls_client_ca() -> bytes | None:
    """Return the PEM bytes to verify client certs against when MTLS=1.

    Defaults to examples/certs/client.crt — the committed self-signed
    client cert acts as its own CA, matching the fingerprint + deepfake
    simulators so all three sims share the same `examples/certs/` tree.
    """
    if os.environ.get("MTLS", "").lower() not in ("1", "true", "yes"):
        return None
    ca_path = Path(os.environ.get("TLS_CLIENT_CA", DEFAULT_TLS_DIR / "client.crt"))
    if ca_path.is_file():
        return ca_path.read_bytes()
    return None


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
        silence_threshold_pct: float | None = None,
        silence_floor_dbfs: float = -50.0,
    ) -> None:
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
            else:
                if _has("vad_mode") and int(cfg.vad_mode) == _VAD_MODE_ON:
                    threshold = 80.0 if threshold is None else threshold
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
            codec, rate, channels = windower.format
            measured = measure_silence_pct(
                window.data, codec=codec, sample_rate_hz=rate, channels=channels, floor_dbfs=self._silence_floor_dbfs
            )
            analysis_count += 1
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
            score = _synthetic_score(window.data)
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
                    # Confidence: distance from threshold, mapped to [0, 1].
                    # Purely synthetic — real backend derives this from
                    # softmax margins.
                    confidence=min(1.0, abs(score - decision) * 2.0),
                    silence_pct=measured if measured is not None else 0.0,
                ),
            )

        async for req in request_iterator:
            kind = req.WhichOneof("request")

            if kind == "create_session_request":
                session_id = "sim-" + hashlib.sha256(peer.encode("utf-8", errors="replace")).hexdigest()[:8]
                window_ms, min_ms, tail, silence_gate, decision, overrides = self._session_settings(
                    req.create_session_request
                )
                print(f"[incoming] peer={peer} | replay sim", file=sys.stderr, flush=True)
                gate = "off" if silence_gate is None else f">{silence_gate:g}%"
                print(
                    f"[{session_id}] start | window={window_ms}ms | min_tail={min_ms}ms | tail={tail.value} "
                    f"| silence_gate={gate} | decision_threshold={decision:g}"
                    + (f" | overrides={','.join(overrides)}" if overrides else ""),
                    file=sys.stderr, flush=True,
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

            af = req.audio_frame
            if bytes_per_sample(af.codec) is None:
                await context.abort(
                    grpc.StatusCode.UNIMPLEMENTED,
                    f"codec {af.codec} not supported by replay simulator",
                )
                return
            if af.sample_rate_hz == 0 or af.channels == 0:
                await context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    "audio_frame.sample_rate_hz and channels are required",
                )
                return
            if windower is None:
                windower = AudioWindower(window_ms, min_analysis_ms=min_ms, tail_strategy=tail)
            try:
                # Every full window of audio received → one AnalysisResult. A
                # single frame carrying several windows (offline scan) emits
                # several results at once.
                windows = windower.feed(
                    af.payload, codec=af.codec, sample_rate_hz=af.sample_rate_hz, channels=af.channels
                )
            except ValueError as exc:  # audio format changed mid-stream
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
        yield pb.DetectReplayResponse(
            final_result=pb.FinalResult(
                total_audio_ms=total_audio_ms,
                overall_score=overall_score,
                overall_label=aggregate_label,
                overall_label_raw=aggregate_label_raw,
                analysis_count=analysis_count,
                model_version=self._model_version,
            ),
        )
        print(
            f"[{session_id or 'sim-anon'}] end | total={total_audio_ms}ms | "
            f"analyses={analysis_count} | tail_dropped={dropped_ms}ms | overall_score={overall_score:.3f} | "
            f"label={aggregate_label_raw or 'unspecified'}",
            file=sys.stderr, flush=True,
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
        ),
        server,
    )

    tls = _load_tls()
    if tls is not None:
        key_bytes, cert_bytes = tls
        client_ca = _mtls_client_ca()
        if client_ca is not None:
            creds = grpc.ssl_server_credentials(
                [(key_bytes, cert_bytes)],
                root_certificates=client_ca,
                require_client_auth=True,
            )
            tls_status = "mTLS (self-signed, examples/certs/)"
        else:
            creds = grpc.ssl_server_credentials([(key_bytes, cert_bytes)])
            tls_status = "TLS (self-signed, examples/certs/)"
            if os.environ.get("MTLS", "").lower() in ("1", "true", "yes"):
                tls_status += " — MTLS=1 but examples/certs/client.crt missing, falling back to plain TLS"
        server.add_secure_port(f"[::]:{port}", creds)
    else:
        server.add_insecure_port(f"[::]:{port}")
        tls_status = "insecure (no examples/certs/server.crt found)"
    await server.start()
    print(
        f"Replay simulator listening on :{port} | "
        f"window_ms={window_ms} | min_analysis_ms={min_analysis_ms} | tail={tail_strategy.value} | "
        f"silence_gate={'off' if silence_threshold_pct is None else f'>{silence_threshold_pct:g}%'} | "
        f"decision_threshold={decision_threshold} | "
        f"model={model_name}@{model_version} | transport={tls_status}",
        file=sys.stderr, flush=True,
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


def serve(port: int = 50051) -> None:
    window_ms = int(os.environ.get("WINDOW_MS", "3000"))
    decision_threshold = float(os.environ.get("DECISION_THRESHOLD", "0.5"))
    model_name = os.environ.get("MODEL_NAME", "halo3-sim")
    model_version = os.environ.get("MODEL_VERSION", "0.0.0-sim")
    # Real aurigin-replay dev config: MIN_ANALYSIS_DURATION_S=3.0, TAIL_STRATEGY=drop,
    # VAD off by default.
    min_analysis_ms = int(os.environ.get("MIN_ANALYSIS_MS", "3000"))
    tail_strategy = TailStrategy.parse(os.environ.get("TAIL_STRATEGY", "drop"))
    raw_gate = os.environ.get("SILENCE_THRESHOLD_PCT", "").strip()
    silence_threshold_pct = float(raw_gate) if raw_gate else None
    silence_floor_dbfs = float(os.environ.get("SILENCE_FLOOR_DBFS", "-50"))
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
            )
        )
    finally:
        loop.close()


if __name__ == "__main__":
    serve(int(os.environ.get("PORT", "50051")))
