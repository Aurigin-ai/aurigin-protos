from __future__ import annotations

import pytest

from aurigin_simulator_common import AlertRule, AlertWindow


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _window(**kw) -> tuple[AlertWindow, Clock]:
    clock = Clock()
    rule = AlertRule.of(kw.pop("on_result", ["spoofed", "partially_spoofed"]), **kw)
    return AlertWindow(rule, clock=clock), clock


def test_default_one_of_one_fires_on_every_hit_cooldown_permitting():
    w, clock = _window(cooldown_s=0)
    assert w.observe("spoofed", 0.9) is True
    assert w.observe("bonafide", 0.9) is False
    assert w.observe("partially_spoofed", 0.2) is True


def test_two_of_three():
    w, _ = _window(matches=2, of_last=3, cooldown_s=0)
    assert [w.observe(r) for r in ("spoofed", "bonafide", "spoofed")] == [False, False, True]
    # Window was reset: needs fresh evidence.
    assert [w.observe(r) for r in ("spoofed", "bonafide", "bonafide", "spoofed")] == [False, False, False, False]


def test_silence_error_unknown_not_counted():
    w, _ = _window(matches=2, of_last=2, cooldown_s=0)
    assert [w.observe(r) for r in ("spoofed", "silence", "error", "unknown", "spoofed")] == [
        False,
        False,
        False,
        False,
        True,
    ]


def test_min_confidence():
    w, _ = _window(min_confidence=0.6, cooldown_s=0)
    assert w.observe("spoofed", 0.59) is False
    assert w.observe("spoofed", None) is False
    assert w.observe("spoofed", 0.6) is True


def test_legs_never_combine():
    w, _ = _window(matches=2, of_last=3, cooldown_s=0)
    near, far = ("NEAR_END", ""), ("FAR_END", "caller-1")
    assert w.observe("spoofed", leg=near) is False
    assert w.observe("spoofed", leg=far) is False
    assert w.observe("spoofed", leg=near) is True


def test_cooldown_suppresses_and_still_resets_window():
    w, clock = _window(matches=1, of_last=1, cooldown_s=30)
    assert w.observe("spoofed") is True
    clock.t += 10
    assert w.observe("spoofed") is False
    assert w.suppressed == 1
    clock.t += 20.5
    assert w.observe("spoofed") is True
    assert w.fired == 2


def test_cooldown_is_per_call_across_legs():
    w, _ = _window(cooldown_s=30)
    assert w.observe("spoofed", leg=("NEAR_END", "")) is True
    assert w.observe("spoofed", leg=("FAR_END", "")) is False


@pytest.mark.parametrize(
    "kw",
    [
        {"matches": 3, "of_last": 2},
        {"matches": 0},
        {"min_confidence": 1.5},
        {"cooldown_s": -1},
        {"on_result": []},
    ],
)
def test_invalid_rules(kw):
    with pytest.raises(ValueError):
        _window(**kw)


def test_on_source_and_on_ingress_filter_calls():
    rule = AlertRule.of("spoofed", on_source="macos,windows", on_ingress=["aurigin_client"])
    assert rule.applies("macos", "aurigin_client")
    assert not rule.applies("ios", "aurigin_client")
    assert not rule.applies("macos", "freeswitch")
    assert AlertRule.of("spoofed").applies("anything", "anywhere")  # empty = any
