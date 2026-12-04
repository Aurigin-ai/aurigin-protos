"""Codec arithmetic for ``aurigin.media.v1.AudioFrame`` payloads.

The integer codec values mirror the ``aurigin.media.v1.AudioCodec`` enum,
so callers pass ``frame.codec`` straight in. They are spelled out here
(instead of importing the generated stubs) to keep this package
standard-library only.
"""

from __future__ import annotations

import math
import sys
from array import array

# aurigin.media.v1.AudioCodec values.
UNSPECIFIED = 0
S16LE = 1
S16BE = 2
S24LE = 3
S32LE = 4
F32LE = 5
PCMU = 6
PCMA = 7
OPUS = 8

# Bytes per sample (per channel) for every codec whose duration can be
# derived from the payload size. OPUS is compressed, so it is absent:
# `bytes_per_sample(OPUS)` returns None and callers reject it, matching
# the real services' codec support.
BYTES_PER_SAMPLE: dict[int, int] = {
    S16LE: 2,
    S16BE: 2,
    S24LE: 3,
    S32LE: 4,
    F32LE: 4,
    PCMU: 1,
    PCMA: 1,
}


def bytes_per_sample(codec: int) -> int | None:
    """Bytes per sample per channel, or None for codecs without a fixed size."""
    return BYTES_PER_SAMPLE.get(codec)


def _bytes_per_second(codec: int, sample_rate_hz: int, channels: int) -> int:
    bps = bytes_per_sample(codec)
    if bps is None:
        raise ValueError(f"codec {codec} has no fixed bytes-per-sample (compressed or unspecified)")
    if sample_rate_hz <= 0 or channels <= 0:
        raise ValueError("sample_rate_hz and channels must be positive")
    return bps * sample_rate_hz * channels


def bytes_for_ms(ms: int, *, codec: int, sample_rate_hz: int, channels: int) -> int:
    """Payload bytes holding `ms` of audio, rounded down to a whole frame
    (one sample on every channel), so windows never split a sample."""
    frame = bytes_per_sample(codec) * channels  # type: ignore[operator]
    total = _bytes_per_second(codec, sample_rate_hz, channels) * ms // 1000
    return total - total % frame


def duration_ms(n_bytes: int, *, codec: int, sample_rate_hz: int, channels: int) -> int:
    """Duration of `n_bytes` of payload, in whole milliseconds (floor)."""
    return n_bytes * 1000 // _bytes_per_second(codec, sample_rate_hz, channels)


# ─── decoding (for silence / turn analysis) ─────────────────────────────


def _ulaw_to_linear(u: int) -> int:
    """G.711 μ-law byte → 16-bit linear sample."""
    u = ~u & 0xFF
    sign = u & 0x80
    exponent = (u >> 4) & 0x07
    mantissa = u & 0x0F
    sample = ((mantissa << 3) + 0x84) << exponent
    sample -= 0x84
    return -sample if sign else sample


def _alaw_to_linear(a: int) -> int:
    """G.711 A-law byte → 16-bit linear sample."""
    a ^= 0x55
    sign = a & 0x80
    exponent = (a >> 4) & 0x07
    mantissa = a & 0x0F
    if exponent == 0:
        sample = (mantissa << 4) + 8
    else:
        sample = ((mantissa << 4) + 0x108) << (exponent - 1)
    return sample if sign else -sample


_ULAW = [_ulaw_to_linear(i) / 32768.0 for i in range(256)]
_ALAW = [_alaw_to_linear(i) / 32768.0 for i in range(256)]
_LITTLE = sys.byteorder == "little"


def _typed(data: bytes, typecode: str, *, big_endian: bool) -> array:
    values = array(typecode)
    usable = len(data) - len(data) % values.itemsize
    values.frombytes(data[:usable])
    if big_endian == _LITTLE:  # wire order differs from host order
        values.byteswap()
    return values


def decode_mono(data: bytes, *, codec: int, channels: int) -> list[float] | None:
    """Decode a payload to mono float samples in [-1, 1] (channels
    averaged). Returns None for codecs this package can't decode (OPUS)."""
    if codec == S16LE or codec == S16BE:
        samples = [v / 32768.0 for v in _typed(data, "h", big_endian=codec == S16BE)]
    elif codec == S32LE:
        samples = [v / 2147483648.0 for v in _typed(data, "i", big_endian=False)]
    elif codec == F32LE:
        samples = [v if math.isfinite(v) else 0.0 for v in _typed(data, "f", big_endian=False)]
    elif codec == S24LE:
        usable = len(data) - len(data) % 3
        samples = [int.from_bytes(data[i : i + 3], "little", signed=True) / 8388608.0 for i in range(0, usable, 3)]
    elif codec == PCMU:
        samples = [_ULAW[b] for b in data]
    elif codec == PCMA:
        samples = [_ALAW[b] for b in data]
    else:
        return None
    if channels <= 1:
        return samples
    n = len(samples) // channels
    return [sum(samples[i * channels : (i + 1) * channels]) / channels for i in range(n)]


# ─── frame validation + normalisation, like aurigin-core's codec layer ──


class CodecUnimplementedError(ValueError):
    """A codec the wire reserves but the services don't decode (OPUS).
    The real services answer UNIMPLEMENTED; every other ValueError from
    :func:`validate_frame` is INVALID_ARGUMENT."""


def validate_frame(*, codec: int, sample_rate_hz: int, channels: int) -> None:
    """Reject a frame the way aurigin-core's decoder does (same messages)."""
    if channels < 1:
        raise ValueError(f"invalid channel count: {channels}")
    if sample_rate_hz <= 0:
        raise ValueError(f"invalid sample rate: {sample_rate_hz}")
    if codec == UNSPECIFIED:
        raise ValueError(
            "AUDIO_CODEC_UNSPECIFIED received on AudioFrame.codec — the field is "
            "required. Either the client forgot to set it or is using a pre-0.3.0 "
            "aurigin-protos build."
        )
    if codec == OPUS:
        raise CodecUnimplementedError(
            "AUDIO_CODEC_OPUS is reserved but decoder is not implemented — see "
            "docs/audioframe-rollout-plan.md §'OPUS handling'"
        )
    if codec not in BYTES_PER_SAMPLE:
        raise ValueError(f"unsupported audio codec: {codec}")


def to_pcm16_mono(
    data: bytes, *, codec: int, sample_rate_hz: int, channels: int, target_rate_hz: int
) -> bytes:
    """Decode, downmix to mono and resample (linear) to `target_rate_hz`,
    returning S16LE — the real services' decode → mono → resample step, so
    windows are cut on the same 16 kHz timeline whatever the client sends."""
    validate_frame(codec=codec, sample_rate_hz=sample_rate_hz, channels=channels)
    samples = decode_mono(data, codec=codec, channels=channels) or []
    if sample_rate_hz != target_rate_hz and samples:
        n_out = int(len(samples) * target_rate_hz / sample_rate_hz)
        step = sample_rate_hz / target_rate_hz
        last = len(samples) - 1
        out = []
        for i in range(n_out):
            pos = i * step
            j = int(pos)
            frac = pos - j
            a = samples[min(j, last)]
            b = samples[min(j + 1, last)]
            out.append(a + (b - a) * frac)
        samples = out
    pcm = array("h", (max(-32768, min(32767, int(round(v * 32767)))) for v in samples))
    if not _LITTLE:
        pcm.byteswap()
    return pcm.tobytes()
