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
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)
from homeassistant.helpers.translation import async_get_translations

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
    DATA_CUTS,
    DEFAULT_LIVE_ACTIVITY_AMBIENT,
    DOMAIN,
    LIVE_ACTIVITY_MIN_HA,
    PROBE_NAME_KEYS,
    PROBE_SENSOR_KEYS,
    TEMP_UNIT_CELSIUS,
    TEMP_UNIT_FAHRENHEIT,
    display_unit,
)
from .cuts import MAX_TEMP_C, MIN_TEMP_C, CutError, CutLibrary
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


def _choice(
    options: dict[str, str],
    translation_key: str | None = None,
    *,
    multiple: bool = False,
    dropdown: bool = False,
) -> SelectSelector:
    """A select of id → label.  Ids without a translation, such as the user's own
    cuts, keep their label."""
    config: dict[str, Any] = {
        "options": [SelectOptionDict(value=k, label=v) for k, v in options.items()],
        "multiple": multiple,
        "mode": SelectSelectorMode.DROPDOWN if dropdown else SelectSelectorMode.LIST,
    }
    if translation_key:
        config["translation_key"] = translation_key
    return SelectSelector(SelectSelectorConfig(**config))


def _from_c(celsius: float, unit: str) -> float:
    return round(celsius * 9 / 5 + 32, 1) if unit == "F" else celsius


