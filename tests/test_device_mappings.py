"""Tests for the property inheritance merge in device_mappings.py."""

from __future__ import annotations

import logging

from types import SimpleNamespace

from homeassistant.const import UnitOfTemperature

from custom_components.connectlife.utils import to_unit

from custom_components.connectlife.device_mappings import (
    Button,
    Property,
    Sensor,
    _load_yaml,
    _merge_property,
    available_when_met,
)

# Minimal property list so a parsed mapping is well-formed.
_MINIMAL_PROPS = [{"property": "t_power", "switch": None}]


def test_override_with_no_platform_inherits_everything():
    base = {
        "property": "t_temp",
        "icon": "mdi:thermometer",
        "climate": {
            "target": "target_temperature",
            "min_value": 16,
            "max_value": 32,
        },
    }
    override = {"property": "t_temp"}

    merged = _merge_property(base, override)

    assert merged == base


def test_same_platform_merges_field_by_field():
    base = {
        "property": "t_temp",
        "climate": {
            "target": "target_temperature",
            "min_value": 16,
            "max_value": 32,
        },
    }
    override = {
        "property": "t_temp",
        "climate": {"max_value": 30},
    }

    merged = _merge_property(base, override)

    assert merged == {
        "property": "t_temp",
        "climate": {
            "target": "target_temperature",
            "min_value": 16,
            "max_value": 30,
        },
    }


def test_options_replace_as_whole():
    base = {
        "property": "t_work_mode",
        "climate": {
            "target": "hvac_mode",
            "options": {0: "fan_only", 1: "heat", 2: "cool", 3: "dry", 4: "auto"},
        },
    }
    override = {
        "property": "t_work_mode",
        "climate": {"options": {0: "fan_only", 2: "cool", 3: "dry", 4: "auto"}},
    }

    merged = _merge_property(base, override)

    assert merged["climate"]["target"] == "hvac_mode"
    assert merged["climate"]["options"] == {
        0: "fan_only",
        2: "cool",
        3: "dry",
        4: "auto",
    }


def test_combine_replaces_as_whole():
    base = {
        "property": "total_energy",
        "combine": [{"property": "a"}, {"property": "b"}],
    }
    override = {
        "property": "total_energy",
        "combine": [{"property": "c"}],
    }

    merged = _merge_property(base, override)

    assert merged["combine"] == [{"property": "c"}]


def test_dict_valued_min_max_replace_as_whole():
    base = {
        "property": "t_temp",
        "climate": {
            "target": "target_temperature",
            "min_value": {"celsius": 16, "fahrenheit": 61},
            "max_value": {"celsius": 32, "fahrenheit": 90},
        },
    }
    override = {
        "property": "t_temp",
        "climate": {"min_value": {"celsius": 8, "fahrenheit": 46}},
    }

    merged = _merge_property(base, override)

    assert merged["climate"]["min_value"] == {"celsius": 8, "fahrenheit": 46}
    assert merged["climate"]["max_value"] == {"celsius": 32, "fahrenheit": 90}


def test_different_platform_replaces_block_but_top_level_inherits():
    base = {
        "property": "p",
        "icon": "mdi:eye",
        "hide": True,
        "sensor": {"device_class": "temperature", "unit": "°C"},
    }
    override = {
        "property": "p",
        "select": {"options": {0: "a", 1: "b"}},
    }

    merged = _merge_property(base, override)

    assert merged["icon"] == "mdi:eye"
    assert merged["hide"] is True
    assert "sensor" not in merged
    assert merged["select"] == {"options": {0: "a", 1: "b"}}


def test_climate_candidacy_is_additive_with_per_property_platform():
    """A subtype adding a climate candidacy keeps the inherited per-property
    platform (the device-level and per-property groups merge independently),
    so the property can fall back to its switch when it loses the target."""
    base = {
        "property": "t_up_down",
        "switch": {"device_class": "switch"},
        "icon": "mdi:arrow-oscillating",
    }
    override = {
        "property": "t_up_down",
        "climate": {"target": "swing_mode", "options": {0: "off", 1: "on"}},
    }

    merged = _merge_property(base, override)

    assert merged["switch"] == {"device_class": "switch"}
    assert merged["climate"]["target"] == "swing_mode"
    assert merged["icon"] == "mdi:arrow-oscillating"

    prop = Property(merged)
    assert hasattr(prop, "switch")
    assert hasattr(prop, "climate")


