"""Dyson Lamps integration — entry point."""

from __future__ import annotations

import logging
import uuid as uuid_mod

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntry

from .const import (
    CONF_ACCOUNT_UUID,
    CONF_LAMPS,
    DOMAIN,
)
from .coordinator import DysonLampCoordinator, LampConfig

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.LIGHT, Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up one Dyson account config entry, creating a coordinator per lamp."""
    account_uuid = uuid_mod.UUID(entry.data[CONF_ACCOUNT_UUID]).bytes

    coordinators: dict[str, DysonLampCoordinator] = {}
    for lamp_dict in entry.data[CONF_LAMPS]:
        try:
            config = LampConfig(
                serial=lamp_dict["serial"],
                name=lamp_dict["name"],
                model=lamp_dict.get("model", ""),
                ltk=bytes.fromhex(lamp_dict["ltk_hex"]),
                aes_key=bytes.fromhex(lamp_dict["aes_key_hex"]),
                account_uuid_bytes=account_uuid,
            )
        except (ValueError, KeyError) as exc:
            _LOGGER.error(
                "Skipping lamp %s: invalid config data: %s",
                lamp_dict.get("serial", "?"),
                exc,
            )
            continue
        coordinator = DysonLampCoordinator(hass, entry, config)
        # Kick off a first refresh so entities have initial data; tolerate
        # first-failure since lamp may be out of range until a BT proxy sees it.
        await coordinator.async_config_entry_first_refresh()
        coordinators[config.serial] = coordinator

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinators
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device_entry: DeviceEntry
) -> bool:
    """Allow users to remove individual lamp devices from the HA device page."""
    serial = next(
        (ident for domain, ident in device_entry.identifiers if domain == DOMAIN),
        None,
    )
    if serial is None:
        return False

    coordinators: dict[str, DysonLampCoordinator] = hass.data[DOMAIN].get(
        entry.entry_id, {}
    )
    coordinator = coordinators.pop(serial, None)
    if coordinator is not None:
        await coordinator.async_close()

    new_lamps = [l for l in entry.data[CONF_LAMPS] if l["serial"] != serial]
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_LAMPS: new_lamps})
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Tear down a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinators = hass.data[DOMAIN].pop(entry.entry_id, {})
        for coordinator in coordinators.values():
            await coordinator.async_close()
    return unload_ok
