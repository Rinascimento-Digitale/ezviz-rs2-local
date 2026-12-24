"""Base entity for EZVIZ RS2 Local."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import EzvizRs2Coordinator


class EzvizRs2Entity(CoordinatorEntity[EzvizRs2Coordinator]):
    """Common base class for EZVIZ RS2 Local entities."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: EzvizRs2Coordinator, key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{DOMAIN}_{coordinator.serial.lower()}_{key}"

    @property
    def available(self) -> bool:
        return bool(self.coordinator.session.connected)

    @property
    def device_info(self) -> DeviceInfo:
        sw = (self.coordinator.data or {}).get("sw_version") or None
        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.serial)},
            name=f"EZVIZ RS2 ({self.coordinator.serial})",
            manufacturer="EZVIZ",
            model="CS-RS2-TWT2 (Local)",
            sw_version=sw,
        )
