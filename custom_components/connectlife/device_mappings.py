import yaml
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
import logging
import pkgutil
from collections.abc import Mapping
from typing import Any, TypedDict

from connectlife.appliance import ConnectLifeAppliance
from homeassistant.const import Platform, EntityCategory
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.components.humidifier import HumidifierDeviceClass
from homeassistant.components.number import NumberDeviceClass
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.components.switch import SwitchDeviceClass
from homeassistant.components.water_heater import STATE_OFF

from .const import (
    ACTION,
    CURRENT_OPERATION,
    FAN_MODE,
    HVAC_ACTION,
    HVAC_MODE,
    IS_AWAY_MODE_ON,
    MODE,
    STATE,
    SWING_MODE,
    TEMPERATURE_UNIT,
)

ADJUST = "adjust"
AVAILABLE_WHEN = "available_when"
BUTTONS = "buttons"
COMMAND = "command"
DEVICE = "device"
DEVICE_CLASS = "device_class"
DEVICE_TYPE_NAME = "device_type_name"
STATISTICS = "statistics"
SOURCE = "source"
DISABLE = "disable"
DEFAULT = "default"
EXTRA = "extra"
HIDE = "hide"
ICON = "icon"
INCLUDE = "include"
WHEN = "when"
KEY = "key"
LOCAL = "local"
LOCAL_WHEN = "local_when"
NAME = "name"
OFF = "off"
ON = "on"
ID = "id"
NAME_ID = "name_id"
OPTIONS = "options"
OPTIONS_FROM_SYSTEM_DATA = "options_from_system_data"
PRESET = "preset"
PRESETS = "presets"
FAN_MODES = "fan_modes"
HVAC_MODES = "hvac_modes"
PROPERTY = "property"
PROPERTIES = "properties"
MAX_VALUE = "max_value"
MIN_VALUE = "min_value"
MULTIPLIER = "multiplier"
OPTIONAL = "optional"
PRECISION = "precision"
PRIORITY = "priority"
TARGET = "target"
READ_ONLY = "read_only"
STATE_CLASS = "state_class"
STEP = "step"
SWITCH = "switch"
COMBINE = "combine"
UNAVAILABLE = "unavailable"
ENTITY_CATEGORY = "entity_category"
FINISH_TIME = "finish_time"
TRANSLATION_KEY = "translation_key"
UNKNOWN_VALUE = "unknown_value"
UNIT = "unit"

# Seconds per unit of a remaining time that a ``finish_time`` sensor converts to a timestamp.
FINISH_TIME_UNITS = {"s": 1, "min": 60, "h": 3600}
WRITE = "write"

_LOGGER = logging.getLogger(__name__)


class _CombineSourceRequired(TypedDict):
    property: str


class CombineSource(_CombineSourceRequired, total=False):
    multiplier: float
    unknown_value: int


def _val(d: dict, key: str, default: Any = None) -> Any:
    """Return ``d[key]`` if the key is present with a non-None value, else ``default``."""
    if key in d and d[key] is not None:
        return d[key]
    return default


def _available_when(entry: dict, key: str = AVAILABLE_WHEN) -> dict[str, list[int]]:
    """Parse an ``available_when`` (or ``local_when``) map, normalizing single values to one-item lists."""
    conditions = _val(entry, key, {})
    return {
        name: list(allowed) if isinstance(allowed, list) else [allowed]
        for name, allowed in conditions.items()
    }


def available_when_met(status_list: Mapping[str, Any], available_when: dict[str, list[int]]) -> bool:
    """Return whether every property in ``available_when`` has one of its allowed values."""
    return all(status_list.get(name) in allowed for name, allowed in available_when.items())


