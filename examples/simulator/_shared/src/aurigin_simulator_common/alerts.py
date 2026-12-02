"""M-of-N alert rule, mirroring the orchestrator's ``alert`` action rule.

In platform-backend-services the orchestrator can turn verdicts into an
``alert``: a ``Notification`` of type ``NOTIFICATION_TYPE_ACTION_FIRED``
on the SDK's ``AudioVerification.Stream``. The rule fires when at least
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
    def of(cls, on_result: Iterable[str] | str, **kwargs) -> AlertRule:
        labels = [on_result] if isinstance(on_result, str) else list(on_result)
        return cls(on_result=frozenset(s.strip().lower() for s in labels if s.strip()), **kwargs)

    def is_hit(self, result: str, confidence: float | None) -> bool:
        if result not in self.on_result:
            return False
        if self.min_confidence is None:
            return True
        return confidence is not None and confidence >= self.min_confidence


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
