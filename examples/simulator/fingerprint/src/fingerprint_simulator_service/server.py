"""Deterministic gRPC simulator for Fingerprint.ExtractFingerprint.

Buffers the client's AudioFrame stream into `WINDOW_MS`-long windows
(default 5000 ms — matches the WavLM fine-tune training config in
aurigin-fingerprint) and emits one `EmbeddingResult` per completed
window plus a terminal `FinalResult` at end-of-stream.

Embeddings are derived deterministically from the first 64 bytes of the
window payload: `sha256(payload[:64])` seeds a PRNG that fills a 768-d
float32 vector, L2-normalised. Same input → same embedding on any
machine, useful for:

- Smoke tests that assert on `fingerprint_code`.
- Golden-fixture diffs across releases.
- Client-side integration tests that exercise the full stream shape
  without needing a real GPU-backed backend.

Windows are paced by the audio received and the end-of-stream tail is
handled like the real aurigin-fingerprint (shared AudioWindower from
examples/simulator/_shared): a tail of at least MIN_ANALYSIS_MS gets one
last, shorter embedding; a shorter one is dropped / extended /
recomputed per TAIL_STRATEGY. FingerprintConfig overrides (tail_strategy,
min_analysis_duration_s) apply per session. Like the real service there
is no silence gating.

Zero scenarios, zero YAML, zero fault injection — deliberately minimal.
Add those systems if / when embedding-behaviour variation becomes a
real testing need.

Env vars:
    PORT               gRPC listen port                                (default 50051)
    WINDOW_MS          window length in ms (matches fingerprint-service) (default 5000)
    MIN_ANALYSIS_MS    shortest tail analysed on its own, in ms        (default 1000, = min_analysis_duration_s)
    TAIL_STRATEGY      drop | extend | recompute                        (default drop)
    EMBEDDING_DIM      dimensionality of the returned unit vectors    (default 768)
    MODEL_NAME         value echoed on CreateSessionResponse          (default "wavlm-sim")
    MODEL_VERSION      value echoed on CreateSessionResponse + FinalResult (default "0.0.0-sim")
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import signal
import struct
import sys
from pathlib import Path

import grpc
from aurigin.fingerprint.v1 import fingerprint_pb2 as pb
from aurigin.fingerprint.v1 import fingerprint_pb2_grpc as pb_grpc
from aurigin_simulator_common import AudioWindower, TailStrategy, bytes_per_sample

# Default paths resolve to the shared examples/ tree so the same certs
# used by the deepfake simulator are reused here without duplication.
# Walk from the package file:
#   fingerprint_simulator_service/server.py
#     → parents[0] = fingerprint_simulator_service/
#     → parents[1] = src/
#     → parents[2] = fingerprint/
#     → parents[3] = simulator/
#     → parents[4] = examples/
_EXAMPLES_DIR = Path(__file__).resolve().parents[4]
DEFAULT_TLS_DIR = _EXAMPLES_DIR / "certs"


def _synthetic_embedding(payload: bytes, dim: int) -> bytes:
    """Return `dim` × float32 little-endian bytes, L2-normalised.

    Deterministic: `sha256(payload[:64])` seeds a xorshift-style PRNG
    that fills a float32 array in [-1, +1], then we L2-normalise so the
    output is a unit vector (dot product == cosine similarity, matches
    the real WavLM fine-tune's output convention).

    Purely synthetic — the "embedding" carries no semantic content. The
    goal is deterministic bytes + correct shape + correct normalisation,
    so client-side code paths (base64 encoding, sha256 hashing, Qdrant
    insertion) exercise the exact same message shape they'd see against
    a real backend.
    """
    seed = int.from_bytes(hashlib.sha256(payload[:64]).digest()[:8], "little", signed=False)
    # Linear congruential-ish sequence — cheap, deterministic, sufficient
    # for producing distinct-looking vectors from distinct payloads. Not
    # cryptographic; the sha256 above provides the pseudo-randomness.
    values = [0.0] * dim
    x = seed or 0x9E3779B97F4A7C15  # golden-ratio constant, avoids zero-lock
    for i in range(dim):
        x = (x * 6364136223846793005 + 1442695040888963407) & 0xFFFFFFFFFFFFFFFF
        # Map to [-1, +1] with a bit-mask trick that keeps the value stable
        # across Python versions (no float parsing of hex).
        values[i] = ((x >> 11) & ((1 << 53) - 1)) / float(1 << 52) - 1.0
    norm = (sum(v * v for v in values)) ** 0.5 or 1.0
    unit = [v / norm for v in values]
    # struct.pack '<f' × dim → 4 bytes each, little-endian; matches the
    # canonical wire form documented in the proto.
    return struct.pack(f"<{dim}f", *unit)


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
    client cert acts as its own CA, matching the deepfake simulator's
    setup so both sims can share the same `examples/certs/` tree.
    """
    if os.environ.get("MTLS", "").lower() not in ("1", "true", "yes"):
        return None
    ca_path = Path(os.environ.get("TLS_CLIENT_CA", DEFAULT_TLS_DIR / "client.crt"))
    if ca_path.is_file():
        return ca_path.read_bytes()
    return None


class FingerprintImpl(pb_grpc.FingerprintServicer):
    def __init__(
        self,
        window_ms: int,
        embedding_dim: int,
        model_name: str,
        model_version: str,
        *,
        min_analysis_ms: int = 1000,
        tail_strategy: TailStrategy = TailStrategy.DROP,
    ) -> None:
        self._window_ms = window_ms
        self._embedding_dim = embedding_dim
        self._model_name = model_name
        self._model_version = model_version
        self._min_analysis_ms = min_analysis_ms
        self._tail_strategy = tail_strategy

    def _session_settings(self, req) -> tuple[int, TailStrategy, list[str]]:
        """(min_analysis_ms, tail_strategy, overrides) — env defaults, then FingerprintConfig."""
        min_ms, tail, overrides = self._min_analysis_ms, self._tail_strategy, []
        if req.HasField("config"):
            cfg = req.config
            fields = cfg.DESCRIPTOR.fields_by_name
            if "min_analysis_duration_s" in fields and cfg.HasField("min_analysis_duration_s"):
                if cfg.min_analysis_duration_s > 0:
                    min_ms = int(round(cfg.min_analysis_duration_s * 1000))
                    overrides.append("min_analysis_duration_s")
            if "tail_strategy" in fields and cfg.HasField("tail_strategy"):
                mapped = {1: TailStrategy.DROP, 2: TailStrategy.EXTEND, 3: TailStrategy.RECOMPUTE}.get(
                    int(cfg.tail_strategy)
                )
                if mapped is not None:
                    tail = mapped
                    overrides.append("tail_strategy")
        return min_ms, tail, overrides

    async def ExtractFingerprint(self, request_iterator, context):  # noqa: N802 - gRPC RPC name
        peer = context.peer() if context else "?"
        # Deterministic per-session id: sha256(peer + first-frame payload).
        # Kept short (sim-<8 hex>) matching the deepfake simulator's convention
        # so grep patterns work across both sims.
        session_id: str = ""
        embedding_count: int = 0
        min_ms, tail = self._min_analysis_ms, self._tail_strategy
        windower: AudioWindower | None = None

        def _embedding(window) -> pb.ExtractFingerprintResponse:
            embedding = _synthetic_embedding(window.data, self._embedding_dim)
            return pb.ExtractFingerprintResponse(
                embedding_result=pb.EmbeddingResult(
                    audio_offset_ms=window.offset_ms,
                    duration_ms=window.duration_ms,
                    embedding=embedding,
                    fingerprint_code=hashlib.sha256(embedding).hexdigest()[:16],
                    dim=self._embedding_dim,
                ),
            )

        async for req in request_iterator:
            kind = req.WhichOneof("request")

            if kind == "create_session_request":
                session_id = "sim-" + hashlib.sha256(peer.encode("utf-8", errors="replace")).hexdigest()[:8]
                # Log the inbound call before the runner starts so the operator
                # sees which session was accepted. Matches the deepfake sim's
                # [incoming] line for cross-sim grep parity.
                min_ms, tail, overrides = self._session_settings(req.create_session_request)
                print(f"[incoming] peer={peer} | fingerprint sim", file=sys.stderr, flush=True)
                print(
                    f"[{session_id}] start | window={self._window_ms}ms | min_tail={min_ms}ms | tail={tail.value}"
                    + (f" | overrides={','.join(overrides)}" if overrides else ""),
                    file=sys.stderr, flush=True,
                )
                yield pb.ExtractFingerprintResponse(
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
                    f"codec {af.codec} not supported by fingerprint simulator",
                )
                return
            if af.sample_rate_hz == 0 or af.channels == 0:
                await context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    "audio_frame.sample_rate_hz and channels are required",
                )
                return

            if windower is None:
                windower = AudioWindower(self._window_ms, min_analysis_ms=min_ms, tail_strategy=tail)
            try:
                # Every full window of audio received → one EmbeddingResult. A
                # single frame carrying several windows (offline scan) emits
                # several embeddings at once.
                windows = windower.feed(
                    af.payload, codec=af.codec, sample_rate_hz=af.sample_rate_hz, channels=af.channels
                )
            except ValueError as exc:  # audio format changed mid-stream
                await context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(exc))
                return
            for window in windows:
                yield _embedding(window)
                embedding_count += 1

        # Stream closed: tail per TAIL_STRATEGY, then the terminal FinalResult
        # with observability counters — no aggregate embedding / similarity /
        # verdict, matches the proto's design intent.
        for window in windower.flush() if windower is not None else []:
            yield _embedding(window)
            embedding_count += 1
        total_audio_ms = windower.total_ms if windower is not None else 0
        dropped_ms = windower.dropped_ms if windower is not None else 0
        yield pb.ExtractFingerprintResponse(
            final_result=pb.FinalResult(
                total_audio_ms=total_audio_ms,
                embedding_count=embedding_count,
                model_version=self._model_version,
            ),
        )
        print(
            f"[{session_id or 'sim-anon'}] end | total={total_audio_ms}ms | embeddings={embedding_count} "
            f"| tail_dropped={dropped_ms}ms",
            file=sys.stderr, flush=True,
        )


