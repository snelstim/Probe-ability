"""Probe-ability - Predictive meat thermometer for Home Assistant."""

from __future__ import annotations

__version__ = "0.13.6"

import json
import logging
import time
from copy import deepcopy
from pathlib import Path

from homeassistant.util import dt as dt_util

_BLUETOOTH_GRACE_SECONDS = 60  # Allow up to this long for a Bluetooth sensor to recover

import voluptuous as vol
from aiohttp import web

from homeassistant.components.http import HomeAssistantView, StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EVENT_CORE_CONFIG_UPDATE,
    EVENT_HOMEASSISTANT_STARTED,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import Event, HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.helpers.translation import async_get_translations

from .const import (
    ATTR_COOK_NAME,
    ATTR_TARGET_TEMP,
    AUTO_STOP_DELAY,
    AUTO_STOP_UNAVAILABLE_DELAY,
    CONF_AMBIENT_SENSOR,
    CONF_EXPORT_DATA,
    CONF_LIVE_ACTIVITY_AMBIENT,
    CONF_LIVE_ACTIVITY_TARGETS,
    CONF_SHARE_DATA,
    DATA_CUTS,
    DEFAULT_COOK_NAME,
    DEFAULT_LIVE_ACTIVITY_AMBIENT,
    DEFAULT_TARGET_TEMP,
    DOMAIN,
    EXPORT_SUBDIR,
    MAX_PROBES,
    MIN_READING_INTERVAL,
    PROBE_MODE_COMBINED,
    PROBE_MODE_INDIVIDUAL,
    PROBE_NAME_KEYS,
    PROBE_SENSOR_KEYS,
    SERVICE_ADD_TIMER,
    SERVICE_REMOVE_TIMER,
    SERVICE_SET_TARGET,
    SERVICE_START_COOK,
    SERVICE_STOP_COOK,
    STORAGE_VERSION,
    SUPABASE_KEY,
    SUPABASE_URL,
    TARGET_REACHED_TOLERANCE_C,
    TIMER_EVENTS,
    display_unit,
)
from .cuts import CutLibrary
from .live_activity import LiveActivityManager
from .ml_predictor import ml_predictor
from .predictor import CookPredictor
from .texts import Texts
from .timers import CookTimers
from .websocket_api import async_register as _async_register_websocket


def _to_celsius(value: float, unit: str) -> float:
    """Normalize a temperature reading to °C."""
    if unit in ("°F", "F", "fahrenheit"):
        return (value - 32) * 5 / 9
    return value


_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR]

# Configured through config entries only — nothing under `probe_ability:` in
# configuration.yaml (async_setup just registers the card's static files).
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_WWW_DIR = Path(__file__).parent / "www"
_URL_BASE = "/probe_ability"


class _CardFileView(HomeAssistantView):
    """Serves a file of the card that changes with an update of the integration.

    Its URL stays the same between versions, so the browser may keep a copy but
    has to ask whether it is still current (a 304 without content when it is).
    A static path cannot say so: it is either cached for a month or sent without
    Cache-Control, which leaves the browser free to guess.
    """

    requires_auth = False   # as static paths: the browser loads these without a token

    def __init__(self, fname: str) -> None:
        self.url = f"{_URL_BASE}/{fname}"
        self.name = f"{DOMAIN}:{fname}"
        self._path = _WWW_DIR / fname

    async def get(self, request: web.Request) -> web.FileResponse:
        return web.FileResponse(self._path, headers={"Cache-Control": "no-cache"})


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register the card's files and websocket commands, load the user's cuts."""
    await _async_load_cuts(hass)
    _async_register_websocket(hass)
    for fname in ("probe-ability-card.js", "cook_presets.json"):
        hass.http.register_view(_CardFileView(fname))
    icon = "probe-ability-icon.svg"
    if (_WWW_DIR / icon).exists():
        await hass.http.async_register_static_paths(
            [StaticPathConfig(f"{_URL_BASE}/{icon}", str(_WWW_DIR / icon), True)]
        )
    return True


async def _async_load_cuts(hass: HomeAssistant) -> None:
    """Load the custom / hidden cuts, and save them after every change."""
    presets = await hass.async_add_executor_job(
        lambda: json.loads((_WWW_DIR / "cook_presets.json").read_text(encoding="utf-8"))
    )
    store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.cuts")
    cuts = CutLibrary(presets, await store.async_load())
    cuts.listen(lambda: hass.async_create_task(store.async_save(cuts.to_dict())))
    hass.data[DATA_CUTS] = cuts


async def _async_load_texts(hass: HomeAssistant) -> Texts:
    """Backend strings in the server language (HA fills gaps from English)."""
    resources = await async_get_translations(
        hass, hass.config.language, "selector", {DOMAIN}
    )
    return Texts.from_resources(resources, DOMAIN)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Probe-ability from a config entry."""
    # Importing the compiled model (about 0.6 MB) blocks, so do it off the event
    # loop and before anything asks for a prediction.
    await hass.async_add_import_executor_job(ml_predictor.load)

    monitor = CookMonitor(hass, entry, await _async_load_texts(hass))
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = monitor

    # Follow a change of the server language (Settings → System → General)
    async def _async_core_config_updated(_event: Event) -> None:
        monitor.set_texts(await _async_load_texts(hass))

    entry.async_on_unload(
        hass.bus.async_listen(EVENT_CORE_CONFIG_UPDATE, _async_core_config_updated)
    )

    await monitor.async_load()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, monitor.async_save)
    )

    # Register services (once for the domain)
    if not hass.services.has_service(DOMAIN, SERVICE_START_COOK):
        _register_services(hass)

    # One update listener serves both flows: Reconfigure rewrites entry.data
    # and needs a reload; the options flow (Live Activity targets) is applied
    # in place so an active cook is not interrupted.  The reload must live
    # here — from HA 2026.12 a config flow may no longer reload an entry
    # itself (async_update_reload_and_abort) when it has an update listener.
    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))

    return True


