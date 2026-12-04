"""AudioWindower mirrors aurigin-deepfake's windowing + `_flush_tail`.

The 10.001 s / 5 s / 1 s case is the same clip the bundled
`tail_dropped_below_min`, `tail_extended_full_coverage` and
`tail_recomputed_full_coverage` scenarios script.
"""

from __future__ import annotations

import pytest
from conftest import PCMU, S16LE, silence

from aurigin_simulator_common import CodecUnimplementedError, AudioWindower, TailStrategy


def _run(w: AudioWindower, payload: bytes, fmt: dict, *, chunk_ms: int = 20) -> list:
    step = 16000 * 2 * chunk_ms // 1000
    out = []
    for i in range(0, len(payload), step):
        out.extend(w.feed(payload[i : i + step], **fmt))
    return out + w.flush()


def _shape(windows) -> list[tuple[int, int, bool]]:
    return [(w.offset_ms, w.duration_ms, w.tail) for w in windows]


# 10.001 s at 16 kHz S16LE = 160016 samples.
CLIP_10001 = b"\x01\x00" * 160016


def test_drop_tail_below_min_is_dropped(s16):
    w = AudioWindower(5000, min_analysis_ms=1000, tail_strategy="drop")
    assert _shape(_run(w, CLIP_10001, s16)) == [(0, 5000, False), (5000, 5000, False)]
    assert w.dropped_ms == 1
    assert w.total_ms == 10001


def test_extend_folds_tail_into_last_window(s16):
    w = AudioWindower(5000, min_analysis_ms=1000, tail_strategy="extend")
    out = _run(w, CLIP_10001, s16)
    assert _shape(out) == [(0, 5000, False), (5000, 5001, True)]
    assert len(out[-1].data) == len(CLIP_10001) - 5000 * 32


def test_recompute_slides_last_window_back(s16):
    w = AudioWindower(5000, min_analysis_ms=1000, tail_strategy="recompute")
    out = _run(w, CLIP_10001, s16)
    assert _shape(out) == [(0, 5000, False), (5001, 5000, True)]
    assert out[-1].data == CLIP_10001[-5000 * 32 :]


@pytest.mark.parametrize("strategy", list(TailStrategy))
def test_tail_at_least_min_is_its_own_window(s16, strategy):
    w = AudioWindower(5000, min_analysis_ms=1000, tail_strategy=strategy)
    out = _run(w, silence(12000), s16)
    assert _shape(out) == [(0, 5000, False), (5000, 5000, False), (10000, 2000, True)]


def test_paced_by_audio_not_time(s16):
    w = AudioWindower(5000)
    assert w.feed(silence(4999), **s16) == []
    assert _shape(w.feed(silence(1), **s16)) == [(0, 5000, False)]
    assert w.flush() == []


def test_no_audio_no_windows():
    w = AudioWindower(5000)
    assert w.flush() == []
    assert w.total_ms == 0


def test_one_large_frame_equals_many_small(s16):
    payload = silence(17000)
    small = _run(AudioWindower(3000, min_analysis_ms=3000), payload, s16, chunk_ms=20)
    big_w = AudioWindower(3000, min_analysis_ms=3000)
    big = big_w.feed(payload, **s16) + big_w.flush()
    assert _shape(small) == _shape(big) == [(i * 3000, 3000, False) for i in range(5)]


def test_pcmu_8k_durations():
    fmt = {"codec": PCMU, "sample_rate_hz": 8000, "channels": 1}
    w = AudioWindower(3000, min_analysis_ms=1000)
    out = w.feed(b"\xff" * 8000 * 7, **fmt) + w.flush()
    assert _shape(out) == [(0, 3000, False), (3000, 3000, False), (6000, 1000, True)]


def test_stereo_window_bytes(s16):
    fmt = dict(s16, channels=2)
    w = AudioWindower(1000)
    [win] = w.feed(b"\x00" * 16000 * 2 * 2, **fmt)
    assert len(win.data) == 64000 and win.duration_ms == 1000


def test_format_change_rejected(s16):
    w = AudioWindower(5000)
    w.feed(silence(10), **s16)
    with pytest.raises(ValueError, match="format changed"):
        w.feed(silence(10), codec=S16LE, sample_rate_hz=8000, channels=1)


def test_opus_rejected_as_unimplemented():
    with pytest.raises(CodecUnimplementedError, match="AUDIO_CODEC_OPUS is reserved"):
        AudioWindower(5000).feed(b"\x00" * 10, codec=8, sample_rate_hz=48000, channels=1)


@pytest.mark.parametrize(
    ("codec", "rate", "channels", "message"),
    [(0, 16000, 1, "AUDIO_CODEC_UNSPECIFIED"), (S16LE, 0, 1, "invalid sample rate"), (S16LE, 16000, 0, "invalid channel count")],
)
def test_invalid_frames_rejected(codec, rate, channels, message):
    with pytest.raises(ValueError, match=message) as exc:
        AudioWindower(5000).feed(b"\x00" * 10, codec=codec, sample_rate_hz=rate, channels=channels)
    assert not isinstance(exc.value, CodecUnimplementedError)


def test_resample_to_accepts_format_changes():
    """Like the real services: every frame becomes 16 kHz mono, so switching
    codec / rate / channels mid-stream keeps one timeline."""
    w = AudioWindower(1000, resample_to=16000)
    assert w.feed(silence(500), codec=S16LE, sample_rate_hz=16000, channels=1) == []
    ulaw_8k = bytes([0xFF]) * 4000  # 500 ms of PCMU silence at 8 kHz
    [window] = w.feed(ulaw_8k, codec=6, sample_rate_hz=8000, channels=1)
    assert (window.offset_ms, window.duration_ms) == (0, 1000)
    assert w.format == (S16LE, 16000, 1)
    assert w.total_ms == 1000


def test_bad_strategy_rejected():
    with pytest.raises(ValueError, match="tail_strategy"):
        AudioWindower(5000, tail_strategy="stretch")
