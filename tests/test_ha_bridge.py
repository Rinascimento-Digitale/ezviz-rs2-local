"""Unit tests for Home Assistant MQTT Discovery bridge and map renderer."""
import base64
import gzip
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ezviz_local import map_render  # noqa: E402
from ezviz_local.ha_bridge import (  # noqa: E402
    HaMqttBridge,
    build_discovery_payloads,
    build_room_button_payload,
    map_ha_vacuum_state,
)


def test_map_ha_vacuum_state():
    assert map_ha_vacuum_state({"currentTask": "charging", "isOnBasestation": True}) == "docked"
    assert map_ha_vacuum_state({"currentTask": "clean", "isOnBasestation": False}) == "cleaning"
    assert map_ha_vacuum_state({"currentTask": "sweepAndMop", "isOnBasestation": False}) == "cleaning"
    assert map_ha_vacuum_state({"currentTask": "paused", "isOnBasestation": False}) == "paused"
    assert map_ha_vacuum_state({"currentTask": "recharge", "isOnBasestation": False}) == "returning"
    assert map_ha_vacuum_state({"currentTask": "charging", "exception": "324"}) == "error"
    assert (
        map_ha_vacuum_state(
            {
                "currentTask": "charging",
                "isOnBasestation": True,
                "exception": "CR_CleanWaterBoxLow",
                "exceptionCode": "0xe000011d",
            }
        )
        == "docked"
    )
    assert map_ha_vacuum_state({"currentTask": "charging", "exceptionCode": "0x00000000"}) == "docked"
    assert map_ha_vacuum_state({}) == "idle"


def test_discovery_payloads_include_camera_and_selects():
    payloads = dict(build_discovery_payloads("AB1234567", sw_version="V1.918.503"))
    assert "homeassistant/vacuum/ezviz_rs2_ab1234567/config" in payloads
    assert "homeassistant/camera/ezviz_rs2_ab1234567_map/config" in payloads
    assert "homeassistant/select/ezviz_rs2_ab1234567_clean_mode/config" in payloads
    assert "homeassistant/select/ezviz_rs2_ab1234567_water_level/config" in payloads
    vac_cfg = payloads["homeassistant/vacuum/ezviz_rs2_ab1234567/config"]
    assert "send_command" in vac_cfg["supported_features"]


def test_room_button_and_parser():
    topic, cfg = build_room_button_payload("AB1234567", 64, "#@FangJ#1")
    assert topic == "homeassistant/button/ezviz_rs2_ab1234567_room_64/config"
    assert cfg["name"] == "Clean Room 1"
    assert cfg["payload_press"] == "[64]"
    _, cfg_it = build_room_button_payload("AB1234567", 75, "#@KeT#", language="it")
    assert cfg_it["name"] == "Clean Soggiorno"
    assert HaMqttBridge._parse_room_ids("[64, 67]") == [64, 67]
    assert HaMqttBridge._parse_room_ids("64, 67") == [64, 67]
    assert HaMqttBridge._parse_room_ids('{"room_ids":[73]}') == [73]


def test_map_decode_and_png_render():
    # 10x10 grid with floor ('S' = 18 = 0b010_010 -> floor, floor) and wall ('J' = 9 = 0b001_001 -> wall, wall)
    map_layer = {
        "x": 100,
        "y": 200,
        "w": 10,
        "h": 10,
        "chargerX": 105,
        "chargerY": 205,
        "mapData": "J(5)S(40)J(5)",
    }
    poly_gz = base64.b64encode(gzip.compress(b"101,201;5,0;0,5;-5,0")).decode("ascii")
    region_layer = {"mapID": 3, "room": [{"roomID": 64, "roomName": "#@FangJ#1", "coordinate": poly_gz}]}
    path_layer = {"pathData": "102,202;104,204", "currentPosition": {"x": 104, "y": 204, "degree": 90}}

    grid = map_render.decode_grid(map_layer)
    assert grid is not None and grid.floor and grid.wall
    rooms = map_render.decode_rooms(region_layer)
    assert 64 in rooms and len(rooms[64].points) == 4
    cal = map_render.calibration_points(grid)
    assert len(cal) == 3

    png = map_render.render_map_png(map_layer, region_layer, path_layer)
    assert png is not None and png[:8] == b"\x89PNG\r\n\x1a\n"
