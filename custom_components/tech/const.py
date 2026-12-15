"""Constants for the Tech Sterowniki integration.

The Tech eModul cloud API (https://emodul.eu/api/v1/) is undocumented;
this module is the single source of truth for the field names, tile types,
widget subtypes and unit codes the integration relies on. Constants are
grouped into the following sections:

* **Config-entry / API field keys** -- string keys used inside config_entry
  data, device dicts and tile params payloads.
* **Platform list & polling** -- HA platform registration and refresh cadence.
* **Tile types** -- ``params.type`` values returned by the ``/tiles`` API.
  Each type is dispatched to a builder in :mod:`sensor` /
  :mod:`binary_sensor` (see :data:`sensor._TILE_ENTITY_BUILDERS`).
* **Widget subtypes & unit divisors** -- structure of the inner widget
  payloads carried by ``TYPE_WIDGET`` (=6) tiles.
* **Icon and txtId mapping tables** -- per-icon-id / per-tile-type defaults
  used when the per-tile data is missing or carries a status string instead
  of an entity label.
* **Valve / OpenTherm sensor descriptors** -- declarative lists driving
  conditional creation of valve and OpenTherm sub-entities.
* **Menu types & item types** -- the four Tech menu trees and the item-type
  enum that decides which HA platform a menu entry is mapped to.

Entity-naming protocol (relevant when reading :mod:`entity` and the tile
sensor classes): ``_attr_has_entity_name = True`` causes Home Assistant to
prepend the *device* name to the entity name automatically. The integration
therefore stores only the per-tile label in ``self._name`` and lets HA
combine it with the device.
"""

from datetime import timedelta
import math
from typing import Any, Final, NamedTuple

from homeassistant.components.sensor.const import SensorDeviceClass, SensorStateClass
from homeassistant.const import (
    PERCENTAGE,
    Platform,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfPressure,
    UnitOfTemperature,
    UnitOfTime,
    UnitOfVolume,
    UnitOfVolumeFlowRate,
)

# ---------------------------------------------------------------------------
# Config-entry and API field keys
# ---------------------------------------------------------------------------
DOMAIN = "tech"  # Home Assistant integration domain (must match manifest.json)
CONTROLLER = "controller"  # config_entry.data sub-dict containing one module
CONTROLLERS = "controllers"  # legacy: a list of controllers (multi-module)
VER = "version"  # firmware version reported by SW_VERSION tile
UDID = "udid"  # 32-char Tech module identifier (== device unique_id root)
USER_ID = "user_id"  # numeric Tech account id (used in /users/{id}/... URLs)
SIGNAL_STRENGTH = "signalStrength"  # wireless tile RSSI %, may be None
TILES = "tiles"  # /modules/{udid} response key
VISIBILITY = "visibility"  # tile.visibility -- hidden tiles are skipped
VALUE = "value"  # numeric reading inside widget payloads and menu items
MANUFACTURER = "TechControllers"  # reported as DeviceInfo.manufacturer
WORKING_STATUS = "workingStatus"  # bool: relay/pump on/off in tile payload
ACTUATORS = "actuators"  # zone payload: list of valve actuator descriptors
BATTERY_LEVEL = "batteryLevel"  # wireless temp sensor %, may be None
ACTUATORS_OPEN = "actuatorsOpen"  # zone payload: count of opened actuators
UNDERFLOOR = "underfloor"  # zone payload: optional underfloor sub-config
WINDOW_SENSORS = "windowsSensors"  # zone payload: list of window-sensor descriptors
WINDOW_STATE = "windowState"  # individual window sensor open/closed key
MODE = "mode"  # zone payload sub-key: schedule/constant-temp mode
CURRENT_STATE = "currentState"  # actuator/window sensor current state field
FLOOR_PUMP = "floorPump"  # underfloor pump descriptor key
SENSOR_TYPE = "sensorType"  # actuator/sensor variant code
EVENTS = "events"  # zone payload: list of alarm flags (correctWork etc.)
CORRECT_WORK = "correctWork"  # event key: device functioning normally
NO_COMMUNICATION = "noCommunication"  # event key: lost RF link
SENSOR_DAMAGED = "sensorDamaged"
LOW_BATTERY = "lowBattery"
LOW_SIGNAL = "lowSignal"
TEMP_TOO_HIGH = "tempTooHigh"
TEMP_TOO_LOW = "tempTooLow"
SERVICE_ERROR = "serviceError"
ZONE_STATE = "zoneState"  # "noAlarm", "zoneOff", "zoneOn", "zoneUnregistered"

DEFAULT_ICON = "mdi:eye"  # fallback when neither iconId nor type maps to an icon

