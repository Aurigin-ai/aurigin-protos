"""Deterministic gRPC simulator for Transcription.Transcribe.

Two ways to cut the audio into TranscriptTurns, chosen by SIM_TURN_MODE:

- `fixed` (default): one turn every `SIM_TURN_MS` of audio received (2000 ms),
  regardless of content. Simple and predictable for wire-shape tests.
- `vad`: cut turns like the real aurigin-asr — on pauses in speech, with
  aurigin-core TurnCutter's rules and aurigin-asr's defaults (pause 800 ms,
  max turn 10 s cut at the quietest frame, min speech 300 ms, pre-roll
  200 ms), using an energy-based speech probability instead of Silero
  (shared TurnSegmenter from examples/simulator/_shared). Silence gives
  no turns; the open turn is flushed at stream end. TranscriptionConfig
  overrides (pause_ms, max_turn_ms, min_speech_ms, pre_roll_ms,
  vad_threshold, cut_search_ms) apply per session, like the real service.
  confidence = 1.0 and silence_pct = 0.0, as the real service reports.

Each turn's `text` is drawn deterministically from a fixed vocabulary
by turn number, so repeated runs over the same audio produce identical
transcripts. Purpose is to exercise the wire shape + client-side
handling paths (turn routing, text extraction, FinalResult aggregation)
with realistic cadence, not to actually transcribe audio. Point a real
`aurigin-asr` instance at your client when you need real STT output.

Zero scenarios, zero YAML, zero fault injection — deliberately minimal,
matches the replay simulator's shape.

Env vars — names of the real aurigin-asr where it has the setting
(the turn rules), `SIM_` for simulator-only ones:
    GRPC_PORT             gRPC listen port                                (default 50051)
    TLS_MODE              none | tls | mtls; unset = TLS if the example certs exist
    TLS_CERT / TLS_KEY / TLS_CLIENT_CA   PEM paths (default examples/certs/)
    PAUSE_MS              vad mode: silence that closes a turn, ms        (default 800)
    MAX_TURN_MS           vad mode: longest turn, pre-roll included, ms   (default 10000)
    MIN_SPEECH_MS         vad mode: shortest speech kept as a turn, ms    (default 300)
    PRE_ROLL_MS           vad mode: audio kept before speech onset, ms    (default 200)
    CUT_SEARCH_MS         vad mode: window for the max-length cut, ms     (default 1500)
    VAD_THRESHOLD         vad mode: speech-probability threshold, 0-1     (default 0.5)
    MODEL_NAME            echoed on CreateSessionResponse                 (default "parakeet-tdt-0.6b-v3")
    MODEL_REVISION        echoed as model_version                         (default "sim-<SIM_TURN_MODE>")
    SIM_TURN_MODE         fixed | vad                                     (default fixed)
    SIM_TURN_MS           fixed mode: audio per TranscriptTurn, ms        (default 2000)
    SIM_SPEECH_FLOOR_DBFS vad mode: level that scores exactly 0.5         (default -40)
"""

from __future__ import annotations

import asyncio
import signal
import sys
import uuid
from dataclasses import dataclass, replace
from pathlib import Path

import grpc
from aurigin.asr.v1 import asr_pb2 as pb
from aurigin.asr.v1 import asr_pb2_grpc as pb_grpc
from aurigin.media.v1 import audio_frame_pb2 as af_pb
from aurigin_simulator_common import (
    TurnSegmenter,
    bytes_per_sample,
    duration_ms,
    env_float,
    env_int,
    env_str,
    grpc_port,
    grpc_server_credentials,
    log_incoming,
    log_session,
    log_startup,
    model_revision,
    server_tls,
)

# Default paths resolve to the shared examples/ tree so the same certs
# used by the deepfake + fingerprint + replay simulators are reused here
# without duplication. Walk from the package file:
#   asr_simulator_service/server.py
#     → parents[0] = asr_simulator_service/
#     → parents[1] = src/
#     → parents[2] = asr/
#     → parents[3] = simulator/
#     → parents[4] = examples/
_EXAMPLES_DIR = Path(__file__).resolve().parents[4]
DEFAULT_TLS_DIR = _EXAMPLES_DIR / "certs"


# Fixed vocabulary of simulated turn transcripts. Walked cyclically by
# turn index so clients see a dense, deterministic sequence that mirrors
# the shape of a real one-side conversation (variable turn lengths,
# natural phrasing). Keep every line lower_snake_space to match
# Parakeet's default decoder output.
_SAMPLE_TRANSCRIPTS: tuple[str, ...] = (
    "hello who is this",
    "oh from the bank okay what happened",
    "wait let me check my phone",
    "yes i can see the alert",
    "you want me to move the money to a new account",
    "that sounds strange are you sure",
    "give me your badge number first",
    "i will call the bank back directly",
)


def _text_for(turn: int) -> str:
    """Return a deterministic transcript line for the given turn index."""
    return _SAMPLE_TRANSCRIPTS[turn % len(_SAMPLE_TRANSCRIPTS)]


