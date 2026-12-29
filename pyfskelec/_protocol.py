"""Shared ArmME HTTP wire format. No network I/O or client state."""

from __future__ import annotations

from collections.abc import Callable
import json
import re
from typing import Any
from urllib.parse import quote, quote_plus, urlsplit
import uuid

from .exceptions import ArmMEAuthError, ArmMERequestError
from .models import (
    ApiFailure,
    DeviceCapability,
    DeviceSummary,
    PartitionStatus,
    TokenBundle,
)

_DEVICES = "/api/mydevices/list"
_PROPERTIES = "/api/AlarmPanelConfig/GetDeviceProperties"
_SLEEP_ARM = "/api/AlarmSystem/SleepArm"
_CAPABILITY = "/api/AlarmPanelConfig/GetDeviceCapability"
_COM_OUTPUT_SET = "/api/AlarmSystem/ComOutputSet"
_REALTIME_PROPERTIES = "/api/AlarmPanelConfig/GetDeviceRealtimeProperties"
_OPEN_CONNECTION = "/api/DeviceConnection/Open"
_CLOSE_CONNECTION = "/api/DeviceConnection/Close"
_PARTITION_STATUS = "/api/AlarmSystem/PartitionStatusAll"
_SINGLE_PARTITION_STATUS = "/api/AlarmSystem/PartitionStatus"
_ZONE_STATUS = "/api/AlarmSystem/ZoneStatus"
_ZONE_PARTITION_STATUS = "/api/AlarmSystem/ZonePartitionStatus"
_COM_STATUS = "/api/AlarmSystem/ComStatus"
_ZONE_BYPASS = "/api/AlarmSystem/ZoneBypass"
_AWAY_ARM = "/api/AlarmSystem/AwayArm"
_DISARM = "/api/AlarmSystem/Disarm"
_STAY_ARM = "/api/AlarmSystem/StayArm"
_PANEL_PRIVATE_ENDPOINTS = (
    _CAPABILITY,
    _COM_OUTPUT_SET,
    _REALTIME_PROPERTIES,
    _OPEN_CONNECTION,
    _PARTITION_STATUS,
    _SINGLE_PARTITION_STATUS,
    _ZONE_STATUS,
    _ZONE_PARTITION_STATUS,
    _COM_STATUS,
    _ZONE_BYPASS,
    _AWAY_ARM,
    _DISARM,
    _STAY_ARM,
    _SLEEP_ARM,
)


def _panel_endpoint(path: str) -> str | None:
    """Return the static label for a request with private panel context."""
    try:
        route = "/" + urlsplit(path).path.lstrip("/")
    except ValueError:
        return None
    return next(
        (
            endpoint
            for endpoint in _PANEL_PRIVATE_ENDPOINTS
            if route == endpoint or route.startswith(f"{endpoint}/")
        ),
        None,
    )


def _redact_panel_diagnostics(data: dict[str, Any], panel_code: str) -> dict[str, Any]:
    """Redact a submitted code in structured API messages and validation errors."""
    if not panel_code or ("Message" not in data and "ModelErrors" not in data):
        return data

    variants = {
        panel_code,
        quote(panel_code, safe=""),
        quote_plus(panel_code),
        json.dumps(panel_code)[1:-1],
        json.dumps(panel_code, ensure_ascii=False)[1:-1],
    }
    pattern = re.compile(
        "|".join(re.escape(code) for code in sorted(variants, key=len, reverse=True))
    )

    def redact(value: Any) -> Any:
        if isinstance(value, str):
            return pattern.sub("[redacted]", value)
        if isinstance(value, dict):
            return {redact(key): redact(item) for key, item in value.items()}
        if isinstance(value, list):
            return [redact(item) for item in value]
        if isinstance(value, (int, float)) and str(value) in variants:
            return "[redacted]"
        return value

    return {
        key: redact(value) if key in {"Message", "ModelErrors"} else value
        for key, value in data.items()
    }