# ---------------------------------------------------------------------------
# Platform list & polling cadence
# ---------------------------------------------------------------------------
# All platforms the integration forwards to. Order is irrelevant; HA loads
# them in parallel via async_forward_entry_setups.
PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CLIMATE,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.WATER_HEATER,
]

# Coordinator polling cadence. The eModul cloud rate-limits aggressive
# polling, and the boiler tile data does not change faster than ~60s anyway.
SCAN_INTERVAL: Final = timedelta(seconds=60)
API_TIMEOUT: Final = 60

# A fetched module payload is reused for this many seconds. The seven HA
# platforms each call get_module_zones/tiles/menus during setup; without this
# guard every call would trigger its own full (rate-limited) cloud refresh.
# The coordinator passes force=True to refresh on its own SCAN_INTERVAL cadence
# regardless of cache age, so live telemetry is never stale beyond one poll.
MODULE_DATA_CACHE_TTL: Final = SCAN_INTERVAL.total_seconds()

# ---------------------------------------------------------------------------
# Tile types  (the ``type`` field on each tile in the /tiles API response)
# ---------------------------------------------------------------------------
# Each constant maps to a builder in :data:`sensor._TILE_ENTITY_BUILDERS`
# (or to a branch in binary_sensor's async_setup_entry). Unknown tile types
# are silently dropped, so adding a new type means adding a builder too.
TYPE_TEMPERATURE = 1  # Wired/wireless temperature sensor (zone-attached)
TYPE_FIRE_SENSOR = 2  # Smoke/fire alarm input -- "firingUp" boolean
TYPE_WIDGET = 6  # Universal "status with widgets" tile (carries widget1+widget2)
TYPE_RELAY = 11  # Generic on/off relay (Pompa CO, Pompa CWU, Podajnik...)
TYPE_ADDITIONAL_PUMP = 21  # Aux pump tile -- txtId is a status string, not a label
TYPE_FAN = 22  # Boiler combustion-air fan -- carries ``gear`` % field
TYPE_VALVE = 23  # Built-in mixing valve with currentTemp/returnTemp/setTemp
TYPE_MIXING_VALVE = 24  # Additional valve -- same params as TYPE_VALVE
TYPE_FUEL_SUPPLY = 31  # Fuel feeder progress -- ``percentage`` + ``hours``
TYPE_DISINFECTION = 32  # Anti-Legionella cycle -- ``percentage`` + status txtId
TYPE_TEXT = 40  # Text/status tile (statusId + headerId, no numeric value)
TYPE_SW_VERSION = 50  # Carries controllerName + version (used for device_info)
TYPE_OPEN_THERM = 252  # OpenTherm boiler -- carries 4-5 sub-temperature values

# ---------------------------------------------------------------------------
# Widget subtypes  (``params.widgetN.type`` inside TYPE_WIDGET tiles)
# ---------------------------------------------------------------------------
# A TYPE_WIDGET tile carries up to two ``widgetN`` payloads. Each widget has
# its own type/unit/value triple; the *widget* type below is unrelated to the
# tile-level type above. Only documented values are listed -- additional codes
# are treated as a generic numeric reading (see :func:`sensor._build_widget_tile`).
WIDGET_DHW_PUMP = 1  # DHW pump set vs current temperature pair
WIDGET_COLLECTOR_PUMP = 2  # Solar collector pump duty cycle (percentage)
WIDGET_TEMPERATURE_CH = 9  # Central-heating temperature reading
# Value type 13 is a *two-field reading*: the API documents it as
# "Time written as hours * 60 + min, shown as 00:00 - 23:59", so its raw value
# is a count of minutes and :func:`widget_hours_and_minutes` splits it into the
# two fields the controller shows. Controllers also use the type for
# elapsed-time counters whose raw value counts *seconds* instead (the Kołton
# ST-5305 compressor downtime advanced 205:00 -> 226:00 over about twenty
# minutes, i.e. one per second), which is why nothing bounds the first field.
# The split is the same either way, so only the meaning of the raw value -- and
# therefore the unit the two fields are in -- differs between fields.
WIDGET_UNIT_TIME_OF_DAY: Final = 13

