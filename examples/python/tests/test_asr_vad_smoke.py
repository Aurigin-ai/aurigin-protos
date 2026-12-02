"""ASR simulator TURN_MODE=vad: turns cut on pauses, like aurigin-asr.

Mirrors aurigin-core TurnCutter's rules with aurigin-asr's defaults
(pause 800 ms, max turn 10 s, min speech 300 ms, pre-roll 200 ms) using
an energy-based speech probability. Talks gRPC directly so turn
boundaries can be pinned.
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
SIMULATOR_SRC = REPO_ROOT / "examples" / "simulator" / "asr" / "src"
SHARED_SRC = REPO_ROOT / "examples" / "simulator" / "_shared" / "src"
GEN_PY = REPO_ROOT / "gen" / "py"

if GEN_PY.is_dir() and str(GEN_PY) not in sys.path:
    sys.path.insert(0, str(GEN_PY))

import grpc  # noqa: E402
from aurigin.asr.v1 import asr_pb2 as pb  # noqa: E402
from aurigin.asr.v1 import asr_pb2_grpc as pb_grpc  # noqa: E402
from aurigin.media.v1 import audio_frame_pb2 as af_pb  # noqa: E402

RATE = 16000


def _tone(ms: int) -> bytes:
    n = RATE * ms // 1000
    return b"".join(struct.pack("<h", int(0.3 * 32767 * math.sin(2 * math.pi * 440 * i / RATE))) for i in range(n))


def _silence(ms: int) -> bytes:
    return b"\x00\x00" * (RATE * ms // 1000)


def _spawn(turn_mode: str):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("localhost", 0))
        port = s.getsockname()[1]
    env = {
        **os.environ,
        "PORT": str(port),
        "TLS_CERT": "",
        "TLS_KEY": "",
        "TURN_MODE": turn_mode,
        "PYTHONPATH": os.pathsep.join([str(GEN_PY), str(SIMULATOR_SRC), str(SHARED_SRC), os.environ.get("PYTHONPATH", "")]),
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "asr_simulator_service"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            with socket.create_connection(("localhost", port), timeout=0.5):
                return proc, f"localhost:{port}"
        except OSError:
            time.sleep(0.1)
    proc.terminate()
    pytest.fail(f"asr sim didn't bind:\n{proc.stdout.read() if proc.stdout else ''}")


@pytest.fixture(scope="module")
def vad():
    proc, target = _spawn("vad")
    yield target
    proc.terminate()
    proc.wait(timeout=5)


@pytest.fixture(scope="module")
def fixed():
    proc, target = _spawn("fixed")
    yield target
    proc.terminate()
    proc.wait(timeout=5)


def _transcribe(target: str, audio: bytes, config=None):
    step = RATE * 2 // 10  # 100 ms frames

    def requests():
        create = pb.CreateSessionRequest(config=config) if config is not None else pb.CreateSessionRequest()
        yield pb.TranscribeRequest(create_session_request=create)
        for i in range(0, len(audio), step):
            yield pb.TranscribeRequest(
                audio_frame=af_pb.AudioFrame(
                    codec=af_pb.AUDIO_CODEC_S16LE, sample_rate_hz=RATE, channels=1, payload=audio[i : i + step]
                )
            )

    with grpc.insecure_channel(target) as channel:
        responses = list(pb_grpc.TranscriptionStub(channel).Transcribe(requests(), timeout=30))
    turns = [r.transcript_turn for r in responses if r.HasField("transcript_turn")]
    [final] = [r.final_result for r in responses if r.HasField("final_result")]
    return turns, final


def test_silence_gives_no_turns(vad):
    turns, final = _transcribe(vad, _silence(6000))
    assert turns == []
    assert final.turn_count == 0 and final.total_audio_ms == 6000


def test_turns_follow_speech_and_pauses(vad):
    audio = _silence(1000) + _tone(1500) + _silence(1500) + _tone(1000) + _silence(1500)
    turns, final = _transcribe(vad, audio)
    assert [t.turn for t in turns] == [0, 1]
    first, second = turns
    assert 780 <= first.t0_ms <= 832  # speech at 1000 ms minus ~200 ms pre-roll
    assert 3280 <= first.t1_ms <= 3400  # speech end 2500 ms + ~800 ms closing pause
    assert 3780 <= second.t0_ms <= 3832
    assert all(t.confidence == 1.0 and t.silence_pct == 0.0 for t in turns)  # as aurigin-asr reports
    assert final.turn_count == 2


def test_long_speech_cut_at_max_turn(vad):
    turns, _ = _transcribe(vad, _tone(12000) + _silence(1500))
    assert len(turns) == 2
    assert turns[0].t0_ms == 0 and 10_000 <= turns[0].t1_ms < 10_032
    assert turns[1].t0_ms == turns[0].t1_ms


def test_open_turn_flushed_at_stream_end(vad):
    turns, _ = _transcribe(vad, _silence(300) + _tone(1000))
    assert len(turns) == 1 and turns[0].t1_ms >= 1280


def test_session_pause_override_merges_utterances(vad):
    audio = _tone(1000) + _silence(1500) + _tone(1000) + _silence(2500)
    assert len(_transcribe(vad, audio)[0]) == 2
    merged, _ = _transcribe(vad, audio, pb.TranscriptionConfig(pause_ms=2000))
    assert len(merged) == 1


def test_fixed_mode_unchanged(fixed):
    turns, final = _transcribe(fixed, _silence(4500))
    assert [(t.t0_ms, t.t1_ms) for t in turns] == [(0, 2000), (2000, 4000)]
    assert all(t.confidence == pytest.approx(0.95) for t in turns)
    assert final.total_audio_ms == 4500
