"""Provides a selector for ConnectLife."""

import logging

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import ConnectLifeCoordinator
from .device_mappings import DeviceMappings, Property
from .entity import ConnectLifeEntity
from connectlife.appliance import ConnectLifeAppliance
from .utils import climate_bound_properties, device_target_overrides, has_platform

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up ConnectLife selectors."""
    coordinator = hass.data[DOMAIN][config_entry.entry_id]
    for appliance in coordinator.data.values():
        mapping = DeviceMappings.get_mapping(appliance)
        overrides = device_target_overrides(config_entry, appliance.device_id)
        climate_bound = climate_bound_properties(appliance, mapping, overrides)
        async_add_entities(
            ConnectLifeSelect(
                coordinator, appliance, s, mapping.properties[s]
            )
            for s in appliance.status_list
            if has_platform(Platform.SELECT, mapping.properties[s])
            and s not in climate_bound
        )


def program_options(
        options: dict,
        from_system_data: tuple[str, str] | None,
        table: list[dict] | None,
) -> dict:
    """The select's options keyed by the value the device reports.

    With ``from_system_data`` (id field, name id field), ``options`` are keyed by name id, and the device's program
    table translates them: each program in the table with a known name id gets that name for its id. Without a
    table, the options are empty, so the device's values show as they are.
    """
    if from_system_data is None:
        return dict(options)
    if table is None:
        return {}
    id_field, name_id_field = from_system_data
    return {
        row[id_field]: options[row[name_id_field]]
        for row in table
        if id_field in row and row.get(name_id_field) in options
    }


class ConnectLifeSelect(ConnectLifeEntity, SelectEntity):
    """Select class for ConnectLife."""

    _attr_current_option = None

    def __init__(
        self,
        coordinator: ConnectLifeCoordinator,
        appliance: ConnectLifeAppliance,
        status: str,
        prop: Property,
    ):
        """Initialize the entity."""
        super().__init__(coordinator, appliance, status, Platform.SELECT)
        self.status = status
        self._unavailable_status = status
        self._unavailable_value = prop.unavailable
        self._available_when = prop.available_when
        # Copy: unmapped values are added per-entity, avoid leaking to other appliances.
        self.options_map = program_options(
            prop.select.options,
            prop.select.options_from_system_data,
            coordinator.system_data.get(appliance.device_id),
        )
        self.reverse_options_map = {v: k for k, v in self.options_map.items()}
        self.unknown_value = prop.select.unknown_value
        self.command_name = (
            prop.select.command_name if prop.select.command_name else status
        )
        self.command_adjust = prop.select.command_adjust
        self._attr_options = list(self.options_map.values())
        self.entity_description = SelectEntityDescription(
            key=self._attr_unique_id,
            entity_registry_visible_default=not prop.hide,
            entity_registry_enabled_default=not prop.optional,
            icon=prop.icon,
            name=status.replace("_", " "),
            translation_key=self.to_translation_key(prop.translation_key or status),
            entity_category=prop.entity_category,
        )
        self._refresh_state()

    @callback
    def update_state(self):
        if self.status in self.coordinator.data[self.device_id].status_list:
            value = self.coordinator.data[self.device_id].status_list[self.status]
            if value == self.unknown_value:
                self._attr_current_option = None
                return
            if value in self.options_map:
                value = self.options_map[value]
            else:
                str_value = str(value)
                if str_value not in self._attr_options:
                    _LOGGER.warning(
                        "Got unexpected value %s for %s (%s)",
                        str_value,
                        self.status,
                        self.nickname,
                    )
                    self.options_map[value] = str_value
                    self.reverse_options_map[str_value] = value
                    self._attr_options = [*self._attr_options, str_value]
                value = str_value
            self._attr_current_option = value

    async def async_select_option(self, option: str) -> None:
        """Change the selected option."""
        await self.async_update_device(
            {self.command_name: self.reverse_options_map[option] - self.command_adjust},
            {self.status: self.reverse_options_map[option]},
        )
