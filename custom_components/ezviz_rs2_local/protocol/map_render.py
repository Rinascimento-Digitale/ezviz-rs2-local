"""Decode EZVIZ RS2 occupancy maps, room outlines, and paths, and render to PNG.

Zero Home Assistant imports; outputs PNG bytes suitable for MQTT Camera
entities and calibration points compatible with Lovelace map cards.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import gzip
import io
import math
import re
from typing import Any, Mapping

from PIL import Image, ImageDraw

_B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
_B64_VAL = {ch: i for i, ch in enumerate(_B64)}
_RLE_RE = re.compile(r"(.)\((\d+)\)")

DEFAULT_SCALE = 4
DEFAULT_PADDING = 10

ROOM_PALETTE = [
    (74, 144, 226),
    (80, 184, 131),
    (224, 152, 72),
    (168, 118, 212),
    (217, 107, 128),
    (76, 178, 196),
    (198, 174, 82),
    (132, 165, 98),
]


@dataclass
class Grid:
    x: int
    y: int
    w: int
    h: int
    floor: list[tuple[int, int, int]] = field(default_factory=list)
    wall: list[tuple[int, int, int]] = field(default_factory=list)
    obstacle: list[tuple[int, int, int]] = field(default_factory=list)


@dataclass
class RoomOutline:
    room_id: int
    name: str
    points: list[tuple[float, float]]


def unzip_b64(value: str | None) -> str | None:
    if not value or not isinstance(value, str):
        return None
    try:
        raw = base64.b64decode(value)
    except Exception:
        return None
    if raw[:2] != b"\x1f\x8b":
        return None
    try:
        return gzip.decompress(raw).decode("utf-8", "replace")
    except Exception:
        return None


def _append_run(bucket: list[list[int]], x: int, y: int) -> None:
    if bucket and bucket[-1][1] == y and bucket[-1][0] + bucket[-1][2] == x:
        bucket[-1][2] += 1
    else:
        bucket.append([x, y, 1])


def decode_grid(layer: Mapping[str, Any] | None) -> Grid | None:
    if not isinstance(layer, Mapping):
        return None
    try:
        x, y, w, h = int(layer["x"]), int(layer["y"]), int(layer["w"]), int(layer["h"])
    except (KeyError, TypeError, ValueError):
        return None
    if w <= 0 or h <= 0:
        return None
    data = layer.get("mapData")
    if not isinstance(data, str) or not data:
        return None

    unzipped = unzip_b64(data)
    kinds: list[str | None] = []
    if unzipped is not None:
        for ch in unzipped:
            code = ord(ch)
            if code & 4:
                kinds.append("floor")
            elif code & 2:
                kinds.append("wall")
            elif code & 8:
                kinds.append("obstacle")
            else:
                kinds.append(None)
    else:
        expanded = _RLE_RE.sub(lambda m: m.group(1) * int(m.group(2)), data)
        for ch in expanded:
            v = _B64_VAL.get(ch, 0)
            for part in ((v >> 3) & 7, v & 7):
                kinds.append("floor" if part == 2 else ("wall" if part == 1 else None))

    buckets: dict[str, list[list[int]]] = {"floor": [], "wall": [], "obstacle": []}
    for idx, kind in enumerate(kinds[: w * h]):
        if kind is not None:
            _append_run(buckets[kind], x + idx % w, y + idx // w)
    return Grid(
        x=x,
        y=y,
        w=w,
        h=h,
        floor=[tuple(r) for r in buckets["floor"]],  # type: ignore[misc]
        wall=[tuple(r) for r in buckets["wall"]],  # type: ignore[misc]
        obstacle=[tuple(r) for r in buckets["obstacle"]],  # type: ignore[misc]
    )


def decode_polyline(value: str | None) -> list[list[tuple[float, float]]]:
    """Decode `x,y;x,y|...` (plain absolute or gzip+b64 delta-encoded)."""
    if not value or not isinstance(value, str):
        return []
    absolute = "," in value
    text = value if absolute else unzip_b64(value)
    if not text:
        return []
    segments: list[list[tuple[float, float]]] = []
    cx = cy = 0.0
    first = True
    for seg_str in text.split("|"):
        pts: list[tuple[float, float]] = []
        for pair in seg_str.split(";"):
            pair = pair.strip()
            if not pair or "," not in pair:
                continue
            xs, _, ys = pair.partition(",")
            try:
                vx, vy = float(xs), float(ys)
            except ValueError:
                continue
            if absolute or first:
                cx, cy = vx, vy
                first = False
            else:
                cx += vx
                cy += vy
            pts.append((cx, cy))
        if pts:
            segments.append(pts)
    return segments


def decode_rooms(region_layer: Mapping[str, Any] | None) -> dict[int, RoomOutline]:
    if not isinstance(region_layer, Mapping):
        return {}
    rooms: dict[int, RoomOutline] = {}
    for item in region_layer.get("room") or []:
        if not isinstance(item, Mapping):
            continue
        try:
            rid = int(item["roomID"])
        except (KeyError, TypeError, ValueError):
            continue
        name = str(item.get("roomName") or f"Room {rid}")
        segs = decode_polyline(item.get("coordinate"))
        pts = [p for seg in segs for p in seg]
        rooms[rid] = RoomOutline(room_id=rid, name=name, points=pts)
    return rooms


def calibration_points(
    grid: Grid | None, *, scale: int = DEFAULT_SCALE, padding: int = DEFAULT_PADDING
) -> list[dict[str, dict[str, float]]]:
    """Return 3 calibration points for Xiaomi Vacuum Map Card."""
    if grid is None:
        return []
    min_x, min_y = grid.x - padding, grid.y - padding
    corners = (
        (grid.x, grid.y),
        (grid.x + grid.w, grid.y),
        (grid.x, grid.y + grid.h),
    )
    return [
        {
            "vacuum": {"x": float(cx), "y": float(cy)},
            "map": {"x": float((cx - min_x) * scale), "y": float((cy - min_y) * scale)},
        }
        for cx, cy in corners
    ]


def render_map_png(
    map_layer: Mapping[str, Any] | None,
    region_layer: Mapping[str, Any] | None = None,
    path_layer: Mapping[str, Any] | None = None,
    *,
    scale: int = DEFAULT_SCALE,
    padding: int = DEFAULT_PADDING,
    grid: Grid | None = None,
) -> bytes | None:
    """Render map + rooms + path + charger + robot into PNG bytes."""
    if grid is None:
        grid = decode_grid(map_layer)
    if grid is None:
        return None

    min_x = grid.x - padding
    min_y = grid.y - padding
    width = (grid.w + 2 * padding) * scale
    height = (grid.h + 2 * padding) * scale

    img = Image.new("RGB", (width, height), (20, 24, 32))
    draw = ImageDraw.Draw(img, "RGBA")

    def to_px(px: float, py: float) -> tuple[float, float]:
        return ((px - min_x) * scale, (py - min_y) * scale)

    # 1. Floor & obstacles
    for rx, ry, rlen in grid.floor:
        x0, y0 = to_px(rx, ry)
        draw.rectangle([x0, y0, x0 + rlen * scale - 1, y0 + scale - 1], fill=(48, 60, 78, 255))

    # 2. Room polygons
    rooms = decode_rooms(region_layer)
    for idx, rid in enumerate(sorted(rooms)):
        room = rooms[rid]
        if len(room.points) >= 3:
            poly = [to_px(px, py) for px, py in room.points]
            col = ROOM_PALETTE[idx % len(ROOM_PALETTE)]
            draw.polygon(poly, fill=(*col, 95), outline=(*col, 210))

    # 3. Walls & obstacles on top
    for rx, ry, rlen in grid.wall:
        x0, y0 = to_px(rx, ry)
        draw.rectangle([x0, y0, x0 + rlen * scale - 1, y0 + scale - 1], fill=(215, 224, 238, 255))
    for rx, ry, rlen in grid.obstacle:
        x0, y0 = to_px(rx, ry)
        draw.rectangle([x0, y0, x0 + rlen * scale - 1, y0 + scale - 1], fill=(235, 165, 65, 255))

    # 4. Cleaning path
    if isinstance(path_layer, Mapping):
        for seg in decode_polyline(path_layer.get("pathData")):
            if len(seg) >= 2:
                pts = [to_px(px, py) for px, py in seg]
                draw.line(pts, fill=(130, 225, 255, 220), width=max(1, scale // 2))

    # 5. Charger marker
    if isinstance(map_layer, Mapping) and "chargerX" in map_layer and "chargerY" in map_layer:
        try:
            cx, cy = to_px(float(map_layer["chargerX"]), float(map_layer["chargerY"]))
            r = max(4, int(scale * 1.6))
            draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(46, 204, 113, 255), outline=(255, 255, 255, 255), width=2)
        except (TypeError, ValueError):
            pass

    # 6. Robot marker + heading
    if isinstance(path_layer, Mapping) and isinstance(path_layer.get("currentPosition"), Mapping):
        pos = path_layer["currentPosition"]
        try:
            rx, ry = to_px(float(pos["x"]), float(pos["y"]))
            r = max(5, int(scale * 1.9))
            draw.ellipse([rx - r, ry - r, rx + r, ry + r], fill=(56, 189, 248, 255), outline=(255, 255, 255, 255), width=2)
            deg = float(pos.get("degree", 0))
            rad = math.radians(deg)
            draw.line([rx, ry, rx + math.cos(rad) * r * 1.4, ry + math.sin(rad) * r * 1.4], fill=(255, 255, 255, 255), width=2)
        except (KeyError, TypeError, ValueError):
            pass

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
