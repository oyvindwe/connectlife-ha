"""Tests for the repair flows."""

from __future__ import annotations

from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.connectlife.const import CONF_DEVICES, CONF_DISABLE_BEEP, DOMAIN
from custom_components.connectlife.repairs import UnsupportedBeepRepairFlow
from custom_components.connectlife.utils import delete_unsupported_beep_issue, unsupported_beep_issue_id


async def test_unsupported_beep_repair_reloads_entry(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, options={CONF_DEVICES: {"device-1": {CONF_DISABLE_BEEP: True}}}
    )
    entry.add_to_hass(hass)
    flow = UnsupportedBeepRepairFlow(
        "unsupported_beep.device-1", {"entry_id": entry.entry_id, "device_id": "device-1"}
    )
    flow.hass = hass

    with patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload:
        await flow.async_step_confirm()

    assert entry.options[CONF_DEVICES]["device-1"][CONF_DISABLE_BEEP] is False
    schedule_reload.assert_called_once_with(entry.entry_id)


async def test_delete_unsupported_beep_issue_uses_ha_device_id(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "device-1")}
    )
    issue_id = unsupported_beep_issue_id(device.id)
    ir.async_create_issue(
        hass, DOMAIN, issue_id, is_fixable=True, severity=ir.IssueSeverity.WARNING,
        translation_key="unsupported_beep",
    )

    delete_unsupported_beep_issue(hass, entry.entry_id, "device-1")

    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_delete_unsupported_beep_issue_without_device(hass: HomeAssistant) -> None:
    delete_unsupported_beep_issue(hass, "unknown-entry", "unknown-device")
