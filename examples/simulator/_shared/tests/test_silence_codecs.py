from __future__ import annotations

import struct

import pytest
from conftest import PCMU, S16LE, silence, tone

from aurigin_simulator_common import bytes_for_ms, decode_mono, duration_ms, silence_pct
from aurigin_simulator_common.codecs import F32LE, PCMA, S16BE, S24LE, S32LE


def test_silence_is_100_pct(s16):
    assert silence_pct(silence(1000), **s16) == 100.0


def test_tone_is_0_pct(s16):
    assert silence_pct(tone(1000), **s16) == 0.0


def test_half_and_half(s16):
    assert silence_pct(tone(500) + silence(500), **s16) == pytest.approx(50.0)


def test_quiet_noise_below_floor_is_silence(s16):
    # ~ -70 dBFS hiss is below the -50 dBFS floor.
    assert silence_pct(tone(1000, amplitude=0.0003), **s16) == 100.0


def test_opus_unmeasurable():
    assert silence_pct(b"\x00" * 100, codec=8, sample_rate_hz=48000, channels=1) is None


def test_empty_payload(s16):
    assert silence_pct(b"", **s16) == 0.0


@pytest.mark.parametrize(
    ("codec", "payload", "expected"),
    [
        (S16LE, struct.pack("<h", 16384), 0.5),
        (S16BE, struct.pack(">h", -16384), -0.5),
        (S24LE, (4194304).to_bytes(3, "little", signed=True), 0.5),
        (S32LE, struct.pack("<i", -1073741824), -0.5),
        (F32LE, struct.pack("<f", 0.25), 0.25),
    ],
)
def test_decode_linear_codecs(codec, payload, expected):
    assert decode_mono(payload, codec=codec, channels=1) == [pytest.approx(expected, abs=1e-6)]


def test_decode_g711_silence_codewords():
    # 0xFF (μ-law) and 0xD5 (A-law) are the zero-level codewords.
    assert decode_mono(b"\xff", codec=PCMU, channels=1) == [pytest.approx(0.0, abs=1e-3)]
    assert decode_mono(b"\xd5", codec=PCMA, channels=1) == [pytest.approx(0.0, abs=1e-3)]


def test_decode_stereo_averages_channels():
    payload = struct.pack("<hh", 16384, -16384)
    assert decode_mono(payload, codec=S16LE, channels=2) == [0.0]


def test_durations():
    assert bytes_for_ms(5000, codec=S16LE, sample_rate_hz=16000, channels=1) == 160000
    assert bytes_for_ms(20, codec=PCMU, sample_rate_hz=8000, channels=1) == 160
    assert duration_ms(160000, codec=S16LE, sample_rate_hz=16000, channels=1) == 5000
    with pytest.raises(ValueError):
        duration_ms(10, codec=8, sample_rate_hz=48000, channels=1)
