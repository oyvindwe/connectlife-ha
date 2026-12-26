import aiohttp
import async_timeout
import logging
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from time import monotonic

from connectlife.api import (
    ConnectLifeApi,
    EnergyResult,
    LifeConnectAuthError,
    LifeConnectError,
    LifeConnectTermsNotAcceptedError,
)
from connectlife.appliance import ConnectLifeAppliance, convert
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import list_statistic_ids
from homeassistant.const import Platform
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er, issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DATA_STATE_CLASS_MIGRATION_DONE, DOMAIN, OFFLINE_STATE
from .device_mappings import DeviceMappings
from .messages import format_retry_message
from .statistics_sources import STATISTICS_SOURCES, enabled_sensors
from .terms import terms_accepted, terms_not_accepted, terms_retry_throttled

MAX_RETRIES = 3
UPDATE_INTERVAL = timedelta(seconds=60)
# While push updates are connected, poll only as a safety net.
PUSH_UPDATE_INTERVAL = timedelta(minutes=15)
# How long after a command to ignore values for its properties from before the command. A poll can return them until the
# cloud has the new status (seen: usually just over a second, sometimes up to 9), and so can a push for another command
# sent just before.
COMMAND_SETTLE_TIME = timedelta(seconds=10)
STATISTICS_UPDATE_INTERVAL = timedelta(minutes=10)
# How long a device must be missing from the device list before raising a repair
# issue. The cloud occasionally returns an incomplete list for a single poll.
UNAVAILABLE_DEVICE_GRACE_PERIOD = timedelta(minutes=10)
# Platforms with one entity per status property, named after the property.
STATUS_PLATFORMS = {Platform.BINARY_SENSOR, Platform.NUMBER, Platform.SELECT, Platform.SENSOR, Platform.SWITCH}
# Entities on those platforms that are not created from a status property.
NON_STATUS_ENTITY_NAMES = {OFFLINE_STATE} | {
    sensor.key for source in STATISTICS_SOURCES.values() for sensor in source.sensors
}

SYSTEM_DATA_STORAGE_KEY = f"{DOMAIN}.system_data"
SYSTEM_DATA_STORAGE_VERSION = 1

_LOGGER = logging.getLogger(__name__)


