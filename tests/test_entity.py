"""Tests for the ConnectLife base entity."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from connectlife.api import LifeConnectError
from homeassistant.const import Platform
from homeassistant.core import callback
from homeassistant.exceptions import ServiceValidationError

from custom_components.connectlife.button import ConnectLifeButton
from custom_components.connectlife.climate import ConnectLifeClimate
from custom_components.connectlife.device_mappings import Button, DeviceMapping, DeviceMappings
from custom_components.connectlife.entity import ConnectLifeEntity, _contains_cjk
from custom_components.connectlife.number import ConnectLifeLocalNumberEntity
from custom_components.connectlife.select import ConnectLifeLocalSelect
from custom_components.connectlife.switch import ConnectLifeSwitch


def _coordinator(commands: list[dict], status_list: dict | None = None) -> SimpleNamespace:
    """A coordinator recording the commands sent, for a device using the 999-000 test mapping."""

    async def async_update_device(device_id, command, properties) -> None:
        commands.append({"command": dict(command), "properties": dict(properties)})

    appliance = SimpleNamespace(
        device_type_code="999",
        device_feature_code="000",
        device_nickname="test",
        status_list=status_list or {},
    )
    return SimpleNamespace(
        async_update_device=async_update_device,
        config_entry=SimpleNamespace(entry_id="entry"),
        data={"device": appliance},
        hass=None,
        local_values={},
    )


async def test_disable_beep_does_not_change_preset(build_mapping) -> None:
    build_mapping(base={"properties": []})
    climate = ConnectLifeClimate.__new__(ConnectLifeClimate)
    climate.device_id = "device"
    climate._disable_beep = True
    climate._command_lock = asyncio.Lock()
    climate.preset_map = {"eco": {"t_eco": 1, "t_power": 1}}
    commands: list[dict] = []
    climate.coordinator = _coordinator(commands)

    with patch("custom_components.connectlife.entity.delete_unsupported_beep_issue"):
        await climate.async_set_preset_mode("eco")

    assert [c["command"] for c in commands] == [{"t_eco": 1, "t_power": 1, "t_beep": 0}]
    assert climate.preset_map["eco"] == {"t_eco": 1, "t_power": 1}


async def test_property_include_is_sent_with_command(build_mapping) -> None:
    build_mapping(base={"properties": [
        {"property": "t_power", "include": ["t_fan_mute"], "climate": {"target": "is_on"}},
        {"property": "t_fan_mute", "switch": {}},
    ]})
    climate = ConnectLifeClimate.__new__(ConnectLifeClimate)
    climate.device_id = "device"
    climate._disable_beep = False
    commands: list[dict] = []
    climate.coordinator = _coordinator(commands, {"t_power": 0, "t_fan_mute": 1})
    command = {"t_power": 1}

    await climate.async_update_device(command)

    assert commands == [{"command": {"t_power": 1, "t_fan_mute": 1}, "properties": {"t_power": 1}}]
    assert command == {"t_power": 1}


async def test_button_include_is_sent_with_write(build_mapping) -> None:
    build_mapping(base={"properties": [
        {"property": "Program_status", "select": {
            "options": {0: "eco", 9: "sportswear"},
            "command": {"name": "Program"},
        }},
        {"property": "Temperature_status", "unavailable": 0, "select": {
            "options": {1: "cold", 4: "40_c"},
            "command": {"name": "Temperature", "adjust": 1},
        }},
        {"property": "Spin_status", "unavailable": 0, "select": {
            "options": {1: "0_rpm", 8: "1200_rpm"},
            "command": {"name": "Spin", "adjust": 1},
        }},
    ]})
    button = ConnectLifeButton.__new__(ConnectLifeButton)
    button.device_id = "device"
    button._disable_beep = False
    button.button = Button({
        "key": "start",
        "include": ["Program_status", "Temperature_status", "Spin_status"],
        "write": {"Actions": 1},
    })
    commands: list[dict] = []
    # The program has no temperature option, so its temperature is unavailable.
    button.coordinator = _coordinator(commands, {"Program_status": 9, "Temperature_status": 0, "Spin_status": 8})

    await button.async_press()

    assert commands == [{"command": {"Actions": 1, "Program": 9, "Spin": 7}, "properties": {}}]
    assert button.button.write == {"Actions": 1}


async def test_command_extra_is_sent_with_write_and_include(build_mapping) -> None:
    build_mapping(base={"properties": [
        {"property": "Delay_set", "number": {"command": {"name": "Delay", "extra": {
            0: {"Delay_on": 0}, "default": {"Delay_on": 1},
        }}}},
    ]})
    commands: list[dict] = []
    coordinator = _coordinator(commands, {"Delay_set": 3})
    button = ConnectLifeButton.__new__(ConnectLifeButton)
    button.device_id = "device"
    button._disable_beep = False
    button.coordinator = coordinator

    await button.async_update_device({"Delay": 0})
    button.button = Button({"key": "start", "include": ["Delay_set"], "write": {"Actions": 2}})
    await button.async_press()

    assert [c["command"] for c in commands] == [
        {"Delay": 0, "Delay_on": 0},
        {"Actions": 2, "Delay": 3, "Delay_on": 1},
    ]


async def test_local_value_is_sent_with_button_only(build_mapping) -> None:
    build_mapping(base={"properties": [
        {"property": "Delay_minutes", "local": True, "number": {"min_value": 0, "max_value": 1440}},
    ]})
    commands: list[dict] = []
    coordinator = _coordinator(commands, {"Status": 4})
    number = ConnectLifeLocalNumberEntity.__new__(ConnectLifeLocalNumberEntity)
    number.device_id = "device"
    number.status = "Delay_minutes"
    number.coordinator = coordinator
    number.async_write_ha_state = lambda: None

    await number.async_set_native_value(60)

    assert commands == []
    assert number.native_value == 60
    assert coordinator.local_values == {"device": {"Delay_minutes": 60}}

    button = ConnectLifeButton.__new__(ConnectLifeButton)
    button.device_id = "device"
    button._disable_beep = False
    button.button = Button({"key": "start", "include": ["Delay_minutes"], "write": {"Actions": 1}})
    button.coordinator = coordinator

    await button.async_press()

    assert commands == [{"command": {"Actions": 1, "Delay_minutes": 60}, "properties": {}}]


async def test_local_select_kept_in_ha_and_sent_with_start(build_mapping) -> None:
    build_mapping(base={"properties": [
        {"property": "Program_status", "local": True, "local_when": {"Status": [0, 4]}, "select": {
            "options": {0: "eco", 6: "cotton"},
            "command": {"name": "Program"},
        }},
    ]})
    commands: list[dict] = []
    status_list = {"Status": 4, "Program_status": 0}
    coordinator = _coordinator(commands, status_list)
    select = ConnectLifeLocalSelect.__new__(ConnectLifeLocalSelect)
    select.device_id = "device"
    select.status = "Program_status"
    select.coordinator = coordinator
    select.nickname = "test"
    select.unknown_value = None
    select.options_map = {0: "eco", 6: "cotton"}
    select.reverse_options_map = {"eco": 0, "cotton": 6}
    select._attr_options = ["eco", "cotton"]
    select._attr_current_option = None
    select._local_when = {"Status": [0, 4]}
    select.async_write_ha_state = lambda: None

    # Starts with the device's value.
    select.update_state()
    assert select.current_option == "eco"

    # Selecting writes nothing; the device going back to its default program doesn't change it.
    await select.async_select_option("cotton")
    status_list["Program_status"] = 0
    select.update_state()
    assert commands == []
    assert select.current_option == "cotton"
    assert coordinator.local_values == {"device": {"Program_status": 6}}

    button = ConnectLifeButton.__new__(ConnectLifeButton)
    button.device_id = "device"
    button._disable_beep = False
    button.button = Button({"key": "start", "include": ["Program_status"], "write": {"Actions": 1}})
    button.coordinator = coordinator
    await button.async_press()
    assert commands == [{"command": {"Actions": 1, "Program": 6}, "properties": {}}]

    # Outside local_when, it follows the device.
    status_list.update({"Status": 6, "Program_status": 0})
    select.update_state()
    assert select.current_option == "eco"
    assert coordinator.local_values == {"device": {"Program_status": 0}}


MUTEX_ERROR = "Unexpected response from HijuConn gateway: code=160001 description='Command status mutex'"


async def test_command_rejected_raises_readable_error() -> None:
    climate = ConnectLifeClimate.__new__(ConnectLifeClimate)
    climate.device_id = "device"
    climate._disable_beep = False

    async def async_update_device(device_id, command, properties) -> None:
        raise LifeConnectError(MUTEX_ERROR)

    climate.coordinator = SimpleNamespace(async_update_device=async_update_device, hass=None, data={})

    with pytest.raises(ServiceValidationError) as exc_info:
        await climate.async_update_device({"t_super": 1})

    assert exc_info.value.translation_key == "command_rejected"


def _entity(feature_name: str, type_code: str = "009", feature_code: str = "104") -> ConnectLifeEntity:
    """A minimal concrete ConnectLifeEntity over a stubbed appliance."""
    appliance = SimpleNamespace(
        device_id="device",
        device_type_code=type_code,
        device_feature_code=feature_code,
        device_nickname="test",
        device_feature_name=feature_name,
        room_name="Kitchen",
        status_list={},
    )
    coordinator = SimpleNamespace(
        data={"device": appliance},
        config_entry=SimpleNamespace(options={}, entry_id="entry"),
        hass=None,
        last_update_success=True,
        add_entity=lambda *args, **kwargs: None,
    )

    class _TestEntity(ConnectLifeEntity):
        @callback
        def update_state(self) -> None:
            pass

    return _TestEntity(coordinator, appliance, "model-test", Platform.CLIMATE)


def _seed_mapping(type_code: str, feature_code: str, **fields) -> str:
    """Seed a stub DeviceMapping for the CJK fallback tests; returns the cache key."""
    key = f'{type_code}-{feature_code}'
    DeviceMappings.mappings.pop(key, None)
    DeviceMappings.mappings[key] = DeviceMapping(
        climate=None, properties={}, buttons=[], **fields
    )
    return key


def test_cjk_model_name_falls_back_to_device_type_name() -> None:
    """A Chinese/Japanese market name becomes the device type's generic name."""
    key = _seed_mapping("009", "104", device_type_name="Air conditioner")
    try:
        entity = _entity("104冷暖节能无功率")

        assert entity._attr_device_info["model"] == "Air conditioner"
    finally:
        DeviceMappings.mappings.pop(key, None)