# ``params.widgetN.unit`` codes seen in the wild and the divisor that turns
# the integer ``value`` into a human-readable measurement. Codes not listed
# here default to a divisor of 1 (raw value passthrough).
#  * 0   -- raw integer (no scaling)
#  * 4   -- tenths of a degree (rare; observed on some firmware variants)
#  * 5   -- hundredths (sub-degree precision)
#  * 6   -- enum/mode badge (no numeric meaning -- :func:`_build_widget_tile`
#           skips these to avoid creating useless "always 0" sensors)
#  * 7   -- tenths of a degree (the most common boiler temperature unit)
#  * 8   -- raw percentage (modulation, fan speed, pump duty cycle)
#  * 23  -- tenths of a bar (pressure sensor, observed on ST-521)
#  * 26  -- tenths of a kW (power sensor, observed on ST-521)
#  * 33  -- tenths of a percent (mixer opening, observed on ST-521)
#  * -1  -- contact widget marker (handled by binary_sensor, not scaled here)
#
# The remaining divisors come from the API's own value-type table
# (https://api-documentation.emodul.eu/openapi.yaml, "Data types format"), which
# states the transformation each value type needs:
#  * 19 -- kWh with a decimal point    -> / 10. The API names the decimal point
#          but not the transformation; every other "with a decimal point" type
#          (21, 26) divides by 10, and the eModul app's own formatter multiplies
#          value types 19 by 0.1 before showing one decimal place.
#  * 21 -- MWh with a decimal point   -> / 10
#  * 22 -- L/min with a decimal point -> / 10
#  * 30 -- L/hr with a decimal point  -> / 100
#  * 36 -- kWh with a hundredth       -> / 100
#  * 40 -- kWh with a thousandth      -> / 1000
#  * 38 -- COP with decimal places    -> / 10. The API states the decimal places
#          but not the transformation; reported COP values are divided by 10,
#          as every other "with decimals" type is.
# Every documented value type is listed below. The divisor scales the raw
# integer; the remaining fields carry the engineering meaning that value alone
# cannot express - a power reading published with a temperature unit and the
# temperature device class is wrong no matter how it is scaled (issue #221).
# Types the API leaves semantically open stay unitless: 15 (run), 18 (flame
# brightness), 24 (epoch), 35 (hexadecimal), 37 (years/days) and 39 ("Value
# l / m", which the API does not define further, but which the app labels with
# the same "l/godz." string as value type 30 -- litres per hour). Value type 13
# carries no precision either: its state is the hours-and-minutes reading
# :func:`widget_hours_and_minutes` builds, and Home Assistant refuses a
# non-numeric state when a precision (or unit, or state class) asks for one.
# Value types 3 (hours) and 13 (hours:minutes) are also the two the payload uses
# for elapsed-time counters, so their entities are registered *disabled*: a
# heat pump carries a whole block of them (start counts, compressor run and
# downtime) that most installations never read, and the ones a user does read
# are one toggle away.
class WidgetUnit(NamedTuple):
    """Home Assistant metadata for one eModul value type.

    Attributes:
        unit: Unit of measurement, or ``None`` for a dimensionless reading.
        divisor: What the API's raw integer is divided by.
        device_class: Home Assistant sensor device class, where the unit implies
            one. Kelvin carries none: the API uses it for temperature
            *differences*, which an absolute-temperature converter would mangle.
        state_class: Statistics class. ``MEASUREMENT`` for a physical quantity,
            ``None`` for identifiers, settings and counters, where statistics
            would be noise.
        precision: Suggested display precision, or ``None`` to leave it to the
            user.
        icon: Suggested icon, which a user's own choice still overrides.
        enabled_default: Whether Home Assistant registers the entity enabled.
            Elapsed-time counters are registered disabled: they are diagnostics
            that most installations never read (issue #221), and a user enables
            the one counter they care about with a single toggle.

    """

    unit: str | None = None
    divisor: int = 1
    device_class: SensorDeviceClass | None = None
    state_class: SensorStateClass | None = None
    precision: int | None = None
    icon: str = "mdi:numeric"
    enabled_default: bool = True


