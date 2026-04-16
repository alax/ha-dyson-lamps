"""Diagnostic sensors: measured output in lumens."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from homeassistant.components.sensor import (
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import DysonLampCoordinator, LampState
from .entity import DysonLampEntity


@dataclass(frozen=True, kw_only=True)
class DysonSensorDescription(SensorEntityDescription):
    value_getter: Callable[[LampState], int | None]


SENSORS: tuple[DysonSensorDescription, ...] = (
    DysonSensorDescription(
        key="lumens",
        translation_key="lumens",
        name="Output",
        native_unit_of_measurement="lm",
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_getter=lambda s: s.brightness_lumens,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinators: dict[str, DysonLampCoordinator] = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        DysonLampSensor(c, desc)
        for c in coordinators.values()
        for desc in SENSORS
    )


class DysonLampSensor(DysonLampEntity, SensorEntity):
    entity_description: DysonSensorDescription

    def __init__(
        self,
        coordinator: DysonLampCoordinator,
        description: DysonSensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{coordinator.config.serial}-{description.key}"

    @property
    def native_value(self) -> int | None:
        data = self.coordinator.data
        if data is None:
            return None
        return self.entity_description.value_getter(data)
