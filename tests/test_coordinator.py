"""Tests for the ConnectLife coordinator."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import dataclasses
from datetime import timedelta

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.const import Platform
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er, issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.connectlife.const import DOMAIN
from custom_components.connectlife.coordinator import (
    MAX_RETRIES,
    UNAVAILABLE_DEVICE_GRACE_PERIOD,
    ConnectLifeCoordinator,
)


def _coordinator() -> tuple[ConnectLifeCoordinator, MagicMock]:
    coordinator = ConnectLifeCoordinator.__new__(ConnectLifeCoordinator)
    coordinator.data = None  # type: ignore[assignment]
    coordinator._update_unavailable_device_issues = MagicMock()
    # Devices registered in Home Assistant; tests add or remove IDs as needed.
    coordinator._registered_devices = MagicMock(return_value=dict.fromkeys(("a", "b")))
    coordinator.api = SimpleNamespace(get_appliances=AsyncMock(), appliances=[])
    coordinator.error_count = 0
    coordinator._setup_device_ids = None
    coordinator._missing_polls = {}
    coordinator._setup_status_keys = {}
    coordinator._commanded = {}
    coordinator.async_update_listeners = MagicMock()
    schedule_reload = MagicMock()
    coordinator.hass = SimpleNamespace(data={}, config_entries=SimpleNamespace(async_schedule_reload=schedule_reload))
    coordinator.config_entry = SimpleNamespace(entry_id="entry-1")
    return coordinator, schedule_reload


async def _poll(coordinator: ConnectLifeCoordinator, *device_ids: str, status: dict[str, dict[str, int]] | None = None):
    coordinator.api.appliances = [
        SimpleNamespace(device_id=d, status_list=(status or {}).get(d, {})) for d in device_ids
    ]
    with patch("custom_components.connectlife.coordinator.terms_accepted"):
        # DataUpdateCoordinator stores the result as `data` after each refresh.
        coordinator.data = await coordinator._async_update_data()
    return coordinator.data


async def test_new_device_schedules_one_reload() -> None:
    coordinator, schedule_reload = _coordinator()

    await _poll(coordinator, "a")
    await _poll(coordinator, "a")
    schedule_reload.assert_not_called()

    data = await _poll(coordinator, "a", "b")
    assert set(data) == {"a", "b"}
    schedule_reload.assert_called_once_with("entry-1")

    await _poll(coordinator, "a", "b")
    schedule_reload.assert_called_once()


async def test_removed_device_does_not_reload() -> None:
    coordinator, schedule_reload = _coordinator()

    await _poll(coordinator, "a", "b")
    await _poll(coordinator, "a")
    await _poll(coordinator, "a", "b")

    schedule_reload.assert_not_called()


async def test_every_poll_after_setup_updates_unavailable_device_issues() -> None:
    coordinator, _ = _coordinator()
    update_issues = coordinator._update_unavailable_device_issues

    await _poll(coordinator, "a", "b")
    # Setup starts tracking missing devices via cleanup_removed_entities.
    update_issues.assert_not_called()

    await _poll(coordinator, "a", "b")
    assert set(update_issues.call_args.args[0]) == {"a", "b"}

    await _poll(coordinator, "a")
    assert set(update_issues.call_args.args[0]) == {"a"}
    assert update_issues.call_count == 2


async def test_missing_device_keeps_last_known_state_for_max_retries_polls() -> None:
    coordinator, schedule_reload = _coordinator()

    first = await _poll(coordinator, "a", "b")
    for _ in range(MAX_RETRIES - 1):
        data = await _poll(coordinator, "a")
        assert data["b"] is first["b"]

    data = await _poll(coordinator, "a")
    assert set(data) == {"a"}

    # Back, and missing again: keeps the new state, counting from scratch.
    second = await _poll(coordinator, "a", "b")
    for _ in range(MAX_RETRIES - 1):
        data = await _poll(coordinator, "a")
        assert data["b"] is second["b"]
    schedule_reload.assert_not_called()


async def test_returning_device_deleted_in_home_assistant_schedules_reload() -> None:
    coordinator, schedule_reload = _coordinator()

    await _poll(coordinator, "a", "b")
    for _ in range(MAX_RETRIES):
        await _poll(coordinator, "a")
    # The user deleted "b" (e.g. from its repair) while it was missing.
    coordinator._registered_devices.return_value = dict.fromkeys(("a",))
    await _poll(coordinator, "a", "b")

    schedule_reload.assert_called_once_with("entry-1")


async def test_unavailable_device_issue_after_grace_period(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    device_reg = dr.async_get(hass)
    connectlife_ids = {
        device_reg.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={(DOMAIN, device_id)}, name=device_id
        ).id: device_id
        for device_id in ("a", "b")
    }
    coordinator = ConnectLifeCoordinator.__new__(ConnectLifeCoordinator)
    coordinator.hass = hass
    coordinator.config_entry = entry
    coordinator._missing_since = {}
    issue_reg = ir.async_get(hass)
    start = 1000.0

    def update(at: timedelta, *device_ids: str) -> set[str]:
        """Return the devices with an issue."""
        with patch("custom_components.connectlife.coordinator.monotonic", return_value=start + at.total_seconds()):
            coordinator._update_unavailable_device_issues(device_ids)
        # Issue IDs use the HA device ID.
        return {
            connectlife_ids[issue_id.removeprefix("unavailable_device.")]
            for (domain, issue_id) in issue_reg.issues
            if domain == DOMAIN
        }

    # A single short device list does not raise an issue.
    assert update(timedelta(), "a") == set()
    assert update(timedelta(minutes=1), "a", "b") == set()

    # Missing again: the grace period starts over.
    assert update(timedelta(minutes=2), "a") == set()
    assert update(UNAVAILABLE_DEVICE_GRACE_PERIOD + timedelta(minutes=1), "a") == set()
    assert update(UNAVAILABLE_DEVICE_GRACE_PERIOD + timedelta(minutes=2), "a") == {"b"}

    # Back again clears the issue.
    assert update(UNAVAILABLE_DEVICE_GRACE_PERIOD + timedelta(minutes=3), "a", "b") == set()


async def test_inactive_unavailable_device_issue_is_created_again(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "a")}, name="a"
    )
    coordinator = ConnectLifeCoordinator.__new__(ConnectLifeCoordinator)
    coordinator.hass = hass
    coordinator.config_entry = entry
    # Missing since well before the grace period.
    coordinator._missing_since = {"a": -UNAVAILABLE_DEVICE_GRACE_PERIOD.total_seconds()}
    issue_reg = ir.async_get(hass)
    key = (DOMAIN, f"unavailable_device.{device.id}")
    coordinator._update_unavailable_device_issues(())
    # Simulate the issue restored inactive after a restart.
    issue_reg.issues[key] = dataclasses.replace(issue_reg.issues[key], active=False)

    with patch("custom_components.connectlife.coordinator._LOGGER") as logger:
        coordinator._update_unavailable_device_issues(())
        coordinator._update_unavailable_device_issues(())

    assert issue_reg.issues[key].active
    logger.warning.assert_called_once()


async def test_remove_old_issue_ids(hass: HomeAssistant) -> None:
    """Issues with the ConnectLife device ID in their ID are deleted; others are kept."""
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "a")}, name="a"
    )
    coordinator = ConnectLifeCoordinator.__new__(ConnectLifeCoordinator)
    coordinator.hass = hass
    coordinator.config_entry = entry
    issue_ids = ("unavailable_device.a", "unsupported_beep.a", f"unavailable_device.{device.id}")
    for issue_id in issue_ids:
        ir.async_create_issue(
            hass, DOMAIN, issue_id, is_fixable=True, severity=ir.IssueSeverity.WARNING, translation_key="x"
        )

    coordinator.remove_old_issue_ids()

    assert {issue_id for (domain, issue_id) in ir.async_get(hass).issues if domain == DOMAIN} == {
        f"unavailable_device.{device.id}"
    }


async def test_new_status_property_schedules_one_reload() -> None:
    coordinator, schedule_reload = _coordinator()

    await _poll(coordinator, "a", status={"a": {"t_power": 1}})
    await _poll(coordinator, "a", status={"a": {"t_power": 1, "t_work_mode": 2}})
    schedule_reload.assert_called_once_with("entry-1")

    # Partial status again, then the full status: already seen, so no new reload.
    await _poll(coordinator, "a", status={"a": {"t_power": 1}})
    await _poll(coordinator, "a", status={"a": {"t_power": 1, "t_work_mode": 2}})
    schedule_reload.assert_called_once()


async def test_partial_status_at_setup_after_reload_schedules_one_reload() -> None:
    coordinator, schedule_reload = _coordinator()
    await _poll(coordinator, "a", status={"a": {"t_power": 1, "t_work_mode": 2}})

    # Reloaded for another reason, and set up from a partial status.
    reloaded, _ = _coordinator()
    reloaded.hass = coordinator.hass
    await _poll(reloaded, "a", status={"a": {"t_power": 1}})
    await _poll(reloaded, "a", status={"a": {"t_power": 1, "t_work_mode": 2}})
    schedule_reload.assert_called_once_with("entry-1")

    # Set up from a partial status again: the same status doesn't reload again.
    reloaded_again, _ = _coordinator()
    reloaded_again.hass = coordinator.hass
    await _poll(reloaded_again, "a", status={"a": {"t_power": 1}})
    await _poll(reloaded_again, "a", status={"a": {"t_power": 1, "t_work_mode": 2}})
    schedule_reload.assert_called_once()


async def test_varying_partial_status_reloads_once_complete() -> None:
    coordinator, schedule_reload = _coordinator()

    await _poll(coordinator, "a", status={"a": {"x": 1}})
    await _poll(coordinator, "a", status={"a": {"y": 1}})
    await _poll(coordinator, "a", status={"a": {"x": 1, "z": 1}})
    schedule_reload.assert_not_called()

    await _poll(coordinator, "a", status={"a": {"x": 1, "y": 1, "z": 1}})
    schedule_reload.assert_called_once_with("entry-1")


async def test_new_device_with_status_schedules_one_reload() -> None:
    coordinator, schedule_reload = _coordinator()

    await _poll(coordinator, "a", status={"a": {"t_power": 1}})
    await _poll(coordinator, "a", "b", status={"a": {"t_power": 1}, "b": {"t_power": 1}})

    schedule_reload.assert_called_once_with("entry-1")


async def _cleanup(hass: HomeAssistant, build_mapping, status_list: dict[str, int]) -> set[str]:
    """Set up registry entities for device "a", run the cleanup, and return the unique IDs left."""
    build_mapping(
        base={
            "properties": [
                {"property": "t_temp", "sensor": {}},
                {"property": "t_mode", "sensor": {}},
                {"property": "t_gone", "disable": True},
            ]
        }
    )
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "a")}, name="a"
    )
    entity_reg = er.async_get(hass)
    for name in ("t_temp", "t_mode", "t_gone", "t_unknown", "daily_energy_kwh"):
        entity_reg.async_get_or_create(
            "sensor", DOMAIN, f"a-{name}", config_entry=entry, device_id=device.id
        )
    coordinator = ConnectLifeCoordinator.__new__(ConnectLifeCoordinator)
    coordinator.hass = hass
    coordinator.config_entry = entry
    coordinator._missing_since = {}
    # Entities created at setup: the mapped, reported properties.
    coordinator.entities = {
        f"a-{name}": Platform.SENSOR for name in ("t_temp", "t_mode") if name in status_list
    }
    coordinator.data = {
        "a": SimpleNamespace(
            device_type_code="999", device_feature_code="000", device_nickname="a",
            status_list=status_list,
        )
    }

    await coordinator.cleanup_removed_entities()

    return {e.unique_id for e in er.async_entries_for_config_entry(entity_reg, entry.entry_id)}


async def test_cleanup_removes_entities_no_longer_mapped(hass: HomeAssistant, build_mapping) -> None:
    # t_gone is disabled in the mapping, t_unknown is no longer created, and the
    # statistics sensor is not enabled.
    assert await _cleanup(
        hass, build_mapping, {"t_temp": 21, "t_mode": 1, "t_gone": 1, "t_unknown": 0}
    ) == {"a-t_temp", "a-t_mode"}


async def test_cleanup_keeps_entities_of_device_with_partial_status(hass: HomeAssistant, build_mapping) -> None:
    # t_mode is not reported, so the status is partial and nothing is removed.
    assert await _cleanup(hass, build_mapping, {"t_temp": 21, "t_gone": 1, "t_unknown": 0}) == {
        "a-t_temp",
        "a-t_mode",
        "a-t_gone",
        "a-t_unknown",
        "a-daily_energy_kwh",
    }


async def test_cleanup_counts_combined_sensor_as_reported(hass: HomeAssistant, build_mapping) -> None:
    """A combined sensor has no status property of its own; it must not make the status look partial."""
    build_mapping(
        base={
            "properties": [
                {"property": "t_temp", "sensor": {}},
                {
                    "property": "Energy",
                    "sensor": {},
                    "combine": [{"property": "Energy_int"}, {"property": "Energy_decimal", "multiplier": 0.01}],
                },
                {"property": "Actions", "disable": True},
            ]
        }
    )
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "a")}, name="a"
    )
    entity_reg = er.async_get(hass)
    entity_reg.async_get_or_create("sensor", DOMAIN, "a-t_temp", config_entry=entry, device_id=device.id)
    entity_reg.async_get_or_create("sensor", DOMAIN, "a-Energy", config_entry=entry, device_id=device.id)
    entity_reg.async_get_or_create("select", DOMAIN, "a-Actions", config_entry=entry, device_id=device.id)
    coordinator = ConnectLifeCoordinator.__new__(ConnectLifeCoordinator)
    coordinator.hass = hass
    coordinator.config_entry = entry
    coordinator._missing_since = {}
    coordinator.entities = {"a-t_temp": Platform.SENSOR, "a-Energy": Platform.SENSOR}
    coordinator.data = {
        "a": SimpleNamespace(
            device_type_code="999", device_feature_code="000", device_nickname="a",
            status_list={"t_temp": 21, "Energy_int": 1, "Energy_decimal": 50, "Actions": 0},
        )
    }

    await coordinator.cleanup_removed_entities()

    # The disabled Actions select is removed; the combined sensor is kept.
    assert {e.unique_id for e in er.async_entries_for_config_entry(entity_reg, entry.entry_id)} == {
        "a-t_temp",
        "a-Energy",
    }


async def test_update_device_missing_from_poll_raises_not_available() -> None:
    coordinator, _ = _coordinator()
    coordinator.api.update_appliance = AsyncMock()
    coordinator._registered_devices = MagicMock(
        return_value={"a": SimpleNamespace(name="AC", name_by_user="Bedroom AC")}
    )
    await _poll(coordinator, "b")

    with pytest.raises(HomeAssistantError) as exc:
        await coordinator.async_update_device("a", {"t_power": 1}, {"t_power": 1})

    assert exc.value.translation_key == "device_not_available"
    assert exc.value.translation_placeholders == {"device": "Bedroom AC"}
    coordinator.api.update_appliance.assert_not_awaited()


async def test_cleanup_counts_local_property_as_reported(hass: HomeAssistant, build_mapping) -> None:
    """A local property is never reported by the device; it must not make the status look partial."""
    build_mapping(
        base={
            "properties": [
                {"property": "t_temp", "sensor": {}},
                {"property": "Delay", "local": True, "number": {}},
                {"property": "Actions", "disable": True},
            ]
        }
    )
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "a")}, name="a"
    )
    entity_reg = er.async_get(hass)
    entity_reg.async_get_or_create("sensor", DOMAIN, "a-t_temp", config_entry=entry, device_id=device.id)
    entity_reg.async_get_or_create("number", DOMAIN, "a-Delay", config_entry=entry, device_id=device.id)
    entity_reg.async_get_or_create("select", DOMAIN, "a-Actions", config_entry=entry, device_id=device.id)
    coordinator = ConnectLifeCoordinator.__new__(ConnectLifeCoordinator)
    coordinator.hass = hass
    coordinator.config_entry = entry
    coordinator._missing_since = {}
    coordinator.entities = {"a-t_temp": Platform.SENSOR, "a-Delay": Platform.NUMBER}
    coordinator.data = {
        "a": SimpleNamespace(
            device_type_code="999", device_feature_code="000", device_nickname="a",
            status_list={"t_temp": 21, "Actions": 0},
        )
    }

    await coordinator.cleanup_removed_entities()

    # The disabled Actions select is removed; the local number is kept.
    assert {e.unique_id for e in er.async_entries_for_config_entry(entity_reg, entry.entry_id)} == {
        "a-t_temp",
        "a-Delay",
    }


def _appliance(**status_list: int) -> SimpleNamespace:
    return SimpleNamespace(device_id="a", puid="pu-a", status_list=status_list)


async def _poll_at(
    coordinator: ConnectLifeCoordinator, clock: MagicMock, now: float, during=None, **status_list: int
) -> dict[str, int]:
    """Poll the given status at the given time, running `during` before the response; return the new status."""

    async def get_appliances() -> None:
        if during:
            await during()
        coordinator.api.appliances = [_appliance(**status_list)]

    clock.return_value = now
    coordinator.api.get_appliances = get_appliances
    with patch("custom_components.connectlife.coordinator.terms_accepted"):
        coordinator.data = await coordinator._async_update_data()
    return coordinator.data["a"].status_list


async def test_poll_from_before_a_command_keeps_the_commanded_value() -> None:
    coordinator, _ = _coordinator()
    coordinator.api.update_appliance = AsyncMock()

    async def command() -> None:
        await coordinator.async_update_device("a", {"t_temp": 24}, {"t_temp": 24})

    with patch("custom_components.connectlife.coordinator.monotonic") as clock:
        await _poll_at(coordinator, clock, 90, t_temp=20, t_humidity=40)

        # Commanded while the poll is running: only the commanded property is kept.
        status = await _poll_at(coordinator, clock, 100, command, t_temp=20, t_humidity=45)
        assert status == {"t_temp": 24, "t_humidity": 45}

        # The cloud can still return the old value shortly after the command.
        assert (await _poll_at(coordinator, clock, 109, t_temp=20))["t_temp"] == 24
        assert (await _poll_at(coordinator, clock, 110, t_temp=20))["t_temp"] == 20


async def test_poll_with_another_value_than_commanded_applies() -> None:
    coordinator, _ = _coordinator()
    coordinator.api.update_appliance = AsyncMock()

    with patch("custom_components.connectlife.coordinator.monotonic") as clock:
        await _poll_at(coordinator, clock, 90, t_temp=20)
        await coordinator.async_update_device("a", {"t_temp": 24}, {"t_temp": 24})
        assert (await _poll_at(coordinator, clock, 91, t_temp=21))["t_temp"] == 21


async def test_poll_that_finishes_while_a_command_is_sent_keeps_the_command() -> None:
    coordinator, _ = _coordinator()
    await _poll(coordinator, "a", status={"a": {"t_temp": 20}})
    coordinator.data["a"].puid = "pu-a"

    async def update_appliance(puid: str, properties: dict[str, str]) -> None:
        await _poll(coordinator, "a", status={"a": {"t_temp": 20}})

    coordinator.api.update_appliance = update_appliance
    await coordinator.async_update_device("a", {"t_temp": 24}, {"t_temp": 24})

    assert coordinator.data["a"].status_list == {"t_temp": 24}
