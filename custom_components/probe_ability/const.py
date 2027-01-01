"""Constants for Probe-ability integration."""

DOMAIN = "probe_ability"

CONF_INTERNAL_SENSOR = "internal_sensor"
CONF_INTERNAL_SENSOR_2 = "internal_sensor_2"
CONF_INTERNAL_SENSOR_3 = "internal_sensor_3"
CONF_INTERNAL_SENSOR_4 = "internal_sensor_4"
CONF_AMBIENT_SENSOR = "ambient_sensor"

# Internal-probe config keys in probe order.  The first is required, the rest
# are optional.  A probe's index is its *slot* (internal_sensor_N → N-1), not
# its position among the keys that happen to be set: with probes 1 and 4
# configured, probe 4 is index 3 everywhere (entities, service calls, the
# card) and slots 2 and 3 are simply empty.
PROBE_SENSOR_KEYS = (
    CONF_INTERNAL_SENSOR,
    CONF_INTERNAL_SENSOR_2,
    CONF_INTERNAL_SENSOR_3,
    CONF_INTERNAL_SENSOR_4,
)
MAX_PROBES = len(PROBE_SENSOR_KEYS)

# Optional display names for the probes ("Green", "Red" …), one key per
# PROBE_SENSOR_KEYS slot.  Unset → the card and notifications say "Probe N".
CONF_PROBE_NAME = "probe_name"
CONF_PROBE_NAME_2 = "probe_name_2"
CONF_PROBE_NAME_3 = "probe_name_3"
CONF_PROBE_NAME_4 = "probe_name_4"
PROBE_NAME_KEYS = (
    CONF_PROBE_NAME,
    CONF_PROBE_NAME_2,
    CONF_PROBE_NAME_3,
    CONF_PROBE_NAME_4,
)

# Probe usage modes (set at cook-start time, not in config flow)
PROBE_MODE_INDIVIDUAL = "individual"
PROBE_MODE_COMBINED = "combined"

# Runtime attributes (set via service / card, not config flow)
ATTR_TARGET_TEMP = "target_temp"
ATTR_COOK_NAME = "cook_name"

# Services
SERVICE_START_COOK = "start_cook"
SERVICE_STOP_COOK = "stop_cook"
SERVICE_SET_TARGET = "set_target"
SERVICE_ADD_TIMER = "add_timer"
SERVICE_REMOVE_TIMER = "remove_timer"

# Cook timers (timers.py)
EVENT_TIMER_FINISHED = f"{DOMAIN}_timer_finished"
MAX_TIMERS = 20
MAX_TIMER_DESCRIPTION = 120
# After a restart, a timer this many seconds overdue still reminds but no
# longer runs its action.
TIMER_ACTION_GRACE = 15 * 60
# A timer set to go off before the predicted end waits this many seconds when
# the prediction suddenly drops below it, in case it recovers.
TIMER_END_SETTLE = 60
# The first predictions of a cook can be hours too short, so such a timer does
# not go off before the meat is this far from its start to its target
# temperature, or this many seconds have passed.
TIMER_END_MIN_PROGRESS = 0.4
TIMER_END_MIN_COOK_S = 15 * 60
# What a timer can wait for instead of a time.  TIMER_TEMPERATURE goes with a
# temperature and is not offered as `event` in the add_timer action.
TIMER_TEMPERATURE = "temperature"
TIMER_EVENTS = ("stall", "pull", "done", "unreachable")

# hass.data key of the CutLibrary (hass.data[DOMAIN] holds only monitors)
DATA_CUTS = f"{DOMAIN}_cuts"

# Defaults
DEFAULT_TARGET_TEMP = 74.0
DEFAULT_COOK_NAME = "Cook"

# Minimum seconds between recorded readings (debounce)
MIN_READING_INTERVAL = 30

# Auto-stop: how long every active probe has to be gone before the cook ends.
# A probe reading a static 0 has been unplugged. An unavailable one may only be
# out of Bluetooth range (a real cook has dropped out for 72 minutes and carried
# on), so it gets two hours.
AUTO_STOP_DELAY = 5                     # seconds, probe reads 0
AUTO_STOP_UNAVAILABLE_DELAY = 2 * 60 * 60   # seconds, probe unavailable or missing

# Peak temps within this margin of target count as reached — typical meat
# probe accuracy is ±0.5°C, so a 53.5° peak against a 54° target is done.
TARGET_REACHED_TOLERANCE_C = 0.5

# Storage
STORAGE_VERSION = 1

# Temperature display unit (°C or °F) — stored in the config entry, set at setup.
# The stored values are the selector's option keys and must be lowercase
# (hassfest); entries created before 0.11.5 hold "C" / "F".  Read the unit
# with display_unit(), which accepts both.
CONF_TEMP_UNIT = "temp_unit"
TEMP_UNIT_CELSIUS = "c"
TEMP_UNIT_FAHRENHEIT = "f"


def display_unit(data) -> str:
    """The configured display unit as "C" or "F", whichever case was stored."""
    value = str(data.get(CONF_TEMP_UNIT) or TEMP_UNIT_CELSIUS).lower()
    return "F" if value == TEMP_UNIT_FAHRENHEIT else "C"


# Data export (fine-tuning / analysis)
CONF_EXPORT_DATA = "export_cook_data"
EXPORT_SUBDIR = "probe_ability_exports"

# Anonymous cook sharing (opt-in)
CONF_SHARE_DATA = "share_cook_data"

# Supabase — anon key is intentionally public (INSERT-only via RLS)
SUPABASE_URL = "https://hlsfrqvfhtauoyhugyou.supabase.co"
SUPABASE_KEY = "sb_publishable_UaNANuzjnNgEP7wGaBARNg_lUbBrMjK"

# Companion-app Live Activities — list of notify service names (without the
# "notify." prefix), stored in entry.options via the options flow.
CONF_LIVE_ACTIVITY_TARGETS = "live_activity_targets"
# Show the ambient (pit/oven) temperature in the Live Activity (entry.options)
CONF_LIVE_ACTIVITY_AMBIENT = "live_activity_show_ambient"
DEFAULT_LIVE_ACTIVITY_AMBIENT = True
# Phones that get a push when a cook timer finishes (entry.options, same form
# as the Live Activity targets, which are used until this is set).
CONF_TIMER_TARGETS = "timer_targets"
# Minimum Home Assistant core version for the iOS Live Activity token handshake
LIVE_ACTIVITY_MIN_HA = (2026, 7)
