"""Select platform for EZVIZ RS2 Local (cleaning mode & water level)."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CLEAN_MODES,
    DOMAIN,
    MOP_WASH_TRIGGERS,
    ROOM_SETTING_MODES,
    WATER_LEVELS,
)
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
            EzvizRs2CleanModeSelect(coordinator),
            EzvizRs2WaterLevelSelect(coordinator),
            EzvizRs2RoomSettingsSelect(coordinator),
            EzvizRs2MopWashTriggerSelect(coordinator),
        ]
    )


class EzvizRs2CleanModeSelect(EzvizRs2Entity, SelectEntity):
    _attr_name = "Cleaning Mode"
    _attr_icon = "mdi:robot-vacuum"
    _attr_options = list(CLEAN_MODES)

    def __init__(self, coordinator: EzvizRs2Coordinator) -> None:
        super().__init__(coordinator, "clean_mode")

    @property
    def current_option(self) -> str | None:
        val = (self.coordinator.data or {}).get("clean_mode")
        return val if val in CLEAN_MODES else None

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.server.set_shadow("SweeperCleanTask", "SweepMopMode", option)
        await self.coordinator.async_request_refresh()


class EzvizRs2WaterLevelSelect(EzvizRs2Entity, SelectEntity):
    _attr_name = "Water Level"
    _attr_icon = "mdi:water-percent"
    _attr_options = list(WATER_LEVELS)

    def __init__(self, coordinator: EzvizRs2Coordinator) -> None:
        super().__init__(coordinator, "water_level")
        self._current: str | None = None

    @property
    def current_option(self) -> str | None:
        return self._current

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.server.call_service(
            "SweeperMapMgr",
            "SetWaterQuantityOfStdClean",
            {"mapID": self.coordinator.session.current_map_id(), "waterQuantity": option},
        )
        self._current = option
        self.async_write_ha_state()


class EzvizRs2RoomSettingsSelect(EzvizRs2Entity, SelectEntity):
    _attr_name = "Room Settings Mode"
    _attr_icon = "mdi:floor-plan"
    _attr_options = list(ROOM_SETTING_MODES)
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: EzvizRs2Coordinator) -> None:
        super().__init__(coordinator, "room_settings")

    @property
    def current_option(self) -> str | None:
        val = (self.coordinator.data or {}).get("room_settings")
        return val if val in ROOM_SETTING_MODES else None

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.server.set_room_settings_mode(option)
        self.coordinator.async_set_updated_data(self.coordinator._snapshot())


class EzvizRs2MopWashTriggerSelect(EzvizRs2Entity, SelectEntity):
    _attr_name = "Mop Wash Trigger"
    _attr_icon = "mdi:washing-machine"
    _attr_options = list(MOP_WASH_TRIGGERS)
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: EzvizRs2Coordinator) -> None:
        super().__init__(coordinator, "mop_wash_trigger")

    @property
    def current_option(self) -> str | None:
        val = (self.coordinator.data or {}).get("mop_wash_trigger")
        return val if val in MOP_WASH_TRIGGERS else None

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.server.set_mop_wash_trigger(option)
        self.coordinator.async_set_updated_data(self.coordinator._snapshot())