def test_per_property_override_keeps_inherited_climate_candidacy():
    """Tweaking only the per-property block leaves the inherited climate block."""
    base = {
        "property": "t_up_down",
        "switch": {"device_class": "switch"},
        "climate": {"target": "swing_mode", "priority": 2, "options": {0: "off"}},
    }
    override = {
        "property": "t_up_down",
        "switch": {"device_class": "outlet"},
    }

    merged = _merge_property(base, override)

    assert merged["switch"] == {"device_class": "outlet"}
    assert merged["climate"]["target"] == "swing_mode"
    assert merged["climate"]["priority"] == 2


def test_explicit_null_in_platform_unsets_base_field():
    base = {
        "property": "t_setpoint",
        "sensor": {
            "device_class": "temperature",
            "unit": "°C",
            "state_class": "measurement",
        },
    }
    override = {
        "property": "t_setpoint",
        "sensor": {"state_class": None},
    }

    merged = _merge_property(base, override)

    assert merged["sensor"]["device_class"] == "temperature"
    assert merged["sensor"]["unit"] == "°C"
    assert merged["sensor"]["state_class"] is None


def test_explicit_null_at_top_level_unsets_field():
    base = {
        "property": "p",
        "icon": "mdi:eye",
        "sensor": {"device_class": "temperature", "unit": "°C"},
    }
    override = {
        "property": "p",
        "icon": None,
    }

    merged = _merge_property(base, override)

    assert merged["icon"] is None
    assert merged["sensor"] == {"device_class": "temperature", "unit": "°C"}


def test_bare_platform_in_subtype_inherits_base_block():
    """A subtype writing ``switch:`` (parsed as None) is YAML shorthand for
    ``switch: {}`` — "this property is a switch with no overrides" — and
    should inherit the base's switch block, not unset the platform."""
    base = {
        "property": "AntiCrease",
        "icon": "mdi:iron",
        "switch": {"on": 1, "off": 0},
    }
    override = {
        "property": "AntiCrease",
        "icon": "mdi:iron",
        "switch": None,
    }

    merged = _merge_property(base, override)

    assert merged["switch"] == {"on": 1, "off": 0}


def test_bare_platform_in_subtype_with_no_base_platform():
    """When base has no platform key, a subtype's bare ``switch:`` adds the
    platform; the value flows through as None and the parser handles it as
    "switch entity with defaults"."""
    base = {"property": "p"}
    override = {"property": "p", "switch": None}

    merged = _merge_property(base, override)

    assert "switch" in merged
    assert merged["switch"] is None


def test_no_base_returns_override_copy():
    override = {"property": "p", "sensor": {"unit": "kWh"}}

    merged = _merge_property(None, override)

    assert merged == override
    assert merged is not override


def test_property_constructed_from_merged_dict():
    base = {
        "property": "t_temp",
        "climate": {
            "target": "target_temperature",
            "max_value": 32,
            "min_value": 16,
        },
    }
    override = {
        "property": "t_temp",
        "climate": {"max_value": 30},
    }

    merged = _merge_property(base, override)
    prop = Property(merged)

    assert prop.climate.target == "target_temperature"
    assert prop.climate.max_value == 30
    assert prop.climate.min_value == 16


def test_unknown_value_zero_is_honored():
    """`unknown_value: 0` should be preserved as 0, not silently dropped.
    A device reporting 0 (e.g., probe removed, sensor off) means "unknown",
    and the YAML author signals that with the explicit 0 sentinel."""
    sensor = Sensor("oven_temperature", {"unknown_value": 0})
    assert sensor.unknown_value == 0


