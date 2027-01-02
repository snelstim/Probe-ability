"""Sensor entities for Probe-ability."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONF_AMBIENT_SENSOR, DEFAULT_COOK_NAME, DOMAIN, PROBE_MODE_COMBINED, display_unit
from .predictor import COMBINED_STALE_S, combined_driver
from .predictor import has_carryover as _has_carryover
from .predictor import pull_temp as _pull_temp

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up sensor entities — one pair (time remaining + ETA) per configured probe.

    Probes are numbered by config slot, so probes 1 and 4 alone give the
    probe-1 pair and the probe-4 pair; the empty slots 2 and 3 get nothing.
    """
    monitor = hass.data[DOMAIN][entry.entry_id]
    configured = [monitor.probe_configured(i) for i in range(len(monitor.predictors))]

    # Entities of a probe that is no longer configured (cleared, or numbered
    # differently before slot numbering) would otherwise linger forever.
    _remove_stale_probe_entities(hass, entry.entry_id, configured)

    entities: list[SensorEntity] = []
    for i, is_configured in enumerate(configured):
        if not is_configured:
            continue
        tr = CookTimeRemainingSensor(monitor, entry, probe_index=i)
        eta = CookETASensor(monitor, entry, probe_index=i)
        entities.extend([tr, eta])
        monitor.register_entity(tr)
        monitor.register_entity(eta)

    async_add_entities(entities)


# unique_id suffix per probe index (probe 0 has no suffix)
_PROBE_SUFFIX = {0: "", 1: "_2", 2: "_3", 3: "_4"}
# Suffix appended to the entity translation_key so each probe gets its own
# localised name (see the "entity" section of translations/en.json).
_PROBE_KEY_SUFFIX = {0: "", 1: "_probe2", 2: "_probe3", 3: "_probe4"}

# Tail of a per-probe unique_id after the entry_id: "_time_remaining", "_eta",
# "_time_remaining_2", "_eta_4", ...  (the _PROBE_SUFFIX scheme).
_PROBE_UNIQUE_ID_TAIL = re.compile(r"_(?:time_remaining|eta)(?:_(?P<probe_no>\d+))?")


def probe_index_of(entry_id: str, unique_id: str) -> int | None:
    """Return the probe index a per-probe sensor unique_id belongs to.

    None when ``unique_id`` is not one of this entry's per-probe sensors.
    """
    if not unique_id.startswith(entry_id):
        return None
    match = _PROBE_UNIQUE_ID_TAIL.fullmatch(unique_id, len(entry_id))
    if match is None:
        return None
    probe_no = match.group("probe_no")
    return int(probe_no) - 1 if probe_no else 0


def _remove_stale_probe_entities(
    hass: HomeAssistant, entry_id: str, configured: list[bool]
) -> None:
    """Delete registry entries of probes that have no sensor configured.

    Home Assistant only purges an entry's registry entities when the whole
    config entry is deleted.  Two things leave per-probe sensors behind
    otherwise: a probe cleared via Reconfigure, and the switch to slot
    numbering — a setup with probes 1 and 4 used to create the *probe 2*
    entities for probe 4, which are now the probe 4 entities.
    """
    registry = er.async_get(hass)
    for reg_entry in er.async_entries_for_config_entry(registry, entry_id):
        index = probe_index_of(entry_id, reg_entry.unique_id)
        if index is None or (index < len(configured) and configured[index]):
            continue
        _LOGGER.info(
            "Removing %s: probe %s is not configured",
            reg_entry.entity_id,
            index + 1,
        )
        registry.async_remove(reg_entry.entity_id)


# Pull temperature (carryover-adjusted) lives in predictor.py — HA-free, unit-tested.


# The attributes _prediction_attrs may set.
_PREDICTION_KEYS = (
    "phase", "confidence", "prediction_model", "readings_count", "collect_progress",
    "collect_waiting_rise", "rate_c_per_minute", "message", "pull_temp",
    "pulled_at", "rest_peak",
)


