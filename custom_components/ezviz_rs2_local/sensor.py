"""Sensor platform for EZVIZ RS2 Local."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from homeassistant.components.sensor import (
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, PERCENTAGE
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import EzvizRs2Coordinator
from .entity import EzvizRs2Entity


@dataclass(frozen=True, kw_only=True)
class EzvizSensorDesc(SensorEntityDescription):
    value_fn: Callable[[dict[str, Any]], Any]


SENSORS: tuple[EzvizSensorDesc, ...] = (
    EzvizSensorDesc(
        key="current_task",
        name="Current Task",
        icon="mdi:state-machine",
        value_fn=lambda d: (d.get("task") or {}).get("currentTask"),
    ),
    EzvizSensorDesc(
        key="mop_status",
        name="Mop Status",
        icon="mdi:water",
        value_fn=lambda d: (d.get("task") or {}).get("mopStatus"),
    ),
    EzvizSensorDesc(
        key="total_mop_washes",
        name="Total Mop Washes",
        icon="mdi:counter",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda d: d.get("total_mop_washes"),
    ),
    EzvizSensorDesc(
        key="wifi_signal",
        name="Wi-Fi Signal",
        icon="mdi:wifi",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.get("wifi_signal"),
    ),
    EzvizSensorDesc(
        key="emmc_health",
        name="eMMC Health",
        icon="mdi:chip",
        native_unit_of_measurement=PERCENTAGE,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("emmc_life"),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: EzvizRs2Coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([EzvizRs2Sensor(coordinator, desc) for desc in SENSORS])


class EzvizRs2Sensor(EzvizRs2Entity, SensorEntity):
    entity_description: EzvizSensorDesc

    def __init__(self, coordinator: EzvizRs2Coordinator, desc: EzvizSensorDesc) -> None:
        super().__init__(coordinator, desc.key)
        self.entity_description = desc

    @property
    def native_value(self) -> Any:
        return self.entity_description.value_fn(self.coordinator.data or {})