def _parse_panel_object[PanelResult](
    data: object,
    parser: Callable[[dict[str, Any]], PanelResult],
    endpoint: str,
    panel_code: str = "",
) -> PanelResult:
    """Parse a panel response without echoing malformed values in exceptions."""
    if isinstance(data, dict):
        try:
            return parser(_redact_panel_diagnostics(data, panel_code))
        except (TypeError, ValueError, OverflowError):
            pass
    raise ArmMERequestError(f"Unexpected {endpoint} payload")


def _parse_panel_status[PanelResult](
    data: object,
    parser: Callable[[dict[str, Any]], PanelResult],
    endpoint: str,
    panel_code: str,
) -> list[PanelResult] | ApiFailure:
    """Keep reported states distinct from a structured API failure."""
    if isinstance(data, list):
        # Both public lists use one-based positions for names and controls.
        # Never relabel a sparse or reordered response as a different target.
        kind, key = (
            ("Partition", "Partition")
            if endpoint == _PARTITION_STATUS
            else ("Zone", "ZoneId")
        )
        for index, item in enumerate(data, 1):
            if not isinstance(item, dict):
                continue  # The object parser below rejects malformed rows.
            if item.get("Succeeded", True) is not True:
                raise ArmMERequestError(f"{kind} status not confirmed")
            number = item.get(key, index)
            if type(number) is not int or number != index:
                raise ArmMERequestError(f"Inconsistent {kind.lower()} ordering")
        return [
            _parse_panel_object(item, parser, endpoint, panel_code) for item in data
        ]
    return _parse_panel_object(data, ApiFailure.from_json, endpoint, panel_code)


def single_partition_row(data: object, partition: int) -> dict[str, Any]:
    """Match the single object to the requested number, not list position 1."""
    if not isinstance(data, dict) or data.get("Succeeded", True) is not True:
        raise ArmMERequestError("Partition status not confirmed")
    number = data.get("Partition", partition)
    if type(number) is not int or number != partition:
        raise ArmMERequestError("Inconsistent partition number")
    return data


def _parse_single_partition(
    data: object, partition: int, panel_code: str
) -> PartitionStatus:
    """Parse the validated single-status row for monitoring."""
    return _parse_panel_object(
        single_partition_row(data, partition),
        PartitionStatus.from_json,
        _SINGLE_PARTITION_STATUS,
        panel_code,
    )


def _parse_capability(data: object) -> DeviceCapability:
    """Do not interpret a rejection or a malformed flag as permission to write."""
    if isinstance(data, dict) and data.get("Succeeded", True) is not True:
        raise ArmMERequestError("Device capabilities unavailable")
    return _parse_panel_object(data, DeviceCapability.from_json, _CAPABILITY)


def _parse_token_data(status: int, data: object, *, refresh: bool) -> TokenBundle:
    """Validate an OAuth response without exposing the response body."""
    if status != 200:
        if isinstance(data, dict) and data.get("error") == "invalid_grant":
            raise ArmMEAuthError(f"POST /Token -> {status} (invalid_grant)")
        # The login service can refuse a password with just a 401. For
        # renewal, do not discard the saved credential on an ambiguous 401.
        if (
            status == 401
            and not refresh
            and (not isinstance(data, dict) or not data.get("error"))
        ):
            raise ArmMEAuthError("ArmME authentication rejected")
        # Do not include OAuth response bodies or untrusted error descriptions.
        raise ArmMERequestError(f"POST /Token -> {status}")

    if isinstance(data, dict):
        try:
            return TokenBundle.from_json(data)
        except ValueError:
            pass
    raise ArmMERequestError("POST /Token returned an invalid token response")


