"""M-of-N alert rule, mirroring the orchestrator's ``alert`` action rule.

In platform-backend-services the orchestrator can turn verdicts into an
``alert``: a ``Notification`` of type ``NOTIFICATION_TYPE_ACTION_FIRED``
on the SDK's ``AudioVerification.Stream``. Same fields as an ``actions[]``
entry with ``type: alert`` in the orchestrator's ``consumers.yaml``::

    - name: deepfake-alert            # name
      type: alert
      on_result: [spoofed]            # on_result
      on_source: [macos]              # on_source   (optional; empty = any)
      on_ingress: [aurigin_client]    # on_ingress  (optional; empty = any)
      trigger: {min_confidence: 0.6, matches: 2, of_last: 3}
      cooldown_s: 10
      message: "Voice may be synthetic"

``on_source`` / ``on_ingress`` decide whether the rule applies to a call at
all (client.v1 calls: source from the session's ``platform`` attribute —
``macos`` / ``windows`` / ``ios`` / ``android``, else ``aurigin_client`` —
and ingress ``aurigin_client``). The rule then fires when at least
``matches`` of the last ``of_last`` counted verdicts on the same leg are
*hits*:

- A verdict is a hit when its label is in ``on_result`` and its
  confidence is >= ``min_confidence`` (when set).
- ``silence`` / ``error`` / ``unknown`` verdicts are not counted: they
  neither take a slot in the window nor reset it. Every other label
  (``bonafide``, …) takes a slot as a non-hit.
- One window per leg (``endpoint``, ``track_id``): verdicts from
  different legs never combine.
- After the condition is met the leg's window is cleared, so the next
  alert needs fresh evidence. If the rule is still cooling down, the
  alert is suppressed, and the window is cleared all the same.
- ``cooldown_s`` is per rule for the whole call (all legs).

Defaults ``matches=1``, ``of_last=1`` = fire on every hit (cooldown
permitting).
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass

NOT_COUNTED = frozenset({"silence", "error", "unknown"})


@dataclass(frozen=True)
class AlertRule:
    on_result: frozenset[str]
    name: str = "alert"
    on_source: frozenset[str] = frozenset()
    on_ingress: frozenset[str] = frozenset()
    message: str = ""
    min_confidence: float | None = None
    matches: int = 1
    of_last: int = 1
    cooldown_s: float = 10.0

    def __post_init__(self) -> None:
        if not self.on_result:
            raise ValueError("on_result must name at least one label")
        if self.matches < 1 or self.of_last < 1:
            raise ValueError("matches and of_last must be >= 1")
        if self.matches > self.of_last:
            raise ValueError(f"matches ({self.matches}) can't exceed of_last ({self.of_last})")
        if self.min_confidence is not None and not 0.0 <= self.min_confidence <= 1.0:
            raise ValueError("min_confidence must be within [0, 1]")
        if self.cooldown_s < 0:
            raise ValueError("cooldown_s must be >= 0")

    @classmethod
    def of(
        cls,
        on_result: Iterable[str] | str,
        *,
        on_source: Iterable[str] | str = (),
        on_ingress: Iterable[str] | str = (),
        **kwargs,
    ) -> AlertRule:
        return cls(
            on_result=_labels(on_result),
            on_source=_labels(on_source),
            on_ingress=_labels(on_ingress),
            **kwargs,
        )

    def applies(self, source: str, ingress_path: str) -> bool:
        """Whether the rule is active for a call from `source` / `ingress_path`."""
        if self.on_source and source not in self.on_source:
            return False
        return not self.on_ingress or ingress_path in self.on_ingress

    def is_hit(self, result: str, confidence: float | None) -> bool:
        if result not in self.on_result:
            return False
        if self.min_confidence is None:
            return True
        return confidence is not None and confidence >= self.min_confidence


def _labels(values: Iterable[str] | str) -> frozenset[str]:
    items = values.split(",") if isinstance(values, str) else list(values)
    return frozenset(v.strip().lower() for v in items if v.strip())


class AlertWindow:
    """Evaluates one ``AlertRule`` for one call."""

    def __init__(self, rule: AlertRule, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.rule = rule
        self._clock = clock
        self._windows: dict[tuple[str, str], deque[bool]] = {}
        self._last_fired: float | None = None
        self.fired = 0
        self.suppressed = 0

    def observe(self, result: str, confidence: float | None = None, *, leg: tuple[str, str] = ("", "")) -> bool:
        """Record one verdict; return True when the alert should be sent now."""
        label = (result or "").strip().lower()
        if label in NOT_COUNTED:
            return False
        window = self._windows.setdefault(leg, deque(maxlen=self.rule.of_last))
        window.append(self.rule.is_hit(label, confidence))
        if sum(window) < self.rule.matches:
            return False
        window.clear()
        now = self._clock()
        if self._last_fired is not None and now - self._last_fired < self.rule.cooldown_s:
            self.suppressed += 1
            return False
        self._last_fired = now
        self.fired += 1
        return True
