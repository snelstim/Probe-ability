#!/usr/bin/env python3
"""Cook timers: when they count, what they do when they finish, restarts.

Run standalone — no Home Assistant required:

    python3 test_timers.py

Uses the Home Assistant stand-ins from test_probe_slots.py and the fake clock
from test_auto_stop.py.  Running an action needs the real script engine, so
here it is replaced by a recorder.
"""

import asyncio

import test_probe_slots as fakes
from test_auto_stop import CLOCK, HOUR
from test_probe_slots import CONTIGUOUS, FakeStore, HomeAssistantError, check, const

from probe_ability import timers
from probe_ability.predictor import PredictionResult

timers.time = CLOCK
timers.async_call_later = CLOCK.call_later

INDIVIDUAL = const.PROBE_MODE_INDIVIDUAL
SET_SMOKER = [{
    "action": "climate.set_temperature",
    "target": {"entity_id": "climate.smoker"},
    "data": {"temperature": 135},
}]


class Services:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def has_service(self, domain, service) -> bool:
        return service != "mobile_app_gone"

    async def async_call(self, domain, service, data, blocking=False) -> None:
        self.calls.append((f"{domain}.{service}", data))


def monitor(options: dict | None = None, *, keep_clock: bool = False):
    if not keep_clock:
        CLOCK.timers.clear()
    hass, entry, m = fakes._monitor(CONTIGUOUS, fakes._states())
    entry.options = options or {}
    hass.services = Services()
    hass.events = []
    hass.bus.async_fire = lambda name, data: hass.events.append((name, data))
    m.ran = []

    async def run(timer) -> None:
        m.ran.append(timer.description)

    m.timers._async_run_actions = run
    return hass, m


def names(m) -> list[str]:
    return [t["description"] for t in m.timers.as_attributes()]


def rejected(call) -> str | None:
    try:
        call()
    except HomeAssistantError as err:
        return err.translation_key
    return None


def test_counting() -> None:
    print("when a timer counts")
    hass, m = monitor()
    m.timers.add(HOUR, "Flip")
    check("added before the cook: planned", m.timers.as_attributes()[0]["due_ts"] is None)
    CLOCK.advance(5 * HOUR)
    check("a planned timer does not run", not hass.events)
    m.start_cook(target_temp=60)
    check("it starts with the cook", m.timers.as_attributes()[0]["due_ts"] == CLOCK.now + HOUR)
    CLOCK.advance(HOUR / 2)
    m.timers.add(HOUR, "Spritz")
    CLOCK.advance(HOUR / 2 + 1)
    check("finishes an hour after the start", [e[1]["description"] for e in hass.events] == ["Flip"])
    check("the event has the documented name", hass.events[0][0] == "probe_ability_timer_finished")
    CLOCK.advance(HOUR / 2)
    check("one added during the cook counts from then", len(hass.events) == 2)
    check("finished timers stay until dismissed", names(m) == ["Flip", "Spritz"])
    m.timers.remove(m.timers.as_attributes()[0]["id"])
    check("dismissing removes it", names(m) == ["Spritz"])


def test_stopping() -> None:
    print("stopping the cook")
    hass, m = monitor()
    m.start_cook(target_temp=60)
    m.timers.add(HOUR, "Raise heat", actions=SET_SMOKER)
    m.stop_cook()
    CLOCK.advance(2 * HOUR)
    check("a stopped cook runs no timer or action", not hass.events and not m.ran and not names(m))

    hass, m = monitor()
    m.start_cook(target_temp=60, probe_index=0, probe_mode=INDIVIDUAL)
    m.timers.add(HOUR, "one", probe=0)
    m.timers.add(HOUR, "two", probe=1)
    m.timers.add(HOUR, "all")
    due = {t["description"]: t["due_ts"] for t in m.timers.as_attributes()}
    check("a timer for an idle probe waits for that probe",
          due["two"] is None and due["one"] and due["all"])
    m.start_cook(target_temp=60, probe_index=1, probe_mode=INDIVIDUAL)
    m.stop_cook(probe_index=0)
    check("stopping one probe drops only its own timers", names(m) == ["two", "all"])
    CLOCK.advance(HOUR + 1)
    check("the others finish", len(hass.events) == 2)
    check("each once, and nothing is left ticking", not [t for t in CLOCK.timers if t[0] < CLOCK.now])


