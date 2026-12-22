"""Provides a selector for ConnectLife."""

import logging

from homeassistant.components.select import SelectEntity, SelectEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DOMAIN
from .coordinator import ConnectLifeCoordinator
from .device_mappings import DeviceMappings, Property, available_when_met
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
            and not mapping.properties[s].local
            and s not in climate_bound
        )
        # Local properties: created from the mapping, the value kept in HA.
        async_add_entities(
            ConnectLifeLocalSelect(coordinator, appliance, prop.name, prop)
            for prop in mapping.properties.values()
            if prop.local and has_platform(Platform.SELECT, prop)
        )


def program_options(
        options: dict,
        from_system_data: tuple[str, str] | None,
        table: list[dict] | None,
) -> dict:
    """The select's options keyed by the value the device reports.

    With ``from_system_data`` (id field, name id field), ``options`` are keyed by name id, and the device's program
    table translates them: each program in the table with a known name id gets that name for its id, in program id
    order. Without a table, the options are empty, so the device's values show as they are.
    """
    if from_system_data is None:
        return dict(options)
    if table is None:
        return {}
    id_field, name_id_field = from_system_data
    # The table isn't in program order, so sort by program id, the order the machine and the app list them in.
    return dict(sorted(
        (row[id_field], options[row[name_id_field]])
        for row in table
        if id_field in row and row.get(name_id_field) in options
    ))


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


class ConnectLifeLocalSelect(ConnectLifeSelect, RestoreEntity):
    """Select kept in HA for a local property.

    Selecting an option writes nothing to the device: the value is only sent along with commands that include it,
    e.g. the program sent with the start command. With ``local_when``, the value follows the device outside those
    device states, e.g. the program that is running.
    """

    def __init__(
        self,
        coordinator: ConnectLifeCoordinator,
        appliance: ConnectLifeAppliance,
        status: str,
        prop: Property,
    ):
        """Initialize the entity."""
        self._local_when = prop.local_when
        super().__init__(coordinator, appliance, status, prop)

    async def async_added_to_hass(self) -> None:
        """Restore the last option, and make it available to commands."""
        await super().async_added_to_hass()
        if (
            self._kept_local()
            and (last := await self.async_get_last_state()) is not None
            and last.state in self.reverse_options_map
        ):
            self._attr_current_option = last.state
        self._store()

    def _kept_local(self) -> bool:
        status_list = self.coordinator.data[self.device_id].status_list
        return not self._local_when or available_when_met(status_list, self._local_when)

    @callback
    def update_state(self):
        """Follow the device, unless the value is kept in HA in the device's current state."""
        if self._attr_current_option is None or not self._kept_local():
            super().update_state()
            self._store()

    async def async_select_option(self, option: str) -> None:
        """Keep the option, without writing it to the device."""
        self._attr_current_option = option
        self._store()
        self.async_write_ha_state()

    def _store(self) -> None:
        if self._attr_current_option is not None and self._attr_current_option in self.reverse_options_map:
            self.coordinator.local_values.setdefault(self.device_id, {})[self.status] = self.reverse_options_map[
                self._attr_current_option
            ]
