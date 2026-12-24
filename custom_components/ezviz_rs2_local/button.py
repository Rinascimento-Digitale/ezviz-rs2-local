"""Dynamic per-room clean button platform for EZVIZ RS2 Local."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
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
    known: set[int] = set()

    def _sync_rooms() -> None:
        new_entities: list[EzvizRs2RoomButton] = []
        for room in coordinator.session.room_list():
            rid = int(room["room_id"])
            if rid not in known:
                known.add(rid)
                raw_name = str(room["name"])
                label = raw_name if not raw_name.startswith("#@") else f"Room {rid}"
                new_entities.append(EzvizRs2RoomButton(coordinator, rid, label))
        if new_entities:
            async_add_entities(new_entities)

    coordinator.register_room_listener(_sync_rooms)
    _sync_rooms()


class EzvizRs2RoomButton(EzvizRs2Entity, ButtonEntity):
    _attr_icon = "mdi:floor-plan"

    def __init__(self, coordinator: EzvizRs2Coordinator, room_id: int, label: str) -> None:
        super().__init__(coordinator, f"room_{room_id}")
        self._room_id = room_id
        self._attr_name = f"Clean {label}"

    async def async_press(self) -> None:
        await self.coordinator.server.clean_rooms([self._room_id])
        await self.coordinator.async_request_refresh()
