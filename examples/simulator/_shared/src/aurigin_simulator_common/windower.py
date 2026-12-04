"""Audio-paced fixed windows with aurigin-deepfake's end-of-stream rules.

The real analysers (aurigin-deepfake, -fingerprint, -replay) buffer the
audio they receive and analyse it in fixed windows (5 s, 5 s and 3 s by
default). A window is produced only once that much audio has arrived, so
results are paced by the audio, not by the clock: no audio, no results.

At end of stream, whatever is left over (the *tail*) is handled per
``tail_strategy``, mirroring aurigin-deepfake's ``_flush_tail``:

- ``drop`` (the real services' default): a tail of at least
  ``min_analysis_ms`` becomes one last, shorter window; a shorter tail is
  dropped.
- ``extend``: a tail shorter than ``min_analysis_ms`` is folded into the
  last full window, which is emitted at its original offset with
  ``duration = window + tail`` (total coverage, no overlap).
- ``recompute``: a tail shorter than ``min_analysis_ms`` makes the last
  window slide back to end-of-stream: it keeps exactly ``window_ms`` of
  audio, at offset ``total - window_ms`` (overlaps the previous window).

Under ``extend`` / ``recompute`` the newest full window is held back until
the next one completes (the real service's ``defer_main``), because only
then is it known not to be the last one. A tail of at least
``min_analysis_ms`` is handled the same under every strategy: the held
window is emitted unchanged, then the tail as its own window.

Durations and offsets are in milliseconds of audio received. The audio
format is pinned by the first frame (codec, sample rate, channels), like
the simulators did before; a later frame in a different format raises.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .codecs import S16LE, bytes_for_ms, duration_ms, to_pcm16_mono, validate_frame


class TailStrategy(str, Enum):
    DROP = "drop"
    EXTEND = "extend"
    RECOMPUTE = "recompute"

    @classmethod
    def parse(cls, value: str | TailStrategy) -> TailStrategy:
        if isinstance(value, cls):
            return value
        try:
            # Not str(value): on Python < 3.11, str() of a str-mixin enum is
            # "TailStrategy.DROP", not "drop".
            return cls(value.strip().lower())
        except ValueError:
            allowed = ", ".join(s.value for s in cls)
            raise ValueError(f"tail_strategy must be one of: {allowed} (got {value!r})") from None


@dataclass(frozen=True)
class Window:
    """One analysis window, in milliseconds of audio received."""

    offset_ms: int
    duration_ms: int
    data: bytes  # raw payload bytes, codec unchanged
    tail: bool = False  # produced by end-of-stream handling


class AudioWindower:
    """Feed audio frames in, get fixed analysis windows out.

    ::

        w = AudioWindower(5000, min_analysis_ms=1000, tail_strategy="drop")
        for frame in frames:
            for window in w.feed(frame.payload, codec=frame.codec,
                                 sample_rate_hz=frame.sample_rate_hz,
                                 channels=frame.channels):
                analyse(window)
        for window in w.flush():
            analyse(window)
    """

    def __init__(
        self,
        window_ms: int,
        *,
        min_analysis_ms: int = 1000,
        tail_strategy: TailStrategy | str = TailStrategy.DROP,
        resample_to: int | None = None,
    ) -> None:
        """`resample_to` (e.g. 16000): decode every frame to mono S16LE at
        that rate first, like the real services. Codec / rate / channel
        changes mid-stream are then fine and windows sit on one timeline.
        Without it the first frame pins the format and a change is an error."""
        if window_ms <= 0:
            raise ValueError("window_ms must be positive")
        if min_analysis_ms < 0:
            raise ValueError("min_analysis_ms must be >= 0")
        self.window_ms = window_ms
        self.min_analysis_ms = min_analysis_ms
        self.tail_strategy = TailStrategy.parse(tail_strategy)
        self.resample_to = resample_to
        self._defer = self.tail_strategy in (TailStrategy.EXTEND, TailStrategy.RECOMPUTE)
        self._format: tuple[int, int, int] | None = None  # (codec, rate, channels)
        self._window_bytes = 0
        self._buf = bytearray()
        self._consumed_bytes = 0  # bytes already cut into windows
        self._received_bytes = 0
        self._pending: Window | None = None
        self.dropped_ms = 0  # tail audio discarded by flush()

    # ─── properties ───────────────────────────────────────────────────

    @property
    def format(self) -> tuple[int, int, int] | None:
        """(codec, sample_rate_hz, channels) pinned by the first frame."""
        return self._format

    @property
    def total_ms(self) -> int:
        """Audio received so far, in milliseconds."""
        return self._ms(self._received_bytes)

    # ─── API ──────────────────────────────────────────────────────────

    def feed(self, payload: bytes, *, codec: int, sample_rate_hz: int, channels: int) -> list[Window]:
        """Buffer one frame's payload; return every window completed so far.

        Raises :class:`CodecUnimplementedError` for OPUS and ValueError for
        any other invalid frame (same messages as the real services)."""
        if self.resample_to:
            payload = to_pcm16_mono(
                payload, codec=codec, sample_rate_hz=sample_rate_hz, channels=channels,
                target_rate_hz=self.resample_to,
            )
            codec, sample_rate_hz, channels = S16LE, self.resample_to, 1
        fmt = (codec, sample_rate_hz, channels)
        if self._format is None:
            validate_frame(codec=codec, sample_rate_hz=sample_rate_hz, channels=channels)
            self._format = fmt
            self._window_bytes = bytes_for_ms(
                self.window_ms, codec=codec, sample_rate_hz=sample_rate_hz, channels=channels
            )
            if self._window_bytes <= 0:
                raise ValueError("window_ms is shorter than one sample at this rate")
        elif fmt != self._format:
            raise ValueError(f"audio format changed mid-stream: {self._format} -> {fmt}")

        self._buf.extend(payload)
        self._received_bytes += len(payload)
        out: list[Window] = []
        while len(self._buf) >= self._window_bytes:
            chunk = bytes(self._buf[: self._window_bytes])
            del self._buf[: self._window_bytes]
            window = Window(offset_ms=self._ms(self._consumed_bytes), duration_ms=self.window_ms, data=chunk)
            self._consumed_bytes += len(chunk)
            if self._defer:
                if self._pending is not None:
                    out.append(self._pending)
                self._pending = window
            else:
                out.append(window)
        return out

    def flush(self) -> list[Window]:
        """End of stream: apply the tail strategy and return the last windows."""
        out: list[Window] = []
        residual = bytes(self._buf)
        self._buf.clear()
        residual_ms = self._ms(len(residual)) if self._format else 0
        below_min = 0 < len(residual) and residual_ms < self.min_analysis_ms

        if below_min and self._pending is not None:
            pending = self._pending
            self._pending = None
            combined = pending.data + residual
            if self.tail_strategy is TailStrategy.EXTEND:
                out.append(
                    Window(
                        offset_ms=pending.offset_ms,
                        duration_ms=pending.duration_ms + residual_ms,
                        data=combined,
                        tail=True,
                    )
                )
            else:  # RECOMPUTE
                out.append(
                    Window(
                        offset_ms=self.total_ms - self.window_ms,
                        duration_ms=self.window_ms,
                        data=combined[-self._window_bytes :],
                        tail=True,
                    )
                )
            return out

        if self._pending is not None:
            out.append(self._pending)
            self._pending = None
        if residual:
            if below_min:
                self.dropped_ms += residual_ms
            else:
                out.append(
                    Window(
                        offset_ms=self.total_ms - residual_ms,
                        duration_ms=residual_ms,
                        data=residual,
                        tail=True,
                    )
                )
        return out

    # ─── internals ────────────────────────────────────────────────────

    def _ms(self, n_bytes: int) -> int:
        if self._format is None:
            return 0
        codec, rate, channels = self._format
        return duration_ms(n_bytes, codec=codec, sample_rate_hz=rate, channels=channels)