def _include(entry: dict, name: str) -> tuple[list[str], dict[str, dict[str, list[int]]]]:
    """Return the property names in the ``include`` list of ``entry``, and the ``when`` conditions of its conditional
    entries (``{property: <name>, when: {...}}``) by name.

    Returns ``([], {})`` (with a warning) if ``include`` isn't a list of property names and conditional entries.
    """
    include = _val(entry, INCLUDE, [])
    names: list[str] = []
    when: dict[str, dict[str, list[int]]] = {}
    valid = isinstance(include, list)
    for item in include if valid else []:
        if isinstance(item, str):
            names.append(item)
        elif (
                isinstance(item, dict)
                and isinstance(item.get(PROPERTY), str)
                and isinstance(item.get(WHEN), dict)
                and set(item) == {PROPERTY, WHEN}
        ):
            names.append(item[PROPERTY])
            when[item[PROPERTY]] = {
                k: list(v) if isinstance(v, list) else [v] for k, v in item[WHEN].items()
            }
        else:
            valid = False
    if not valid:
        _LOGGER.warning(
            "Ignoring include on %s, must be a list of property names or {property, when} entries", name
        )
        return [], {}
    return names, when


def _command_extra(command: dict, name: str) -> dict[int | str, dict[str, int]]:
    """Return the ``command.extra`` map of ``command``, or ``{}`` (with a warning) if it isn't valid.

    Keys are written values or ``default``; values are maps of property name to value.
    """
    extra = _val(command, EXTRA, {})
    if not isinstance(extra, dict) or not all(
        (isinstance(k, int) or k == DEFAULT)
        and isinstance(v, dict)
        and all(isinstance(n, str) and isinstance(x, int) for n, x in v.items())
        for k, v in extra.items()
    ):
        _LOGGER.warning("Ignoring command.extra on %s, must map written values or default to property values", name)
        return {}
    return extra


class BinarySensor:
    device_class: BinarySensorDeviceClass | None
    options: dict[int, bool] = {0: False, 1: False, 2: True}

    def __init__(self, name: str, binary_sensor: dict | None):
        if binary_sensor is None:
            binary_sensor = {}
        device_class = _val(binary_sensor, DEVICE_CLASS)
        self.device_class = (
            BinarySensorDeviceClass(device_class) if device_class is not None else None
        )
        options = _val(binary_sensor, OPTIONS)
        if options is not None:
            self.options = options


class Climate:
    target: str | None
    options: dict
    unknown_value: int | None
    min_value: int | dict[str, int] | None
    max_value: int | dict[str, int] | None
    step: float | None
    # Tie-break when several properties map to the same climate target. The
    # lowest-priority candidate that the device actually exposes wins the
    # target; the rest fall back to their per-property platform (if any). Lower
    # number = preferred. Default is intentionally large so explicitly-ranked
    # candidates win.
    priority: int

    def __init__(self, name: str, climate: dict | None):
        if climate is None:
            climate = {}
        self.target = _val(climate, TARGET)
        if self.target is None:
            _LOGGER.warning("Missing climate.target for for %s", name)
        self.priority = _val(climate, PRIORITY, 100)
        self.options = _val(climate, OPTIONS, {})
        if not self.options and self.target in [
            FAN_MODE,
            HVAC_ACTION,
            HVAC_MODE,
            SWING_MODE,
            TEMPERATURE_UNIT,
        ]:
            _LOGGER.warning("Missing climate.options for %s", name)
        self.unknown_value = _val(climate, UNKNOWN_VALUE)
        self.min_value = _val(climate, MIN_VALUE)
        self.max_value = _val(climate, MAX_VALUE)
        self.step = _val(climate, STEP)
        if self.step is not None and self.step <= 0:
            _LOGGER.warning("Ignoring climate.step %s for %s, must be positive", self.step, name)
            self.step = None


class Humidifier:
    target: str | None
    options: dict
    device_class: HumidifierDeviceClass | None
    min_value: int | None
    max_value: int | None

    def __init__(self, name: str, humidifier: dict | None):
        if humidifier is None:
            humidifier = {}
        self.target = _val(humidifier, TARGET)
        if self.target is None:
            _LOGGER.warning("Missing humidifier.target for for %s", name)
        self.options = _val(humidifier, OPTIONS, {})
        if not self.options and self.target in [ACTION, MODE]:
            _LOGGER.warning("Missing humidifier.options for %s", name)
        device_class = _val(humidifier, DEVICE_CLASS)
        self.device_class = (
            HumidifierDeviceClass(device_class) if device_class is not None else None
        )
        self.min_value = _val(humidifier, MIN_VALUE)
        self.max_value = _val(humidifier, MAX_VALUE)


