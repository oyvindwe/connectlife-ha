"""Provides a sensor for ConnectLife."""

import datetime
import logging
import math
import voluptuous as vol
from homeassistant.components.sensor import (
    SensorEntity,
    SensorDeviceClass,
    SensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers import config_validation as cv, entity_platform
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    SW_VERSION_PROPERTY,
)
from .action_hints import log_hints
from .coordinator import ConnectLifeCoordinator, ConnectLifeStatisticsCoordinator
from .device_mappings import FINISH_TIME_UNITS, DeviceMappings, DeviceMapping, Property
from .entity import ConnectLifeEntity
from .statistics_sources import StatisticsSensorDef, enabled_sensors
from connectlife.appliance import ConnectLifeAppliance, MAX_DATETIME
from .utils import climate_bound_properties, device_target_overrides, has_platform, to_unit

SERVICE_SET_VALUE = "set_value"

# A finish time keeps its value while a new estimate is within this of it, so that it does
# not change on every update while the remaining time counts down.
FINISH_TIME_TOLERANCE = datetime.timedelta(minutes=1)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up ConnectLife sensors."""
    coordinator = hass.data[DOMAIN][config_entry.entry_id]
    statistics_coordinator = hass.data[DOMAIN].get(f"{config_entry.entry_id}_statistics")
    for appliance in coordinator.data.values():
        mapping = DeviceMappings.get_mapping(appliance)
        overrides = device_target_overrides(config_entry, appliance.device_id)
        climate_bound = climate_bound_properties(appliance, mapping, overrides)
        async_add_entities(
            ConnectLifeStatusSensor(
                coordinator, appliance, s, mapping.properties[s], mapping
            )
            for s in appliance.status_list
            if s != SW_VERSION_PROPERTY
            and has_platform(Platform.SENSOR, mapping.properties[s])
            and s not in climate_bound
        )
        async_add_entities(
            ConnectLifeStatusSensor(
                coordinator, appliance, name, prop, mapping
            )
            for name, prop in mapping.properties.items()
            if prop.combine
            and name not in appliance.status_list
            and has_platform(Platform.SENSOR, prop)
            and any(
                src["property"] in appliance.status_list
                for src in prop.combine
            )
        )
    if statistics_coordinator is not None:
        for appliance in coordinator.data.values():
            mapping = DeviceMappings.get_mapping(appliance)
            async_add_entities(
                ConnectLifeStatisticsSensor(coordinator, statistics_coordinator, appliance, sensor)
                for sensor in enabled_sensors(
                    mapping.statistics_source, mapping.statistics_sensors
                )
            )

    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service(
        SERVICE_SET_VALUE,
        {vol.Required("value"): cv.positive_int},
        "async_set_value",
    )


class ConnectLifeStatusSensor(ConnectLifeEntity, SensorEntity):
    """Sensor class for ConnectLife arbitrary status."""

    def __init__(
        self,
        coordinator: ConnectLifeCoordinator,
        appliance: ConnectLifeAppliance,
        status: str,
        prop: Property,
        mapping: DeviceMapping,
    ):
        """Initialize the entity."""
        super().__init__(coordinator, appliance, status, Platform.SENSOR)
        self.status = status
        self._unavailable_status = status
        self._unavailable_value = prop.unavailable
        self._available_when = prop.available_when
        self.combine = prop.combine
        self.read_only = True if self.combine else prop.sensor.read_only
        self.multiplier = prop.sensor.multiplier
        self.unknown_value = prop.sensor.unknown_value
        self.finish_time_unit = prop.sensor.finish_time_unit
        self._finish_time: datetime.datetime | None = None

        device_class = prop.sensor.device_class
        self.options_map: dict[int, str] | None = None
        current_value = self.coordinator.data[self.device_id].status_list.get(status)
        if device_class == SensorDeviceClass.ENUM and prop.sensor.options is not None:
            # Copy: unmapped values are added per-entity, avoid leaking to other appliances.
            self.options_map = dict(prop.sensor.options)
            self._attr_options = list(self.options_map.values())
        elif device_class is None and isinstance(current_value, datetime.datetime):
            device_class = SensorDeviceClass.TIMESTAMP
        if (
            device_class == SensorDeviceClass.TIMESTAMP
            and self.unknown_value is None
            and self.finish_time_unit is None
        ):
            self.unknown_value = MAX_DATETIME
        state_class = prop.sensor.state_class
        self.entity_description = SensorEntityDescription(
            key=self._attr_unique_id,
            device_class=device_class,
            entity_registry_visible_default=not prop.hide,
            entity_registry_enabled_default=not prop.optional,
            icon=prop.icon,
            name=status.replace("_", " "),
            native_unit_of_measurement=to_unit(
                prop.sensor.unit, appliance=appliance, mapping=mapping
            ),
            state_class=state_class,
            translation_key=self.to_translation_key(prop.translation_key or status),
            entity_category=prop.entity_category,
        )
        self._refresh_state()

    @callback
    def update_state(self):
        self._update_native_value()
        if self.finish_time_unit is not None:
            self._attr_native_value = self._finish_time = self._to_finish_time(
                self._attr_native_value, self.finish_time_unit
            )

    def _to_finish_time(self, remaining, unit: str) -> datetime.datetime | None:
        """Turn a remaining time into the time the program finishes: now + remaining.

        Rounded to the precision of the remaining time (whole seconds for ``s``, whole
        minutes for ``min`` and ``h``). The previous finish time is kept while the new one
        is within FINISH_TIME_TOLERANCE of it. None when there is no time left, or the
        device is offline.
        """
        appliance = self.coordinator.data[self.device_id]
        if (
            not isinstance(remaining, (int, float))
            or remaining <= 0
            or appliance.offline_state != 1
        ):
            return None
        seconds = remaining * FINISH_TIME_UNITS[unit]
        finish = dt_util.utcnow() + datetime.timedelta(seconds=seconds)
        precision = 1 if unit == "s" else 60
        finish = datetime.datetime.fromtimestamp(
            math.floor(finish.timestamp() / precision + 0.5) * precision, tz=datetime.UTC
        )
        if self._finish_time is not None and abs(finish - self._finish_time) <= FINISH_TIME_TOLERANCE:
            return self._finish_time
        return finish

    def _update_native_value(self) -> None:
        status_list = self.coordinator.data[self.device_id].status_list
        if self.combine:
            value = 0.0
            has_sources = False
            for source in self.combine:
                src_value = status_list.get(source["property"])
                if src_value is not None and isinstance(src_value, (int, float)):
                    if "unknown_value" in source and src_value == source["unknown_value"]:
                        continue
                    value += src_value * source.get("multiplier", 1)
                    has_sources = True
            if has_sources:
                if value == self.unknown_value:
                    self._attr_native_value = None
                else:
                    if self.multiplier is not None:
                        value *= self.multiplier
                    self._attr_native_value = value
                return
            elif self.status not in status_list:
                self._attr_native_value = None
                return
        if self.status in status_list:
            value = status_list[self.status]
            if self.device_class == SensorDeviceClass.ENUM and self.options_map is not None:
                if value in self.options_map:
                    value = self.options_map[value]
                elif value != self.unknown_value:
                    str_value = str(value)
                    if self._attr_options is not None and str_value not in self._attr_options:
                        _LOGGER.warning(
                            "Got unexpected value %s for %s (%s)",
                            str_value,
                            self.status,
                            self.nickname,
                        )
                        self.options_map[value] = str_value
                        self._attr_options = [*self._attr_options, str_value]
                    value = str_value
            if value == self.unknown_value:
                self._attr_native_value = None
            else:
                if self.multiplier is not None and value is not None:
                    value *= self.multiplier  # type: ignore[operator]
                self._attr_native_value = value

    async def async_set_value(self, value: int) -> None:
        """Set value for this sensor."""
        _LOGGER.debug("Setting %s to %d on %s", self.status, value, self.nickname)
        if self.read_only:
            raise ServiceValidationError(
                f"{self.entity_description.name} is read-only on {self.nickname}"
            )
        await self.async_update_device({self.status: value})
        # A sensor has no control, so this asks for feedback (see action_hints for the rules).
        if appliance := self.coordinator.data.get(self.device_id):
            log_hints(
                self.hass,
                f"{DOMAIN}.{SERVICE_SET_VALUE}",
                DeviceMappings.get_mapping(appliance),
                self.device_id,
                f"{appliance.device_nickname} ({appliance.device_type_code}-{appliance.device_feature_code})",
                {self.status: value},
            )


class ConnectLifeStatisticsSensor(CoordinatorEntity[ConnectLifeStatisticsCoordinator], SensorEntity):
    """Sensor derived from a ConnectLife statistics endpoint.

    The endpoint (and the sensor set) is selected per device type via the mapping
    ``statistics_source``; see :mod:`.statistics_sources`. The energy coordinator stores
    the fetched result per device and this sensor extracts its datapoint via ``sensor.value``.
    """

    _attr_has_entity_name = True

    def __init__(
        self,
        appliance_coordinator: ConnectLifeCoordinator,
        statistics_coordinator: ConnectLifeStatisticsCoordinator,
        appliance: ConnectLifeAppliance,
        sensor: StatisticsSensorDef,
    ):
        """Initialize the statistics sensor."""
        super().__init__(statistics_coordinator)
        self._device_id = appliance.device_id
        self._sensor = sensor
        self._attr_translation_key = sensor.key
        self._attr_unique_id = f"{appliance.device_id}-{sensor.key}"
        self._attr_device_class = sensor.device_class
        self._attr_native_unit_of_measurement = sensor.unit
        self._attr_state_class = sensor.state_class
        if sensor.icon:
            self._attr_icon = sensor.icon
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, appliance.device_id)},
        )
        appliance_coordinator.add_entity(self._attr_unique_id, Platform.SENSOR)
        self._update_native_value()

    @property
    def available(self) -> bool:
        # Cloud-side period statistics stay available even when the appliance is offline
        # (unlike status sensors), so this is not gated on offline_state — only on the
        # coordinator having a fetched result for this device.
        return (
            super().available
            and self.coordinator.data is not None
            and self.coordinator.data.get(self._device_id) is not None
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the energy coordinator."""
        self._update_native_value()
        self.async_write_ha_state()

    def _update_native_value(self) -> None:
        """Extract this sensor's datapoint from the fetched statistics result."""
        result = self.coordinator.data.get(self._device_id) if self.coordinator.data else None
        self._attr_native_value = self._sensor.value(result) if result is not None else None
