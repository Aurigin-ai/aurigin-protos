"""gRPC simulator for Recording.Record, mirroring platform-backend-services'
recorder-service (`services/recorder-service/src/recorder_service/servicer.py`).

Same messages and fields as the real recorder, without writing a file:

- `create_session_response`: `recording_id = rec-<32 hex>`,
  `planned_blob_uri = file://<OUTPUT_DIR>/<UTC ts>_<x-call-uuid or recording_id>_<recording_id>.wav`
  (the orchestrator sends `x-call-uuid` as request metadata).
- The first audio frame locks the output target: codec =
  `RecordingConfig.target_codec` → `TARGET_CODEC` env → first frame's
  codec; rate = `target_sample_rate_hz` → `TARGET_RATE` env → first
  frame's rate; channels = first frame's. The real recorder writes WAV
  only, and its WAV writer takes S16LE, PCMU (mulaw) or F32LE: any other
  target aborts with UNIMPLEMENTED, exactly like the real service.
- Later frames in another shape are "transcoded" (counted, not converted).
- `complete` at stream close: `blob_uri` = the planned URI,
  `duration_ms` = audio received, `bytes` = audio data written (no WAV
  header), `sha256` of that data, `codec` / `sample_rate_hz` = the locked
  target (0 when no audio arrived). `progress` is never sent, like the
  real recorder. `container_format`, `blob_key_hint` and
  `retention_days` are ignored, like the real recorder.

Differences from the real recorder: no file is written (the URI points
nowhere), and for transcoded frames `bytes` is the size the conversion
would produce while `sha256` covers the received payload (the real one
hashes the converted bytes). With a single, matching audio format —
the usual case — `bytes` and `sha256` equal the real recorder's.

Env vars:
    PORT          gRPC listen port                                     (default 50051)
    OUTPUT_DIR    directory shown in planned_blob_uri / blob_uri       (default recordings, like RECORDER_OUTPUT_DIR)
    TARGET_CODEC  s16le | mulaw | f32le; unset = lock on first frame   (default unset, like RECORDER_TARGET_CODEC)
    TARGET_RATE   output sample rate, Hz; 0 = lock on first frame      (default 0, like RECORDER_TARGET_RATE)
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import signal
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

import grpc
from aurigin.media.v1 import audio_frame_pb2 as af_pb
from aurigin.recording.v1 import recording_pb2 as pb
from aurigin.recording.v1 import recording_pb2_grpc as pb_grpc
from aurigin_simulator_common import bytes_per_sample

# Default paths resolve to the shared examples/ tree so the same certs
# used by the deepfake / fingerprint / replay simulators are reused
# here without duplication. Walk from the package file:
#   recording_simulator_service/server.py
#     → parents[0] = recording_simulator_service/
#     → parents[1] = src/
#     → parents[2] = recording/
#     → parents[3] = simulator/
#     → parents[4] = examples/
_EXAMPLES_DIR = Path(__file__).resolve().parents[4]
DEFAULT_TLS_DIR = _EXAMPLES_DIR / "certs"


# The real recorder's WAV writer accepts only these codecs as the file
# format (recorder_service/transcode.py: _CODEC_TO_WIRE_FORMAT).
_WAV_WRITABLE: dict[int, str] = {
    af_pb.AUDIO_CODEC_S16LE: "s16le",
    af_pb.AUDIO_CODEC_PCMU: "mulaw",
    af_pb.AUDIO_CODEC_F32LE: "f32le",
}
_CODEC_BY_WIRE_FORMAT = {v: k for k, v in _WAV_WRITABLE.items()}


def _call_uuid_from_metadata(context) -> str:
    try:
        return str(dict(context.invocation_metadata()).get("x-call-uuid", ""))
    except Exception:
        return ""


def _planned_uri(output_dir: str, call_uuid: str, recording_id: str) -> str:
    """Same shape as recorder-service `_output_path`, as a file:// URI."""
    # timezone.utc, not datetime.UTC: the latter needs Python 3.11; simulators support 3.10.
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")  # noqa: UP017
    return f"file://{output_dir.rstrip('/')}/{ts}_{call_uuid or recording_id}_{recording_id}.wav"