@dataclass(frozen=True)
class TurnRules:
    """`vad` mode turn-cutting rules (aurigin-asr env defaults)."""

    pause_ms: int = 800
    max_turn_ms: int = 10_000
    min_speech_ms: int = 300
    pre_roll_ms: int = 200
    cut_search_ms: int = 1_500
    vad_threshold: float = 0.5
    speech_floor_dbfs: float = -40.0

    def with_session_overrides(self, req) -> tuple[TurnRules, list[str]]:
        """Apply TranscriptionConfig overrides (proto3 optional: set = override)."""
        if not req.HasField("config"):
            return self, []
        cfg = req.config
        fields = cfg.DESCRIPTOR.fields_by_name  # tolerate older aurigin-protos
        changes: dict = {}
        for name in ("pause_ms", "max_turn_ms", "min_speech_ms", "pre_roll_ms", "vad_threshold", "cut_search_ms"):
            if name in fields and cfg.HasField(name):
                changes[name] = getattr(cfg, name)
        return replace(self, **changes), sorted(changes)

    def segmenter(self) -> TurnSegmenter:
        return TurnSegmenter(
            pause_ms=self.pause_ms,
            max_turn_ms=self.max_turn_ms,
            min_speech_ms=self.min_speech_ms,
            pre_roll_ms=self.pre_roll_ms,
            cut_search_ms=self.cut_search_ms,
            speech_floor_dbfs=self.speech_floor_dbfs,
            threshold=self.vad_threshold,
        )






class TranscriptionImpl(pb_grpc.TranscriptionServicer):
    def __init__(
        self,
        turn_ms: int,
        model_name: str,
        model_version: str,
        *,
        turn_mode: str = "fixed",
        rules: TurnRules | None = None,
    ) -> None:
        self._turn_ms = turn_ms
        self._model_name = model_name
        self._model_version = model_version
        self._turn_mode = turn_mode
        self._rules = rules or TurnRules()

    async def Transcribe(self, request_iterator, context):  # noqa: N802 - gRPC RPC name
        peer = context.peer() if context else "?"
        session_id: str = ""
        received_bytes: int = 0
        audio_format: tuple[int, int, int] | None = None  # (codec, rate, channels)
        turn_count: int = 0
        rules = self._rules
        segmenter: TurnSegmenter | None = None
        # fixed mode
        turn_bytes_target: int | None = None
        turn_buf = bytearray()
        turn_offset_ms: int = 0

        def _turn(t0_ms: int, t1_ms: int) -> pb.TranscribeResponse:
            nonlocal turn_count
            response = pb.TranscribeResponse(
                transcript_turn=pb.TranscriptTurn(
                    turn=turn_count,
                    t0_ms=t0_ms,
                    t1_ms=t1_ms,
                    text=_text_for(turn_count),
                    # vad mode mirrors aurigin-asr, which reports 1.0 (the
                    # model exposes no per-turn confidence); fixed mode keeps
                    # its historical 0.95.
                    confidence=1.0 if self._turn_mode == "vad" else 0.95,
                    # aurigin-asr reports 0.0 too: its turn-cutter doesn't
                    # score silence inside a turn.
                    silence_pct=0.0,
                ),
            )
            turn_count += 1
            return response

        async for req in request_iterator:
            kind = req.WhichOneof("request")

            if kind == "create_session_request":
                # Same shape as aurigin-asr: "asr-" + full UUID hex.
                session_id = f"asr-{uuid.uuid4().hex}"
                overrides: list[str] = []
                if self._turn_mode == "vad":
                    rules, overrides = self._rules.with_session_overrides(req.create_session_request)
                log_incoming(peer, sim_turn_mode=self._turn_mode)
                if self._turn_mode == "vad":
                    log_session(
                        session_id,
                        "start",
                        sim_turn_mode="vad",
                        pause_ms=rules.pause_ms,
                        max_turn_ms=rules.max_turn_ms,
                        min_speech_ms=rules.min_speech_ms,
                        pre_roll_ms=rules.pre_roll_ms,
                        vad_threshold=rules.vad_threshold,
                        overrides=",".join(overrides),
                    )
                else:
                    log_session(session_id, "start", sim_turn_mode="fixed", sim_turn_ms=self._turn_ms)
                yield pb.TranscribeResponse(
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
            bps = bytes_per_sample(af.codec)
            if bps is None:
                await context.abort(
                    grpc.StatusCode.UNIMPLEMENTED,
                    f"codec {af.codec} not supported by asr simulator",
                )
                return
            if af.sample_rate_hz == 0 or af.channels == 0:
                await context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    "audio_frame.sample_rate_hz and channels are required",
                )
                return
            if audio_format is None:
                audio_format = (af.codec, af.sample_rate_hz, af.channels)
                log_session(
                    session_id or "asr-anon",
                    "audio",
                    codec=af_pb.AudioCodec.Name(af.codec) if af.codec in af_pb.AudioCodec.values() else af.codec,
                    rate=af.sample_rate_hz,
                    channels=af.channels,
                )
            received_bytes += len(af.payload)

            if self._turn_mode == "vad":
                if segmenter is None:
                    segmenter = rules.segmenter()
                try:
                    turns = segmenter.feed(
                        af.payload, codec=af.codec, sample_rate_hz=af.sample_rate_hz, channels=af.channels
                    )
                except ValueError as exc:  # audio format changed mid-stream
                    await context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
                    return
                for t in turns:
                    yield _turn(t.start_ms, t.end_ms)
                continue

            # fixed mode: the first real audio frame pins the turn byte-target.
            if turn_bytes_target is None:
                turn_bytes_target = int(af.sample_rate_hz * af.channels * bps * (self._turn_ms / 1000.0))
            turn_buf.extend(af.payload)
            # Flush every full turn. A single AudioFrame that carries
            # more than one turn's worth of audio (e.g. offline scan)
            # emits multiple TranscriptTurns in one loop iteration.
            while turn_bytes_target and len(turn_buf) >= turn_bytes_target:
                del turn_buf[:turn_bytes_target]
                yield _turn(turn_offset_ms, turn_offset_ms + self._turn_ms)
                turn_offset_ms += self._turn_ms

        # Stream closed: vad mode flushes the open turn, like aurigin-asr.
        if segmenter is not None:
            for t in segmenter.flush():
                yield _turn(t.start_ms, t.end_ms)
        total_audio_ms = (
            duration_ms(received_bytes, codec=audio_format[0], sample_rate_hz=audio_format[1], channels=audio_format[2])
            if audio_format
            else 0
        )
        rtf = 0.0  # simulator doesn't measure wall time; emit zero per proto spec
        yield pb.TranscribeResponse(
            final_result=pb.FinalResult(
                total_audio_ms=total_audio_ms,
                turn_count=turn_count,
                wall_ms=0,
                rtf=rtf,
                model_version=self._model_version,
                silence_pct_mean=0.0,
            ),
        )
        log_session(session_id or "asr-anon", "end", total_audio_ms=total_audio_ms, turns=turn_count)


