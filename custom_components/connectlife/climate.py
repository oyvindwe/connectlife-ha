"""Provides climate entities for ConnectLife."""
import asyncio
import logging

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityDescription,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
    PRESET_NONE
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, Platform, PRECISION_TENTHS, PRECISION_WHOLE, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    DOMAIN,
    FAN_MODE,
    HVAC_MODE,
    HVAC_ACTION,
    IS_ON,
    SWING_MODE,
    SWING_HORIZONTAL_MODE,
    TARGET_HUMIDITY,
    TARGET_TEMPERATURE,
    TEMPERATURE_UNIT,
)
from .coordinator import ConnectLifeCoordinator
from .device_mappings import DeviceMappings, DeviceMapping
from .entity import ConnectLifeEntity
from .utils import (
    climate_target_bindings,
    device_target_overrides,
    has_platform,
    native_attr,
    to_temperature_map,
    normalize_temperature_unit,
)
from connectlife.appliance import ConnectLifeAppliance

_LOGGER = logging.getLogger(__name__)

# Some ACs load the new mode's default setpoint when the HVAC mode changes. How long they take varies (up to 7 seconds
# seen). After a mode change, the target temperature is sent again after the first delay, and after each of the
# following delays if the device then reports another one.
MODE_CHANGE_TARGET_DELAYS = (2, 4, 6, 8)

TEMPERATURE_UNIT_ATTR = native_attr(ClimateEntity, "temperature_unit")
TARGET_TEMPERATURE_ATTR = native_attr(ClimateEntity, TARGET_TEMPERATURE)

HVAC_MODE_ALIASES = {
    "eco": HVACMode.COOL,
}
HVAC_MODE_VALUES = {mode.value for mode in HVACMode}


def _add_hvac_mode_mapping(
        raw_mode: int,
        mode_value: str,
        hvac_modes: list[HVACMode],
        hvac_mode_map: dict[int, HVACMode],
        hvac_mode_reverse_map: dict[HVACMode, int],
) -> None:
    """Add a raw HVAC mode mapping if Home Assistant can represent it."""
    if mode_value in HVAC_MODE_VALUES:
        mode = HVACMode(mode_value)
        add_selectable_mapping = True
    elif mode_value in HVAC_MODE_ALIASES:
        mode = HVAC_MODE_ALIASES[mode_value]
        add_selectable_mapping = False
    else:
        return

    hvac_mode_map[raw_mode] = mode
    if add_selectable_mapping:
        if mode not in hvac_modes:
            hvac_modes.append(mode)
        if mode not in hvac_mode_reverse_map:
            hvac_mode_reverse_map[mode] = raw_mode


def _first_match(modes: dict, status_list: dict):
    """The first mode whose values all match the status list, or None."""
    for mode, values in modes.items():
        if values.items() <= status_list.items():
            return mode
    return None