class Number:
    min_value: int | None
    max_value: int | None
    multiplier: float | None
    device_class: NumberDeviceClass | None
    unit: str | None
    command_name: str | None
    command_extra: dict[int | str, dict[str, int]]

    def __init__(self, name: str, number: dict | None):
        if number is None:
            number = {}
        self.min_value = _val(number, MIN_VALUE)
        self.max_value = _val(number, MAX_VALUE)
        self.unit = _val(number, UNIT) or None
        self.multiplier = _val(number, MULTIPLIER)
        command = _val(number, COMMAND, {})
        self.command_name = _val(command, NAME)
        self.command_extra = _command_extra(command, name)

        device_class = None
        device_class_value = _val(number, DEVICE_CLASS)
        if device_class_value is not None:
            device_class = NumberDeviceClass(device_class_value)
            if (
                device_class == NumberDeviceClass.PH
                or device_class == NumberDeviceClass.AQI
            ):
                if self.unit:
                    _LOGGER.warning(
                        "%s has device class %s and unit %s",
                        name,
                        device_class,
                        self.unit,
                    )
                    self.unit = None
            elif not self.unit:
                _LOGGER.warning("%s has device class, but no unit", name)
                device_class = None
        self.device_class = device_class


class Select:
    options: dict
    options_from_system_data: tuple[str, str] | None
    """(id field, name id field) in the device's program table when ``options`` are keyed by name id, else None."""
    unknown_value: int | None
    command_name: str | None
    command_adjust: int = 0
    command_extra: dict[int | str, dict[str, int]]

    def __init__(self, name: str, select: dict | None):
        if select is None:
            select = {}
        options = _val(select, OPTIONS)
        if options is None:
            _LOGGER.warning("Select %s has no options", name)
            self.options = {}
        else:
            self.options = options
        self.options_from_system_data = None
        if (from_system_data := _val(select, OPTIONS_FROM_SYSTEM_DATA)) is not None:
            self.options_from_system_data = (from_system_data[ID], from_system_data[NAME_ID])
        self.unknown_value = _val(select, UNKNOWN_VALUE)
        command = _val(select, COMMAND, {})
        self.command_name = _val(command, NAME)
        self.command_adjust = _val(command, ADJUST, 0)
        self.command_extra = _command_extra(command, name)


class Sensor:
    unknown_value: int | None
    min_value: int | None
    max_value: int | None
    multiplier: float | None
    read_only: bool | None
    state_class: SensorStateClass | None
    device_class: SensorDeviceClass | None
    unit: str | None
    options: dict[int, str] | None
    finish_time_unit: str | None
    """Unit of the remaining time when the sensor shows the finish time instead, else None."""

    def __init__(self, name: str, sensor: dict | None):
        if sensor is None:
            sensor = {}
        self.unknown_value = _val(sensor, UNKNOWN_VALUE)
        self.read_only = _val(sensor, READ_ONLY)
        self.unit = _val(sensor, UNIT) or None
        self.multiplier = _val(sensor, MULTIPLIER)
        state_class_value = _val(sensor, STATE_CLASS)
        self.state_class = (
            SensorStateClass(state_class_value) if state_class_value is not None else None
        )
        self.finish_time_unit = None
        if _val(sensor, FINISH_TIME, False):
            if self.unit in FINISH_TIME_UNITS:
                # The value is a remaining time in `unit`; the entity shows now + remaining
                # as a timestamp, so it has no unit, state class or other device class.
                self.finish_time_unit = self.unit
                self.unit = None
                if self.state_class:
                    _LOGGER.warning("%s has finish_time, but has state_class", name)
                    self.state_class = None
                self.device_class = SensorDeviceClass.TIMESTAMP
                # The integration computes the value, so it can't be written to the appliance.
                self.read_only = True
                return
            _LOGGER.warning(
                "%s has finish_time, but unit %s is not one of %s",
                name,
                self.unit,
                ", ".join(FINISH_TIME_UNITS),
            )

        device_class = None
        device_class_value = _val(sensor, DEVICE_CLASS)
        if device_class_value is not None:
            device_class = SensorDeviceClass(device_class_value)
            if device_class == SensorDeviceClass.ENUM:
                if self.unit:
                    _LOGGER.warning("%s has device class enum, but has unit", name)
                    device_class = None
                if self.state_class:
                    _LOGGER.warning(
                        "%s has device class enum, but has state_class", name
                    )
                    device_class = None
                options = _val(sensor, OPTIONS)
                if device_class and options is None:
                    _LOGGER.warning("%s has device class enum, but no options", name)
                    device_class = None
                else:
                    self.options = options
            elif device_class in [
                SensorDeviceClass.AQI,
                SensorDeviceClass.DATE,
                SensorDeviceClass.PH,
                SensorDeviceClass.TIMESTAMP,
            ]:
                if self.unit:
                    _LOGGER.warning(
                        "%s has device class %s and unit %s",
                        name,
                        device_class,
                        self.unit,
                    )
                    self.unit = None
            elif not self.unit:
                _LOGGER.warning("%s has device class, but no unit", name)
                device_class = None
        self.device_class = device_class


