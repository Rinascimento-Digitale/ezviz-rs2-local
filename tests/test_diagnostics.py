"""Unit tests for error code decoding, consumable parsing, and extended MQTT discovery."""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ezviz_local.diagnostics import (
    consumable_remaining_pct,
    decode_room_name,
    error_description,
    extract_consumables,
    is_blocking_error,
    normalize_hhmmss,
    read_dnd_block,
    task_error_description,
)
from ezviz_local.ha_bridge import build_discovery_payloads


def test_error_description_codes_and_chinese():
    assert error_description("324") == "Clean water tank is empty"
    assert error_description("", "拖布盘安装失败") == "Mop pad installation failed"
    assert error_description("0") is None
    assert error_description("0x00000000") is None
    assert error_description("CR_CleanWaterBoxLow") == "Clean water tank is low"
    assert error_description("0xe000011d") == "Clean water tank is low"
    assert error_description("CR_DustBoxMissing") == "Dust box missing"
    assert error_description("999") == "Robot error 999"


def test_task_error_description_and_blocking():
    soft_warning = {
        "currentTask": "charging",
        "isOnBasestation": True,
        "exception": "CR_CleanWaterBoxLow",
        "exceptionCode": "0xe000011d",
        "exceptionInfo": {"desc": "清水箱水量低，请及时加水"},
    }
    assert is_blocking_error(soft_warning) is False
    assert task_error_description(soft_warning) == "Clean water tank is low"
    assert is_blocking_error({"exceptionCode": "0x00000000"}) is False
    assert task_error_description({"exceptionCode": "0x00000000"}) is None
    assert is_blocking_error({"exception": "324"}) is True
    assert task_error_description({"exception": "324"}) == "Clean water tank is empty"


def test_consumable_remaining_pct():
    assert consumable_remaining_pct(85) == 85
    assert consumable_remaining_pct({"remainingPercent": 42}) == 42
    assert consumable_remaining_pct({"workingTime": 25, "totalTime": 100}) == 75
    assert consumable_remaining_pct({"workingTime": 0, "totalTime": 3600}) == 100
    assert consumable_remaining_pct({"used": 120, "maxTime": 100}) == 0
    assert consumable_remaining_pct(None) is None


def test_extract_consumables():
    shadow = {
        "SweeperMgr/RotatingBrushWorkingTime": {"workingTime": 30, "totalTime": 300},
        "SweeperMgr/HepaWorkingTime": {"remainingPercent": 60},
    }
    res = extract_consumables(shadow)
    assert res["main_brush"] == 90
    assert res["hepa_filter"] == 60
    assert res["side_brush"] is None


def test_discovery_includes_station_switches_and_numbers():
    topics = {t for t, _ in build_discovery_payloads("AB1234567")}
    assert "homeassistant/camera/ezviz_rs2_ab1234567_front_camera/config" in topics
    assert "homeassistant/button/ezviz_rs2_ab1234567_wash_mop/config" in topics
    assert "homeassistant/button/ezviz_rs2_ab1234567_dry_mop/config" in topics
    assert "homeassistant/switch/ezviz_rs2_ab1234567_child_lock/config" in topics
    assert "homeassistant/switch/ezviz_rs2_ab1234567_carpet_boost/config" in topics
    assert "homeassistant/switch/ezviz_rs2_ab1234567_pet_mode/config" in topics
    assert "homeassistant/switch/ezviz_rs2_ab1234567_do_not_disturb/config" in topics
    assert "homeassistant/number/ezviz_rs2_ab1234567_voice_volume/config" in topics
    assert "homeassistant/number/ezviz_rs2_ab1234567_cleaning_passes/config" in topics
    assert "homeassistant/number/ezviz_rs2_ab1234567_mop_wash_interval/config" in topics
    assert "homeassistant/number/ezviz_rs2_ab1234567_mop_drying_time/config" in topics
    assert "homeassistant/sensor/ezviz_rs2_ab1234567_battery/config" in topics
    assert "homeassistant/sensor/ezviz_rs2_ab1234567_last_error/config" in topics
    assert "homeassistant/text/ezviz_rs2_ab1234567_dnd_start/config" in topics
    assert "homeassistant/text/ezviz_rs2_ab1234567_dnd_end/config" in topics
    assert "homeassistant/switch/ezviz_rs2_ab1234567_dnd_resume/config" in topics
    assert "homeassistant/switch/ezviz_rs2_ab1234567_off_peak_charging/config" in topics
    assert "homeassistant/text/ezviz_rs2_ab1234567_off_peak_start/config" in topics
    assert "homeassistant/text/ezviz_rs2_ab1234567_off_peak_end/config" in topics
    assert "homeassistant/switch/ezviz_rs2_ab1234567_carpet_extra_clean/config" in topics
    assert "homeassistant/switch/ezviz_rs2_ab1234567_smart_dirt_detection/config" in topics
    assert "homeassistant/select/ezviz_rs2_ab1234567_room_settings/config" in topics
    assert "homeassistant/select/ezviz_rs2_ab1234567_mop_wash_trigger/config" in topics
    assert "homeassistant/number/ezviz_rs2_ab1234567_dust_collection_frequency/config" in topics
    assert "homeassistant/binary_sensor/ezviz_rs2_ab1234567_dnd_active/config" in topics
    assert "homeassistant/sensor/ezviz_rs2_ab1234567_charging_status/config" in topics


def test_room_name_decoding_and_time_normalization():
    assert decode_room_name("#@KeT#", 75, "en") == "Living Room"
    assert decode_room_name("#@KeT#", 75, "it") == "Soggiorno"
    assert decode_room_name("#@KeT#2", 73, "it") == "Soggiorno 2"
    assert decode_room_name("#@FangJ#1", 64, "en") == "Room 1"
    assert decode_room_name("#@FangJ#1", 64, "it") == "Stanza 1"
    assert decode_room_name("Cucina", 10, "it") == "Cucina"
    assert normalize_hhmmss("22:00") == "22:00:00"
    assert normalize_hhmmss("8:05:30") == "08:05:30"
    assert consumable_remaining_pct({"rest": 75, "used": 25}) == 75
    ident, dnd = read_dnd_block({"SweeperMgr/RestPlan": {"plan": [{"enabled": True, "startTime": "22:00:00"}]}})
    assert ident == "RestPlan" and dnd["enabled"] is True and dnd["startTime"] == "22:00:00"