def _to_c(value: float, unit: str) -> float:
    return (value - 32) * 5 / 9 if unit == "F" else value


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
    """⋮ → Configure: a menu with the phones and the meat cuts.

    Phones: which Companion-app devices receive a cook-progress Live Activity
    (and whether it shows the ambient temperature) and the timer reminders.
    Applied in place by the entry's update listener — no reload, so an active
    cook is not interrupted.

    Meat cuts: kept in the CutLibrary, not in the entry's options, because all
    instances share them.  Open cards follow every change.
    """

    _names: dict[str, str]        # translations, for text the frontend can't look up
    _category: str
    _cut: dict | None = None      # the cut being edited; None = a new one
    _draft: dict[str, Any]        # what cut_levels collected for cut_temps

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        self._names = await async_get_translations(
            self.hass, self.hass.config.language, "selector", {DOMAIN}
        )
        return self.async_show_menu(
            step_id="init", menu_options=["phones", "cuts_show", "cut_add", "cut_edit"]
        )

    async def async_step_phones(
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
            step_id="phones",
            data_schema=schema,
            description_placeholders={"ha_version_note": note},
        )

    # ── Meat cuts ────────────────────────────────────────────────────────

    @property
    def _cuts(self) -> CutLibrary:
        return self.hass.data[DATA_CUTS]

    def _name(self, kind: str, item: dict) -> str:
        """A category's or cut's name in the server's language."""
        key = f"component.{DOMAIN}.selector.preset_{kind}.options.{item['id']}"
        return self._names.get(key, item["label"])

    def _category_name(self, category: str) -> str:
        return self._name("category", {"id": category, "label": self._cuts.categories[category]})

    def _finish(self) -> ConfigFlowResult:
        """Close the dialog; the entry's own options stay as they are."""
        return self.async_create_entry(title="", data=dict(self.config_entry.options))

    async def async_step_cuts_show(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Tick the cuts the card offers."""
        if user_input is not None:
            # A category with nothing ticked may be missing from the form
            self._cuts.set_shown({c: user_input.get(c, []) for c in self._cuts.categories})
            return self._finish()
        schema = {}
        for category in self._cuts.categories:
            cuts = self._cuts.cuts(category)
            shown = [c["id"] for c in cuts if not c["hidden"]]
            schema[vol.Optional(category, description={"suggested_value": shown})] = _choice(
                {c["id"]: c["label"] for c in cuts}, "preset_cut", multiple=True
            )
        return self.async_show_form(step_id="cuts_show", data_schema=vol.Schema(schema))

    async def async_step_cut_add(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add a cut: first its category, which decides what it can cook like."""
        if user_input is not None:
            self._category = user_input["category"]
            self._cut = None
            return await self.async_step_cut_levels()
        return self.async_show_form(
            step_id="cut_add",
            data_schema=vol.Schema(
                {vol.Required("category"): _choice(self._cuts.categories, "preset_category")}
            ),
            last_step=False,
        )

    async def async_step_cut_edit(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the cut to change."""
        if user_input is not None:
            self._category, _, cut_id = user_input["cut"].partition("/")
            self._cut = next(c for c in self._cuts.cuts(self._category) if c["id"] == cut_id)
            if self._cut["custom"] or self._cut["changed"]:
                return await self.async_step_cut_menu()
            return await self.async_step_cut_levels()
        return self.async_show_form(
            step_id="cut_edit",
            data_schema=vol.Schema(
                {
                    vol.Required("cut"): _choice(
                        {
                            f"{category}/{cut['id']}": (
                                f"{self._category_name(category)} · {self._name('cut', cut)}"
                            )
                            for category in self._cuts.categories
                            for cut in self._cuts.cuts(category)
                        },
                        dropdown=True,
                    )
                }
            ),
            last_step=False,
        )

    async def async_step_cut_menu(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """What to do with a cut that is not (or no longer) standard."""
        # The frontend fills placeholders in a menu's description, not in its title
        return self.async_show_menu(
            step_id="cut_menu",
            menu_options=["cut_levels", "cut_delete" if self._cut["custom"] else "cut_reset"],
            description_placeholders={"cut": self._name("cut", self._cut)},
        )

    async def async_step_cut_levels(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Name and "cooks like" of a custom cut, and which doneness levels it has."""
        cut = self._cut
        custom = cut is None or cut["custom"]
        # Of a built-in cut only the levels can change
        built_in = {c["id"]: c for c in self._cuts.cuts(self._category) if not c["custom"]}
        errors: dict[str, str] = {}
        if user_input is not None:
            like = user_input.get("like")
            ticked = user_input.get("levels") or (
                [d["id"] for d in built_in[like]["doneness"]] if like in built_in else []
            )
            self._draft = {
                "like": like,
                "levels": [id_ for id_ in self._cuts.levels(self._category) if id_ in ticked],
            }
            if not ticked:
                errors["levels"] = "levels"
            if custom:
                try:
                    self._draft["label"] = self._cuts.check_label(
                        self._category, user_input.get("name"), cut and cut["id"]
                    )
                except CutError as err:
                    errors["name"] = err.code
            if not errors:
                return await self.async_step_cut_temps()

        schema: dict = {}
        if custom:
            schema[vol.Required("name")] = TextSelector()
            schema[vol.Optional("like")] = _choice(
                {id_: c["label"] for id_, c in built_in.items()}, "preset_cut", dropdown=True
            )
        schema[vol.Optional("levels")] = _choice(
            self._cuts.levels(self._category), "preset_doneness", multiple=True
        )
        current = user_input
        if current is None and cut is not None:
            current = {"name": cut["label"], "levels": [d["id"] for d in cut["doneness"]]}
            if cut.get("like"):
                current["like"] = cut["like"]
        return self.async_show_form(
            step_id="cut_levels",
            data_schema=self.add_suggested_values_to_schema(vol.Schema(schema), current or {}),
            errors=errors,
            description_placeholders={
                "cut": self._name("cut", cut) if cut else self._category_name(self._category)
            },
            last_step=False,
        )

    async def async_step_cut_temps(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The target temperature of each ticked level."""
        cut, draft = self._cut, self._draft
        unit = display_unit(self.config_entry.data)
        errors: dict[str, str] = {}
        if user_input is not None:
            doneness = [
                {"id": id_, "temp": _to_c(user_input[id_], unit)} for id_ in draft["levels"]
            ]
            try:
                if cut is None or cut["custom"]:
                    self._cuts.save(
                        {
                            "id": cut and cut["id"],
                            "category": self._category,
                            "label": draft["label"],
                            "like": draft["like"],
                            "doneness": doneness,
                        }
                    )
                else:
                    self._cuts.set_levels(self._category, cut["id"], doneness)
                return self._finish()
            except CutError as err:
                errors["base"] = err.code

        current = {d["id"]: d["temp"] for d in cut["doneness"]} if cut else {}
        model = draft["like"] or (cut and cut["id"])
        schema = {
            vol.Required(
                id_,
                default=user_input[id_] if user_input else _from_c(
                    current.get(id_, self._cuts.suggested_temp(self._category, id_, model)), unit
                ),
            ): NumberSelector(
                NumberSelectorConfig(
                    min=_from_c(MIN_TEMP_C, unit),
                    max=_from_c(MAX_TEMP_C, unit),
                    step="any",
                    unit_of_measurement=f"°{unit}",
                    mode=NumberSelectorMode.BOX,
                )
            )
            for id_ in draft["levels"]
        }
        return self.async_show_form(
            step_id="cut_temps",
            data_schema=vol.Schema(schema),
            errors=errors,
            description_placeholders={"cut": draft.get("label") or self._name("cut", cut)},
        )

    async def async_step_cut_delete(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Delete a custom cut, after a confirmation."""
        return self._confirm("cut_delete", user_input, lambda: self._cuts.delete(self._cut["id"]))

    async def async_step_cut_reset(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Give a built-in cut its own temperatures back, after a confirmation."""
        return self._confirm(
            "cut_reset",
            user_input,
            lambda: self._cuts.set_levels(self._category, self._cut["id"], None),
        )

    def _confirm(self, step_id: str, user_input: dict | None, change) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                change()
                return self._finish()
            except CutError as err:
                errors["base"] = err.code
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders={"cut": self._name("cut", self._cut)},
        )
