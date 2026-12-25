"""Error code decoding, room name translation, and setting helpers for EZVIZ RS2."""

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
    "0xe000011d": "Clean water tank is low",
    "0xe0010025": "Wheel is suspended, place robot on the ground",
}

NON_BLOCKING_EXCEPTIONS: frozenset[str] = frozenset({
    "CR_CleanWaterBoxLow",
    "0xe000011d",
})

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
    "清水箱水量低，请及时加水": "CR_CleanWaterBoxLow",
}

_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_PRESET_ROOM_RE = re.compile(r"^(#@\w+#)(\d*)$")
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")

ROOM_NAMES: dict[str, dict[str, str]] = {
    "en": {
        "#@CanT#": "Dining Room",
        "#@ChongWJ#": "Pet Room",
        "#@ChongWQ#": "Pet Area",
        "#@ChuCJ#": "Storage Room",
        "#@ChuF#": "Kitchen",
        "#@ChuWJ#": "Storage Room",
        "#@CiW#": "Secondary Bedroom",
        "#@ErTF#": "Kid's Room",
        "#@FangJ#": "Room",
        "#@GuoD#": "Passage",
        "#@JianSF#": "Fitness Room",
        "#@KeF#": "Guest Room",
        "#@KeT#": "Living Room",
        "#@QuY#": "Area",
        "#@ShuF#": "Study Room",
        "#@TatTM#": "Tatami",
        "#@WeiSJ#": "Washing Room",
        "#@WeiYJ#": "Bathroom",
        "#@WoDJ#": "My Home",
        "#@WoS#": "Bedroom",
        "#@XiYF#": "Laundry Room",
        "#@XuanG#": "Hallway",
        "#@YangGF#": "Sun Room",
        "#@YangT#": "Balcony",
        "#@YiMJ#": "Cloakroom",
        "#@YuLF#": "Amusement Room",
        "#@ZhuW#": "Master Bedroom",
        "#@ZouL#": "Corridor",
    },
    "it": {
        "#@CanT#": "Sala da pranzo",
        "#@ChongWJ#": "Stanza animali",
        "#@ChongWQ#": "Area animali",
        "#@ChuCJ#": "Ripostiglio",
        "#@ChuF#": "Cucina",
        "#@ChuWJ#": "Sgabuzzino",
        "#@CiW#": "Camera secondaria",
        "#@ErTF#": "Cameretta",
        "#@FangJ#": "Stanza",
        "#@GuoD#": "Passaggio",
        "#@JianSF#": "Palestra",
        "#@KeF#": "Stanza ospiti",
        "#@KeT#": "Soggiorno",
        "#@QuY#": "Area",
        "#@ShuF#": "Studio",
        "#@TatTM#": "Tatami",
        "#@WeiSJ#": "Lavanderia",
        "#@WeiYJ#": "Bagno",
        "#@WoDJ#": "Casa",
        "#@WoS#": "Camera da letto",
        "#@XiYF#": "Lavanderia",
        "#@XuanG#": "Ingresso",
        "#@YangGF#": "Veranda",
        "#@YangT#": "Balcone",
        "#@YiMJ#": "Guardaroba",
        "#@YuLF#": "Stanza giochi",
        "#@ZhuW#": "Camera principale",
        "#@ZouL#": "Corridoio",
    },
}

CONSUMABLE_KEYS: tuple[tuple[str, str, str], ...] = (
    ("main_brush", "Main Brush", "RotatingBrushWorkingTime"),
    ("side_brush", "Side Brush", "EdgeBrushWorkingTime"),
    ("hepa_filter", "HEPA Filter", "HepaWorkingTime"),
    ("mop_pads", "Mop Pads", "MopWorkingTime"),
    ("dust_bag", "Dust Bag", "DustBagWorkingTime"),
    ("sensors_care", "Sensors Care", "SensorWorkingTime"),
    ("dirty_water_filter", "Dirty Water Filter", "SewageTankFilterWorkingTime"),
    ("cleaning_solution", "Cleaning Solution", "CleaningSolutionStatus"),
)

_STATUS_PREFIXES = ("clean_mop_", "dry_mop_", "collect_", "empty_")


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


def _clean_code(value: Any) -> str:
    text = str(value or "").strip()
    return "" if text in ("", "0", "0x00000000") else text


def is_blocking_error(task_data: Mapping[str, Any]) -> bool:
    """Return True if task_data carries a blocking robot error (not a soft warning)."""
    exc = _clean_code(task_data.get("exception"))
    code = _clean_code(task_data.get("exceptionCode"))
    if not exc and not code:
        return False
    if exc in NON_BLOCKING_EXCEPTIONS or code in NON_BLOCKING_EXCEPTIONS:
        return False
    return True