class Switch:
    device_class: SwitchDeviceClass | None
    off: int
    on: int
    command_name: str | None
    command_adjust: int = 0
    command_extra: dict[int | str, dict[str, int]]

    def __init__(self, name: str, switch: dict | None):
        if switch is None:
            switch = {}
        device_class = _val(switch, DEVICE_CLASS)
        self.device_class = (
            SwitchDeviceClass(device_class) if device_class is not None else None
        )
        self.off = _val(switch, OFF, 0)
        self.on = _val(switch, ON, 1)
        command = _val(switch, COMMAND, {})
        self.command_name = _val(command, NAME)
        self.command_adjust = _val(command, ADJUST, 0)
        self.command_extra = _command_extra(command, name)


class WaterHeater:
    target: str | None
    options: dict
    unknown_value: int | None
    min_value: int | dict[str, int] | None
    max_value: int | dict[str, int] | None

    def __init__(self, name: str, water_heater: dict | None):
        if water_heater is None:
            water_heater = {}
        self.target = _val(water_heater, TARGET)
        if self.target is None:
            _LOGGER.warning("Missing water_heater.target for for %s", name)
        self.options = _val(water_heater, OPTIONS, {})
        if not self.options and self.target in [
            CURRENT_OPERATION,
            IS_AWAY_MODE_ON,
            STATE,
            TEMPERATURE_UNIT,
        ]:
            _LOGGER.warning("Missing water_heater.options for %s", name)
        if self.target == STATE and STATE_OFF not in self.options.values():
            _LOGGER.warning("Missing state off for water_heater.options for %s", name)
        if self.target == STATE and len(self.options) < 2:
            _LOGGER.warning(
                "Require at least 2 valid states in water_heater.options for %s", name
            )
        self.unknown_value = _val(water_heater, UNKNOWN_VALUE)
        self.min_value = _val(water_heater, MIN_VALUE)
        self.max_value = _val(water_heater, MAX_VALUE)


