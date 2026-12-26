"""Read-only Wi-Fi protocol shared by the HTTPS clients."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

type WifiMode = Literal["off", "status", "signal"]

SETTINGS = "/api/AlarmSystem/ComSettingsStatus"
_WIFI = "/api/AlarmSystem/Wifi/"
ROUTER = _WIFI + "ConnectionStatus"
SERVER = _WIFI + "LinkStatus"
NETWORK = _WIFI + "GetSettings"
SCAN = _WIFI + "Scan"


@dataclass(frozen=True)
class WifiDiagnostics:
    """Optional telemetry; no identifiers, addresses, network names or raw replies."""

    available: bool
    enabled: bool | None
    router_connected: bool | None = None
    server_connected: bool | None = None
    signal_bars: int | None = None

    @property
    def active_path(self) -> Literal["wifi"] | None:
        """Only a positive server link identifies a path; never guess a fallback."""
        return "wifi" if self.server_connected is True else None


def validate_mode(mode: WifiMode) -> None:
    """Reject mistakes before any panel request, especially accidental scans."""
    if mode not in ("off", "status", "signal"):
        raise ValueError("wifi must be off, status or signal")


def payload(
    path: str, device_id: int, device_type_id: int, client_id: str, sid: str
) -> dict[str, object]:
    """Match the settings and Wi-Fi builders' different DeviceId types."""
    return {
        "DeviceId": device_id if path == SETTINGS else str(device_id),
        "DeviceTypeId": device_type_id,
        "MobileClientId": client_id,
        "Rep": 0,
        "SessionId": sid,
    }


def settings(data: object) -> WifiDiagnostics | None:
    """Require a unique Wi-Fi setting; wireless peripherals use another row."""
    if not isinstance(data, list):
        return None
    rows = [
        row
        for row in data
        if isinstance(row, dict)
        and type(row.get("Setting")) is int
        and row["Setting"] == 4
    ]
    if len(rows) != 1:
        return None
    available = rows[0].get("IsAvailable")
    enabled = rows[0].get("Status")
    if not isinstance(available, bool):
        return None
    return WifiDiagnostics(
        available, enabled if available and isinstance(enabled, bool) else None
    )


def _valid(data: object) -> bool:
    if not isinstance(data, dict) or data.get("ModelErrors"):
        return False
    code = data.get("CustomErrorCode")
    return code is None or (type(code) is int and code in (-1, 0))


def confirmed(data: object) -> bool:
    """A refused or failed query is not evidence of a disconnected radio."""
    return isinstance(data, dict) and _valid(data) and data.get("Succeeded") is True


def configured_network(data: object) -> str | None:
    """Extract only the transient key needed to select the scan result."""
    if (
        not isinstance(data, dict)
        or not _valid(data)
        or data.get("Succeeded", True) is not True
    ):
        return None
    name = data.get("SSID")
    return name if isinstance(name, str) and name else None


def signal_bars(data: object, name: str) -> int | None:
    """Match the app's first visible result per SSID and four-bar icon scale."""
    if isinstance(data, list):
        for row in data:
            if isinstance(row, dict) and row.get("SSID") == name:
                value = row.get("Strength")
                if type(value) is int and value > 0:
                    return min(value, 4)
    return None