def task_error_description(task_data: Mapping[str, Any]) -> str | None:
    """Decode exception/exceptionCode/exceptionInfo from a QueryCurrentTask payload."""
    exc = _clean_code(task_data.get("exception"))
    code = _clean_code(task_data.get("exceptionCode"))
    info = task_data.get("exceptionInfo")
    desc = task_data.get("exceptionDesc") or (info.get("desc") if isinstance(info, Mapping) else None)
    if exc and exc in ERROR_CODES:
        return ERROR_CODES[exc]
    if code and code in ERROR_CODES:
        return ERROR_CODES[code]
    return error_description(exc or code, desc)


def decode_room_name(raw_name: Any, room_id: Any, language: str | None = "en") -> str:
    """Decode an EZVIZ preset room code (e.g. ``#@KeT#`` -> ``Living Room``)."""
    lang = str(language or "en").split("-")[0].split("_")[0].lower()
    table = ROOM_NAMES.get(lang, ROOM_NAMES["en"])
    fallback_word = table.get("#@FangJ#", "Room")
    text = str(raw_name or "").strip()
    if not text:
        return f"{fallback_word} {room_id}"
    if text in table:
        return table[text]
    m = _PRESET_ROOM_RE.match(text)
    if m:
        base = table.get(m.group(1)) or ROOM_NAMES["en"].get(m.group(1))
        idx = m.group(2)
        if base:
            return f"{base} {idx}" if idx else base
        return f"{fallback_word} {idx or room_id}"
    return text


def normalize_hhmmss(value: str) -> str:
    """Validate and normalize ``HH:MM`` or ``HH:MM:SS`` into ``HH:MM:SS``."""
    m = _TIME_RE.match(str(value or "").strip())
    if not m:
        raise ValueError(f"Invalid time string (expected HH:MM or HH:MM:SS): {value!r}")
    hh, mm, ss = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
        raise ValueError(f"Time out of range: {value!r}")
    return f"{hh:02d}:{mm:02d}:{ss:02d}"


def normalize_station_status(value: Any) -> str | None:
    """Normalize vendor base-station status strings to concise lowercase labels."""
    if isinstance(value, bool):
        return "installed" if value else "not_installed"
    if value in (None, ""):
        return None
    norm = re.sub(r"(?<!^)(?=[A-Z])", "_", str(value)).casefold()
    for prefix in _STATUS_PREFIXES:
        if norm.startswith(prefix):
            norm = norm[len(prefix) :]
            break
    aliases = {
        "working": "running",
        "washing": "running",
        "drying": "running",
        "collecting": "running",
        "none": "idle",
        "stop": "idle",
        "stopped": "idle",
        "failed": "error",
        "fail": "error",
    }
    return aliases.get(norm, norm)


def read_dnd_block(shadow: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """Return ``(identifier, entry_dict)`` for the active DND shadow feature.

    Supports ``RestPlan`` (RS20), ``RestMode`` (RE4/RS2), and ``DayNightRestMode``.
    """
    rest_plan = shadow.get("SweeperMgr/RestPlan")
    if isinstance(rest_plan, Mapping):
        plan = rest_plan.get("plan")
        if isinstance(plan, list) and plan and isinstance(plan[0], Mapping):
            return "RestPlan", dict(plan[0])
        return "RestPlan", {}
    for ident in ("RestMode", "DayNightRestMode"):
        block = shadow.get(f"SweeperMgr/{ident}")
        if isinstance(block, Mapping):
            return ident, dict(block)
    return "RestMode", {}


def read_clean_plans(shadow: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return list of cleaning schedules from ``SweeperCleanTask/CleanPlan``."""
    block = shadow.get("SweeperCleanTask/CleanPlan")
    plans = block.get("Plan") if isinstance(block, Mapping) else None
    if not isinstance(plans, list):
        return []
    return [dict(p) for p in plans if isinstance(p, Mapping) and p.get("planID") is not None]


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
        if "rest" in value and "used" in value:
            try:
                rest, used = float(value["rest"]), float(value["used"])
                total = rest + used
                return max(0, min(100, int(round((rest / total) * 100.0)))) if total > 0 else 0
            except (TypeError, ValueError):
                pass
        used = next(
            (value[k] for k in ("workingTime", "usedTime", "used") if k in value and value[k] is not None),
            None,
        )
        total = next(
            (value[k] for k in ("totalTime", "maxTime", "life") if k in value and value[k] is not None),
            None,
        )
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
