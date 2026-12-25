"""Vacuum platform for EZVIZ RS2 Local."""

from __future__ import annotations

from typing import Any

from homeassistant.components.vacuum import (
    StateVacuumEntity,
    VacuumActivity,
    VacuumEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN, FAN_SPEEDS, FAN_SPEED_REV
from .coordinator import EzvizRs2Coordinator
from .entity import EzvizRs2Entity
from .protocol import diagnostics


def _task_to_activity(task_data: dict[str, Any]) -> VacuumActivity:
    if not task_data:
        return VacuumActivity.IDLE
    if diagnostics.is_blocking_error(task_data):
        return VacuumActivity.ERROR
    current = str(task_data.get("currentTask", "")).lower()
    if "pause" in current:
        return VacuumActivity.PAUSED
    if current in ("recharge", "returning", "gohome", "back"):
        return VacuumActivity.RETURNING
    if any(k in current for k in ("clean", "sweep", "mop", "wash", "build")):
        return VacuumActivity.CLEANING
    if current in ("charging", "charge", "charged", "full") or task_data.get("isOnBasestation"):
        return VacuumActivity.DOCKED
    return VacuumActivity.IDLE


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: EzvizRs2Coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([EzvizRs2Vacuum(coordinator)])


class EzvizRs2Vacuum(EzvizRs2Entity, StateVacuumEntity):
    """Local EZVIZ RS2 vacuum entity."""

    _attr_name = None
    _attr_supported_features = (
        VacuumEntityFeature.STATE
        | VacuumEntityFeature.START
        | VacuumEntityFeature.PAUSE
        | VacuumEntityFeature.STOP
        | VacuumEntityFeature.RETURN_HOME
        | VacuumEntityFeature.FAN_SPEED
        | VacuumEntityFeature.SEND_COMMAND
    )
    _attr_fan_speed_list = list(FAN_SPEEDS.values())

    def __init__(self, coordinator: EzvizRs2Coordinator) -> None:
        super().__init__(coordinator, "vacuum")

    @property
    def activity(self) -> VacuumActivity:
        task = (self.coordinator.data or {}).get("task") or {}
        return _task_to_activity(task)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data or {}
        task = data.get("task") or {}
        return {
            "current_task": task.get("currentTask"),
            "mop_status": task.get("mopStatus"),
            "clean_mode": data.get("clean_mode"),
            "rooms": data.get("rooms"),
            "exception": task.get("exception") or None,
        }

    async def async_start(self) -> None:
        action = "resume" if self.activity == VacuumActivity.PAUSED else "start"
        await self.coordinator.server.call_service(
            "SweeperCleanTask", "CleanCtrl", {"action": action, "source": "mobile"}
        )
        await self.coordinator.async_request_refresh()

    async def async_pause(self) -> None:
        await self.coordinator.server.call_service(
            "SweeperCleanTask", "CleanCtrl", {"action": "pause", "source": "mobile"}
        )
        await self.coordinator.async_request_refresh()

    async def async_stop(self, **kwargs: Any) -> None:
        await self.coordinator.server.call_service(
            "SweeperCleanTask", "CleanCtrl", {"action": "stop", "source": "mobile"}
        )
        await self.coordinator.async_request_refresh()

    async def async_return_to_base(self, **kwargs: Any) -> None:
        await self.coordinator.server.call_service(
            "SweeperTaskMgr", "RechargeCtrl", {"action": "start", "source": "mobile"}
        )
        await self.coordinator.async_request_refresh()

    async def async_set_fan_speed(self, fan_speed: str, **kwargs: Any) -> None:
        fan = FAN_SPEED_REV.get(fan_speed.lower())
        if not fan:
            raise ServiceValidationError(f"Unknown fan speed: {fan_speed}")
        await self.coordinator.server.call_service(
            "SweeperMapMgr",
            "SetFanModeOfStdClean",
            {"mapID": self.coordinator.session.current_map_id(), "fanMode": fan},
        )
        await self.coordinator.async_request_refresh()

    async def async_send_command(
        self,
        command: str,
        params: dict[str, Any] | list[Any] | None = None,
        **kwargs: Any,
    ) -> None:
        if command == "app_segment_clean" and isinstance(params, list):
            await self.coordinator.server.clean_rooms([int(x) for x in params])
        elif command == "app_zoned_clean" and isinstance(params, list):
            zones = [(z[0], z[1], z[2], z[3]) for z in params if isinstance(z, list) and len(z) >= 4]
            times = int(params[0][4]) if params and len(params[0]) >= 5 else 1
            await self.coordinator.server.clean_zones(zones, clean_times=times)
        else:
            raise ServiceValidationError(f"Unsupported command: {command}")
        await self.coordinator.async_request_refresh()
