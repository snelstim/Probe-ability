"""Cook timers: "after 1 hour, flip the meat", optionally running actions.

A timer added while its cook is running counts from now.  One added before the
cook is *planned*: it starts counting when the cook does.  Finished timers stay
in the list (the card shows them as an alert) until dismissed; stopping the cook
drops every timer that had started, so an action never runs for a cook that is
over.

A timer can also run *before the end*: its delay is then counted back from the
moment the cook is predicted to reach its target.  It moves along with the
prediction and waits while there is none.

Or a timer waits for an *event* instead of a time: the meat reaching a given
temperature, a stall, the moment to take it off the heat, the target, or a
cooker too cold to get there.  It goes off once, at the first reading that
shows the event.

When a timer finishes it raises a Home Assistant notification, pushes to the
configured phones, fires EVENT_TIMER_FINISHED and runs its actions — a list in
Home Assistant's own action syntax, so anything an automation can do works.
"""

from __future__ import annotations

import logging
import re
import time
import uuid
from copy import deepcopy
from dataclasses import asdict, dataclass, fields

from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later

from .const import (
    CONF_LIVE_ACTIVITY_TARGETS,
    CONF_TIMER_TARGETS,
    DEFAULT_COOK_NAME,
    DOMAIN,
    EVENT_TIMER_FINISHED,
    MAX_TIMER_DESCRIPTION,
    MAX_TIMERS,
    PROBE_MODE_COMBINED,
    TIMER_ACTION_GRACE,
    TIMER_END_MIN_COOK_S,
    TIMER_END_MIN_PROGRESS,
    TIMER_END_SETTLE,
    TIMER_EVENTS,
    TIMER_TEMPERATURE,
    display_unit,
)
from .predictor import COMBINED_STALE_S, combined_driver, has_carryover, pull_temp

_LOGGER = logging.getLogger(__name__)

_ENTITY_ID = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")


def timer_targets(options) -> list[str]:
    """Notify services for timer reminders: the Live Activity phones until set."""
    if CONF_TIMER_TARGETS in options:
        return list(options[CONF_TIMER_TARGETS])
    return list(options.get(CONF_LIVE_ACTIVITY_TARGETS, []))


@dataclass
class CookTimer:
    """One timer.

    ``due_ts`` is None while it waits: for its cook to start, for its ``event``
    or, with ``before_end``, for a prediction to count back from.
    """

    id: str
    description: str
    delay_s: float
    probe: int | None = None        # slot it belongs to; None = the whole cook
    actions: list | None = None     # raw action config, as given
    user_id: str | None = None      # who added it; the actions run as this user
    before_end: bool = False        # delay_s counts back from the predicted end
    event: str | None = None        # waits for this; delay_s is unused then
    temp_c: float | None = None     # with event TIMER_TEMPERATURE
    event_probe: int | None = None  # the slot that set it off
    started: bool = False           # its cook has started
    due_ts: float | None = None
    fired_ts: float | None = None
    action_failed: bool = False

    @classmethod
    def from_dict(cls, data: dict) -> CookTimer:
        known = {f.name for f in fields(cls)}
        timer = cls(**{k: v for k, v in data.items() if k in known})
        # Stored by 0.13.0-0.13.2, where every started timer had a due time
        timer.started = timer.started or timer.due_ts is not None
        return timer


def _entity_ids(action) -> list[str]:
    """Plain entity ids an action targets (templates and areas are skipped)."""
    if not isinstance(action, dict):
        return []
    found: list[str] = []
    for part in (action, action.get("target"), action.get("data")):
        ids = part.get("entity_id") if isinstance(part, dict) else None
        for entity_id in [ids] if isinstance(ids, str) else ids or []:
            if isinstance(entity_id, str) and _ENTITY_ID.fullmatch(entity_id):
                found.append(entity_id)
    return found


def describe_action(actions: list | None) -> dict | None:
    """What the card shows for a timer's actions.

    ``entity_id`` and ``value`` are only filled in for a single simple action,
    such as the ones the card itself creates.
    """
    if not actions:
        return None
    first = actions[0] if len(actions) == 1 and isinstance(actions[0], dict) else {}
    ids = _entity_ids(first)
    data = first.get("data") if isinstance(first.get("data"), dict) else {}
    return {
        "action": first.get("action") or first.get("service"),
        "entity_id": ids[0] if len(ids) == 1 else None,
        "value": data.get("temperature", data.get("value")),
    }