async def _serve_async(
    port: int,
    turn_ms: int,
    model_name: str,
    model_version: str,
    *,
    turn_mode: str = "fixed",
    rules: TurnRules | None = None,
) -> None:
    rules = rules or TurnRules()
    server = grpc.aio.server()
    pb_grpc.add_TranscriptionServicer_to_server(
        TranscriptionImpl(
            turn_ms=turn_ms,
            model_name=model_name,
            model_version=model_version,
            turn_mode=turn_mode,
            rules=rules,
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
    settings = (
        {
            "sim_turn_mode": "vad",
            "pause_ms": rules.pause_ms,
            "max_turn_ms": rules.max_turn_ms,
            "min_speech_ms": rules.min_speech_ms,
            "pre_roll_ms": rules.pre_roll_ms,
            "vad_threshold": rules.vad_threshold,
        }
        if turn_mode == "vad"
        else {"sim_turn_mode": "fixed", "sim_turn_ms": turn_ms}
    )
    log_startup("ASR", port, tls=f"{tls.mode} ({tls.label})", model=f"{model_name}@{model_version}", **settings)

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
    print("ASR simulator stopped.", file=sys.stderr, flush=True)


def serve(port: int | None = None) -> None:
    port = grpc_port(50051) if port is None else port
    turn_ms = env_int("SIM_TURN_MS", 2000)
    model_name = env_str("MODEL_NAME", "parakeet-tdt-0.6b-v3")
    turn_mode = env_str("SIM_TURN_MODE", "fixed").lower()
    if turn_mode not in ("fixed", "vad"):
        raise SystemExit(f"SIM_TURN_MODE must be 'fixed' or 'vad' (got {turn_mode!r})")
    # MODEL_REVISION, else sim-fixed / sim-vad.
    model_version = model_revision(env_str("MODEL_REVISION"), turn_mode)
    # Turn rules: same names and defaults as aurigin-asr.
    rules = TurnRules(
        pause_ms=env_int("PAUSE_MS", 800),
        max_turn_ms=env_int("MAX_TURN_MS", 10000),
        min_speech_ms=env_int("MIN_SPEECH_MS", 300),
        pre_roll_ms=env_int("PRE_ROLL_MS", 200),
        cut_search_ms=env_int("CUT_SEARCH_MS", 1500),
        vad_threshold=env_float("VAD_THRESHOLD", 0.5),
        speech_floor_dbfs=env_float("SIM_SPEECH_FLOOR_DBFS", -40.0),
    )
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(
            _serve_async(port, turn_ms, model_name, model_version, turn_mode=turn_mode, rules=rules)
        )
    finally:
        loop.close()


if __name__ == "__main__":
    serve()
