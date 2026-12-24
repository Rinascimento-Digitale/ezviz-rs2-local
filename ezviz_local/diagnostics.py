"""Error code decoding and consumable health helpers for EZVIZ RS2."""

from __future__ import annotations

import re
from typing import Any, Mapping

ERROR_CODES: dict[str, str] = {
    "201": "Mop pad installation failed",
    "301": "Side brush is tangled",
    "302": "Main brush is tangled",
    "316": "Dirty water tank is full",
    "321": "Mop pad fell off",
    "324": "Clean water tank is empty",
    "404": "Robot is stuck",
    "405": "Docking failed in front of the station",
    "406": "Could not relocate on the map",
    "407": "Base station communication error",
    "411": "Could not find the station to dock",
    "413": "Docking failed (did not start from the station)",
    "414": "Leaving the station is blocked",
    "CR_CleanWaterBoxLow": "Clean water tank is low",
    "0xe0010025": "Wheel is suspended, place robot on the ground",
}

_CHINESE_ERRORS: dict[str, str] = {
    "拖布盘安装失败": "201",
    "边刷被缠绕": "301",
    "滚刷缠绕": "302",
    "污水箱满水": "316",
    "拖布盘脱落异常": "321",
    "清水箱缺水": "324",
    "主机被困": "404",
    "在基站前回充失败": "405",
    "重定位失败": "406",
    "基站通信连接异常": "407",
    "不在基站前回充失败": "411",
    "没有从基站出发回充失败": "413",
    "出基站被阻挡": "414",
}

_CJK_RE = re.compile(r"[\u3400-\u9fff]")

CONSUMABLE_KEYS: tuple[tuple[str, str, str], ...] = (
    ("main_brush", "Main Brush", "RotatingBrushWorkingTime"),
    ("side_brush", "Side Brush", "EdgeBrushWorkingTime"),
    ("hepa_filter", "HEPA Filter", "HepaWorkingTime"),
    ("mop_pads", "Mop Pads", "MopWorkingTime"),
    ("sensors_care", "Sensors Care", "SensorWorkingTime"),
    ("dirty_water_filter", "Dirty Water Filter", "SewageTankFilterWorkingTime"),
)


def error_description(code: Any, description: Any = None) -> str | None:
    """Return a human-readable English description for an RS2 error code."""
    code_text = str(code or "").strip()
    desc_text = str(description or "").strip()
    if code_text in ("0", "0x00000000"):
        code_text = ""
    if not code_text and not desc_text:
        return None
    if code_text in ERROR_CODES:
        return ERROR_CODES[code_text]
    if desc_text in _CHINESE_ERRORS:
        return ERROR_CODES[_CHINESE_ERRORS[desc_text]]
    if desc_text and not _CJK_RE.search(desc_text):
        return desc_text
    if code_text.startswith("CR_"):
        words = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", code_text[3:]).lower()
        return words[:1].upper() + words[1:]
    return f"Robot error {code_text}" if code_text else "Robot error"


def consumable_remaining_pct(value: Any) -> int | None:
    """Extract remaining life percentage (0..100) from a shadow consumable entry."""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(0, min(100, int(round(value))))
    if isinstance(value, Mapping):
        if "remainingPercent" in value and isinstance(value["remainingPercent"], (int, float)):
            return max(0, min(100, int(round(value["remainingPercent"]))))
        if "percent" in value and isinstance(value["percent"], (int, float)):
            return max(0, min(100, int(round(value["percent"]))))
        used = value.get("workingTime") or value.get("usedTime") or value.get("used")
        total = value.get("totalTime") or value.get("maxTime") or value.get("life")
        if isinstance(used, (int, float)) and isinstance(total, (int, float)) and total > 0:
            pct = (1.0 - (float(used) / float(total))) * 100.0
            return max(0, min(100, int(round(pct))))
    return None


def find_shadow_by_identifier(shadow: Mapping[str, Any], identifier: str) -> Any:
    """Return the first shadow value whose ``domain/identifier`` ends with ``identifier``."""
    suffix = f"/{identifier}"
    for key, val in shadow.items():
        if key == identifier or key.endswith(suffix):
            return val
    return None


def extract_consumables(shadow: Mapping[str, Any]) -> dict[str, int | None]:
    """Return ``{key: remaining_pct}`` for all known RS2 consumables."""
    return {
        key: consumable_remaining_pct(find_shadow_by_identifier(shadow, ident))
        for key, _label, ident in CONSUMABLE_KEYS
    }