def test_unknown_value_null_is_none():
    sensor = Sensor("p", {"unknown_value": None})
    assert sensor.unknown_value is None


def test_unknown_value_absent_is_none():
    sensor = Sensor("p", {})
    assert sensor.unknown_value is None


def test_hide_false_actually_disables_hiding():
    """Regression: the parser used `entry[HIDE] == bool(entry[HIDE])`, which
    evaluates True for any boolean — so `hide: false` previously set
    `self.hide = True`. With inheritance, that broke the only way for a
    subtype to clear an inherited `hide: true` from a base placeholder."""
    assert Property({"property": "p", "hide": False}).hide is False
    assert Property({"property": "p", "hide": True}).hide is True
    assert Property({"property": "p"}).hide is False


def test_disable_false_actually_disables_disabling():
    assert Property({"property": "p", "disable": False}).disable is False
    assert Property({"property": "p", "disable": True}).disable is True
    assert Property({"property": "p"}).disable is False


def test_optional_parsing():
    assert Property({"property": "p", "optional": False}).optional is False
    assert Property({"property": "p", "optional": True}).optional is True
    assert Property({"property": "p"}).optional is False


def test_translation_key_parsing():
    assert (
        Property({"property": "p", "translation_key": "custom_key"}).translation_key
        == "custom_key"
    )
    assert Property({"property": "p"}).translation_key is None
    assert Property({"property": "p", "translation_key": None}).translation_key is None


def test_translation_key_inherited_across_platform_change():
    base = {
        "property": "p",
        "translation_key": "wine_zone_upper",
        "sensor": {"device_class": "temperature", "unit": "°C"},
    }
    override = {"property": "p", "number": {"min_value": 5, "max_value": 20}}

    merged = _merge_property(base, override)

    assert merged["translation_key"] == "wine_zone_upper"


def test_translation_key_overridden_by_feature():
    base = {"property": "p", "translation_key": "base_key", "sensor": {}}
    override = {"property": "p", "translation_key": "feature_key"}

    merged = _merge_property(base, override)

    assert merged["translation_key"] == "feature_key"


def test_statistics_block_parsed(build_mapping):
    # A statistics block is parsed into source + per-sensor flags.
    d = build_mapping(
        base={
            "statistics": {"source": "air_duct_energy", "daily_energy_kwh": True},
            "properties": _MINIMAL_PROPS,
        }
    )
    assert d.statistics_source == "air_duct_energy"
    assert d.statistics_sensors == {"daily_energy_kwh": True}


def test_statistics_absent_defaults_to_none(build_mapping):
    # No statistics block -> no endpoint and no sensors.
    d = build_mapping(base={"properties": _MINIMAL_PROPS})
    assert d.statistics_source is None
    assert d.statistics_sensors == {}


def test_statistics_flag_false_is_kept_as_false(build_mapping):
    # An explicit false flag is preserved (not dropped), so the sensor is not created.
    d = build_mapping(
        base={
            "statistics": {"source": "air_duct_energy", "daily_energy_kwh": False},
            "properties": _MINIMAL_PROPS,
        }
    )
    assert d.statistics_sensors == {"daily_energy_kwh": False}


def test_statistics_block_inherited_by_feature_override(build_mapping):
    # A feature override with no statistics block inherits the base's.
    d = build_mapping(
        base={
            "statistics": {
                "source": "energy_consumption_curve",
                "daily_energy_kwh": True,
                "daily_water_consumption": True,
            },
            "properties": _MINIMAL_PROPS,
        },
        sub={"properties": _MINIMAL_PROPS},
    )
    assert d.statistics_source == "energy_consumption_curve"
    assert d.statistics_sensors == {
        "daily_energy_kwh": True,
        "daily_water_consumption": True,
    }


