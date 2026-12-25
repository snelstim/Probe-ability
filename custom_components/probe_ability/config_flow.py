"""Config flow for Probe-ability."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)

from .const import (
    CONF_AMBIENT_SENSOR,
    CONF_EXPORT_DATA,
    CONF_INTERNAL_SENSOR,
    CONF_INTERNAL_SENSOR_2,
    CONF_INTERNAL_SENSOR_3,
    CONF_INTERNAL_SENSOR_4,
    CONF_LIVE_ACTIVITY_AMBIENT,
    CONF_LIVE_ACTIVITY_TARGETS,
    CONF_PROBE_NAME,
    CONF_PROBE_NAME_2,
    CONF_PROBE_NAME_3,
    CONF_PROBE_NAME_4,
    CONF_SHARE_DATA,
    CONF_TEMP_UNIT,
    CONF_TIMER_TARGETS,
    DEFAULT_LIVE_ACTIVITY_AMBIENT,
    DOMAIN,
    LIVE_ACTIVITY_MIN_HA,
    PROBE_NAME_KEYS,
    PROBE_SENSOR_KEYS,
    TEMP_UNIT_CELSIUS,
    TEMP_UNIT_FAHRENHEIT,
    display_unit,
)
from .timers import timer_targets

SETUP_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_INTERNAL_SENSOR): EntitySelector(
            EntitySelectorConfig(domain="sensor", device_class="temperature")
        ),
        vol.Optional(CONF_PROBE_NAME): TextSelector(),
        vol.Required(CONF_AMBIENT_SENSOR): EntitySelector(
            EntitySelectorConfig(domain="sensor", device_class="temperature")
        ),
        vol.Optional(CONF_INTERNAL_SENSOR_2): EntitySelector(
            EntitySelectorConfig(domain="sensor", device_class="temperature")
        ),
        vol.Optional(CONF_PROBE_NAME_2): TextSelector(),
        vol.Optional(CONF_INTERNAL_SENSOR_3): EntitySelector(
            EntitySelectorConfig(domain="sensor", device_class="temperature")
        ),
        vol.Optional(CONF_PROBE_NAME_3): TextSelector(),
        vol.Optional(CONF_INTERNAL_SENSOR_4): EntitySelector(
            EntitySelectorConfig(domain="sensor", device_class="temperature")
        ),
        vol.Optional(CONF_PROBE_NAME_4): TextSelector(),
        vol.Optional(CONF_TEMP_UNIT, default=TEMP_UNIT_CELSIUS): SelectSelector(
            SelectSelectorConfig(
                options=[TEMP_UNIT_CELSIUS, TEMP_UNIT_FAHRENHEIT],
                translation_key="temp_unit",
            )
        ),
        vol.Optional(CONF_EXPORT_DATA, default=False): BooleanSelector(),
        vol.Optional(CONF_SHARE_DATA, default=False): BooleanSelector(),
    }
)


def reconfigured_data(
    current: Mapping[str, Any], user_input: Mapping[str, Any]
) -> dict[str, Any]:
    """Build the new entry data from a submitted Reconfigure form.

    A cleared optional field (an EntitySelector or a probe-name TextSelector)
    is simply absent from ``user_input``, so merging the form over the stored
    data (``entry.data | user_input``) would silently keep the old probe or
    name.  Drop every probe sensor / name key first and let the form decide
    which probes exist; everything else (temperature unit, export / share
    flags, keys added by later versions) is carried over.
    """
    data = {
        k: v for k, v in current.items()
        if k not in PROBE_SENSOR_KEYS and k not in PROBE_NAME_KEYS
    }
    data.update(user_input)
    return data


class CookPredictorConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Probe-ability."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> ProbeAbilityOptionsFlow:
        """Return the options flow (⋮ → Configure on the integration card)."""
        return ProbeAbilityOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        if user_input is not None:
            # Use internal sensor entity_id as unique id to prevent duplicates
            await self.async_set_unique_id(user_input[CONF_INTERNAL_SENSOR])
            # reload_on_update=False: the entry has an update listener, and
            # HA (2026.12+) refuses a flow that reloads such an entry itself.
            self._abort_if_unique_id_configured(reload_on_update=False)

            # Title the entry after the sensor's friendly name so multiple
            # instances (e.g. smoker + oven) are easy to tell apart in the UI.
            state = self.hass.states.get(user_input[CONF_INTERNAL_SENSOR])
            title = state.name if state else user_input[CONF_INTERNAL_SENSOR]

            return self.async_create_entry(title=title, data=user_input)

        return self.async_show_form(step_id="user", data_schema=SETUP_SCHEMA)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reconfiguration of an existing entry.

        Shown when the user clicks '⋮ → Reconfigure' on the integration card
        in Settings → Devices & Services.  Lets the user change sensors, add
        or remove probes and names, or toggle the export / share options
        without removing and re-adding the integration.
        """
        entry = self._get_reconfigure_entry()

        if user_input is not None:
            # Replace entry.data outright (see reconfigured_data).  The entry's
            # unique_id (probe 1's original entity id) stays as is.
            #
            # The reload is scheduled by the entry's update listener
            # (__init__._async_entry_updated), not by this flow: a config flow
            # reloading an entry that has an update listener is deprecated and
            # raises from Home Assistant 2026.12.
            self.hass.config_entries.async_update_entry(
                entry, data=reconfigured_data(entry.data, user_input)
            )
            return self.async_abort(reason="reconfigure_successful")

        # Entries from before 0.11.5 store the unit as "C" / "F"; the selector's
        # options are lowercase, so normalise or the field shows up empty.
        suggested = {
            **entry.data,
            CONF_TEMP_UNIT: (
                TEMP_UNIT_FAHRENHEIT if display_unit(entry.data) == "F" else TEMP_UNIT_CELSIUS
            ),
        }
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(SETUP_SCHEMA, suggested),
        )


