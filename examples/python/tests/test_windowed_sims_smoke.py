"""Fingerprint + replay simulators: audio pacing and end-of-stream tails.

Both window the audio they receive with the shared AudioWindower and
handle the tail like their real services (aurigin-fingerprint: 5 s
windows, min 1 s, drop; aurigin-replay dev config: 3 s windows, min 3 s,
drop, VAD off). Talks gRPC directly so window offsets can be pinned.
"""

from __future__ import annotations

import math
import os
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


def _spawn(module: str, src: Path):
    port = _free_port()
    env = {
        **os.environ,
        "PORT": str(port),
        "TLS_CERT": "",
        "TLS_KEY": "",
        "PYTHONPATH": os.pathsep.join([str(GEN_PY), str(src), str(SHARED_SRC), os.environ.get("PYTHONPATH", "")]),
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


def test_replay_vad_off_by_default_scores_silence(replay):
    results, _ = _replay(replay, _silence(6000))
    assert [r.label_raw for r in results if r.label_raw == "silence"] == []
    assert all(r.silence_pct == 100.0 for r in results)


def test_replay_vad_on_gates_silence(replay):
    config = rp_pb.ReplayConfig(vad_mode=rp_pb.VAD_MODE_ON)
    results, final = _replay(replay, _tone(3000) + _silence(3000), config)
    assert [r.label_raw for r in results][1] == "silence"
    assert results[1].label == rp_pb.REPLAY_LABEL_UNSPECIFIED and results[1].confidence == pytest.approx(1.0)
    assert final.analysis_count == 2
