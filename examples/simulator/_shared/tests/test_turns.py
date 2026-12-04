"""TurnSegmenter mirrors aurigin-core TurnCutter's rules (energy in place of Silero)."""

from __future__ import annotations

from conftest import silence, tone

from aurigin_simulator_common import TurnSegmenter


def _run(seg: TurnSegmenter, payload: bytes, fmt: dict, *, chunk_ms: int = 20) -> list:
    step = 16000 * 2 * chunk_ms // 1000
    out = []
    for i in range(0, len(payload), step):
        out.extend(seg.feed(payload[i : i + step], **fmt))
    return out + seg.flush()


def test_silence_produces_no_turns(s16):
    assert _run(TurnSegmenter(), silence(5000), s16) == []


def test_two_utterances_two_turns_with_preroll_and_pause(s16):
    audio = silence(1000) + tone(1000) + silence(1500) + tone(1000) + silence(1500)
    turns = _run(TurnSegmenter(), audio, s16)
    assert len(turns) == 2
    first, second = turns
    # Opens ~pre_roll (200 ms) before speech starts at 1000 ms.
    assert 780 <= first.start_ms <= 832
    # Closes after ~800 ms of trailing silence (closing silence included).
    assert 2780 <= first.end_ms <= 2900
    assert 950 <= first.speech_ms <= 1050
    assert 3280 <= second.start_ms <= 3332


def test_short_blip_below_min_speech_is_dropped(s16):
    audio = silence(500) + tone(150) + silence(1500)
    assert _run(TurnSegmenter(), audio, s16) == []


def test_long_speech_is_cut_at_max_turn(s16):
    turns = _run(TurnSegmenter(), tone(12000) + silence(1500), s16)
    assert len(turns) == 2
    assert turns[0].start_ms == 0
    # A steady tone scores every frame the same, so the quietest-frame search
    # ties and (like aurigin-core) the latest frame wins: the cut lands on the
    # first 32 ms frame boundary at/after max_turn_ms (10016 ms).
    assert 10_000 <= turns[0].duration_ms < 10_000 + 32
    assert turns[1].start_ms == turns[0].end_ms  # next turn opens right after the cut


def test_flush_closes_open_turn(s16):
    turns = _run(TurnSegmenter(), silence(300) + tone(1000), s16)
    assert len(turns) == 1 and turns[0].end_ms >= 1280


def test_threshold_decides_what_counts_as_speech(s16):
    # ~-36 dBFS: probability 0.5 + (-36 + 40) / 20 = 0.7.
    quiet = silence(500) + tone(1000, amplitude=0.022) + silence(1500)
    assert len(_run(TurnSegmenter(), quiet, s16)) == 1
    assert _run(TurnSegmenter(threshold=0.8), quiet, s16) == []


def test_packetization_does_not_change_turns(s16):
    audio = silence(700) + tone(900) + silence(1200) + tone(600) + silence(1000)
    a = _run(TurnSegmenter(), audio, s16, chunk_ms=20)
    seg = TurnSegmenter()
    b = seg.feed(audio, **s16) + seg.flush()
    assert a == b and len(a) == 2
