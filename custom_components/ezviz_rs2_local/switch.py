"""Switch platform for EZVIZ RS2 Local settings."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import EzvizRs2Coordinator
from .entity import EzvizRs2Entity


@dataclass(frozen=True, kw_only=True)
class EzvizSwitchDesc(SwitchEntityDescription):
    value_fn: Callable[[dict[str, Any]], bool | None]
    set_fn: Callable[[EzvizRs2Coordinator, bool], Awaitable[Any]]
    entity_category: EntityCategory | None = EntityCategory.CONFIG


SWITCHES: tuple[EzvizSwitchDesc, ...] = (
    EzvizSwitchDesc(
        key="child_lock",
        name="Station Child Lock",
        icon="mdi:lock-outline",
        value_fn=lambda d: d.get("child_lock"),
        set_fn=lambda c, v: c.server.set_child_lock(v),
    ),
    EzvizSwitchDesc(
        key="carpet_detection",
        name="Carpet Detection",
        icon="mdi:rug",
        value_fn=lambda d: d.get("carpet_detection"),
        set_fn=lambda c, v: c.server.set_carpet_detection(v),
    ),
    EzvizSwitchDesc(
        key="carpet_boost",
        name="Carpet Boost",
        icon="mdi:fan-plus",
        value_fn=lambda d: d.get("carpet_boost"),
        set_fn=lambda c, v: c.server.set_carpet_boost(v),
    ),
    EzvizSwitchDesc(
        key="pet_mode",
        name="Pet Mode",
        icon="mdi:paw",
        value_fn=lambda d: d.get("pet_mode"),
        set_fn=lambda c, v: c.server.set_pet_mode(v),
    ),
    EzvizSwitchDesc(
        key="do_not_disturb",
        name="Do Not Disturb",
        icon="mdi:sleep",
        value_fn=lambda d: d.get("do_not_disturb"),
        set_fn=lambda c, v: c.server.set_do_not_disturb(v),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: EzvizRs2Coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([EzvizRs2Switch(coordinator, desc) for desc in SWITCHES])


class EzvizRs2Switch(EzvizRs2Entity, SwitchEntity):
    entity_description: EzvizSwitchDesc

    def __init__(self, coordinator: EzvizRs2Coordinator, desc: EzvizSwitchDesc) -> None:
        super().__init__(coordinator, desc.key)
        self.entity_description = desc

    @property
    def is_on(self) -> bool | None:
        return self.entity_description.value_fn(self.coordinator.data or {})

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.entity_description.set_fn(self.coordinator, True)
        self.coordinator.async_set_updated_data(self.coordinator._snapshot())

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.entity_description.set_fn(self.coordinator, False)
        self.coordinator.async_set_updated_data(self.coordinator._snapshot())
