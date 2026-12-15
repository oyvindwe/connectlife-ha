"""Tests for sensors with ``finish_time``: a remaining time shown as the finish time."""

from __future__ import annotations

import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass

from custom_components.connectlife.device_mappings import Property, Sensor
from custom_components.connectlife.sensor import ConnectLifeStatusSensor

NOW = datetime.datetime(2026, 12, 14, 21, 0, 30, tzinfo=datetime.UTC)


def test_finish_time_is_a_timestamp_without_unit():
    sensor = Sensor("remaining", {"unit": "min", "finish_time": True})
    assert sensor.finish_time_unit == "min"
    assert sensor.device_class == SensorDeviceClass.TIMESTAMP
    assert sensor.unit is None


def test_finish_time_is_read_only():
    assert Sensor("remaining", {"unit": "min", "finish_time": True}).read_only is True
    assert Sensor("remaining", {"unit": "min", "read_only": False, "finish_time": True}).read_only is True


def test_finish_time_drops_device_and_state_class():
    sensor = Sensor(
        "remaining",
        {"unit": "min", "device_class": "duration", "state_class": "measurement", "finish_time": True},
    )
    assert sensor.device_class == SensorDeviceClass.TIMESTAMP
    assert sensor.state_class is None


def test_finish_time_needs_a_time_unit():
    sensor = Sensor("remaining", {"unit": "kWh", "device_class": "energy", "finish_time": True})
    assert sensor.finish_time_unit is None
    assert sensor.device_class == SensorDeviceClass.ENERGY
    assert sensor.unit == "kWh"


def test_without_finish_time():
    sensor = Sensor("remaining", {"unit": "min", "device_class": "duration"})
    assert sensor.finish_time_unit is None
    assert sensor.state_class is None or isinstance(sensor.state_class, SensorStateClass)


def _entity(sensor: dict, value, offline_state: int = 1) -> ConnectLifeStatusSensor:
    appliance = SimpleNamespace(
        device_id="device",
        device_nickname="Dryer",
        device_type_code="999",
        device_feature_code="000",
        device_feature_name="Dryer",
        room_name=None,
        offline_state=offline_state,
        status_list={"remaining": value},
    )
    coordinator = MagicMock()
    coordinator.data = {"device": appliance}
    coordinator.config_entry.options = {}
    prop = Property({"property": "remaining", "sensor": sensor})
    mapping = SimpleNamespace(properties={"remaining": prop})
    with patch("custom_components.connectlife.sensor.dt_util.utcnow", return_value=NOW):
        return ConnectLifeStatusSensor(coordinator, appliance, "remaining", prop, mapping)


def _update(entity: ConnectLifeStatusSensor, value, now: datetime.datetime, offline_state: int = 1):
    appliance = entity.coordinator.data["device"]
    appliance.status_list["remaining"] = value
    appliance.offline_state = offline_state
    with patch("custom_components.connectlife.sensor.dt_util.utcnow", return_value=now):
        entity.update_state()
    return entity.native_value


def _at(hour: int, minute: int, second: int = 0) -> datetime.datetime:
    return datetime.datetime(2026, 12, 14, hour, minute, second, tzinfo=datetime.UTC)


def test_entity_is_timestamp_without_unit():
    entity = _entity({"unit": "min", "finish_time": True}, 87)
    assert entity.device_class == SensorDeviceClass.TIMESTAMP
    assert entity.native_unit_of_measurement is None
    assert entity.state_class is None


def test_finish_time_rounds_to_whole_minutes():
    # 21:00:30 + 87 min = 22:27:30, rounded to 22:28
    entity = _entity({"unit": "min", "finish_time": True}, 87)
    assert entity.native_value == _at(22, 28)


def test_finish_time_rounds_to_whole_seconds():
    entity = _entity({"unit": "s", "finish_time": True}, 90)
    assert entity.native_value == _at(21, 2, 0)


def test_finish_time_in_hours():
    entity = _entity({"unit": "h", "finish_time": True}, 2)
    assert entity.native_value == _at(23, 1)


def test_finish_time_applies_multiplier():
    # Remaining time reported in tenths of a minute.
    entity = _entity({"unit": "min", "multiplier": 0.1, "finish_time": True}, 600)
    assert entity.native_value == _at(22, 1)


def test_finish_time_keeps_value_while_counting_down():
    entity = _entity({"unit": "min", "finish_time": True}, 87)
    assert _update(entity, 86, _at(21, 1, 31)) == _at(22, 28)
    assert _update(entity, 85, _at(21, 2, 10)) == _at(22, 28)


def test_finish_time_follows_when_remaining_time_stands_still():
    # The remaining time stays at 4 minutes while the machine spins.
    entity = _entity({"unit": "min", "finish_time": True}, 4)
    assert entity.native_value == _at(21, 5)
    assert _update(entity, 4, _at(21, 1, 30)) == _at(21, 5)
    assert _update(entity, 4, _at(21, 2, 30)) == _at(21, 7)


def test_finish_time_follows_a_new_estimate():
    entity = _entity({"unit": "min", "finish_time": True}, 143)
    assert entity.native_value == _at(23, 24)
    assert _update(entity, 127, _at(21, 0, 50)) == _at(23, 8)


def test_finish_time_unknown_when_no_time_left():
    entity = _entity({"unit": "min", "finish_time": True}, 1)
    assert entity.native_value == _at(21, 2)
    assert _update(entity, 0, _at(21, 2)) is None
    # A new program starts from a fresh estimate, not the old finish time.
    assert _update(entity, 60, _at(21, 30, 30)) == _at(22, 31)


def test_finish_time_unknown_value():
    entity = _entity({"unit": "min", "unknown_value": 255, "finish_time": True}, 255)
    assert entity.native_value is None


def test_finish_time_unknown_when_offline():
    entity = _entity({"unit": "min", "finish_time": True}, 30)
    assert _update(entity, 30, _at(21, 1), offline_state=0) is None


def test_remaining_time_without_finish_time():
    entity = _entity({"unit": "min", "device_class": "duration"}, 87)
    assert entity.native_value == 87
    assert entity.native_unit_of_measurement == "min"


def test_validate_finish_time():
    from scripts.validate_mappings import _check_finish_time

    def check(sensor):
        return _check_finish_time("999.yaml", {"property": "remaining", "sensor": sensor})

    assert check({"unit": "min", "finish_time": True}) is None
    assert check({"unit": "min"}) is None
    assert "unit 'kWh'" in check({"unit": "kWh", "finish_time": True})
    assert "unit 'None'" in check({"finish_time": True})
    assert "state_class" in check({"unit": "min", "state_class": "measurement", "finish_time": True})