def test_presets_parsed_into_name_keyed_map(build_mapping):
    """A climate `presets` block is parsed into a name -> values map, with the
    `preset` name stripped from the value so it can be matched against a device
    status list (issue #627)."""
    d = build_mapping(
        sub={
            "climate": {
                "presets": [
                    {"t_eco": 1, "t_power": 1, "preset": "eco"},
                    {"t_eco": 0, "t_fan_mute": 1, "t_power": 1, "preset": "mute"},
                ]
            },
            "properties": _MINIMAL_PROPS,
        }
    )
    assert d.presets == {
        "eco": {"t_eco": 1, "t_power": 1},
        "mute": {"t_eco": 0, "t_fan_mute": 1, "t_power": 1},
    }


def test_presets_absent_defaults_to_empty(build_mapping):
    """No climate/presets block -> an empty preset map."""
    d = build_mapping(sub={"properties": _MINIMAL_PROPS})
    assert d.presets == {}


def test_presets_parse_does_not_mutate_source(build_mapping):
    """Parsing must not strip the name from the source presets, so a second
    parse (as on reload) still resolves the names (issue #77 reload)."""
    sub = {
        "climate": {"presets": [{"t_eco": 1, "t_power": 1, "preset": "eco"}]},
        "properties": _MINIMAL_PROPS,
    }
    build_mapping(sub=sub)
    # Source presets still carry the name.
    assert sub["climate"]["presets"][0]["preset"] == "eco"
    # A second parse still resolves it.
    d = build_mapping(sub=sub)
    assert set(d.presets) == {"eco"}


def test_statistics_block_replaced_by_feature_override(build_mapping):
    # A feature override with its own statistics block replaces the base's entirely.
    d = build_mapping(
        base={
            "statistics": {"source": "air_duct_energy", "daily_energy_kwh": True},
            "properties": _MINIMAL_PROPS,
        },
        sub={
            "statistics": {
                "source": "energy_consumption_curve",
                "daily_water_consumption": True,
            },
            "properties": _MINIMAL_PROPS,
        },
    )
    assert d.statistics_source == "energy_consumption_curve"
    assert d.statistics_sensors == {"daily_water_consumption": True}


def test_available_when_normalizes_single_values_to_lists():
    prop = Property(
        {
            "property": "t_super",
            "switch": {},
            "available_when": {"t_power": 1, "t_work_mode": [1, 2]},
        }
    )
    assert prop.available_when == {"t_power": [1], "t_work_mode": [1, 2]}


def test_available_when_absent_or_null_is_empty():
    assert Property({"property": "t_super", "switch": {}}).available_when == {}
    assert Property({"property": "t_super", "switch": {}, "available_when": None}).available_when == {}


def test_available_when_inherited_and_replaced_as_whole():
    base = {
        "property": "t_eco",
        "switch": {},
        "available_when": {"t_power": 1, "t_work_mode": [0, 1, 2, 3]},
    }
    assert Property(_merge_property(base, {"property": "t_eco"})).available_when == {
        "t_power": [1],
        "t_work_mode": [0, 1, 2, 3],
    }
    override = {"property": "t_eco", "available_when": {"t_work_mode": [1, 2, 3]}}
    assert Property(_merge_property(base, override)).available_when == {"t_work_mode": [1, 2, 3]}


def test_button_available_when_accepts_lists():
    button = Button({"key": "start", "write": {"Actions": 1}, "available_when": {"Status": [1, 2]}})
    assert button.available_when == {"Status": [1, 2]}


def test_available_when_met():
    conditions = {"t_power": [1], "t_work_mode": [1, 2]}
    assert available_when_met({"t_power": 1, "t_work_mode": 2}, conditions)
    assert not available_when_met({"t_power": 0, "t_work_mode": 2}, conditions)
    assert not available_when_met({"t_power": 1, "t_work_mode": 4}, conditions)
    # A listed property the device doesn't report is not met.
    assert not available_when_met({"t_power": 1}, conditions)
    assert available_when_met({}, {})