def test_cjk_model_name_with_unknown_type_falls_back_to_connectlife_code() -> None:
    """Types without a mapping keep an identifier, without the raw market name."""
    key = _seed_mapping("099", "123")
    try:
        entity = _entity("冷暖無功率", type_code="099", feature_code="123")

        assert entity._attr_device_info["model"] == "ConnectLife 099"
    finally:
        DeviceMappings.mappings.pop(key, None)


def test_non_cjk_model_name_is_kept() -> None:
    """Only CJK names are rewritten: accented Latin names survive intact."""
    entity = _entity("Çamaşır Makinesi")

    assert entity._attr_device_info["model"] == "Çamaşır Makinesi"


def test_contains_cjk() -> None:
    assert _contains_cjk("エアコン")  # Katakana
    assert _contains_cjk("１０４")  # Fullwidth digits
    assert _contains_cjk("冷暖")  # Unified ideographs
    assert not _contains_cjk("Air conditioner 104")
    assert not _contains_cjk("")


async def test_command_rejected_is_not_a_beep_failure() -> None:
    climate = ConnectLifeClimate.__new__(ConnectLifeClimate)
    climate.device_id = "device"
    climate._disable_beep = True
    climate._disable_beep_failure_count = 0
    commands: list[dict] = []

    async def async_update_device(device_id, command, properties) -> None:
        commands.append(dict(command))
        raise LifeConnectError(MUTEX_ERROR)

    climate.coordinator = SimpleNamespace(async_update_device=async_update_device, hass=None, data={})

    with pytest.raises(ServiceValidationError):
        await climate.async_update_device({"t_super": 1})

    assert commands == [{"t_super": 1, "t_beep": 0}]
    assert climate._disable_beep_failure_count == 0
    assert climate._disable_beep


