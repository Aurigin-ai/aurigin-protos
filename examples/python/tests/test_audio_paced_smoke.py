"""Audio-paced deepfake simulator (`backend_simulation.pacing: audio`).

Talks to the simulator directly over gRPC (no example client in between)
so the assertions can pin the real-service rules exactly:

- one result per 5 s of audio *received*, independent of wall-clock time;
- no audio → no results;
- tail >= min becomes its own window; DetectionConfig overrides apply;
- measured silence → `silence` results with confidence = silence_pct / 100;
- scenario curves are sampled at the window's audio offset.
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
SIMULATOR_SRC = REPO_ROOT / "examples" / "simulator" / "deepfake" / "src"
SHARED_SRC = REPO_ROOT / "examples" / "simulator" / "_shared" / "src"
GEN_PY = REPO_ROOT / "gen" / "py"

# `make smoke-py` runs without the published package and relies on the
# locally generated stubs; `just smoke` has aurigin-protos installed.
if GEN_PY.is_dir() and str(GEN_PY) not in sys.path:
    sys.path.insert(0, str(GEN_PY))

import grpc  # noqa: E402
from aurigin.deepfake_detection.v1 import deepfake_detection_pb2 as pb  # noqa: E402
from aurigin.deepfake_detection.v1 import deepfake_detection_pb2_grpc as pb_grpc  # noqa: E402
from aurigin.media.v1 import audio_frame_pb2 as af_pb  # noqa: E402

RATE = 16000


def _tone(ms: int, amplitude: float = 0.3) -> bytes:
    n = RATE * ms // 1000
    return b"".join(struct.pack("<h", int(amplitude * 32767 * math.sin(2 * math.pi * 440 * i / RATE))) for i in range(n))


def _silence(ms: int) -> bytes:
    return b"\x00\x00" * (RATE * ms // 1000)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("localhost", 0))
        return s.getsockname()[1]


def _wait_for_port(port: int, timeout: float = 15.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("localhost", port), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False


@pytest.fixture(scope="module")
def target():
    """Plaintext simulator with `audio_paced` as the default scenario."""
    port = _free_port()
    env = {
        **os.environ,
        "PORT": str(port),
        "TLS_CERT": "",
        "TLS_KEY": "",
        "SCENARIO_DEFAULT": "audio_paced",
        "PYTHONPATH": os.pathsep.join(
            [str(GEN_PY), str(SIMULATOR_SRC), str(SHARED_SRC), os.environ.get("PYTHONPATH", "")]
        ),
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "deepfake_simulator_service"],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if not _wait_for_port(port):
        proc.terminate()
        pytest.fail(f"simulator didn't bind on :{port}:\n{proc.stdout.read() if proc.stdout else ''}")
    try:
        yield f"localhost:{port}"
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def _stream(target: str, audio: bytes, *, config=None, scenario: str | None = None, idle_s: float = 0.0):
    """Send CreateSession, `audio` in 100 ms frames as fast as possible (no
    real-time pacing), optionally idle, then half-close. Returns
    (analysis results, final result, wall seconds)."""
    step = RATE * 2 // 10

    def requests():
        create = pb.CreateSessionRequest(config=config) if config is not None else pb.CreateSessionRequest()
        yield pb.DetectDeepfakeRequest(create_session_request=create)
        for i in range(0, len(audio), step):
            yield pb.DetectDeepfakeRequest(
                audio_frame=af_pb.AudioFrame(
                    codec=af_pb.AUDIO_CODEC_S16LE,
                    sample_rate_hz=RATE,
                    channels=1,
                    payload=audio[i : i + step],
                )
            )
        if idle_s:
            time.sleep(idle_s)

    metadata = [("x-scenario-id", scenario)] if scenario else None
    started = time.monotonic()
    with grpc.insecure_channel(target) as channel:
        responses = list(pb_grpc.DeepfakeDetectionStub(channel).DetectDeepfake(requests(), metadata=metadata, timeout=60))
    wall = time.monotonic() - started
    results = [r.analysis_result for r in responses if r.HasField("analysis_result")]
    finals = [r.final_result for r in responses if r.HasField("final_result")]
    assert len(finals) == 1, responses
    return results, finals[0], wall


def _shape(results) -> list[tuple[int, int, str]]:
    return [(r.audio_offset_ms, r.duration_ms, r.label) for r in results]


def test_results_follow_audio_not_clock(target):
    results, final, wall = _stream(target, _tone(12500))
    assert _shape(results) == [(0, 5000, "bonafide"), (5000, 5000, "bonafide"), (10000, 2500, "bonafide")]
    assert all(r.silence_pct == 0.0 for r in results)
    assert results[0].confidence == pytest.approx(0.9, abs=1e-6)  # |0.05 - 0.5| * 2
    assert final.total_audio_ms == 12500 and final.analysis_count == 3
    assert final.overall_label == "bonafide"
    # 12.5 s of audio processed far faster than real time: not wall-clock paced.
    assert wall < 6.0


def test_no_audio_no_results(target):
    # The scheduled `default` scenario would have emitted at 5 s of wall clock.
    results, final, _ = _stream(target, b"", idle_s=5.5)
    assert results == []
    assert final.analysis_count == 0 and final.total_audio_ms == 0
    assert final.overall_label == "unknown"


def test_short_tail_dropped(target):
    results, final, _ = _stream(target, _tone(10500))
    assert _shape(results) == [(0, 5000, "bonafide"), (5000, 5000, "bonafide")]
    assert final.total_audio_ms == 10500


def test_measured_silence_is_gated(target):
    results, final, _ = _stream(target, _silence(6000))
    assert _shape(results) == [(0, 5000, "silence"), (5000, 1000, "silence")]
    assert results[0].silence_pct == 100.0 and results[0].confidence == pytest.approx(1.0)
    assert final.overall_label == "silence"
    assert final.silence_pct_mean == pytest.approx(100.0)


def test_session_overrides_apply(target):
    config = pb.DetectionConfig(
        analysis_interval_s=3.0,
        tail_strategy=pb.TAIL_STRATEGY_EXTEND,
        vad_mode=pb.VAD_MODE_OFF,
    )
    results, _, _ = _stream(target, _silence(6500), config=config)
    # 3 s windows; 0.5 s tail folded into the last one; VAD off → no silence gate.
    assert _shape(results) == [(0, 3000, "bonafide"), (3000, 3500, "bonafide")]


def test_curve_sampled_at_audio_offset(target):
    results, final, _ = _stream(target, _tone(20000), scenario="audio_paced_fake_rising")
    assert [r.label for r in results] == ["bonafide", "bonafide", "spoofed", "spoofed"]
    assert results[2].score == pytest.approx(0.92, abs=1e-6)
    assert results[2].confidence == pytest.approx(0.84, abs=1e-5)
    assert final.overall_label == "partially_spoofed"


# 30 s of tone → six 5 s windows, at audio offsets 0, 5000 … 25000.
_B, _S = "bonafide", "spoofed"


@pytest.mark.parametrize(
    ("scenario", "labels", "scores", "final_label"),
    [
        ("audio_paced_spoofed", [_S] * 6, [0.92] * 6, "spoofed"),
        ("audio_paced_partial", [_B, _S, _B, _S, _B, _S], [0.10, 0.92] * 3, "partially_spoofed"),
        ("audio_paced_borderline", [_S, _B, _S, _B, _S, _B], [0.55, 0.45, 0.52, 0.48, 0.55, 0.45], "partially_spoofed"),
        ("audio_paced_flapping", [_S, _S, _B, _B, _S, _S], [0.92, 0.92, 0.10, 0.10, 0.92, 0.92], "partially_spoofed"),
    ],
)
def test_alert_scenarios(target, scenario, labels, scores, final_label):
    results, final, _ = _stream(target, _tone(30000), scenario=scenario)
    assert [r.label for r in results] == labels
    assert [r.score for r in results] == pytest.approx(scores, abs=1e-6)
    # confidence = |score − 0.5| × 2, like aurigin-deepfake
    assert [r.confidence for r in results] == pytest.approx([abs(s - 0.5) * 2 for s in scores], abs=1e-5)
    assert final.overall_label == final_label