class Property:
    name: str
    icon: str | None
    hide: bool
    disable: bool
    optional: bool
    unavailable: int | None
    available_when: dict[str, list[int]]
    entity_category: EntityCategory | None
    translation_key: str | None
    combine: list[CombineSource] | None
    include: list[str]
    """Names of the properties sent along whenever this property is written."""
    include_when: dict[str, dict[str, list[int]]]
    """For conditional ``include`` entries: the device states (by name) in which the property is sent along."""
    local: bool
    local_when: dict[str, list[int]]
    """For a local select: the device states in which the value is kept in HA. Otherwise it follows the device."""
    binary_sensor: BinarySensor
    climate: Climate
    humidifier: Humidifier
    number: Number
    sensor: Sensor
    select: Select
    switch: Switch
    water_heater: WaterHeater

    def __init__(self, entry: dict):
        self.name = entry[PROPERTY]
        self.icon = _val(entry, ICON) or None
        self.hide = bool(entry[HIDE]) if HIDE in entry else False
        self.disable = bool(entry[DISABLE]) if DISABLE in entry else False
        self.optional = bool(entry[OPTIONAL]) if OPTIONAL in entry else False
        self.unavailable = _val(entry, UNAVAILABLE)
        self.available_when = _available_when(entry)
        entity_category = _val(entry, ENTITY_CATEGORY)
        self.entity_category = (
            EntityCategory[entity_category.upper()] if entity_category is not None else None
        )
        self.combine = _val(entry, COMBINE)
        self.translation_key = _val(entry, TRANSLATION_KEY)
        self.include, self.include_when = _include(entry, self.name)
        self.local = bool(entry[LOCAL]) if LOCAL in entry else False
        self.local_when = _available_when(entry, LOCAL_WHEN)

        # A property may carry one device-level platform (climate / humidifier /
        # water_heater) AND one per-property platform (binary_sensor / number /
        # select / sensor / switch). The device-level block acts as a target
        # candidacy; when the device also exposes a higher-priority candidate for
        # that target, this property falls back to its per-property platform.
        if Platform.CLIMATE in entry:
            self.climate = Climate(self.name, entry[Platform.CLIMATE])
        elif Platform.HUMIDIFIER in entry:
            self.humidifier = Humidifier(self.name, entry[Platform.HUMIDIFIER])
        elif Platform.WATER_HEATER in entry:
            self.water_heater = WaterHeater(self.name, entry[Platform.WATER_HEATER])

        if Platform.BINARY_SENSOR in entry:
            self.binary_sensor = BinarySensor(self.name, entry[Platform.BINARY_SENSOR])
        elif Platform.NUMBER in entry:
            self.number = Number(self.name, entry[Platform.NUMBER])
        elif Platform.SENSOR in entry:
            self.sensor = Sensor(self.name, entry[Platform.SENSOR])
        elif Platform.SELECT in entry:
            self.select = Select(self.name, entry[Platform.SELECT])
        elif Platform.SWITCH in entry:
            self.switch = Switch(self.name, entry[Platform.SWITCH])
        elif not any(p in entry for p in PLATFORM_KEYS):
            self.sensor = Sensor(self.name, {})

        if self.local and not hasattr(self, Platform.NUMBER) and not hasattr(self, Platform.SELECT):
            _LOGGER.warning("Ignoring local on %s, only supported on number and select", self.name)
            self.local = False

    @property
    def command_name(self) -> str:
        """The property written to when this property is changed."""
        for platform in (Platform.SELECT, Platform.SWITCH, Platform.NUMBER):
            if hasattr(self, platform):
                return getattr(self, platform).command_name or self.name
        return self.name

    def command_extra(self, written: int | float) -> dict[str, int]:
        """The fixed properties ``command.extra`` sends along when ``written`` is written to this property."""
        for platform in (Platform.SELECT, Platform.SWITCH, Platform.NUMBER):
            if hasattr(self, platform):
                extra = getattr(self, platform).command_extra
                return extra.get(written, extra.get(DEFAULT, {}))
        return {}

    def command_value(self, value: int | float | None) -> tuple[str, int | float] | None:
        """Convert a status value to the ``(name, value)`` that writes it back.

        Returns None when there is no value to write back: the value is missing,
        or matches the ``unavailable`` or ``unknown_value`` sentinel.
        """
        if value is None or value == self.unavailable:
            return None
        if hasattr(self, Platform.SELECT):
            if value == self.select.unknown_value:
                return None
            return self.command_name, value - self.select.command_adjust
        if hasattr(self, Platform.SWITCH):
            return self.command_name, value - self.switch.command_adjust
        return self.command_name, value


class Button:
    """A button entity declared at the top level of a mapping.

    Buttons are for write-only commands: a press writes ``write`` to the
    device. ``available_when`` gates the button on read-back property values
    (every listed property must have one of its allowed values).
    """

    key: str
    icon: str | None
    available_when: dict[str, list[int]]
    include: list[str]
    include_when: dict[str, dict[str, list[int]]]
    write: dict[str, int]

    def __init__(self, entry: dict):
        self.key = entry[KEY]
        self.icon = _val(entry, ICON) or None
        self.available_when = _available_when(entry)
        self.include, self.include_when = _include(entry, f"button {self.key}")
        write = _val(entry, WRITE)
        if not write:
            _LOGGER.warning("Button %s has no write map", self.key)
            self.write = {}
        else:
            self.write = write


