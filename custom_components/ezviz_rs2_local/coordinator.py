"""Coordinator managing the embedded local LBS+DAS server for one EZVIZ RS2."""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any, Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import (
    CONF_CAMERA_PORT,
    CONF_DAS_HOST,
    CONF_DAS_PORT,
    CONF_LBS_PORT,
    CONF_POLL_INTERVAL,
    CONF_ROBOT_IP,
    CONF_SERIAL,
    CONF_VCODE,
    DEFAULT_CAMERA_PORT,
    DEFAULT_DAS_PORT,
    DEFAULT_LBS_PORT,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
)
from .protocol import map_render
from .protocol.camera_stream import HcNetSdkCameraClient, LocalCameraHttpServer
from .protocol.server import DeviceSession, LocalEzvizServer

_LOGGER = logging.getLogger(__name__)


class EzvizRs2Coordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Runs LocalEzvizServer inside HA's event loop and exposes live robot state."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.entry = entry
        self.serial: str = entry.data[CONF_SERIAL]
        poll = int(
            entry.options.get(
                CONF_POLL_INTERVAL,
                entry.data.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL),
            )
        )
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{self.serial}",
            update_interval=timedelta(seconds=poll),
        )
        state_path = hass.config.path(".storage", f"{DOMAIN}_{self.serial}.json")
        self.server = LocalEzvizServer(
            serial=self.serial,
            vcode=entry.data[CONF_VCODE],
            das_host=entry.data[CONF_DAS_HOST],
            lbs_port=int(entry.data.get(CONF_LBS_PORT, DEFAULT_LBS_PORT)),
            das_port=int(entry.data.get(CONF_DAS_PORT, DEFAULT_DAS_PORT)),
            api_port=None,
            state_file=state_path,
            on_connect=self._on_robot_connect,
            on_shadow=self._on_robot_shadow,
            on_map_update=self._on_robot_map_update,
        )
        self.task_data: dict[str, Any] = {}
        self.map_png: bytes | None = None
        self._room_listeners: list[Callable[[], None]] = []
        self._vcode: str = entry.data[CONF_VCODE]
        self._camera_port: int = int(
            entry.options.get(
                CONF_CAMERA_PORT,
                entry.data.get(CONF_CAMERA_PORT, DEFAULT_CAMERA_PORT),
            )
        )
        self.camera_server = LocalCameraHttpServer(self._get_camera_client)

    @property
    def robot_ip(self) -> str | None:
        override = str(
            self.entry.options.get(CONF_ROBOT_IP)
            or self.entry.data.get(CONF_ROBOT_IP)
            or ""
        ).strip()
        return override or self.session.robot_ip

    @property
    def camera_stream_url(self) -> str | None:
        if not self.robot_ip:
            return None
        return self.camera_server.stream_url

    def _get_camera_client(self) -> HcNetSdkCameraClient | None:
        ip = self.robot_ip
        if not ip:
            return None
        return HcNetSdkCameraClient(
            host=ip,
            password=self._vcode,
            port=self._camera_port,
        )

    async def async_get_camera_snapshot(self) -> bytes | None:
        try:
            return await self.camera_server.get_snapshot(max_age=5.0)
        except Exception as err:
            _LOGGER.debug("Front camera snapshot failed for %s: %s", self.serial, err)
            return None

    @property
    def session(self) -> DeviceSession:
        return self.server.session

    async def async_start(self) -> None:
        await self.server.start()
        await self.camera_server.start()
        if self.session.map_layer is not None:
            self.map_png = map_render.render_map_png(
                self.session.map_layer,
                self.session.region_layer,
                self.session.path_layer,
            )
        self.async_set_updated_data(self._snapshot())

    async def async_stop(self) -> None:
        await self.camera_server.stop()
        await self.server.stop()

    def register_room_listener(self, cb: Callable[[], None]) -> None:
        self._room_listeners.append(cb)

    def _notify_rooms(self) -> None:
        for cb in list(self._room_listeners):
            cb()

    def _on_robot_connect(self, _session: DeviceSession, _will: dict[str, Any]) -> None:
        self.hass.async_create_task(self.async_request_refresh())

    def _on_robot_shadow(
        self, _session: DeviceSession, _domain: str, _identifier: str, _value: Any
    ) -> None:
        self._notify_rooms()
        self.async_set_updated_data(self._snapshot())

    def _on_robot_map_update(self, session: DeviceSession) -> None:
        self.map_png = map_render.render_map_png(
            session.map_layer,
            session.region_layer,
            session.path_layer,
        )
        self._notify_rooms()
        self.async_set_updated_data(self._snapshot())

    def _snapshot(self) -> dict[str, Any]:
        s = self.session
        desc = s.shadow.get("InfoMgr/DeviceDescription") or {}
        basic = (desc.get("basic") or {}) if isinstance(desc, dict) else {}
        perm = (basic.get("permanent") or {}) if isinstance(basic, dict) else {}
        runtime = (basic.get("runtime") or {}) if isinstance(basic, dict) else {}
        grid = map_render.decode_grid(s.map_layer)
        return {
            "connected": s.connected,
            "task": self.task_data,
            "clean_mode": self.task_data.get("cleanModeCfg")
            or s.shadow.get("SweeperCleanTask/SweepMopMode"),
            "wifi_signal": s.wifi_signal,
            "total_mop_washes": perm.get("totalWashMopCount"),
            "emmc_life": runtime.get("emmcLife"),
            "uptime": runtime.get("uptime"),
            "rooms": s.room_list(),
            "map_id": s.current_map_id(),
            "calibration_points": map_render.calibration_points(grid),
            "sw_version": str(s.will_info.get("FirmwareVersion", "")),
        }

    async def _async_update_data(self) -> dict[str, Any]:
        if self.session.connected:
            try:
                rsp = await self.server.call_service(
                    "SweeperTaskMgr", "QueryCurrentTask", {}, timeout=8.0
                )
                if isinstance(rsp, dict) and isinstance(rsp.get("data"), dict):
                    self.task_data = rsp["data"]
                    self.session.last_task = self.task_data
            except Exception as err:
                _LOGGER.debug("QueryCurrentTask failed for %s: %s", self.serial, err)
        return self._snapshot()
