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
import logging
import os
from typing import Any

import paho.mqtt.client as mqtt

from . import diagnostics, map_render
from .camera_stream import DEFAULT_CAMERA_PORT, HcNetSdkCameraClient, LocalCameraHttpServer
from .server import DeviceSession, LocalEzvizServer

_LOGGER = logging.getLogger(__name__)

CLEAN_MODES = ("sweep", "mop", "sweepAndMop", "sweepThenMop")
WATER_LEVELS = ("low", "middle", "high")
ROOM_SETTING_MODES = ("universal", "custom")
MOP_WASH_TRIGGERS = ("time", "region")
FAN_SPEED_MAP = {"quiet": "Quiet", "normal": "Normal", "strong": "Strong", "super": "Max"}
FAN_SPEED_REV = {v.lower(): k for k, v in FAN_SPEED_MAP.items()}
_HHMM_PATTERN = r"^$|^([01]\d|2[0-3]):[0-5]\d(:[0-5]\d)?$"


def map_ha_vacuum_state(task_data: dict[str, Any]) -> str:
    """Map RS2 QueryCurrentTask `data` to a Home Assistant MQTT vacuum state."""
    if not task_data:
        return "idle"
    if diagnostics.is_blocking_error(task_data):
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
        (
            f"homeassistant/sensor/ezviz_rs2_{sid}_battery/config",
            {
                "name": "Battery",
                "unique_id": f"ezviz_rs2_{sid}_battery",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.battery }}",
                "device_class": "battery",
                "unit_of_measurement": "%",
                "state_class": "measurement",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/sensor/ezviz_rs2_{sid}_last_error/config",
            {
                "name": "Last Error",
                "unique_id": f"ezviz_rs2_{sid}_last_error",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.last_error or 'None' }}",
                "icon": "mdi:alert-circle-outline",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/sensor/ezviz_rs2_{sid}_mop_loads/config",
            {
                "name": "Total Mop Loads",
                "unique_id": f"ezviz_rs2_{sid}_mop_loads",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.total_mop_loads }}",
                "icon": "mdi:counter",
                "state_class": "total_increasing",
                "entity_category": "diagnostic",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/sensor/ezviz_rs2_{sid}_mop_unloads/config",
            {
                "name": "Total Mop Unloads",
                "unique_id": f"ezviz_rs2_{sid}_mop_unloads",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.total_mop_unloads }}",
                "icon": "mdi:counter",
                "state_class": "total_increasing",
                "entity_category": "diagnostic",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/button/ezviz_rs2_{sid}_wash_mop/config",
            {
                "name": "Wash Mop",
                "unique_id": f"ezviz_rs2_{sid}_wash_mop",
                "command_topic": f"{base}/wash_mop",
                "payload_press": "start",
                "icon": "mdi:washing-machine",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/button/ezviz_rs2_{sid}_stop_wash_mop/config",
            {
                "name": "Stop Mop Wash",
                "unique_id": f"ezviz_rs2_{sid}_stop_wash_mop",
                "command_topic": f"{base}/wash_mop",
                "payload_press": "stop",
                "icon": "mdi:washing-machine-off",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/button/ezviz_rs2_{sid}_dry_mop/config",
            {
                "name": "Dry Mop",
                "unique_id": f"ezviz_rs2_{sid}_dry_mop",
                "command_topic": f"{base}/dry_mop",
                "payload_press": "start",
                "icon": "mdi:hair-dryer",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/button/ezviz_rs2_{sid}_stop_dry_mop/config",
            {
                "name": "Stop Mop Dry",
                "unique_id": f"ezviz_rs2_{sid}_stop_dry_mop",
                "command_topic": f"{base}/dry_mop",
                "payload_press": "stop",
                "icon": "mdi:hair-dryer-outline",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/switch/ezviz_rs2_{sid}_child_lock/config",
            {
                "name": "Station Child Lock",
                "unique_id": f"ezviz_rs2_{sid}_child_lock",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ 'ON' if value_json.child_lock else 'OFF' }}",
                "command_topic": f"{base}/set_child_lock",
                "icon": "mdi:lock-outline",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/switch/ezviz_rs2_{sid}_carpet_detection/config",
            {
                "name": "Carpet Detection",
                "unique_id": f"ezviz_rs2_{sid}_carpet_detection",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ 'ON' if value_json.carpet_detection else 'OFF' }}",
                "command_topic": f"{base}/set_carpet_detection",
                "icon": "mdi:rug",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/switch/ezviz_rs2_{sid}_carpet_boost/config",
            {
                "name": "Carpet Boost",
                "unique_id": f"ezviz_rs2_{sid}_carpet_boost",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ 'ON' if value_json.carpet_boost else 'OFF' }}",
                "command_topic": f"{base}/set_carpet_boost",
                "icon": "mdi:fan-plus",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/switch/ezviz_rs2_{sid}_pet_mode/config",
            {
                "name": "Pet Mode",
                "unique_id": f"ezviz_rs2_{sid}_pet_mode",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ 'ON' if value_json.pet_mode else 'OFF' }}",
                "command_topic": f"{base}/set_pet_mode",
                "icon": "mdi:paw",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/switch/ezviz_rs2_{sid}_do_not_disturb/config",
            {
                "name": "Do Not Disturb",
                "unique_id": f"ezviz_rs2_{sid}_do_not_disturb",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ 'ON' if value_json.do_not_disturb else 'OFF' }}",
                "command_topic": f"{base}/set_do_not_disturb",
                "icon": "mdi:sleep",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/number/ezviz_rs2_{sid}_voice_volume/config",
            {
                "name": "Voice Volume",
                "unique_id": f"ezviz_rs2_{sid}_voice_volume",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.voice_volume }}",
                "command_topic": f"{base}/set_voice_volume",
                "min": 0,
                "max": 100,
                "step": 10,
                "unit_of_measurement": "%",
                "icon": "mdi:volume-high",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/number/ezviz_rs2_{sid}_cleaning_passes/config",
            {
                "name": "Cleaning Passes",
                "unique_id": f"ezviz_rs2_{sid}_cleaning_passes",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.cleaning_passes }}",
                "command_topic": f"{base}/set_cleaning_passes",
                "min": 1,
                "max": 3,
                "step": 1,
                "icon": "mdi:repeat",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/number/ezviz_rs2_{sid}_mop_wash_interval/config",
            {
                "name": "Mop Wash Interval",
                "unique_id": f"ezviz_rs2_{sid}_mop_wash_interval",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.mop_wash_interval }}",
                "command_topic": f"{base}/set_mop_wash_interval",
                "min": 5,
                "max": 60,
                "step": 5,
                "unit_of_measurement": "min",
                "icon": "mdi:washing-machine",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/number/ezviz_rs2_{sid}_mop_drying_time/config",
            {
                "name": "Mop Drying Time",
                "unique_id": f"ezviz_rs2_{sid}_mop_drying_time",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.mop_drying_time }}",
                "command_topic": f"{base}/set_mop_drying_time",
                "min": 30,
                "max": 720,
                "step": 30,
                "unit_of_measurement": "min",
                "icon": "mdi:sun-thermometer-outline",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/number/ezviz_rs2_{sid}_dust_collection_frequency/config",
            {
                "name": "Dust Collection Frequency",
                "unique_id": f"ezviz_rs2_{sid}_dust_collection_frequency",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.dust_collection_frequency }}",
                "command_topic": f"{base}/set_dust_collection_frequency",
                "min": 1,
                "max": 10,
                "step": 1,
                "icon": "mdi:delete-clock-outline",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/text/ezviz_rs2_{sid}_dnd_start/config",
            {
                "name": "Do Not Disturb Start",
                "unique_id": f"ezviz_rs2_{sid}_dnd_start",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.dnd_start or '' }}",
                "command_topic": f"{base}/set_dnd_start",
                "pattern": _HHMM_PATTERN,
                "icon": "mdi:weather-night",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/text/ezviz_rs2_{sid}_dnd_end/config",
            {
                "name": "Do Not Disturb End",
                "unique_id": f"ezviz_rs2_{sid}_dnd_end",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.dnd_end or '' }}",
                "command_topic": f"{base}/set_dnd_end",
                "pattern": _HHMM_PATTERN,
                "icon": "mdi:weather-sunset-up",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/switch/ezviz_rs2_{sid}_dnd_resume/config",
            {
                "name": "Do Not Disturb Resume Cleaning",
                "unique_id": f"ezviz_rs2_{sid}_dnd_resume",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ 'ON' if value_json.dnd_resume else 'OFF' }}",
                "command_topic": f"{base}/set_dnd_resume",
                "icon": "mdi:play-pause",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/switch/ezviz_rs2_{sid}_off_peak_charging/config",
            {
                "name": "Off-Peak Charging",
                "unique_id": f"ezviz_rs2_{sid}_off_peak_charging",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ 'ON' if value_json.off_peak_charging else 'OFF' }}",
                "command_topic": f"{base}/set_off_peak_charging",
                "icon": "mdi:battery-clock-outline",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/text/ezviz_rs2_{sid}_off_peak_start/config",
            {
                "name": "Off-Peak Charging Start",
                "unique_id": f"ezviz_rs2_{sid}_off_peak_start",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.off_peak_start or '' }}",
                "command_topic": f"{base}/set_off_peak_start",
                "pattern": _HHMM_PATTERN,
                "icon": "mdi:battery-clock-outline",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/text/ezviz_rs2_{sid}_off_peak_end/config",
            {
                "name": "Off-Peak Charging End",
                "unique_id": f"ezviz_rs2_{sid}_off_peak_end",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.off_peak_end or '' }}",
                "command_topic": f"{base}/set_off_peak_end",
                "pattern": _HHMM_PATTERN,
                "icon": "mdi:battery-clock",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/switch/ezviz_rs2_{sid}_carpet_extra_clean/config",
            {
                "name": "Carpet Extra Clean",
                "unique_id": f"ezviz_rs2_{sid}_carpet_extra_clean",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ 'ON' if value_json.carpet_extra_clean else 'OFF' }}",
                "command_topic": f"{base}/set_carpet_extra_clean",
                "icon": "mdi:repeat-once",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/switch/ezviz_rs2_{sid}_carpet_cross_when_blocked/config",
            {
                "name": "Cross Carpet When Blocked",
                "unique_id": f"ezviz_rs2_{sid}_carpet_cross_when_blocked",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ 'ON' if value_json.carpet_cross_when_blocked else 'OFF' }}",
                "command_topic": f"{base}/set_carpet_cross_when_blocked",
                "icon": "mdi:debug-step-over",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/switch/ezviz_rs2_{sid}_smart_dirt_detection/config",
            {
                "name": "Smart Dirt Detection",
                "unique_id": f"ezviz_rs2_{sid}_smart_dirt_detection",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ 'ON' if value_json.smart_dirt_detection else 'OFF' }}",
                "command_topic": f"{base}/set_smart_dirt_detection",
                "icon": "mdi:magnify-scan",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/switch/ezviz_rs2_{sid}_debris_boost/config",
            {
                "name": "Debris Boost",
                "unique_id": f"ezviz_rs2_{sid}_debris_boost",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ 'ON' if value_json.debris_boost else 'OFF' }}",
                "command_topic": f"{base}/set_debris_boost",
                "icon": "mdi:grain",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/switch/ezviz_rs2_{sid}_deep_edge_cleaning/config",
            {
                "name": "Deep Edge Cleaning",
                "unique_id": f"ezviz_rs2_{sid}_deep_edge_cleaning",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ 'ON' if value_json.deep_edge_cleaning else 'OFF' }}",
                "command_topic": f"{base}/set_deep_edge_cleaning",
                "icon": "mdi:border-outside",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/switch/ezviz_rs2_{sid}_auto_dust_collection/config",
            {
                "name": "Automatic Dust Collection",
                "unique_id": f"ezviz_rs2_{sid}_auto_dust_collection",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ 'ON' if value_json.auto_dust_collection else 'OFF' }}",
                "command_topic": f"{base}/set_auto_dust_collection",
                "icon": "mdi:delete-sweep-outline",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/switch/ezviz_rs2_{sid}_auto_cleaning_solution/config",
            {
                "name": "Automatic Cleaning Solution",
                "unique_id": f"ezviz_rs2_{sid}_auto_cleaning_solution",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ 'ON' if value_json.auto_cleaning_solution else 'OFF' }}",
                "command_topic": f"{base}/set_auto_cleaning_solution",
                "icon": "mdi:bottle-tonic-outline",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/switch/ezviz_rs2_{sid}_brush_self_clean/config",
            {
                "name": "Rotating Brush Self-Clean",
                "unique_id": f"ezviz_rs2_{sid}_brush_self_clean",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ 'ON' if value_json.brush_self_clean else 'OFF' }}",
                "command_topic": f"{base}/set_brush_self_clean",
                "icon": "mdi:brush-outline",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/select/ezviz_rs2_{sid}_room_settings/config",
            {
                "name": "Room Settings Mode",
                "unique_id": f"ezviz_rs2_{sid}_room_settings",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.room_settings }}",
                "command_topic": f"{base}/set_room_settings",
                "options": list(ROOM_SETTING_MODES),
                "icon": "mdi:floor-plan",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/select/ezviz_rs2_{sid}_mop_wash_trigger/config",
            {
                "name": "Mop Wash Trigger",
                "unique_id": f"ezviz_rs2_{sid}_mop_wash_trigger",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.mop_wash_trigger }}",
                "command_topic": f"{base}/set_mop_wash_trigger",
                "options": list(MOP_WASH_TRIGGERS),
                "icon": "mdi:washing-machine",
                "entity_category": "config",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/button/ezviz_rs2_{sid}_collect_dust/config",
            {
                "name": "Collect Dust",
                "unique_id": f"ezviz_rs2_{sid}_collect_dust",
                "command_topic": f"{base}/collect_dust",
                "payload_press": "start",
                "icon": "mdi:delete-sweep-outline",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/button/ezviz_rs2_{sid}_empty_station_water/config",
            {
                "name": "Drain Station Water Tank",
                "unique_id": f"ezviz_rs2_{sid}_empty_station_water",
                "command_topic": f"{base}/empty_station_water",
                "payload_press": "start",
                "icon": "mdi:water-sync",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/binary_sensor/ezviz_rs2_{sid}_dnd_active/config",
            {
                "name": "Do Not Disturb Active",
                "unique_id": f"ezviz_rs2_{sid}_dnd_active",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ 'ON' if value_json.dnd_active else 'OFF' }}",
                "icon": "mdi:sleep",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/binary_sensor/ezviz_rs2_{sid}_base_self_clean/config",
            {
                "name": "Base Station Self-Clean",
                "unique_id": f"ezviz_rs2_{sid}_base_self_clean",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ 'ON' if value_json.base_self_clean else 'OFF' }}",
                "icon": "mdi:washing-machine",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/sensor/ezviz_rs2_{sid}_charging_status/config",
            {
                "name": "Charging Status",
                "unique_id": f"ezviz_rs2_{sid}_charging_status",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.charging_status or '' }}",
                "icon": "mdi:battery-clock-outline",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/sensor/ezviz_rs2_{sid}_relocation_failures/config",
            {
                "name": "Relocation Failures",
                "unique_id": f"ezviz_rs2_{sid}_relocation_failures",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.relocation_failures }}",
                "state_class": "measurement",
                "icon": "mdi:map-marker-question-outline",
                "entity_category": "diagnostic",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/sensor/ezviz_rs2_{sid}_last_error_time/config",
            {
                "name": "Last Error Time",
                "unique_id": f"ezviz_rs2_{sid}_last_error_time",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.last_error_time or '' }}",
                "icon": "mdi:clock-alert-outline",
                "entity_category": "diagnostic",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/sensor/ezviz_rs2_{sid}_last_clean_area/config",
            {
                "name": "Last Clean Area",
                "unique_id": f"ezviz_rs2_{sid}_last_clean_area",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.last_clean_area }}",
                "unit_of_measurement": "m²",
                "icon": "mdi:history",
                "device": device,
                **avail,
            },
        ),
        (
            f"homeassistant/sensor/ezviz_rs2_{sid}_last_clean_duration/config",
            {
                "name": "Last Clean Duration",
                "unique_id": f"ezviz_rs2_{sid}_last_clean_duration",
                "state_topic": f"{base}/attributes",
                "value_template": "{{ value_json.last_clean_duration }}",
                "unit_of_measurement": "s",
                "device_class": "duration",
                "icon": "mdi:timer-sand",
                "device": device,
                **avail,
            },
        ),
    ]


