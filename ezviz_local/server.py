"""Local EZVIZ LBS + DAS/MQTT server for the RS2 robot vacuum (zero cloud).

Runs:
  - LBS on TCP --lbs-port (default 8666): ECDH auth + fast refresh + DAS redirect
  - DAS on TCP --das-port (default 8820): encrypted MQTT 3.1.1 broker
  - Optional local HTTP control API on 127.0.0.1:--api-port (default 8667)

Example:
  PYTHONPATH=. python3 -m ezviz_local.server \
      --serial <SERIAL> --vcode <VCODE> \
      --das-host <LAN_IP> --lbs-port 8666 --das-port 8820 --api-port 8667
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass, field
import json
import logging
import os
import re
import time
from typing import Any, Callable
import zlib

from . import crypto, diagnostics, map_render, protocol as proto
from .framing import Frame

_LOGGER = logging.getLogger(__name__)

MAX_FRAME = 524288
_SIGNAL_RE = re.compile(r'Signal="(-?\d+)"')


class MissingDeviceStateError(ValueError):
    """Raised when a partial setting write requires unreported robot state."""


async def read_frame(reader: asyncio.StreamReader) -> Frame:
    head = (await reader.readexactly(1))[0]
    cmd = head >> 4
    flags = head & 0x0F
    length = 0
    for idx in range(4):
        b = (await reader.readexactly(1))[0]
        length |= (b & 0x7F) << (7 * idx)
        if not (b & 0x80):
            break
    else:
        raise ValueError("Malformed varint length")
    if length > MAX_FRAME:
        raise ValueError(f"Frame too large: {length}")
    body = await reader.readexactly(length) if length else b""
    return Frame(command=cmd, flags=flags, body=body)


@dataclass
class DeviceSession:
    serial: str
    vcode: str
    ecdh_key: bytes = field(init=False)
    master_key: bytes | None = None
    device_id: bytes | None = None
    session_key: bytes | None = None
    das_writer: asyncio.StreamWriter | None = None
    seq: int = 1000
    connected: bool = False
    will_info: dict[str, Any] = field(default_factory=dict)
    shadow: dict[str, Any] = field(default_factory=dict)  # "domain/identifier" -> value
    last_task: dict[str, Any] = field(default_factory=dict)
    map_layer: dict[str, Any] | None = None
    region_layer: dict[str, Any] | None = None
    path_layer: dict[str, Any] | None = None
    wifi_signal: int | None = None
    robot_ip: str | None = None
    last_clean_history: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.ecdh_key = crypto.ecdh_sharekey(self.vcode, self.serial)

    def next_seq(self) -> int:
        self.seq += 1
        return self.seq

    def current_map_id(self) -> int:
        for src in (self.last_task, self.map_layer or {}, self.region_layer or {}):
            mid = src.get("currentMapID") or src.get("mapID")
            if isinstance(mid, int):
                return mid
        return 1

    def room_list(self) -> list[dict[str, Any]]:
        rooms = map_render.decode_rooms(self.region_layer)
        if rooms:
            return [{"room_id": r.room_id, "name": r.name} for r in sorted(rooms.values(), key=lambda x: x.room_id)]
        cfg = self.shadow.get("SweeperMapMgr/RoomCustomCleanCfg")
        if isinstance(cfg, list):
            for entry in cfg:
                if isinstance(entry, dict) and isinstance(entry.get("room"), list):
                    return [
                        {"room_id": int(r["roomID"]), "name": f"Room {r['roomID']}"}
                        for r in entry["room"]
                        if isinstance(r, dict) and "roomID" in r
                    ]
        return []


class LocalEzvizServer:
    def __init__(
        self,
        serial: str,
        vcode: str,
        *,
        das_host: str,
        bind_host: str = "0.0.0.0",
        lbs_port: int = 8666,
        das_port: int = 8820,
        api_port: int | None = 8667,
        state_file: str | None = None,
        on_publish: Callable[[DeviceSession, proto.DasPublish], None] | None = None,
        on_connect: Callable[[DeviceSession, dict[str, Any]], None] | None = None,
        on_shadow: Callable[[DeviceSession, str, str, Any], None] | None = None,
        on_map_update: Callable[[DeviceSession], None] | None = None,
    ) -> None:
        self.session = DeviceSession(serial=serial, vcode=vcode)
        self.das_host = das_host
        self.bind_host = bind_host
        self.lbs_port = lbs_port
        self.das_port = das_port
        self.api_port = api_port
        self.state_file = state_file
        self.on_publish = on_publish
        self.on_connect = on_connect
        self.on_shadow = on_shadow
        self.on_map_update = on_map_update
        self._servers: list[asyncio.Server] = []
        self._active_tasks: set[asyncio.Task[Any]] = set()
        self._active_writers: set[asyncio.StreamWriter] = set()
        self._pending: dict[tuple[str, int | None], asyncio.Future[Any]] = {}
        self._seen_1002_count = 0
        self._save_lock = asyncio.Lock()

    def _read_state_sync(self) -> dict[str, Any] | None:
        if not self.state_file or not os.path.exists(self.state_file):
            return None
        with open(self.state_file, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None

    async def async_load_state(self) -> None:
        if not self.state_file:
            return
        try:
            data = await asyncio.to_thread(self._read_state_sync)
            if not data:
                return
            if isinstance(data.get("map_layer"), dict):
                self.session.map_layer = data["map_layer"]
            if isinstance(data.get("region_layer"), dict):
                self.session.region_layer = data["region_layer"]
            if isinstance(data.get("path_layer"), dict):
                self.session.path_layer = data["path_layer"]
            if isinstance(data.get("shadow"), dict):
                self.session.shadow.update(data["shadow"])
            if isinstance(data.get("robot_ip"), str) and data["robot_ip"]:
                self.session.robot_ip = data["robot_ip"]
            if isinstance(data.get("last_clean_history"), dict):
                self.session.last_clean_history = data["last_clean_history"]
            _LOGGER.debug(
                "Loaded cached state from %s (has_map=%s, rooms=%d)",
                self.state_file,
                self.session.map_layer is not None,
                len(self.session.room_list()),
            )
        except Exception as exc:
            _LOGGER.warning("Failed to load state from %s: %s", self.state_file, exc)

    def _write_state_sync(self, payload_json: str) -> None:
        assert self.state_file is not None
        os.makedirs(os.path.dirname(os.path.abspath(self.state_file)), exist_ok=True)
        tmp = self.state_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(payload_json)
        os.replace(tmp, self.state_file)

    async def _async_save_state(self) -> None:
        if not self.state_file:
            return
        try:
            async with self._save_lock:
                payload_json = json.dumps(
                    {
                        "map_layer": self.session.map_layer,
                        "region_layer": self.session.region_layer,
                        "path_layer": self.session.path_layer,
                        "shadow": self.session.shadow,
                        "robot_ip": self.session.robot_ip,
                        "last_clean_history": self.session.last_clean_history,
                    },
                    ensure_ascii=False,
                )
                await asyncio.to_thread(self._write_state_sync, payload_json)
        except Exception as exc:
            _LOGGER.warning("Failed to save state to %s: %s", self.state_file, exc)

    @property
    def iot_prefix(self) -> str:
        return f"/iot/{self.session.serial}/global/0-SweepingRobot"

    async def start(self) -> None:
        await self.async_load_state()
        servers: list[asyncio.Server] = []
        try:
            servers.append(
                await asyncio.start_server(self._handle_lbs, self.bind_host, self.lbs_port)
            )
            servers.append(
                await asyncio.start_server(self._handle_das, self.bind_host, self.das_port)
            )
            if self.api_port:
                servers.append(
                    await asyncio.start_server(self._handle_http, "127.0.0.1", self.api_port)
                )
        except BaseException:
            for srv in servers:
                srv.close()
            for srv in servers:
                try:
                    await asyncio.wait_for(srv.wait_closed(), timeout=3.0)
                except Exception:
                    pass
            raise
        self._servers = servers
        _LOGGER.info(
            "LBS listening on %s:%d, DAS on %s:%d (redirect -> %s:%d), API on 127.0.0.1:%s for serial=%s",
            self.bind_host,
            self.lbs_port,
            self.bind_host,
            self.das_port,
            self.das_host,
            self.das_port,
            self.api_port,
            self.session.serial,
        )

    async def stop(self) -> None:
        servers = list(self._servers)
        self._servers.clear()
        for srv in servers:
            srv.close()
        for w in list(self._active_writers):
            try:
                w.close()
            except Exception:
                pass
        if self.session.das_writer is not None:
            try:
                self.session.das_writer.close()
            except Exception:
                pass
            self.session.das_writer = None
        self.session.connected = False
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.cancel()
        self._pending.clear()
        tasks = list(self._active_tasks)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for srv in servers:
            try:
                await asyncio.wait_for(srv.wait_closed(), timeout=3.0)
            except Exception:
                pass

    async def send_publish(
        self, topic: str, body: str | bytes, *, version: str = "1.7", qos: int = 0, seq: int | None = None
    ) -> int:
        s = self.session
        if not s.das_writer or not s.session_key:
            raise RuntimeError("Robot is not connected to DAS")
        seq = seq if seq is not None else s.next_seq()
        frame = proto.encode_das_publish(topic, s.session_key, seq, body, version=version, qos=qos)
        s.das_writer.write(frame)
        await s.das_writer.drain()
        body_preview = body if isinstance(body, str) else body.hex()
        _LOGGER.debug("DAS -> robot topic=%s seq=%s body=%s", topic, seq, body_preview[:240])
        return seq

    async def call_service(
        self, domain: str, identifier: str, payload: Any = None, *, timeout: float = 10.0
    ) -> dict[str, Any]:
        """Call an RS2 IoT service and await its operate_reply."""
        topic = f"{self.iot_prefix}/model/service/operate/{domain}/{identifier}"
        reply_topic = f"{self.iot_prefix}/model/service/operate_reply/{domain}/{identifier}"
        envelope = {"method": "operate", "data": {} if payload is None else payload}
        body = json.dumps(envelope, separators=(",", ":"))
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        seq = self.session.next_seq()
        key = (reply_topic, seq)
        self._pending[key] = fut
        try:
            await self.send_publish(topic, body, seq=seq)
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(key, None)

    async def set_shadow(
        self, domain: str, identifier: str, value: Any, *, timeout: float = 10.0
    ) -> dict[str, Any]:
        """Write an RS2 IoT shadow property and await set_reply."""
        topic = f"{self.iot_prefix}/basic/shadow/set"
        reply_topic = f"{self.iot_prefix}/basic/shadow/set_reply"
        body = json.dumps(
            {"state": {"desired": {"domain": domain, "identifier": identifier, "value": value}}},
            separators=(",", ":"),
        )
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        seq = self.session.next_seq()
        key = (reply_topic, seq)
        self._pending[key] = fut
        try:
            await self.send_publish(topic, body, seq=seq)
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(key, None)

    async def clean_rooms(
        self, room_ids: list[int], *, map_id: int | None = None, timeout: float = 10.0
    ) -> dict[str, Any]:
        """Start cleaning one or more specific rooms."""
        if not room_ids:
            raise ValueError("room_ids must not be empty")
        payload = {
            "mapID": int(map_id if map_id is not None else self.session.current_map_id()),
            "region": [{"regionType": "room", "roomID": int(rid)} for rid in room_ids],
        }
        return await self.call_service("SweeperCleanTask", "StartRegionClean", payload, timeout=timeout)

    async def clean_zones(
        self,
        zones: list[tuple[int, int, int, int]],
        *,
        map_id: int | None = None,
        fan_mode: str = "normal",
        water_quantity: str = "middle",
        clean_times: int = 1,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Start cleaning rectangular zones in map-grid coordinates."""
        if not zones:
            raise ValueError("zones must not be empty")
        norm = []
        for z in zones[:10]:
            x1, y1, x2, y2 = (round(float(v)) for v in z)
            left, right = sorted((x1, x2))
            top, bottom = sorted((y1, y2))
            if left == right or top == bottom:
                raise ValueError(f"Degenerate zone: {z}")
            norm.append(
                {
                    "areaType": "rectangle",
                    "area": {"ltx": left, "lty": top, "rbx": right, "rby": bottom},
                    "fanMode": fan_mode,
                    "waterQuantity": water_quantity,
                    "cleanTimes": int(clean_times),
                }
            )
        payload = {
            "mapID": int(map_id if map_id is not None else self.session.current_map_id()),
            "tempRegion": norm,
        }
        return await self.call_service("SweeperCleanTask", "StartTempRegionClean", payload, timeout=timeout)

    async def clean_spot(
        self,
        point_x: int,
        point_y: int,
        *,
        radius: int = 15,
        map_id: int | None = None,
        fan_mode: str = "normal",
        water_quantity: str = "middle",
        clean_times: int = 1,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Start spot cleaning a square centered on ``(point_x, point_y)``."""
        r = max(5, int(radius))
        zone = (int(point_x) - r, int(point_y) - r, int(point_x) + r, int(point_y) + r)
        return await self.clean_zones(
            [zone],
            map_id=map_id,
            fan_mode=fan_mode,
            water_quantity=water_quantity,
            clean_times=clean_times,
            timeout=timeout,
        )

    async def wash_mop(self, action: str = "start", *, timeout: float = 10.0) -> dict[str, Any]:
        """Start or stop base-station mop washing (``SweeperBaseStationMgr/CleanMop``)."""
        if action not in ("start", "stop"):
            raise ValueError(f"Invalid wash_mop action: {action}")
        return await self.call_service("SweeperBaseStationMgr", "CleanMop", {"action": action}, timeout=timeout)

    async def dry_mop(self, action: str = "start", *, timeout: float = 10.0) -> dict[str, Any]:
        """Start or stop base-station mop drying (``SweeperBaseStationMgr/DryMop``)."""
        if action not in ("start", "stop"):
            raise ValueError(f"Invalid dry_mop action: {action}")
        return await self.call_service("SweeperBaseStationMgr", "DryMop", {"action": action}, timeout=timeout)

    async def set_clean_times(
        self, clean_times: int, *, map_id: int | None = None, timeout: float = 10.0
    ) -> dict[str, Any]:
        """Set whole-home cleaning passes (1-3) for the active map."""
        times = max(1, min(3, int(clean_times)))
        mid = int(map_id if map_id is not None else self.session.current_map_id())
        rsp = await self.call_service(
            "SweeperMapMgr",
            "SetCleanTimesOfStdClean",
            {"mapID": mid, "cleanTimes": times},
            timeout=timeout,
        )
        self.session.shadow["SweeperMapMgr/CleanTimes"] = times
        await self._async_save_state()
        return rsp

    async def update_shadow_dict(
        self, domain: str, identifier: str, updates: dict[str, Any], *, timeout: float = 10.0
    ) -> dict[str, Any]:
        """Merge ``updates`` into an existing shadow dict and write it to the robot."""
        key = f"{domain}/{identifier}"
        cur = self.session.shadow.get(key)
        merged = dict(cur) if isinstance(cur, dict) else {}
        merged.update(updates)
        rsp = await self.set_shadow(domain, identifier, merged, timeout=timeout)
        self.session.shadow[key] = merged
        await self._async_save_state()
        return rsp

    async def set_child_lock(self, enabled: bool) -> dict[str, Any]:
        return await self.update_shadow_dict("SweeperBaseStationMgr", "ChildLockSwitch", {"enabled": bool(enabled)})

    async def set_pet_mode(self, enabled: bool) -> dict[str, Any]:
        return await self.update_shadow_dict("SweeperMgr", "PetModeSwitch", {"enabled": bool(enabled)})

    async def set_do_not_disturb(self, enabled: bool) -> dict[str, Any]:
        return await self.set_dnd_window(enabled=bool(enabled))

    async def set_dnd_start_time(self, start_time: str) -> dict[str, Any]:
        return await self.set_dnd_window(start_time=start_time)

    async def set_dnd_end_time(self, end_time: str) -> dict[str, Any]:
        return await self.set_dnd_window(end_time=end_time)

    async def set_dnd_resume(self, enabled: bool) -> dict[str, Any]:
        return await self.set_dnd_window(clean_continue=bool(enabled))

    async def set_dnd_window(
        self,
        *,
        enabled: bool | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        clean_continue: bool | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Update Do Not Disturb settings (enabled, startTime, endTime, cleanContinue)."""
        if not any(
            isinstance(self.session.shadow.get(f"SweeperMgr/{k}"), dict)
            for k in ("RestPlan", "RestMode", "DayNightRestMode")
        ):
            raise MissingDeviceStateError(
                "Cannot update Do Not Disturb before the robot reports its current state"
            )
        ident, cur = diagnostics.read_dnd_block(self.session.shadow)
        resolved_enabled = bool(enabled) if enabled is not None else cur.get("enabled")
        resolved_start = (
            diagnostics.normalize_hhmmss(start_time)
            if start_time is not None
            else cur.get("startTime")
        )
        resolved_end = (
            diagnostics.normalize_hhmmss(end_time)
            if end_time is not None
            else cur.get("endTime")
        )
        missing: list[str] = []
        if not isinstance(resolved_enabled, bool):
            missing.append("enabled")
        if not isinstance(resolved_start, str) or not resolved_start:
            missing.append("startTime")
        if not isinstance(resolved_end, str) or not resolved_end:
            missing.append("endTime")
        if missing:
            raise MissingDeviceStateError(
                "Cannot update Do Not Disturb before the robot reports its current state "
                f"(missing: {', '.join(missing)})"
            )

        entry: dict[str, Any] = {
            "enabled": resolved_enabled,
            "startTime": resolved_start,
            "endTime": resolved_end,
        }
        if clean_continue is not None:
            entry["cleanContinue"] = bool(clean_continue)
        elif "cleanContinue" in cur:
            entry["cleanContinue"] = bool(cur["cleanContinue"])
        elif ident == "RestPlan":
            raise MissingDeviceStateError(
                "Cannot update Do Not Disturb before the robot reports its current state "
                "(missing: cleanContinue)"
            )
        if ident == "RestPlan":
            if "ID" not in cur:
                raise MissingDeviceStateError(
                    "Cannot update Do Not Disturb before the robot reports its current state "
                    "(missing: ID)"
                )
            entry["ID"] = int(cur["ID"])

        payload: dict[str, Any] = {"plan": [entry]} if ident == "RestPlan" else entry
        rsp = await self.set_shadow("SweeperMgr", ident, payload, timeout=timeout)
        self.session.shadow[f"SweeperMgr/{ident}"] = payload
        await self._async_save_state()
        return rsp

    async def set_off_peak_charging(self, enabled: bool) -> dict[str, Any]:
        return await self.set_off_peak_window(enabled=bool(enabled))

    async def set_off_peak_start_time(self, start_time: str) -> dict[str, Any]:
        return await self.set_off_peak_window(start_time=start_time)

    async def set_off_peak_end_time(self, end_time: str) -> dict[str, Any]:
        return await self.set_off_peak_window(end_time=end_time)

    async def set_off_peak_window(
        self,
        *,
        enabled: bool | None = None,
        start_time: str | None = None,
        end_time: str | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Update off-peak charging window (``SweeperMgr/ValleyCharge``)."""
        cur = self.session.shadow.get("SweeperMgr/ValleyCharge")
        merged: dict[str, Any] = dict(cur) if isinstance(cur, dict) else {}
        if enabled is not None:
            merged["enabled"] = bool(enabled)
        if start_time is not None:
            merged["startTime"] = diagnostics.normalize_hhmmss(start_time)
        if end_time is not None:
            merged["endTime"] = diagnostics.normalize_hhmmss(end_time)
        missing: list[str] = []
        if not isinstance(merged.get("enabled"), bool):
            missing.append("enabled")
        if not isinstance(merged.get("startTime"), str) or not merged.get("startTime"):
            missing.append("startTime")
        if not isinstance(merged.get("endTime"), str) or not merged.get("endTime"):
            missing.append("endTime")
        if missing:
            raise MissingDeviceStateError(
                "Cannot update Off-Peak Charging before the robot reports its current state "
                f"(missing: {', '.join(missing)})"
            )
        rsp = await self.set_shadow("SweeperMgr", "ValleyCharge", merged, timeout=timeout)
        self.session.shadow["SweeperMgr/ValleyCharge"] = merged
        await self._async_save_state()
        return rsp

    async def set_carpet_detection(self, enabled: bool) -> dict[str, Any]:
        return await self.update_shadow_dict("SweeperCleanTask", "CarpetCleanCfg", {"detection": bool(enabled)})

    async def set_carpet_boost(self, enabled: bool) -> dict[str, Any]:
        return await self.update_shadow_dict("SweeperCleanTask", "CarpetCleanCfg", {"turboClean": bool(enabled)})

    async def set_carpet_extra_clean(self, enabled: bool) -> dict[str, Any]:
        return await self.update_shadow_dict("SweeperCleanTask", "CarpetCleanCfg", {"additionalClean": bool(enabled)})

    async def set_carpet_cross_when_blocked(self, enabled: bool) -> dict[str, Any]:
        return await self.update_shadow_dict(
            "SweeperCleanTask", "CarpetCleanCfg", {"allowPassageWhenObstructed": bool(enabled)}
        )

    async def set_smart_dirt_detection(self, enabled: bool) -> dict[str, Any]:
        return await self.update_shadow_dict("SweeperMgr", "SmartDirtDetectionCfg", {"enabled": bool(enabled)})

    async def set_debris_boost(self, enabled: bool) -> dict[str, Any]:
        return await self.update_shadow_dict(
            "SweeperCleanTask", "ParticulateCleanEnhanceCfg", {"enabled": bool(enabled)}
        )

    async def set_deep_edge_cleaning(self, enabled: bool) -> dict[str, Any]:
        return await self.update_shadow_dict("SweeperCleanTask", "EdgeDeepCleanCfg", {"enabled": bool(enabled)})

    async def set_auto_dust_collection(self, enabled: bool) -> dict[str, Any]:
        return await self.update_shadow_dict("SweeperCleanTask", "DustCollectionCfg", {"enabled": bool(enabled)})

    async def set_dust_collection_frequency(self, freq: int) -> dict[str, Any]:
        val = max(1, min(10, int(freq)))
        return await self.update_shadow_dict("SweeperCleanTask", "DustCollectionCfg", {"frequencyAfterClean": val})

    async def set_auto_cleaning_solution(self, enabled: bool) -> dict[str, Any]:
        return await self.update_shadow_dict("SweeperCleanTask", "CleaningSolutionCfg", {"enabled": bool(enabled)})

    async def set_brush_self_clean(self, enabled: bool) -> dict[str, Any]:
        return await self.update_shadow_dict(
            "SweeperCleanTask", "RotatingBrushSelfCleanSwitch", {"enabled": bool(enabled)}
        )

    async def set_voice_volume(self, volume: int) -> dict[str, Any]:
        val = max(0, min(100, int(volume)))
        rsp = await self.set_shadow("SoundSetting", "PromptToneVolume", val)
        self.session.shadow["SoundSetting/PromptToneVolume"] = val
        await self._async_save_state()
        return rsp

    async def set_mop_wash_interval(self, minutes: int) -> dict[str, Any]:
        val = max(5, min(60, int(minutes)))
        return await self.update_shadow_dict("SweeperCleanTask", "WashMopCfg", {"interval": val})

    async def set_mop_wash_trigger(self, trigger: str) -> dict[str, Any]:
        if trigger not in ("time", "region"):
            raise ValueError(f"Invalid mop wash trigger: {trigger}")
        return await self.update_shadow_dict("SweeperCleanTask", "WashMopCfg", {"type": trigger})

    async def set_mop_drying_time(self, minutes: int) -> dict[str, Any]:
        val = max(30, min(720, int(minutes)))
        return await self.update_shadow_dict("SweeperCleanTask", "DryMopDuration", {"duration": val})

    async def collect_dust(self, action: str = "start", *, timeout: float = 10.0) -> dict[str, Any]:
        """Trigger or stop base-station dust collection."""
        if action not in ("start", "stop"):
            raise ValueError(f"Invalid collect_dust action: {action}")
        return await self.call_service("SweeperBaseStationMgr", "DustCollection", {"action": action}, timeout=timeout)

    async def empty_station_water_tank(self, action: str = "start", *, timeout: float = 10.0) -> dict[str, Any]:
        """Trigger or stop draining the base station water tank."""
        if action not in ("start", "stop"):
            raise ValueError(f"Invalid empty_station_water_tank action: {action}")
        return await self.call_service(
            "SweeperBaseStationMgr", "EmptyBaseStationWaterTank", {"action": action}, timeout=timeout
        )

    async def set_room_settings_mode(
        self, mode: str, *, map_id: int | None = None, timeout: float = 10.0
    ) -> dict[str, Any]:
        """Switch between ``universal`` and ``custom`` per-room cleaning settings."""
        if mode not in ("universal", "custom"):
            raise ValueError(f"Invalid room settings mode: {mode}")
        mid = int(map_id if map_id is not None else self.session.current_map_id())
        rsp = await self.call_service(
            "SweeperMapMgr",
            "SetCleanCfg",
            {"mapID": mid, "cleanConfigType": mode},
            timeout=timeout,
        )
        self.session.shadow["SweeperMapMgr/CleanConfigType"] = mode
        await self._async_save_state()
        return rsp

    async def set_room_config(
        self,
        room_id: int,
        *,
        fan_mode: str | None = None,
        water_quantity: str | None = None,
        clean_times: int | None = None,
        map_id: int | None = None,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        """Update per-room cleaning settings (suction, water level, passes)."""
        mid = int(map_id if map_id is not None else self.session.current_map_id())
        rid = int(room_id)
        cfg = self.session.shadow.get("SweeperMapMgr/RoomCustomCleanCfg")
        entries: list[dict[str, Any]] = [dict(e) for e in cfg if isinstance(e, dict)] if isinstance(cfg, list) else []
        target_map: dict[str, Any] | None = None
        for entry in entries:
            if entry.get("mapID") == mid:
                target_map = entry
                break
        if target_map is None:
            target_map = {"mapID": mid, "room": []}
            entries.append(target_map)
        rooms_list = [dict(r) for r in (target_map.get("room") or []) if isinstance(r, dict)]
        target_room: dict[str, Any] | None = None
        for r in rooms_list:
            if r.get("roomID") == rid:
                target_room = r
                break
        if target_room is None:
            target_room = {"roomID": rid}
            rooms_list.append(target_room)
        if fan_mode is not None:
            target_room["fanMode"] = fan_mode
        if water_quantity is not None:
            target_room["waterQuantity"] = water_quantity
        if clean_times is not None:
            target_room["cleanTimes"] = max(1, min(3, int(clean_times)))
        target_map["room"] = rooms_list

        single_payload: dict[str, Any] = {"mapID": mid, "roomID": rid}
        for k in ("fanMode", "waterQuantity", "cleanTimes"):
            if target_room.get(k) is not None:
                single_payload[k] = target_room[k]
        rsp = await self.call_service("SweeperMapMgr", "SetRoomCustomCleanCfg", single_payload, timeout=timeout)
        if isinstance(rsp, dict) and str(rsp.get("code", "")) not in ("", "0", "0x00000000"):
            batch_rooms = [
                {
                    "regionType": r.get("regionType") or "room",
                    "roomID": r["roomID"],
                    "customRegionID": r.get("customRegionID") or 0,
                    **{k: r[k] for k in ("fanMode", "waterQuantity", "cleanTimes") if r.get(k) is not None},
                }
                for r in rooms_list
                if "roomID" in r
            ]
            rsp = await self.call_service(
                "SweeperMapMgr",
                "ModifyRoomCustomCleanCfgBatch",
                {"value": {"mapID": mid, "room": batch_rooms}},
                timeout=timeout,
            )
        self.session.shadow["SweeperMapMgr/RoomCustomCleanCfg"] = entries
        await self._async_save_state()
        return rsp

    async def set_clean_plan_enabled(self, plan_id: int, enabled: bool, *, timeout: float = 10.0) -> dict[str, Any]:
        """Enable or disable a cleaning schedule in ``SweeperCleanTask/CleanPlan``."""
        plans = diagnostics.read_clean_plans(self.session.shadow)
        for p in plans:
            if int(p["planID"]) == int(plan_id):
                p["enabled"] = bool(enabled)
                break
        else:
            raise ValueError(f"Schedule {plan_id} not found")
        payload = {"Plan": plans}
        rsp = await self.set_shadow("SweeperCleanTask", "CleanPlan", payload, timeout=timeout)
        self.session.shadow["SweeperCleanTask/CleanPlan"] = payload
        await self._async_save_state()
        return rsp

    async def set_clean_plan_start_time(
        self, plan_id: int, start_time: str, *, timeout: float = 10.0
    ) -> dict[str, Any]:
        """Update startTime (HH:MM:SS) of a cleaning schedule in ``SweeperCleanTask/CleanPlan``."""
        norm = diagnostics.normalize_hhmmss(start_time)
        plans = diagnostics.read_clean_plans(self.session.shadow)
        for p in plans:
            if int(p["planID"]) == int(plan_id):
                p["startTime"] = norm
                break
        else:
            raise ValueError(f"Schedule {plan_id} not found")
        payload = {"Plan": plans}
        rsp = await self.set_shadow("SweeperCleanTask", "CleanPlan", payload, timeout=timeout)
        self.session.shadow["SweeperCleanTask/CleanPlan"] = payload
        await self._async_save_state()
        return rsp

    def _resolve_pending(self, topic: str, seq: int | None, parsed: Any) -> None:
        fut = self._pending.pop((topic, seq), None)
        if fut is None:
            for k in list(self._pending):
                if k[0] == topic:
                    fut = self._pending.pop(k)
                    break
        if fut is not None and not fut.done():
            fut.set_result(parsed)

    # ------------------------------------------------------------------ LBS
    async def _handle_lbs(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._active_tasks.add(task)
        self._active_writers.add(writer)
        peer = writer.get_extra_info("peername")
        peer_ip = peer[0] if isinstance(peer, tuple) and peer and isinstance(peer[0], str) else None
        _LOGGER.debug("LBS connected from %s", peer)
        s = self.session
        authed_key: bytes | None = None
        try:
            while True:
                fr = await asyncio.wait_for(read_frame(reader), timeout=15.0)
                _LOGGER.debug("LBS <- cmd=%s flags=0x%x len=%d", fr.command, fr.flags, len(fr.body))

                if fr.command == 1 and fr.flags == 0x0A:
                    hello = proto.parse_ecdh_hello(fr.body)
                    if hello.serial != s.serial:
                        _LOGGER.warning("LBS rejecting unknown serial %s", hello.serial)
                        return
                    peer_pub, _ = crypto.aes_gcm_unwrap(s.ecdh_key, hello.wrapped_point)
                    our_pub, master = crypto.ecdh_exchange(peer_pub)
                    writer.write(proto.build_ecdh_rsp(s.ecdh_key, our_pub).encode())
                    await writer.drain()
                    _LOGGER.debug("LBS -> ECDH_Rsp (master derived for %s)", hello.serial)

                    fr2 = await asyncio.wait_for(read_frame(reader), timeout=15.0)
                    _LOGGER.debug("LBS <- cmd=%s flags=0x%x len=%d", fr2.command, fr2.flags, len(fr2.body))
                    if fr2.command != 4 or fr2.flags != 0x02:
                        raise ValueError(f"Expected ECDH renewal cmd=4, got cmd={fr2.command} flags=0x{fr2.flags:x}")
                    devid = proto.parse_ecdh_renewal_req(fr2.body, s.serial, master)
                    skey = crypto.new_session_key()
                    writer.write(proto.build_ecdh_renewal_rsp(s.serial, master, devid, skey).encode())
                    await writer.drain()
                    s.master_key = master
                    s.device_id = devid
                    s.session_key = skey
                    if peer_ip is not None and s.robot_ip != peer_ip:
                        s.robot_ip = peer_ip
                        await self._async_save_state()
                    elif peer_ip is not None:
                        s.robot_ip = peer_ip
                    authed_key = skey
                    _LOGGER.debug(
                        "LBS -> ECDH_Renewal_Rsp devid=%s",
                        devid.decode("ascii", "replace"),
                    )

                elif fr.command == 7:
                    req = proto.parse_refresh_req(fr.body)
                    if req.serial != s.serial or s.master_key is None or s.device_id != req.device_id:
                        _LOGGER.debug(
                            "LBS -> Refresh reject (status=%s) to trigger full ECDH",
                            proto.MASTER_INVALID,
                        )
                        writer.write(proto.build_refresh_reject(proto.MASTER_INVALID).encode())
                        await writer.drain()
                        return
                    try:
                        ra_bytes = crypto.aes_cbc_decrypt(s.master_key, req.enc_random)
                    except Exception:
                        _LOGGER.debug("LBS -> Refresh decrypt failed; rejecting to trigger full ECDH")
                        writer.write(proto.build_refresh_reject(proto.MASTER_INVALID).encode())
                        await writer.drain()
                        return
                    ra = ra_bytes[0]
                    rb = os.urandom(1)[0]
                    skey = crypto.new_session_key()
                    writer.write(proto.build_refresh_rsp(s.master_key, ra, rb, skey).encode())
                    await writer.drain()
                    fr_cfm = await asyncio.wait_for(read_frame(reader), timeout=15.0)
                    if fr_cfm.command != 9:
                        raise ValueError(f"Expected refresh cfm cmd=9, got {fr_cfm.command}")
                    proto.verify_refresh_cfm(fr_cfm.body, s.master_key, rb)
                    s.session_key = skey
                    if peer_ip is not None and s.robot_ip != peer_ip:
                        s.robot_ip = peer_ip
                        await self._async_save_state()
                    elif peer_ip is not None:
                        s.robot_ip = peer_ip
                    authed_key = skey
                    _LOGGER.debug("LBS -> Fast refresh OK")

                elif fr.command == 10:
                    if authed_key is None:
                        raise ValueError("DAS_Req before authentication")
                    req_obj = proto.parse_das_req(fr.body, authed_key)
                    _LOGGER.debug("LBS <- DAS_Req: %s", req_obj)
                    writer.write(proto.build_das_rsp(authed_key, self.das_host, self.das_port).encode())
                    await writer.drain()
                    _LOGGER.debug("LBS -> DAS_Rsp redirected to %s:%d", self.das_host, self.das_port)
                    return

                else:
                    _LOGGER.debug(
                        "LBS unexpected frame cmd=%s flags=0x%x body=%s",
                        fr.command,
                        fr.flags,
                        fr.body[:32].hex(),
                    )
                    return
        except (asyncio.CancelledError, asyncio.IncompleteReadError, ConnectionError, TimeoutError) as exc:
            _LOGGER.debug("LBS %s closed (%s)", peer, type(exc).__name__)
        except Exception as exc:
            _LOGGER.warning("LBS %s error: %r", peer, exc)
        finally:
            self._active_writers.discard(writer)
            if task is not None:
                self._active_tasks.discard(task)
            writer.close()

    # ------------------------------------------------------------------ DAS (MQTT)
    async def _handle_das(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._active_tasks.add(task)
        self._active_writers.add(writer)
        peer = writer.get_extra_info("peername")
        peer_ip = peer[0] if isinstance(peer, tuple) and peer and isinstance(peer[0], str) else None
        _LOGGER.debug("DAS connected from %s", peer)
        s = self.session
        try:
            fr = await asyncio.wait_for(read_frame(reader), timeout=15.0)
            if fr.command != proto.MQTT_CONNECT:
                raise ValueError(f"Expected MQTT CONNECT, got cmd={fr.command}")
            conn = proto.parse_mqtt_connect(fr.body)
            _LOGGER.debug(
                "DAS <- CONNECT client_id=%s user=%s keepalive=%s will_topic=%s",
                conn.client_id.decode("ascii", "replace"),
                conn.username,
                conn.keepalive,
                conn.will_topic,
            )
            if s.session_key is None or conn.username != s.serial:
                _LOGGER.debug("DAS -> CONNACK_REAUTHENTICATE (0x0B) so robot re-auths via LBS")
                writer.write(proto.build_connack(proto.CONNACK_REAUTHENTICATE))
                await writer.drain()
                return
            if not s.robot_ip or peer_ip != s.robot_ip:
                _LOGGER.warning(
                    "DAS rejecting connection from unauthenticated IP %s (expected %s)",
                    peer_ip,
                    s.robot_ip,
                )
                writer.write(proto.build_connack(proto.CONNACK_REAUTHENTICATE))
                await writer.drain()
                return

            will_info: dict[str, Any] = {}
            if conn.will_payload:
                try:
                    plain_will = crypto.aes_cbc_decrypt(s.session_key, conn.will_payload)
                    will_info = json.loads(plain_will.rstrip(b"\x00"))
                    s.will_info = will_info
                    _LOGGER.debug("DAS <- Will decrypted: %s", json.dumps(will_info, ensure_ascii=False))
                except Exception as exc:
                    _LOGGER.debug("DAS Will decrypt failed (%s); sending CONNACK_REAUTHENTICATE", exc)
                    writer.write(proto.build_connack(proto.CONNACK_REAUTHENTICATE))
                    await writer.drain()
                    return

            prev_writer = s.das_writer
            if prev_writer is not None and prev_writer is not writer:
                try:
                    prev_writer.close()
                except Exception:
                    pass
            s.das_writer = writer
            s.connected = True
            writer.write(proto.build_connack(proto.CONNACK_ACCEPTED))
            await writer.drain()
            _LOGGER.info("DAS -> CONNACK_ACCEPTED (robot %s is local)", s.serial)
            if self.on_connect:
                self.on_connect(s, will_info)

            timeout = max(conn.keepalive * 2.5, 60.0)
            while True:
                fr = await asyncio.wait_for(read_frame(reader), timeout=timeout)
                if fr.command == proto.MQTT_SUBSCRIBE:
                    msg_id, topics = proto.parse_mqtt_subscribe(fr.body)
                    _LOGGER.debug("DAS <- SUBSCRIBE msg_id=%s topics=%s", msg_id, topics)
                    writer.write(proto.build_suback(msg_id, [q for _, q in topics]))
                    await writer.drain()

                elif fr.command == proto.MQTT_PINGREQ:
                    writer.write(proto.build_pingresp())
                    await writer.drain()

                elif fr.command == proto.MQTT_PUBLISH:
                    pub = proto.decode_das_publish(fr.flags, fr.body, s.session_key)
                    if pub.qos == 1 and pub.msg_id is not None:
                        writer.write(proto.build_puback(pub.msg_id))
                        await writer.drain()
                    await self._process_publish(writer, pub)

                elif fr.command == proto.MQTT_PUBACK:
                    pass

                elif fr.command == proto.MQTT_DISCONNECT:
                    _LOGGER.debug("DAS <- DISCONNECT")
                    return

                else:
                    _LOGGER.debug("DAS <- cmd=%s flags=0x%x len=%d", fr.command, fr.flags, len(fr.body))
        except (asyncio.CancelledError, asyncio.IncompleteReadError, ConnectionError, TimeoutError) as exc:
            _LOGGER.debug("DAS %s closed (%s)", peer, type(exc).__name__)
        except Exception as exc:
            _LOGGER.warning("DAS %s error: %r", peer, exc)
        finally:
            self._active_writers.discard(writer)
            if task is not None:
                self._active_tasks.discard(task)
            if s.das_writer is writer:
                s.das_writer = None
                s.connected = False
            writer.close()

    async def _process_publish(self, writer: asyncio.StreamWriter, pub: proto.DasPublish) -> None:
        s = self.session
        body_text = pub.body.rstrip(b"\x00").decode("utf-8", "replace")
        seq = (pub.meta or {}).get("Seq")

        if pub.topic == "/1002/10":
            self._seen_1002_count += 1
            if self._seen_1002_count == 1:
                _LOGGER.debug("DAS <- PUBLISH topic=/1002/10 (further identical reports throttled)")
        else:
            preview = body_text[:300].replace("\n", " ")
            _LOGGER.debug(
                "DAS <- PUBLISH topic=%s qos=%s seq=%s body=%s",
                pub.topic,
                pub.qos,
                seq,
                preview,
            )

        # Parse Wi-Fi signal from NETSTATUS
        if pub.topic.endswith("/1100/12354"):
            m = _SIGNAL_RE.search(body_text)
            if m:
                s.wifi_signal = int(m.group(1))

        # Standard EZVIZ time sync
        if pub.topic.endswith("/1100/12319"):
            rsp = proto.build_time_sync_response(int(time.time()))
            frame = proto.encode_das_publish(f"/{s.serial}/1100/12320", s.session_key, seq or s.next_seq(), rsp)
            writer.write(frame)
            await writer.drain()
            _LOGGER.debug("DAS -> time_sync_response seq=%s", seq)

        # Reply to shadow query so the robot completes init
        elif pub.topic.endswith("/basic/shadow/query"):
            reply_topic = pub.topic + "_reply"
            reply_body = json.dumps({"method": "query_reply", "code": 0, "state": {}}, separators=(",", ":"))
            await self.send_publish(reply_topic, reply_body, seq=seq)

        # Parse JSON IoT reports, map pushes, clean history, and RPC replies
        if pub.topic.startswith(f"/iot/{s.serial}/"):
            raw_bytes = pub.body
            if raw_bytes[:1] == b"\x78":
                try:
                    raw_bytes = zlib.decompress(raw_bytes)
                except Exception:
                    pass
            try:
                obj = json.loads(raw_bytes.rstrip(b"\x00").decode("utf-8", "replace"))
            except Exception:
                obj = {"raw": body_text}

            if pub.topic.endswith("/basic/shadow/report") and isinstance(obj, dict):
                rep = (obj.get("state") or {}).get("reported")
                items = rep if isinstance(rep, list) else ([rep] if isinstance(rep, dict) else [])
                updated: list[tuple[str, str, Any]] = []
                for item in items:
                    if isinstance(item, dict) and "domain" in item and "identifier" in item:
                        dom, ident, val = item["domain"], item["identifier"], item.get("value")
                        s.shadow[f"{dom}/{ident}"] = val
                        updated.append((dom, ident, val))
                if updated:
                    await self._async_save_state()
                    if self.on_shadow:
                        for dom, ident, val in updated:
                            self.on_shadow(s, dom, ident, val)

            # Live clean history pushes (zlib-compressed); acknowledge so the robot stops retrying
            if pub.topic.endswith("/model/service/query/SweeperCleanTask/ReportCleanHistory"):
                if isinstance(obj, dict):
                    data = obj.get("data") if isinstance(obj.get("data"), dict) else obj
                    s.last_clean_history = data
                    await self._async_save_state()
                reply_topic = pub.topic.replace("/model/service/query/", "/model/service/query_reply/", 1)
                reply_body = json.dumps(
                    {"status": 200, "code": "0x00000000", "errorMsg": "success", "data": {}},
                    separators=(",", ":"),
                )
                await self.send_publish(reply_topic, reply_body, seq=seq)

            # Live map / path / room outline pushes from robot
            if "/model/service/query/SweeperMapMgr/" in pub.topic and isinstance(obj, dict):
                data = obj.get("data")
                if isinstance(data, dict):
                    if pub.topic.endswith("/ReportMap"):
                        s.map_layer = data
                    elif pub.topic.endswith("/ReportRoomOutline"):
                        s.region_layer = data
                    elif pub.topic.endswith("/ReportPath"):
                        s.path_layer = data
                    await self._async_save_state()
                    if self.on_map_update:
                        self.on_map_update(s)

            if "/model/service/operate_reply/" in pub.topic or pub.topic.endswith("/basic/shadow/set_reply"):
                self._resolve_pending(pub.topic, seq, obj)

        if self.on_publish:
            self.on_publish(s, pub)

    # ------------------------------------------------------------------ Local HTTP API
    async def _handle_http(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._active_tasks.add(task)
        self._active_writers.add(writer)
        try:
            try:
                req_line = (await asyncio.wait_for(reader.readline(), timeout=5.0)).decode("utf-8", "replace").strip()
                if not req_line:
                    return
                parts = req_line.split(" ")
                method, path = parts[0], parts[1] if len(parts) > 1 else "/"
                headers: dict[str, str] = {}
                while True:
                    line = await asyncio.wait_for(reader.readline(), timeout=5.0)
                    if line in (b"\r\n", b"\n", b""):
                        break
                    k, _, v = line.decode("utf-8", "replace").partition(":")
                    headers[k.strip().lower()] = v.strip()
                clen = int(headers.get("content-length", "0"))
                raw_body = await asyncio.wait_for(reader.readexactly(clen), timeout=5.0) if clen > 0 else b""

                if method == "GET" and path == "/map.png":
                    png = await asyncio.to_thread(
                        map_render.render_map_png,
                        self.session.map_layer,
                        self.session.region_layer,
                        self.session.path_layer,
                    )
                    if png is None:
                        self._write_http(writer, 404, b'{"error":"no map received yet"}', "application/json")
                    else:
                        self._write_http(writer, 200, png, "image/png")
                    await writer.drain()
                    return

                status = 200
                if method == "GET" and path == "/status":
                    resp: Any = {
                        "serial": self.session.serial,
                        "connected": self.session.connected,
                        "wifi_signal": self.session.wifi_signal,
                        "will_info": self.session.will_info,
                        "rooms": self.session.room_list(),
                        "has_map": self.session.map_layer is not None,
                        "shadow_keys": sorted(self.session.shadow.keys()),
                        "shadow": self.session.shadow,
                    }
                elif method == "GET" and path == "/rooms":
                    grid = await asyncio.to_thread(map_render.decode_grid, self.session.map_layer)
                    resp = {
                        "map_id": self.session.current_map_id(),
                        "rooms": self.session.room_list(),
                        "calibration_points": map_render.calibration_points(grid),
                    }
                elif method == "POST" and path == "/clean/rooms":
                    data = json.loads(raw_body)
                    resp = await self.clean_rooms(data["room_ids"], map_id=data.get("map_id"))
                elif method == "POST" and path == "/clean/zones":
                    data = json.loads(raw_body)
                    resp = await self.clean_zones(
                        data["zones"],
                        map_id=data.get("map_id"),
                        fan_mode=data.get("fan_mode", "normal"),
                        water_quantity=data.get("water_quantity", "middle"),
                        clean_times=int(data.get("clean_times", 1)),
                    )
                elif method == "POST" and path.startswith("/service/"):
                    rest = path[len("/service/") :].strip("/")
                    domain, _, identifier = rest.partition("/")
                    payload = json.loads(raw_body) if raw_body else {}
                    resp = await self.call_service(domain, identifier, payload)
                elif method == "POST" and path == "/shadow/set":
                    data = json.loads(raw_body)
                    resp = await self.set_shadow(data["domain"], data["identifier"], data["value"])
                elif method == "POST" and path == "/publish":
                    data = json.loads(raw_body)
                    seq = await self.send_publish(data["topic"], data["body"])
                    resp = {"ok": True, "seq": seq}
                else:
                    status = 404
                    resp = {"error": f"Unknown route {method} {path}"}
            except asyncio.CancelledError:
                return
            except Exception as exc:
                status = 500
                resp = {"error": str(exc)}
            body = json.dumps(resp, ensure_ascii=False, indent=2).encode("utf-8")
            self._write_http(writer, status, body, "application/json")
            await writer.drain()
        except (asyncio.CancelledError, ConnectionError, TimeoutError):
            pass
        finally:
            self._active_writers.discard(writer)
            if task is not None:
                self._active_tasks.discard(task)
            writer.close()

    @staticmethod
    def _write_http(writer: asyncio.StreamWriter, status: int, body: bytes, ctype: str) -> None:
        hdr = (
            f"HTTP/1.1 {status} {'OK' if status == 200 else 'ERR'}\r\n"
            f"Content-Type: {ctype}\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")
        writer.write(hdr + body)


async def _main() -> None:
    ap = argparse.ArgumentParser(description="Local EZVIZ RS2 LBS + DAS server")
    ap.add_argument("--serial", required=True)
    ap.add_argument("--vcode", required=True)
    ap.add_argument("--das-host", required=True, help="LAN IP to advertise in DAS_Rsp")
    ap.add_argument("--bind-host", default="0.0.0.0")
    ap.add_argument("--lbs-port", type=int, default=8666)
    ap.add_argument("--das-port", type=int, default=8820)
    ap.add_argument("--api-port", type=int, default=8667)
    args = ap.parse_args()

    srv = LocalEzvizServer(
        serial=args.serial,
        vcode=args.vcode,
        das_host=args.das_host,
        bind_host=args.bind_host,
        lbs_port=args.lbs_port,
        das_port=args.das_port,
        api_port=args.api_port,
    )
    await srv.start()
    try:
        await asyncio.Event().wait()
    finally:
        await srv.stop()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass
