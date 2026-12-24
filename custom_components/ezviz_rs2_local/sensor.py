"""Sensor platform for EZVIZ RS2 Local."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, PERCENTAGE, UnitOfTime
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
        key="battery",
        name="Battery",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda d: d.get("battery"),
    ),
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
        key="last_error",
        name="Last Error",
        icon="mdi:alert-circle-outline",
        value_fn=lambda d: d.get("last_error"),
    ),
    EzvizSensorDesc(
        key="task_duration",
        name="Task Duration",
        icon="mdi:timer-sand",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        value_fn=lambda d: (d.get("task") or {}).get("taskDuration"),
    ),
    EzvizSensorDesc(
        key="total_mop_washes",
        name="Total Mop Washes",
        icon="mdi:washing-machine",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("total_mop_washes"),
    ),
    EzvizSensorDesc(
        key="total_mop_loads",
        name="Total Mop Loads",
        icon="mdi:counter",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("total_mop_loads"),
    ),
    EzvizSensorDesc(
        key="total_mop_unloads",
        name="Total Mop Unloads",
        icon="mdi:counter",
        state_class=SensorStateClass.TOTAL_INCREASING,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("total_mop_unloads"),
    ),
    EzvizSensorDesc(
        key="wifi_signal",
        name="Wi-Fi Signal",
        icon="mdi:wifi",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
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
    EzvizSensorDesc(
        key="main_brush",
        name="Main Brush Remaining",
        icon="mdi:brush",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: (d.get("consumables") or {}).get("main_brush"),
    ),
    EzvizSensorDesc(
        key="side_brush",
        name="Side Brush Remaining",
        icon="mdi:brush-outline",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: (d.get("consumables") or {}).get("side_brush"),
    ),
    EzvizSensorDesc(
        key="hepa_filter",
        name="HEPA Filter Remaining",
        icon="mdi:air-filter",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: (d.get("consumables") or {}).get("hepa_filter"),
    ),
    EzvizSensorDesc(
        key="mop_pads",
        name="Mop Pads Remaining",
        icon="mdi:water",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: (d.get("consumables") or {}).get("mop_pads"),
    ),
    EzvizSensorDesc(
        key="sensors_care",
        name="Sensors Care Remaining",
        icon="mdi:radar",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: (d.get("consumables") or {}).get("sensors_care"),
    ),
    EzvizSensorDesc(
        key="dirty_water_filter",
        name="Dirty Water Filter Remaining",
        icon="mdi:filter-outline",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: (d.get("consumables") or {}).get("dirty_water_filter"),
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