async def async_setup_entry(
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up ConnectLife sensors."""
    coordinator = hass.data[DOMAIN][config_entry.entry_id]
    entities = []
    for appliance in coordinator.data.values():
        mapping = DeviceMappings.get_mapping(appliance)
        if is_climate(mapping):
            entities.append(ConnectLifeClimate(
                coordinator,
                appliance,
                mapping
            ))
    async_add_entities(entities)


def is_climate(mapping: DeviceMapping):
    for prop in mapping.properties.values():
        if has_platform(Platform.CLIMATE, prop):
            return True
    return False


class ConnectLifeClimate(ConnectLifeEntity, ClimateEntity):
    """Climate class for ConnectLife."""

    _attr_name = None
    _attr_precision = PRECISION_WHOLE
    _attr_target_temperature_step = 1
    _attr_hvac_mode = None
    # Keeps the target temperature after a mode change (see MODE_CHANGE_TARGET_DELAYS).
    _keep_target_task: asyncio.Task | None = None
    _target_to_keep: dict[str, int | float]
    unknown_values: dict[str, int | None]
    target_map: dict[str, str]
    fan_mode_map: dict[int, str]
    fan_mode_reverse_map: dict[str, int]
    hvac_action_map: dict[int, HVACAction]
    hvac_mode_map: dict[int, HVACMode]
    hvac_mode_reverse_map: dict[HVACMode, int]
    preset_map: dict[str, dict[str, int]]
    hvac_mode_values: dict[HVACMode, dict[str, int]]
    fan_mode_values: dict[str, dict[str, int]]
    swing_mode_map: dict[int, str]
    swing_mode_reverse_map: dict[str, int]
    temperature_unit_map: dict[int, UnitOfTemperature]
    min_temperature_map: dict[str, int]
    max_temperature_map: dict[str, int]

    def __init__(
            self,
            coordinator: ConnectLifeCoordinator,
            appliance: ConnectLifeAppliance,
            mapping: DeviceMapping
    ):
        """Initialize the entity."""
        super().__init__(coordinator, appliance, "climate", Platform.CLIMATE)
        # Commands are built from the current state, so they must not overlap: a mode change built while a new target
        # temperature is still being sent would carry the old one.
        self._command_lock = asyncio.Lock()

        self.entity_description = ClimateEntityDescription(
            key=self._attr_unique_id,
            name=appliance.device_nickname,
            translation_key=DOMAIN
        )

        setattr(self, TEMPERATURE_UNIT_ATTR, UnitOfTemperature.CELSIUS)
        self.fan_mode_map = {}
        self.fan_mode_reverse_map = {}
        self.hvac_action_map = {}
        self.hvac_mode_map = {}
        self.hvac_mode_reverse_map = {}
        self.preset_map = {}
        self.hvac_mode_values = {}
        self.fan_mode_values = {}
        self.swing_mode_map = {}
        self.swing_mode_reverse_map = {}
        self.swing_horizontal_mode_map = {}
        self.swing_horizontal_mode_reverse_map = {}
        self.temperature_unit_map = {}
        self.min_temperature_map = {}
        self.max_temperature_map = {}
        self.unknown_values = {}

        # When several properties claim the same climate target, the lowest-
        # priority candidate the device exposes wins (see climate_target_bindings),
        # unless the user pinned a specific property via the options flow.
        overrides = device_target_overrides(coordinator.config_entry, appliance.device_id)
        self.target_map = climate_target_bindings(appliance, mapping, overrides)

        hvac_modes: list[HVACMode] = []
        for target, status in self.target_map.items():
            if target == IS_ON:
                self._attr_supported_features |= ClimateEntityFeature.TURN_OFF
                self._attr_supported_features |= ClimateEntityFeature.TURN_ON
                hvac_modes.append(HVACMode.OFF)
            elif target == TARGET_HUMIDITY:
                self._attr_supported_features |= ClimateEntityFeature.TARGET_HUMIDITY
                self._attr_target_humidity = None
                self._attr_min_humidity = mapping.properties[status].climate.min_value  # type: ignore[assignment]
                self._attr_max_humidity = mapping.properties[status].climate.max_value  # type: ignore[assignment]
            elif target == TARGET_TEMPERATURE:
                self._attr_supported_features |= ClimateEntityFeature.TARGET_TEMPERATURE
                setattr(self, TARGET_TEMPERATURE_ATTR, None)
                self.min_temperature_map = to_temperature_map(mapping.properties[status].climate.min_value)
                if min_temp := self.get_temperature_limit(self.min_temperature_map):
                    self._attr_min_temp = min_temp
                self.max_temperature_map = to_temperature_map(mapping.properties[status].climate.max_value)
                if max_temp := self.get_temperature_limit(self.max_temperature_map):
                    self._attr_max_temp = max_temp
                if step := mapping.properties[status].climate.step:
                    self._attr_target_temperature_step = step
            elif target == TEMPERATURE_UNIT:
                for k, v in mapping.properties[status].climate.options.items():
                    unit = normalize_temperature_unit(v)
                    if isinstance(unit, UnitOfTemperature):
                        self.temperature_unit_map[k] = unit
            elif target == HVAC_MODE:
                for (k, v) in mapping.properties[status].climate.options.items():
                    _add_hvac_mode_mapping(
                        k,
                        v,
                        hvac_modes,
                        self.hvac_mode_map,
                        self.hvac_mode_reverse_map,
                    )
            elif target == FAN_MODE:
                self.fan_mode_map = mapping.properties[status].climate.options
                self.fan_mode_reverse_map = {v: k for k, v in self.fan_mode_map.items()}
                self._attr_fan_modes = list(self.fan_mode_map.values())
                self._attr_supported_features |= ClimateEntityFeature.FAN_MODE
                self._attr_fan_mode = None
            elif target == SWING_MODE:
                self.swing_mode_map = mapping.properties[status].climate.options
                self.swing_mode_reverse_map = {v: k for k, v in self.swing_mode_map.items()}
                self._attr_swing_modes = list(self.swing_mode_map.values())
                self._attr_supported_features |= ClimateEntityFeature.SWING_MODE
                self._attr_swing_mode = None
            elif target == SWING_HORIZONTAL_MODE:
                self.swing_horizontal_mode_map = mapping.properties[status].climate.options
                self.swing_horizontal_mode_reverse_map = {v: k for k, v in self.swing_horizontal_mode_map.items()}
                self._attr_swing_horizontal_modes = list(self.swing_horizontal_mode_map.values())
                self._attr_supported_features |= ClimateEntityFeature.SWING_HORIZONTAL_MODE
                self._attr_swing_horizontal_mode = None
            elif target == HVAC_ACTION:
                actions = [action.value for action in HVACAction]
                for (k, v) in mapping.properties[status].climate.options.items():
                    if v in actions:
                        self.hvac_action_map[k] = HVACAction(v)
                    else:
                        _LOGGER.warning("Not mapping %d to unknown HVACAction %s", k, v)
            self.unknown_values[status] = mapping.properties[status].climate.unknown_value

        if mapping.precision is not None:
            self._attr_precision = mapping.precision
        elif (self._attr_target_temperature_step or 1) < 1:
            # Show decimal setpoints even if the mapping doesn't set a precision.
            self._attr_precision = PRECISION_TENTHS

        # Modes set by several properties apply only when no single property
        # claims the target.
        if mapping.hvac_modes and HVAC_MODE not in self.target_map:
            for name, values in mapping.hvac_modes.items():
                if name in HVAC_MODE_VALUES and name != HVACMode.OFF:
                    mode = HVACMode(name)
                    self.hvac_mode_values[mode] = values
                    if mode not in hvac_modes:
                        hvac_modes.append(mode)
                else:
                    _LOGGER.warning("Not mapping unknown HVAC mode %s for %s", name, self.nickname)
        if mapping.fan_modes and FAN_MODE not in self.target_map:
            self.fan_mode_values = mapping.fan_modes
            self._attr_fan_modes = list(self.fan_mode_values.keys())
            self._attr_supported_features |= ClimateEntityFeature.FAN_MODE
            self._attr_fan_mode = None

        if mapping.presets:
            self.preset_map = mapping.presets
            self._attr_preset_modes = list(self.preset_map.keys())
            if PRESET_NONE not in self._attr_preset_modes:
                self._attr_preset_modes.append(PRESET_NONE)
            self._attr_preset_mode = None
            self._attr_supported_features |= ClimateEntityFeature.PRESET_MODE

        if HVAC_MODE not in self.target_map and not self.hvac_mode_values:
            # Assume auto
            hvac_modes.append(HVACMode.AUTO)
            if IS_ON not in self.target_map:
                self._attr_hvac_mode = HVACMode.AUTO
        self._attr_hvac_modes = hvac_modes

        self.update_state()

    @callback
    def update_state(self) -> None:
        is_on = True
        hvac_mode = HVACMode.AUTO
        for target, status in self.target_map.items():
            if status in self.coordinator.data[self.device_id].status_list:
                value = self.coordinator.data[self.device_id].status_list[status]
                if target == IS_ON:
                    # TODO: Support value mapping
                    if value == 0:
                        is_on = False
                elif target == HVAC_MODE:
                    if value in self.hvac_mode_map:
                        hvac_mode = self.hvac_mode_map[value]
                    else:
                        # Map to None without warning as we cannot add custom HVAC modes.
                        hvac_mode = None
                elif target == HVAC_ACTION:
                    if value in self.hvac_action_map:
                        self._attr_hvac_action = self.hvac_action_map[value]
                    else:
                        # Map to None without warning as we cannot add custom HVAC actions.
                        self._attr_hvac_action = None
                elif target == FAN_MODE:
                    self._attr_fan_mode = self._map_option(self.fan_mode_map, status, value)
                elif target == SWING_MODE:
                    self._attr_swing_mode = self._map_option(self.swing_mode_map, status, value)
                elif target == SWING_HORIZONTAL_MODE:
                    self._attr_swing_horizontal_mode = self._map_option(
                        self.swing_horizontal_mode_map, status, value
                    )
                elif target == TEMPERATURE_UNIT:
                    if value in self.temperature_unit_map:
                        setattr(self, TEMPERATURE_UNIT_ATTR, self.temperature_unit_map[value])
                        if min_temp := self.get_temperature_limit(self.min_temperature_map):
                            self._attr_min_temp = min_temp
                        if max_temp := self.get_temperature_limit(self.max_temperature_map):
                            self._attr_max_temp = max_temp
                    else:
                        _LOGGER.warning("Got unexpected value %d for %s (%s)", value, status, self.nickname)
                else:
                    if value == self.unknown_values[status]:
                        value = None
                    setattr(self, native_attr(ClimateEntity, target), value)

        status_list = self.coordinator.data[self.device_id].status_list
        if self.hvac_mode_values:
            hvac_mode = _first_match(self.hvac_mode_values, status_list)
        if self.fan_mode_values:
            self._attr_fan_mode = _first_match(self.fan_mode_values, status_list)

        if self._attr_supported_features & ClimateEntityFeature.PRESET_MODE:
            # If current preset matches, don't change
            if (
                    self._attr_preset_mode not in self.preset_map
                    or not self.preset_map[self._attr_preset_mode].items() <= status_list.items()
            ):
                preset_mode = PRESET_NONE
                for preset, preset_map in self.preset_map.items():
                    if preset_map.items() <= status_list.items():
                        preset_mode = preset
                        break
                self._attr_preset_mode = preset_mode

        self._attr_hvac_mode = hvac_mode if is_on else HVACMode.OFF

    def _map_option(self, options: dict[int, str], status: str, value: int) -> str | None:
        if value in options:
            return options[value]
        if value != self.unknown_values[status]:
            _LOGGER.warning("Got unexpected value %d for %s (%s)", value, status, self.nickname)
        return None

    def get_temperature_limit(self, temperature_map: dict[str, int]) -> int | None:
        unit = getattr(self, TEMPERATURE_UNIT_ATTR)
        if temperature_map and unit in temperature_map:
            return temperature_map[unit]
        else:
            return None

    async def async_set_humidity(self, humidity):
        """Set new target humidity."""
        await self.async_update_device({self.target_map[TARGET_HUMIDITY]: round(humidity)})

    async def async_set_temperature(self, **kwargs) -> None:
        """Set new target temperature."""
        if ATTR_TEMPERATURE in kwargs:
            target = {self.target_map[TARGET_TEMPERATURE]: self.round_temperature(kwargs[ATTR_TEMPERATURE])}
            self._target_to_keep = target
            async with self._command_lock:
                await self.async_update_device(target)

    async def async_turn_on(self):
        """Turn the entity on."""
        # TODO: Support value mapping
        async with self._command_lock:
            await self.async_update_device(self.add_target_temperature({self.target_map[IS_ON]: 1}))

    async def async_turn_off(self):
        """Turn the entity off."""
        # TODO: Support value mapping
        self._cancel_keep_target()
        async with self._command_lock:
            await self.async_update_device({self.target_map[IS_ON]: 0})

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set the HVAC mode."""
        if hvac_mode == HVACMode.OFF:
            await self.async_turn_off()
        else:
            self._cancel_keep_target()
            async with self._command_lock:
                await self._async_send_hvac_mode(hvac_mode)

    async def _async_send_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Turn on in the HVAC mode, keeping the target temperature."""
        request = {}
        if self._attr_supported_features & ClimateEntityFeature.TURN_ON:
            # TODO: Support value mapping
            request[self.target_map[IS_ON]] = 1
        mode_request = {}
        if HVAC_MODE in self.target_map:
            mode_request[self.target_map[HVAC_MODE]] = self.hvac_mode_reverse_map[hvac_mode]
        elif hvac_mode in self.hvac_mode_values:
            mode_request.update(self.hvac_mode_values[hvac_mode])
        status_list = self.coordinator.data[self.device_id].status_list
        # Setting the mode resets the setpoint and fan speed on some ACs even if it is the current mode, so leave it
        # out when the device already has it (it is kept while off).
        mode_changes = not mode_request.items() <= status_list.items()
        if mode_changes or not request:
            request.update(mode_request)
        target = self.add_target_temperature({})
        await self.async_update_device({**request, **target})
        if mode_changes and target:
            self._target_to_keep = target
            self._keep_target_task = self.coordinator.config_entry.async_create_background_task(
                self.hass, self._async_keep_target(), f"{DOMAIN} keep target temperature"
            )

    async def _async_keep_target(self) -> None:
        """Send the target temperature again after a mode change, until the device has it."""
        for attempt, delay in enumerate(MODE_CHANGE_TARGET_DELAYS):
            await asyncio.sleep(delay)
            if attempt:
                # Poll, as pushed values that differ from a recent command are ignored.
                await self.coordinator.async_refresh()
            async with self._command_lock:
                appliance = self.coordinator.data.get(self.device_id)
                if appliance is None or (attempt and self._target_to_keep.items() <= appliance.status_list.items()):
                    continue
                try:
                    await self.async_update_device(self._target_to_keep)
                except HomeAssistantError as err:
                    _LOGGER.debug("Failed to keep target temperature for %s: %s", self.nickname, err)

    def _cancel_keep_target(self) -> None:
        """Stop keeping the target temperature, as a new command replaces it."""
        if self._keep_target_task:
            self._keep_target_task.cancel()
            self._keep_target_task = None

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        """Set the fan mode."""
        if fan_mode in self.fan_mode_values:
            await self.async_update_device(dict(self.fan_mode_values[fan_mode]))
        else:
            await self.async_update_device({
                self.target_map[FAN_MODE]: self.fan_mode_reverse_map[fan_mode]
            })

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set the preset mode."""
        self._cancel_keep_target()
        self._attr_preset_mode = preset_mode # Set to avoid changing to an overlapping preset
        if preset_mode in self.preset_map:
            await self.async_update_device(self.preset_map[preset_mode])

    async def async_set_swing_mode(self, swing_mode: str) -> None:
        """Set the swing mode."""
        await self.async_update_device({
            self.target_map[SWING_MODE]: self.swing_mode_reverse_map[swing_mode]
        })

    async def async_set_swing_horizontal_mode(self, swing_horizontal_mode: str) -> None:
        """Set the swing horizontal mode."""
        await self.async_update_device({
            self.target_map[SWING_HORIZONTAL_MODE]: self.swing_horizontal_mode_reverse_map[swing_horizontal_mode]
        })

    def add_target_temperature(self, request: dict[str, int | float]) -> dict[str, int | float]:
        # Some ACs report a target of 0 in modes without a setpoint (e.g. dry), and reject
        # the whole command if it is sent back, so only send a target within the limits.
        target = getattr(self, TARGET_TEMPERATURE_ATTR)
        if (
            TARGET_TEMPERATURE in self.target_map
            and target is not None
            and self.min_temp <= target <= self.max_temp
        ):
            request[self.target_map[TARGET_TEMPERATURE]] = self.round_temperature(target)
        return request

    def round_temperature(self, temperature: float) -> int | float:
        """Round to the target temperature step, keeping integers for whole-degree devices."""
        step = self._attr_target_temperature_step or 1
        if step >= 1:
            return round(temperature)
        rounded = round(round(temperature / step) * step, 2)
        return int(rounded) if rounded.is_integer() else rounded