def test_climate_block_in_base_is_inherited_per_key(build_mapping):
    """A base climate block applies to subtypes, and each key a subtype sets
    replaces the base's as a whole."""
    d = build_mapping(
        base={
            "climate": {
                "hvac_modes": [{"hvac_mode": "cool", "modeCool": 1, "modeHeat": 0}],
                "fan_modes": [{"fan_mode": "auto", "autoFan": 1}],
            },
            "properties": _MINIMAL_PROPS,
        },
        sub={"climate": {"fan_modes": [{"fan_mode": "low", "autoFan": 0, "lowFan": 1}]}},
    )
    assert d.hvac_modes == {"cool": {"modeCool": 1, "modeHeat": 0}}
    assert d.fan_modes == {"low": {"autoFan": 0, "lowFan": 1}}


def test_include_parsed_on_property_and_button(build_mapping):
    d = build_mapping(base={
        "properties": [{"property": "t_power", "include": ["t_fan_mute"]}],
        "buttons": [{"key": "start", "include": ["Program"], "write": {"Actions": 1}}],
    })
    assert d.properties["t_power"].include == ["t_fan_mute"]
    assert d.buttons[0].include == ["Program"]


def test_command_extra_by_written_value_or_default():
    prop = Property({"property": "Delay_set", "number": {"command": {"name": "Delay", "extra": {
        0: {"Delay_on": 0},
        "default": {"Delay_on": 1},
    }}}})
    assert prop.command_extra(0) == {"Delay_on": 0}
    assert prop.command_extra(5) == {"Delay_on": 1}


def test_command_extra_without_default():
    prop = Property({"property": "Mode", "select": {"options": {1: "a", 2: "b"}, "command": {
        "adjust": 1, "extra": {1: {"Flag": 1}},
    }}})
    assert prop.command_extra(1) == {"Flag": 1}
    assert prop.command_extra(0) == {}
    assert Property({"property": "p", "switch": {}}).command_extra(1) == {}


def test_invalid_command_extra_is_ignored(caplog):
    prop = Property({"property": "p", "number": {"command": {"extra": {"x": {"Flag": 1}}}}})
    assert prop.command_extra(1) == {}
    assert "Ignoring command.extra" in caplog.text


def test_extra_values(build_mapping):
    d = build_mapping(base={"properties": [
        {"property": "Delay_set", "number": {"command": {"name": "Delay", "extra": {
            0: {"Delay_on": 0}, "default": {"Delay_on": 1},
        }}}},
    ]})
    assert d.extra_values({"Delay": 3}) == {"Delay_on": 1}
    assert d.extra_values({"Delay": 0}) == {"Delay_on": 0}
    # Not overridden when the command writes it.
    assert d.extra_values({"Delay": 3, "Delay_on": 0}) == {}
    assert d.extra_values({"Other": 1}) == {}


def test_local_parsed_on_number():
    assert Property({"property": "p", "local": True, "number": {}}).local is True
    assert Property({"property": "p", "number": {}}).local is False


def test_local_parsed_on_select():
    prop = Property({"property": "p", "local": True, "local_when": {"Status": 4}, "select": {"options": {}}})
    assert prop.local is True
    assert prop.local_when == {"Status": [4]}


def test_local_ignored_on_other_platforms(caplog):
    assert Property({"property": "p", "local": True, "switch": {}}).local is False
    assert "Ignoring local" in caplog.text


def test_conditional_include_parsed(build_mapping):
    d = build_mapping(base={
        "properties": [{"property": "t_power", "include": [
            "t_eco", {"property": "t_fan_mute", "when": {"t_work_mode": [0, 2], "t_sleep": 0}},
        ]}],
        "buttons": [{"key": "start", "include": [{"property": "Program", "when": {"Status": 4}}], "write": {"Actions": 1}}],
    })
    assert d.properties["t_power"].include == ["t_eco", "t_fan_mute"]
    assert d.properties["t_power"].include_when == {"t_fan_mute": {"t_work_mode": [0, 2], "t_sleep": [0]}}
    assert d.buttons[0].include == ["Program"]
    assert d.buttons[0].include_when == {"Program": {"Status": [4]}}