async def _serve_async(
    port: int,
    window_ms: int,
    embedding_dim: int,
    model_name: str,
    model_version: str,
    *,
    min_analysis_ms: int = 1000,
    tail_strategy: TailStrategy = TailStrategy.DROP,
) -> None:
    server = grpc.aio.server()
    pb_grpc.add_FingerprintServicer_to_server(
        FingerprintImpl(
            window_ms=window_ms,
            embedding_dim=embedding_dim,
            model_name=model_name,
            model_version=model_version,
            min_analysis_ms=min_analysis_ms,
            tail_strategy=tail_strategy,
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
        f"Fingerprint simulator listening on :{port} | "
        f"window_ms={window_ms} | min_analysis_ms={min_analysis_ms} | tail={tail_strategy.value} | "
        f"embedding_dim={embedding_dim} | "
        f"model={model_name}@{model_version} | transport={tls_status}",
        file=sys.stderr, flush=True,
    )

    # Same signal-handling shape as the deepfake simulator — see its
    # server.py for the full rationale (asyncio.run's own SIGINT handler
    # races loop.add_signal_handler and produces noisy shutdown tracebacks).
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
    print("Fingerprint simulator stopped.", file=sys.stderr, flush=True)


def serve(port: int = 50051) -> None:
    window_ms = int(os.environ.get("WINDOW_MS", "5000"))
    embedding_dim = int(os.environ.get("EMBEDDING_DIM", "768"))
    model_name = os.environ.get("MODEL_NAME", "wavlm-sim")
    model_version = os.environ.get("MODEL_VERSION", "0.0.0-sim")
    # Real aurigin-fingerprint defaults: min_analysis_duration_s=1.0, tail_strategy=drop.
    min_analysis_ms = int(os.environ.get("MIN_ANALYSIS_MS", "1000"))
    tail_strategy = TailStrategy.parse(os.environ.get("TAIL_STRATEGY", "drop"))
    # Same event-loop pattern as the deepfake simulator — see its server.py
    # for why we don't use asyncio.run().
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(
            _serve_async(
                port,
                window_ms,
                embedding_dim,
                model_name,
                model_version,
                min_analysis_ms=min_analysis_ms,
                tail_strategy=tail_strategy,
            )
        )
    finally:
        loop.close()


if __name__ == "__main__":
    serve(int(os.environ.get("PORT", "50051")))
