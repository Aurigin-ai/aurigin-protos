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
- :mod:`.server_env` — GRPC_PORT / TLS_MODE / TLS_* and typed env readers,
  named like the real (aurigin-core) services.
- :mod:`.simlog` — the one log format every simulator prints, and the
  `sim-<mode>` model revision.

Standard library only.
"""

from .alerts import AlertRule, AlertWindow
from .codecs import (
    BYTES_PER_SAMPLE,
    CodecUnimplementedError,
    bytes_for_ms,
    bytes_per_sample,
    decode_mono,
    duration_ms,
    to_pcm16_mono,
    validate_frame,
)
from .server_env import (
    ServerTLS,
    env_bool,
    env_float,
    env_int,
    env_str,
    grpc_port,
    grpc_server_credentials,
    server_tls,
)
from .silence import silence_pct
from .simlog import log_incoming, log_session, log_startup, model_revision
from .turns import Turn, TurnSegmenter
from .windower import AudioWindower, TailStrategy, Window

__all__ = [
    "BYTES_PER_SAMPLE",
    "AlertRule",
    "AlertWindow",
    "AudioWindower",
    "CodecUnimplementedError",
    "ServerTLS",
    "TailStrategy",
    "Turn",
    "TurnSegmenter",
    "Window",
    "bytes_for_ms",
    "bytes_per_sample",
    "decode_mono",
    "duration_ms",
    "env_bool",
    "env_float",
    "env_int",
    "env_str",
    "grpc_port",
    "grpc_server_credentials",
    "log_incoming",
    "log_session",
    "log_startup",
    "model_revision",
    "server_tls",
    "silence_pct",
    "to_pcm16_mono",
    "validate_frame",
]
