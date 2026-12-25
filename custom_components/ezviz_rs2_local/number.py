"""Number platform for EZVIZ RS2 Local settings."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from homeassistant.components.number import NumberEntity, NumberEntityDescription, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, PERCENTAGE, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import EzvizRs2Coordinator
from .entity import EzvizRs2Entity


@dataclass(frozen=True, kw_only=True)
class EzvizNumberDesc(NumberEntityDescription):
    value_fn: Callable[[dict[str, Any]], float | None]
    set_fn: Callable[[EzvizRs2Coordinator, int], Awaitable[Any]]
    entity_category: EntityCategory | None = EntityCategory.CONFIG


NUMBERS: tuple[EzvizNumberDesc, ...] = (
    EzvizNumberDesc(
        key="voice_volume",
        name="Voice Volume",
        icon="mdi:volume-high",
        native_min_value=0,
        native_max_value=100,
        native_step=10,
        native_unit_of_measurement=PERCENTAGE,
        mode=NumberMode.SLIDER,
        value_fn=lambda d: d.get("voice_volume"),
        set_fn=lambda c, v: c.server.set_voice_volume(v),
    ),
    EzvizNumberDesc(
        key="cleaning_passes",
        name="Cleaning Passes",
        icon="mdi:repeat",
        native_min_value=1,
        native_max_value=3,
        native_step=1,
        mode=NumberMode.BOX,
        value_fn=lambda d: d.get("cleaning_passes"),
        set_fn=lambda c, v: c.server.set_clean_times(v),
    ),
    EzvizNumberDesc(
        key="mop_wash_interval",
        name="Mop Wash Interval",
        icon="mdi:washing-machine",
        native_min_value=5,
        native_max_value=60,
        native_step=5,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        mode=NumberMode.BOX,
        value_fn=lambda d: d.get("mop_wash_interval"),
        set_fn=lambda c, v: c.server.set_mop_wash_interval(v),
    ),
    EzvizNumberDesc(
        key="mop_drying_time",
        name="Mop Drying Time",
        icon="mdi:sun-thermometer-outline",
        native_min_value=30,
        native_max_value=720,
        native_step=30,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        mode=NumberMode.BOX,
        value_fn=lambda d: d.get("mop_drying_time"),
        set_fn=lambda c, v: c.server.set_mop_drying_time(v),
    ),
    EzvizNumberDesc(
        key="dust_collection_frequency",
        name="Dust Collection Frequency",
        icon="mdi:delete-clock-outline",
        native_min_value=1,
        native_max_value=10,
        native_step=1,
        mode=NumberMode.BOX,
        value_fn=lambda d: d.get("dust_collection_frequency"),
        set_fn=lambda c, v: c.server.set_dust_collection_frequency(v),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: EzvizRs2Coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([EzvizRs2Number(coordinator, desc) for desc in NUMBERS])


class EzvizRs2Number(EzvizRs2Entity, NumberEntity):
    entity_description: EzvizNumberDesc

    def __init__(self, coordinator: EzvizRs2Coordinator, desc: EzvizNumberDesc) -> None:
        super().__init__(coordinator, desc.key)
        self.entity_description = desc

    @property
    def native_value(self) -> float | None:
        return self.entity_description.value_fn(self.coordinator.data or {})

    async def async_set_native_value(self, value: float) -> None:
        await self.entity_description.set_fn(self.coordinator, int(round(value)))
        self.coordinator.async_set_updated_data(self.coordinator._snapshot())