def _parse_devices(data: object) -> list[DeviceSummary]:
    """Require a complete discovery list in both HTTP transports."""
    if not isinstance(data, list):
        raise ArmMERequestError("Unexpected device list payload: expected a JSON array")

    devices = []
    for row, item in enumerate(data, start=1):
        if isinstance(item, dict):
            try:
                devices.append(DeviceSummary.from_json(item))
            except (TypeError, ValueError, OverflowError):
                pass
            else:
                continue
        raise ArmMERequestError(
            f"Unexpected device list payload: invalid device at row {row}"
        )
    return devices


def new_session_id() -> str:
    """Return a UUIDv1 string matching the mobile app's session id format."""
    return str(uuid.uuid1())


def open_payload(
    device_id: int,
    device_type_id: int,
    panel_code: str,
    client_id: str,
    app_version: str | None,
    *,
    longitude: float | None = None,
    latitude: float | None = None,
    accuracy: float | None = None,
) -> dict[str, object]:
    """Keep the connection field casing and optional metadata used by ArmME."""
    payload = close_payload(device_id, client_id)
    payload.update(deviceTypeId=int(device_type_id), PanelCode=panel_code)
    if app_version:
        payload["data"] = json.dumps({"appVersion": app_version})
    for key, value in (
        ("Longitude", longitude),
        ("Latitude", latitude),
        ("Accuracy", accuracy),
    ):
        if value is not None:
            payload[key] = float(value)
    return payload


def close_payload(device_id: int, client_id: str) -> dict[str, object]:
    return {"deviceId": int(device_id), "MobileClientId": client_id}


def panel_action_payload(
    device_type_id: int,
    device_id: int,
    panel_code: str,
    partition: int,
    client_id: str,
    session_id: str,
    rep: int = 0,
) -> dict[str, object]:
    """Fields shared by arm, disarm and bypass actions, including legacy calls."""
    return {
        "DeviceTypeId": int(device_type_id),
        "DeviceId": int(device_id),
        "PanelCode": panel_code,
        "Partition": int(partition),
        "MobileClientId": client_id,
        "Rep": int(rep),
        "SessionId": session_id,
    }


def use_single_partition_status(
    device: DeviceSummary, capability: DeviceCapability | None, partition: int
) -> bool:
    """Select the advertised read route before Open. Never probe after an error."""
    if capability is None:
        return False
    if capability.device_type_id not in (0, device.device_type_id):
        raise ArmMERequestError("Unexpected device type for monitoring")
    if capability.partition_all_status or not capability.partition_status:
        return False
    if (
        capability.partitions and partition > capability.partitions
    ) or not device.has_partition_access(partition):
        raise ArmMERequestError("Requested partition unavailable")
    return True


def single_partition_path(
    device: DeviceSummary,
    panel_code: str,
    partition: int,
    client_id: str,
    session_id: str,
) -> str:
    """Request a single alarm state (not the partition's list of zones)."""
    return (
        f"{_SINGLE_PARTITION_STATUS}/{device.device_type_id}/{device.device_id}/"
        f"{panel_code}/{partition}/{client_id}/0/{session_id}"
    )


def panel_status_path(
    device_type_id: int,
    device_id: int,
    panel_code: str,
    client_id: str,
    session_id: str,
    rep: int = 0,
    *,
    partition: int | None = None,
) -> str:
    """All partitions, or the zones of a particular partition."""
    prefix = f"{int(device_type_id)}/{int(device_id)}/{panel_code}"
    suffix = f"{client_id}/{int(rep)}/{session_id}"
    if partition is not None:
        return f"{_ZONE_STATUS}/{prefix}/{int(partition)}/{suffix}"
    return f"{_PARTITION_STATUS}/{prefix}/{suffix}"


def communicator_path(
    device_type_id: int, device_id: int, client_id: str, session_id: str, rep: int = 0
) -> str:
    """Communicator requests never include a PIN."""
    return f"{_COM_STATUS}/{int(device_type_id)}/{int(device_id)}/{client_id}/{int(rep)}/{session_id}"