def test_included_values_skip_entries_whose_when_is_not_met(build_mapping):
    d = build_mapping(base={"properties": [
        {"property": "t_power", "include": [
            "t_eco", {"property": "t_fan_mute", "when": {"t_work_mode": [0, 1, 2]}},
        ]},
        {"property": "t_eco", "switch": {}},
        {"property": "t_fan_mute", "switch": {}},
    ]})
    cool = {"t_power": 0, "t_eco": 1, "t_fan_mute": 1, "t_work_mode": 2}
    dry = {**cool, "t_work_mode": 3}
    assert d.included_values({"t_power": 1}, cool) == {"t_eco": 1, "t_fan_mute": 1}
    assert d.included_values({"t_power": 1}, dry) == {"t_eco": 1}


def test_included_values_button_include_when(build_mapping):
    d = build_mapping(base={"properties": [{"property": "Program", "select": {"options": {1: "eco"}}}]})
    when = {"Program": {"Status": [4]}}
    assert d.included_values({"Actions": 1}, {"Program": 1, "Status": 4}, ["Program"], when) == {"Program": 1}
    assert d.included_values({"Actions": 1}, {"Program": 1, "Status": 0}, ["Program"], when) == {}


def test_include_defaults_to_empty():
    assert Property({"property": "p"}).include == []
    assert Button({"key": "start", "write": {"Actions": 1}}).include == []


def test_invalid_include_is_ignored(caplog):
    assert Property({"property": "p", "include": "t_fan_mute"}).include == []
    assert Button({"key": "start", "include": [1], "write": {"Actions": 1}}).include == []
    assert Property({"property": "p", "include": [{"property": "t_fan_mute"}]}).include == []
    assert Property({"property": "p", "include": [{"property": "a", "when": {"m": 1}, "x": 1}]}).include_when == {}
    assert "Ignoring include" in caplog.text


def test_button_include_replaces_as_whole(build_mapping):
    d = build_mapping(
        base={"buttons": [{"key": "start", "include": ["A", "B"], "write": {"Actions": 1}}]},
        sub={"buttons": [{"key": "start", "include": ["C"]}]},
    )
    assert d.buttons[0].include == ["C"]
    assert d.buttons[0].write == {"Actions": 1}


def test_available_when_accepts_value_or_list():
    button = Button({"key": "start", "available_when": {"Status": [0, 4], "Remote": 1}, "write": {"Actions": 1}})
    assert button.available_when == {"Status": [0, 4], "Remote": [1]}
    assert Button({"key": "start", "write": {"Actions": 1}}).available_when == {}


def test_command_value_uses_property_command():
    select = Property({"property": "Temp_status", "unavailable": 0, "select": {
        "options": {1: "cold", 4: "40_c"}, "unknown_value": 15,
        "command": {"name": "Temp", "adjust": 1},
    }})
    assert select.command_value(4) == ("Temp", 3)
    assert select.command_value(0) is None
    assert select.command_value(15) is None
    assert select.command_value(None) is None

    switch = Property({"property": "Prewash_status", "switch": {
        "off": 1, "on": 2, "command": {"name": "Prewash", "adjust": 1},
    }})
    assert switch.command_value(2) == ("Prewash", 1)

    number = Property({"property": "Delay_status", "number": {"command": {"name": "Delay"}}})
    assert number.command_value(4) == ("Delay", 4)

    assert Property({"property": "t_fan_mute", "switch": {}}).command_value(1) == ("t_fan_mute", 1)
    assert Property({"property": "raw"}).command_value(3) == ("raw", 3)


