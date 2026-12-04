"""Energy-based silence measurement — a stand-in for Silero VAD.

The real aurigin-deepfake scores every analysis window with Silero VAD
and, when more than ``silence_threshold_pct`` (80 by default) of it is
silence, emits a ``silence`` result instead of running the model. The
simulators can't ship Silero (no torch, stdlib only), so they measure
silence by energy: the window is cut into 20 ms frames, and a frame is
silent when its RMS level is below ``floor_dbfs`` (−50 dBFS by default,
roughly a quiet room through a phone line). The result is the
percentage of silent frames, on the same 0–100 scale as the real VAD.

Good enough to tell "nobody is talking" (digital silence, line noise)
from speech; it does not distinguish speech from loud non-speech noise,
which Silero would.
"""

from __future__ import annotations

import math

from .codecs import decode_mono

DEFAULT_FRAME_MS = 20
DEFAULT_FLOOR_DBFS = -50.0


def frame_dbfs(samples: list[float]) -> float:
    """RMS level of float samples in dBFS (−inf for digital silence)."""
    if not samples:
        return -math.inf
    mean_square = sum(s * s for s in samples) / len(samples)
    return 10.0 * math.log10(mean_square) if mean_square > 0 else -math.inf


def silence_pct(
    data: bytes,
    *,
    codec: int,
    sample_rate_hz: int,
    channels: int,
    floor_dbfs: float = DEFAULT_FLOOR_DBFS,
    frame_ms: int = DEFAULT_FRAME_MS,
) -> float | None:
    """Percentage [0, 100] of `frame_ms` frames whose level is below
    `floor_dbfs`. Returns None when the codec can't be decoded (OPUS) and
    0.0 for an empty payload. A trailing partial frame counts as a frame."""
    samples = decode_mono(data, codec=codec, channels=channels)
    if samples is None:
        return None
    if not samples:
        return 0.0
    step = max(1, sample_rate_hz * frame_ms // 1000)
    frames = [samples[i : i + step] for i in range(0, len(samples), step)]
    silent = sum(1 for f in frames if frame_dbfs(f) < floor_dbfs)
    return 100.0 * silent / len(frames)