def _merge_buttons(base: list[dict], override: list[dict]) -> list[dict]:
    """Merge button lists by ``key``.

    Entries in ``override`` matching a key in ``base`` shallow-merge field by
    field (override wins; ``available_when``, ``include`` and ``write`` replace as a whole
    since they're collections). Entries with keys not in ``base`` are
    appended. ``disable: true`` removes the merged entry from the result —
    use it to suppress an inherited button on a variant that doesn't support
    the action.
    """
    by_key: dict[str, dict] = {b[KEY]: dict(b) for b in base}
    order: list[str] = [b[KEY] for b in base]
    for entry in override:
        key = entry[KEY]
        if key in by_key:
            by_key[key] = {**by_key[key], **entry}
        else:
            by_key[key] = dict(entry)
            order.append(key)
    return [by_key[k] for k in order if not by_key[k].get(DISABLE)]


@dataclass
class DeviceMapping:
    """Device mapping for a ConnectLife appliance"""

    # Todo: Refactor Climate dataclass
    climate: dict | None
    properties: dict[str, Property]
    buttons: list[Button]
    # Presets parsed from the climate block, keyed by preset name with the name
    # stripped from the value so it can be matched against a device status list.
    presets: dict[str, dict[str, int]] = field(default_factory=dict)
    # Display precision of the climate entity's temperatures (None = whole degrees,
    # or tenths if the target temperature step is below 1).
    precision: float | None = None
    # HVAC and fan modes set by several properties (e.g. one on/off flag per
    # mode), parsed from the climate block like presets: mode name -> values.
    hvac_modes: dict[str, dict[str, int]] = field(default_factory=dict)
    fan_modes: dict[str, dict[str, int]] = field(default_factory=dict)
    # Cloud statistics endpoint for this device family (None = none): "air_duct_energy"
    # (air conditioners) or "energy_consumption_curve" (appliances). Dispatched via the
    # statistics_sources registry.
    statistics_source: str | None = None
    # Per-sensor flags from the `statistics` block (sensor key -> create?). A sensor is
    # created only when listed true here; omitted or false means not created.
    statistics_sensors: dict[str, bool] = field(default_factory=dict)
    # Generic English device type name (e.g. "Washing machine") from the mapping
    # files' top-level `device_type_name`, used as a readable model fallback.
    device_type_name: str | None = None

    @property
    def uses_system_data(self) -> bool:
        """Whether a select takes its options from the device's program table (system data)."""
        return any(
            hasattr(prop, "select") and prop.select.options_from_system_data is not None
            for prop in self.properties.values()
        )

    def included_values(
            self,
            command: Mapping[str, int | float],
            status_list: Mapping[str, Any],
            include: list[str] | None = None,
            include_when: Mapping[str, dict[str, list[int]]] | None = None,
    ) -> dict[str, int | float]:
        """Return the writes for the properties to send along with ``command``.

        These are ``include`` plus the ``include`` of every property ``command``
        writes to. Each property is written back with its current status value,
        converted with its ``command``. Properties without a value to write back,
        whose write is already in ``command``, or whose ``when`` conditions
        (``include_when``) aren't met by ``status_list``, are skipped.
        """
        entries = [(name, (include_when or {}).get(name)) for name in include or []]
        for prop in self.properties.values():
            if prop.include and (prop.command_name in command or prop.name in command):
                entries.extend((name, prop.include_when.get(name)) for name in prop.include)
        values: dict[str, int | float] = {}
        for name, when in entries:
            if when and not available_when_met(status_list, when):
                continue
            prop = self.properties[name] if name in self.properties else None
            write = prop.command_value(status_list.get(name)) if prop else None
            if write is not None and write[0] not in command:
                values[write[0]] = write[1]
        return values

    def extra_values(self, command: Mapping[str, int | float]) -> dict[str, int]:
        """Return the fixed properties to send along with ``command``, from ``command.extra``.

        Properties already in ``command`` are skipped.
        """
        values: dict[str, int] = {}
        for prop in self.properties.values():
            name = prop.command_name
            if name in command:
                for extra_name, extra_value in prop.command_extra(command[name]).items():
                    if extra_name not in command:
                        values[extra_name] = extra_value
        return values