# Columns: unit, divisor, device_class, state_class, precision, icon,
# enabled_default.
WIDGET_UNITS: dict[int, WidgetUnit] = {
    -1: WidgetUnit(),  # invisible value
    0: WidgetUnit(None, 1, None, None, 0, "mdi:counter"),  # ordinary value
    1: WidgetUnit(UnitOfTime.SECONDS, 1, SensorDeviceClass.DURATION, SensorStateClass.MEASUREMENT, 0, "mdi:timer-outline"),
    2: WidgetUnit(UnitOfTime.MINUTES, 1, SensorDeviceClass.DURATION, SensorStateClass.MEASUREMENT, 0, "mdi:timer-outline"),
    3: WidgetUnit(UnitOfTime.HOURS, 1, SensorDeviceClass.DURATION, SensorStateClass.MEASUREMENT, 1, "mdi:timer-outline", enabled_default=False),  # run-time counter
    4: WidgetUnit(None, 10, None, SensorStateClass.MEASUREMENT, 1, "mdi:numeric"),
    5: WidgetUnit(None, 100, None, SensorStateClass.MEASUREMENT, 2, "mdi:numeric"),
    6: WidgetUnit(UnitOfTemperature.CELSIUS, 1, SensorDeviceClass.TEMPERATURE, SensorStateClass.MEASUREMENT, 1, "mdi:thermometer"),
    7: WidgetUnit(UnitOfTemperature.CELSIUS, 10, SensorDeviceClass.TEMPERATURE, SensorStateClass.MEASUREMENT, 1, "mdi:thermometer"),
    8: WidgetUnit(PERCENTAGE, 1, None, SensorStateClass.MEASUREMENT, 0, "mdi:percent"),
    9: WidgetUnit(None, 1, None, SensorStateClass.MEASUREMENT, 1, "mdi:numeric"),  # promile
    10: WidgetUnit(UnitOfPower.KILO_WATT, 1, SensorDeviceClass.POWER, SensorStateClass.MEASUREMENT, 1, "mdi:flash"),
    11: WidgetUnit(UnitOfEnergy.KILO_WATT_HOUR, 1, SensorDeviceClass.ENERGY, None, 0, "mdi:lightning-bolt"),
    12: WidgetUnit(UnitOfElectricPotential.VOLT, 1, SensorDeviceClass.VOLTAGE, SensorStateClass.MEASUREMENT, 1, "mdi:flash"),
    13: WidgetUnit(None, 1, None, None, None, "mdi:clock-outline", enabled_default=False),  # hours:minutes, see widget_hours_and_minutes
    14: WidgetUnit(UnitOfTime.DAYS, 1, SensorDeviceClass.DURATION, SensorStateClass.MEASUREMENT, 0, "mdi:calendar"),
    15: WidgetUnit(None, 1, None, None, 0, "mdi:play-circle-outline"),  # run
    16: WidgetUnit(UnitOfTime.SECONDS, 1, SensorDeviceClass.DURATION, SensorStateClass.MEASUREMENT, 0, "mdi:timer-outline"),
    17: WidgetUnit(UnitOfTime.MINUTES, 1, SensorDeviceClass.DURATION, SensorStateClass.MEASUREMENT, 0, "mdi:timer-outline"),
    18: WidgetUnit(None, 1, None, None, 0, "mdi:fire"),  # flame brightness
    19: WidgetUnit(UnitOfEnergy.KILO_WATT_HOUR, 10, SensorDeviceClass.ENERGY, None, 1, "mdi:lightning-bolt"),
    20: WidgetUnit(UnitOfEnergy.MEGA_WATT_HOUR, 1, SensorDeviceClass.ENERGY, None, 1, "mdi:lightning-bolt"),
    21: WidgetUnit(UnitOfEnergy.MEGA_WATT_HOUR, 10, SensorDeviceClass.ENERGY, None, 2, "mdi:lightning-bolt"),
    22: WidgetUnit(UnitOfVolumeFlowRate.LITERS_PER_MINUTE, 10, SensorDeviceClass.VOLUME_FLOW_RATE, SensorStateClass.MEASUREMENT, 2, "mdi:waves"),
    23: WidgetUnit(UnitOfPressure.BAR, 10, SensorDeviceClass.PRESSURE, SensorStateClass.MEASUREMENT, 1, "mdi:gauge"),
    24: WidgetUnit(None, 1, None, None, 0, "mdi:clock-outline"),  # epoch
    25: WidgetUnit(UnitOfTime.SECONDS, 1, SensorDeviceClass.DURATION, SensorStateClass.MEASUREMENT, 0, "mdi:timer-outline"),
    26: WidgetUnit(UnitOfPower.KILO_WATT, 10, SensorDeviceClass.POWER, SensorStateClass.MEASUREMENT, 1, "mdi:flash"),
    27: WidgetUnit("rpm", 1, None, SensorStateClass.MEASUREMENT, 0, "mdi:rotate-right"),
    28: WidgetUnit(None, 1, None, None, 0, "mdi:toggle-switch-outline"),  # enabled/disabled
    29: WidgetUnit(UnitOfPower.WATT, 1, SensorDeviceClass.POWER, SensorStateClass.MEASUREMENT, 0, "mdi:flash"),
    30: WidgetUnit(UnitOfVolumeFlowRate.LITERS_PER_HOUR, 100, SensorDeviceClass.VOLUME_FLOW_RATE, SensorStateClass.MEASUREMENT, 2, "mdi:waves"),
    31: WidgetUnit(UnitOfTime.HOURS, 1, SensorDeviceClass.DURATION, SensorStateClass.MEASUREMENT, 0, "mdi:timer-outline"),
    32: WidgetUnit(UnitOfTemperature.KELVIN, 1, None, SensorStateClass.MEASUREMENT, 1, "mdi:thermometer"),
    33: WidgetUnit(PERCENTAGE, 10, None, SensorStateClass.MEASUREMENT, 1, "mdi:percent"),
    34: WidgetUnit(UnitOfEnergy.WATT_HOUR, 1, SensorDeviceClass.ENERGY, None, 1, "mdi:lightning-bolt"),
    35: WidgetUnit(None, 1, None, None, 0, "mdi:numeric"),  # hexadecimal
    36: WidgetUnit(UnitOfEnergy.KILO_WATT_HOUR, 100, SensorDeviceClass.ENERGY, None, 2, "mdi:lightning-bolt"),
    37: WidgetUnit(None, 1, None, None, 0, "mdi:calendar"),  # years/days
    38: WidgetUnit(None, 10, None, SensorStateClass.MEASUREMENT, 1, "mdi:numeric"),  # COP
    # 39 is "Value l / m" in the API prose, and the eModul app labels it with the
    # same "l/godz." string as value type 30: a flow rate in litres per hour. The
    # app transforms neither its value nor its decimals, so the raw integer is
    # published as-is; the scale is unverified (issue #221 only has zero readings).
    39: WidgetUnit(UnitOfVolumeFlowRate.LITERS_PER_HOUR, 1, SensorDeviceClass.VOLUME_FLOW_RATE, SensorStateClass.MEASUREMENT, 0, "mdi:waves"),
    40: WidgetUnit(UnitOfEnergy.KILO_WATT_HOUR, 1000, SensorDeviceClass.ENERGY, None, 3, "mdi:lightning-bolt"),
    41: WidgetUnit(UnitOfVolume.LITERS, 1, SensorDeviceClass.VOLUME, SensorStateClass.MEASUREMENT, 1, "mdi:water"),
    42: WidgetUnit(UnitOfVolume.CUBIC_METERS, 1, SensorDeviceClass.VOLUME, SensorStateClass.MEASUREMENT, 1, "mdi:water"),
}


