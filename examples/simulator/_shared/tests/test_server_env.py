"""GRPC_PORT / TLS_MODE handling shared by the simulators."""

from __future__ import annotations

import pytest

from aurigin_simulator_common import env_bool, env_float, grpc_port, server_tls

_VARS = ("GRPC_PORT", "TLS_MODE", "TLS_CERT", "TLS_KEY", "TLS_CLIENT_CA", "X")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in _VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def certs(tmp_path):
    for name in ("server.crt", "server.key", "client.crt"):
        (tmp_path / name).write_bytes(name.encode())
    return tmp_path


def test_grpc_port(monkeypatch):
    assert grpc_port(50053) == 50053
    monkeypatch.setenv("GRPC_PORT", "6000")
    assert grpc_port(50053) == 6000


def test_auto_tls_when_example_certs_exist(certs):
    assert server_tls(certs).mode == "tls"
    assert server_tls(certs, auto_tls=False).mode == "none"


def test_auto_plaintext_without_certs(tmp_path):
    assert server_tls(tmp_path).mode == "none"


def test_explicit_none_wins_over_certs(monkeypatch, certs):
    monkeypatch.setenv("TLS_MODE", "none")
    assert server_tls(certs).mode == "none"


def test_mtls_reads_client_ca(monkeypatch, certs):
    monkeypatch.setenv("TLS_MODE", "mtls")
    tls = server_tls(certs)
    assert (tls.mode, tls.client_ca) == ("mtls", b"client.crt")


def test_explicit_tls_with_missing_files_fails(monkeypatch, tmp_path):
    monkeypatch.setenv("TLS_MODE", "tls")
    with pytest.raises(SystemExit, match="TLS_MODE=tls: missing"):
        server_tls(tmp_path)


def test_unknown_mode_fails(monkeypatch, certs):
    monkeypatch.setenv("TLS_MODE", "on")
    with pytest.raises(SystemExit, match="TLS_MODE='on'"):
        server_tls(certs)


def test_typed_readers(monkeypatch):
    assert env_bool("X", True) is True
    monkeypatch.setenv("X", "false")
    assert env_bool("X", True) is False
    monkeypatch.setenv("X", "2.5")
    assert env_float("X", 1.0) == 2.5
    monkeypatch.setenv("X", "abc")
    with pytest.raises(SystemExit, match="X='abc'"):
        env_float("X", 1.0)
