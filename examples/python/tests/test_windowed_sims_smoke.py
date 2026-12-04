"""Fingerprint + replay simulators: audio pacing and end-of-stream tails.

Both window the audio they receive with the shared AudioWindower and
handle the tail like their real services (aurigin-fingerprint: 5 s
windows, min 1 s, drop; aurigin-replay dev config: 3 s windows, min 3 s,
drop, VAD off). Talks gRPC directly so window offsets can be pinned.
"""

from __future__ import annotations

import math
import os
import re
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

import pytest

EXAMPLES_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = EXAMPLES_DIR.parent.parent
SHARED_SRC = REPO_ROOT / "examples" / "simulator" / "_shared" / "src"
GEN_PY = REPO_ROOT / "gen" / "py"

if GEN_PY.is_dir() and str(GEN_PY) not in sys.path:
    sys.path.insert(0, str(GEN_PY))

import grpc  # noqa: E402
from aurigin.fingerprint.v1 import fingerprint_pb2 as fp_pb  # noqa: E402
from aurigin.fingerprint.v1 import fingerprint_pb2_grpc as fp_grpc  # noqa: E402
from aurigin.media.v1 import audio_frame_pb2 as af_pb  # noqa: E402
from aurigin.replay_detection.v1 import replay_detection_pb2 as rp_pb  # noqa: E402
from aurigin.replay_detection.v1 import replay_detection_pb2_grpc as rp_grpc  # noqa: E402

RATE = 16000


def _tone(ms: int) -> bytes:
    n = RATE * ms // 1000
    return b"".join(struct.pack("<h", int(0.3 * 32767 * math.sin(2 * math.pi * 440 * i / RATE))) for i in range(n))