def widget_unit(code: int | None) -> WidgetUnit:
    """Return the Home Assistant metadata for an eModul value type.

    Args:
        code: The widget's ``unit`` field, which is the API's value type.

    Returns:
        The matching entry, or the ordinary-value entry for a missing or
        undocumented code, so an unknown type keeps behaving as it does today.

    """
    if code is None:
        return WIDGET_UNITS[0]
    return WIDGET_UNITS.get(code, WIDGET_UNITS[0])


def widget_hours_and_minutes(value: Any) -> str | None:
    """Render a value type 13 reading, which is a two-field time or duration.

    The API documents value type 13 as "Time written as hours * 60 + min, shown
    as 00:00 - 23:59", and the eModul app's formatter splits the raw value the
    same way (``minutes = t % 60; hours = (t - minutes) / 60``) without bounding
    the first field. Both the app and the controller therefore render a raw
    count as ``total // 60`` and ``total % 60``.

    Which unit that count is in is per field, not per type. The API's own prose
    is minutes, which makes the reading a time of day (``1041`` is 17:21). The
    Kołton ST-5305 uses the same type for its compressor run-time counters, and
    the reporter measured those counting *seconds* -- his history shows 205:00
    to 226:00 over about twenty minutes, one per second, so ``2190`` is 36
    minutes 30 seconds (issue #221). Both readings render as the same two-field
    string, so the entity shows what the controller shows either way; the
    payload does not say which unit applies.

    Values the format cannot express - negative, fractional, or not a number at
    all - return ``None`` (unknown) rather than a nonsense reading; the same
    payload's ``-29536`` sentinel is one of those.

    Args:
        value: The widget's raw ``value`` field.

    Returns:
        ``"MM:SS"`` or ``"HH:MM"`` (the first field may exceed 59), or ``None``
        for an unusable value.

    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    first, second = divmod(value, 60)
    return f"{first:02d}:{second:02d}"


def reading_is_working(params: Any) -> bool:
    """Return whether a tile's ``params`` describe a working input.

    The API puts ``workingStatus`` inside a tile's ``params``. A boolean
    ``False`` means the input is off or disconnected; any other value,
    including its absence and the legacy ``None``/``0``/string forms, leaves
    the reading usable.

    Args:
        params: A tile's ``params`` mapping, or any other payload shape.

    Returns:
        ``False`` only for an explicit boolean ``False`` flag.

    """
    return not (isinstance(params, dict) and params.get(WORKING_STATUS) is False)


def valid_number(value: Any) -> int | float | None:
    """Return a finite JSON number, or ``None`` for anything else.

    Booleans are rejected even though Python treats them as integers, and a
    numeric value that cannot be represented as a finite float (the API's
    ``-29536`` sentinels and oversized integers) is treated as unusable rather
    than published.

    Args:
        value: A raw value from a tile or zone payload.

    Returns:
        The value when it is a finite int or float, otherwise ``None``.

    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if not math.isfinite(value):
            return None
    except OverflowError:
        return None
    return value


