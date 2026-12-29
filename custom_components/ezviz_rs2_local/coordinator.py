"""Coordinator managing the embedded local LBS+DAS server for one EZVIZ RS2."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import timedelta
from functools import partial
import logging
from typing import Any, Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import (
    CONF_CAMERA_PORT,
    CONF_CAMERA_SUB_STREAM,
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
from .protocol import diagnostics, map_render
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
        self._cached_map_layer: dict[str, Any] | None = None
        self._cached_grid: map_render.Grid | None = None
        self._cached_calibration_points: list[dict[str, dict[str, float]]] = []
        self._map_render_task: asyncio.Task[None] | None = None
        self._map_render_dirty: bool = False
        self._map_render_lock = asyncio.Lock()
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
        sub_stream = bool(
            self.entry.options.get(
                CONF_CAMERA_SUB_STREAM,
                self.entry.data.get(CONF_CAMERA_SUB_STREAM, False),
            )
        )
        return HcNetSdkCameraClient(
            host=ip,
            password=self._vcode,
            port=self._camera_port,
            sub_stream=sub_stream,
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
        try:
            await self.camera_server.start()
        except BaseException:
            await self.server.stop()
            raise
        if self.session.map_layer is not None:
            await self._async_refresh_map()
        self.async_set_updated_data(self._snapshot())

    async def async_stop(self) -> None:
        if self._map_render_task is not None and not self._map_render_task.done():
            self._map_render_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._map_render_task
        self._map_render_task = None
        await self.camera_server.stop()
        await self.server.stop()

    async def _async_refresh_map(self) -> None:
        async with self._map_render_lock:
            map_layer = self.session.map_layer
            region_layer = self.session.region_layer
            path_layer = self.session.path_layer
            if map_layer is None:
                self._cached_map_layer = None
                self._cached_grid = None
                self._cached_calibration_points = []
                self.map_png = None
                return
            if map_layer is not self._cached_map_layer:
                grid = await self.hass.async_add_executor_job(map_render.decode_grid, map_layer)
                self._cached_map_layer = map_layer
                self._cached_grid = grid
                self._cached_calibration_points = map_render.calibration_points(grid)
            if self._cached_grid is None:
                self.map_png = None
                return
            self.map_png = await self.hass.async_add_executor_job(
                partial(
                    map_render.render_map_png,
                    map_layer,
                    region_layer,
                    path_layer,
                    grid=self._cached_grid,
                )
            )

    async def _async_process_map_updates(self) -> None:
        while self._map_render_dirty:
            self._map_render_dirty = False
            await self._async_refresh_map()
            self._notify_rooms()
            self.async_set_updated_data(self._snapshot())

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

    def _on_robot_map_update(self, _session: DeviceSession) -> None:
        self._map_render_dirty = True
        if self._map_render_task is None or self._map_render_task.done():
            self._map_render_task = self.hass.async_create_task(
                self._async_process_map_updates()
            )

    def _snapshot(self) -> dict[str, Any]:
        s = self.session
        desc = s.shadow.get("InfoMgr/DeviceDescription") or {}
        basic = (desc.get("basic") or {}) if isinstance(desc, dict) else {}
        perm = (basic.get("permanent") or {}) if isinstance(basic, dict) else {}
        runtime = (basic.get("runtime") or {}) if isinstance(basic, dict) else {}
        bat = s.shadow.get("BatteryMgr/SurplusPower")
        if bat is None:
            bat = self.task_data.get("surplusPower")
        carpet = s.shadow.get("SweeperCleanTask/CarpetCleanCfg")
        carpet_d = carpet if isinstance(carpet, dict) else {}
        child_lock = s.shadow.get("SweeperBaseStationMgr/ChildLockSwitch")
        pet_mode = s.shadow.get("SweeperMgr/PetModeSwitch")
        _dnd_ident, dnd = diagnostics.read_dnd_block(s.shadow)
        valley = s.shadow.get("SweeperMgr/ValleyCharge")
        valley_d = valley if isinstance(valley, dict) else {}
        dust_cfg = s.shadow.get("SweeperCleanTask/DustCollectionCfg")
        dust_d = dust_cfg if isinstance(dust_cfg, dict) else {}
        sol_cfg = s.shadow.get("SweeperCleanTask/CleaningSolutionCfg")
        sol_d = sol_cfg if isinstance(sol_cfg, dict) else {}
        brush_cfg = s.shadow.get("SweeperCleanTask/RotatingBrushSelfCleanSwitch")
        brush_d = brush_cfg if isinstance(brush_cfg, dict) else {}
        dirt_cfg = s.shadow.get("SweeperMgr/SmartDirtDetectionCfg")
        dirt_d = dirt_cfg if isinstance(dirt_cfg, dict) else {}
        debris_cfg = s.shadow.get("SweeperCleanTask/ParticulateCleanEnhanceCfg")
        debris_d = debris_cfg if isinstance(debris_cfg, dict) else {}
        edge_cfg = s.shadow.get("SweeperCleanTask/EdgeDeepCleanCfg")
        edge_d = edge_cfg if isinstance(edge_cfg, dict) else {}
        wash_cfg = s.shadow.get("SweeperCleanTask/WashMopCfg")
        dry_cfg = s.shadow.get("SweeperCleanTask/DryMopDuration")
        vol = s.shadow.get("SoundSetting/PromptToneVolume")
        last_err = diagnostics.task_error_description(self.task_data)
        exc_info = (
            self.task_data.get("exceptionInfo")
            if isinstance(self.task_data.get("exceptionInfo"), dict)
            else {}
        )
        charge_info = (
            self.task_data.get("chargingTaskInfo")
            if isinstance(self.task_data.get("chargingTaskInfo"), dict)
            else {}
        )
        hist = s.last_clean_history if isinstance(s.last_clean_history, dict) else {}
        bat_runtime = runtime.get("bat") if isinstance(runtime.get("bat"), dict) else {}
        return {
            "connected": s.connected,
            "task": self.task_data,
            "battery": int(bat) if isinstance(bat, (int, float)) else None,
            "battery_cycles": bat_runtime.get("cycleCount"),
            "charging_status": charge_info.get("status"),
            "relocation_failures": self.task_data.get("relocationFailCount"),
            "clean_mode": self.task_data.get("cleanModeCfg")
            or s.shadow.get("SweeperCleanTask/SweepMopMode"),
            "wifi_signal": s.wifi_signal,
            "total_mop_washes": perm.get("totalWashMopCount"),
            "total_mop_loads": perm.get("totalLoadMopCount"),
            "total_mop_unloads": perm.get("totalUnloadMopCount"),
            "total_clean_time": perm.get("totalCleanTimeMin"),
            "total_clean_count": perm.get("totalCleanCount"),
            "emmc_life": runtime.get("emmcLife"),
            "uptime": runtime.get("uptime"),
            "last_error": last_err,
            "last_error_time": exc_info.get("datetime"),
            "last_clean_area": hist.get("cleanArea") or hist.get("area"),
            "last_clean_duration": hist.get("cleanTime")
            or hist.get("duration")
            or self.task_data.get("taskDuration"),
            "consumables": diagnostics.extract_consumables(s.shadow),
            "child_lock": bool(child_lock.get("enabled")) if isinstance(child_lock, dict) and "enabled" in child_lock else None,
            "pet_mode": bool(pet_mode.get("enabled")) if isinstance(pet_mode, dict) and "enabled" in pet_mode else None,
            "do_not_disturb": bool(dnd.get("enabled")) if "enabled" in dnd else None,
            "dnd_start": dnd.get("startTime"),
            "dnd_end": dnd.get("endTime"),
            "dnd_resume": bool(dnd.get("cleanContinue")) if "cleanContinue" in dnd else None,
            "off_peak_charging": bool(valley_d.get("enabled")) if "enabled" in valley_d else None,
            "off_peak_start": valley_d.get("startTime"),
            "off_peak_end": valley_d.get("endTime"),
            "carpet_detection": bool(carpet_d.get("detection")) if "detection" in carpet_d else None,
            "carpet_boost": bool(carpet_d.get("turboClean")) if "turboClean" in carpet_d else None,
            "carpet_extra_clean": bool(carpet_d.get("additionalClean")) if "additionalClean" in carpet_d else None,
            "carpet_cross_when_blocked": (
                bool(carpet_d.get("allowPassageWhenObstructed"))
                if "allowPassageWhenObstructed" in carpet_d
                else None
            ),
            "smart_dirt_detection": bool(dirt_d.get("enabled")) if "enabled" in dirt_d else None,
            "debris_boost": bool(debris_d.get("enabled")) if "enabled" in debris_d else None,
            "deep_edge_cleaning": bool(edge_d.get("enabled")) if "enabled" in edge_d else None,
            "auto_dust_collection": bool(dust_d.get("enabled")) if "enabled" in dust_d else None,
            "dust_collection_frequency": dust_d.get("frequencyAfterClean"),
            "auto_cleaning_solution": bool(sol_d.get("enabled")) if "enabled" in sol_d else None,
            "brush_self_clean": bool(brush_d.get("enabled")) if "enabled" in brush_d else None,
            "room_settings": s.shadow.get("SweeperMapMgr/CleanConfigType"),
            "mop_wash_trigger": wash_cfg.get("type") if isinstance(wash_cfg, dict) else None,
            "voice_volume": int(vol) if isinstance(vol, (int, float)) else None,
            "cleaning_passes": s.shadow.get("SweeperMapMgr/CleanTimes"),
            "mop_wash_interval": wash_cfg.get("interval") if isinstance(wash_cfg, dict) else None,
            "mop_drying_time": dry_cfg.get("duration") if isinstance(dry_cfg, dict) else None,
            "rooms": s.room_list(),
            "map_id": s.current_map_id(),
            "calibration_points": self._cached_calibration_points,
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