class ConnectLifeCoordinator(DataUpdateCoordinator[dict[str, ConnectLifeAppliance]]):
    """ConnectLife coordinator."""

    # We need initial data, so no retries for first request.
    error_count = MAX_RETRIES
    # Whether push updates are connected (see push.py).
    push_connected = False

    def __init__(self, hass, api: ConnectLifeApi):
        """Initialize coordinator."""
        self.api = api
        # Register of entities created this setup, keyed by unique ID (used by
        # cleanup_removed_entities). Instance-scoped so a reload — e.g. after
        # toggling a per-device option — starts fresh and prunes entities that
        # are no longer created, such as the offline-state binary sensor.
        self.entities: dict[str, Platform] = {}
        # Device IDs from the first poll. Entities are only created at setup, so a
        # device that shows up later needs a reload of the config entry.
        self._setup_device_ids: set[str] | None = None
        # Status properties each device reported at setup (or when it first showed up).
        self._setup_status_keys: dict[str, set[str]] = {}
        # When (monotonic time) each registered device was first seen missing from the
        # device list.
        self._missing_since: dict[str, float] = {}
        # Consecutive polls each device has been missing from the device list.
        self._missing_polls: dict[str, int] = {}
        # Properties changed by commands, per device: value from before the command and when (monotonic time) it was sent.
        self._commanded: dict[str, dict[str, tuple[object, float]]] = {}
        # Values of local properties (`local: true` in the mapping), per device. They are kept in HA, not read
        # from or written to the device on their own, and are sent along with commands that include them.
        self.local_values: dict[str, dict[str, int | float]] = {}
        # Each device's program table (`data` of the system data response), for devices whose mapping names
        # programs from it (`options_from_system_data`). Loaded at setup, see async_load_system_data.
        self.system_data: dict[str, list[dict]] = {}
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )

    async def async_set_push_connected(self, connected: bool) -> None:
        """Poll slowly while push updates are connected, and every minute otherwise.

        Polls once right away: when connecting, pushes from now on are newer than that poll; when disconnecting, it
        catches up on what was missed.
        """
        self.push_connected = connected
        self.update_interval = PUSH_UPDATE_INTERVAL if connected else UPDATE_INTERVAL
        await self.async_request_refresh()

    async def async_load_system_data(self) -> None:
        """Load the program table of each device whose mapping names programs from it.

        Fetched from the cloud at setup, and stored, so that the programs keep their names when the cloud is
        unreachable at a later setup. Without a table, the program select shows raw values.
        """
        store: Store[dict[str, list[dict]]] = Store(self.hass, SYSTEM_DATA_STORAGE_VERSION, SYSTEM_DATA_STORAGE_KEY)
        stored: dict[str, list[dict]] | None = None
        changed = False
        for appliance in (self.data or {}).values():
            if not DeviceMappings.get_mapping(appliance).uses_system_data:
                continue
            try:
                response = await self.api.query_system_data(appliance.puid)
                table = response.get("data")
                if not isinstance(table, list):
                    raise LifeConnectError("No program table in the system data")
                self.system_data[appliance.device_id] = table
                changed = True
                continue
            except (LifeConnectError, aiohttp.ClientError, TimeoutError) as ex:
                _LOGGER.warning("Could not get the program table of %s: %s", appliance.device_nickname, ex)
            if stored is None:
                stored = await store.async_load() or {}
            if (table := stored.get(appliance.device_id)) is not None:
                _LOGGER.info("Using the stored program table of %s", appliance.device_nickname)
                self.system_data[appliance.device_id] = table
        if changed:
            if stored is None:
                stored = await store.async_load() or {}
            await store.async_save({**stored, **self.system_data})

    def _appliance_by_puid(self, puid: str) -> ConnectLifeAppliance | None:
        return next((a for a in (self.data or {}).values() if a.puid == puid), None)

    def apply_push_status(self, puid: str, properties: Mapping[str, str]) -> None:
        """Apply a device status pushed by the cloud."""
        appliance = self._appliance_by_puid(puid)
        if appliance is None:
            _LOGGER.debug("Push status for unknown device %s", puid)
            return
        old = self._values_from_before_command(appliance.device_id, properties, monotonic())
        if changed := appliance.update_status({k: v for k, v in properties.items() if k not in old}):
            _LOGGER.debug(
                "Push status for %s changed %s",
                appliance.device_nickname,
                {key: appliance.status_list[key] for key in sorted(changed)},
            )
            self.async_update_listeners()

    def _values_from_before_command(
            self, device_id: str, properties: Mapping[str, str | int | float | datetime], now: float
    ) -> set[str]:
        """Return the properties whose value is still the one from before a recent command.

        Any other value, or one after COMMAND_SETTLE_TIME, ends this for the property: a value that is neither the old
        nor the commanded one is what the device made of the command, e.g. a new mode's default temperature.
        """
        commanded = self._commanded.get(device_id, {})
        result: set[str] = set()
        for key in commanded.keys() & properties.keys():
            old, sent = commanded[key]
            if now < sent + COMMAND_SETTLE_TIME.total_seconds() and convert(properties[key]) == old:
                _LOGGER.debug("Ignoring %s=%s from before the command", key, old)
                result.add(key)
            else:
                del commanded[key]
        return result

    def apply_push_online(self, puid: str, online: bool) -> None:
        """Apply a device going online or offline, pushed by the cloud."""
        appliance = self._appliance_by_puid(puid)
        if appliance is not None and appliance.update_online(online):
            _LOGGER.debug("Push: %s is %s", appliance.device_nickname, "online" if online else "offline")
            self.async_update_listeners()

    async def _async_update_data(self):
        """Fetch data from API endpoint."""
        if terms_retry_throttled(self.hass, self.config_entry):
            _LOGGER.debug("Terms & Conditions not accepted recently, skipping update")
            raise UpdateFailed(translation_domain=DOMAIN, translation_key="terms_not_accepted")
        started = monotonic()
        try:
            # Note: aiohttp.ClientError is already handled by the data update
            # coordinator. TimeoutError is retried here so the UI gets the
            # same user-facing retry message as other ConnectLife API errors.
            async with async_timeout.timeout(30):
                await self.api.get_appliances()
                self.error_count = 0
            terms_accepted(self.hass, self.config_entry)
        except LifeConnectTermsNotAcceptedError as err:
            # Not fixable by re-entering credentials, so don't start reauth. Keep
            # polling (throttled) so the entry recovers once the terms are accepted.
            terms_not_accepted(self.hass, self.config_entry)
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="terms_not_accepted"
            ) from err
        except LifeConnectAuthError as err:
            # Raising ConfigEntryAuthFailed will cancel future updates
            # and start a config flow with SOURCE_REAUTH (async_step_reauth)
            raise ConfigEntryAuthFailed(str(err)) from err
        except TimeoutError as err:
            self.error_count += 1
            i = MAX_RETRIES - self.error_count
            if i > 0:
                _LOGGER.debug(
                    "ConnectLife API request timed out, will try %d more %s",
                    i,
                    "time" if i == 1 else "times",
                )
            else:
                raise UpdateFailed(format_retry_message(err)) from err
        except LifeConnectError as err:
            self.error_count += 1
            i = MAX_RETRIES - self.error_count
            if i > 0:
                _LOGGER.debug(
                    "ConnectLife API failed with '%s', will try %d more %s",
                    err,
                    i,
                    "time" if i == 1 else "times",
                )
            else:
                raise UpdateFailed(format_retry_message(err)) from err
        data = {a.device_id: a for a in self.api.appliances}
        for device_id in self._commanded.keys() & data.keys() & (self.data or {}).keys():
            polled, current = data[device_id].status_list, self.data[device_id].status_list
            for key in self._values_from_before_command(device_id, polled, started):
                polled[key] = current[key]
        if self.push_connected and self.data:
            self._log_missed_pushes(data)
        more_status_device_ids = self._devices_with_more_status(data)
        if self._setup_device_ids is None:
            self._setup_device_ids = set(data)
            return data
        # Setup starts tracking missing devices; after that, update every poll so the
        # grace period can expire.
        self._update_unavailable_device_issues(set(data))
        # Keep the last known state through a short outage of the device list, the same
        # number of polls as failed requests.
        self._missing_polls = {
            device_id: self._missing_polls.get(device_id, 0) + 1
            for device_id in self.data.keys() - data.keys()
        }
        for device_id, missing_polls in self._missing_polls.items():
            if missing_polls < MAX_RETRIES:
                _LOGGER.debug("Device %s missing from device list, keeping last known state", device_id)
                data[device_id] = self.data[device_id]
        reload = False
        if data.keys() != self.data.keys():
            new_device_ids = data.keys() - self._setup_device_ids
            # A device that is back after being deleted in Home Assistant (e.g. from its
            # repair) has no entities either.
            deleted_device_ids = (data.keys() - self.data.keys() - new_device_ids) - self._registered_devices().keys()
            if reload_device_ids := new_device_ids | deleted_device_ids:
                _LOGGER.info("New ConnectLife devices %s, reloading", ", ".join(sorted(reload_device_ids)))
                # Only reload once; the reload creates a new coordinator.
                self._setup_device_ids |= new_device_ids
                reload = True
        # Entities are created from the status at setup, so a device that reported only
        # part of its status then is missing entities and climate modes.
        if status_device_ids := more_status_device_ids & self._setup_device_ids:
            _LOGGER.info("New status from ConnectLife devices %s, reloading", ", ".join(sorted(status_device_ids)))
            reload = True
        if reload:
            self.hass.config_entries.async_schedule_reload(self.config_entry.entry_id)
        return data

    def _log_missed_pushes(self, data: Mapping[str, ConnectLifeAppliance]) -> None:
        """Log what a poll found changed while push updates were connected: changes push didn't deliver."""
        for device_id, appliance in data.items():
            if (old := self.data.get(device_id)) is None:
                continue
            missed = {
                key: (old.status_list.get(key), value)
                for key, value in appliance.status_list.items()
                if old.status_list.get(key) != value
            }
            if missed:
                _LOGGER.debug("Poll found changes push missed for %s: %s", appliance.device_nickname, missed)

    def _devices_with_more_status(self, data: Mapping[str, ConnectLifeAppliance]) -> set[str]:
        """Return the devices that report more status properties than at setup.

        Only counts a device once it reports all properties seen for it so far, so a
        device sending a different part of its status each poll doesn't reload on every
        poll. The properties seen, and those that triggered a reload, are kept in
        hass.data so they survive reloads: each set of properties triggers at most one
        reload, even if the status at the next setup is partial again.
        """
        status_keys = self.hass.data.setdefault(DOMAIN, {}).setdefault(
            f"{self.config_entry.entry_id}_status_keys", {"seen": {}, "reloaded": {}}
        )
        seen: dict[str, set[str]] = status_keys["seen"]
        reloaded: dict[str, set[str]] = status_keys["reloaded"]
        result: set[str] = set()
        for device_id, appliance in data.items():
            keys = set(appliance.status_list)
            seen.setdefault(device_id, set()).update(keys)
            setup_keys = self._setup_status_keys.setdefault(device_id, keys)
            if keys >= seen[device_id] and not keys <= setup_keys and not keys <= reloaded.get(device_id, set()):
                result.add(device_id)
                reloaded[device_id] = keys
                # The reload creates a new coordinator; don't count this device again.
                self._setup_status_keys[device_id] = keys
        return result

    def remove_old_issue_ids(self) -> None:
        """Delete repair issues with the ConnectLife device ID in their issue ID (before 1.1.0).

        Issue IDs show up in diagnostics, so they now use the HA device ID. The issues are
        raised again with the new ID when they still apply.
        """
        for device_id in self._registered_devices():
            for prefix in ("unavailable_device.", "unsupported_beep."):
                ir.async_delete_issue(self.hass, DOMAIN, f"{prefix}{device_id}")

    def _registered_devices(self) -> dict[str, dr.DeviceEntry]:
        """Return the devices registered for this config entry, keyed by ConnectLife device ID."""
        device_reg = dr.async_get(self.hass)
        return {
            device_id: device
            for device in dr.async_entries_for_config_entry(device_reg, self.config_entry.entry_id)
            for (domain, device_id) in device.identifiers
            if domain == DOMAIN
        }

    async def async_update_device(self, device_id: str, command: Mapping[str, int | float | str], properties: Mapping[str, int | float | str]):
        """Updates the device, and sets the properties in local copy and notify to avoid refetching."""
        appliance = self.data.get(device_id)
        if appliance is None:
            # Missing from the latest polls, e.g. offline or no longer on the account.
            device = self._registered_devices().get(device_id)
            name = device and (device.name_by_user or device.name)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="device_not_available",
                translation_placeholders={"device": name or device_id},
            )
        await self.api.update_appliance(appliance.puid, {k: str(v) for k, v in command.items()})
        # A poll may have replaced the appliance while the command was sent.
        appliance = self.data.get(device_id, appliance)
        commanded = self._commanded.setdefault(device_id, {})
        for key, value in properties.items():
            if (old := appliance.status_list.get(key)) == convert(value):
                commanded.pop(key, None)
            else:
                commanded[key] = (old, monotonic())
        appliance.status_list.update(properties)
        self.async_update_listeners()

    def add_entity(self, entity_unique_id: str, platform: Platform):
        """Add known entity."""
        self.entities[entity_unique_id] = platform;

    def _is_reported(self, device_id: str, name: str) -> bool:
        """Return whether the device reports the property behind a status entity.

        A combined sensor has no property of its own; like at setup, it counts as reported
        when the device reports any of its sources. A local property is kept in HA, so it always counts.
        """
        appliance = self.data[device_id]
        if name in appliance.status_list:
            return True
        prop = DeviceMappings.get_mapping(appliance).properties.get(name)
        if prop is not None and prop.local:
            return True
        return bool(
            prop is not None
            and prop.combine
            and any(source["property"] in appliance.status_list for source in prop.combine)
        )

    async def cleanup_removed_entities(self) -> None:
        """
        Cleanup entity registry for entities converted to a different entity
        type or set to disabled in the mapping file, and create issues for
        unavailable devices.
        """

        device_reg = dr.async_get(self.hass)
        entity_reg = er.async_get(self.hass)

        entities: list[tuple[er.RegistryEntry, str, str]] = []
        for entity in er.async_entries_for_config_entry(
                entity_reg, self.config_entry.entry_id
        ):
            if entity.device_id is None:
                continue
            device = device_reg.async_get(entity.device_id)
            if device is None:
                continue
            for (domain, device_id) in device.identifiers:
                if domain == DOMAIN and device_id in self.data:
                    entities.append((entity, device_id, entity.unique_id.removeprefix(f"{device_id}-")))

        # Status entities are only created for properties the device reports. If the
        # device does not report all of them now (a partial or missing status list), the
        # entities created may differ (e.g. which property controls the climate entity),
        # so don't remove any of its entities.
        partial_device_ids = {
            device_id
            for entity, device_id, name in entities
            if entity.domain in STATUS_PLATFORMS
            and name not in NON_STATUS_ENTITY_NAMES
            and not self._is_reported(device_id, name)
        }
        for entity, device_id, name in entities:
            if device_id in partial_device_ids:
                continue
            if entity.unique_id not in self.entities or entity.domain != self.entities[entity.unique_id]:
                _LOGGER.info(
                    "Entity %s (%s) is no longer mapped, removing",
                    entity.unique_id,
                    entity.domain
                )
                entity_reg.async_remove(entity.entity_id)
        for device_id in sorted(partial_device_ids):
            _LOGGER.debug("Device %s does not report all its properties, keeping its entities", device_id)

        self._update_unavailable_device_issues(self.data.keys())

    def _update_unavailable_device_issues(self, device_ids: Iterable[str]) -> None:
        """Create a repair issue for each registered device missing from the device list
        for longer than UNAVAILABLE_DEVICE_GRACE_PERIOD.

        Clears the issue again for devices that are back.
        """
        device_ids = set(device_ids)
        devices = self._registered_devices()
        now = monotonic()
        self._missing_since = {
            device_id: self._missing_since.get(device_id, now)
            for device_id in devices.keys() - device_ids
        }
        issue_reg = ir.async_get(self.hass)
        for device_id, device in devices.items():
            # The HA device ID, not the ConnectLife one: issue IDs show up in diagnostics.
            issue_id = f"unavailable_device.{device.id}"
            issue = issue_reg.async_get_issue(DOMAIN, issue_id)
            if device_id in device_ids:
                if issue is not None:
                    # Self repair
                    if issue.active:
                        _LOGGER.info("Device available again: %s", device.name)
                    ir.async_delete_issue(self.hass, DOMAIN, issue_id)
                continue
            if now - self._missing_since[device_id] < UNAVAILABLE_DEVICE_GRACE_PERIOD.total_seconds():
                continue
            # Issues restored at startup are inactive until created again.
            if issue is not None and issue.active:
                continue
            _LOGGER.warning("Unavailable device: %s", device.name)
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                data={
                    "device_id": device.id,
                    "device_name": device.name,
                },
                is_fixable=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key="unavailable_device",
                translation_placeholders={
                    "device_name": device.name or "",
                },
            )

    async def find_orphaned_statistics(self) -> list[str]:
        """Return entity_ids of our sensors with stored LTS but no current ``state_class``.

        Sensors lose ``state_class`` when a property is remapped or when the
        old auto-default to ``measurement`` no longer applies. The recorder
        keeps the historical data and emits one repair per entity. Collect
        them so we can offer a single bulk-clear action.
        """
        entity_reg = er.async_get(self.hass)
        candidates: list[str] = []
        for appliance in self.data.values():
            mapping = DeviceMappings.get_mapping(appliance)
            for name, prop in mapping.properties.items():
                if not hasattr(prop, Platform.SENSOR):
                    continue
                if prop.sensor.state_class is not None:
                    continue
                unique_id = f"{appliance.device_id}-{name}"
                entity_id = entity_reg.async_get_entity_id(
                    Platform.SENSOR, DOMAIN, unique_id
                )
                if entity_id:
                    candidates.append(entity_id)

        if not candidates:
            return []

        recorder = get_instance(self.hass)
        metas = await recorder.async_add_executor_job(
            list_statistic_ids, self.hass, set(candidates)
        )
        return sorted(m["statistic_id"] for m in metas)

    async def update_orphaned_statistics_issue(self) -> None:
        """Create or clear the bulk repair issue for orphaned statistics.

        When no orphans are found the migration is effectively complete for
        this entry — fresh installs and lucky upgraders never had any to
        clean up. Mark the flag so we don't re-run detection on every
        future setup.
        """
        issue_id = f"orphaned_statistics.{self.config_entry.entry_id}"
        orphans = await self.find_orphaned_statistics()
        if not orphans:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data={
                    **self.config_entry.data,
                    DATA_STATE_CLASS_MIGRATION_DONE: True,
                },
            )
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            data={"entry_id": self.config_entry.entry_id},
            is_fixable=True,
            severity=ir.IssueSeverity.CRITICAL,
            translation_key="orphaned_statistics",
            translation_placeholders={"count": str(len(orphans))},
        )


