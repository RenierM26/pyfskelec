"""Per-client panel session rules shared by the two HTTP transports.

The caller serializes transactions. Mark a device before dispatching Open,
not after parsing optional metadata. Another Open requires proof of non-delivery,
a definite refusal or a confirmed Close.
"""

from __future__ import annotations

import math
from typing import Any

from ._protocol import _CLOSE_CONNECTION, _OPEN_CONNECTION, _parse_panel_object
from ._values import _panel_flag
from .exceptions import (
    ArmMEAuthError,
    ArmMERequestError,
    PanelOpenRejectedError,
    PanelSessionError,
)
from .models import DeviceOpenInfo, OperationResult


class PanelSessions:
    """Track open or uncertain devices locally; never store codes or tokens."""

    def __init__(self) -> None:
        self._pending: set[int] = set()

    def check(self, device_id: int) -> None:
        if device_id in self._pending:
            raise PanelSessionError(
                "Previous panel session unconfirmed; refusing to reopen"
            )

    def begin(self, device_id: int) -> None:
        self.check(device_id)
        self._pending.add(device_id)

    def open_not_sent(self, device_id: int) -> None:
        """Undo begin only when the transport proved Open never connected."""
        self._pending.discard(device_id)

    def pending(self, device_id: int) -> bool:
        return device_id in self._pending

    def opened(self, device_id: int, status: int, data: object) -> dict[str, Any]:
        """Validate only the acknowledgement; metadata can fail after a real open."""
        if status == 401:
            self._pending.discard(device_id)
            raise ArmMEAuthError("ArmME rejected the panel session credentials")
        if status == 200 and isinstance(data, dict):
            try:
                accepted = _panel_flag(data, "Succeeded")
            except ValueError:
                pass
            else:
                if not accepted:
                    self._pending.discard(device_id)
                return data
        raise PanelSessionError(
            f"POST {_OPEN_CONNECTION} -> {status}: open not confirmed"
        )

    def closed(self, device_id: int, status: int, data: object) -> OperationResult:
        """The close protocol requires a JSON boolean, not integer flags."""
        if (
            status == 200
            and isinstance(data, dict)
            and type(data.get("Succeeded")) is bool
        ):
            try:
                result = OperationResult.from_json(data)
            except (TypeError, ValueError, OverflowError):
                pass
            else:
                if result.succeeded:
                    self._pending.discard(device_id)
                return result
        raise PanelSessionError(
            f"POST {_CLOSE_CONNECTION} -> {status}: close error, not confirmed"
        )


def require_open(accepted: bool) -> None:
    if not accepted:
        raise PanelOpenRejectedError(
            f"POST {_OPEN_CONNECTION} rejected: session not confirmed"
        )


def require_close(result: OperationResult) -> None:
    if not result.succeeded:
        raise PanelSessionError(
            f"POST {_CLOSE_CONNECTION}: session close not confirmed"
        )


def parse_open_info(data: dict[str, Any], code: str) -> DeviceOpenInfo:
    info = _parse_panel_object(data, DeviceOpenInfo.from_json, _OPEN_CONNECTION, code)
    if any(
        value is not None and not math.isfinite(value) for value in (info.ss1, info.ss2)
    ):
        raise ArmMERequestError("Invalid panel signal")
    return info
