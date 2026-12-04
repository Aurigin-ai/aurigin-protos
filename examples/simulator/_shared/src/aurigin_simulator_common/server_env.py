"""Server settings shared by every simulator, named like the real services.

The real services (aurigin-deepfake, -fingerprint, -replay, -asr and the
platform-backend-services recorder / orchestrator, all built on
aurigin-core) read these env vars; the simulators read the same ones so a
service's `.env` can start its simulator:

  GRPC_PORT       gRPC listen port
  TLS_MODE        none | tls | mtls
  TLS_CERT        server certificate (PEM)
  TLS_KEY         server private key (PEM)
  TLS_CLIENT_CA   CA that client certificates must chain to (mtls)

Simulator convenience: with TLS_MODE unset, a simulator that allows it
(`auto_tls=True`) serves TLS when the example certificates exist and
plaintext otherwise, so `examples/` works out of the box with its committed
self-signed certs. Set TLS_MODE to get exactly the real service's behaviour
(the real default is `none`).

Simulator-only settings elsewhere use a `SIM_` prefix.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

TLS_MODES = ("none", "tls", "mtls")


def env_str(name: str, default: str = "") -> str:
    """An env var, stripped; `default` when unset or empty."""
    value = os.environ.get(name, "").strip()
    return value if value else default


def env_float(name: str, default: float) -> float:
    raw = env_str(name)
    try:
        return float(raw) if raw else default
    except ValueError:
        raise SystemExit(f"{name}={raw!r}: expected a number") from None


def env_int(name: str, default: int) -> int:
    raw = env_str(name)
    try:
        return int(raw) if raw else default
    except ValueError:
        raise SystemExit(f"{name}={raw!r}: expected an integer") from None


def env_bool(name: str, default: bool) -> bool:
    raw = env_str(name).lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    raise SystemExit(f"{name}={raw!r}: expected true or false")


def grpc_port(default: int = 50051) -> int:
    return env_int("GRPC_PORT", default)


@dataclass(frozen=True)
class ServerTLS:
    """Resolved TLS settings for a simulator's gRPC server."""

    mode: str  # none | tls | mtls
    cert: bytes | None = None
    key: bytes | None = None
    client_ca: bytes | None = None

    @property
    def label(self) -> str:
        return {"none": "plaintext", "tls": "TLS", "mtls": "mTLS"}[self.mode]


def server_tls(cert_dir: Path, *, auto_tls: bool = True) -> ServerTLS:
    """Read TLS_MODE / TLS_CERT / TLS_KEY / TLS_CLIENT_CA.

    `cert_dir` holds the example `server.crt`, `server.key` and `client.crt`
    used when TLS_CERT / TLS_KEY / TLS_CLIENT_CA are unset. Like the real
    services, an explicit `tls` / `mtls` with missing files fails at start-up.
    """
    cert_path = Path(env_str("TLS_CERT", str(cert_dir / "server.crt")))
    key_path = Path(env_str("TLS_KEY", str(cert_dir / "server.key")))
    ca_path = Path(env_str("TLS_CLIENT_CA", str(cert_dir / "client.crt")))
    mode = env_str("TLS_MODE").lower()
    if not mode:
        mode = "tls" if auto_tls and cert_path.is_file() and key_path.is_file() else "none"
    if mode not in TLS_MODES:
        raise SystemExit(f"TLS_MODE={mode!r}: use one of {', '.join(TLS_MODES)}")
    if mode == "none":
        return ServerTLS("none")
    missing = [str(p) for p in (cert_path, key_path) if not p.is_file()]
    if mode == "mtls" and not ca_path.is_file():
        missing.append(str(ca_path))
    if missing:
        raise SystemExit(f"TLS_MODE={mode}: missing {', '.join(missing)} (set TLS_CERT / TLS_KEY / TLS_CLIENT_CA)")
    return ServerTLS(
        mode,
        cert=cert_path.read_bytes(),
        key=key_path.read_bytes(),
        client_ca=ca_path.read_bytes() if mode == "mtls" else None,
    )


def grpc_server_credentials(tls: ServerTLS):
    """grpc.ServerCredentials for `tls`, or None for plaintext."""
    if tls.mode == "none":
        return None
    import grpc  # the shared package is stdlib-only; grpc comes from the simulator

    if tls.mode == "mtls":
        return grpc.ssl_server_credentials(
            [(tls.key, tls.cert)], root_certificates=tls.client_ca, require_client_auth=True
        )
    return grpc.ssl_server_credentials([(tls.key, tls.cert)])