def test_finishing() -> None:
    print("finishing")
    hass, m = monitor({const.CONF_LIVE_ACTIVITY_TARGETS: ["mobile_app_a"]})
    m.start_cook(target_temp=60, cook_name="Beef Brisket")
    m.timers.add(60, "  Raise \n heat ", actions=SET_SMOKER)
    CLOCK.advance(61)
    check("the action runs", m.ran == ["Raise heat"])
    called = dict(hass.services.calls)
    check("Home Assistant notification", called["persistent_notification.create"]["title"] == "Raise heat")
    check("push to the Live Activity phones by default", "notify.mobile_app_a" in called)
    check("the cook is named", "Beef Brisket" in called["notify.mobile_app_a"]["message"])

    for label, options, expected in (
        ("own phone list wins", {const.CONF_LIVE_ACTIVITY_TARGETS: ["mobile_app_a"],
                                 const.CONF_TIMER_TARGETS: ["mobile_app_gone", "mobile_app_b"]},
         ["notify.mobile_app_b"]),
        ("an empty list means no push", {const.CONF_LIVE_ACTIVITY_TARGETS: ["mobile_app_a"],
                                         const.CONF_TIMER_TARGETS: []}, []),
    ):
        hass, m = monitor(options)
        m.start_cook(target_temp=60)
        m.timers.add(60, "x")
        hass.services.calls.clear()
        CLOCK.advance(61)
        pushed = [service for service, data in hass.services.calls
                  if service.startswith("notify.") and data.get("title") == "x"]
        check(label, pushed == expected, str(pushed))

    hass, m = monitor()

    async def broken(timer) -> None:
        raise HomeAssistantError("smoker is offline")

    m.timers._async_run_actions = broken
    m.start_cook(target_temp=60)
    m.timers.add(60, "Raise heat", actions=SET_SMOKER)
    CLOCK.advance(61)
    messages = [c[1]["message"] for c in hass.services.calls if c[0] == "persistent_notification.create"]
    check("a failed action is reported", len(messages) == 2 and "smoker is offline" in messages[-1])
    check("and marked for the card", m.timers.as_attributes()[0]["action_failed"])


def test_restart() -> None:
    print("restart")
    for label, away, events, ran in (
        ("still to come", HOUR / 2, 0, 0),
        ("just missed: reminds and acts", HOUR + 60, 1, 1),
        ("long overdue: reminds, does not act", 5 * HOUR, 1, 0),
    ):
        hass, m = monitor()
        m.start_cook(target_temp=60)
        m.timers.add(HOUR, "Raise heat", actions=SET_SMOKER)
        m.timers.add(60, "Done before")
        CLOCK.advance(61)
        asyncio.run(m.async_save())
        FakeStore.preset = FakeStore.saved
        m.async_stop()
        CLOCK.advance(away)
        try:
            hass, m = monitor(keep_clock=True)
            asyncio.run(m.async_load())
        finally:
            FakeStore.preset = None
        CLOCK.advance(1)
        check(label, len(hass.events) == events and len(m.ran) == ran, f"{hass.events} {m.ran}")
        check("  nothing finishes twice", "Done before" not in str(hass.events))
        if away > 2 * HOUR:
            check("  and says the action was skipped", m.timers.as_attributes()[0]["action_failed"])

    hass, m = monitor()
    m.timers.add(HOUR, "planned")
    FakeStore.preset = FakeStore.saved
    try:
        _, m = monitor()
        asyncio.run(m.async_load())
    finally:
        FakeStore.preset = None
    check("a planned timer survives while idle", names(m) == ["planned"] and not m.active)


