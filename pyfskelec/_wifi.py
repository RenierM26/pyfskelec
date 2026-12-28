"""Read-only Wi-Fi protocol shared by the HTTPS clients."""

from __future__ import annotations

from collections.abc import Generator
from dataclasses import dataclass, field, replace
from enum import StrEnum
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


def _setting_flag(value: object) -> bool | None:
    """Match panel settings' binary flags, without coercing missing flags to off."""
    if isinstance(value, bool):
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    return None


def settings(data: object) -> WifiDiagnostics | None:
    """Require a unique Wi-Fi setting; wireless peripherals use another row."""
    if not isinstance(data, list):
        return None
    rows = [
        row
        for row in data
        if isinstance(row, dict)
        and type(row.get("Setting")) in (int, str)
        and str(row["Setting"]) == "4"
    ]
    if len(rows) != 1:
        return None
    available = _setting_flag(rows[0].get("IsAvailable"))
    if available is None:
        return None
    enabled = _setting_flag(rows[0].get("Status")) if available else None
    return WifiDiagnostics(available, enabled)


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


class WifiOutcome(StrEnum):
    """Sanitized results of optional Wi-Fi checks, never an inferred route."""

    NOT_REQUESTED = "not_requested"
    OK = "ok"
    UNSUPPORTED = "unsupported"
    DISABLED = "disabled"
    ROUTER_UNCONFIRMED = "router_unconfirmed"
    SERVER_UNCONFIRMED = "server_unconfirmed"
    TIMEOUT = "timeout"
    REQUEST_FAILED = "request_failed"
    INVALID_RESPONSE = "invalid_response"
    NETWORK_NOT_FOUND = "network_not_found"
    PARTIAL = "partial"


@dataclass(frozen=True)
class WifiReport:
    """Outcomes of the status, address and signal steps of this read only."""

    status: WifiOutcome = WifiOutcome.NOT_REQUESTED
    network: WifiOutcome = WifiOutcome.NOT_REQUESTED
    signal: WifiOutcome = WifiOutcome.NOT_REQUESTED


def _failure(data: object) -> WifiOutcome:
    return data if isinstance(data, WifiOutcome) else WifiOutcome.INVALID_RESPONSE


def _link_result(data: object, unconfirmed: WifiOutcome) -> WifiOutcome:
    if confirmed(data):
        return WifiOutcome.OK
    if isinstance(data, dict) and _valid(data) and data.get("Succeeded") is False:
        return unconfirmed
    return _failure(data)


def _settings_reason(raw: object, result: WifiDiagnostics | None) -> WifiOutcome:
    if result is not None:
        if not result.available:
            return WifiOutcome.UNSUPPORTED
        if result.enabled is False:
            return WifiOutcome.DISABLED
    return _failure(raw)


class Probe:
    """Share request ordering and safe outcome reporting across HTTPS clients."""

    def __init__(self, mode: WifiMode, device_id: int) -> None:
        self.mode = mode
        self.device_id = device_id
        self.wifi: WifiDiagnostics | None = None
        self.report = WifiReport()

    def steps(self) -> Generator[str, object]:
        """Yield each permitted endpoint, accepting its response or failure code."""
        if self.mode == "off":
            return
        raw = yield SETTINGS
        result = self.wifi = settings(raw)
        if not result or not result.enabled:
            self.report = WifiReport(_settings_reason(raw, result))
            return
        router = _link_result((yield ROUTER), WifiOutcome.ROUTER_UNCONFIRMED)
        if router is not WifiOutcome.OK:
            self.report = WifiReport(router)
            return
        result = replace(result, router_connected=True)
        server = _link_result((yield SERVER), WifiOutcome.SERVER_UNCONFIRMED)
        self.report = WifiReport(server)
        if server is WifiOutcome.OK:
            result = replace(result, server_connected=True)
            if self.mode in ("network", "full"):
                raw = yield INFO
                result = with_connection_info(result, raw, self.device_id)
                count = sum(
                    value is not None
                    for value in (result.local_ip, result.gateway_ip, result.netmask)
                )
                network = _failure(raw)
                if count:
                    network = WifiOutcome.OK if count == 3 else WifiOutcome.PARTIAL
                self.report = replace(self.report, network=network)
        if self.mode in ("signal", "full"):
            raw = yield NETWORK
            if name := configured_network(raw):
                raw = yield SCAN
                bars = signal_bars(raw, name)
                result = replace(result, signal_bars=bars)
                signal = _failure(raw)
                if bars is not None:
                    signal = WifiOutcome.OK
                elif isinstance(raw, list) and all(
                    isinstance(row, dict)
                    and isinstance(row.get("SSID"), str)
                    and row["SSID"] != name
                    for row in raw
                ):
                    signal = WifiOutcome.NETWORK_NOT_FOUND
            else:
                signal = _failure(raw)
            self.report = replace(self.report, signal=signal)
        self.wifi = result
