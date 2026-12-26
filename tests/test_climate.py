"""Tests for ConnectLife climate mode mapping."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from homeassistant.components.climate import (
    ClimateEntityFeature,
    HVACMode,
    PRESET_NONE,
)

from homeassistant.const import UnitOfTemperature
from custom_components.connectlife.climate import (
    TARGET_TEMPERATURE_ATTR,
    ConnectLifeClimate,
    _add_hvac_mode_mapping,
    _first_match,
    is_climate,
)
from custom_components.connectlife.const import (
    CONF_DEVICES,
    CONF_TARGET_OVERRIDES,
    HVAC_MODE,
    IS_ON,
    SWING_MODE,
)
from custom_components.connectlife.device_mappings import DeviceMapping, Property
from custom_components.connectlife.utils import (
    climate_bound_properties,
    contested_climate_targets,
    to_temperature_map,
)


def _coordinator(appliance: SimpleNamespace, options: dict | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        data={appliance.device_id: appliance},
        config_entry=SimpleNamespace(options=options or {}, entry_id="e"),
        hass=None,
        last_update_success=True,
        add_entity=lambda *a, **k: None,
    )


def _command_state(climate: ConnectLifeClimate, status_list: dict[str, int]) -> None:
    """Set what sending commands needs on an entity created without __init__."""
    climate.device_id = "dev1"
    climate.coordinator = SimpleNamespace(data={"dev1": SimpleNamespace(status_list=status_list)})
    climate._command_lock = asyncio.Lock()


def _override_options(device_id: str, target: str, property_name: str) -> dict:
    return {CONF_DEVICES: {device_id: {CONF_TARGET_OVERRIDES: {target: property_name}}}}


def _swing_mapping() -> DeviceMapping:
    """t_swing_angle (priority 1) and t_up_down (switch + priority 2) both
    claim swing_mode, mirroring the hoisted 009.yaml mapping."""
    return DeviceMapping(
        climate=None,
        properties={
            "t_power": Property(
                {"property": "t_power", "climate": {"target": "is_on"}}
            ),
            "t_swing_angle": Property(
                {
                    "property": "t_swing_angle",
                    "climate": {
                        "target": "swing_mode",
                        "priority": 1,
                        "options": {0: "swing", 1: "auto"},
                    },
                }
            ),
            "t_up_down": Property(
                {
                    "property": "t_up_down",
                    "switch": {"device_class": "switch"},
                    "climate": {
                        "target": "swing_mode",
                        "priority": 2,
                        "options": {0: "off", 1: "on"},
                    },
                }
            ),
        },
        buttons=[],
    )


def _swing_appliance(status_list: dict[str, int]) -> SimpleNamespace:
    return SimpleNamespace(
        device_id="dev1",
        device_nickname="AC",
        device_feature_name="104",
        device_type_code="009",
        device_feature_code="104",
        room_name="Kitchen",
        status_list=status_list,
    )


def test_swing_mode_prefers_higher_priority_candidate() -> None:
    """When both axes are exposed, the lower-priority number (t_swing_angle)
    wins swing_mode and t_up_down falls back to its switch (issue #590)."""
    mapping = _swing_mapping()
    appliance = _swing_appliance({"t_power": 1, "t_swing_angle": 0, "t_up_down": 0})
    climate = ConnectLifeClimate(_coordinator(appliance), appliance, mapping)

    assert climate.target_map[SWING_MODE] == "t_swing_angle"
    # t_up_down lost swing_mode, so it must remain available to the switch platform.
    assert climate_bound_properties(appliance, mapping) == {"t_swing_angle", "t_power"}


def test_swing_mode_falls_back_to_lower_priority_candidate() -> None:
    """A device exposing only t_up_down promotes it to swing_mode."""
    mapping = _swing_mapping()
    appliance = _swing_appliance({"t_power": 1, "t_up_down": 0})
    climate = ConnectLifeClimate(_coordinator(appliance), appliance, mapping)

    assert climate.target_map[SWING_MODE] == "t_up_down"
    assert "t_up_down" in climate_bound_properties(appliance, mapping)


def test_swing_mode_override_pins_configured_property() -> None:
    """A per-device override pins t_up_down as swing_mode even when the
    higher-priority t_swing_angle is also exposed (issue #607)."""
    mapping = _swing_mapping()
    appliance = _swing_appliance({"t_power": 1, "t_swing_angle": 0, "t_up_down": 0})
    options = _override_options(appliance.device_id, SWING_MODE, "t_up_down")
    climate = ConnectLifeClimate(_coordinator(appliance, options), appliance, mapping)

    assert climate.target_map[SWING_MODE] == "t_up_down"
    # t_up_down now wins swing_mode, so it is no longer offered as a switch.
    overrides = options[CONF_DEVICES][appliance.device_id][CONF_TARGET_OVERRIDES]
    bound = climate_bound_properties(appliance, mapping, overrides)
    assert bound == {"t_up_down", "t_power"}


def test_swing_mode_override_ignored_when_property_absent() -> None:
    """An override naming a property the device doesn't expose is ignored,
    falling back to the automatic priority-based winner."""
    mapping = _swing_mapping()
    appliance = _swing_appliance({"t_power": 1, "t_swing_angle": 0, "t_up_down": 0})
    options = _override_options(appliance.device_id, SWING_MODE, "t_not_present")
    climate = ConnectLifeClimate(_coordinator(appliance, options), appliance, mapping)

    assert climate.target_map[SWING_MODE] == "t_swing_angle"


def test_contested_targets_reports_only_multi_candidate_targets() -> None:
    """contested_climate_targets lists a target only when the device exposes
    more than one candidate for it — that's what the options flow offers."""
    mapping = _swing_mapping()

    both = _swing_appliance({"t_power": 1, "t_swing_angle": 0, "t_up_down": 0})
    assert contested_climate_targets(both, mapping) == {
        SWING_MODE: ["t_swing_angle", "t_up_down"]
    }

    single = _swing_appliance({"t_power": 1, "t_up_down": 0})
    assert contested_climate_targets(single, mapping) == {}


# Presets as parsed by DeviceMappings: keyed by name, name stripped from the value
# (see test_device_mappings for the parsing itself). Mirrors 009-100.yaml.
_PRESETS = {
    "eco": {"t_eco": 1, "t_fan_mute": 0, "t_power": 1, "t_sleep": 0, "t_super": 0},
    "mute": {"t_eco": 0, "t_fan_mute": 1, "t_power": 1},
}


def _preset_mapping() -> DeviceMapping:
    """A climate device exposing `eco` and `mute` presets."""
    return DeviceMapping(
        climate=None,
        properties={
            "t_power": Property(
                {"property": "t_power", "climate": {"target": "is_on"}}
            ),
        },
        buttons=[],
        presets=_PRESETS,
    )


def _preset_appliance(status_list: dict[str, int]) -> SimpleNamespace:
    return SimpleNamespace(
        device_id="dev1",
        device_nickname="AC",
        device_feature_name="100",
        device_type_code="009",
        device_feature_code="100",
        room_name="Bedroom",
        status_list=status_list,
    )


def test_preset_mode_reads_back_active_preset() -> None:
    """When the status list matches a preset's values, `preset_mode` reflects it.

    Regression test for issue #627: `preset_mode` previously always read `none`
    because the preset name key leaked into the value and never matched the
    device status list.
    """
    mapping = _preset_mapping()
    # Status list matching the `eco` preset exactly.
    appliance = _preset_appliance(
        {"t_power": 1, "t_eco": 1, "t_fan_mute": 0, "t_sleep": 0, "t_super": 0}
    )
    climate = ConnectLifeClimate(_coordinator(appliance), appliance, mapping)

    assert climate._attr_preset_mode == "eco"


def test_preset_modes_expose_parsed_names_plus_none() -> None:
    """The entity offers the parsed preset names plus PRESET_NONE, and enables
    the PRESET_MODE feature."""
    mapping = _preset_mapping()
    appliance = _preset_appliance({"t_power": 1, "t_eco": 0, "t_fan_mute": 0})
    climate = ConnectLifeClimate(_coordinator(appliance), appliance, mapping)

    assert climate.preset_map is mapping.presets
    assert set(climate._attr_preset_modes) == {"eco", "mute", PRESET_NONE}
    assert climate._attr_supported_features & ClimateEntityFeature.PRESET_MODE


def test_hvac_mode_alias_does_not_override_canonical_reverse_mapping() -> None:
    hvac_modes: list[HVACMode] = []
    hvac_mode_map: dict[int, HVACMode] = {}
    hvac_mode_reverse_map: dict[HVACMode, int] = {}

    _add_hvac_mode_mapping(5, "eco", hvac_modes, hvac_mode_map, hvac_mode_reverse_map)

    assert hvac_mode_map[5] == HVACMode.COOL
    assert hvac_modes == []
    assert hvac_mode_reverse_map == {}

    _add_hvac_mode_mapping(2, "cool", hvac_modes, hvac_mode_map, hvac_mode_reverse_map)

    assert hvac_mode_map[5] == HVACMode.COOL
    assert hvac_mode_map[2] == HVACMode.COOL
    assert hvac_modes == [HVACMode.COOL]
    assert hvac_mode_reverse_map == {HVACMode.COOL: 2}


async def test_set_hvac_mode_writes_canonical_cool_value() -> None:
    climate = ConnectLifeClimate.__new__(ConnectLifeClimate)
    climate.target_map = {
        HVAC_MODE: "t_work_mode",
        IS_ON: "t_power",
    }
    climate.hvac_mode_reverse_map = {HVACMode.COOL: 2}
    _command_state(climate, {"t_power": 0, "t_work_mode": 5})
    climate._attr_supported_features = ClimateEntityFeature.TURN_ON
    requests: list[dict[str, int]] = []

    async def async_update_device(request: dict[str, int]) -> None:
        requests.append(request)

    climate.async_update_device = async_update_device
    climate.add_target_temperature = lambda request: request

    await climate.async_set_hvac_mode(HVACMode.COOL)

    assert requests == [{"t_power": 1, "t_work_mode": 2}]


def _mode_and_temperature_climate(
    monkeypatch: pytest.MonkeyPatch, status_list: dict[str, int]
) -> tuple[ConnectLifeClimate, list[dict[str, int]]]:
    """A climate entity that records its commands and applies them to the status."""
    monkeypatch.setattr("custom_components.connectlife.climate.MODE_CHANGE_TARGET_DELAYS", (0, 0, 0))
    climate = _target_temperature_climate(status_list["t_temp"])
    climate.target_map = {IS_ON: "t_power", HVAC_MODE: "t_work_mode", "target_temperature": "t_temp"}
    climate.hvac_mode_reverse_map = {HVACMode.HEAT: 1, HVACMode.COOL: 2}
    climate._attr_supported_features = ClimateEntityFeature.TURN_ON
    _command_state(climate, status_list)
    requests: list[dict[str, int]] = []

    async def async_update_device(request: dict[str, int]) -> None:
        requests.append(dict(request))
        await asyncio.sleep(0)
        status_list.update(request)
        setattr(climate, TARGET_TEMPERATURE_ATTR, status_list["t_temp"])

    climate.async_update_device = async_update_device
    return climate, requests


@pytest.mark.parametrize("power", [0, 1])
async def test_set_current_hvac_mode_leaves_out_mode(monkeypatch: pytest.MonkeyPatch, power: int) -> None:
    climate, requests = _mode_and_temperature_climate(monkeypatch, {"t_power": power, "t_work_mode": 1, "t_temp": 24})

    await climate.async_set_hvac_mode(HVACMode.HEAT)

    assert requests == [{"t_power": 1, "t_temp": 24}]


def _keep_target_climate(
    monkeypatch: pytest.MonkeyPatch, reported: list[int]
) -> tuple[ConnectLifeClimate, list[dict[str, int]]]:
    """A climate entity off in cool mode, where each poll reports the next target temperature."""
    status_list = {"t_power": 0, "t_work_mode": 2, "t_temp": 24}
    climate, requests = _mode_and_temperature_climate(monkeypatch, status_list)
    climate.hass = None

    async def async_refresh() -> None:
        status_list["t_temp"] = reported.pop(0)

    climate.coordinator.async_refresh = async_refresh
    climate.coordinator.config_entry = SimpleNamespace(
        async_create_background_task=lambda hass, coro, name: asyncio.create_task(coro)
    )
    return climate, requests


async def test_change_hvac_mode_sends_target_until_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    climate, requests = _keep_target_climate(monkeypatch, [21, 24])

    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate._keep_target_task

    # With the mode, again after the first delay, and once more when the device reports its default.
    assert requests == [{"t_power": 1, "t_work_mode": 1, "t_temp": 24}, {"t_temp": 24}, {"t_temp": 24}]


async def test_new_target_after_mode_change_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    climate, requests = _keep_target_climate(monkeypatch, [21, 26])

    await climate.async_set_hvac_mode(HVACMode.HEAT)
    await climate.async_set_temperature(temperature=26)
    await climate._keep_target_task

    assert requests[0] == {"t_power": 1, "t_work_mode": 1, "t_temp": 24}
    assert requests[1:] == [{"t_temp": 26}] * 3


async def test_turn_off_stops_keeping_target(monkeypatch: pytest.MonkeyPatch) -> None:
    climate, requests = _keep_target_climate(monkeypatch, [])

    await climate.async_set_hvac_mode(HVACMode.HEAT)
    task = climate._keep_target_task
    await climate.async_turn_off()
    await asyncio.gather(task, return_exceptions=True)

    assert task.cancelled()
    assert requests == [{"t_power": 1, "t_work_mode": 1, "t_temp": 24}, {"t_power": 0}]


async def test_overlapping_temperature_and_hvac_mode_keep_new_temperature(monkeypatch: pytest.MonkeyPatch) -> None:
    climate, requests = _mode_and_temperature_climate(monkeypatch, {"t_power": 0, "t_work_mode": 1, "t_temp": 22})

    await asyncio.gather(
        climate.async_set_temperature(temperature=24),
        climate.async_set_hvac_mode(HVACMode.HEAT),
    )

    assert requests == [{"t_temp": 24}, {"t_power": 1, "t_temp": 24}]


def test_disabled_climate_property_is_not_exposed() -> None:
    """A climate-mapped property with `disable: true` must be dropped.

    Regression test: the climate platform previously only checked
    `hasattr(prop, climate)` and ignored `disable`, so a disabled swing axis
    still leaked onto the entity. (A ducted AC variant relies on this to
    suppress the swing controls inherited from its base mapping.)
    """
    mapping = DeviceMapping(
        climate=None,
        properties={
            "t_power": Property(
                {"property": "t_power", "climate": {"target": "is_on"}}
            ),
            "t_swing_angle": Property(
                {
                    "property": "t_swing_angle",
                    "disable": True,
                    "climate": {
                        "target": "swing_mode",
                        "options": {0: "off", 1: "on"},
                    },
                }
            ),
        },
        buttons=[],
    )

    # Still a climate device (t_power is enabled) ...
    assert is_climate(mapping)

    appliance = SimpleNamespace(
        device_id="dev1",
        device_nickname="Duct AC",
        device_feature_name="ducted",
        device_type_code="009",
        device_feature_code="19901",
        room_name="Living Room",
        status_list={"t_power": 0, "t_swing_angle": 0},
    )
    coordinator = SimpleNamespace(
        data={appliance.device_id: appliance},
        config_entry=SimpleNamespace(options={}, entry_id="e"),
        hass=None,
        last_update_success=True,
        add_entity=lambda *a, **k: None,
    )
    climate = ConnectLifeClimate(coordinator, appliance, mapping)

    # ... but the disabled swing axis is not exposed.
    assert "swing_mode" not in climate.target_map
    assert not climate._attr_supported_features & ClimateEntityFeature.SWING_MODE


def test_round_temperature_follows_step() -> None:
    climate = ConnectLifeClimate.__new__(ConnectLifeClimate)
    climate._attr_target_temperature_step = 1
    assert climate.round_temperature(21.4) == 21
    climate._attr_target_temperature_step = 0.5
    assert climate.round_temperature(21.4) == 21.5
    assert climate.round_temperature(21.9) == 22
    assert isinstance(climate.round_temperature(21.9), int)


async def test_mode_value_sets_read_and_write() -> None:
    climate = ConnectLifeClimate.__new__(ConnectLifeClimate)
    climate.target_map = {IS_ON: "power"}
    climate.hvac_mode_values = {
        HVACMode.COOL: {"modeCool": 1, "modeHeat": 0},
        HVACMode.HEAT: {"modeCool": 0, "modeHeat": 1},
    }
    climate.fan_mode_values = {
        "auto": {"autoFan": 1},
        "low": {"autoFan": 0, "lowFan": 1},
    }
    _command_state(climate, {"power": 0, "modeCool": 0, "modeHeat": 1})
    climate._attr_supported_features = ClimateEntityFeature.TURN_ON
    requests: list[dict[str, int]] = []

    async def async_update_device(request: dict[str, int]) -> None:
        requests.append(request)

    climate.async_update_device = async_update_device
    climate.add_target_temperature = lambda request: request

    # Auto is listed first, so it wins even though lowFan is also set.
    status = {"modeCool": 0, "modeHeat": 1, "autoFan": 1, "lowFan": 1}
    assert _first_match(climate.hvac_mode_values, status) == HVACMode.HEAT
    assert _first_match(climate.fan_mode_values, status) == "auto"
    assert _first_match(climate.fan_mode_values, {"autoFan": 0, "lowFan": 0}) is None

    await climate.async_set_hvac_mode(HVACMode.COOL)
    await climate.async_set_fan_mode("low")

    assert requests == [
        {"power": 1, "modeCool": 1, "modeHeat": 0},
        {"autoFan": 0, "lowFan": 1},
    ]
    # Sending a mode must not change the mapping.
    assert climate.fan_mode_values["low"] == {"autoFan": 0, "lowFan": 1}


def _target_temperature_climate(target: float | None) -> ConnectLifeClimate:
    climate = ConnectLifeClimate.__new__(ConnectLifeClimate)
    climate.target_map = {"target_temperature": "t_temp"}
    setattr(climate, TARGET_TEMPERATURE_ATTR, target)
    climate._attr_target_temperature_step = 1
    climate._attr_min_temp = 16
    climate._attr_max_temp = 32
    return climate


def test_add_target_temperature_sends_target_within_limits() -> None:
    assert _target_temperature_climate(23).add_target_temperature({"t_power": 1}) == {"t_power": 1, "t_temp": 23}


def test_add_target_temperature_skips_target_outside_limits() -> None:
    assert _target_temperature_climate(0).add_target_temperature({"t_power": 1}) == {"t_power": 1}
    assert _target_temperature_climate(None).add_target_temperature({"t_power": 1}) == {"t_power": 1}


def test_temperature_map_plain_number_is_celsius() -> None:
    assert to_temperature_map(16) == {UnitOfTemperature.CELSIUS: 16}
    assert to_temperature_map({"celsius": 16, "fahrenheit": 61}) == {
        UnitOfTemperature.CELSIUS: 16,
        UnitOfTemperature.FAHRENHEIT: 61,
    }
    assert to_temperature_map(None) == {}


def _fan_speed_climate(status_list: dict[str, int]) -> ConnectLifeClimate:
    mapping = DeviceMapping(
        climate=None,
        properties={
            "t_power": Property(
                {"property": "t_power", "climate": {"target": "is_on"}}
            ),
            "t_fan_speed": Property(
                {
                    "property": "t_fan_speed",
                    "climate": {
                        "target": "fan_mode",
                        "options": {2: "low", 3: "medium", 4: "high"},
                        "unknown_value": 0,
                    },
                }
            ),
        },
        buttons=[],
    )
    appliance = SimpleNamespace(
        device_id="dev1",
        device_nickname="Window AC",
        device_feature_name="300",
        device_type_code="008",
        device_feature_code="300",
        room_name="Bedroom",
        status_list=status_list,
    )
    return ConnectLifeClimate(_coordinator(appliance), appliance, mapping)


def test_fan_mode_maps_option() -> None:
    assert _fan_speed_climate({"t_power": 1, "t_fan_speed": 3}).fan_mode == "medium"


def test_fan_mode_unknown_value_is_unknown_without_warning(caplog) -> None:
    climate = _fan_speed_climate({"t_power": 0, "t_fan_speed": 0})

    assert climate.fan_mode is None
    assert "unexpected value" not in caplog.text


def test_fan_mode_unexpected_value_logs_warning(caplog) -> None:
    climate = _fan_speed_climate({"t_power": 1, "t_fan_speed": 5})

    assert climate.fan_mode is None
    assert "Got unexpected value 5 for t_fan_speed (Window AC)" in caplog.text