def _prediction_attrs(predictor, result) -> dict:
    """The attributes describing one probe's prediction."""
    attrs = {
        "phase": result.phase,
        "confidence": result.confidence,
        "prediction_model": result.prediction_model,
        "readings_count": len(predictor.readings),
    }
    if result.phase == "collecting":
        attrs["collect_progress"] = predictor.collect_progress
        attrs["collect_waiting_rise"] = predictor.collecting_waiting_for_rise
    if result.rate_per_minute is not None:
        attrs["rate_c_per_minute"] = round(result.rate_per_minute, 3)
    if result.message:
        attrs["message"] = result.message
    # Pull-from-heat temperature (carryover-adjusted)
    pull = (_pull_temp(predictor.target_temp, result.rate_per_minute)
            if _has_carryover(predictor.cook_name) else None)
    if pull is not None:
        attrs["pull_temp"] = pull
    if predictor.rest_peak_c is not None:
        attrs["pulled_at"] = predictor.pulled_at_c
        attrs["rest_peak"] = predictor.rest_peak_c
    return attrs


class CookPredictorSensorBase(SensorEntity):
    """Base class for cook predictor sensors."""

    _attr_has_entity_name = True

    def __init__(self, monitor, entry: ConfigEntry, probe_index: int = 0) -> None:
        self._monitor = monitor
        self._entry = entry
        self._probe_index = probe_index

    @property
    def device_info(self):
        return {
            "identifiers": {(DOMAIN, self._entry.entry_id)},
            "name": "Probe-ability",
            "manufacturer": "Probe-ability",
            "model": "Predictive Thermometer",
        }

    @property
    def available(self) -> bool:
        """Available whenever the integration is loaded.

        All per-probe sensors mirror probe 0: always available, with state
        "unknown" (native_value None) while their probe is idle.  Staying
        available means HA keeps the attributes exposed — the card relies on
        attrs.probe_index to target the correct probe when a dashboard uses
        one card per probe (issues #4/#5).
        """
        return self._probe_index < len(self._monitor.predictors)


