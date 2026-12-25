"""Binary sensor platform for EZVIZ RS2 Local."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import EzvizRs2Coordinator
from .entity import EzvizRs2Entity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: EzvizRs2Coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            EzvizRs2BinarySensor(
                coordinator, "on_basestation", "On Base Station", "isOnBasestation", BinarySensorDeviceClass.PLUG
            ),
            EzvizRs2BinarySensor(
                coordinator, "charging", "Charging", "inCharging", BinarySensorDeviceClass.BATTERY_CHARGING
            ),
            EzvizRs2BinarySensor(
                coordinator, "dnd_active", "Do Not Disturb Active", "inDNDMode", None, icon="mdi:sleep"
            ),
            EzvizRs2BinarySensor(
                coordinator, "base_self_clean", "Base Station Self-Clean", "baseSelfClean", None, icon="mdi:washing-machine"
            ),
        ]
    )


class EzvizRs2BinarySensor(EzvizRs2Entity, BinarySensorEntity):
    def __init__(
        self,
        coordinator: EzvizRs2Coordinator,
        key: str,
        name: str,
        task_field: str,
        device_class: BinarySensorDeviceClass | None,
        *,
        icon: str | None = None,
    ) -> None:
        super().__init__(coordinator, key)
        self._attr_name = name
        self._task_field = task_field
        self._attr_device_class = device_class
        if icon:
            self._attr_icon = icon

    @property
    def is_on(self) -> bool | None:
        task = (self.coordinator.data or {}).get("task") or {}
        if self._task_field not in task:
            return None
        return bool(task[self._task_field])