def predict(m, *minutes) -> None:
    """A new prediction per probe: minutes left, None, "done" or "collecting"."""
    for predictor, left in zip(m.predictors, minutes):
        if isinstance(left, str):
            result = PredictionResult(phase=left, eta_timestamp=CLOCK.now if left == "done" else None)
        elif left is None:
            result = PredictionResult(phase="stall")
        else:
            result = PredictionResult(phase="heating", time_remaining_seconds=left * 60,
                                      eta_timestamp=CLOCK.now + left * 60)
        predictor.predict = lambda result=result: result
    m.timers.follow_cook()


def due_in(m) -> list:
    """Minutes until each timer, None while it waits."""
    return [t["due_ts"] and round((t["due_ts"] - CLOCK.now) / 60, 1) for t in m.timers.as_attributes()]


def test_before_end() -> None:
    print("before the end")
    hass, m = monitor()
    m.timers.add(HOUR / 2, "Light grill", before_end=True)
    m.start_cook(target_temp=60)
    check("waits for a prediction", due_in(m) == [None])
    predict(m, 90, 120)
    check("counts back from the slowest probe", due_in(m) == [90])
    predict(m, 90, 200)
    check("moves later", due_in(m) == [170])
    predict(m, 90, 100)
    check("and earlier", due_in(m) == [70])
    predict(m, None, None)
    CLOCK.advance(3 * HOUR)
    check("no prediction, no reminder", due_in(m) == [None] and not hass.events)
    predict(m, 40, 40)
    CLOCK.advance(9 * 60)
    predict(m, 31, 31)
    CLOCK.advance(61)
    check("goes off half an hour before the end", len(hass.events) == 1)
    predict(m, 300, 300)
    CLOCK.advance(5 * HOUR)
    check("only once", len(hass.events) == 1)

    hass, m = monitor()
    m.start_cook(target_temp=60)
    m.timers.add(HOUR / 2, "x", before_end=True)
    predict(m, 120, 120)
    predict(m, 10, 10)
    CLOCK.advance(30)
    predict(m, 119, 119)
    CLOCK.advance(120)
    check("a blip in the prediction does not set it off", not hass.events and due_in(m) == [87])
    predict(m, 10, 10)
    CLOCK.advance(30)
    predict(m, 9.5, 9.5)
    CLOCK.advance(31)
    check("a prediction that stays low does, after a minute", len(hass.events) == 1)

    for label, temps, waits in (
        ("the first predictions are not trusted", (20, 19, 25), True),
        ("unless the meat is well on its way", (20, 19, 40), False),
    ):
        hass, m = monitor()
        m.start_cook(target_temp=60)
        m.timers.add(HOUR / 2, "x", before_end=True)
        for temp in temps:
            for predictor in m.predictors:
                predictor.add_reading(CLOCK.now, temp, 120)
            CLOCK.advance(60)
        predict(m, 20, 20)
        CLOCK.advance(120)
        check(label, bool(hass.events) != waits, str(due_in(m)))
        if waits:
            predict(m, 300, 300)
            check("  and a later one replaces them", due_in(m) == [270])

    hass, m = monitor()
    m.start_cook(target_temp=60)
    m.timers.add(HOUR / 2, "x", before_end=True, actions=SET_SMOKER)
    predict(m, "done", "done")
    CLOCK.advance(0)
    check("target reached without a prediction: at once, with its action", m.ran == ["x"])

    hass, m = monitor()
    m.start_cook(target_temp=60)
    m.timers.add(HOUR / 2, "x", before_end=True)
    m.stop_cook()
    check("stopping the cook drops one still waiting", not names(m))

    hass, m = monitor()
    for probe in (0, 1):
        m.start_cook(target_temp=60, probe_index=probe, probe_mode=INDIVIDUAL)
    m.timers.add(HOUR / 2, "one", probe=0, before_end=True)
    m.timers.add(HOUR / 2, "all", before_end=True)
    predict(m, 60, "collecting")
    check("individual: one probe's own end; the whole cook waits for all", due_in(m) == [30, None])
    predict(m, 60, 100)
    check("then takes the last", due_in(m) == [30, 70])
    m.stop_cook(probe_index=1)
    check("or the last one left", due_in(m) == [30, 30])

    hass, m = monitor()
    m.start_cook(target_temp=60)
    m.timers.add(HOUR / 2, "x", before_end=True, actions=SET_SMOKER)
    predict(m, 60, 60)
    asyncio.run(m.async_save())
    FakeStore.preset = FakeStore.saved
    m.async_stop()
    CLOCK.advance(HOUR)
    try:
        hass, m = monitor(keep_clock=True)
        asyncio.run(m.async_load())
    finally:
        FakeStore.preset = None
    CLOCK.advance(1)
    check("after a restart it waits for a new prediction", names(m) == ["x"] and not hass.events)
    predict(m, 45, 45)
    check("and follows that", due_in(m) == [15])


