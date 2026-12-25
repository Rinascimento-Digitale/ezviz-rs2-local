"""Button platform for EZVIZ RS2 Local (station actions + dynamic per-room clean)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import EzvizRs2Coordinator
from .entity import EzvizRs2Entity
from .protocol import diagnostics


@dataclass(frozen=True, kw_only=True)
class EzvizActionButtonDesc(ButtonEntityDescription):
    press_fn: Callable[[EzvizRs2Coordinator], Awaitable[Any]]


ACTION_BUTTONS: tuple[EzvizActionButtonDesc, ...] = (
    EzvizActionButtonDesc(
        key="wash_mop",
        name="Wash Mop",
        icon="mdi:washing-machine",
        press_fn=lambda c: c.server.wash_mop("start"),
    ),
    EzvizActionButtonDesc(
        key="stop_wash_mop",
        name="Stop Mop Wash",
        icon="mdi:washing-machine-off",
        press_fn=lambda c: c.server.wash_mop("stop"),
    ),
    EzvizActionButtonDesc(
        key="dry_mop",
        name="Dry Mop",
        icon="mdi:hair-dryer",
        press_fn=lambda c: c.server.dry_mop("start"),
    ),
    EzvizActionButtonDesc(
        key="stop_dry_mop",
        name="Stop Mop Dry",
        icon="mdi:hair-dryer-outline",
        press_fn=lambda c: c.server.dry_mop("stop"),
    ),
    EzvizActionButtonDesc(
        key="collect_dust",
        name="Collect Dust",
        icon="mdi:delete-sweep-outline",
        press_fn=lambda c: c.server.collect_dust("start"),
    ),
    EzvizActionButtonDesc(
        key="empty_station_water",
        name="Drain Station Water Tank",
        icon="mdi:water-sync",
        press_fn=lambda c: c.server.empty_station_water_tank("start"),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: EzvizRs2Coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([EzvizRs2ActionButton(coordinator, desc) for desc in ACTION_BUTTONS])

    known: set[int] = set()

    def _sync_rooms() -> None:
        new_entities: list[EzvizRs2RoomButton] = []
        for room in coordinator.session.room_list():
            rid = int(room["room_id"])
            if rid not in known:
                known.add(rid)
                raw_name = str(room["name"])
                label = diagnostics.decode_room_name(raw_name, rid, hass.config.language)
                new_entities.append(EzvizRs2RoomButton(coordinator, rid, label))
        if new_entities:
            async_add_entities(new_entities)

    coordinator.register_room_listener(_sync_rooms)
    _sync_rooms()


class EzvizRs2ActionButton(EzvizRs2Entity, ButtonEntity):
    entity_description: EzvizActionButtonDesc

    def __init__(self, coordinator: EzvizRs2Coordinator, desc: EzvizActionButtonDesc) -> None:
        super().__init__(coordinator, desc.key)
        self.entity_description = desc

    async def async_press(self) -> None:
        await self.entity_description.press_fn(self.coordinator)
        await self.coordinator.async_request_refresh()


class EzvizRs2RoomButton(EzvizRs2Entity, ButtonEntity):
    _attr_icon = "mdi:floor-plan"

    def __init__(self, coordinator: EzvizRs2Coordinator, room_id: int, label: str) -> None:
        super().__init__(coordinator, f"room_{room_id}")
        self._room_id = room_id
        self._attr_name = f"Clean {label}"

    async def async_press(self) -> None:
        await self.coordinator.server.clean_rooms([self._room_id])
        await self.coordinator.async_request_refresh()