def scaled_number(value: Any, divisor: int = 1) -> int | float | None:
    """Validate a raw value and apply the API's divisor.

    Args:
        value: A raw value from a tile or zone payload.
        divisor: What the API's raw integer is divided by.

    Returns:
        The scaled finite number, or ``None`` when the value is malformed or
        the result is not finite.

    """
    number = valid_number(value)
    if number is None:
        return None
    if divisor == 1:
        return number
    try:
        scaled = number / divisor
    except OverflowError:
        return None
    return scaled if math.isfinite(scaled) else None

# ---------------------------------------------------------------------------
# Icon mapping tables
# ---------------------------------------------------------------------------
# Some tiles carry a numeric ``iconId``. Mapping it to a Material Design Icon
# (mdi:*) keeps the HA UI visually consistent with the eModul mobile app.
ICON_BY_ID = {
    3: "mdi:animation-play",  # mode badge
    17: "mdi:arrow-right-drop-circle-outline",  # pump indicator
    50: "mdi:tune-vertical",  # state/configuration tile
    101: "mdi:cogs",  # fuel feeder
    167: "mdi:electric-switch",  # contact input (EU-i-3+ etc.)
}

# Fallback used when a tile has no iconId but the type implies an icon.
ICON_BY_TYPE = {
    TYPE_FIRE_SENSOR: "mdi:fire",
    TYPE_ADDITIONAL_PUMP: "mdi:arrow-right-drop-circle-outline",
    TYPE_FAN: "mdi:fan",
    TYPE_VALVE: "mdi:valve",
    TYPE_MIXING_VALVE: "mdi:valve",  # TODO: find a better icon
    TYPE_OPEN_THERM: "mdi:home-thermometer",
}

# ---------------------------------------------------------------------------
# txtId fallbacks
# ---------------------------------------------------------------------------
# When a tile has no ``txtId`` (or the per-tile txtId carries a status string
# rather than a label -- see :data:`TXT_ID_IS_STATUS_FOR_TYPES`), fall back
# to a hard-coded txtId per tile type. The numbers are looked up in the Tech
# i18n translation pack at startup (see :meth:`assets.Translations.load`).
TXT_ID_BY_TYPE = {
    TYPE_FIRE_SENSOR: 205,
    TYPE_ADDITIONAL_PUMP: 576,  # "Pompa dodatkowa" -- per-tile txtId is "Disabled"
    TYPE_FAN: 4135,
    TYPE_VALVE: 991,
    TYPE_MIXING_VALVE: 5731,
    TYPE_FUEL_SUPPLY: 961,
    TYPE_DISINFECTION: 246,  # "Dezynfekcja" -- per-tile txtId is "Disabled"
    TYPE_OPEN_THERM: 4633,
}

# Tile types whose ``params.txtId`` carries a *status* string ("Wyłączona"
# / "Active" / "Disabled") rather than an entity label. :class:`TileEntity`
# detects membership and falls through to :data:`TXT_ID_BY_TYPE` instead of
# rendering "Disabled" as the entity name.
TXT_ID_IS_STATUS_FOR_TYPES: frozenset[int] = frozenset(
    {TYPE_ADDITIONAL_PUMP, TYPE_DISINFECTION}
)

# ---------------------------------------------------------------------------
# Valve sensor descriptors
# ---------------------------------------------------------------------------
# A TYPE_VALVE/TYPE_MIXING_VALVE tile may carry up to three temperature
# fields, and both tile types report them the same way -- a controller with
# several valves sends the first as TYPE_VALVE and the rest as
# TYPE_MIXING_VALVE. The descriptor format (``txt_id``, ``state_key``) is
# consumed by :func:`sensor._valve_temperature_sensors`, which conditionally
# creates one :class:`TileValveTemperatureSensor` per non-null state_key.
VALVE_SENSOR_RETURN_TEMPERATURE = {"txt_id": 747, "state_key": "returnTemp"}
VALVE_SENSOR_SET_TEMPERATURE = {"txt_id": 1065, "state_key": "setTemp"}
VALVE_SENSOR_CURRENT_TEMPERATURE = {"txt_id": 2010, "state_key": "currentTemp"}

# ---------------------------------------------------------------------------
# OpenTherm sensor descriptors
# ---------------------------------------------------------------------------
# Same descriptor shape as the valve sensors above, but consumed by
# :func:`sensor._build_open_therm_tile` for TYPE_OPEN_THERM tiles.
OPENTHERM_CURRENT_TEMP = {"txt_id": 127, "state_key": "currentTemp"}
OPENTHERM_CURRENT_TEMP_DHW = {"txt_id": 128, "state_key": "currentTempDHW"}
OPENTHERM_SET_TEMP = {"txt_id": 1058, "state_key": "setCurrentTemp"}
OPENTHERM_SET_TEMP_DHW = {"txt_id": 1059, "state_key": "setTempDHW"}
OPENTHERM_MODULATION = {"txt_id": 428, "state_key": "modulationPercentage"}

