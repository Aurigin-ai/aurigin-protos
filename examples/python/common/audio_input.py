"""Which WAVs an example client streams: `--audio-file` / `--audio-dir`.

Every session-per-file client (client, fingerprint, replay, asr,
recording, orchestrator) takes the same two flags, in Python and
TypeScript (`typescript/common/audio_input.ts`):

  --audio-file PATH   stream this one WAV (one session); wins over --audio-dir
  --audio-dir DIR     stream every *.wav in DIR, sorted (one session each);
                      default examples/audio/

An empty result (no flag and no WAVs in examples/audio/) is not an error:
each client then falls back to its own synthetic silence session. A flag
pointing at something that doesn't exist is an error, so a typo doesn't
silently stream silence.

Single-file tools (phone-call, phone-call-burst, scan-file) also name
their input `--audio-file`; they don't take `--audio-dir`.
"""

from __future__ import annotations

import argparse
from pathlib import Path

DEFAULT_AUDIO_DIR = Path(__file__).resolve().parents[2] / "audio"  # examples/audio/


def add_audio_args(parser: argparse.ArgumentParser) -> None:
    """Add `--audio-file` and `--audio-dir` to a client's parser."""
    parser.add_argument(
        "--audio-file",
        default=None,
        metavar="PATH",
        help="Stream this WAV file (one session). Wins over --audio-dir.",
    )
    parser.add_argument(
        "--audio-dir",
        default=None,
        metavar="DIR",
        help="Stream every *.wav in DIR, one session each (default: examples/audio/)",
    )


def resolve_wavs(audio_file: str | Path | None = None, audio_dir: str | Path | None = None) -> list[Path]:
    """The WAVs to stream, in order. Empty when nothing was found by default."""
    if audio_file:
        path = Path(audio_file).expanduser().resolve()
        if not path.is_file():
            raise SystemExit(f"--audio-file {audio_file}: no such file")
        return [path]
    if audio_dir:
        directory = Path(audio_dir).expanduser().resolve()
        if not directory.is_dir():
            raise SystemExit(f"--audio-dir {audio_dir}: not a directory")
    else:
        directory = DEFAULT_AUDIO_DIR
    return sorted(directory.glob("*.wav")) if directory.is_dir() else []