def build_room_button_payload(
    serial: str,
    room_id: int,
    room_name: str,
    *,
    sw_version: str = "",
    language: str = "en",
) -> tuple[str, dict[str, Any]]:
    sid = serial.lower()
    base = f"ezviz_rs2/{serial}"
    clean_name = diagnostics.decode_room_name(room_name, room_id, language)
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
        camera_sub_stream: bool = False,
        language: str = "en",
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
        self.camera_sub_stream = camera_sub_stream
        self.language = language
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
        _LOGGER.info("HA-MQTT connected to %s:%s (rc=%s)", self.mqtt_host, self.mqtt_port, rc)
        for sub in (
            "command",
            "set_fan_speed",
            "set_clean_mode",
            "set_water_level",
            "clean_rooms",
            "clean_zones",
            "clean_spot",
            "send_command",
            "refresh_camera",
            "wash_mop",
            "dry_mop",
            "set_child_lock",
            "set_carpet_detection",
            "set_carpet_boost",
            "set_pet_mode",
            "set_do_not_disturb",
            "set_dnd_start",
            "set_dnd_end",
            "set_dnd_resume",
            "set_dnd_window",
            "set_off_peak_charging",
            "set_off_peak_start",
            "set_off_peak_end",
            "set_carpet_extra_clean",
            "set_carpet_cross_when_blocked",
            "set_smart_dirt_detection",
            "set_debris_boost",
            "set_deep_edge_cleaning",
            "set_auto_dust_collection",
            "set_dust_collection_frequency",
            "set_auto_cleaning_solution",
            "set_brush_self_clean",
            "set_room_settings",
            "set_room_config",
            "set_mop_wash_trigger",
            "collect_dust",
            "empty_station_water",
            "set_voice_volume",
            "set_cleaning_passes",
            "set_mop_wash_interval",
            "set_mop_drying_time",
        ):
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
                topic, cfg = build_room_button_payload(
                    self.serial, rid, label, sw_version=sw, language=self.language
                )
                self.client.publish(topic, json.dumps(cfg), retain=True)
                self._published_room_buttons.add(rid)

    def _on_mqtt_message(self, _client: mqtt.Client, _ud: Any, msg: mqtt.MQTTMessage) -> None:
        payload = msg.payload.decode("utf-8", "replace").strip()
        _LOGGER.debug("HA-MQTT <- %s: %s", msg.topic, payload)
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
            elif topic == f"{self.base}/wash_mop":
                await self.server.wash_mop(payload.lower() or "start")
                await self.poll_once()
            elif topic == f"{self.base}/dry_mop":
                await self.server.dry_mop(payload.lower() or "start")
                await self.poll_once()
            elif topic == f"{self.base}/clean_spot":
                obj = json.loads(payload)
                await self.server.clean_spot(
                    int(obj["point_x"]),
                    int(obj["point_y"]),
                    radius=int(obj.get("radius", 15)),
                    fan_mode=obj.get("fan_mode", "normal"),
                    water_quantity=obj.get("water_quantity", "middle"),
                    clean_times=int(obj.get("clean_times", 1)),
                )
                await self.poll_once()
            elif topic == f"{self.base}/set_child_lock":
                await self.server.set_child_lock(payload.upper() in ("ON", "TRUE", "1"))
                self._publish_state()
            elif topic == f"{self.base}/set_carpet_detection":
                await self.server.set_carpet_detection(payload.upper() in ("ON", "TRUE", "1"))
                self._publish_state()
            elif topic == f"{self.base}/set_carpet_boost":
                await self.server.set_carpet_boost(payload.upper() in ("ON", "TRUE", "1"))
                self._publish_state()
            elif topic == f"{self.base}/set_pet_mode":
                await self.server.set_pet_mode(payload.upper() in ("ON", "TRUE", "1"))
                self._publish_state()
            elif topic == f"{self.base}/set_do_not_disturb":
                await self.server.set_do_not_disturb(payload.upper() in ("ON", "TRUE", "1"))
                self._publish_state()
            elif topic == f"{self.base}/set_dnd_start":
                await self.server.set_dnd_start_time(payload)
                self._publish_state()
            elif topic == f"{self.base}/set_dnd_end":
                await self.server.set_dnd_end_time(payload)
                self._publish_state()
            elif topic == f"{self.base}/set_dnd_resume":
                await self.server.set_dnd_resume(payload.upper() in ("ON", "TRUE", "1"))
                self._publish_state()
            elif topic == f"{self.base}/set_dnd_window":
                obj = json.loads(payload)
                await self.server.set_dnd_window(
                    enabled=obj.get("enabled"),
                    start_time=obj.get("start_time"),
                    end_time=obj.get("end_time"),
                    clean_continue=obj.get("clean_continue"),
                )
                self._publish_state()
            elif topic == f"{self.base}/set_off_peak_charging":
                await self.server.set_off_peak_charging(payload.upper() in ("ON", "TRUE", "1"))
                self._publish_state()
            elif topic == f"{self.base}/set_off_peak_start":
                await self.server.set_off_peak_start_time(payload)
                self._publish_state()
            elif topic == f"{self.base}/set_off_peak_end":
                await self.server.set_off_peak_end_time(payload)
                self._publish_state()
            elif topic == f"{self.base}/set_carpet_extra_clean":
                await self.server.set_carpet_extra_clean(payload.upper() in ("ON", "TRUE", "1"))
                self._publish_state()
            elif topic == f"{self.base}/set_carpet_cross_when_blocked":
                await self.server.set_carpet_cross_when_blocked(payload.upper() in ("ON", "TRUE", "1"))
                self._publish_state()
            elif topic == f"{self.base}/set_smart_dirt_detection":
                await self.server.set_smart_dirt_detection(payload.upper() in ("ON", "TRUE", "1"))
                self._publish_state()
            elif topic == f"{self.base}/set_debris_boost":
                await self.server.set_debris_boost(payload.upper() in ("ON", "TRUE", "1"))
                self._publish_state()
            elif topic == f"{self.base}/set_deep_edge_cleaning":
                await self.server.set_deep_edge_cleaning(payload.upper() in ("ON", "TRUE", "1"))
                self._publish_state()
            elif topic == f"{self.base}/set_auto_dust_collection":
                await self.server.set_auto_dust_collection(payload.upper() in ("ON", "TRUE", "1"))
                self._publish_state()
            elif topic == f"{self.base}/set_dust_collection_frequency":
                await self.server.set_dust_collection_frequency(int(float(payload)))
                self._publish_state()
            elif topic == f"{self.base}/set_auto_cleaning_solution":
                await self.server.set_auto_cleaning_solution(payload.upper() in ("ON", "TRUE", "1"))
                self._publish_state()
            elif topic == f"{self.base}/set_brush_self_clean":
                await self.server.set_brush_self_clean(payload.upper() in ("ON", "TRUE", "1"))
                self._publish_state()
            elif topic == f"{self.base}/set_room_settings" and payload in ROOM_SETTING_MODES:
                await self.server.set_room_settings_mode(payload)
                self._publish_state()
            elif topic == f"{self.base}/set_room_config":
                obj = json.loads(payload)
                await self.server.set_room_config(
                    int(obj["room_id"]),
                    fan_mode=obj.get("fan_mode"),
                    water_quantity=obj.get("water_quantity"),
                    clean_times=int(obj["clean_times"]) if obj.get("clean_times") is not None else None,
                )
                self._publish_state()
            elif topic == f"{self.base}/set_mop_wash_trigger" and payload in MOP_WASH_TRIGGERS:
                await self.server.set_mop_wash_trigger(payload)
                self._publish_state()
            elif topic == f"{self.base}/collect_dust":
                await self.server.collect_dust(payload.lower() or "start")
                await self.poll_once()
            elif topic == f"{self.base}/empty_station_water":
                await self.server.empty_station_water_tank(payload.lower() or "start")
                await self.poll_once()
            elif topic == f"{self.base}/set_voice_volume":
                await self.server.set_voice_volume(int(float(payload)))
                self._publish_state()
            elif topic == f"{self.base}/set_cleaning_passes":
                await self.server.set_clean_times(int(float(payload)))
                self._publish_state()
            elif topic == f"{self.base}/set_mop_wash_interval":
                await self.server.set_mop_wash_interval(int(float(payload)))
                self._publish_state()
            elif topic == f"{self.base}/set_mop_drying_time":
                await self.server.set_mop_drying_time(int(float(payload)))
                self._publish_state()
        except Exception as exc:
            _LOGGER.warning("HA-MQTT command error (%s=%s): %s", topic, payload, exc)

    def _get_camera_client(self) -> HcNetSdkCameraClient | None:
        ip = self.robot_ip_override or self.server.session.robot_ip
        if not ip:
            return None
        return HcNetSdkCameraClient(
            host=ip,
            password=self.server.session.vcode,
            port=self.camera_port,
            sub_stream=self.camera_sub_stream,
        )

    async def publish_camera_snapshot(self, *, max_age: float = 5.0) -> None:
        try:
            jpeg = await self.camera_server.get_snapshot(max_age=max_age)
            if jpeg:
                self.client.publish(f"{self.base}/camera", jpeg, retain=True)
                _LOGGER.debug("HA-MQTT -> published front camera snapshot (%d bytes)", len(jpeg))
        except Exception as exc:
            _LOGGER.warning("Front camera snapshot failed: %s", exc)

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
        bat = s.shadow.get("BatteryMgr/SurplusPower")
        if bat is None:
            bat = td.get("surplusPower")
        if isinstance(bat, (int, float)):
            state_obj["battery_level"] = int(bat)
        self.client.publish(f"{self.base}/state", json.dumps(state_obj), retain=True)

        desc = s.shadow.get("InfoMgr/DeviceDescription") or {}
        basic = (desc.get("basic") or {}) if isinstance(desc, dict) else {}
        perm = (basic.get("permanent") or {}) if isinstance(basic, dict) else {}
        runtime = (basic.get("runtime") or {}) if isinstance(basic, dict) else {}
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
        last_err = diagnostics.task_error_description(td)
        exc_info = td.get("exceptionInfo") if isinstance(td.get("exceptionInfo"), dict) else {}
        charge_info = td.get("chargingTaskInfo") if isinstance(td.get("chargingTaskInfo"), dict) else {}
        hist = s.last_clean_history if isinstance(s.last_clean_history, dict) else {}
        attrs = {
            "battery": int(bat) if isinstance(bat, (int, float)) else None,
            "current_task": td.get("currentTask", "unknown"),
            "pre_task": td.get("preTask", ""),
            "mop_status": td.get("mopStatus", "unknown"),
            "on_basestation": bool(td.get("isOnBasestation", False)),
            "charging": bool(td.get("inCharging", False)),
            "charging_status": charge_info.get("status"),
            "dnd_active": bool(td.get("inDNDMode", False)),
            "base_self_clean": bool(td.get("baseSelfClean", False)),
            "relocation_failures": td.get("relocationFailCount"),
            "clean_mode": td.get("cleanModeCfg") or s.shadow.get("SweeperCleanTask/SweepMopMode", ""),
            "total_mop_washes": perm.get("totalWashMopCount"),
            "total_mop_loads": perm.get("totalLoadMopCount"),
            "total_mop_unloads": perm.get("totalUnloadMopCount"),
            "wifi_signal": s.wifi_signal,
            "emmc_life": runtime.get("emmcLife"),
            "uptime": runtime.get("uptime"),
            "rooms": [
                {
                    "room_id": r["room_id"],
                    "name": self.room_names.get(
                        int(r["room_id"]),
                        diagnostics.decode_room_name(r["name"], r["room_id"], self.language),
                    ),
                }
                for r in s.room_list()
            ],
            "exception": td.get("exception", ""),
            "last_error": last_err,
            "last_error_time": exc_info.get("datetime"),
            "last_clean_area": hist.get("cleanArea") or hist.get("area"),
            "last_clean_duration": hist.get("cleanTime") or hist.get("duration") or td.get("taskDuration"),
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
            _LOGGER.debug("HA-MQTT poll QueryCurrentTask failed: %s", exc)

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.client.connect_async(self.mqtt_host, self.mqtt_port, keepalive=60)
        self.client.loop_start()
        await self.server.start()
        if self.camera_http_port > 0:
            port = await self.camera_server.start()
            _LOGGER.info("Camera HTTP server listening on %s:%s (/live.ts, /snapshot.jpg)", self.server.bind_host, port)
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
    ap.add_argument(
        "--camera-sub-stream",
        action="store_true",
        default=os.environ.get("CAMERA_SUB_STREAM", "").lower() in ("1", "true", "yes"),
    )
    ap.add_argument("--language", default=os.environ.get("LANGUAGE", "en"))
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
        camera_sub_stream=args.camera_sub_stream,
        language=args.language,
    )
    await bridge.run()


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        pass
