"""Every example client takes the same audio flags, in Python and TypeScript.

Session-per-file clients: `--audio-file PATH` (one session) and
`--audio-dir DIR` (one session per *.wav). Single-file tools
(phone-call, phone-call-burst, scan-file): `--audio-file`, with their old
names kept as aliases. No server needed: a bad path must fail before any
connection is made, with a message naming the flag.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

EXAMPLES_DIR = Path(__file__).resolve().parent.parent  # examples/python
TS_DIR = EXAMPLES_DIR.parent / "typescript"
GEN_PY = EXAMPLES_DIR.parent.parent / "gen" / "py"

sys.path.insert(0, str(EXAMPLES_DIR))
from common import DEFAULT_AUDIO_DIR, resolve_wavs

SESSION_CLIENTS = [
    "client.py",
    "fingerprint_client.py",
    "replay_client.py",
    "asr_client.py",
    "recording_client.py",
    "orchestrator_client.py",
]
SINGLE_FILE_TOOLS = {"phone_call.py": "--audio", "phone_call_burst.py": "--audio", "scan_file.py": "--file"}
TS_SESSION_CLIENTS = ["client.ts", "fingerprint_client.ts", "replay_client.ts", "asr_client.ts", "orchestrator_client.ts"]
# A port nothing listens on: if a client got past flag handling it would
# fail with a connection error instead of the flag message.
DEAD_TARGET = "localhost:1"


def _env() -> dict[str, str]:
    env = {**os.environ, "TLS_CA": "/dev/null"}
    if GEN_PY.is_dir():
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(GEN_PY), env.get("PYTHONPATH", "")]))
    return env


def _run_py(script: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(EXAMPLES_DIR / script), *args],
        env=_env(), capture_output=True, text=True, timeout=30, check=False,
    )


# ─── resolve_wavs ────────────────────────────────────────────────────────────


def _wavs(directory: Path, *names: str) -> None:
    for name in names:
        (directory / name).write_bytes(b"")


def test_audio_file_wins_over_audio_dir(tmp_path):
    _wavs(tmp_path, "a.wav", "b.wav")
    assert resolve_wavs(tmp_path / "b.wav", tmp_path) == [(tmp_path / "b.wav").resolve()]


def test_audio_dir_lists_wavs_sorted(tmp_path):
    _wavs(tmp_path, "b.wav", "a.wav", "notes.txt")
    assert [p.name for p in resolve_wavs(None, tmp_path)] == ["a.wav", "b.wav"]


def test_empty_audio_dir_is_empty_not_an_error(tmp_path):
    assert resolve_wavs(None, tmp_path) == []


def test_default_is_examples_audio():
    assert DEFAULT_AUDIO_DIR == EXAMPLES_DIR.parent / "audio"


def test_missing_audio_file_is_an_error(tmp_path):
    with pytest.raises(SystemExit, match="--audio-file .*: no such file"):
        resolve_wavs(tmp_path / "nope.wav", None)


def test_missing_audio_dir_is_an_error(tmp_path):
    with pytest.raises(SystemExit, match="--audio-dir .*: not a directory"):
        resolve_wavs(None, tmp_path / "nope")


# ─── Python clients ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("script", SESSION_CLIENTS)
def test_python_session_client_has_both_flags(script):
    result = _run_py(script, "--help")
    assert result.returncode == 0, result.stderr
    assert "--audio-file" in result.stdout
    assert "--audio-dir" in result.stdout


@pytest.mark.parametrize("script", SESSION_CLIENTS)
@pytest.mark.parametrize(("flag", "message"), [("--audio-file", "no such file"), ("--audio-dir", "not a directory")])
def test_python_session_client_rejects_bad_path(script, flag, message, tmp_path):
    result = _run_py(script, "--target", DEAD_TARGET, flag, str(tmp_path / "nope"))
    assert result.returncode != 0
    assert f"{flag} " in result.stderr and message in result.stderr, result.stderr


@pytest.mark.parametrize(("script", "old_name"), sorted(SINGLE_FILE_TOOLS.items()))
def test_python_single_file_tool_names(script, old_name):
    result = _run_py(script, "--help")
    assert result.returncode == 0, result.stderr
    assert "--audio-file" in result.stdout
    assert old_name in result.stdout  # old name still accepted


# ─── TypeScript clients ──────────────────────────────────────────────────────

_tsx = TS_DIR / "node_modules" / ".bin" / "tsx"


@pytest.mark.skipif(not _tsx.exists() or shutil.which("node") is None, reason="TypeScript deps not installed (npm ci)")
@pytest.mark.parametrize("script", TS_SESSION_CLIENTS)
@pytest.mark.parametrize(("flag", "message"), [("--audio-file", "no such file"), ("--audio-dir", "not a directory")])
def test_ts_session_client_rejects_bad_path(script, flag, message, tmp_path):
    result = subprocess.run(
        [str(_tsx), script, "--target", DEAD_TARGET, flag, str(tmp_path / "nope")],
        cwd=TS_DIR, env={**os.environ, "TLS_CA": "/dev/null"}, capture_output=True, text=True, timeout=60, check=False,
    )
    assert result.returncode != 0
    assert f"{flag} " in result.stderr and message in result.stderr, result.stderr
