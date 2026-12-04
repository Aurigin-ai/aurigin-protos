"""Orchestrator simulator, audio-paced mode (the default).

Checks the session looks like one through the real orchestrator: verdicts
per 5 s of audio per leg, consumer-session + recording Notifications per
leg, the `alert` rule (ACTION_FIRED, consumers.yaml fields), FinalResult
with one entry per consumer (legs merged, recorder included), the
orchestrator's codec fallbacks — and that SIM_PACING=wallclock keeps the
historical canned behaviour.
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
SIMULATOR_SRC = REPO_ROOT / "examples" / "simulator" / "orchestrator" / "src"
SHARED_SRC = REPO_ROOT / "examples" / "simulator" / "_shared" / "src"
GEN_PY = REPO_ROOT / "gen" / "py"

if GEN_PY.is_dir() and str(GEN_PY) not in sys.path:
    sys.path.insert(0, str(GEN_PY))

import grpc  # noqa: E402
from aurigin.client.v1 import audio_verification_pb2 as pb  # noqa: E402
from aurigin.client.v1 import audio_verification_pb2_grpc as pb_grpc  # noqa: E402
from aurigin.common.v1 import endpoint_pb2 as ep_pb  # noqa: E402
from aurigin.media.v1 import audio_frame_pb2 as af_pb  # noqa: E402

RATE = 16000
API_KEY = "sk_test_aurigin_sim_demo_0000000000000000"
INFO = pb.Notification.NOTIFICATION_TYPE_INFO
ACTION_FIRED = pb.Notification.NOTIFICATION_TYPE_ACTION_FIRED


def _tone(ms: int) -> bytes:
    n = RATE * ms // 1000
    return b"".join(struct.pack("<h", int(0.3 * 32767 * math.sin(2 * math.pi * 440 * i / RATE))) for i in range(n))


def _silence(ms: int) -> bytes:
    return b"\x00\x00" * (RATE * ms // 1000)


def _env(**extra: str) -> dict[str, str]:
    return {
        **os.environ,
        **extra,
        "PYTHONPATH": os.pathsep.join(
            [str(GEN_PY), str(EXAMPLES_DIR), str(SIMULATOR_SRC), str(SHARED_SRC), os.environ.get("PYTHONPATH", "")]
        ),
    }


def _spawn(**extra: str):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("localhost", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen(
        [sys.executable, "-m", "orchestrator_simulator_service"],
        env=_env(GRPC_PORT=str(port), **extra),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    deadline = time.time() + 15
    while time.time() < deadline:
        try:
            with socket.create_connection(("localhost", port), timeout=0.5):
                return proc, f"localhost:{port}"
        except OSError:
            time.sleep(0.1)
    proc.terminate()
    pytest.fail(f"orchestrator sim didn't bind:\n{proc.stdout.read() if proc.stdout else ''}")


def _fixture(**extra: str):
    proc, target = _spawn(**extra)
    yield target
    proc.terminate()
    proc.wait(timeout=5)


@pytest.fixture(scope="module")
def sim():
    yield from _fixture()


@pytest.fixture(scope="module")
def alerting_sim():
    yield from _fixture(
        SIM_LABEL_PATTERN="bonafide,spoofed,spoofed,bonafide",
        SIM_ALERT_ON_RESULT="spoofed,partially_spoofed",
        SIM_ALERT_NAME="deepfake-warning",
        SIM_ALERT_MESSAGE="Possible deepfake on this call",
        SIM_ALERT_TRIGGER_MIN_CONFIDENCE="0.6",
        SIM_ALERT_TRIGGER_MATCHES="2",
        SIM_ALERT_TRIGGER_OF_LAST="3",
        SIM_ALERT_COOLDOWN_S="30",
    )


@pytest.fixture(scope="module")
def macos_only_alert_sim():
    yield from _fixture(SIM_LABEL_PATTERN="spoofed", SIM_ALERT_ON_RESULT="spoofed", SIM_ALERT_ON_SOURCE="macos")


@pytest.fixture(scope="module")
def wallclock_sim():
    yield from _fixture(SIM_PACING="wallclock")


def _frame(payload: bytes, codec: int = af_pb.AUDIO_CODEC_S16LE, rate: int = RATE) -> af_pb.AudioFrame:
    return af_pb.AudioFrame(codec=codec, sample_rate_hz=rate, channels=1, payload=payload)


def _stream(
    target: str,
    legs: dict[tuple[int, str] | None, bytes],
    *,
    idle_s: float = 0.0,
    platform: str = "",
    codec: int = af_pb.AUDIO_CODEC_S16LE,
):
    """Send CreateSession, then each leg's audio in 100 ms frames, interleaved.
    Key None = raw AudioFrame (no attribution)."""
    step = RATE * 2 // 10
    config = pb.ClientSessionConfig(attributes={"platform": platform}) if platform else None

    def requests():
        yield pb.StreamRequest(create_session_request=pb.CreateSessionRequest(config=config))
        chunks = {k: [v[i : i + step] for i in range(0, len(v), step)] for k, v in legs.items()}
        for i in range(max((len(c) for c in chunks.values()), default=0)):
            for key, parts in chunks.items():
                if i >= len(parts):
                    continue
                if key is None:
                    yield pb.StreamRequest(audio_frame=_frame(parts[i], codec))
                else:
                    yield pb.StreamRequest(
                        client_audio_frame=pb.ClientAudioFrame(
                            frame=_frame(parts[i], codec), endpoint=key[0], track_id=key[1]
                        )
                    )
        if idle_s:
            time.sleep(idle_s)

    with grpc.insecure_channel(target) as channel:
        stub = pb_grpc.AudioVerificationStub(channel)
        return list(stub.Stream(requests(), metadata=[("authorization", f"Bearer {API_KEY}")], timeout=60))


def _kinds(responses) -> list[str]:
    out = []
    for r in responses:
        kind = r.WhichOneof("response")
        out.append(f"notice:{r.notification.attributes.get('event_type', 'action')}" if kind == "notification" else kind)
    return out


def test_session_shape_like_the_real_orchestrator(sim):
    responses = _stream(sim, {None: _tone(12500)})
    assert _kinds(responses) == [
        "create_session_response",
        "notice:recording_started",
        "notice:consumer_session_opened",
        "verdict",
        "verdict",
        "verdict",
        "notice:consumer_session_closed",
        "notice:recording_complete",
        "final_result",
    ]
    call_uuid = responses[0].create_session_response.session_id
    verdicts = [r.verdict for r in responses if r.HasField("verdict")]
    assert [(v.audio_offset_ms, v.duration_ms, v.label_raw) for v in verdicts] == [
        (0, 5000, "bonafide"),
        (5000, 5000, "bonafide"),
        (10000, 2500, "bonafide"),
    ]
    assert verdicts[0].consumer_name == "deepfake-backend" and verdicts[0].confidence == pytest.approx(0.9)
    assert verdicts[0].silence_pct == pytest.approx(0.0)  # measured; a tone has none

    notices = {r.notification.attributes["event_type"]: r.notification for r in responses if r.HasField("notification")}
    assert all(n.type == INFO for n in notices.values())
    opened = notices["consumer_session_opened"]
    assert opened.message == "deepfake-backend session opened (aurigin/fake_or_real sim-bonafide)"
    # The orchestrator's datetime.isoformat(): microseconds and +00:00.
    assert re.match(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}\+00:00$", opened.attributes["started_at"])
    assert opened.attributes["consumer_session_id"].startswith("pre-")
    assert opened.attributes["call_uuid"] == call_uuid
    assert "endpoint" not in opened.attributes  # unattributed audio
    closed = notices["consumer_session_closed"]
    assert closed.attributes["overall_label"] == "bonafide" and closed.attributes["analysis_count"] == "3"
    assert closed.attributes["wall_ms"] == "120" and float(closed.attributes["rtf"]) == pytest.approx(120 / 12500)
    started, complete = notices["recording_started"], notices["recording_complete"]
    assert started.message == "recording started" and started.attributes["consumer"] == "recorder"
    assert re.match(r"file://recordings/\d{8}T\d{6}Z_call-[0-9a-f]{32}_rec-[0-9a-f]{32}\.wav$", started.attributes["planned_blob_uri"])
    assert complete.message == "recording complete (12500 ms)"
    assert complete.attributes["blob_uri"] == started.attributes["planned_blob_uri"]
    assert complete.attributes["bytes"] == str(len(_tone(12500))) and complete.attributes["codec"] == "1"

    final = responses[-1].final_result
    assert final.total_audio_ms == 12500
    # One entry per configured consumer, like the orchestrator: the recorder
    # is pre-seeded with count 0 and no label; no model_version.
    deepfake, recorder = final.per_consumer
    assert (deepfake.consumer_name, deepfake.overall_label_raw, deepfake.analysis_count) == ("deepfake-backend", "bonafide", 3)
    assert deepfake.model_version == "" and deepfake.silence_pct_mean == pytest.approx(0.0)
    assert (recorder.consumer_name, recorder.overall_label_raw, recorder.analysis_count) == ("recorder", "", 0)


def test_silence_is_reported_as_silence(sim):
    verdicts = [r.verdict for r in _stream(sim, {None: _silence(6000)}) if r.HasField("verdict")]
    assert [(v.label_raw, round(v.confidence, 2), v.silence_pct) for v in verdicts] == [
        ("silence", 1.0, 100.0),
        ("silence", 1.0, 100.0),
    ]


def test_no_audio_no_verdicts_no_notices(sim):
    responses = _stream(sim, {}, idle_s=5.5)
    assert _kinds(responses) == ["create_session_response", "final_result"]
    assert responses[-1].final_result.total_audio_ms == 0


def test_dual_leg_one_consumer_session_and_recording_per_leg(sim):
    near, far = (ep_pb.ENDPOINT_NEAR_END, ""), (ep_pb.ENDPOINT_FAR_END, "caller-1")
    responses = _stream(sim, {near: _tone(5000), far: _tone(5000)})

    def events(name):
        return [r.notification for r in responses if r.notification.attributes.get("event_type") == name]

    opened = events("consumer_session_opened")
    assert [(n.attributes["endpoint"], n.attributes.get("track_id")) for n in opened] == [("NEAR_END", None), ("FAR_END", "caller-1")]
    # The recorder runs per leg too; its notifications carry no leg attributes.
    started = events("recording_started")
    assert len(started) == 2 and len({n.attributes["recording_id"] for n in started}) == 2
    assert all("endpoint" not in n.attributes for n in started)
    verdicts = [r.verdict for r in responses if r.HasField("verdict")]
    assert sorted((v.endpoint, v.track_id) for v in verdicts) == sorted([near, far])
    final = responses[-1].final_result
    assert final.total_audio_ms == 10000  # summed over legs
    assert [(pc.consumer_name, pc.analysis_count) for pc in final.per_consumer] == [("deepfake-backend", 2), ("recorder", 0)]


def test_unknown_codec_falls_back_instead_of_failing(sim):
    """The orchestrator treats an unusable codec as s16le rather than aborting."""
    responses = _stream(sim, {None: _tone(5000)}, codec=af_pb.AUDIO_CODEC_UNSPECIFIED)
    assert [r.verdict.audio_offset_ms for r in responses if r.HasField("verdict")] == [0]
    assert responses[-1].HasField("final_result")


def test_format_change_mid_stream_continues(sim):
    """8 kHz then 16 kHz on one leg: one timeline, no error (each frame is resampled)."""
    tone_8k = b"".join(struct.pack("<h", int(0.3 * 32767 * math.sin(2 * math.pi * 440 * i / 8000))) for i in range(8000 * 3))

    def requests():
        yield pb.StreamRequest(create_session_request=pb.CreateSessionRequest())
        yield pb.StreamRequest(audio_frame=_frame(tone_8k, rate=8000))  # 3 s @ 8 kHz
        yield pb.StreamRequest(audio_frame=_frame(_tone(3000)))  # 3 s @ 16 kHz

    with grpc.insecure_channel(sim) as channel:
        responses = list(
            pb_grpc.AudioVerificationStub(channel).Stream(
                requests(), metadata=[("authorization", f"Bearer {API_KEY}")], timeout=30
            )
        )
    verdicts = [r.verdict for r in responses if r.HasField("verdict")]
    assert [(v.audio_offset_ms, v.duration_ms) for v in verdicts] == [(0, 5000), (5000, 1000)]
    assert responses[-1].final_result.total_audio_ms == 6000


@pytest.mark.parametrize(("platform", "fires"), [("macos", True), ("windows", False), ("", False)])
def test_alert_on_source_filters_calls(macos_only_alert_sim, platform, fires):
    """on_source matches the client.v1 source: the session's `platform`
    attribute (macos / windows / ios / android), else aurigin_client."""
    responses = _stream(macos_only_alert_sim, {None: _tone(5000)}, platform=platform)
    assert any(r.notification.type == ACTION_FIRED for r in responses) is fires


def test_alert_two_of_three_with_cooldown(alerting_sim):
    responses = _stream(alerting_sim, {None: _tone(40000)})
    stream = [(r.verdict.label_raw if r.HasField("verdict") else "ALERT") for r in responses if r.HasField("verdict") or r.notification.type == ACTION_FIRED]
    # Pattern per window: b s s b | b s s b. First alert after the 2nd spoofed;
    # the second run's 2-of-3 lands inside the 30 s cooldown → suppressed.
    assert stream == ["bonafide", "spoofed", "spoofed", "ALERT", "bonafide", "bonafide", "spoofed", "spoofed", "bonafide"]
    [alert] = [r.notification for r in responses if r.notification.type == ACTION_FIRED]
    assert alert.message == "Possible deepfake on this call"
    attrs = dict(alert.attributes)
    assert attrs["rule_name"] == "deepfake-warning" and attrs["result"] == "spoofed"
    assert attrs["audio_offset_ms"] == "10000" and attrs["consumer"] == "deepfake-backend"
    assert attrs["prediction_id"].startswith("pre-") and attrs["call_uuid"].startswith("call-")


def test_wallclock_mode_keeps_canned_behaviour(wallclock_sim):
    responses = _stream(wallclock_sim, {}, idle_s=5.5)
    assert _kinds(responses) == ["create_session_response", "verdict", "final_result"]
    assert responses[1].verdict.score == pytest.approx(0.5) and responses[1].verdict.consumer_name == "deepfake"


def test_orchestrator_client_prints_notices(sim):
    result = subprocess.run(
        [
            sys.executable, str(EXAMPLES_DIR / "orchestrator_client.py"),
            "--target", sim, "--tls", "never", "--token", API_KEY, "--duration", "6",
        ],
        env=_env(),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "NOTICE  | type=INFO message='recording started'" in out, out
    assert re.search(r"^        \| consumer=recorder event_type=recording_started planned_blob_uri=file://\S+ recording_id=rec-", out, re.M), out
    assert "message='deepfake-backend session opened (aurigin/fake_or_real sim-bonafide)'" in out
    assert "label=silence" in out