def read(m, *temps, ambient=120, minutes=1) -> None:
    """One reading per probe (None = none), then let the timers look at it."""
    for predictor, temp in zip(m.predictors, temps):
        if temp is not None:
            predictor.add_reading(CLOCK.now, temp, ambient)
    m.timers.follow_cook()
    CLOCK.advance(minutes * 60)


def test_temperature() -> None:
    print("at a temperature")
    hass, m = monitor()
    m.timers.add(description="Wrap", temp_c=40, actions=SET_SMOKER)
    m.start_cook(target_temp=90)
    for temp in (10, 39.9):
        read(m, temp, temp)
    check("waits below it", not hass.events and due_in(m) == [None])
    read(m, 45, 39)
    check("combined: until the coldest probe has it", not hass.events)
    read(m, 46, 40)
    check("goes off and runs its action", len(hass.events) == 1 and m.ran == ["Wrap"])
    check("the event says why", hass.events[0][1]["event"] == "temperature")
    message = [d["message"] for s, d in hass.services.calls if s == "persistent_notification.create"][-1]
    check("and so does the notification", message.startswith("Reached 40°C"), message)
    read(m, 30, 30)
    read(m, 50, 50)
    check("only once", len(hass.events) == 1)

    hass, m = monitor()
    m.start_cook(target_temp=90)
    m.timers.add(temp_c=40)
    for temp in (70, 50, 20, 30):
        read(m, temp, temp)
    check("a probe still warm from washing does not count", not hass.events)
    read(m, 41, 41)
    check("warming up to it does", len(hass.events) == 1)

    hass, m = monitor()
    m.start_cook(target_temp=90)
    for minute in range(17):
        read(m, 50 + minute / 10, 50 + minute / 10)
    m.timers.add(temp_c=40)
    CLOCK.advance(1)
    check("already past it well into the cook: at once", len(hass.events) == 1)

    hass, m = monitor()
    for probe in (0, 1):
        m.start_cook(target_temp=90, probe_index=probe, probe_mode=INDIVIDUAL)
    m.timers.add(description="two", temp_c=40, probe=1)
    m.timers.add(description="any", temp_c=40)
    read(m, 10, 10)
    read(m, 41, 20)
    check("individual: the first piece of meat sets off the whole cook's",
          [(e[1]["description"], e[1]["probe_index"]) for e in hass.events] == [("any", 0)])
    read(m, 42, 41)
    check("a probe's own waits for that probe", len(hass.events) == 2)

    hass, m = monitor()
    m.start_cook(target_temp=90)
    m.timers.add(temp_c=40, actions=SET_SMOKER)
    read(m, 10, 10)
    asyncio.run(m.async_save())
    FakeStore.preset = FakeStore.saved
    m.async_stop()
    CLOCK.advance(HOUR)
    try:
        hass, m = monitor(keep_clock=True)
        asyncio.run(m.async_load())
    finally:
        FakeStore.preset = None
    CLOCK.advance(1)
    check("survives a restart", not hass.events)
    read(m, 45, 45)
    check("and acts on the next reading", len(m.ran) == 1)