def _trusted_from(predictor) -> float:
    """When a cook's predictions are good enough to set a timer off (0 = now)."""
    readings = predictor.readings
    if not readings:
        return 0
    trusted_from = readings[0][0] + TIMER_END_MIN_COOK_S
    if readings[-1][0] >= trusted_from:
        return 0
    # From the lowest reading: a probe is often still warm when it goes in
    lowest = min(r[1] for r in readings)
    if readings[-1][1] - lowest >= TIMER_END_MIN_PROGRESS * (predictor.target_temp - lowest):
        return 0
    return trusted_from


class CookTimers:
    """The timers of one CookMonitor."""

    def __init__(self, monitor) -> None:
        self._monitor = monitor
        self._hass = monitor.hass
        self._timers: list[CookTimer] = []
        self._unsubs: dict[str, object] = {}
        self._start_unsub = None

    # ── Views ────────────────────────────────────────────────────────────

    def to_list(self) -> list[dict]:
        """For the store."""
        return [asdict(t) for t in self._timers]

    def as_attributes(self) -> list[dict]:
        """For the sensors, which the card reads."""
        return [
            {
                "id": t.id,
                "description": t.description,
                "probe": t.probe,
                "delay_s": round(t.delay_s),
                "before_end": t.before_end,
                "event": t.event,
                "temp_c": t.temp_c,
                "due_ts": round(t.due_ts) if t.due_ts is not None else None,
                "finished": t.fired_ts is not None,
                "action": describe_action(t.actions),
                "action_failed": t.action_failed,
            }
            for t in self._timers
        ]

    # ── Changes ──────────────────────────────────────────────────────────

    def add(
        self,
        delay_s: float = 0,
        description: str = "",
        probe: int | None = None,
        actions: list | None = None,
        user_id: str | None = None,
        before_end: bool = False,
        event: str | None = None,
        temp_c: float | None = None,
    ) -> CookTimer:
        """Add a timer: running if its cook is, else planned."""
        if probe is not None and not self._monitor.probe_configured(probe):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="timer_probe_not_configured",
                translation_placeholders={"probe": self._monitor.probe_label(probe)},
            )
        if sum((delay_s != 0, event is not None, temp_c is not None)) > 1 or (
            before_end and not delay_s
        ):
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="timer_one_trigger"
            )
        if temp_c is not None:
            event = TIMER_TEMPERATURE
        if event is None and delay_s <= 0:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="timer_no_duration"
            )
        if len(self._timers) >= MAX_TIMERS:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="too_many_timers",
                translation_placeholders={"max": str(MAX_TIMERS)},
            )
        timer = CookTimer(
            id=uuid.uuid4().hex[:12],
            description=(
                " ".join(description.split())[:MAX_TIMER_DESCRIPTION]
                or self._monitor.texts("timer_default")
            ),
            delay_s=float(delay_s),
            probe=probe,
            actions=actions or None,
            user_id=user_id,
            before_end=before_end,
            event=event,
            temp_c=temp_c,
        )
        self._timers.append(timer)
        if self._cooking(timer):
            self._begin(timer)
        self._changed()
        return timer

    def remove(self, timer_id: str) -> None:
        """Cancel a timer, or dismiss a finished one."""
        timer = next((t for t in self._timers if t.id == timer_id), None)
        if timer is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="timer_not_found"
            )
        self._drop(timer)
        if timer.fired_ts is not None:
            self._hass.async_create_task(
                self._hass.services.async_call(
                    "persistent_notification",
                    "dismiss",
                    {"notification_id": self._notification_id(timer)},
                )
            )
        self._changed()

    # ── Following the cook (the monitor notifies and saves after these) ──

    def cook_started(self) -> None:
        """Start the planned timers whose cook is now running."""
        for timer in self._timers:
            if not timer.started and self._cooking(timer):
                self._begin(timer)

    def cook_stopped(self) -> None:
        """Drop started timers whose cook has ended; planned ones stay."""
        for timer in [t for t in self._timers if t.started]:
            if not self._cooking(timer):
                self._drop(timer)

    def follow_cook(self) -> None:
        """After a reading or a change: move the timers that count back from the
        end to the latest prediction, and set off those whose event is here."""
        if self._start_unsub is not None:
            return   # Home Assistant is still starting: actions could not run yet
        for timer in list(self._timers):
            if not timer.started or timer.fired_ts is not None:
                continue
            if timer.before_end:
                self._aim(timer)
            elif timer.event:
                self._watch(timer)

    def _cooking(self, timer: CookTimer) -> bool:
        monitor = self._monitor
        if timer.probe is None or monitor.probe_mode == PROBE_MODE_COMBINED:
            return monitor.active
        return timer.probe < len(monitor.probe_active) and monitor.probe_active[timer.probe]

    def _slots(self, timer: CookTimer) -> list[int]:
        """The cooking probes a timer is about."""
        monitor = self._monitor
        if timer.probe is None or monitor.probe_mode == PROBE_MODE_COMBINED:
            return [i for i, active in enumerate(monitor.probe_active) if active]
        return [timer.probe]

    def _watch(self, timer: CookTimer) -> None:
        """Set an event timer off if its event is happening."""
        slot = self._event_slot(timer)
        if slot is None:
            return
        if self._monitor.probe_mode != PROBE_MODE_COMBINED:
            timer.event_probe = slot
        timer.due_ts = time.time()
        self._arm(timer)   # not directly: the caller may still be updating

    def _event_slot(self, timer: CookTimer) -> int | None:
        """The probe that shows the timer's event, if any.

        Combined, the probes share one piece of meat: the slowest speaks for it,
        and a temperature counts once the coldest has it.  Separate pieces: the
        first to show the event, but the target only once all have reached it.
        """
        monitor = self._monitor
        now = time.time()
        slots = self._slots(timer)
        fresh = [
            i for i in slots
            if monitor.predictors[i].readings
            and now - monitor.predictors[i].readings[-1][0] <= COMBINED_STALE_S
        ]
        if not fresh:
            return None
        combined = monitor.probe_mode == PROBE_MODE_COMBINED
        if timer.event == TIMER_TEMPERATURE:
            reached = [i for i in fresh if self._has_reached(monitor.predictors[i], timer.temp_c)]
            if combined and len(reached) < len(fresh):
                return None
            return reached[0] if reached else None

        results = {i: monitor.predictors[i].predict() for i in slots}
        if timer.event == "done" or combined:
            driver, phase = combined_driver(
                results,
                {i: monitor.predictors[i].current_temp for i in slots},
                monitor._last_reading_ts,
                now,
            )
            if timer.event == "done":
                return driver if phase == "done" else None
            fresh = [i for i in fresh if i == driver]
        return next((i for i in fresh if self._shows(timer.event, i, results[i])), None)

    @staticmethod
    def _has_reached(predictor, temp_c: float) -> bool:
        """Whether the meat has warmed up to a temperature.

        A probe is often still warm when it goes in, so early in the cook it must
        have been below the temperature first.
        """
        readings = predictor.readings
        temp_c -= 0.01   # °F converted back and forth
        return readings[-1][1] >= temp_c and (
            min(r[1] for r in readings) < temp_c
            or readings[-1][0] - readings[0][0] >= TIMER_END_MIN_COOK_S
        )

    def _shows(self, event: str, slot: int, result) -> bool:
        predictor = self._monitor.predictors[slot]
        if event == "stall":
            return predictor.stalled()
        if event == "unreachable":
            return result.phase == "unreachable"
        # "pull": the same moment as the warning on the card
        if result.phase in ("collecting", "done") or not has_carryover(predictor.cook_name):
            return False
        pull = pull_temp(predictor.target_temp, result.rate_per_minute)
        left = result.time_remaining_seconds
        return pull is not None and predictor.current_temp >= pull and (left is None or left <= 600)

    def _predicted_end(self, timer: CookTimer) -> tuple[float | None, bool, float]:
        """(when its cook reaches the target, whether it already has, the moment
        from which that prediction is trusted)."""
        monitor = self._monitor
        combined = monitor.probe_mode == PROBE_MODE_COMBINED
        slots = self._slots(timer)
        results = {i: monitor.predictors[i].predict() for i in slots}
        if not results:
            return None, False, 0
        # Separate pieces of meat: the last one to finish is unknown while one of
        # them has no prediction yet.  Combined follows what the card shows.
        if not combined and any(r.phase == "collecting" for r in results.values()):
            return None, False, 0
        driver, phase = combined_driver(
            results,
            {i: monitor.predictors[i].current_temp for i in slots},
            monitor._last_reading_ts,
            time.time(),
        )
        return (
            results[driver].eta_timestamp,
            phase == "done",
            _trusted_from(monitor.predictors[driver]),
        )

    def _aim(self, timer: CookTimer) -> None:
        """Set a before-the-end timer to the current prediction."""
        end, done, trusted_from = self._predicted_end(timer)
        now = time.time()
        if done:
            due = now
        elif end is None:
            due = None
        else:
            # A prediction that suddenly puts the timer in the past gets
            # TIMER_END_SETTLE seconds to prove itself: it may be a blip.
            settled = now + TIMER_END_SETTLE
            if timer.due_ts is not None:
                settled = min(settled, timer.due_ts)
            due = max(end - timer.delay_s, settled, trusted_from)
        timer.due_ts = due
        if due is None:
            self._disarm(timer)
        else:
            self._arm(timer)

    # ── Restart ──────────────────────────────────────────────────────────

    def load(self, saved: list | None) -> None:
        """Take over the stored timers; restore() sets them going."""
        for data in saved or []:
            try:
                timer = CookTimer.from_dict(data)
            except TypeError:
                _LOGGER.warning("Ignoring an unreadable stored timer")
                continue
            if (timer.before_end or timer.event) and timer.fired_ts is None:
                # The prediction predates the restart: wait for a new reading
                timer.due_ts = None
            if timer.probe is None or self._monitor.probe_configured(timer.probe):
                self._timers.append(timer)

    def restore(self) -> None:
        """Resume after a restart, once Home Assistant is up.

        Waiting matters for a timer that ran out in the meantime: its action
        needs the integration it controls.
        """
        self.cook_stopped()

        @callback
        def _resume(_event=None) -> None:
            self._start_unsub = None
            for timer in list(self._timers):
                if timer.due_ts is not None and timer.fired_ts is None:
                    self._arm(timer)

        if self._hass.is_running:
            _resume()
        elif self._timers:
            self._start_unsub = self._hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED, _resume
            )

    @callback
    def async_stop(self) -> None:
        """Unload: nothing may fire any more, the timers themselves are saved."""
        if self._start_unsub is not None:
            self._start_unsub()
            self._start_unsub = None
        for unsub in self._unsubs.values():
            unsub()
        self._unsubs.clear()

    # ── Running ──────────────────────────────────────────────────────────

    def _begin(self, timer: CookTimer) -> None:
        timer.started = True
        if timer.before_end:
            self._aim(timer)
            return
        if timer.event:
            self._watch(timer)
            return
        timer.due_ts = time.time() + timer.delay_s
        self._arm(timer)

    def _arm(self, timer: CookTimer) -> None:
        self._disarm(timer)

        @callback
        def _due(_now=None) -> None:
            self._unsubs.pop(timer.id, None)
            self._fire(timer)

        self._unsubs[timer.id] = async_call_later(
            self._hass, max(timer.due_ts - time.time(), 0), _due
        )

    def _drop(self, timer: CookTimer) -> None:
        self._timers.remove(timer)
        self._disarm(timer)

    def _disarm(self, timer: CookTimer) -> None:
        unsub = self._unsubs.pop(timer.id, None)
        if unsub is not None:
            unsub()

    def _changed(self) -> None:
        self._monitor._notify_entities()
        self._hass.async_create_task(self._monitor.async_save())

    @callback
    def _fire(self, timer: CookTimer) -> None:
        timer.fired_ts = time.time()
        # Only a restart makes a timer late.  A reminder is still useful then;
        # turning up a smoker hours after the fact may not be.
        too_late = timer.fired_ts - timer.due_ts > TIMER_ACTION_GRACE
        if timer.actions and too_late:
            timer.action_failed = True
        monitor = self._monitor
        self._hass.bus.async_fire(
            EVENT_TIMER_FINISHED,
            {
                "entry_id": monitor.entry.entry_id,
                "timer_id": timer.id,
                "description": timer.description,
                "probe_index": self._probe(timer),
                "cook_name": self._cook_name(timer),
                "event": timer.event,
            },
        )
        self._changed()
        self._hass.async_create_task(self._async_finish(timer, too_late))

    async def _async_finish(self, timer: CookTimer, too_late: bool) -> None:
        texts = self._monitor.texts
        # The reminder goes out first: an action may take its time.
        reminder = self._hass.async_create_task(
            self._async_notify(
                timer, texts("timer_action_skipped") if timer.actions and too_late else ""
            )
        )
        if timer.actions and not too_late:
            try:
                await self._async_run_actions(timer)
            except Exception as err:  # noqa: BLE001 — report whatever went wrong
                _LOGGER.warning("Action of timer '%s' failed: %s", timer.description, err)
                timer.action_failed = True
                await reminder
                await self._async_notify(timer, texts("timer_action_failed", error=str(err)))
                self._changed()
        await reminder

    async def _async_run_actions(self, timer: CookTimer) -> None:
        from homeassistant.core import Context
        from homeassistant.helpers import config_validation as cv
        from homeassistant.helpers.script import Script, async_validate_actions_config

        # Home Assistant silently skips an unavailable entity, so look first.
        missing = [
            entity_id
            for action in timer.actions
            for entity_id in _entity_ids(action)
            if (state := self._hass.states.get(entity_id)) is None
            or state.state == "unavailable"
        ]
        sequence = await async_validate_actions_config(
            self._hass, cv.SCRIPT_SCHEMA(deepcopy(timer.actions))
        )
        script = Script(self._hass, sequence, f"Timer {timer.description}", DOMAIN)
        await script.async_run(
            {
                "description": timer.description,
                "probe_index": self._probe(timer),
                "cook_name": self._cook_name(timer),
                "event": timer.event,
            },
            Context(user_id=timer.user_id),
        )
        if missing:
            raise HomeAssistantError(
                self._monitor.texts("timer_entity_unavailable", entity=", ".join(missing))
            )

    # ── Notifying ────────────────────────────────────────────────────────

    @staticmethod
    def _probe(timer: CookTimer) -> int | None:
        """The probe it belongs to, else the one that set it off."""
        return timer.probe if timer.probe is not None else timer.event_probe

    def _cook_name(self, timer: CookTimer) -> str:
        probe = self._probe(timer)
        if probe is None:
            return self._monitor.cook_name
        return self._monitor.probe_name[probe]

    def _reason(self, timer: CookTimer) -> str:
        """Why it went off."""
        texts = self._monitor.texts
        if timer.event == TIMER_TEMPERATURE:
            unit = display_unit(self._monitor.entry.data)
            temp = timer.temp_c * 9 / 5 + 32 if unit == "F" else timer.temp_c
            return texts("timer_event_temperature", temp=f"{round(temp, 1):g}°{unit}")
        if timer.event == "stall":
            return texts("timer_event_stall")
        if timer.event == "pull":
            return texts("timer_event_pull")
        if timer.event == "done":
            return texts("timer_event_done")
        if timer.event == "unreachable":
            return texts("timer_event_unreachable")
        return texts("timer_finished")

    @staticmethod
    def _notification_id(timer: CookTimer) -> str:
        return f"probe_ability_timer_{timer.id}"

    async def _async_notify(self, timer: CookTimer, problem: str) -> None:
        """Home Assistant notification plus a push to each configured phone."""
        monitor = self._monitor
        parts = [self._reason(timer)]
        name = self._cook_name(timer)
        if name not in (DEFAULT_COOK_NAME, "Custom"):
            parts.append(name)
        if self._probe(timer) is not None:
            parts.append(monitor.probe_label(self._probe(timer)))
        message = " · ".join(parts) + (f"\n{problem}" if problem else "")
        tag = self._notification_id(timer)
        calls = [(
            "persistent_notification", "create",
            {"title": timer.description, "message": message, "notification_id": tag},
        )]
        for service in timer_targets(monitor.entry.options):
            if not self._hass.services.has_service("notify", service):
                _LOGGER.warning("Timer reminder target notify.%s is not available", service)
                continue
            calls.append((
                "notify", service,
                {
                    "title": timer.description,
                    "message": message,
                    "data": {
                        "tag": tag,
                        # Deliver at once, also to a phone that is dozing or in a Focus
                        "ttl": 0,
                        "priority": "high",
                        "push": {"interruption-level": "time-sensitive"},
                    },
                },
            ))
        for domain, service, data in calls:
            try:
                await self._hass.services.async_call(domain, service, data, blocking=True)
            except Exception:  # noqa: BLE001 — one dead phone must not stop the others
                _LOGGER.warning("Timer reminder via %s.%s failed", domain, service, exc_info=True)
