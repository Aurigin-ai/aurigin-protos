"""One log format for every simulator.

    <Service> simulator listening on :50053 | tls_mode=none (plaintext) | model=aurigin/fake_or_real@sim-audio_paced | <settings>
    [incoming] peer=ipv6:[::1]:64338 | scenario=audio_paced
    [pre-…] start | analysis_interval_s=5 | min_analysis_duration_s=1 | tail=drop | silence_gate=>80%
    [pre-…] audio | codec=AUDIO_CODEC_S16LE | rate=16000 | channels=1
    [pre-…] end   | total_audio_ms=23999 | results=5 | tail_dropped_ms=0 | label=bonafide | score=0.050

Settings carry the env var's name and unit, lower-cased
(`analysis_interval_s=5`, `pause_ms=800`), so a log line maps straight
back to the configuration. Lines go to stderr, flushed, so process
supervisors (uv, just, Docker) show them immediately.
"""

from __future__ import annotations

import sys


def _fmt(value: object) -> str:
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def _fields(fields: dict[str, object]) -> str:
    return " | ".join(f"{k}={_fmt(v)}" for k, v in fields.items() if v is not None and v != "")


def _write(line: str) -> None:
    sys.stderr.write(line + "\n")
    sys.stderr.flush()


def model_revision(explicit: str, mode: str) -> str:
    """The revision a simulator reports as `model_version`: MODEL_REVISION
    when set, else `sim-<mode>` (e.g. `sim-audio_paced`, `sim-vad`) so a
    result always says it came from a simulator, and in which mode."""
    return explicit or f"sim-{mode}"


def log_startup(service: str, port: int, *, tls: str, model: str = "", **settings: object) -> None:
    head = f"{service} simulator listening on :{port} | tls_mode={tls}"
    if model:
        head += f" | model={model}"
    rest = _fields(settings)
    _write(head + (f" | {rest}" if rest else ""))


def log_incoming(peer: str, **selected: object) -> None:
    rest = _fields(selected)
    _write(f"[incoming] peer={peer}" + (f" | {rest}" if rest else ""))


def log_session(session_id: str, event: str, **fields: object) -> None:
    """`event` is start / audio / end / fault / … — padded so the columns line up."""
    rest = _fields(fields)
    _write(f"[{session_id}] {event:<5}" + (f" | {rest}" if rest else ""))
