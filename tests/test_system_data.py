"""Tests for program names from the device's program table (system data)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from connectlife.api import LifeConnectError
from homeassistant.core import HomeAssistant

from custom_components.connectlife.coordinator import ConnectLifeCoordinator
from custom_components.connectlife.select import program_options

FROM_SYSTEM_DATA = ("Program_id_status", "Program_name_id_staus")
# Keyed by name id.
OPTIONS = {0: "eco", 16: "down", 18: "quick", 20: "impregnation"}


def test_program_options_without_system_data_are_unchanged() -> None:
    assert program_options({1: "a"}, None, None) == {1: "a"}


def test_program_options_keyed_by_program_id_from_table() -> None:
    table = [
        {"Program_id_status": 0, "Program_name_id_staus": 0},
        {"Program_id_status": 13, "Program_name_id_staus": 16},
        {"Program_id_status": 15, "Program_name_id_staus": 20},
        # Hidden entry, and a name id the mapping doesn't know.
        {"Program_id_status": 20, "Program_name_id_staus": 255},
        {"Program_id_status": 21, "Program_name_id_staus": 99},
        # No program id.
        {"Program_name_id_staus": 18},
    ]
    assert program_options(OPTIONS, FROM_SYSTEM_DATA, table) == {0: "eco", 13: "down", 15: "impregnation"}


def test_program_options_without_table_are_empty() -> None:
    assert program_options(OPTIONS, FROM_SYSTEM_DATA, None) == {}


def test_uses_system_data(build_mapping) -> None:
    select = {
        "options_from_system_data": {"id": "Program_id_status", "name_id": "Program_name_id_staus"},
        "options": OPTIONS,
    }
    mapping = build_mapping(base={"properties": [{"property": "Selected_program_id_status", "select": select}]})
    prop = mapping.properties["Selected_program_id_status"]
    assert prop.select.options_from_system_data == FROM_SYSTEM_DATA
    assert mapping.uses_system_data

    plain = build_mapping(
        base={"properties": [{"property": "p", "select": {"options": {1: "a"}}}]}, type_code="998"
    )
    assert plain.properties["p"].select.options_from_system_data is None
    assert not plain.uses_system_data


def _coordinator(hass: HomeAssistant, query: AsyncMock) -> ConnectLifeCoordinator:
    coordinator = ConnectLifeCoordinator.__new__(ConnectLifeCoordinator)
    coordinator.hass = hass
    coordinator.api = SimpleNamespace(query_system_data=query)  # type: ignore[assignment]
    coordinator.system_data = {}
    coordinator.data = {  # type: ignore[assignment]
        "with": SimpleNamespace(device_id="with", puid="p1", device_nickname="Washer"),
        "without": SimpleNamespace(device_id="without", puid="p2", device_nickname="Fridge"),
    }
    return coordinator


def _mapping(appliance):
    return SimpleNamespace(uses_system_data=appliance.device_id == "with")


TABLE = [{"Program_id_status": 0, "Program_name_id_staus": 0}]


async def test_load_system_data_fetches_only_for_mappings_that_use_it(hass: HomeAssistant) -> None:
    query = AsyncMock(return_value={"data": TABLE})
    coordinator = _coordinator(hass, query)
    with patch("custom_components.connectlife.coordinator.DeviceMappings.get_mapping", side_effect=_mapping):
        await coordinator.async_load_system_data()
    query.assert_awaited_once_with("p1")
    assert coordinator.system_data == {"with": TABLE}


async def test_load_system_data_uses_stored_table_when_the_cloud_fails(hass: HomeAssistant) -> None:
    with patch("custom_components.connectlife.coordinator.DeviceMappings.get_mapping", side_effect=_mapping):
        await _coordinator(hass, AsyncMock(return_value={"data": TABLE})).async_load_system_data()

        coordinator = _coordinator(hass, AsyncMock(side_effect=LifeConnectError("down")))
        await coordinator.async_load_system_data()
    assert coordinator.system_data == {"with": TABLE}


async def test_load_system_data_connection_error_does_not_fail_setup(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass, AsyncMock(side_effect=TimeoutError()))
    with patch("custom_components.connectlife.coordinator.DeviceMappings.get_mapping", side_effect=_mapping):
        await coordinator.async_load_system_data()
    assert coordinator.system_data == {}


async def test_load_system_data_without_table(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass, AsyncMock(return_value={"data": {"not": "a list"}}))
    with patch("custom_components.connectlife.coordinator.DeviceMappings.get_mapping", side_effect=_mapping):
        await coordinator.async_load_system_data()
    assert coordinator.system_data == {}


def test_program_options_in_program_id_order() -> None:
    table = [
        {"Program_id_status": 15, "Program_name_id_staus": 18},
        {"Program_id_status": 0, "Program_name_id_staus": 0},
        {"Program_id_status": 13, "Program_name_id_staus": 16},
    ]
    assert list(program_options(OPTIONS, FROM_SYSTEM_DATA, table)) == [0, 13, 15]
