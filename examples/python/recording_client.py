"""Minimal Recording gRPC client using the generated aurigin-protos package.

Opens one Recording.Record session per *.wav in `examples/audio/` and
streams its PCM through, then half-closes and prints the terminal
RecordingComplete. Falls back to 3 s of silence as a connectivity
smoke-test when no WAVs are present (still exercises the full open +
stream + half-close round-trip).

Output (one block per session):

    === test_call.wav ===
    SESSION  | recording_id=rec-… | planned_uri=file://recordings/<ts>_<call>_rec-….wav
    COMPLETE | recording_id=rec-… | uri=file://… (= planned)
             | duration=1.00 s | bytes=16000 | format=S16LE 8000 Hz
             | sha256=<64 hex>
    ERROR    | code=UNIMPLEMENTED | detail='…'          (on a gRPC error)

CLI:
    python recording_client.py [--target HOST:PORT] [--audio-dir DIR | --audio FILE]
                               [--call-uuid ID] [--target-codec s16le|mulaw|f32le]
                               [--target-rate HZ]

--call-uuid is sent as `x-call-uuid` metadata (the orchestrator does the
same; the recorder uses it in the file name). --target-codec /
--target-rate fill RecordingConfig, which the recorder honours over its
"lock on the first frame" default.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import grpc

from aurigin.media.v1 import audio_frame_pb2 as af_pb
from aurigin.recording.v1 import recording_pb2 as pb
from aurigin.recording.v1 import recording_pb2_grpc as pb_grpc

from common import WavData, make_sync_channel, read_wav, transport_label

DEFAULT_RATE = 16000
CHANNELS = 1
CHUNK_MS = 500
# 3 s of silence at 16 kHz — enough to exercise the open + stream +
# half-close path in CI without any WAV fixtures present.
SILENCE_CHUNKS = 6


_TARGET_CODECS = {
    "s16le": af_pb.AUDIO_CODEC_S16LE,
    "mulaw": af_pb.AUDIO_CODEC_PCMU,
    "f32le": af_pb.AUDIO_CODEC_F32LE,
}


def _create_request(config: pb.RecordingConfig | None) -> pb.RecordRequest:
    create = pb.CreateSessionRequest(config=config) if config is not None else pb.CreateSessionRequest()
    return pb.RecordRequest(create_session_request=create)


def _codec_name(codec: int) -> str:
    """`AUDIO_CODEC_S16LE` → `S16LE`; 0 (no audio) → `-`."""
    if not codec:
        return "-"
    try:
        return af_pb.AudioCodec.Name(codec).removeprefix("AUDIO_CODEC_")
    except ValueError:
        return str(codec)


def _silent_session_iter(config: pb.RecordingConfig | None = None):
    """Fallback iterator: CreateSession + 6 × 500 ms of silence at 16 kHz."""
    yield _create_request(config)
    pts_ns = 0
    for _ in range(SILENCE_CHUNKS):
        samples = int(DEFAULT_RATE * CHUNK_MS / 1000)
        chunk = b"\x00\x00" * samples * CHANNELS
        yield pb.RecordRequest(
            audio_frame=af_pb.AudioFrame(
                codec=af_pb.AUDIO_CODEC_S16LE,
                sample_rate_hz=DEFAULT_RATE,
                channels=CHANNELS,
                payload=chunk,
                pts_ns=pts_ns,
            ),
        )
        pts_ns += CHUNK_MS * 1_000_000


def _wav_session_iter(wav: WavData, config: pb.RecordingConfig | None = None):
    """Stream a WAV file as CreateSession + AudioFrame chunks."""
    bytes_per_chunk = int(wav.rate * CHUNK_MS / 1000) * wav.bytes_per_sample

    yield _create_request(config)

    pts_ns = 0
    for start in range(0, len(wav.samples), bytes_per_chunk):
        chunk = wav.samples[start : start + bytes_per_chunk]
        if not chunk:
            break
        actual_frames = len(chunk) // wav.bytes_per_sample
        yield pb.RecordRequest(
            audio_frame=af_pb.AudioFrame(
                codec=wav.audio_codec,
                sample_rate_hz=wav.rate,
                channels=wav.channels,
                payload=chunk,
                pts_ns=pts_ns,
            ),
        )
        pts_ns += int(actual_frames / wav.rate * 1e9)


def _run_session(stub, request_iter, label: str, metadata=None) -> None:
    print(f"\n=== {label} ===")
    planned = ""
    try:
        for response in stub.Record(request_iter, metadata=metadata):
            kind = response.WhichOneof("response")
            if kind == "create_session_response":
                r = response.create_session_response
                planned = r.planned_blob_uri
                print(f"SESSION  | recording_id={r.recording_id} | planned_uri={r.planned_blob_uri}")
            elif kind == "progress":
                # Reserved on the proto; the recorder doesn't send it today.
                p = response.progress
                print(f"PROGRESS | bytes_written={p.bytes_written} | duration={p.duration_ms / 1000:.2f} s")
            elif kind == "complete":
                c = response.complete
                where = "(= planned)" if c.blob_uri == planned else f"(moved from {planned or 'n/a'})"
                rate = f"{c.sample_rate_hz} Hz" if c.sample_rate_hz else "-"
                print(f"COMPLETE | recording_id={c.recording_id} | uri={c.blob_uri} {where}")
                print(
                    f"         | duration={c.duration_ms / 1000:.2f} s | bytes={c.bytes} "
                    f"| format={_codec_name(c.codec)} {rate}"
                )
                print(f"         | sha256={c.sha256}")
    except grpc.RpcError as exc:
        print(f"ERROR    | code={exc.code().name} | detail={exc.details()!r}")


def main(
    target: str = "localhost:50051",
    audio_dir: str | Path | None = None,
    *,
    audio: str | Path | None = None,
    call_uuid: str = "",
    target_codec: str = "",
    target_rate: int = 0,
) -> None:
    if audio:
        wavs = [Path(audio).resolve()]
    else:
        audio_dir = (
            Path(audio_dir).resolve()
            if audio_dir
            else Path(__file__).resolve().parent.parent / "audio"
        )
        wavs = sorted(audio_dir.glob("*.wav")) if audio_dir.is_dir() else []

    config = None
    if target_codec or target_rate:
        config = pb.RecordingConfig()
        if target_codec:
            config.target_codec = _TARGET_CODECS[target_codec]
        if target_rate:
            config.target_sample_rate_hz = target_rate
    metadata = [("x-call-uuid", call_uuid)] if call_uuid else None

    print(f"# transport={transport_label()}")

    with make_sync_channel(target) as channel:
        stub = pb_grpc.RecordingStub(channel)
        if not wavs:
            _run_session(
                stub,
                _silent_session_iter(config),
                "silence (3 s @ 16 kHz)",
                metadata,
            )
            return
        for path in wavs:
            # Pre-validate before opening the stream — a read_wav
            # exception inside the request generator after the call
            # has started surfaces as an opaque StatusCode.UNKNOWN
            # from gRPC. Catching here gives a clean skip line and
            # keeps the dir scan going.
            try:
                wav = read_wav(path)
            except ValueError as exc:
                print(f"\n=== {path.name} ===\nSKIPPED: {exc}")
                continue
            _run_session(stub, _wav_session_iter(wav, config), path.name, metadata)


def cli() -> None:
    """Entry-point wrapper that parses CLI args, then calls main().

    `uv run recording-client` (per pyproject.toml [project.scripts])
    lands here, NOT in `main()` — without this wrapper the entry-point
    shim would call `main()` with no args and silently ignore every
    flag on the command line. `python recording_client.py` also lands
    here via __main__ below.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n", maxsplit=1)[0])
    parser.add_argument(
        "--target",
        default="localhost:50051",
        help="gRPC server host:port (default: localhost:50051)",
    )
    parser.add_argument(
        "--audio-dir",
        default=None,
        help="Directory to scan for *.wav (default: examples/audio/)",
    )
    parser.add_argument("--audio", default=None, help="Record just this WAV file (overrides --audio-dir)")
    parser.add_argument(
        "--call-uuid",
        default="",
        help="Sent as x-call-uuid metadata, like the orchestrator; the recorder names the file after it",
    )
    parser.add_argument(
        "--target-codec",
        choices=sorted(_TARGET_CODECS),
        default="",
        help="RecordingConfig.target_codec (default: recorder locks on the first frame's codec)",
    )
    parser.add_argument(
        "--target-rate",
        type=int,
        default=0,
        help="RecordingConfig.target_sample_rate_hz (default: recorder locks on the first frame's rate)",
    )
    args = parser.parse_args()
    main(
        args.target,
        args.audio_dir,
        audio=args.audio,
        call_uuid=args.call_uuid,
        target_codec=args.target_codec,
        target_rate=args.target_rate,
    )


if __name__ == "__main__":
    cli()