def _silence(ms: int) -> bytes:
    return b"\x00\x00" * (RATE * ms // 1000)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("localhost", 0))
        return s.getsockname()[1]


def _spawn(module: str, src: Path, **extra_env: str):
    port = _free_port()
    env = {
        **os.environ,
        "GRPC_PORT": str(port),
        "TLS_MODE": "none",
        "PYTHONPATH": os.pathsep.join([str(GEN_PY), str(src), str(SHARED_SRC), os.environ.get("PYTHONPATH", "")]),
        **extra_env,
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", module], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            with socket.create_connection(("localhost", port), timeout=0.5):
                return proc, f"localhost:{port}"
        except OSError:
            time.sleep(0.1)
    proc.terminate()
    pytest.fail(f"{module} didn't bind on :{port}:\n{proc.stdout.read() if proc.stdout else ''}")


def _stop(proc) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


@pytest.fixture(scope="module")
def fingerprint():
    proc, target = _spawn("fingerprint_simulator_service", REPO_ROOT / "examples" / "simulator" / "fingerprint" / "src")
    yield target
    _stop(proc)


@pytest.fixture(scope="module")
def replay():
    proc, target = _spawn("replay_simulator_service", REPO_ROOT / "examples" / "simulator" / "replay" / "src")
    yield target
    _stop(proc)


def _frames(audio: bytes):
    step = RATE * 2 // 10  # 100 ms
    for i in range(0, len(audio), step):
        yield af_pb.AudioFrame(
            codec=af_pb.AUDIO_CODEC_S16LE, sample_rate_hz=RATE, channels=1, payload=audio[i : i + step]
        )


def _fingerprint(target: str, audio: bytes, config=None):
    def requests():
        create = fp_pb.CreateSessionRequest(config=config) if config is not None else fp_pb.CreateSessionRequest()
        yield fp_pb.ExtractFingerprintRequest(create_session_request=create)
        for frame in _frames(audio):
            yield fp_pb.ExtractFingerprintRequest(audio_frame=frame)

    with grpc.insecure_channel(target) as channel:
        responses = list(fp_grpc.FingerprintStub(channel).ExtractFingerprint(requests(), timeout=30))
    results = [r.embedding_result for r in responses if r.HasField("embedding_result")]
    [final] = [r.final_result for r in responses if r.HasField("final_result")]
    return [(r.audio_offset_ms, r.duration_ms) for r in results], final


def _replay(target: str, audio: bytes, config=None):
    def requests():
        create = rp_pb.CreateSessionRequest(config=config) if config is not None else rp_pb.CreateSessionRequest()
        yield rp_pb.DetectReplayRequest(create_session_request=create)
        for frame in _frames(audio):
            yield rp_pb.DetectReplayRequest(audio_frame=frame)

    with grpc.insecure_channel(target) as channel:
        responses = list(rp_grpc.ReplayDetectionStub(channel).DetectReplay(requests(), timeout=30))
    results = [r.analysis_result for r in responses if r.HasField("analysis_result")]
    [final] = [r.final_result for r in responses if r.HasField("final_result")]
    return results, final


# ─── fingerprint ─────────────────────────────────────────────────────────


def test_fingerprint_tail_of_at_least_1s_gets_its_own_embedding(fingerprint):
    windows, final = _fingerprint(fingerprint, _tone(11000))
    assert windows == [(0, 5000), (5000, 5000), (10000, 1000)]
    assert final.embedding_count == 3 and final.total_audio_ms == 11000


def test_fingerprint_short_tail_dropped(fingerprint):
    windows, final = _fingerprint(fingerprint, _tone(10500))
    assert windows == [(0, 5000), (5000, 5000)]
    assert final.total_audio_ms == 10500


def test_fingerprint_session_tail_strategy_override(fingerprint):
    config = fp_pb.FingerprintConfig(tail_strategy=fp_pb.TAIL_STRATEGY_RECOMPUTE)
    windows, _ = _fingerprint(fingerprint, _tone(10500), config)
    assert windows == [(0, 5000), (5500, 5000)]


def test_fingerprint_no_audio_no_embeddings(fingerprint):
    windows, final = _fingerprint(fingerprint, b"")
    assert windows == [] and final.embedding_count == 0


# ─── replay ──────────────────────────────────────────────────────────────


def _shape(results):
    return [(r.audio_offset_ms, r.duration_ms) for r in results]


def test_replay_tail_below_3s_dropped(replay):
    results, final = _replay(replay, _tone(7500))
    assert _shape(results) == [(0, 3000), (3000, 3000)]
    assert final.analysis_count == 2 and final.total_audio_ms == 7500
    assert {r.label_raw for r in results} <= {"genuine", "replay"}


def test_replay_session_min_and_extend_overrides(replay):
    shorter_min = rp_pb.ReplayConfig(min_analysis_duration_s=1.0)
    results, _ = _replay(replay, _tone(7000), shorter_min)
    assert _shape(results) == [(0, 3000), (3000, 3000), (6000, 1000)]

    extend = rp_pb.ReplayConfig(tail_strategy=rp_pb.TAIL_STRATEGY_EXTEND)
    results, _ = _replay(replay, _tone(7500), extend)
    assert _shape(results) == [(0, 3000), (3000, 4500)]


def test_replay_vad_on_by_default_like_the_real_service(replay):
    """aurigin-replay ships VAD_ENABLED=true / SILENCE_THRESHOLD_PCT=80."""
    results, final = _replay(replay, _silence(6000))
    assert [(r.label_raw, r.label, r.silence_pct) for r in results] == [
        ("silence", rp_pb.REPLAY_LABEL_UNSPECIFIED, 100.0),
        ("silence", rp_pb.REPLAY_LABEL_UNSPECIFIED, 100.0),
    ]
    # Only silence: excluded from the aggregate → "silence", counted in analysis_count.
    assert (final.overall_label_raw, final.analysis_count, final.silence_pct_mean) == ("silence", 2, 100.0)


def test_replay_vad_off_scores_silence_and_reports_zero():
    proc, target = _spawn("replay_simulator_service", REPLAY_SRC, VAD_ENABLED="false")
    try:
        results, _ = _replay(target, _silence(6000))
    finally:
        _stop(proc)
    assert {r.label_raw for r in results} <= {"genuine", "replay"}
    assert all(r.silence_pct == 0.0 for r in results)  # VAD off: not measured


def test_replay_session_and_final_fields(replay):
    with grpc.insecure_channel(replay) as channel:
        stub = rp_grpc.ReplayDetectionStub(channel)
        responses = list(
            stub.DetectReplay(
                iter([rp_pb.DetectReplayRequest(create_session_request=rp_pb.CreateSessionRequest())]
                     + [rp_pb.DetectReplayRequest(audio_frame=f) for f in _frames(_tone(6000))]),
                timeout=30,
            )
        )
    create = responses[0].create_session_response
    assert re.fullmatch(r"rep-[0-9a-f]{32}", create.session_id)
    assert (create.model_name, create.model_version) == ("aurigin/replay_detector", "sim-random")
    final = responses[-1].final_result
    assert final.wall_ms == 50 and final.rtf == pytest.approx(50 / 6000)
    assert final.overall_label_raw in ("genuine", "replay")


def test_replay_empty_stream_is_unknown(replay):
    _, final = _replay(replay, b"")
    assert (final.overall_label_raw, final.analysis_count) == ("unknown", 0)


def test_replay_audio_before_create_session_is_failed_precondition(replay):
    with grpc.insecure_channel(replay) as channel:
        stub = rp_grpc.ReplayDetectionStub(channel)
        with pytest.raises(grpc.RpcError) as exc:
            list(stub.DetectReplay(iter([rp_pb.DetectReplayRequest(audio_frame=next(iter(_frames(_tone(100)))))]), timeout=10))
    assert exc.value.code() == grpc.StatusCode.FAILED_PRECONDITION


def test_replay_vad_on_gates_silence(replay):
    config = rp_pb.ReplayConfig(vad_mode=rp_pb.VAD_MODE_ON)
    results, final = _replay(replay, _tone(3000) + _silence(3000), config)
    assert [r.label_raw for r in results][1] == "silence"
    assert results[1].label == rp_pb.REPLAY_LABEL_UNSPECIFIED and results[1].confidence == pytest.approx(1.0)
    assert final.analysis_count == 2


# ─── replay SIM_SCORE_PATTERN ────────────────────────────────────────────────

_G, _R = "genuine", "replay"
REPLAY_SRC = REPO_ROOT / "examples" / "simulator" / "replay" / "src"


@pytest.mark.parametrize(
    ("pattern", "labels", "scores"),
    [
        ("genuine", [_G] * 4, [0.10] * 4),
        ("replay", [_R] * 4, [0.92] * 4),
        ("partial", [_G, _R, _G, _R], [0.10, 0.92, 0.10, 0.92]),
        ("borderline", [_R, _G, _R, _G], [0.55, 0.45, 0.52, 0.48]),
        ("flapping", [_R, _R, _G, _G], [0.92, 0.92, 0.10, 0.10]),
        ("0.2,0.8,0.6", [_G, _R, _R, _G], [0.2, 0.8, 0.6, 0.2]),  # custom list, cycled
    ],
)
def test_replay_score_pattern(pattern, labels, scores):
    proc, target = _spawn("replay_simulator_service", REPLAY_SRC, SIM_SCORE_PATTERN=pattern)
    try:
        results, final = _replay(target, _tone(12000))  # four 3 s windows
    finally:
        _stop(proc)
    assert [r.label_raw for r in results] == labels
    assert [r.score for r in results] == pytest.approx(scores, abs=1e-6)
    assert [r.confidence for r in results] == pytest.approx([min(1.0, abs(v - 0.5) * 2) for v in scores], abs=1e-5)
    # aurigin-replay's aggregate: any replay window → replay
    assert final.overall_label_raw == (_R if _R in labels else _G)


@pytest.mark.parametrize("pattern", ["bogus", "0.5,1.5"])
def test_replay_bad_score_pattern_fails_at_startup(pattern):
    env = {
        **os.environ,
        "SIM_SCORE_PATTERN": pattern,
        "TLS_MODE": "none",
        "PYTHONPATH": os.pathsep.join([str(GEN_PY), str(REPLAY_SRC), str(SHARED_SRC), os.environ.get("PYTHONPATH", "")]),
    }
    result = subprocess.run(
        [sys.executable, "-m", "replay_simulator_service"], env=env, capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode != 0
    assert "SIM_SCORE_PATTERN" in result.stderr
