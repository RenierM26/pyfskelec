"""Strict wire values shared by device metadata and panel status."""

from __future__ import annotations

from typing import Any


def _panel_flag(
    data: dict[str, Any], name: str, *, default: bool | None = None
) -> bool:
    """Read a JSON boolean, retaining explicit legacy binary integers."""
    value = data.get(name, default)
    if isinstance(value, bool):
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    raise ValueError(f"Missing or invalid panel flag: {name}")


def _optional_panel_flag(data: dict[str, Any], name: str) -> bool | None:
    """Read a panel flag only when a non-null value was reported."""
    return None if data.get(name) is None else _panel_flag(data, name)


def _optional_int(data: dict[str, Any], name: str) -> int | None:
    value = data.get(name)
    if value is None or type(value) is int:
        return value
    raise ValueError(f"Invalid integer field: {name}")
