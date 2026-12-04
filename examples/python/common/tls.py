"""Shared TLS settings for the example clients — same names as the simulators.

    TLS_MODE         none | tls | mtls. Unset: TLS when the CA file exists
                     (examples/certs/server.crt by default), else plaintext.
    TLS_CA           CA that verifies the server       (default examples/certs/server.crt)
    TLS_CLIENT_CERT  client certificate for mtls        (default examples/certs/client.crt)
    TLS_CLIENT_KEY   client private key for mtls        (default examples/certs/client.key)

One `TLS_MODE=mtls` in the environment therefore configures a simulator
and a client alike. An explicit `tls` / `mtls` with a missing file stops
the client with a message naming it, like the simulators.
"""

from __future__ import annotations

import os
from pathlib import Path

import grpc

# Resolve relative to this file: examples/python/common/tls.py
# .parent → examples/python/common/   .parent → examples/python/
# .parent → examples/   / certs → examples/certs/ (committed self-signed certs)
_DEFAULT_TLS_DIR = Path(__file__).resolve().parent.parent.parent / "certs"
_MODES = ("none", "tls", "mtls")


def _path(name: str, default: str) -> Path:
    return Path(os.environ.get(name, "").strip() or (_DEFAULT_TLS_DIR / default))


def tls_mode() -> str:
    """The effective mode: TLS_MODE, or auto-detect from the CA file."""
    mode = os.environ.get("TLS_MODE", "").strip().lower()
    if not mode:
        return "tls" if _path("TLS_CA", "server.crt").is_file() else "none"
    if mode not in _MODES:
        raise SystemExit(f"TLS_MODE={mode!r}: use one of {', '.join(_MODES)}")
    return mode


def _read(name: str, default: str, mode: str) -> bytes:
    path = _path(name, default)
    if not path.is_file():
        raise SystemExit(f"TLS_MODE={mode}: {name} file {path} not found")
    return path.read_bytes()


def _channel_credentials() -> grpc.ChannelCredentials | None:
    mode = tls_mode()
    if mode == "none":
        return None
    ca = _read("TLS_CA", "server.crt", mode)
    if mode == "mtls":
        return grpc.ssl_channel_credentials(
            root_certificates=ca,
            private_key=_read("TLS_CLIENT_KEY", "client.key", mode),
            certificate_chain=_read("TLS_CLIENT_CERT", "client.crt", mode),
        )
    return grpc.ssl_channel_credentials(root_certificates=ca)


def make_aio_channel(target: str) -> grpc.aio.Channel:
    """Async channel (grpc.aio)."""
    creds = _channel_credentials()
    if creds is not None:
        return grpc.aio.secure_channel(target, creds)
    return grpc.aio.insecure_channel(target)


def make_sync_channel(target: str) -> grpc.Channel:
    """Sync channel (grpc.Channel) — for `client.py`'s blocking stub."""
    creds = _channel_credentials()
    if creds is not None:
        return grpc.secure_channel(target, creds)
    return grpc.insecure_channel(target)


def transport_label() -> str:
    """Short string for the start-of-run header line."""
    mode = tls_mode()
    if mode == "none":
        explicit = os.environ.get("TLS_MODE", "").strip()
        return "plaintext (TLS_MODE=none)" if explicit else "plaintext (no CA found; TLS_MODE unset)"
    return f"{'mTLS' if mode == 'mtls' else 'TLS'} (TLS_MODE={mode}, CA {_path('TLS_CA', 'server.crt')})"
