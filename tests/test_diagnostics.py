"""Unit tests for error code decoding, consumable parsing, and extended MQTT discovery."""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ezviz_local.diagnostics import (
    consumable_remaining_pct,
    error_description,
    extract_consumables,
)
from ezviz_local.ha_bridge import build_discovery_payloads


def test_error_description_codes_and_chinese():
    assert error_description("324") == "Clean water tank is empty"
    assert error_description("", "拖布盘安装失败") == "Mop pad installation failed"
    assert error_description("0") is None
    assert error_description("0x00000000") is None
    assert error_description("CR_CleanWaterBoxLow") == "Clean water tank is low"
    assert error_description("CR_DustBoxMissing") == "Dust box missing"
    assert error_description("999") == "Robot error 999"


def test_consumable_remaining_pct():
    assert consumable_remaining_pct(85) == 85
    assert consumable_remaining_pct({"remainingPercent": 42}) == 42
    assert consumable_remaining_pct({"workingTime": 25, "totalTime": 100}) == 75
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
