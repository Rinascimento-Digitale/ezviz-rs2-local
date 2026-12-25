"""Constants for the EZVIZ RS2 Local integration."""

from __future__ import annotations

DOMAIN = "ezviz_rs2_local"

CONF_SERIAL = "serial"
CONF_VCODE = "vcode"
CONF_DAS_HOST = "das_host"
CONF_LBS_PORT = "lbs_port"
CONF_DAS_PORT = "das_port"
CONF_POLL_INTERVAL = "poll_interval"
CONF_ROBOT_IP = "robot_ip"
CONF_CAMERA_PORT = "camera_port"
CONF_CAMERA_SUB_STREAM = "camera_sub_stream"

DEFAULT_LBS_PORT = 8666
DEFAULT_DAS_PORT = 8820
DEFAULT_POLL_INTERVAL = 15
DEFAULT_CAMERA_PORT = 8000

CLEAN_MODES = ("sweep", "mop", "sweepAndMop", "sweepThenMop")
WATER_LEVELS = ("low", "middle", "high")
ROOM_SETTING_MODES = ("universal", "custom")
MOP_WASH_TRIGGERS = ("time", "region")
FAN_SPEEDS = {
    "quiet": "Quiet",
    "normal": "Normal",
    "strong": "Strong",
    "super": "Max",
}
FAN_SPEED_REV = {v.lower(): k for k, v in FAN_SPEEDS.items()}

SERVICE_CLEAN_ROOMS = "clean_rooms"
SERVICE_CLEAN_ZONES = "clean_zones"
SERVICE_CLEAN_SPOT = "clean_spot"
SERVICE_SET_DND_WINDOW = "set_dnd_window"
SERVICE_SET_ROOM_CONFIG = "set_room_config"

PLATFORMS = (
    "vacuum",
    "camera",
    "select",
    "switch",
    "number",
    "time",
    "sensor",
    "binary_sensor",
    "button",
)
