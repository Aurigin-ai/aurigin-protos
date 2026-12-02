"""Speech-turn cutting, ported from aurigin-core's ``TurnCutter``.

aurigin-asr doesn't transcribe fixed windows: it cuts the audio into
speech *turns* and transcribes each one. ``TurnSegmenter`` reproduces the
cutter's rules with the same defaults (aurigin-asr ``pause_ms=800``,
``max_turn_ms=10000``, ``min_speech_ms=300``, ``pre_roll_ms=200``):

- Audio is processed in 32 ms frames (Silero's 512 samples at 16 kHz).
  A frame is speech when its *speech probability* is >= 0.5.
- A turn opens at the first speech frame, including ``pre_roll_ms`` of
  audio before it (less at the very start of the stream).
- A turn closes after ``pause_ms`` of non-speech frames; that closing
  silence is part of the turn.
- A turn reaching ``max_turn_ms`` (pre-roll included) is cut at the
  frame with the lowest speech probability in its last ``cut_search_ms``
  (latest frame on a tie); the rest opens the next turn without pre-roll.
- A turn with less than ``min_speech_ms`` of speech frames is dropped.
- ``flush()`` closes the open turn by the same rules; a sub-frame
  remainder is ignored.

The one substitution: the real cutter asks Silero for the speech
probability, this one derives it from the frame's energy —
``0.5 + (level_dbfs - speech_floor_dbfs) / 20``, clamped to [0, 1] — so a
frame at ``speech_floor_dbfs`` (−40 dBFS by default) sits exactly on the
0.5 threshold, louder frames are speech, quieter ones are not. Loud
non-speech noise therefore counts as speech here, unlike with Silero.

Works at any sample rate (frames are 32 ms of audio, not 512 samples)
and any codec ``codecs.decode_mono`` understands. Results don't depend
on how the audio is split into packets.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .codecs import decode_mono
from .silence import frame_dbfs

FRAME_MS = 32
SPEECH_THRESHOLD = 0.5


@dataclass(frozen=True)
class Turn:
    """One closed speech turn, in ms from the stream's first sample."""

    start_ms: int
    end_ms: int  # exclusive
    speech_ms: int  # frames at/above the threshold

    @property
    def duration_ms(self) -> int:
        return self.end_ms - self.start_ms


@dataclass
class _OpenTurn:
    start_sample: int
    preroll_samples: int
    probs: list[float] = field(default_factory=list)


class TurnSegmenter:
    """Per-stream turn cutter. One instance per stream."""

    def __init__(
        self,
        *,
        pause_ms: int = 800,
        max_turn_ms: int = 10_000,
        min_speech_ms: int = 300,
        pre_roll_ms: int = 200,
        cut_search_ms: int = 1_500,
        speech_floor_dbfs: float = -40.0,
        threshold: float = SPEECH_THRESHOLD,
    ) -> None:
        if not 0.0 <= threshold <= 1.0:
            raise ValueError("threshold must be within [0, 1]")
        self.pause_ms = pause_ms
        self.max_turn_ms = max_turn_ms
        self.min_speech_ms = min_speech_ms
        self.pre_roll_ms = pre_roll_ms
        self.cut_search_ms = cut_search_ms
        self.speech_floor_dbfs = speech_floor_dbfs
        # Speech when probability >= threshold (aurigin-asr vad_threshold, 0.5).
        self.threshold = threshold
        self._format: tuple[int, int, int] | None = None
        self._rate = 0
        self._frame_samples = 0
        self._rest: list[float] = []
        self._pos = 0  # stream position (samples) of the next frame
        self._turn: _OpenTurn | None = None

    # ─── API ──────────────────────────────────────────────────────────

    def feed(self, payload: bytes, *, codec: int, sample_rate_hz: int, channels: int) -> list[Turn]:
        """Append one frame's payload; return the turns it closed."""
        fmt = (codec, sample_rate_hz, channels)
        if self._format is None:
            self._format = fmt
            self._rate = sample_rate_hz
            self._frame_samples = max(1, sample_rate_hz * FRAME_MS // 1000)
            ms = self._frame_samples * 1000 / sample_rate_hz
            self._pause_frames = math.ceil(self.pause_ms / ms)
            self._max_samples = self.max_turn_ms * sample_rate_hz // 1000
            self._min_speech_frames = math.ceil(self.min_speech_ms / ms)
            self._preroll_samples = self.pre_roll_ms * sample_rate_hz // 1000
            self._search_frames = max(1, round(self.cut_search_ms / ms))
        elif fmt != self._format:
            raise ValueError(f"audio format changed mid-stream: {self._format} -> {fmt}")
        samples = decode_mono(payload, codec=codec, channels=channels)
        if samples is None:
            raise ValueError(f"codec {codec} can't be decoded for turn cutting")
        buf = self._rest + samples
        n = len(buf) // self._frame_samples
        out: list[Turn] = []
        for i in range(n):
            out.extend(self._frame(buf[i * self._frame_samples : (i + 1) * self._frame_samples]))
        self._rest = buf[n * self._frame_samples :]
        return out

    def flush(self) -> list[Turn]:
        """End of stream: close the open turn (if it has enough speech)."""
        out = self._emit(self._turn) if self._turn is not None else []
        self._turn = None
        self._rest = []
        return out

    def probability(self, frame: list[float]) -> float:
        """Energy-derived speech probability of one frame, in [0, 1]."""
        level = frame_dbfs(frame)
        if level == -math.inf:
            return 0.0
        return min(1.0, max(0.0, 0.5 + (level - self.speech_floor_dbfs) / 20.0))

    # ─── internals ────────────────────────────────────────────────────

    def _frame(self, frame: list[float]) -> list[Turn]:
        p = self.probability(frame)
        out: list[Turn] = []
        if self._turn is None and p >= self.threshold:
            preroll = min(self._preroll_samples, self._pos)
            self._turn = _OpenTurn(start_sample=self._pos - preroll, preroll_samples=preroll)
        if self._turn is not None:
            t = self._turn
            t.probs.append(p)
            trailing = 0
            for q in reversed(t.probs):
                if q >= self.threshold:
                    break
                trailing += 1
            length = self._pos + self._frame_samples - t.start_sample
            if trailing >= self._pause_frames:
                out.extend(self._emit(t))
                self._turn = None
            elif length >= self._max_samples:
                out.extend(self._cut(t))
        self._pos += self._frame_samples
        return out

    def _cut(self, t: _OpenTurn) -> list[Turn]:
        start = max(0, len(t.probs) - self._search_frames)
        window = t.probs[start:]
        # Latest frame with the minimum probability wins on a tie.
        k = start + len(window) - 1 - min(range(len(window)), key=lambda i: window[::-1][i])
        first = _OpenTurn(start_sample=t.start_sample, preroll_samples=t.preroll_samples, probs=t.probs[: k + 1])
        next_start = t.start_sample + t.preroll_samples + (k + 1) * self._frame_samples
        self._turn = _OpenTurn(start_sample=next_start, preroll_samples=0, probs=t.probs[k + 1 :])
        return self._emit(first)

    def _emit(self, t: _OpenTurn) -> list[Turn]:
        speech_frames = sum(1 for q in t.probs if q >= self.threshold)
        if speech_frames < self._min_speech_frames:
            return []
        end_sample = t.start_sample + t.preroll_samples + len(t.probs) * self._frame_samples
        return [
            Turn(
                start_ms=t.start_sample * 1000 // self._rate,
                end_ms=end_sample * 1000 // self._rate,
                speech_ms=speech_frames * self._frame_samples * 1000 // self._rate,
            )
        ]
