"""Shared helpers for the aurigin-protos example simulators.

Each simulator under ``examples/simulator/<name>/`` depends on this
package (``aurigin-simulator-common``) so the behaviours they mirror from
the real services live in one place:

- :mod:`.codecs`   — bytes-per-sample table, durations, decoding to floats.
- :mod:`.windower` — audio-paced fixed windows + end-of-stream tail
  handling (``drop`` / ``extend`` / ``recompute``), as in aurigin-deepfake,
  -fingerprint and -replay.
- :mod:`.silence`  — energy-based silence percentage per window, a
  stand-in for the real services' Silero VAD gate.
- :mod:`.turns`    — speech-turn cutting (pause / max-length / min-speech /
  pre-roll), mirroring aurigin-core's ``TurnCutter`` used by aurigin-asr.
- :mod:`.alerts`   — M-of-N alert rule with confidence threshold and
  cooldown, mirroring the orchestrator's ``alert`` action rule.

Standard library only.
"""

from .alerts import AlertRule, AlertWindow
from .codecs import (
    BYTES_PER_SAMPLE,
    bytes_for_ms,
    bytes_per_sample,
    decode_mono,
    duration_ms,
)
from .silence import silence_pct
from .turns import Turn, TurnSegmenter
from .windower import AudioWindower, TailStrategy, Window

__all__ = [
    "BYTES_PER_SAMPLE",
    "AlertRule",
    "AlertWindow",
    "AudioWindower",
    "TailStrategy",
    "Turn",
    "TurnSegmenter",
    "Window",
    "bytes_for_ms",
    "bytes_per_sample",
    "decode_mono",
    "duration_ms",
    "silence_pct",
]