# Device-level platforms own a `target` and may coexist with a per-property
# platform on the same property (the per-property block is the fallback when
# another property wins the target).
DEVICE_PLATFORM_KEYS = (
    Platform.CLIMATE,
    Platform.HUMIDIFIER,
    Platform.WATER_HEATER,
)
PER_PROPERTY_PLATFORM_KEYS = (
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
)
PLATFORM_KEYS = DEVICE_PLATFORM_KEYS + PER_PROPERTY_PLATFORM_KEYS


def _merge_property(base: dict | None, override: dict) -> dict:
    """Merge ``override`` on top of ``base``.

    Top-level fields and platform-block fields inherit field-by-field from the
    base when the platform is unchanged. Collections (``options``, ``combine``,
    dict-valued ``min_value``/``max_value``, ``command``) replace as a whole.
    A field set to ``None`` in the override is preserved as ``None`` so parsers
    can detect "explicitly unset" — meaningful for ``state_class``, equivalent
    to absent for everything else.

    A bare platform key in the override (``switch:`` with no value, parsed as
    ``None``) is YAML shorthand for ``{}``: it means "this property uses the
    given platform with no overrides", not "remove the platform from base".

    A property's platforms are merged in two independent groups — the
    device-level platform (climate / humidifier / water_heater) and the
    per-property platform (binary_sensor / number / select / sensor / switch).
    Within a group, declaring a different platform key replaces the base's; an
    override that touches only one group leaves the other intact (so a subtype
    adding a ``climate`` candidacy keeps the base ``switch`` as the fallback,
    and a subtype tweaking the ``switch`` keeps the inherited ``climate``).
    To suppress an entity, use ``disable: true``.
    """
    if base is None:
        return dict(override)

    result = dict(base)
    for key, val in override.items():
        if key in PLATFORM_KEYS:
            continue
        result[key] = val

    for group in (PER_PROPERTY_PLATFORM_KEYS, DEVICE_PLATFORM_KEYS):
        _merge_platform_group(result, base, override, group)
    return result


def _merge_platform_group(result: dict, base: dict, override: dict, group: tuple) -> None:
    """Merge the ``override`` platform within ``group`` onto ``result`` in place.

    ``result`` already carries the base's platform for this group (it starts as
    a copy of ``base``). If the override declares no platform in this group, the
    base's platform is left untouched.
    """
    base_plat = next((p for p in group if p in base), None)
    override_plat = next((p for p in group if p in override), None)
    if override_plat is None:
        return
    override_val = override[override_plat]
    if base_plat == override_plat:
        inner_override = {} if override_val is None else override_val
        result[override_plat] = _merge_platform_block(base[base_plat], inner_override)
        return
    if base_plat is not None:
        result.pop(base_plat, None)
    result[override_plat] = override_val


def _merge_platform_block(base, override):
    if override is None:
        return None
    if base is None:
        return dict(override)
    result = dict(base)
    result.update(override)
    return result


def _value_sets(climate: dict | None, key: str, name_key: str) -> dict[str, dict[str, int]]:
    """Parse a list of ``{name_key: name, property: value, ...}`` into name -> values.

    The name is stripped from the values so they can be matched against a device
    status list and sent as a command.
    """
    return {
        entry[name_key]: {k: v for k, v in entry.items() if k != name_key}
        for entry in _val(climate or {}, key, [])
    }


def _load_yaml(path: str) -> tuple[bool, Any]:
    """Return ``(found, parsed_yaml)``.

    An empty file (a subtype file with only ``# Uses default mappings``) is
    ``(True, None)`` — present, no overrides — distinct from a missing file
    ``(False, None)``, so callers don't emit spurious "no mapping
    found" warnings for placeholder subtype files.
    """
    try:
        data = pkgutil.get_data(__name__, path)
    except FileNotFoundError:
        return False, None
    if data is None:
        return False, None
    return True, yaml.safe_load(data)