def test_available_when_gates_entity() -> None:
    switch = ConnectLifeSwitch.__new__(ConnectLifeSwitch)
    switch.device_id = "device"
    switch._expose_offline_state = False
    switch._unavailable_status = "t_super"
    switch._unavailable_value = None
    switch._available_when = {"t_power": [1], "t_work_mode": [1, 2]}
    appliance = SimpleNamespace(offline_state=1, status_list={"t_super": 0, "t_power": 1, "t_work_mode": 2})
    switch.coordinator = SimpleNamespace(last_update_success=True, data={"device": appliance})

    assert switch.available
    appliance.status_list["t_work_mode"] = 4
    assert not switch.available
    appliance.status_list["t_work_mode"] = 1
    appliance.status_list["t_power"] = 0
    assert not switch.available


def test_update_for_device_missing_from_data_writes_unavailable_state() -> None:
    switch = ConnectLifeSwitch.__new__(ConnectLifeSwitch)
    switch.device_id = "gone"
    switch.status = "t_super"
    switch._expose_offline_state = False
    switch._unavailable_status = "t_super"
    switch._unavailable_value = None
    switch._available_when = {}
    switch.coordinator = SimpleNamespace(last_update_success=True, data={"other": None})

    with patch.object(ConnectLifeSwitch, "async_write_ha_state") as write:
        switch._handle_coordinator_update()

    write.assert_called_once()
    assert not switch.available