class CookTimeRemainingSensor(CookPredictorSensorBase):
    """Sensor showing estimated minutes remaining for one probe."""

    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_suggested_display_precision = 0
    _attr_icon = "mdi:timer-outline"

    def __init__(self, monitor, entry: ConfigEntry, probe_index: int = 0) -> None:
        super().__init__(monitor, entry, probe_index)
        suffix = _PROBE_SUFFIX.get(probe_index, f"_{probe_index + 1}")
        key_suffix = _PROBE_KEY_SUFFIX.get(probe_index, f"_probe{probe_index + 1}")
        self._attr_unique_id = f"{entry.entry_id}_time_remaining{suffix}"
        self._attr_translation_key = f"time_remaining{key_suffix}"

    @property
    def native_value(self) -> float | None:
        if self._probe_index >= len(self._monitor.predictors):
            return None
        if not self._monitor.probe_active[self._probe_index]:
            return None

        # In combined mode the primary sensor (probe 0) drives the shared timer.
        # Use the slowest active probe so the ETA reflects when *all* probes
        # will reach target, not just the fastest one.
        if self._probe_index == 0 and self._monitor.probe_mode == PROBE_MODE_COMBINED:
            return self._combined_time_remaining()

        result = self._monitor.predictors[self._probe_index].predict()
        if result.phase == "collecting":
            return None
        if result.time_remaining_seconds is not None:
            return round(result.time_remaining_seconds / 60, 1)
        return None

    def _combined_time_remaining(self) -> float | None:
        """Return the maximum time remaining across all active, non-stale probes.

        A probe is considered stale if no reading has been received in the last
        5 minutes — this prevents a frozen sensor from locking the combined ETA.
        """
        import time as _time
        now = _time.time()

        values: list[float] = []
        for i, (active, predictor) in enumerate(
            zip(self._monitor.probe_active, self._monitor.predictors)
        ):
            if not active:
                continue
            last_ts = self._monitor._last_reading_ts[i]
            if last_ts > 0 and (now - last_ts) > COMBINED_STALE_S:
                continue
            result = predictor.predict()
            if result.phase in ("collecting", "done"):
                continue
            if result.time_remaining_seconds is not None:
                values.append(result.time_remaining_seconds)

        if not values:
            return None
        return round(max(values) / 60, 1)

    @property
    def extra_state_attributes(self) -> dict:
        idx = self._probe_index
        predictors = self._monitor.predictors

        attrs: dict = {
            # For the primary sensor "active" reflects the whole session so
            # the card stays in the active/individual view even after probe 0
            # itself has been stopped while other probes are still running.
            "active": (
                self._monitor.active
                if idx == 0
                else (self._monitor.probe_active[idx] if idx < len(predictors) else False)
            ),
            "probe_index": idx,
            "probe_mode": self._monitor.probe_mode,
            # Probe slots in use (the highest configured probe number); the
            # lists below have one entry per slot, empty slots included.
            "probe_count": len(predictors),
            "probe_active": list(self._monitor.probe_active),
            # When each slot last recorded a reading (epoch seconds, None
            # without one) — the card shows it when a probe goes silent.
            "probe_last_reading_ts": [
                round(p.readings[-1][0]) if p.readings else None
                for p in predictors
            ],
            # Configured display names ("Green" …), None where unnamed
            "probe_names": list(self._monitor.probe_labels),
            # What each slot is cooking ("Beef Brisket Fall Apart"), None while
            # idle or for a custom temperature.  The card shows it, so it is
            # right on every device, not just the one that started the cook.
            "cook_names": [
                name if active and name not in (DEFAULT_COOK_NAME, "Custom") else None
                for active, name in zip(self._monitor.probe_active, self._monitor.probe_name)
            ],
            # The internal sensor of each slot, None for an empty slot — lets
            # the card check which probes exist and are reporting without a
            # duplicate probe_sensors list in the card config.
            "probe_sensors": list(self._monitor.probe_sensors),
            # Which instance this sensor belongs to — the card passes it to the
            # start / stop services so it never needs entry_id in its config.
            "entry_id": self._entry.entry_id,
            # The instance's ambient sensor — the card editor suggests it for the
            # card's (optional) ambient readiness check.
            "ambient_sensor": self._entry.data.get(CONF_AMBIENT_SENSOR),
        }

        # Cook timers of the whole instance (see timers.py)
        attrs["timers"] = self._monitor.timers.as_attributes()

        if idx == 0:
            attrs["temp_unit"] = display_unit(self._entry.data)

        # Always expose ML availability on the primary sensor so it's visible
        # in Developer Tools without needing an active cook.
        if idx == 0:
            try:
                from .ml_predictor import ml_predictor  # noqa: PLC0415
                # Already loaded by async_setup_entry; this only reads the outcome
                attrs["ml_available"] = ml_predictor.load()
            except Exception:  # noqa: BLE001
                attrs["ml_available"] = False

        if idx >= len(predictors):
            return attrs

        combined = (idx == 0 and self._monitor.active
                    and self._monitor.probe_mode == PROBE_MODE_COMBINED)

        # Non-primary probes: return early when their own probe is inactive
        if idx > 0 and not self._monitor.probe_active[idx]:
            return attrs

        # Nothing active at all — nothing more to add
        if not self._monitor.active:
            return attrs

        # Add this probe's own prediction data (only when it's personally active)
        if self._monitor.probe_active[idx]:
            predictor = predictors[idx]
            result = predictor.predict()

            attrs.update(_prediction_attrs(predictor, result))
            attrs["target_temp"] = predictor.target_temp
            if predictor.current_temp is not None:
                attrs["current_temp"] = round(predictor.current_temp, 1)
            if predictor.current_ambient is not None:
                attrs["ambient_temp"] = round(predictor.current_ambient, 1)

        # For the primary sensor (probe 0), always include cross-probe data so
        # the card can render all probe slots regardless of probe 0's own state.
        if idx == 0:
            for extra_i in range(1, len(predictors)):
                if not self._monitor.probe_configured(extra_i):
                    continue  # empty slot — nothing to report
                n = extra_i + 1  # human-readable probe number (2–4)
                extra_pred = predictors[extra_i]
                extra_active = self._monitor.probe_active[extra_i]

                if extra_pred.current_temp is not None:
                    attrs[f"current_temp_{n}"] = round(extra_pred.current_temp, 1)
                attrs[f"target_temp_{n}"] = extra_pred.target_temp
                attrs[f"probe_{n}_active"] = extra_active

                if extra_active:
                    extra_result = extra_pred.predict()
                    attrs[f"probe_{n}_phase"] = extra_result.phase
                    attrs[f"probe_{n}_confidence"] = extra_result.confidence
                    attrs[f"probe_{n}_prediction_model"] = extra_result.prediction_model
                    attrs[f"probe_{n}_readings_count"] = len(extra_pred.readings)
                    if extra_result.phase == "collecting":
                        attrs[f"probe_{n}_collect_progress"] = extra_pred.collect_progress
                        attrs[f"probe_{n}_collect_waiting_rise"] = (
                            extra_pred.collecting_waiting_for_rise
                        )
                    if extra_result.rate_per_minute is not None:
                        attrs[f"probe_{n}_rate_c_per_minute"] = round(extra_result.rate_per_minute, 3)
                    if extra_result.time_remaining_seconds is not None:
                        attrs[f"probe_{n}_time_remaining"] = round(
                            extra_result.time_remaining_seconds / 60, 1
                        )
                    extra_pull = (_pull_temp(extra_pred.target_temp, extra_result.rate_per_minute)
                                  if _has_carryover(extra_pred.cook_name) else None)
                    if extra_pull is not None:
                        attrs[f"probe_{n}_pull_temp"] = extra_pull
                    if extra_pred.rest_peak_c is not None:
                        attrs[f"probe_{n}_pulled_at"] = extra_pred.pulled_at_c
                        attrs[f"probe_{n}_rest_peak"] = extra_pred.rest_peak_c

        # Combined mode: the primary sensor speaks for the whole cook, so its
        # phase (and what goes with it) comes from the probe that sets it —
        # "done" only once every active probe is done.  current_temp and
        # target_temp stay probe 1's.
        if combined:
            self._apply_combined_prediction(attrs)

        return attrs

    def _apply_combined_prediction(self, attrs: dict) -> None:
        import time as _time

        monitor = self._monitor
        active = [i for i, is_active in enumerate(monitor.probe_active) if is_active]
        if not active:
            return
        results = {i: monitor.predictors[i].predict() for i in active}
        driver, _phase = combined_driver(
            results,
            {i: monitor.predictors[i].current_temp for i in active},
            monitor._last_reading_ts,
            _time.time(),
        )
        for key in _PREDICTION_KEYS:
            attrs.pop(key, None)
        attrs.update(_prediction_attrs(monitor.predictors[driver], results[driver]))
        attrs.setdefault("target_temp", monitor.predictors[driver].target_temp)


class CookETASensor(CookPredictorSensorBase):
    """Sensor showing estimated completion time for one probe."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_icon = "mdi:clock-check-outline"

    def __init__(self, monitor, entry: ConfigEntry, probe_index: int = 0) -> None:
        super().__init__(monitor, entry, probe_index)
        suffix = _PROBE_SUFFIX.get(probe_index, f"_{probe_index + 1}")
        key_suffix = _PROBE_KEY_SUFFIX.get(probe_index, f"_probe{probe_index + 1}")
        self._attr_unique_id = f"{entry.entry_id}_eta{suffix}"
        self._attr_translation_key = f"estimated_completion{key_suffix}"

    @property
    def native_value(self) -> datetime | None:
        if self._probe_index >= len(self._monitor.predictors):
            return None
        if not self._monitor.probe_active[self._probe_index]:
            return None
        result = self._monitor.predictors[self._probe_index].predict()
        if result.phase == "collecting":
            return None
        if result.eta_timestamp is not None:
            return datetime.fromtimestamp(result.eta_timestamp, tz=timezone.utc)
        return None