# ---------------------------------------------------------------------------
# Menu trees and item types
# ---------------------------------------------------------------------------
# The Tech API exposes four hierarchical menu trees per controller. Each is
# fetched from /users/{uid}/modules/{udid}/menu/{TYPE}/, and all four are read:
# the eModul app derives the same four from its own routes ("menu",
# "fitters_menu", "service_menu", "manufacturer_menu") and a controller may
# keep a control in any of them. The pressure-switch lockout requested in #222
# is one such case -- its clear-lockout dialogue and lockout time live in the
# service tree, not in the user menu the reporter first looked at, so the tree
# has to be asked for before that control can exist.
#
# Reading a tree is not the same as publishing it: items the account cannot use
# arrive with ``access: false``, which the value/choice/switch platforms skip
# (a dialogue still registers, and reports itself ``unavailable``), and the
# depth limits below keep the deep per-zone subgroups off the registry.
MENU_TYPE_USER = "MU"
MENU_TYPE_INSTALLER = "MI"
MENU_TYPE_SERVICE = "MS"
MENU_TYPE_MANUFACTURER = "MP"
MENU_TYPES = [
    MENU_TYPE_USER,
    MENU_TYPE_INSTALLER,
    MENU_TYPE_SERVICE,
    MENU_TYPE_MANUFACTURER,
]

# A tree can be gated behind a code the user has to supply (#222). A refusal is
# HTTP 200 with body ``{"message": "missing items in <TYPE> menu"}`` and no
# elements, so the code cannot be discovered from it -- only supplied by the
# user. A wrong code and no code are indistinguishable, which is why the UI can
# honestly say no more than "not accepted".
#
# The code travels in the path as ``<element id>:<code>`` pairs separated by
# commas. The documented convention pairs it with id 0, the tree root, which is
# the element carrying ``params.password`` in the dumps we have; a controller
# that gated a non-root element would name it in the same segment. Pairing with
# the root also sidesteps the ``type: 35`` "Menu password" *setting* item, whose
# ``params.password`` is placeholder text rather than a credential.
MENU_ROOT_ELEMENT_ID = 0

# Menu trees are settings, not readings: they change when someone edits them,
# not on their own. Fetching all four on every 60 s poll is four extra cloud
# calls a minute per controller, and any one of them timing out used to fail
# the whole poll -- tiles included. The trees are therefore refreshed on their
# own, slower cadence, and straight after a write (until the controller stops
# reporting the item as ``duringChange``).
MENU_REFRESH_INTERVAL: Final = 300
# A tree the account may not read (it answers with a message and no elements,
# e.g. the manufacturer tree on consumer accounts) is asked again only this
# often, instead of on every menu refresh.
MENU_REFUSED_RETRY_INTERVAL: Final = 3600

# The API's answer to a menu code it will not accept: "Invalid parameter pin",
# on the read path as well as the write one.
MENU_PIN_REJECTION_STATUS = 422

# The trees the config flow offers a code for. Not all four: the manufacturer
# tree is refused on every consumer account seen and no code is likely to help,
# so asking for one there would be a field nobody can fill in. Its manifest
# names it ``manufacturer_menu`` and it stays fetched -- an installer account may
# read it -- it is just never asked about.
MENU_CODE_TREES = [
    MENU_TYPE_USER,
    MENU_TYPE_INSTALLER,
    MENU_TYPE_SERVICE,
]

# Where the supplied codes live in the config entry's ``data``: a mapping of
# menu type to code, holding only the trees the user gave a code for. An absent
# key or an empty mapping means "no codes", which is exactly the behaviour of
# every entry configured before this existed -- so there is no migration to
# run and VERSION does not move.
CONF_MENU_CODES = "menu_codes"

# The setup form's opt-in for the codes above: a flow-only field, never stored.
# It reveals the per-tree code fields while it is checked, so a user who keeps
# no menu behind a code never sees them.
CONF_CONFIGURE_MENU_CODES = "configure_menu_codes"


def menu_code_field(menu_type: str) -> str:
    """Return the config-flow field name that holds ``menu_type``'s code.

    Args:
        menu_type: One of :data:`MENU_CODE_TREES`, e.g. ``"MS"``.

    Returns:
        The schema key for that tree's code, e.g. ``"menu_code_ms"``.

    """
    return f"menu_code_{menu_type.lower()}"