class ProbeAbilityOptionsFlow(OptionsFlow):
    """Options: which Companion-app devices receive a cook-progress Live Activity
    (and whether it shows the ambient temperature) and the timer reminders.

    Applied in place by the entry's update listener — no reload, so an
    active cook is not interrupted.
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(
                title="",
                data={
                    CONF_LIVE_ACTIVITY_TARGETS: list(
                        user_input.get(CONF_LIVE_ACTIVITY_TARGETS, [])
                    ),
                    CONF_LIVE_ACTIVITY_AMBIENT: bool(
                        user_input.get(
                            CONF_LIVE_ACTIVITY_AMBIENT, DEFAULT_LIVE_ACTIVITY_AMBIENT
                        )
                    ),
                    CONF_TIMER_TARGETS: list(user_input.get(CONF_TIMER_TARGETS, [])),
                },
            )

        current = list(self.config_entry.options.get(CONF_LIVE_ACTIVITY_TARGETS, []))
        show_ambient = self.config_entry.options.get(
            CONF_LIVE_ACTIVITY_AMBIENT, DEFAULT_LIVE_ACTIVITY_AMBIENT
        )
        current_timer = timer_targets(self.config_entry.options)
        discovered = [
            name
            for name in self.hass.services.async_services_for_domain("notify")
            if name.startswith("mobile_app_")
        ]
        # Keep currently selected services in the list even if the phone is
        # not registered right now, so reopening the dialog never drops them.
        options = [
            SelectOptionDict(value=name, label=name)
            for name in sorted(set(discovered) | set(current) | set(current_timer))
        ]
        phones = SelectSelector(
            SelectSelectorConfig(
                options=options,
                multiple=True,
                custom_value=True,
                mode=SelectSelectorMode.DROPDOWN,
            )
        )
        schema = vol.Schema(
            {
                vol.Optional(CONF_LIVE_ACTIVITY_TARGETS, default=current): phones,
                vol.Optional(
                    CONF_LIVE_ACTIVITY_AMBIENT, default=show_ambient
                ): BooleanSelector(),
                vol.Optional(CONF_TIMER_TARGETS, default=current_timer): phones,
            }
        )

        too_old = (MAJOR_VERSION, MINOR_VERSION) < LIVE_ACTIVITY_MIN_HA
        note = (
            " ⚠️ This Home Assistant is older than "
            f"{LIVE_ACTIVITY_MIN_HA[0]}.{LIVE_ACTIVITY_MIN_HA[1]} — iOS Live Activities "
            "will not work until you upgrade."
            if too_old
            else ""
        )
        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            description_placeholders={"ha_version_note": note},
        )