def _codec_name(codec: int) -> str:
    try:
        return af_pb.AudioCodec.Name(codec)
    except ValueError:
        return str(codec)
def _load_tls() -> tuple[bytes, bytes] | None:
    cert_path = Path(os.environ.get("TLS_CERT", DEFAULT_TLS_DIR / "server.crt"))
    key_path = Path(os.environ.get("TLS_KEY", DEFAULT_TLS_DIR / "server.key"))
    if cert_path.is_file() and key_path.is_file():
        return key_path.read_bytes(), cert_path.read_bytes()
    return None


def _mtls_client_ca() -> bytes | None:
    if os.environ.get("MTLS", "").lower() not in ("1", "true", "yes"):
        return None
    ca_path = Path(os.environ.get("TLS_CLIENT_CA", DEFAULT_TLS_DIR / "client.crt"))
    if ca_path.is_file():
        return ca_path.read_bytes()
    return None


class RecordingImpl(pb_grpc.RecordingServicer):
    def __init__(self, output_dir: str = "recordings", target_codec: str = "", target_rate: int = 0) -> None:
        self._output_dir = output_dir
        self._target_codec = _CODEC_BY_WIRE_FORMAT.get(target_codec.strip().lower(), 0) if target_codec else 0
        self._target_rate = target_rate

    async def Record(self, request_iterator, context):  # noqa: N802 - gRPC RPC name
        peer = context.peer() if context else "?"
        # Like the real recorder: the id exists before CreateSessionRequest
        # (a client that skips it still gets a recording).
        recording_id = f"rec-{uuid.uuid4().hex}"
        call_uuid = _call_uuid_from_metadata(context)
        log = f"[{recording_id}]"
        planned_blob_uri = ""
        config: pb.RecordingConfig | None = None
        target: tuple[int, int, int] | None = None  # (codec, rate, channels)
        last_shape: tuple[int, int, int] | None = None
        fast_path_frames = transcoded_frames = codec_changes = 0
        bytes_received = bytes_written = 0
        audio_ms_received = 0.0
        hasher = hashlib.sha256()

        async for req in request_iterator:
            kind = req.WhichOneof("request")

            if kind == "create_session_request":
                config = req.create_session_request.config
                planned_blob_uri = _planned_uri(self._output_dir, call_uuid, recording_id)
                print(f"[incoming] peer={peer} | recording sim", file=sys.stderr, flush=True)
                print(
                    f"{log} session opened | call_uuid={call_uuid or '(none)'} | planned_blob_uri={planned_blob_uri}",
                    file=sys.stderr, flush=True,
                )
                yield pb.RecordResponse(
                    create_session_response=pb.CreateSessionResponse(
                        recording_id=recording_id,
                        planned_blob_uri=planned_blob_uri,
                    ),
                )
                continue

            if kind != "audio_frame":
                continue

            af = req.audio_frame
            if af.sample_rate_hz == 0 or af.channels == 0:
                await context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    "audio_frame.sample_rate_hz and channels are required",
                )
                return
            payload = bytes(af.payload)
            bytes_received += len(payload)
            shape = (af.codec, af.sample_rate_hz, af.channels)

            if target is None:
                # Lock the output target: config → env → first frame.
                codec = (config.target_codec if config is not None and config.target_codec else 0) or (
                    self._target_codec or af.codec
                )
                rate = (config.target_sample_rate_hz if config is not None and config.target_sample_rate_hz else 0) or (
                    self._target_rate or af.sample_rate_hz
                )
                if codec not in _WAV_WRITABLE:
                    message = (
                        f"codec {codec!r} not supported as a WAV container format — "
                        f"pick one of {sorted(_WAV_WRITABLE)}"
                    )
                    print(f"{log} target codec not supported by WAV writer | {message}", file=sys.stderr, flush=True)
                    await context.abort(grpc.StatusCode.UNIMPLEMENTED, message)
                    return
                target = (codec, rate, af.channels)
                if not planned_blob_uri:  # client skipped CreateSessionRequest
                    planned_blob_uri = _planned_uri(self._output_dir, call_uuid, recording_id)
                last_shape = shape
                print(
                    f"{log} recording started | target={_WAV_WRITABLE[codec]}/{rate}Hz/{af.channels}ch "
                    f"| first_frame={_codec_name(af.codec)}/{af.sample_rate_hz}Hz/{af.channels}ch",
                    file=sys.stderr, flush=True,
                )

            if shape != last_shape:
                codec_changes += 1
                print(
                    f"{log} codec change | {_codec_name(last_shape[0])}/{last_shape[1]}Hz/{last_shape[2]}ch "
                    f"-> {_codec_name(af.codec)}/{af.sample_rate_hz}Hz/{af.channels}ch",
                    file=sys.stderr, flush=True,
                )
                last_shape = shape

            bps_in = bytes_per_sample(af.codec)
            if bps_in:
                audio_ms_received += len(payload) * 1000.0 / (af.sample_rate_hz * af.channels * bps_in)

            if shape == target:
                fast_path_frames += 1
                bytes_written += len(payload)
            else:
                if not bps_in:
                    message = f"transcode failed: codec {af.codec} can't be decoded"
                    print(f"{log} transcode failed | {message}", file=sys.stderr, flush=True)
                    await context.abort(grpc.StatusCode.INTERNAL, message)
                    return
                transcoded_frames += 1
                samples = len(payload) // (bps_in * af.channels)
                out_samples = samples * target[1] // af.sample_rate_hz
                bytes_written += out_samples * target[2] * bytes_per_sample(target[0])
            hasher.update(payload)

        codec, rate = (target[0], target[1]) if target else (0, 0)
        print(
            f"{log} recording finished | close_reason=ok | frames={fast_path_frames + transcoded_frames} "
            f"(fast_path={fast_path_frames}, transcoded={transcoded_frames}) | codec_changes={codec_changes} "
            f"| bytes_received={bytes_received} | bytes_written={bytes_written} "
            f"| audio_ms_received={int(audio_ms_received)}",
            file=sys.stderr, flush=True,
        )
        yield pb.RecordResponse(
            complete=pb.RecordingComplete(
                recording_id=recording_id,
                blob_uri=planned_blob_uri,
                duration_ms=int(audio_ms_received),
                bytes=bytes_written,
                sha256=hasher.hexdigest(),
                codec=codec,
                sample_rate_hz=rate,
            ),
        )


