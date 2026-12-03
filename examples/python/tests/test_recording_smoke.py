"""Recording simulator mirrors platform-backend-services' recorder-service.

Messages, ids, URIs and accounting must match what the real recorder
sends (recorder_service/servicer.py), and recording_client.py must
display them readably.
"""

from __future__ import annotations

import hashlib
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

EXAMPLES_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = EXAMPLES_DIR.parent.parent
SIMULATOR_SRC = REPO_ROOT / "examples" / "simulator" / "recording" / "src"
SHARED_SRC = REPO_ROOT / "examples" / "simulator" / "_shared" / "src"
GEN_PY = REPO_ROOT / "gen" / "py"
FIXTURE = REPO_ROOT / "examples" / "audio" / "fixtures" / "test_call.wav"  # 1 s, 8 kHz S16LE

if GEN_PY.is_dir() and str(GEN_PY) not in sys.path:
    sys.path.insert(0, str(GEN_PY))

import grpc  # noqa: E402
from aurigin.media.v1 import audio_frame_pb2 as af_pb  # noqa: E402
from aurigin.recording.v1 import recording_pb2 as pb  # noqa: E402
from aurigin.recording.v1 import recording_pb2_grpc as pb_grpc  # noqa: E402

URI_RE = re.compile(r"^file://recordings/\d{8}T\d{6}Z_(?P<name>[\w-]+)_(?P<rec>rec-[0-9a-f]{32})\.wav$")


def _env() -> dict[str, str]:
    return {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            [str(GEN_PY), str(EXAMPLES_DIR), str(SIMULATOR_SRC), str(SHARED_SRC), os.environ.get("PYTHONPATH", "")]
        ),
    }


@pytest.fixture(scope="module")
def target():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("localhost", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen(
        [sys.executable, "-m", "recording_simulator_service"],
        env={**_env(), "PORT": str(port), "TLS_CERT": "", "TLS_KEY": ""},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            with socket.create_connection(("localhost", port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.1)
    else:
        proc.terminate()
        pytest.fail(f"recording sim didn't bind:\n{proc.stdout.read() if proc.stdout else ''}")
    yield f"localhost:{port}"
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()


def _record(target, frames, *, config=None, call_uuid=None, create=True):
    def requests():
        if create:
            c = pb.CreateSessionRequest(config=config) if config is not None else pb.CreateSessionRequest()
            yield pb.RecordRequest(create_session_request=c)
        for codec, rate, payload in frames:
            yield pb.RecordRequest(
                audio_frame=af_pb.AudioFrame(codec=codec, sample_rate_hz=rate, channels=1, payload=payload)
            )

    metadata = [("x-call-uuid", call_uuid)] if call_uuid else None
    with grpc.insecure_channel(target) as channel:
        responses = list(pb_grpc.RecordingStub(channel).Record(requests(), metadata=metadata, timeout=30))
    kinds = [r.WhichOneof("response") for r in responses]
    return responses, kinds


S16 = af_pb.AUDIO_CODEC_S16LE
PCMA = af_pb.AUDIO_CODEC_PCMA


def test_messages_ids_and_accounting_match_recorder(target):
    payload = b"\x01\x00" * 16000  # 1 s @ 16 kHz S16LE
    responses, kinds = _record(target, [(S16, 16000, payload[:16000]), (S16, 16000, payload[16000:])], call_uuid="call-abc")
    assert kinds == ["create_session_response", "complete"]  # never `progress`, like the recorder
    opened, done = responses[0].create_session_response, responses[1].complete
    m = URI_RE.match(opened.planned_blob_uri)
    assert m and m["name"] == "call-abc" and m["rec"] == opened.recording_id
    assert done.recording_id == opened.recording_id
    assert done.blob_uri == opened.planned_blob_uri
    assert done.duration_ms == 1000 and done.bytes == 32000
    assert done.sha256 == hashlib.sha256(payload).hexdigest()
    assert (done.codec, done.sample_rate_hz) == (S16, 16000)


def test_without_call_uuid_file_named_after_recording_id(target):
    responses, _ = _record(target, [(S16, 8000, b"\x00\x00" * 800)])
    m = URI_RE.match(responses[0].create_session_response.planned_blob_uri)
    assert m and m["name"] == m["rec"]


def test_no_audio_completes_empty(target):
    responses, kinds = _record(target, [])
    done = responses[-1].complete
    assert kinds == ["create_session_response", "complete"]
    assert (done.duration_ms, done.bytes, done.codec, done.sample_rate_hz) == (0, 0, 0, 0)
    assert done.sha256 == hashlib.sha256(b"").hexdigest()


def test_unwritable_first_frame_codec_is_unimplemented(target):
    with pytest.raises(grpc.RpcError) as exc:
        _record(target, [(PCMA, 8000, b"\xd5" * 8000)])
    assert exc.value.code() == grpc.StatusCode.UNIMPLEMENTED
    assert "not supported as a WAV container format" in exc.value.details()


def test_config_target_transcodes(target):
    config = pb.RecordingConfig(target_codec=S16, target_sample_rate_hz=16000)
    responses, _ = _record(target, [(PCMA, 8000, b"\xd5" * 8000)], config=config)
    done = responses[-1].complete
    # 1 s of 8 kHz A-law → 1 s of 16 kHz S16LE = 32000 bytes.
    assert (done.duration_ms, done.bytes, done.codec, done.sample_rate_hz) == (1000, 32000, S16, 16000)


def test_skipped_create_session_still_records(target):
    responses, kinds = _record(target, [(S16, 8000, b"\x00\x00" * 8000)], create=False)
    assert kinds == ["complete"]
    assert URI_RE.match(responses[0].complete.blob_uri)


def test_recording_client_output(target):
    result = subprocess.run(
        [
            sys.executable, str(EXAMPLES_DIR / "recording_client.py"),
            "--target", target, "--audio-file", str(FIXTURE), "--call-uuid", "call-demo",
        ],
        env={**_env(), "TLS_CA": "/dev/null"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert re.search(r"^SESSION  \| recording_id=rec-[0-9a-f]{32} \| planned_uri=file://recordings/\S+_call-demo_", out, re.M), out
    assert "(= planned)" in out
    assert "| duration=1.00 s | bytes=16000 | format=S16LE 8000 Hz" in out
    assert re.search(r"^         \| sha256=[0-9a-f]{64}$", out, re.M), out

    bad = subprocess.run(
        [sys.executable, str(EXAMPLES_DIR / "recording_client.py"), "--target", target, "--audio-file", str(REPO_ROOT / "examples" / "audio" / "fixtures" / "test_call_alaw.wav")],
        env={**_env(), "TLS_CA": "/dev/null"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert "ERROR    | code=UNIMPLEMENTED" in bad.stdout, bad.stdout + bad.stderr
