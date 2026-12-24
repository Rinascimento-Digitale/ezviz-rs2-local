"""Camera entities for EZVIZ RS2 Local (live PNG map + front HCNetSDK camera)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.camera import Camera, CameraEntityFeature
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
    async_add_entities(
        [
            EzvizRs2MapCamera(coordinator),
            EzvizRs2FrontCamera(coordinator),
        ]
    )


class EzvizRs2MapCamera(EzvizRs2Entity, Camera):
    """Renders the robot's live occupancy map, rooms, and path as PNG."""

    _attr_name = "Live Map"
    _attr_content_type = "image/png"

    def __init__(self, coordinator: EzvizRs2Coordinator) -> None:
        EzvizRs2Entity.__init__(self, coordinator, "live_map")
        Camera.__init__(self)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data or {}
        return {
            "map_id": data.get("map_id"),
            "rooms": data.get("rooms"),
            "calibration_points": data.get("calibration_points"),
        }

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        return self.coordinator.map_png


class EzvizRs2FrontCamera(EzvizRs2Entity, Camera):
    """Streams live video and snapshots from the robot's front camera via TCP 8000."""

    _attr_name = "Front Camera"
    _attr_content_type = "image/jpeg"
    _attr_supported_features = CameraEntityFeature.STREAM

    def __init__(self, coordinator: EzvizRs2Coordinator) -> None:
        EzvizRs2Entity.__init__(self, coordinator, "front_camera")
        Camera.__init__(self)

    @property
    def available(self) -> bool:
        return bool(self.coordinator.robot_ip)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "robot_ip": self.coordinator.robot_ip,
        }

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        return await self.coordinator.async_get_camera_snapshot()

    async def stream_source(self) -> str | None:
        return self.coordinator.camera_stream_url