# A menu item's ``type`` field decides which HA platform it is mapped to:
#   - GROUP             -> not an entity (organisational header)
#   - VALUE / UNIVERSAL -> NumberEntity (set integer/decimal value)
#   - CODE / TIME_MODE  -> currently unmapped
#   - ON_OFF            -> SwitchEntity
#   - CHOICE            -> SelectEntity
#   - CHECKBOX          -> SwitchEntity, one per option (bit of ``params.value``)
#   - DIALOGUE          -> ButtonEntity (one-shot action)
MENU_ITEM_TYPE_GROUP = 0
MENU_ITEM_TYPE_VALUE = {1, 2, 3, 4, 5}
MENU_ITEM_TYPE_CODE = 6
MENU_ITEM_TYPE_TIME_MODE = 7
MENU_ITEM_TYPE_ON_OFF = 10
MENU_ITEM_TYPE_CHOICE = {11, 111, 112}
MENU_ITEM_TYPE_CHECKBOX = 15
MENU_ITEM_TYPE_DIALOGUE = 20
MENU_ITEM_TYPE_UNIVERSAL_VALUE = 106

# Menu value items whose label (txtId) is a temperature setting. The menu
# payload carries no unit, so without this a setpoint is a bare number box.
# Only labels that name a temperature and nothing else are listed: 2835 "Tank
# set. temp.", 6819 "PV set temperature", 2832 "Anti-freeze threshold" (all
# ST-53.4G, Galmet hot-water heat pumps).
MENU_TEMPERATURE_TXT_IDS: Final = frozenset({2832, 2835, 6819})

# A DIALOGUE item carries a sub-type in ``params.type``, and the value that
# confirms it depends on that sub-type -- not on the item. The eModul app's
# dialogue control switches on it and sends a fixed value, always pairing it
# with ``params.type`` as the payload's ``type``:
#   - 1 -- Yes/No: the two buttons send 1 ("Tak") and 0 ("Nie"), so a press
#          from Home Assistant confirms with 1.
#   - 0 -- one confirm button, value 2.
#   - 2 -- one button styled as a cancel, value 3. This is the service menu's
#          clear-lockout control of #222, whose press was traced to
#          ``{"value": 3, "type": 2}`` on the reporter's controller.
# A sub-type outside this table draws no control in the app, so no observed
# value exists for it; the button keeps the value this platform has always
# sent rather than inventing another.
MENU_DIALOGUE_CONFIRM_VALUES: Final[dict[int, int]] = {0: 2, 1: 1, 2: 3}
MENU_DIALOGUE_CONFIRM_FALLBACK: Final = 1

# Catalogue text ids that identify what a dialogue does, whatever language the
# account uses. ``txtId`` 839 is "Ustawienia fabryczne" ("Factory settings") on
# every controller seen; a press wipes the controller's configuration, so those
# buttons are registered disabled by default. The reporter asked for exactly
# that after #222 exposed four of them (#222 comment of 2026-10-18).
MENU_FACTORY_RESET_TXT_ID: Final = 839

# A lockout dialogue carries the *status* "Brak blokady" ("No lockout") in
# ``params.txtId`` (10018) while its own ``txtId`` names the item. For the
# pressure-switch item the label is already the action ("Zdjęcie blokady",
# 8395); for the fan lockout it is only the thing that can be locked
# ("Blokada wentylatora", 6956), which collides with the binary sensor of the
# same name. Button naming appends the catalogue's action label in the latter
# case so the two entities stay distinguishable.
MENU_LOCKOUT_STATUS_TXT_ID: Final = 10018
MENU_LOCKOUT_CLEAR_TXT_ID: Final = 8395

# Menu depth filtering thresholds. Tech menus on multi-zone controllers
# (notably L-12 with ~4100 MI items) are deeply nested and exposing every
# leaf as a HA entity produces unusable amounts of registry noise (#187).
# Items deeper than ``MENU_DEPTH_REGISTRATION_LIMIT`` are not registered as
# entities at all; items at depth > ``MENU_DEPTH_DEFAULT_ENABLED_LIMIT``
# are registered but disabled by default so users can opt into the deeper
# parameters they care about (#189: OpenTherm options live at depth 1-3).
MENU_DEPTH_REGISTRATION_LIMIT: Final = 3
MENU_DEPTH_DEFAULT_ENABLED_LIMIT: Final = 1

# Format codes embedded in a numeric menu item's ``params.format`` field.
# Used by :class:`number.MenuNumberEntity` to scale set/get values (only
# NORMAL and TENTH are currently honoured).
VALUE_FORMAT_NORMAL = 1  # raw integer (1, 2, 3, ...)
VALUE_FORMAT_TENTH = 2  # value/10 (e.g. setpoint 225 -> 22.5°C)
VALUE_FORMAT_MIN_SEC = 3
VALUE_FORMAT_HOUR_MIN = 4
VALUE_FORMAT_H_MIN_DAY = 5

TECH_SUPPORTED_LANGUAGES = [
    "en",
    "fr",
    "it",
    "es",
    "nl",
    "pl",
    "de",
    "cs",
    "sk",
    "hu",
    "ro",
    "lt",
    "et",
    "ru",
    "si",
    "hr",
]
