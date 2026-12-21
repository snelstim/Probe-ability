#!/usr/bin/env python3
"""Auto-stop when the thermometer goes away.

Run standalone — no Home Assistant required:

    python3 test_auto_stop.py

Regression test for cooks that ran for days: switching the thermometer off
makes the probe *and* ambient sensors unavailable, and the state-change handler
returned on the ambient one before it ever looked at the probes.  A probe that
had only just gone unavailable also passed the start-time grace period, and
with no further state changes nothing looked again.

Uses the Home Assistant stand-ins from test_probe_slots.py plus a fake clock.
"""

import asyncio

import test_probe_slots as fakes
from test_probe_slots import (
    AMBIENT,
    CONTIGUOUS,
    P1,
    P2,
    FakeState,
    FakeStore,
    check,
    const,
    probe_ability,
)

HOUR = 3600.0
WAIT = const.AUTO_STOP_UNAVAILABLE_DELAY


class Clock:
    """Replaces time.monotonic/time.time and async_call_later."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.timers: list = []

    def monotonic(self) -> float:
        return self.now

    time = monotonic

    def call_later(self, _hass, delay, action):
        timer = [self.now + delay, action]
        self.timers.append(timer)
        return lambda: timer in self.timers and self.timers.remove(timer)

    def advance(self, seconds: float) -> None:
        end = self.now + seconds
        while self.timers and min(t[0] for t in self.timers) <= end:
            timer = min(self.timers, key=lambda t: t[0])
            self.timers.remove(timer)
            self.now = max(self.now, timer[0])
            timer[1](None)
        self.now = end


CLOCK = Clock()
probe_ability.time = CLOCK
probe_ability.async_call_later = CLOCK.call_later


async def _no_service(*_args, **_kwargs) -> None:
    pass


def monitor(states: dict | None = None):
    CLOCK.timers.clear()
    hass, _, m = fakes._monitor(CONTIGUOUS, fakes._states() if states is None else states)
    hass.services = type("Services", (), {"async_call": staticmethod(_no_service)})()
    return hass, m


def cooking():
    hass, m = monitor()
    m.start_cook(target_temp=60)
    m._async_on_state_change(None)
    return hass, m


def switch(hass, m, **values) -> None:
    """Change sensor states, one state-change event each, as HA would."""
    for name, value in values.items():
        hass.states[{"p1": P1, "p2": P2, "ambient": AMBIENT}[name]] = FakeState(value, age_s=0)
        if m.active:
            m._async_on_state_change(None)


def test_switched_off() -> None:
    print("thermometer switched off")
    hass, m = cooking()
    switch(hass, m, p1="unavailable", p2="unavailable", ambient="unavailable")
    CLOCK.advance(WAIT - 60)
    check("still cooking just before the timeout (may be out of Bluetooth range)", m.active)
    CLOCK.advance(120)
    check("stopped after the timeout with no further state changes", not m.active)
    check("no timer is left behind", not CLOCK.timers)

    hass, m = cooking()
    switch(hass, m, ambient="unavailable", p1="unavailable", p2="unavailable")
    CLOCK.advance(WAIT + 1)
    check("the order the sensors drop in does not matter", not m.active)


def test_dropout_recovers() -> None:
    print("Bluetooth dropout")
    hass, m = cooking()
    switch(hass, m, p1="unavailable", p2="unavailable", ambient="unavailable")
    CLOCK.advance(75 * 60)
    switch(hass, m, ambient=110, p1=55, p2=40)
    CLOCK.advance(3 * HOUR)
    check("a 75 minute dropout does not end the cook", m.active and not CLOCK.timers)
    switch(hass, m, p1="unavailable", p2="unavailable", ambient="unavailable")
    CLOCK.advance(WAIT - 60)
    check("a second dropout gets the full timeout again", m.active)


def test_unplugged() -> None:
    print("probes read 0")
    hass, m = cooking()
    switch(hass, m, p1=0, p2=0)
    CLOCK.advance(const.AUTO_STOP_DELAY + 1)
    check("unplugged probes stop the cook within seconds", not m.active)

    hass, m = cooking()
    switch(hass, m, p1="unavailable", p2="unavailable")
    CLOCK.advance(50 * 60)
    switch(hass, m, p1=0, p2=0)
    check("a 0 on reconnect still gets its own delay", m.active)
    switch(hass, m, p1=56, p2=41)
    CLOCK.advance(HOUR)
    check("and the cook carries on when real values follow", m.active)


def test_one_of_two() -> None:
    print("one probe of two")
    hass, m = monitor()
    for index in (0, 1):
        m.start_cook(target_temp=60, probe_index=index, probe_mode=const.PROBE_MODE_INDIVIDUAL)
    switch(hass, m, p1="unavailable")
    CLOCK.advance(3 * HOUR)
    check("the cook stays while any probe reports", m.active and not CLOCK.timers)
    m.stop_cook(probe_index=1)
    CLOCK.advance(WAIT + 1)
    check("stopping the healthy probe leaves the missing one to auto-stop", not m.active)


def test_restore() -> None:
    print("restored after a restart")
    hass, m = cooking()
    saved = {"active": True, "probe_mode": m.probe_mode, "probes": [
        {"active": True, "target": 60.0, "name": "Cook", "predictor": p.to_dict()}
        for p in m.predictors
    ]}
    for label, states, survives in (
        ("thermometer back", None, True),
        ("sensors not there", {}, False),
    ):
        FakeStore.preset = saved
        try:
            _, restored = monitor(states)
            asyncio.run(restored.async_load())
        finally:
            FakeStore.preset = None
        check(f"{label}: not stopped straight away", restored.active)
        CLOCK.advance(WAIT + 1)
        check(f"{label}: {'keeps cooking' if survives else 'stops after the timeout'}",
              restored.active is survives)


def main() -> None:
    test_switched_off()
    test_dropout_recovers()
    test_unplugged()
    test_one_of_two()
    test_restore()
    print(f"\nAll {fakes.PASSED} checks passed")


if __name__ == "__main__":
    main()
