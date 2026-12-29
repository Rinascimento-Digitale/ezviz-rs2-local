"""Time platform for EZVIZ RS2 Local (DND window, off-peak charging, schedules)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import time
from typing import Any, Awaitable, Callable

from homeassistant.components.time import TimeEntity, TimeEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import EzvizRs2Coordinator
from .entity import EzvizRs2Entity
from .protocol import diagnostics
from .protocol.server import MissingDeviceStateError


def _parse_hhmm(value: Any) -> time | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parts = [int(p) for p in value.strip().split(":")]
        return time(parts[0], parts[1], parts[2] if len(parts) > 2 else 0)
    except (ValueError, IndexError):
        return None


@dataclass(frozen=True, kw_only=True)
class EzvizTimeDesc(TimeEntityDescription):
    value_fn: Callable[[dict[str, Any]], str | None]
    set_fn: Callable[[EzvizRs2Coordinator, str], Awaitable[Any]]
    entity_category: EntityCategory | None = EntityCategory.CONFIG


TIMES: tuple[EzvizTimeDesc, ...] = (
    EzvizTimeDesc(
        key="dnd_start",
        name="Do Not Disturb Start",
        icon="mdi:weather-night",
        value_fn=lambda d: d.get("dnd_start"),
        set_fn=lambda c, v: c.server.set_dnd_start_time(v),
    ),
    EzvizTimeDesc(
        key="dnd_end",
        name="Do Not Disturb End",
        icon="mdi:weather-sunset-up",
        value_fn=lambda d: d.get("dnd_end"),
        set_fn=lambda c, v: c.server.set_dnd_end_time(v),
    ),
    EzvizTimeDesc(
        key="off_peak_start",
        name="Off-Peak Charging Start",
        icon="mdi:battery-clock-outline",
        value_fn=lambda d: d.get("off_peak_start"),
        set_fn=lambda c, v: c.server.set_off_peak_start_time(v),
    ),
    EzvizTimeDesc(
        key="off_peak_end",
        name="Off-Peak Charging End",
        icon="mdi:battery-clock",
        value_fn=lambda d: d.get("off_peak_end"),
        set_fn=lambda c, v: c.server.set_off_peak_end_time(v),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: EzvizRs2Coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([EzvizRs2Time(coordinator, desc) for desc in TIMES])

    known_plans: set[int] = set()

    def _sync_plans() -> None:
        new_entities: list[TimeEntity] = []
        for plan in diagnostics.read_clean_plans(coordinator.session.shadow):
            pid = int(plan["planID"])
            if pid not in known_plans:
                known_plans.add(pid)
                label = str(plan.get("name") or f"Schedule {pid + 1}").strip()
                new_entities.append(EzvizRs2ScheduleTime(coordinator, pid, label))
        if new_entities:
            async_add_entities(new_entities)

    coordinator.register_room_listener(_sync_plans)
    _sync_plans()


class EzvizRs2Time(EzvizRs2Entity, TimeEntity):
    entity_description: EzvizTimeDesc

    def __init__(self, coordinator: EzvizRs2Coordinator, desc: EzvizTimeDesc) -> None:
        super().__init__(coordinator, desc.key)
        self.entity_description = desc

    @property
    def native_value(self) -> time | None:
        return _parse_hhmm(self.entity_description.value_fn(self.coordinator.data or {}))

    async def async_set_value(self, value: time) -> None:
        try:
            await self.entity_description.set_fn(self.coordinator, value.strftime("%H:%M:00"))
        except MissingDeviceStateError as err:
            raise ServiceValidationError(str(err)) from err
        self.coordinator.async_set_updated_data(self.coordinator._snapshot())


class EzvizRs2ScheduleTime(EzvizRs2Entity, TimeEntity):
    _attr_icon = "mdi:clock-start"

    def __init__(self, coordinator: EzvizRs2Coordinator, plan_id: int, label: str) -> None:
        super().__init__(coordinator, f"schedule_{plan_id}_start")
        self._plan_id = plan_id
        self._attr_name = f"{label} Start Time"

    @property
    def native_value(self) -> time | None:
        for plan in diagnostics.read_clean_plans(self.coordinator.session.shadow):
            if int(plan["planID"]) == self._plan_id:
                return _parse_hhmm(plan.get("startTime"))
        return None

    async def async_set_value(self, value: time) -> None:
        await self.coordinator.server.set_clean_plan_start_time(
            self._plan_id, value.strftime("%H:%M:00")
        )
        self.coordinator.async_set_updated_data(self.coordinator._snapshot())