class ConnectLifeStatisticsCoordinator(DataUpdateCoordinator[dict[str, EnergyResult | None]]):
    """ConnectLife statistics coordinator. Polls each appliance's statistics endpoint
    (selected per device type via the mapping ``statistics_source``) every 10
    minutes. Stores the fetched result per device; sensors extract their datapoint."""

    def __init__(self, hass, api: ConnectLifeApi, appliance_coordinator: ConnectLifeCoordinator):
        """Initialize statistics coordinator."""
        self.api = api
        self.appliance_coordinator = appliance_coordinator
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_statistics",
            update_interval=STATISTICS_UPDATE_INTERVAL,
        )

    async def _async_update_data(self) -> dict[str, EnergyResult | None]:
        """Fetch statistics for appliances whose mapping opts into an endpoint."""
        result: dict[str, EnergyResult | None] = {}
        for device_id, appliance in self.appliance_coordinator.data.items():
            mapping = DeviceMappings.get_mapping(appliance)
            source = STATISTICS_SOURCES.get(mapping.statistics_source or "")
            if source is None or not enabled_sensors(
                mapping.statistics_source, mapping.statistics_sensors
            ):
                continue
            try:
                result[device_id] = await source.fetch(self.api, appliance)
            except LifeConnectAuthError:
                # Token is rejected; stop rather than hammering the gateway (and any
                # re-login) for every remaining device. Recovers on the next cycle.
                _LOGGER.debug("Statistics auth failed; skipping remaining devices this cycle")
                break
            except Exception:
                _LOGGER.debug(
                    "Failed to fetch statistics for %s",
                    appliance.device_nickname,
                    exc_info=True,
                )
                result[device_id] = None
        return result