def test_events() -> None:
    print("on an event")

    def stall(m, flat, *, ambient=120, start=10.0, minutes=25):
        for step in range(30):
            read(m, *[start + (flat - start) * step / 30] * 2, ambient=ambient)
        for step in range(minutes):
            read(m, *[flat + step * 0.02] * 2, ambient=ambient)

    for label, flat, kwargs, fires in (
        ("a stall", 68, {}, True),
        ("not before it has lasted", 68, {"minutes": 8}, False),
        ("not in a cooker that is hardly hotter", 68, {"ambient": 74}, False),
        ("not at a low temperature", 45, {}, False),
        ("not close to the target", 88, {}, False),
        ("not while a probe is settling", 68, {"start": 66.0}, False),
    ):
        hass, m = monitor()
        m.start_cook(target_temp=90)
        m.timers.add(description="Wrap", event="stall", actions=SET_SMOKER)
        stall(m, flat, **kwargs)
        check(label, (len(hass.events), len(m.ran)) == ((1, 1) if fires else (0, 0)), str(hass.events))

    hass, m = monitor()
    m.start_cook(target_temp=60)
    m.timers.add(event="done")
    read(m, 58, 61)
    check("target: not before every probe is there", not hass.events)
    read(m, 60, 61)
    check("target reached", len(hass.events) == 1)

    def shown(m, slot, **kwargs):
        m.predictors[slot].predict = lambda: PredictionResult(**kwargs)

    for label, rate, temp, name, fires in (
        ("time to take it off", 1.0, 58, "Beef Sirloin Rare", True),
        ("not before that", 1.0, 50, "Beef Sirloin Rare", False),
        ("never for bread", 1.0, 58, "Bread Sourdough", False),
    ):
        hass, m = monitor()
        m.start_cook(target_temp=60, cook_name=name)
        m.timers.add(event="pull")
        for slot in (0, 1):
            shown(m, slot, phase="finishing", rate_per_minute=rate, time_remaining_seconds=120)
        read(m, temp, temp)
        check(label, bool(hass.events) == fires)

    hass, m = monitor()
    for probe in (0, 1):
        m.start_cook(target_temp=60, probe_index=probe, probe_mode=INDIVIDUAL)
    m.timers.add(event="unreachable")
    shown(m, 0, phase="heating")
    shown(m, 1, phase="unreachable")
    read(m, 30, 30)
    check("cooker too cold, naming the probe", [e[1]["probe_index"] for e in hass.events] == [1])
    m.stop_cook()
    check("stopping the cook clears it", not names(m))


def test_input() -> None:
    print("input")
    _, m = monitor()
    check("no duration", rejected(lambda: m.timers.add(0, "x")) == "timer_no_duration")
    for label, kwargs in (
        ("a time and an event", {"delay_s": 60, "event": "stall"}),
        ("an event and a temperature", {"event": "stall", "temp_c": 60}),
        ("before the end without a time", {"event": "done", "before_end": True}),
    ):
        check(f"not {label}", rejected(lambda kw=kwargs: m.timers.add(**kw)) == "timer_one_trigger")
    check("unknown probe", rejected(lambda: m.timers.add(60, "x", probe=3)) == "timer_probe_not_configured")
    check("unknown timer", rejected(lambda: m.timers.remove("nope")) == "timer_not_found")
    check("description is optional", m.timers.add(60).description == "Timer")
    for _ in range(const.MAX_TIMERS - 1):
        m.timers.add(60)
    check("at most MAX_TIMERS", rejected(lambda: m.timers.add(60)) == "too_many_timers")
    check("the card gets a simple action spelled out", timers.describe_action(SET_SMOKER)
          == {"action": "climate.set_temperature", "entity_id": "climate.smoker", "value": 135})
    check("and only that several run otherwise", timers.describe_action(SET_SMOKER * 2)
          == {"action": None, "entity_id": None, "value": None})


if __name__ == "__main__":
    fakes.PASSED = 0
    test_counting()
    test_stopping()
    test_finishing()
    test_restart()
    test_before_end()
    test_temperature()
    test_events()
    test_input()
    print(f"\nAll {fakes.PASSED} checks passed")