async def _serve_async(port: int, output_dir: str, target_codec: str, target_rate: int) -> None:
    server = grpc.aio.server()
    pb_grpc.add_RecordingServicer_to_server(
        RecordingImpl(output_dir=output_dir, target_codec=target_codec, target_rate=target_rate), server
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
        f"Recording simulator listening on :{port} | "
        f"output_dir={output_dir} | target_codec={target_codec or 'first-frame'} | "
        f"target_rate={target_rate or 'first-frame'} | transport={tls_status}",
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
    print("Recording simulator stopped.", file=sys.stderr, flush=True)


def serve(port: int = 50051) -> None:
    # Same defaults as recorder-service (RECORDER_OUTPUT_DIR / _TARGET_CODEC / _TARGET_RATE).
    output_dir = os.environ.get("OUTPUT_DIR", "recordings")
    target_codec = os.environ.get("TARGET_CODEC", "").strip().lower()
    if target_codec and target_codec not in _CODEC_BY_WIRE_FORMAT:
        raise SystemExit(f"TARGET_CODEC must be one of {sorted(_CODEC_BY_WIRE_FORMAT)} (got {target_codec!r})")
    target_rate = int(os.environ.get("TARGET_RATE", "0"))
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_serve_async(port, output_dir, target_codec, target_rate))
    finally:
        loop.close()


if __name__ == "__main__":
    serve(int(os.environ.get("PORT", "50051")))
