"""Switch platform for EZVIZ RS2 Local settings."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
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
    EzvizSwitchDesc(
        key="dnd_resume",
        name="Do Not Disturb Resume Cleaning",
        icon="mdi:play-pause",
        value_fn=lambda d: d.get("dnd_resume"),
        set_fn=lambda c, v: c.server.set_dnd_resume(v),
    ),
    EzvizSwitchDesc(
        key="off_peak_charging",
        name="Off-Peak Charging",
        icon="mdi:battery-clock-outline",
        value_fn=lambda d: d.get("off_peak_charging"),
        set_fn=lambda c, v: c.server.set_off_peak_charging(v),
    ),
    EzvizSwitchDesc(
        key="carpet_extra_clean",
        name="Carpet Extra Clean",
        icon="mdi:repeat-once",
        value_fn=lambda d: d.get("carpet_extra_clean"),
        set_fn=lambda c, v: c.server.set_carpet_extra_clean(v),
    ),
    EzvizSwitchDesc(
        key="carpet_cross_when_blocked",
        name="Cross Carpet When Blocked",
        icon="mdi:debug-step-over",
        value_fn=lambda d: d.get("carpet_cross_when_blocked"),
        set_fn=lambda c, v: c.server.set_carpet_cross_when_blocked(v),
    ),
    EzvizSwitchDesc(
        key="smart_dirt_detection",
        name="Smart Dirt Detection",
        icon="mdi:magnify-scan",
        value_fn=lambda d: d.get("smart_dirt_detection"),
        set_fn=lambda c, v: c.server.set_smart_dirt_detection(v),
    ),
    EzvizSwitchDesc(
        key="debris_boost",
        name="Debris Boost",
        icon="mdi:grain",
        value_fn=lambda d: d.get("debris_boost"),
        set_fn=lambda c, v: c.server.set_debris_boost(v),
    ),
    EzvizSwitchDesc(
        key="deep_edge_cleaning",
        name="Deep Edge Cleaning",
        icon="mdi:border-outside",
        value_fn=lambda d: d.get("deep_edge_cleaning"),
        set_fn=lambda c, v: c.server.set_deep_edge_cleaning(v),
    ),
    EzvizSwitchDesc(
        key="auto_dust_collection",
        name="Automatic Dust Collection",
        icon="mdi:delete-sweep-outline",
        value_fn=lambda d: d.get("auto_dust_collection"),
        set_fn=lambda c, v: c.server.set_auto_dust_collection(v),
    ),
    EzvizSwitchDesc(
        key="auto_cleaning_solution",
        name="Automatic Cleaning Solution",
        icon="mdi:bottle-tonic-outline",
        value_fn=lambda d: d.get("auto_cleaning_solution"),
        set_fn=lambda c, v: c.server.set_auto_cleaning_solution(v),
    ),
    EzvizSwitchDesc(
        key="brush_self_clean",
        name="Rotating Brush Self-Clean",
        icon="mdi:brush-outline",
        value_fn=lambda d: d.get("brush_self_clean"),
        set_fn=lambda c, v: c.server.set_brush_self_clean(v),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: EzvizRs2Coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([EzvizRs2Switch(coordinator, desc) for desc in SWITCHES])

    known_plans: set[int] = set()

    def _sync_plans() -> None:
        new_entities: list[SwitchEntity] = []
        for plan in diagnostics.read_clean_plans(coordinator.session.shadow):
            pid = int(plan["planID"])
            if pid not in known_plans:
                known_plans.add(pid)
                label = str(plan.get("name") or f"Schedule {pid + 1}").strip()
                new_entities.append(EzvizRs2ScheduleSwitch(coordinator, pid, label))
        if new_entities:
            async_add_entities(new_entities)

    coordinator.register_room_listener(_sync_plans)
    _sync_plans()


class EzvizRs2Switch(EzvizRs2Entity, SwitchEntity):
    entity_description: EzvizSwitchDesc

    def __init__(self, coordinator: EzvizRs2Coordinator, desc: EzvizSwitchDesc) -> None:
        super().__init__(coordinator, desc.key)
        self.entity_description = desc

    @property
    def is_on(self) -> bool | None:
        return self.entity_description.value_fn(self.coordinator.data or {})

    async def async_turn_on(self, **kwargs: Any) -> None:
        try:
            await self.entity_description.set_fn(self.coordinator, True)
        except MissingDeviceStateError as err:
            raise ServiceValidationError(str(err)) from err
        self.coordinator.async_set_updated_data(self.coordinator._snapshot())

    async def async_turn_off(self, **kwargs: Any) -> None:
        try:
            await self.entity_description.set_fn(self.coordinator, False)
        except MissingDeviceStateError as err:
            raise ServiceValidationError(str(err)) from err
        self.coordinator.async_set_updated_data(self.coordinator._snapshot())


class EzvizRs2ScheduleSwitch(EzvizRs2Entity, SwitchEntity):
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coordinator: EzvizRs2Coordinator, plan_id: int, label: str) -> None:
        super().__init__(coordinator, f"schedule_{plan_id}")
        self._plan_id = plan_id
        self._attr_name = f"Schedule {label}"

    @property
    def is_on(self) -> bool | None:
        for plan in diagnostics.read_clean_plans(self.coordinator.session.shadow):
            if int(plan["planID"]) == self._plan_id:
                val = plan.get("enabled")
                return bool(val) if isinstance(val, bool) else None
        return None

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.server.set_clean_plan_enabled(self._plan_id, True)
        self.coordinator.async_set_updated_data(self.coordinator._snapshot())

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.server.set_clean_plan_enabled(self._plan_id, False)
        self.coordinator.async_set_updated_data(self.coordinator._snapshot())