def test_included_values(build_mapping):
    d = build_mapping(base={"properties": [
        {"property": "Mode_status", "include": ["Spin_status", "Missing"],
         "select": {"options": {1: "a"}, "command": {"name": "Mode", "adjust": 1}}},
        {"property": "Spin_status", "select": {"options": {8: "1200_rpm"}, "command": {"name": "Spin", "adjust": 1}}},
        {"property": "t_fan_mute", "switch": {}},
        {"property": "Missing", "switch": {}},
    ]})
    status = {"Mode_status": 1, "Spin_status": 8, "t_fan_mute": 1}

    # Property include fires on a write to the property's command name.
    assert d.included_values({"Mode": 0}, status) == {"Spin": 7}
    # Explicit include (from a button); properties without a status value are skipped.
    assert d.included_values({"Actions": 1}, status, ["t_fan_mute", "Missing"]) == {"t_fan_mute": 1}
    # A write already in the command wins.
    assert d.included_values({"Mode": 0, "Spin": 3}, status) == {}
    # No include, nothing added.
    assert d.included_values({"t_fan_mute": 0}, status) == {}


def test_to_unit_from_unreported_property_is_none(build_mapping) -> None:
    mapping = build_mapping(
        base={
            "properties": [
                {"property": "t_temp", "sensor": {"unit": "property.t_temp_type"}},
                {"property": "t_temp_type", "sensor": {"device_class": "enum", "options": {0: "°C", 1: "°F"}}},
            ]
        }
    )
    appliance = SimpleNamespace(status_list={"t_temp": 22})

    assert to_unit("property.t_temp_type", appliance, mapping) is None  # type: ignore[arg-type]
    appliance.status_list["t_temp_type"] = 1
    assert to_unit("property.t_temp_type", appliance, mapping) == UnitOfTemperature.FAHRENHEIT  # type: ignore[arg-type]


def test_device_type_name_read_from_base(build_mapping):
    mapping = build_mapping(
        base={"device_type_name": "Washing machine", "properties": _MINIMAL_PROPS},
    )

    assert mapping.device_type_name == "Washing machine"


def test_device_type_name_overridden_by_feature_file(build_mapping):
    mapping = build_mapping(
        base={"device_type_name": "Washing machine", "properties": _MINIMAL_PROPS},
        sub={"device_type_name": "Washer dryer", "properties": _MINIMAL_PROPS},
    )

    assert mapping.device_type_name == "Washer dryer"


def test_device_type_name_absent(build_mapping):
    mapping = build_mapping(base={"properties": _MINIMAL_PROPS})

    assert mapping.device_type_name is None


def test_default_mapping_files_carry_device_type_name():
    """Every shipped base mapping file declares a generic device type name."""
    from os import listdir
    from os.path import dirname, join

    import custom_components.connectlife.device_mappings as device_mappings_module

    base_dir = join(dirname(device_mappings_module.__file__), "mappings")
    base_files = sorted(
        name for name in listdir(base_dir)
        if name.endswith(".yaml") and "-" not in name.removesuffix(".yaml")
    )
    assert base_files
    for name in base_files:
        found, data = _load_yaml("mappings/" + name)
        assert found, name
        value = (data or {}).get("device_type_name")
        assert isinstance(value, str) and value.strip(), (
            name + ": missing non-empty top-level device_type_name"
        )


def test_missing_model_mapping_logs_info_with_type_mapping(build_mapping, caplog) -> None:
    caplog.set_level(logging.INFO, logger="custom_components.connectlife.device_mappings")
    build_mapping(base={"properties": []})
    [record] = [r for r in caplog.records if "No mapping" in r.getMessage()]
    assert record.levelno == logging.INFO
    assert record.getMessage() == "No mapping for the model of test (999-000), using the 999 mapping"


def test_missing_type_and_model_mapping_logs_warning(build_mapping, caplog) -> None:
    caplog.set_level(logging.INFO, logger="custom_components.connectlife.device_mappings")
    build_mapping()
    [record] = [r for r in caplog.records if "No mapping" in r.getMessage()]
    assert record.levelno == logging.WARNING
    assert record.getMessage() == "No mapping found for test (999-000)"


def test_model_mapping_logs_nothing(build_mapping, caplog) -> None:
    caplog.set_level(logging.INFO, logger="custom_components.connectlife.device_mappings")
    build_mapping(base={"properties": []}, sub={"properties": []})
    assert not [r for r in caplog.records if "No mapping" in r.getMessage()]