class DeviceMappings:

    mappings: dict[str, DeviceMapping] = {}

    @classmethod
    def get_mapping(cls, appliance: ConnectLifeAppliance) -> DeviceMapping:
        key = f"{appliance.device_type_code}-{appliance.device_feature_code}"
        if key in cls.mappings:
            return cls.mappings[key]

        climate: dict | None = None
        device_type_name: str | None = None
        statistics: dict | None = None
        raw_entries: dict[str, dict] = {}
        raw_buttons: list[dict] = []

        base_found, base_data = _load_yaml(
            f"mappings/{appliance.device_type_code}.yaml"
        )
        if base_data is not None:
            device_type_name = _val(base_data, DEVICE_TYPE_NAME, device_type_name)
            statistics = _val(base_data, STATISTICS, statistics)
            if base_data.get(Platform.CLIMATE) is not None:
                climate = dict(base_data[Platform.CLIMATE])
            if PROPERTIES in base_data and base_data[PROPERTIES] is not None:
                for prop in base_data[PROPERTIES]:
                    raw_entries[prop[PROPERTY]] = prop
            if BUTTONS in base_data and base_data[BUTTONS] is not None:
                raw_buttons = list(base_data[BUTTONS])

        sub_found, sub_data = _load_yaml(f"mappings/{key}.yaml")
        if not sub_found and not base_found:
            _LOGGER.warning(
                "No mapping found for %s (%s)",
                appliance.device_nickname,
                key,
            )
        elif not sub_found:
            _LOGGER.info(
                "No mapping for the model of %s (%s), using the %s mapping",
                appliance.device_nickname,
                key,
                appliance.device_type_code,
            )
        if sub_data is not None:
            device_type_name = _val(sub_data, DEVICE_TYPE_NAME, device_type_name)
            statistics = _val(sub_data, STATISTICS, statistics)
            if sub_data.get(Platform.CLIMATE) is not None:
                # Each key (presets, hvac_modes, fan_modes) replaces the base's as a whole.
                climate = {**(climate or {}), **sub_data[Platform.CLIMATE]}
            if PROPERTIES in sub_data and sub_data[PROPERTIES] is not None:
                for prop in sub_data[PROPERTIES]:
                    name = prop[PROPERTY]
                    raw_entries[name] = _merge_property(raw_entries.get(name), prop)
            if BUTTONS in sub_data and sub_data[BUTTONS] is not None:
                raw_buttons = _merge_buttons(raw_buttons, sub_data[BUTTONS])

        properties: dict[str, Property] = defaultdict(
            lambda: Property({PROPERTY: "default", OPTIONAL: True})
        )
        for name, entry in raw_entries.items():
            properties[name] = Property(entry)

        for prop in list(properties.values()):
            if prop.combine:
                for source in prop.combine:
                    properties[source[PROPERTY]].disable = True

        buttons = [Button(b) for b in raw_buttons]

        statistics = statistics or {}
        statistics_source = _val(statistics, SOURCE)
        statistics_sensors = {
            sensor_key: bool(create)
            for sensor_key, create in statistics.items()
            if sensor_key != SOURCE
        }

        # Parse presets into a name -> values map. The preset name is stripped
        # from the value so it can be matched against a device status list.
        presets = _value_sets(climate, PRESETS, PRESET)

        hvac_modes = _value_sets(climate, HVAC_MODES, HVAC_MODE)
        fan_modes = _value_sets(climate, FAN_MODES, FAN_MODE)

        precision = _val(climate or {}, PRECISION)
        if precision is not None and precision not in (0.1, 0.5, 1):
            _LOGGER.warning("Ignoring climate.precision %s for %s, must be 0.1, 0.5 or 1", precision, key)
            precision = None

        mapping = DeviceMapping(
            climate=climate,
            properties=properties,
            buttons=buttons,
            presets=presets,
            precision=precision,
            hvac_modes=hvac_modes,
            fan_modes=fan_modes,
            statistics_source=statistics_source,
            statistics_sensors=statistics_sensors,
            device_type_name=device_type_name,
        )
        cls.mappings[key] = mapping
        return mapping