async def _async_entry_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Apply a config-entry update from either flow.

    ⋮ → Reconfigure replaces ``entry.data`` (sensors, probes, names, unit,
    export / share flags).  The running monitor was built from the old data,
    so schedule a reload.  ⋮ → Configure only touches ``entry.options`` (Live
    Activity targets / ambient toggle); apply those in place — no reload, so an active cook
    keeps running.
    """
    monitor = _get_monitor(hass, entry.entry_id)
    if monitor is None:
        return
    if monitor.config_changed:
        hass.config_entries.async_schedule_reload(entry.entry_id)
        return
    monitor.live_activity.set_show_ambient(
        entry.options.get(CONF_LIVE_ACTIVITY_AMBIENT, DEFAULT_LIVE_ACTIVITY_AMBIENT), monitor
    )
    monitor.live_activity.set_targets(
        list(entry.options.get(CONF_LIVE_ACTIVITY_TARGETS, [])), monitor
    )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    monitor: CookMonitor = hass.data[DOMAIN].pop(entry.entry_id)
    await monitor.async_save()
    monitor.async_stop()

    # Unregister services if no entries left
    if not hass.data.get(DOMAIN):
        for service in (
            SERVICE_START_COOK,
            SERVICE_STOP_COOK,
            SERVICE_SET_TARGET,
            SERVICE_ADD_TIMER,
            SERVICE_REMOVE_TIMER,
        ):
            hass.services.async_remove(DOMAIN, service)

    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


def _get_monitor(hass: HomeAssistant, entry_id: str) -> CookMonitor | None:
    """Look up a monitor by entry_id."""
    return hass.data.get(DOMAIN, {}).get(entry_id)


def _get_first_monitor(hass: HomeAssistant) -> CookMonitor | None:
    """Get the first (or only) monitor — convenience for single-instance setups."""
    monitors = hass.data.get(DOMAIN, {})
    if monitors:
        return next(iter(monitors.values()))
    return None


def _timer_actions(value) -> list:
    """Check an action list but keep it as given.

    The validated form holds templates and timedeltas, which can't be stored;
    the timer validates again when it runs.
    """
    actions = value if isinstance(value, list) else [value]
    cv.SCRIPT_SCHEMA(deepcopy(actions))
    return actions


def _register_services(hass: HomeAssistant) -> None:
    """Register domain services."""

    async def handle_start_cook(call: ServiceCall) -> None:
        entry_id = call.data.get("entry_id")
        monitor = (
            _get_monitor(hass, entry_id) if entry_id else _get_first_monitor(hass)
        )
        if not monitor:
            _LOGGER.error("No Probe-ability instance found")
            return

        target = call.data.get(ATTR_TARGET_TEMP, DEFAULT_TARGET_TEMP)
        cook_name = call.data.get(ATTR_COOK_NAME, DEFAULT_COOK_NAME)
        probe_index = call.data.get("probe_index")
        probe_mode = call.data.get("probe_mode", PROBE_MODE_COMBINED)
        monitor.start_cook(
            target_temp=target,
            cook_name=cook_name,
            probe_index=probe_index,
            probe_mode=probe_mode,
        )

    async def handle_stop_cook(call: ServiceCall) -> None:
        entry_id = call.data.get("entry_id")
        monitor = (
            _get_monitor(hass, entry_id) if entry_id else _get_first_monitor(hass)
        )
        if not monitor:
            return
        probe_index = call.data.get("probe_index")
        monitor.stop_cook(probe_index=probe_index)

    async def handle_set_target(call: ServiceCall) -> None:
        entry_id = call.data.get("entry_id")
        monitor = (
            _get_monitor(hass, entry_id) if entry_id else _get_first_monitor(hass)
        )
        if not monitor:
            return
        probe_index = call.data.get("probe_index")
        monitor.set_target(call.data[ATTR_TARGET_TEMP], probe_index=probe_index)

    async def handle_add_timer(call: ServiceCall) -> None:
        entry_id = call.data.get("entry_id")
        monitor = (
            _get_monitor(hass, entry_id) if entry_id else _get_first_monitor(hass)
        )
        if not monitor:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="no_instance"
            )
        monitor.timers.add(
            call.data["duration"].total_seconds() if "duration" in call.data else 0,
            description=call.data.get("description", ""),
            probe=call.data.get("probe_index"),
            actions=call.data.get("actions"),
            user_id=call.context.user_id,
            before_end=call.data["before_end"],
            event=call.data.get("event"),
            temp_c=call.data.get("temperature"),
        )

    async def handle_remove_timer(call: ServiceCall) -> None:
        entry_id = call.data.get("entry_id")
        monitor = (
            _get_monitor(hass, entry_id) if entry_id else _get_first_monitor(hass)
        )
        if not monitor:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="no_instance"
            )
        monitor.timers.remove(call.data["timer_id"])

    hass.services.async_register(
        DOMAIN,
        SERVICE_START_COOK,
        handle_start_cook,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): cv.string,
                vol.Optional(ATTR_TARGET_TEMP, default=DEFAULT_TARGET_TEMP): vol.Coerce(
                    float
                ),
                vol.Optional(ATTR_COOK_NAME, default=DEFAULT_COOK_NAME): cv.string,
                vol.Optional("probe_index"): vol.All(
                    vol.Coerce(int), vol.Range(min=0, max=MAX_PROBES - 1)
                ),
                vol.Optional("probe_mode", default=PROBE_MODE_COMBINED): vol.In(
                    [PROBE_MODE_INDIVIDUAL, PROBE_MODE_COMBINED]
                ),
            }
        ),
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_STOP_COOK,
        handle_stop_cook,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): cv.string,
                vol.Optional("probe_index"): vol.All(
                    vol.Coerce(int), vol.Range(min=0, max=MAX_PROBES - 1)
                ),
            }
        ),
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_TARGET,
        handle_set_target,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): cv.string,
                vol.Required(ATTR_TARGET_TEMP): vol.Coerce(float),
                vol.Optional("probe_index"): vol.All(
                    vol.Coerce(int), vol.Range(min=0, max=MAX_PROBES - 1)
                ),
            }
        ),
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_ADD_TIMER,
        handle_add_timer,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): cv.string,
                # Exactly one of duration, event and temperature (see CookTimers.add)
                vol.Optional("duration"): cv.positive_time_period,
                vol.Optional("event"): vol.In(TIMER_EVENTS),
                vol.Optional("temperature"): vol.All(
                    vol.Coerce(float), vol.Range(min=-30, max=300)
                ),
                vol.Optional("before_end", default=False): cv.boolean,
                vol.Optional("description", default=""): cv.string,
                vol.Optional("probe_index"): vol.All(
                    vol.Coerce(int), vol.Range(min=0, max=MAX_PROBES - 1)
                ),
                vol.Optional("actions"): _timer_actions,
            }
        ),
    )

    hass.services.async_register(
        DOMAIN,
        SERVICE_REMOVE_TIMER,
        handle_remove_timer,
        schema=vol.Schema(
            {
                vol.Optional("entry_id"): cv.string,
                vol.Required("timer_id"): cv.string,
            }
        ),
    )


class CookMonitor:
    """Bridges HA sensor entities to the CookPredictor engine.

    Supports 1–4 internal temperature probes and two usage modes:
      - combined:    all probes track the same cook (e.g. brisket with probes
                     in different spots), sharing a single target temperature.
      - individual:  each probe is independent (e.g. 3 steaks at different
                     doneness levels), each with its own target and timer.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, texts: Texts) -> None:
        self.hass = hass
        self.entry = entry
        # entry.data is swapped in place by async_update_entry; remember what
        # this monitor was built from so the update listener can tell a
        # Reconfigure (needs a reload) from an options-only change (applied live).
        self._setup_data: dict = dict(entry.data)
        # User-facing backend strings (notifications, Live Activities, "Probe N")
        self.texts = texts

        # Determine how many probes are wired up in this config entry
        probe_count = self._probe_count()

        # Per-probe state (one entry per configured probe)
        self.predictors: list[CookPredictor] = [
            CookPredictor(target_temp=DEFAULT_TARGET_TEMP)
            for _ in range(probe_count)
        ]
        self.probe_active: list[bool] = [False] * probe_count
        self.probe_target: list[float] = [DEFAULT_TARGET_TEMP] * probe_count
        self.probe_name: list[str] = [DEFAULT_COOK_NAME] * probe_count
        self._last_reading_ts: list[float] = [0.0] * probe_count
        # Per probe: (monotonic time it went missing, seconds it may stay so)
        self._probe_gone: list[tuple[float, float] | None] = [None] * probe_count
        self._auto_stop_unsub: object | None = None

        # Runtime mode — set when a cook is started
        self.probe_mode: str = PROBE_MODE_COMBINED

        self._entities: list = []
        self._unsub_listeners: list = []
        self._store = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")

        # Companion-app Live Activities (opt-in via the options flow)
        self.live_activity = LiveActivityManager(
            hass,
            entry.entry_id,
            display_unit(entry.data),
            list(entry.options.get(CONF_LIVE_ACTIVITY_TARGETS, [])),
            _LOGGER,
            texts,
            show_ambient=entry.options.get(
                CONF_LIVE_ACTIVITY_AMBIENT, DEFAULT_LIVE_ACTIVITY_AMBIENT
            ),
        )

        # Reminders and timed actions
        self.timers = CookTimers(self)

    def set_texts(self, texts: Texts) -> None:
        """Switch to strings in a new server language."""
        self.texts = texts
        self.live_activity.set_texts(texts)

    # ── Public properties ────────────────────────────────────────────────

    @property
    def active(self) -> bool:
        """True if any probe is currently active."""
        return any(self.probe_active)

    @property
    def cook_name(self) -> str:
        """Return name of the first active probe (or first probe)."""
        for i, active in enumerate(self.probe_active):
            if active:
                return self.probe_name[i]
        return self.probe_name[0]

    # Kept for backward compat — sensors that only know about probe 0
    @property
    def predictor(self) -> CookPredictor:
        return self.predictors[0]

    @property
    def config_changed(self) -> bool:
        """True once entry.data no longer matches what this monitor was built from."""
        return dict(self.entry.data) != self._setup_data

    # ── Configuration helpers ────────────────────────────────────────────

    def _probe_count(self) -> int:
        """Number of probe slots in use: the highest configured probe number.

        Slots below it that are empty still count (see _probe_sensors), so
        probes 1 and 4 alone give 4.
        """
        return len(self._probe_sensors())

    def _probe_sensors(self) -> list[str | None]:
        """Internal sensor entity_id per probe slot, None where the slot is empty.

        A probe's index is its slot in the config flow (internal_sensor_N →
        N-1), so "probe 4" is index 3 even when probes 2 and 3 are not
        configured — the same number the entities, the services and the card
        use.  Trailing empty slots are dropped, so a contiguous setup is
        exactly as long as its probe count.
        """
        sensors: list[str | None] = [
            self.entry.data.get(key) or None for key in PROBE_SENSOR_KEYS
        ]
        while len(sensors) > 1 and sensors[-1] is None:
            sensors.pop()
        return sensors

    @property
    def probe_sensors(self) -> list[str | None]:
        """Internal sensor entity_id per probe slot, None for an empty slot."""
        return self._probe_sensors()

    def probe_configured(self, index: int) -> bool:
        """True if probe slot `index` has a sensor."""
        sensors = self._probe_sensors()
        return 0 <= index < len(sensors) and sensors[index] is not None

    @property
    def probe_labels(self) -> list[str | None]:
        """User-given probe names ("Green" …) aligned with _probe_sensors().

        None for a probe that has no name (or an empty slot); the card then
        shows its localised "Probe N".
        """
        return [
            (self.entry.data.get(name_key) or "").strip() or None
            if self.entry.data.get(sensor_key)
            else None
            for sensor_key, name_key in zip(
                PROBE_SENSOR_KEYS[: self._probe_count()], PROBE_NAME_KEYS
            )
        ]

    def probe_label(self, index: int) -> str:
        """Display name for probe `index`: its configured name, else "Probe N"."""
        labels = self.probe_labels
        if index < len(labels) and labels[index]:
            return labels[index]
        return self.texts("probe_n", n=index + 1)

    def _sensor_recently_valid(self, state) -> bool:
        """True if the sensor transitioned to its current (bad) state recently.

        Bluetooth sensors can drop to unavailable for a few seconds during
        normal operation.  If the state changed less than _BLUETOOTH_GRACE_SECONDS
        ago we allow the start to proceed rather than blocking the cook.
        """
        age = (dt_util.utcnow() - state.last_changed).total_seconds()
        return age < _BLUETOOTH_GRACE_SECONDS

    def _probe_sensor_ok(self, probe_index: int) -> bool:
        """True if the sensor for this probe exists and is reporting a non-zero numeric value.

        A reading of exactly 0.0 is treated as invalid — disconnected probes
        report a static 0 rather than "unavailable". Real probes never settle
        permanently at 0; frozen meat reads negative and room-temp reads positive.

        Brief Bluetooth dropouts (unavailable/unknown for < 60 s) are allowed.
        """
        sensors = self._probe_sensors()
        if probe_index >= len(sensors) or sensors[probe_index] is None:
            return False
        entity_id = sensors[probe_index]
        state = self.hass.states.get(entity_id)
        if not state:
            return False
        if state.state in ("unavailable", "unknown"):
            if self._sensor_recently_valid(state):
                _LOGGER.warning(
                    "Probe %d sensor %s is temporarily %s — allowing start (Bluetooth grace period)",
                    probe_index + 1, entity_id, state.state,
                )
                return True
            return False
        try:
            return float(state.state) != 0.0
        except (ValueError, TypeError):
            return False

    def _ambient_sensor_ok(self) -> bool:
        """True if the ambient sensor exists and is reporting a non-zero numeric value.

        Brief Bluetooth dropouts (unavailable/unknown for < 60 s) are allowed.
        """
        entity_id = self.entry.data[CONF_AMBIENT_SENSOR]
        state = self.hass.states.get(entity_id)
        if not state:
            _LOGGER.warning("Ambient sensor %s not found in HA states", entity_id)
            return False
        if state.state in ("unavailable", "unknown"):
            if self._sensor_recently_valid(state):
                _LOGGER.warning(
                    "Ambient sensor %s is temporarily %s — allowing start (Bluetooth grace period)",
                    entity_id, state.state,
                )
                return True
            _LOGGER.warning("Ambient sensor %s is %s", entity_id, state.state)
            return False
        try:
            val = float(state.state)
        except (ValueError, TypeError):
            _LOGGER.warning(
                "Ambient sensor %s has non-numeric state: %r", entity_id, state.state
            )
            return False
        if val == 0.0:
            _LOGGER.warning(
                "Ambient sensor %s is reporting 0 — probe may not be connected",
                entity_id,
            )
            return False
        return True

    def _probe_gone_delay(self, probe_index: int) -> float | None:
        """Seconds this probe may stay as it is before it counts as gone.

        None while it is reporting a temperature.
        """
        sensors = self._probe_sensors()
        entity_id = sensors[probe_index] if probe_index < len(sensors) else None
        state = self.hass.states.get(entity_id) if entity_id else None
        try:
            value = float(state.state)
        except (AttributeError, ValueError, TypeError):
            return AUTO_STOP_UNAVAILABLE_DELAY  # missing, unavailable, unknown
        return AUTO_STOP_DELAY if value == 0.0 else None

    def _update_probe_gone(self) -> None:
        """Track when each active probe first went missing."""
        now = time.monotonic()
        for i in range(len(self.predictors)):
            delay = self._probe_gone_delay(i) if self.probe_active[i] else None
            if delay is None:
                self._probe_gone[i] = None
            elif self._probe_gone[i] is None or self._probe_gone[i][1] != delay:
                # Unavailable and reading 0 each get their own full delay
                _LOGGER.debug("Probe %d gone — auto-stop watch started", i + 1)
                self._probe_gone[i] = (now, delay)

    def _auto_stop_due(self) -> float | None:
        """Monotonic time the cook should auto-stop; None while a probe reports."""
        due: list[float] = []
        for i, active in enumerate(self.probe_active):
            if not active:
                continue
            gone = self._probe_gone[i]
            if gone is None:
                return None
            due.append(gone[0] + gone[1])
        return max(due, default=None)

    @callback
    def _cancel_auto_stop(self) -> None:
        if self._auto_stop_unsub is not None:
            self._auto_stop_unsub()
            self._auto_stop_unsub = None

    @callback
    def _arm_auto_stop(self) -> None:
        """(Re)set the auto-stop timer to match the current sensor states.

        The timer is needed because a thermometer that is switched off sends no
        further state changes to react to.
        """
        self._cancel_auto_stop()
        self._update_probe_gone()
        due = self._auto_stop_due()
        if due is not None:
            self._auto_stop_unsub = async_call_later(
                self.hass, max(due - time.monotonic(), 0), self._check_auto_stop
            )

    @callback
    def _check_auto_stop(self, _now=None) -> None:
        """Auto-stop if all active probes have been gone long enough."""
        self._auto_stop_unsub = None
        self._update_probe_gone()
        due = self._auto_stop_due()
        if due is None:
            return
        if due > time.monotonic():
            self._arm_auto_stop()
            return
        active_indices = [i for i, a in enumerate(self.probe_active) if a]
        labels = ", ".join(self.probe_label(i) for i in active_indices)
        _LOGGER.warning(
            "Auto-stopping cook '%s' — all probes (%s) have been disconnected",
            self.cook_name,
            labels,
        )
        self.hass.async_create_task(
            self.hass.services.async_call(
                "persistent_notification",
                "create",
                {
                    "title": self.texts("auto_stop_title"),
                    "message": self.texts(
                        "auto_stop_message", cook=self.cook_name, probes=labels
                    ),
                    "notification_id": f"probe_ability_auto_stop_{self.entry.entry_id}",
                },
            )
        )
        self.stop_cook()

    # ── Lifecycle ────────────────────────────────────────────────────────

    async def async_load(self) -> None:
        """Load persisted state."""
        data = await self._store.async_load()
        self.timers.load((data or {}).get("timers"))
        self._restore_cook(data)
        self.timers.restore()

    def _restore_cook(self, data: dict | None) -> None:
        """Resume the cook that was running, if any."""
        if not data or not data.get("active"):
            return

        try:
            self.probe_mode = data.get("probe_mode", PROBE_MODE_COMBINED)

            # New format: list of per-probe dicts
            if "probes" in data:
                probe_count = self._probe_count()
                probes = data["probes"][:probe_count]  # guard against shrunk config
                self.predictors = [
                    CookPredictor.from_dict(p["predictor"]) for p in probes
                ]
                self.probe_active = [p.get("active", False) for p in probes]
                self.probe_target = [p.get("target", DEFAULT_TARGET_TEMP) for p in probes]
                self.probe_name = [p.get("name", DEFAULT_COOK_NAME) for p in probes]
                # Guard against a grown config (a probe added while a cook was
                # active): pad the per-probe lists so every configured probe
                # gets its entities and can still be started.
                for _ in range(probe_count - len(probes)):
                    self.predictors.append(CookPredictor(target_temp=DEFAULT_TARGET_TEMP))
                    self.probe_active.append(False)
                    self.probe_target.append(DEFAULT_TARGET_TEMP)
                    self.probe_name.append(DEFAULT_COOK_NAME)
                self._last_reading_ts = [0.0] * len(self.predictors)
                self._probe_gone = [None] * len(self.predictors)
                # A cook saved on a slot that has no sensor can never get a
                # reading (a save from before slot numbering — probes 1 and 4
                # used to be stored as 0 and 1 — or a probe cleared while it
                # was cooking).  Drop it rather than show a frozen tile.
                for i, active in enumerate(self.probe_active):
                    if active and not self.probe_configured(i):
                        _LOGGER.warning(
                            "Dropping restored cook on probe %d: no sensor is "
                            "configured for that probe",
                            i + 1,
                        )
                        self.probe_active[i] = False
                        self.predictors[i].reset()

            # Legacy format: single predictor (v1 saves)
            elif "predictor" in data:
                self.predictors[0] = CookPredictor.from_dict(data["predictor"])
                self.probe_active[0] = True
                self.probe_target[0] = self.predictors[0].target_temp
                self.probe_name[0] = data.get("cook_name", DEFAULT_COOK_NAME)
                self.predictors[0].cook_name = self.probe_name[0]

            if self.active:
                self._start_listening()
                self._arm_auto_stop()
                self._schedule_live_activity_restore()
                _LOGGER.info(
                    "Restored active cook (mode=%s, probes=%s)",
                    self.probe_mode,
                    sum(self.probe_active),
                )
        except (KeyError, TypeError, ValueError):
            _LOGGER.warning("Could not restore cook state; starting idle")

    def register_entity(self, entity) -> None:
        """Register a sensor entity for state updates."""
        self._entities.append(entity)

    def _schedule_live_activity_restore(self) -> None:
        """Re-push the Live Activity for a restored cook.

        During boot the notify.mobile_app_* services may not be registered
        yet, so wait for HA to finish starting.  The tag is stable, so this is
        an update if the activity survived the restart and a fresh start if
        it expired.
        """
        if not self.live_activity.enabled:
            return

        @callback
        def _restore(_event: Event | None = None) -> None:
            if self.active:
                self.live_activity.refresh(self, force=True)

        if self.hass.is_running:
            _restore()
        else:
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _restore)

    # ── Cook control ─────────────────────────────────────────────────────

    def start_cook(
        self,
        target_temp: float,
        cook_name: str = DEFAULT_COOK_NAME,
        probe_index: int | None = None,
        probe_mode: str = PROBE_MODE_COMBINED,
    ) -> None:
        """Start a cook.

        Combined mode (probe_index=None): activate all probes with the same target.
        Individual mode (probe_index given): activate only that one probe.
        """
        # Pre-flight validation — raise before any state mutation so the
        # HA frontend shows a red notification toast to the user.
        if not self._ambient_sensor_ok():
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="ambient_unavailable",
            )

        indices: list[int]
        sensors = self._probe_sensors()
        if probe_mode == PROBE_MODE_INDIVIDUAL and probe_index is not None:
            # An index outside the configured slots (a card built for four
            # probes on a two-probe instance, or probe 2 when only 1 and 4
            # are set up) is a configuration problem, not a sensor problem.
            if not self.probe_configured(probe_index):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="probe_not_configured",
                    translation_placeholders={
                        "probe": self.probe_label(probe_index),
                    },
                )
            if not self._probe_sensor_ok(probe_index):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="probe_unavailable",
                    translation_placeholders={
                        "probe": self.probe_label(probe_index),
                        "sensor_id": sensors[probe_index],
                    },
                )
            indices = [probe_index]
        else:
            # Combined: only start probes that are currently reachable.
            # Empty slots are skipped silently — only a configured probe
            # whose sensor is down is worth a warning.
            configured = [i for i, sensor_id in enumerate(sensors) if sensor_id]
            indices = [i for i in configured if self._probe_sensor_ok(i)]
            if not indices:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="no_probes_available",
                )
            for skipped in set(configured) - set(indices):
                _LOGGER.warning(
                    "Probe %d sensor unavailable — skipping for this cook",
                    skipped + 1,
                )

        self.probe_mode = probe_mode
        cuts = self.hass.data.get(DATA_CUTS)
        model_name = cuts.model_name(cook_name) if cuts else cook_name

        for i in indices:
            if i >= len(self.predictors):
                continue
            self.predictors[i] = CookPredictor(target_temp=target_temp)
            self.predictors[i].cook_name = model_name
            self.predictors[i]._start_temp = None
            self.probe_active[i] = True
            self.probe_target[i] = target_temp
            self.probe_name[i] = cook_name
            self._last_reading_ts[i] = 0.0
            self._probe_gone[i] = None

        self.timers.cook_started()
        self._start_listening()
        self._arm_auto_stop()
        self._notify_entities()
        self.live_activity.refresh(self, force=True)
        self.hass.async_create_task(self.async_save())

    def stop_cook(self, probe_index: int | None = None) -> None:
        """Stop a cook.

        probe_index=None: stop all probes.
        probe_index=i: stop only probe i (individual mode).
        """
        indices = (
            list(range(len(self.predictors)))
            if probe_index is None
            else [probe_index]
        )

        # Snapshot readings BEFORE resetting predictors so async tasks
        # (export / share) still have the data when they actually run.
        want_export = self.entry.data.get(CONF_EXPORT_DATA)
        want_share = self.entry.data.get(CONF_SHARE_DATA)
        if want_export or want_share:
            for i in indices:
                if i >= len(self.predictors):
                    continue
                if not self.probe_active[i] or not self.predictors[i].readings:
                    continue
                pred = self.predictors[i]
                # Use the peak temperature across all readings rather than
                # the current reading.  If the probe was physically removed
                # before stop_cook was called the current reading drops to 0,
                # which would incorrectly mark the cook as not having reached
                # target even when it clearly did earlier in the session.
                peak_temp = max(
                    (ti for _, ti, _ in pred.readings if ti > 0),
                    default=0.0,
                )
                # Tolerance: a peak within probe accuracy of the target is a
                # completed cook, and retrain.py drops reached_target=false
                # exports — a strict compare would silently discard them.
                reached = peak_temp >= pred.target_temp - TARGET_REACHED_TOLERANCE_C
                readings_snapshot = list(pred.readings)  # snapshot once, shared by both tasks

                if want_export:
                    self.hass.async_create_task(
                        self._async_export_csv(
                            probe_index=i,
                            readings=readings_snapshot,
                            target_temp=pred.target_temp,
                            reached_target=reached,
                            # Never a custom cut's own name: retraining needs one
                            # the model knows, and the shared data stays anonymous
                            cook_name=pred.cook_name or self.probe_name[i],
                            display_name=self.probe_name[i],
                            pulled_at=pred.pulled_at_c,
                            rest_peak=pred.rest_peak_c,
                            target_history=pred.target_history,
                        )
                    )

                # Share if probe reached target OR got within the carryover
                # margin of it (≤12°C below).  Wired probes are typically
                # removed from the meat when it comes off the heat, so the
                # probe reading never crosses the target even though the cook
                # completed correctly via carryover.  12°C covers the maximum
                # carryover estimate (8°C) with 4°C headroom.
                close_to_target = peak_temp >= pred.target_temp - 12 and peak_temp > 0
                if close_to_target and want_share:
                    self.hass.async_create_task(
                        self._async_share_cook(
                            readings=readings_snapshot,
                            target_temp=pred.target_temp,
                            cook_name=pred.cook_name or self.probe_name[i],
                            reached_target=reached,
                            pulled_at=pred.pulled_at_c,
                            rest_peak=pred.rest_peak_c,
                            target_history=pred.target_history,
                        )
                    )

        for i in indices:
            if i >= len(self.predictors):
                continue
            self.probe_active[i] = False
            self.predictors[i].reset()
            self.probe_name[i] = DEFAULT_COOK_NAME
            self._last_reading_ts[i] = 0.0
            self._probe_gone[i] = None

        self.timers.cook_stopped()
        self.timers.follow_cook()   # without a stopped probe the rest may end sooner
        # Stop listening only when all probes are idle
        if not self.active:
            self._stop_listening()
        # Cancels the timer when idle; otherwise re-evaluates the remaining probes
        self._arm_auto_stop()

        self._notify_entities()
        # Reconcile: clears the activities of probes that are no longer active
        self.live_activity.refresh(self)
        self.hass.async_create_task(self.async_save())

    async def _async_export_csv(
        self,
        probe_index: int,
        readings: list[tuple[float, float, float]],
        target_temp: float,
        reached_target: bool,
        cook_name: str = DEFAULT_COOK_NAME,
        pulled_at: float | None = None,
        rest_peak: float | None = None,
        target_history: list | None = None,
        display_name: str | None = None,
    ) -> None:
        """Write cook readings to a CSV file for model fine-tuning.

        The file lands in <config_dir>/probe_ability_exports/ with a
        timestamp + probe number in the name so runs never overwrite each other.

        Format
        ------
        Lines beginning with ``#`` are metadata and can be skipped by most
        tools (pandas: ``comment='#'``, Excel: ignore manually).
        Data columns: elapsed_s, internal_temp_c, ambient_temp_c, predicted_remaining_s, confidence.

        predicted_remaining_s and confidence are generated by replaying the cook
        through a fresh predictor instance — they reproduce the exact estimates
        shown live on the card (empty during the initial collecting phase).
        """
        import csv
        import json
        import os
        from datetime import datetime

        if not readings:
            return

        export_dir = os.path.join(self.hass.config.config_dir, EXPORT_SUBDIR)
        now_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"cook_{now_str}_probe{probe_index + 1}.csv"
        filepath = os.path.join(export_dir, filename)

        probe_mode = self.probe_mode
        t0 = readings[0][0]

        # Runs in the executor: the replay evaluates the model for every reading,
        # which takes far too long for the event loop.
        def _write() -> None:
            # Replay predictions: feed readings one-by-one into a fresh predictor
            # to reproduce the live estimates shown on the card.
            replay = CookPredictor(target_temp=target_temp)
            replay.cook_name = cook_name   # the meat encoding shapes the ML estimate
            predicted: list[tuple[float | None, str | None]] = []
            for ts, internal, ambient in readings:
                replay.add_reading(ts, internal, ambient)
                result = replay.predict()
                predicted.append((
                    round(result.time_remaining_seconds, 1)
                    if result.time_remaining_seconds is not None
                    else None,
                    result.confidence,
                ))

            os.makedirs(export_dir, exist_ok=True)
            with open(filepath, "w", newline="", encoding="utf-8") as fh:
                fh.write("# probe_ability_export_version: 5\n")
                fh.write(f"# integration_version: {__version__}\n")
                fh.write(f"# probe_index: {probe_index}\n")
                fh.write(f"# probe_mode: {probe_mode}\n")
                fh.write(f"# cook_name: {cook_name}\n")
                if display_name and display_name != cook_name:
                    fh.write(f"# display_name: {display_name}\n")
                fh.write(f"# target_temp_c: {target_temp}\n")
                if target_history:
                    fh.write(f"# target_history: {json.dumps(target_history)}\n")
                fh.write(f"# reached_target: {str(reached_target).lower()}\n")
                if pulled_at is not None:
                    fh.write(f"# pulled_at_c: {pulled_at}\n")
                if rest_peak is not None:
                    fh.write(f"# rest_peak_c: {rest_peak}\n")
                fh.write(f"# total_readings: {len(readings)}\n")
                fh.write(f"# export_timestamp: {datetime.now().isoformat()}\n")
                writer = csv.writer(fh)
                writer.writerow(["elapsed_s", "internal_temp_c", "ambient_temp_c", "predicted_remaining_s", "confidence"])
                for (ts, internal, ambient), (remaining, confidence) in zip(readings, predicted):
                    writer.writerow([
                        round(ts - t0, 1),
                        round(internal, 2),
                        round(ambient, 2),
                        remaining if remaining is not None else "",
                        confidence if confidence is not None else "",
                    ])

        await self.hass.async_add_executor_job(_write)
        _LOGGER.info(
            "Cook data exported: %s (%d readings, reached_target=%s)",
            filename, len(readings), reached_target,
        )

    async def _async_share_cook(
        self,
        readings: list[tuple[float, float, float]],
        target_temp: float,
        cook_name: str,
        reached_target: bool = True,
        pulled_at: float | None = None,
        rest_peak: float | None = None,
        target_history: list | None = None,
    ) -> None:
        """POST anonymised cook data to Supabase (fire-and-forget, silent on failure).

        Called when the probe reached the target temperature OR got within the
        carryover margin of it (wired probes are typically removed before the
        meat fully crosses the target).  No personal data is sent — no HA URL,
        no user ID, no device ID.
        """
        import statistics

        import aiohttp
        from homeassistant.helpers.aiohttp_client import async_get_clientsession

        if not readings:
            return

        _LOGGER.info(
            "Probe-ability: uploading cook '%s' (%d readings) to shared dataset",
            cook_name,
            len(readings),
        )

        t0 = readings[0][0]
        duration_s = int(readings[-1][0] - t0)
        ambient_values = [r[2] for r in readings]
        ambient_median = round(statistics.median(ambient_values), 1)

        # Downsample to ≤200 readings to keep the payload small
        step = max(1, len(readings) // 200)
        sampled = readings[::step]

        payload = {
            "cook_name":          cook_name,
            "target_temp_c":      round(target_temp, 1),
            "reached_target":     reached_target,
            "ambient_median_c":   ambient_median,
            "duration_s":         duration_s,
            "reading_count":      len(readings),
            "integration_version": __version__,
            # Rest data only when a rest was detected; target history whenever
            # there is one (always, after the first reading).
            **({"pulled_at_c": round(pulled_at, 1)} if pulled_at is not None else {}),
            **({"rest_peak_c": round(rest_peak, 1)} if rest_peak is not None else {}),
            **({"target_history": target_history} if target_history else {}),
            "readings": [
                [round(r[0] - t0, 1), round(r[1], 2), round(r[2], 2)]
                for r in sampled
            ],
        }

        url = f"{SUPABASE_URL}/rest/v1/cooks"
        headers = {
            "apikey":        SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Content-Type":  "application/json",
            "Prefer":        "return=minimal",
        }

        try:
            session = async_get_clientsession(self.hass)
            timeout = aiohttp.ClientTimeout(total=15)
            async with session.post(
                url, json=payload, headers=headers, timeout=timeout
            ) as resp:
                if resp.status not in (200, 201):
                    body = await resp.text()
                    _LOGGER.warning(
                        "Probe-ability: cook share returned HTTP %s: %s",
                        resp.status,
                        body[:200],
                    )
                else:
                    _LOGGER.info(
                        "Probe-ability: shared cook '%s' (%d readings) — OK",
                        cook_name,
                        len(readings),
                    )
        except Exception:  # noqa: BLE001
            _LOGGER.warning(
                "Probe-ability: cook share failed", exc_info=True
            )

    def set_target(self, target_temp: float, probe_index: int | None = None) -> None:
        """Update target temperature mid-cook."""
        indices = (
            list(range(len(self.predictors)))
            if probe_index is None
            else [probe_index]
        )
        for i in indices:
            if i < len(self.predictors):
                self.predictors[i].target_temp = target_temp
                self.probe_target[i] = target_temp
        self.timers.follow_cook()
        self._notify_entities()
        self.live_activity.refresh(self, force=True)

    # ── Internal state management ────────────────────────────────────────

    @callback
    def _notify_entities(self) -> None:
        """Tell sensor entities to refresh."""
        for entity in self._entities:
            entity.async_write_ha_state()

    def _start_listening(self) -> None:
        """Subscribe to sensor state changes for all probes + ambient."""
        self._stop_listening()
        watched = [sensor_id for sensor_id in self._probe_sensors() if sensor_id]
        watched.append(self.entry.data[CONF_AMBIENT_SENSOR])
        self._unsub_listeners.append(
            async_track_state_change_event(
                self.hass, watched, self._async_on_state_change
            )
        )

    @callback
    def _stop_listening(self) -> None:
        """Remove state listeners."""
        for unsub in self._unsub_listeners:
            unsub()
        self._unsub_listeners.clear()

    @callback
    def async_stop(self) -> None:
        """Clean up on unload."""
        self._cancel_auto_stop()
        self._stop_listening()
        self.timers.async_stop()

    @callback
    def _async_on_state_change(self, event: Event) -> None:
        """Handle sensor state change — route readings to the correct probe."""
        if not self.active:
            return

        # First: switching the thermometer off takes the ambient sensor with it,
        # which returns early below
        self._arm_auto_stop()

        now = time.time()
        probe_sensors = self._probe_sensors()
        ambient_state = self.hass.states.get(self.entry.data[CONF_AMBIENT_SENSOR])
        if not ambient_state:
            return

        try:
            ambient_unit = ambient_state.attributes.get("unit_of_measurement", "°C")
            ambient = _to_celsius(float(ambient_state.state), ambient_unit)
        except (ValueError, TypeError):
            return

        # Update each active probe that has passed its debounce threshold
        reading_added = False
        for i, sensor_id in enumerate(probe_sensors):
            if sensor_id is None or not self.probe_active[i]:
                continue
            if now - self._last_reading_ts[i] < MIN_READING_INTERVAL:
                continue

            internal_state = self.hass.states.get(sensor_id)
            if not internal_state:
                continue

            try:
                internal_unit = internal_state.attributes.get("unit_of_measurement", "°C")
                internal = _to_celsius(float(internal_state.state), internal_unit)
            except (ValueError, TypeError):
                continue

            self.predictors[i].add_reading(now, internal, ambient)
            self._last_reading_ts[i] = now
            reading_added = True

        if reading_added:
            self.timers.follow_cook()
        self._notify_entities()
        # Only re-evaluate the Live Activity when a probe reading was actually
        # recorded — this handler also fires for every ambient sensor change.
        if reading_added:
            self.live_activity.refresh(self)

    async def async_save(self, _event: Event | None = None) -> None:
        """Persist state to disk."""
        await self._store.async_save(
            {
                "active": self.active,
                "probe_mode": self.probe_mode,
                "timers": self.timers.to_list(),
                "probes": [
                    {
                        "active": active,
                        "target": target,
                        "name": name,
                        "predictor": pred.to_dict(),
                    }
                    for active, target, name, pred in zip(
                        self.probe_active,
                        self.probe_target,
                        self.probe_name,
                        self.predictors,
                    )
                ],
            }
        )
