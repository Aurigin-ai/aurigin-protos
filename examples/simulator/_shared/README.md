# aurigin-simulator-common

Shared helpers for the example simulators under `examples/simulator/`.
They hold the behaviours the simulators mirror from the real services,
so each simulator implements its wire protocol and nothing else.

Standard library only (no numpy, no torch) and Python ≥ 3.10, like the
simulators themselves.

| Module | What it does | Mirrors |
|---|---|---|
| `codecs` | One bytes-per-sample table for `aurigin.media.v1.AudioCodec`, payload ↔ duration conversions, decoding to mono floats (S16LE/BE, S24LE, S32LE, F32LE, μ-law, A-law; OPUS unsupported). | The real services' codec support |
| `windower` | `AudioWindower`: fixed analysis windows produced as audio arrives, plus end-of-stream tail handling. | aurigin-deepfake's main loop + `_flush_tail` (also used by aurigin-fingerprint and aurigin-replay) |
| `silence` | `silence_pct()`: percentage of 20 ms frames below an energy floor (−50 dBFS). | The Silero VAD gate's `silence_pct` (by energy, not a model) |
| `turns` | `TurnSegmenter`: speech turns by pause / max length / min speech / pre-roll. | aurigin-core `TurnCutter`, as used by aurigin-asr |
| `alerts` | `AlertRule` + `AlertWindow`: M-of-N alert with min confidence, per-leg windows and a cooldown. | The orchestrator's `alert` action rule (platform-backend-services) |

## Pacing: audio, not the clock

The real analysers only produce a result once they have received a full
window of audio. `AudioWindower.feed()` returns a window exactly when
another `window_ms` of audio has arrived; offsets and durations are in
milliseconds of audio received. No audio, no windows.

## Tail strategies

At end of stream, `AudioWindower.flush()` handles the leftover audio
(the *tail*). With a 10.001 s stream, `window_ms=5000` and
`min_analysis_ms=1000` (the bundled `tail_*` scenarios):

| `tail_strategy` | Windows (`offset_ms`, `duration_ms`) | Notes |
|---|---|---|
| `drop` (default) | (0, 5000), (5000, 5000) | The 1 ms tail is under `min_analysis_ms` and dropped (`dropped_ms == 1`). |
| `extend` | (0, 5000), (5000, **5001**) | The tail is folded into the last window: total coverage, no overlap. |
| `recompute` | (0, 5000), (**5001**, 5000) | The last window slides back to end-of-stream: exactly `window_ms`, overlapping the previous one. |

A tail of at least `min_analysis_ms` becomes its own shorter window
under every strategy, e.g. 12 s of audio → (0, 5000), (5000, 5000),
(10000, 2000).

The real defaults: aurigin-deepfake `drop` with a 1.0 s minimum,
aurigin-fingerprint `drop` with 1.0 s, aurigin-replay `drop` with 3.0 s
(its dev deployment).

## Silence and speech by energy

The real services use Silero VAD, a neural model this package can't
ship. Instead:

- `silence_pct()` cuts audio into 20 ms frames and counts a frame as
  silent when its RMS level is below `floor_dbfs` (−50 dBFS). Reported
  on the VAD's 0–100 scale, so aurigin-deepfake's "over 80 % silence →
  `silence` result" rule carries over unchanged.
- `TurnSegmenter` derives a speech probability per 32 ms frame:
  `0.5 + (level_dbfs − speech_floor_dbfs) / 20`, clamped to [0, 1]. A
  frame at `speech_floor_dbfs` (−40 dBFS) sits on the 0.5 threshold.

Both tell talking from digital silence or quiet line noise. Unlike
Silero, loud non-speech noise counts as speech.

## Turn rules (`TurnSegmenter`)

Same rules and defaults as aurigin-asr's turn cutter: frames of 32 ms;
a turn opens at the first speech frame with up to `pre_roll_ms` (200)
of audio before it; it closes after `pause_ms` (800) of non-speech,
that silence included; at `max_turn_ms` (10000, pre-roll included) it
is cut at the quietest frame of the last `cut_search_ms` (1500), latest
frame on a tie, and the rest opens the next turn; turns with less than
`min_speech_ms` (300) of speech are dropped; `flush()` closes the open
turn by the same rules.

## Alert rule (`AlertWindow`)

```python
rule = AlertRule.of(["spoofed", "partially_spoofed"], name="deepfake-warning",
                    min_confidence=0.6, matches=2, of_last=3, cooldown_s=30)
alerts = AlertWindow(rule)
if alerts.observe(verdict.label_raw, verdict.confidence, leg=(endpoint, track_id)):
    send_action_fired_notification(...)
```

- Hit: label in `on_result` and confidence ≥ `min_confidence` (if set).
- `silence` / `error` / `unknown` don't take a slot; other labels do.
- One window per leg; the window clears once the condition is met.
- The cooldown is per rule for the whole call; a suppressed alert still
  clears the window.

## Use from a simulator

Each simulator declares it as a path dependency:

```toml
[project]
dependencies = ["aurigin-simulator-common", …]

[tool.uv.sources]
aurigin-simulator-common = { path = "../_shared" }
```

The simulators' Docker builds use `examples/` as the build context, so
their Dockerfiles copy `simulator/_shared` into the image next to the
simulator before `uv sync`.

## Tests

```bash
# from the repo root
uv run --no-project --with pytest python -m pytest examples/simulator/_shared -v
```

Also run by `make smoke-py` and `just smoke` (from `examples/python/`).
