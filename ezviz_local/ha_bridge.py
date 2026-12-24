"""Home Assistant MQTT Discovery bridge for local EZVIZ RS2 control.

Connects LocalEzvizServer (LBS + DAS talking directly to the RS2 on the LAN)
to a Home Assistant MQTT broker using HA MQTT Discovery.

Entities published:
  - vacuum.<serial>              : start, pause, stop, return_home, fan_speed, send_command
  - camera.<serial>_map          : live PNG map + calibration_points (Xiaomi Map Card compatible)
  - select.<serial>_clean_mode   : sweep / mop / sweepAndMop / sweepThenMop
  - select.<serial>_water_level  : low / middle / high
  - sensor.<serial>_task         : raw RS2 currentTask
  - sensor.<serial>_mop          : mopStatus
  - sensor.<serial>_washes       : lifetime mop wash count
  - sensor.<serial>_wifi         : Wi-Fi signal strength
  - sensor.<serial>_emmc         : eMMC health percentage
  - binary_sensor.<serial>_docked / _charging
  - button.<serial>_room_<id>    : dynamic per-room clean buttons once map rooms arrive

MQTT custom command topics:
  - ezviz_rs2/<serial>/clean_rooms : JSON [64, 67] or {"room_ids": [64, 67]} or "64,67"
  - ezviz_rs2/<serial>/clean_zones : JSON [[x1,y1,x2,y2]] or {"zones": [...], "fan_mode": ...}
  - ezviz_rs2/<serial>/send_command: supports `app_segment_clean` and `app_zoned_clean`
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from typing import Any

import paho.mqtt.client as mqtt

from . import map_render
from .camera_stream import DEFAULT_CAMERA_PORT, HcNetSdkCameraClient, LocalCameraHttpServer
from .server import DeviceSession, LocalEzvizServer, _log

CLEAN_MODES = ("sweep", "mop", "sweepAndMop", "sweepThenMop")
WATER_LEVELS = ("low", "middle", "high")
FAN_SPEED_MAP = {"quiet": "Quiet", "normal": "Normal", "strong": "Strong", "super": "Max"}
FAN_SPEED_REV = {v.lower(): k for k, v in FAN_SPEED_MAP.items()}


def map_ha_vacuum_state(task_data: dict[str, Any]) -> str:
    """Map RS2 QueryCurrentTask `data` to a Home Assistant MQTT vacuum state."""
    if not task_data:
        return "idle"
    if task_data.get("exception") or task_data.get("exceptionCode"):
        return "error"
    current = str(task_data.get("currentTask", "")).lower()
    if "pause" in current:
        return "paused"
    if current in ("recharge", "returning", "gohome", "back"):
        return "returning"
    if any(k in current for k in ("clean", "sweep", "mop", "wash", "build")):
        return "cleaning"
    if current in ("charging", "charge", "charged", "full") or task_data.get("isOnBasestation"):
        return "docked"
    return "idle"


def _device_block(serial: str, sw_version: str = "") -> dict[str, Any]:
    dev: dict[str, Any] = {
        "identifiers": [f"ezviz_rs2_{serial}"],
        "name": f"EZVIZ RS2 ({serial})",
        "manufacturer": "EZVIZ",
        "model": "CS-RS2-TWT2 (Local)",
    }
    if sw_version:
        dev["sw_version"] = sw_version
    return dev


def build_discovery_payloads(serial: str, *, sw_version: str = "") -> list[tuple[str, dict[str, Any]]]:
    """Return list of (discovery_topic, config_dict) for HA MQTT Discovery."""
    sid = serial.lower()
    base = f"ezviz_rs2/{serial}"
    device = _device_block(serial, sw_version)
    avail = {"availability_topic": f"{base}/availability"}

    return [
        (
            f"homeassistant/vacuum/ezviz_rs2_{sid}/config",
            {
                "name": None,
                "unique_id": f"ezviz_rs2_{sid}_vacuum",
                "schema": "state",
                "state_topic": f"{base}/state",
                "command_topic": f"{base}/command",
                "set_fan_speed_topic": f"{base}/set_fan_speed",
                "send_command_topic": f"{base}/send_command",
                "json_attributes_topic": f"{base}/attributes",
                "fan_speed_list": list(FAN_SPEED_MAP.values()),
                "supported_features": ["start", "pause", "stop", "return_home", "fan_speed", "send_command"],
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/camera/ezviz_rs2_{sid}_map/config",
            {
                "name": "Live Map",
                "unique_id": f"ezviz_rs2_{sid}_map",
                "topic": f"{base}/map",
                "json_attributes_topic": f"{base}/map_attributes",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/camera/ezviz_rs2_{sid}_front_camera/config",
            {
                "name": "Front Camera",
                "unique_id": f"ezviz_rs2_{sid}_front_camera",
                "topic": f"{base}/camera",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/button/ezviz_rs2_{sid}_refresh_camera/config",
            {
                "name": "Refresh Front Camera",
                "unique_id": f"ezviz_rs2_{sid}_refresh_camera",
                "command_topic": f"{base}/refresh_camera",
                "payload_press": "1",
                "icon": "mdi:camera-retake",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/select/ezviz_rs2_{sid}_clean_mode/config",
            {
                "name": "Cleaning Mode",
                "unique_id": f"ezviz_rs2_{sid}_clean_mode",
                "state_topic": f"{base}/clean_mode",
                "command_topic": f"{base}/set_clean_mode",
                "options": list(CLEAN_MODES),
                "icon": "mdi:robot-vacuum",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/select/ezviz_rs2_{sid}_water_level/config",
            {
                "name": "Water Level",
                "unique_id": f"ezviz_rs2_{sid}_water_level",
                "state_topic": f"{base}/water_level",
                "command_topic": f"{base}/set_water_level",
                "options": list(WATER_LEVELS),
                "icon": "mdi:water-percent",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/sensor/ezviz_rs2_{sid}_task/config",
            {
                "name": "Current Task",
                "unique_id": f"ezviz_rs2_{sid}_task",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.current_task }}",
                "icon": "mdi:state-machine",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/sensor/ezviz_rs2_{sid}_mop/config",
            {
                "name": "Mop Status",
                "unique_id": f"ezviz_rs2_{sid}_mop",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.mop_status }}",
                "icon": "mdi:water",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/sensor/ezviz_rs2_{sid}_washes/config",
            {
                "name": "Total Mop Washes",
                "unique_id": f"ezviz_rs2_{sid}_washes",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.total_mop_washes }}",
                "state_class": "total_increasing",
                "icon": "mdi:counter",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/sensor/ezviz_rs2_{sid}_wifi/config",
            {
                "name": "Wi-Fi Signal",
                "unique_id": f"ezviz_rs2_{sid}_wifi",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.wifi_signal }}",
                "unit_of_measurement": "%",
                "state_class": "measurement",
                "icon": "mdi:wifi",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/sensor/ezviz_rs2_{sid}_emmc/config",
            {
                "name": "eMMC Health",
                "unique_id": f"ezviz_rs2_{sid}_emmc",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.emmc_life }}",
                "unit_of_measurement": "%",
                "icon": "mdi:chip",
                "entity_category": "diagnostic",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/binary_sensor/ezviz_rs2_{sid}_docked/config",
            {
                "name": "On Base Station",
                "unique_id": f"ezviz_rs2_{sid}_docked",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ 'ON' if value_json.on_basestation else 'OFF' }}",
                "device_class": "plug",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/binary_sensor/ezviz_rs2_{sid}_charging/config",
            {
                "name": "Charging",
                "unique_id": f"ezviz_rs2_{sid}_charging",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ 'ON' if value_json.charging else 'OFF' }}",
                "device_class": "battery_charging",
                "device": device,
                **avail,
            },
        ),
    ]


def build_room_button_payload(serial: str, room_id: int, room_name: str, *, sw_version: str = "") -> tuple[str, dict[str, Any]]:
    sid = serial.lower()
    base = f"ezviz_rs2/{serial}"
    clean_name = room_name if not room_name.startswith("#@") else f"Room {room_id}"
    return (
        f"homeassistant/button/ezviz_rs2_{sid}_room_{room_id}/config",
        {
            "name": f"Clean {clean_name}",
            "unique_id": f"ezviz_rs2_{sid}_room_{room_id}",
            "command_topic": f"{base}/clean_rooms",
            "payload_press": json.dumps([int(room_id)]),
            "icon": "mdi:floor-plan",
            "availability_topic": f"{base}/availability",
            "device": _device_block(serial, sw_version),
        },
    )


class HaMqttBridge:
    def __init__(
        self,
        server: LocalEzvizServer,
        *,
        mqtt_host: str,
        mqtt_port: int = 1883,
        mqtt_user: str | None = None,
        mqtt_pass: str | None = None,
        poll_interval: float = 15.0,
        room_names: dict[int, str] | None = None,
        robot_ip: str | None = None,
        camera_port: int = DEFAULT_CAMERA_PORT,
        camera_http_port: int = 0,
    ) -> None:
        self.server = server
        self.serial = server.session.serial
        self.base = f"ezviz_rs2/{self.serial}"
        self.mqtt_host = mqtt_host
        self.mqtt_port = mqtt_port
        self.poll_interval = poll_interval
        self.room_names = room_names or {}
        self.robot_ip_override = (robot_ip or "").strip() or None
        self.camera_port = camera_port
        self.camera_http_port = camera_http_port
        self.camera_server = LocalCameraHttpServer(
            self._get_camera_client,
            bind_host=server.bind_host,
            bind_port=camera_http_port,
        )
        self._loop: asyncio.AbstractEventLoop | None = None
        self._last_task: dict[str, Any] = {}
        self._published_room_buttons: set[int] = set()

        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"ezviz_rs2_{self.serial}")
        if mqtt_user:
            self.client.username_pw_set(mqtt_user, mqtt_pass or "")
        self.client.will_set(f"{self.base}/availability", "offline", retain=True)
        self.client.on_connect = self._on_mqtt_connect
        self.client.on_message = self._on_mqtt_message

        self.server.on_connect = self._on_robot_connect
        self.server.on_shadow = self._on_robot_shadow
        self.server.on_map_update = self._on_robot_map_update

    def _on_mqtt_connect(self, client: mqtt.Client, _ud: Any, _flags: Any, rc: Any, _props: Any) -> None:
        _log(f"HA-MQTT connected to {self.mqtt_host}:{self.mqtt_port} (rc={rc})")
        for sub in ("command", "set_fan_speed", "set_clean_mode", "set_water_level", "clean_rooms", "clean_zones", "send_command", "refresh_camera"):
            client.subscribe(f"{self.base}/{sub}")
        self._publish_discovery()
        if self.server.session.map_layer is not None:
            self._on_robot_map_update(self.server.session)
        if self.server.session.connected:
            client.publish(f"{self.base}/availability", "online", retain=True)

    def _publish_discovery(self) -> None:
        sw = str(self.server.session.will_info.get("FirmwareVersion", ""))
        for topic, cfg in build_discovery_payloads(self.serial, sw_version=sw):
            self.client.publish(topic, json.dumps(cfg), retain=True)
        self._publish_room_buttons()

    def _publish_room_buttons(self) -> None:
        sw = str(self.server.session.will_info.get("FirmwareVersion", ""))
        for r in self.server.session.room_list():
            rid = int(r["room_id"])
            if rid not in self._published_room_buttons:
                label = self.room_names.get(rid, r["name"])
                topic, cfg = build_room_button_payload(self.serial, rid, label, sw_version=sw)
                self.client.publish(topic, json.dumps(cfg), retain=True)
                self._published_room_buttons.add(rid)

    def _on_mqtt_message(self, _client: mqtt.Client, _ud: Any, msg: mqtt.MQTTMessage) -> None:
        payload = msg.payload.decode("utf-8", "replace").strip()
        _log(f"HA-MQTT <- {msg.topic}: {payload}")
        if self._loop:
            asyncio.run_coroutine_threadsafe(self._handle_ha_command(msg.topic, payload), self._loop)

    async def _handle_ha_command(self, topic: str, payload: str) -> None:
        try:
            if topic == f"{self.base}/command":
                cmd = payload.lower()
                if cmd == "start":
                    action = "resume" if map_ha_vacuum_state(self._last_task) == "paused" else "start"
                    await self.server.call_service("SweeperCleanTask", "CleanCtrl", {"action": action, "source": "mobile"})
                elif cmd in ("pause", "stop"):
                    await self.server.call_service("SweeperCleanTask", "CleanCtrl", {"action": cmd, "source": "mobile"})
                elif cmd == "return_to_base":
                    await self.server.call_service("SweeperTaskMgr", "RechargeCtrl", {"action": "start", "source": "mobile"})
                await self.poll_once()

            elif topic == f"{self.base}/set_clean_mode" and payload in CLEAN_MODES:
                await self.server.set_shadow("SweeperCleanTask", "SweepMopMode", payload)
                self.client.publish(f"{self.base}/clean_mode", payload, retain=True)

            elif topic == f"{self.base}/set_water_level" and payload in WATER_LEVELS:
                await self.server.call_service(
                    "SweeperMapMgr",
                    "SetWaterQuantityOfStdClean",
                    {"mapID": self.server.session.current_map_id(), "waterQuantity": payload},
                )
                self.client.publish(f"{self.base}/water_level", payload, retain=True)

            elif topic == f"{self.base}/set_fan_speed":
                fan = FAN_SPEED_REV.get(payload.lower())
                if fan:
                    await self.server.call_service(
                        "SweeperMapMgr",
                        "SetFanModeOfStdClean",
                        {"mapID": self.server.session.current_map_id(), "fanMode": fan},
                    )
                    await self.poll_once()

            elif topic == f"{self.base}/clean_rooms":
                room_ids = self._parse_room_ids(payload)
                if room_ids:
                    await self.server.clean_rooms(room_ids)
                    await self.poll_once()

            elif topic == f"{self.base}/clean_zones":
                data = json.loads(payload)
                if isinstance(data, list):
                    await self.server.clean_zones(data)
                elif isinstance(data, dict):
                    await self.server.clean_zones(
                        data["zones"],
                        fan_mode=data.get("fan_mode", "normal"),
                        water_quantity=data.get("water_quantity", "middle"),
                        clean_times=int(data.get("clean_times", 1)),
                    )
                await self.poll_once()

            elif topic == f"{self.base}/send_command":
                data = json.loads(payload) if payload.startswith("{") else {"command": payload}
                cmd_name = str(data.get("command", ""))
                params = data.get("params")
                if cmd_name == "app_segment_clean" and isinstance(params, list):
                    await self.server.clean_rooms([int(x) for x in params])
                elif cmd_name == "app_zoned_clean" and isinstance(params, list):
                    zones = [(z[0], z[1], z[2], z[3]) for z in params if isinstance(z, list) and len(z) >= 4]
                    times = int(params[0][4]) if params and len(params[0]) >= 5 else 1
                    await self.server.clean_zones(zones, clean_times=times)
                await self.poll_once()
            elif topic == f"{self.base}/refresh_camera":
                await self.publish_camera_snapshot(max_age=0.0)
        except Exception as exc:
            _log(f"HA-MQTT command error ({topic}={payload}): {exc}")

    def _get_camera_client(self) -> HcNetSdkCameraClient | None:
        ip = self.robot_ip_override or self.server.session.robot_ip
        if not ip:
            return None
        return HcNetSdkCameraClient(
            host=ip,
            password=self.server.session.vcode,
            port=self.camera_port,
        )

    async def publish_camera_snapshot(self, *, max_age: float = 5.0) -> None:
        try:
            jpeg = await self.camera_server.get_snapshot(max_age=max_age)
            if jpeg:
                self.client.publish(f"{self.base}/camera", jpeg, retain=True)
                _log(f"HA-MQTT -> published front camera snapshot ({len(jpeg)} bytes)")
        except Exception as exc:
            _log(f"Front camera snapshot failed: {exc}")

    @staticmethod
    def _parse_room_ids(payload: str) -> list[int]:
        if payload.startswith("[") or payload.startswith("{"):
            obj = json.loads(payload)
            if isinstance(obj, list):
                return [int(x) for x in obj]
            if isinstance(obj, dict) and isinstance(obj.get("room_ids"), list):
                return [int(x) for x in obj["room_ids"]]
            return []
        return [int(x.strip()) for x in payload.split(",") if x.strip().isdigit()]

    def _on_robot_connect(self, _session: DeviceSession, _will: dict[str, Any]) -> None:
        self._publish_discovery()
        self.client.publish(f"{self.base}/availability", "online", retain=True)
        if self._loop:
            self._loop.create_task(self.poll_once())
            self._loop.create_task(self.publish_camera_snapshot(max_age=10.0))

    def _on_robot_shadow(self, _session: DeviceSession, domain: str, identifier: str, value: Any) -> None:
        if domain == "SweeperCleanTask" and identifier == "SweepMopMode" and isinstance(value, str):
            self.client.publish(f"{self.base}/clean_mode", value, retain=True)
        self._publish_room_buttons()
        self._publish_state()

    def _on_robot_map_update(self, session: DeviceSession) -> None:
        self._publish_room_buttons()
        png = map_render.render_map_png(session.map_layer, session.region_layer, session.path_layer)
        if png:
            self.client.publish(f"{self.base}/map", png, retain=True)
        grid = map_render.decode_grid(session.map_layer)
        map_attrs = {
            "map_id": session.current_map_id(),
            "rooms": session.room_list(),
            "calibration_points": map_render.calibration_points(grid),
            "charger": (
                {"x": session.map_layer.get("chargerX"), "y": session.map_layer.get("chargerY")}
                if isinstance(session.map_layer, dict)
                else None
            ),
            "robot": (session.path_layer.get("currentPosition") if isinstance(session.path_layer, dict) else None),
        }
        self.client.publish(f"{self.base}/map_attributes", json.dumps(map_attrs), retain=True)

    def _publish_state(self) -> None:
        s = self.server.session
        td = self._last_task
        ha_state = map_ha_vacuum_state(td)
        state_obj: dict[str, Any] = {"state": ha_state}
        bat = s.shadow.get("BatteryMgr/SurplusPower") or td.get("surplusPower")
        if isinstance(bat, (int, float)):
            state_obj["battery_level"] = int(bat)
        self.client.publish(f"{self.base}/state", json.dumps(state_obj), retain=True)

        desc = s.shadow.get("InfoMgr/DeviceDescription") or {}
        basic = (desc.get("basic") or {}) if isinstance(desc, dict) else {}
        perm = (basic.get("permanent") or {}) if isinstance(basic, dict) else {}
        runtime = (basic.get("runtime") or {}) if isinstance(basic, dict) else {}
        attrs = {
            "current_task": td.get("currentTask", "unknown"),
            "pre_task": td.get("preTask", ""),
            "mop_status": td.get("mopStatus", "unknown"),
            "on_basestation": bool(td.get("isOnBasestation", False)),
            "charging": bool(td.get("inCharging", False)),
            "clean_mode": td.get("cleanModeCfg") or s.shadow.get("SweeperCleanTask/SweepMopMode", ""),
            "total_mop_washes": perm.get("totalWashMopCount"),
            "wifi_signal": s.wifi_signal,
            "emmc_life": runtime.get("emmcLife"),
            "uptime": runtime.get("uptime"),
            "rooms": s.room_list(),
            "exception": td.get("exception", ""),
        }
        self.client.publish(f"{self.base}/attributes", json.dumps(attrs), retain=True)
        if attrs["clean_mode"]:
            self.client.publish(f"{self.base}/clean_mode", attrs["clean_mode"], retain=True)

    async def poll_once(self) -> None:
        if not self.server.session.connected:
            self.client.publish(f"{self.base}/availability", "offline", retain=True)
            return
        try:
            rsp = await self.server.call_service("SweeperTaskMgr", "QueryCurrentTask", {}, timeout=8.0)
            if isinstance(rsp, dict) and isinstance(rsp.get("data"), dict):
                self._last_task = rsp["data"]
                self.server.session.last_task = self._last_task
                self._publish_state()
        except Exception as exc:
            _log(f"HA-MQTT poll QueryCurrentTask failed: {exc}")

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.client.connect_async(self.mqtt_host, self.mqtt_port, keepalive=60)
        self.client.loop_start()
        await self.server.start()
        if self.camera_http_port > 0:
            port = await self.camera_server.start()
            _log(f"Camera HTTP server listening on {self.server.bind_host}:{port} (/live.ts, /snapshot.jpg)")
        try:
            while True:
                await asyncio.sleep(self.poll_interval)
                await self.poll_once()
        finally:
            self.client.publish(f"{self.base}/availability", "offline", retain=True)
            self.client.loop_stop()
            self.client.disconnect()
            await self.camera_server.stop()
            await self.server.stop()


async def _main() -> None:
    ap = argparse.ArgumentParser(description="EZVIZ RS2 Local LBS+DAS + Home Assistant MQTT bridge")
    ap.add_argument("--serial", default=os.environ.get("EZVIZ_SERIAL"))
    ap.add_argument("--vcode", default=os.environ.get("EZVIZ_VCODE"))
    ap.add_argument("--das-host", default=os.environ.get("DAS_HOST"))
    ap.add_argument("--bind-host", default=os.environ.get("BIND_HOST", "0.0.0.0"))
    ap.add_argument("--lbs-port", type=int, default=int(os.environ.get("LBS_PORT", "8666")))
    ap.add_argument("--das-port", type=int, default=int(os.environ.get("DAS_PORT", "8820")))
    ap.add_argument("--api-port", type=int, default=int(os.environ.get("API_PORT", "8667")))
    ap.add_argument("--mqtt-host", default=os.environ.get("MQTT_HOST"))
    ap.add_argument("--mqtt-port", type=int, default=int(os.environ.get("MQTT_PORT", "1883")))
    ap.add_argument("--mqtt-user", default=os.environ.get("MQTT_USER"))
    ap.add_argument("--mqtt-pass", default=os.environ.get("MQTT_PASS"))
    ap.add_argument("--poll-interval", type=float, default=float(os.environ.get("POLL_INTERVAL", "15.0")))
    ap.add_argument("--state-file", default=os.environ.get("STATE_FILE"))
    ap.add_argument("--room-names", default=os.environ.get("ROOM_NAMES"))
    ap.add_argument("--robot-ip", default=os.environ.get("ROBOT_IP"))
    ap.add_argument("--camera-port", type=int, default=int(os.environ.get("CAMERA_PORT", str(DEFAULT_CAMERA_PORT))))
    ap.add_argument("--camera-http-port", type=int, default=int(os.environ.get("CAMERA_HTTP_PORT", "0")))
    args = ap.parse_args()

    for req_name in ("serial", "vcode", "das_host", "mqtt_host"):
        if not getattr(args, req_name):
            ap.error(f"--{req_name.replace('_', '-')} (or matching env var) is required")

    room_names: dict[int, str] = {}
    if args.room_names:
        raw_map = json.loads(args.room_names)
        room_names = {int(k): str(v) for k, v in raw_map.items()}

    srv = LocalEzvizServer(
        serial=args.serial,
        vcode=args.vcode,
        das_host=args.das_host,
        bind_host=args.bind_host,
        lbs_port=args.lbs_port,
        das_port=args.das_port,
        api_port=args.api_port,
        state_file=args.state_file,
    )
    bridge = HaMqttBridge(
        srv,
        mqtt_host=args.mqtt_host,
        mqtt_port=args.mqtt_port,
        mqtt_user=args.mqtt_user,
        mqtt_pass=args.mqtt_pass,
        poll_interval=args.poll_interval,
        room_names=room_names,
        robot_ip=args.robot_ip,
        camera_port=args.camera_port,
        camera_http_port=args.camera_http_port,
    )
    await bridge.run()


if __name__ == "__main__":
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass
