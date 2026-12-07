from __future__ import annotations

import math
import struct

import pytest

S16LE = 1
PCMU = 6


def tone(ms: int, *, rate: int = 16000, amplitude: float = 0.3, freq: float = 440.0) -> bytes:
    """S16LE mono sine tone."""
    n = rate * ms // 1000
    return b"".join(
        struct.pack("<h", int(amplitude * 32767 * math.sin(2 * math.pi * freq * i / rate))) for i in range(n)
    )


def silence(ms: int, *, rate: int = 16000) -> bytes:
    """S16LE mono digital silence."""
    return b"\x00\x00" * (rate * ms // 1000)


@pytest.fixture
def s16() -> dict:
    return {"codec": S16LE, "sample_rate_hz": 16000, "channels": 1}
