"""Read-only Wi-Fi protocol shared by the HTTPS clients."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from ipaddress import IPv4Address, IPv4Network
from typing import Literal

type WifiMode = Literal["off", "status", "signal", "network", "full"]

SETTINGS = "/api/AlarmSystem/ComSettingsStatus"
_WIFI = "/api/AlarmSystem/Wifi/"
ROUTER = _WIFI + "ConnectionStatus"
SERVER = _WIFI + "LinkStatus"
INFO = _WIFI + "GetConnectionInfo"
NETWORK = _WIFI + "GetSettings"
SCAN = _WIFI + "Scan"


@dataclass(frozen=True)
class WifiDiagnostics:
    """Optional telemetry. Opt-in LAN details are excluded from representations."""

    available: bool
    enabled: bool | None
    router_connected: bool | None = None
    server_connected: bool | None = None
    signal_bars: int | None = None
    local_ip: str | None = field(default=None, repr=False)
    gateway_ip: str | None = field(default=None, repr=False)
    netmask: str | None = field(default=None, repr=False)

    @property
    def active_path(self) -> Literal["wifi"] | None:
        """Only a positive server link identifies a path; never guess a fallback."""
        return "wifi" if self.server_connected is True else None


def validate_mode(mode: WifiMode) -> None:
    """Reject mistakes before any panel request, especially accidental scans."""
    if mode not in ("off", "status", "signal", "network", "full"):
        raise ValueError("wifi must be off, status, signal, network or full")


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


def _address(raw: object, *, mask: bool = False) -> str | None:
    """Only accept literal IPv4 strings, never hosts, URLs, or numeric coercions."""
    if not isinstance(raw, str) or len(raw) > 15:
        return None
    try:
        address = IPv4Address(raw)
        if address.is_unspecified:
            return None
        if mask:
            # IPv4Network also accepts host masks. Require a real subnet mask.
            network = IPv4Network(("0.0.0.0", raw))
            return raw if network.netmask == address else None
    except ValueError:
        return None
    if address.is_multicast or address.is_loopback or raw == "255.255.255.255":
        return None
    return str(address)


def with_connection_info(
    result: WifiDiagnostics, data: object, device_id: int
) -> WifiDiagnostics:
    """Only retain validated addresses from this device, never the raw reply."""
    if (
        not isinstance(data, dict)
        or not _valid(data)
        or data.get("Succeeded", True) is not True
    ):
        return result
    reported = data.get("DeviceId", device_id)
    if type(reported) not in (int, str) or str(reported) != str(device_id):
        return result
    return replace(
        result,
        local_ip=_address(data.get("LocalIP")),
        gateway_ip=_address(data.get("GatewayIP")),
        netmask=_address(data.get("Netmask"), mask=True),
    )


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
