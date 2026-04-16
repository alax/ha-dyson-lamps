"""Shared base for all dyson_lamps entities."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import DysonLampCoordinator


class DysonLampEntity(CoordinatorEntity[DysonLampCoordinator]):
    """Attach every entity to a single HA device per lamp."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: DysonLampCoordinator) -> None:
        super().__init__(coordinator)

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.config.serial)},
            name=self.coordinator.config.name,
            manufacturer="Dyson",
            model=self.coordinator.config.model,
            serial_number=self.coordinator.config.serial,
        )
