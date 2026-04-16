"""Dyson lamp light entity."""

from __future__ import annotations

from typing import Any

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, MAX_BRIGHTNESS_HA, MAX_BRIGHTNESS_PCT, MAX_KELVIN, MIN_KELVIN
from .coordinator import DysonLampCoordinator
from .entity import DysonLampEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinators: dict[str, DysonLampCoordinator] = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(DysonLampLight(c) for c in coordinators.values())


def _ha_to_pct(ha_brightness: int) -> int:
    return max(0, min(100, round(ha_brightness * MAX_BRIGHTNESS_PCT / MAX_BRIGHTNESS_HA)))


def _pct_to_ha(pct: int) -> int:
    return max(0, min(255, round(pct * MAX_BRIGHTNESS_HA / MAX_BRIGHTNESS_PCT)))


class DysonLampLight(DysonLampEntity, LightEntity):
    _attr_color_mode = ColorMode.COLOR_TEMP
    _attr_supported_color_modes = {ColorMode.COLOR_TEMP}
    _attr_supported_features = LightEntityFeature(0)
    _attr_min_color_temp_kelvin = MIN_KELVIN
    _attr_max_color_temp_kelvin = MAX_KELVIN
    _attr_name = None  # Use the device name directly

    def __init__(self, coordinator: DysonLampCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config.serial}-light"

    @property
    def is_on(self) -> bool:
        data = self.coordinator.data
        return bool(data and data.power)

    @property
    def brightness(self) -> int | None:
        data = self.coordinator.data
        if data is None:
            return None
        return _pct_to_ha(data.brightness_pct)

    @property
    def color_temp_kelvin(self) -> int | None:
        data = self.coordinator.data
        if data is None:
            return None
        return data.colour_temp_k

    async def async_turn_on(self, **kwargs: Any) -> None:
        commands: list[tuple[str, object]] = []

        # Only send PRODUCT_ON=1 if the lamp is currently off (or state unknown).
        # Writing PRODUCT_ON=1 to an already-on lamp triggers a restore of its
        # saved brightness/colour-temp, which races against and overwrites any
        # brightness/colour-temp write we send immediately after.
        data = self.coordinator.data
        if not kwargs or not (data and data.power):
            commands.append(("power", True))

        if (b := kwargs.get(ATTR_BRIGHTNESS)) is not None:
            commands.append(("brightness_pct", _ha_to_pct(b)))
        if (k := kwargs.get(ATTR_COLOR_TEMP_KELVIN)) is not None:
            commands.append(("colour_temp_k", int(k)))

        if commands:
            await self.coordinator.async_execute(commands)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_execute([("power", False)])
