"""Pure validation helpers for persisted editor window layout values."""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Optional, Tuple


_GEOMETRY_RE = re.compile(r"(\d+)x(\d+)([+-])(\d+)([+-])(\d+)\Z")


def parse_geometry(value: object) -> Optional[Tuple[int, int, bool, int, bool, int]]:
    """Parse Tk ``WIDTHxHEIGHT+X+Y`` geometry.

    Return ``(width, height, x_is_negative, x_offset, y_is_negative,
    y_offset)``. Tk interprets a negative offset from the right or bottom
    edge, so the sign is retained separately (including for ``-0``).
    """
    if not isinstance(value, str):
        return None
    match = _GEOMETRY_RE.fullmatch(value)
    if match is None:
        return None
    try:
        width, height, x_offset, y_offset = (
            int(match.group(1)), int(match.group(2)),
            int(match.group(4)), int(match.group(6)),
        )
    except (ValueError, OverflowError):
        return None
    if width <= 0 or height <= 0:
        return None
    return (
        width,
        height,
        match.group(3) == "-",
        x_offset,
        match.group(5) == "-",
        y_offset,
    )


def _positive_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def validate_window_geometry(
    value: object,
    screen_width: int,
    screen_height: int,
    min_width: int = 1050,
    min_height: int = 680,
) -> Optional[str]:
    """Return canonical geometry when it meets size and screen bounds."""
    if not all(_positive_int(item) for item in
               (screen_width, screen_height, min_width, min_height)):
        return None
    parsed = parse_geometry(value)
    if parsed is None:
        return None
    width, height, x_negative, x_offset, y_negative, y_offset = parsed
    if width < min_width or height < min_height:
        return None
    x = screen_width - width - x_offset if x_negative else x_offset
    y = screen_height - height - y_offset if y_negative else y_offset
    if x < 0 or y < 0 or x + width > screen_width or y + height > screen_height:
        return None
    x_sign = "-" if x_negative else "+"
    y_sign = "-" if y_negative else "+"
    return "{}x{}{}{}{}{}".format(
        width, height, x_sign, x_offset, y_sign, y_offset
    )


def validate_window_layout(
    mapping: object, screen_width: int, screen_height: int
) -> dict:
    """Return a new dictionary containing only safe supported layout values.

    Geometry is rejected when malformed, too small, or partly off-screen.
    Sidebar and output dimensions are clamped into their screen-aware ranges.
    Values with the wrong JSON type are omitted; booleans are not integers.
    """
    if not isinstance(mapping, Mapping):
        return {}
    if not _positive_int(screen_width) or not _positive_int(screen_height):
        return {}

    result = {}
    geometry = mapping.get("geometry")
    if geometry is not None:
        valid_geometry = validate_window_geometry(
            geometry, screen_width, screen_height
        )
        if valid_geometry is not None:
            result["geometry"] = valid_geometry

    window_width = mapping.get("window_width")
    width_max = screen_width - 80
    if _integer(window_width) and width_max >= 1050:
        result["window_width"] = min(max(window_width, 1050), width_max)

    window_height = mapping.get("window_height")
    height_max = screen_height - 100
    if _integer(window_height) and height_max >= 680:
        result["window_height"] = min(max(window_height, 680), height_max)

    sidebar_max = min(700, screen_width - 650)
    sidebar = mapping.get("sidebar_width")
    if _integer(sidebar) and sidebar_max >= 170:
        result["sidebar_width"] = min(max(sidebar, 170), sidebar_max)

    output_height = mapping.get("output_height")
    output_max = max(120, screen_height - 250)
    if _integer(output_height):
        result["output_height"] = min(max(output_height, 120), output_max)

    output_visible = mapping.get("output_visible")
    if isinstance(output_visible, bool):
        result["output_visible"] = output_visible

    sidebar_visible = mapping.get("sidebar_visible")
    if isinstance(sidebar_visible, bool):
        result["sidebar_visible"] = sidebar_visible
    return result

