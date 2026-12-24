"""Minimal client for https://api.srnservices.net (ArmME / MiFalcon).

Features:
* OAuth /Token (password + refresh)
* Mirrors app headers (User-Agent: Dart/3.2 (dart:io), Authorization: Bearer …)
* Device listing, capabilities, properties, company info
* Push registration
* Device connection open/close, ping
* Partition and zone status helpers
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from copy import deepcopy
import json
import logging
import re
from threading import TIMEOUT_MAX, Event, RLock
import time
from typing import Any, TypeVar
from urllib.parse import quote, quote_plus, urlsplit
import uuid

import requests

from ._controls import (
    READ_DELAYS,
    PartitionCommand,
    PartitionMode,
    ZoneCommand,
    check_acknowledgement,
    check_capability,
    command_payload,
    status_path,
    validate_target,
)
from .const import (
    DEFAULT_APP_VERSION,
    DEFAULT_BASE_URL,
    DEFAULT_CLIENT_ID,
    DEFAULT_CLIENT_SECRET,
    DEFAULT_TIMEOUT,
    DEFAULT_USER_AGENT,
)
from .exceptions import (
    ArmMEAuthError,
    ArmMERequestError,
    CommandRejectedError,
    CommandUnconfirmedError,
    PanelSessionError,
)
from .models import (
    AccountProfile,
    AccountSubscriptions,
    ApiFailure,
    AppVersionInfo,
    CompanyInfo,
    ComSettingStatus,
    ComStatus,
    DeviceCapability,
    DeviceNotificationSubscriptions,
    DeviceOpenInfo,
    DeviceProperties,
    DeviceRealtimeProperties,
    DeviceSummary,
    OperationResult,
    PanelSnapshot,
    PanelStateUpdate,
    PartitionStatus,
    PingResult,
    TokenBundle,
    ZoneStatus,
)

logger = logging.getLogger(__name__)

_CAPABILITY = "/api/AlarmPanelConfig/GetDeviceCapability"
_COM_OUTPUT_SET = "/api/AlarmSystem/ComOutputSet"
_REALTIME_PROPERTIES = "/api/AlarmPanelConfig/GetDeviceRealtimeProperties"
_OPEN_CONNECTION = "/api/DeviceConnection/Open"
_CLOSE_CONNECTION = "/api/DeviceConnection/Close"
_PARTITION_STATUS = "/api/AlarmSystem/PartitionStatusAll"
_ZONE_STATUS = "/api/AlarmSystem/ZoneStatus"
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
    _ZONE_STATUS,
    _COM_STATUS,
    _ZONE_BYPASS,
    _AWAY_ARM,
    _DISARM,
    _STAY_ARM,
    "/api/AlarmSystem/SleepArm",
)
_PanelResult = TypeVar("_PanelResult")


class _SnapshotReadError(ArmMERequestError):
    """A snapshot read failed, but its session was confirmed closed."""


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


def _parse_panel_object(
    data: object,
    parser: Callable[[dict[str, Any]], _PanelResult],
    endpoint: str,
    panel_code: str = "",
) -> _PanelResult:
    """Parse a panel response without echoing malformed values in exceptions."""
    if isinstance(data, dict):
        try:
            return parser(_redact_panel_diagnostics(data, panel_code))
        except (TypeError, ValueError, OverflowError):
            pass
    raise ArmMERequestError(f"Unexpected {endpoint} payload")


def _parse_panel_status(
    data: object, parser: Callable[[dict[str, Any]], _PanelResult], endpoint: str, panel_code: str
) -> list[_PanelResult] | ApiFailure:
    """Keep reported states distinct from a structured API failure."""
    if isinstance(data, list):
        return [_parse_panel_object(item, parser, endpoint, panel_code) for item in data]
    return _parse_panel_object(data, ApiFailure.from_json, endpoint, panel_code)


def _parse_capability(data: object) -> DeviceCapability:
    """Do not interpret a rejection or a malformed flag as permission to write."""
    if isinstance(data, dict) and data.get("Succeeded", True) is not True:
        raise ArmMERequestError("Device capabilities unavailable")
    return _parse_panel_object(data, DeviceCapability.from_json, _CAPABILITY)


def _parse_token_data(status: int, data: object) -> TokenBundle:
    """Validate an OAuth response without exposing the response body."""
    if status != 200:
        if isinstance(data, dict) and data.get("error") == "invalid_grant":
            raise ArmMEAuthError(f"POST /Token -> {status} (invalid_grant)")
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
        raise ArmMERequestError(f"Unexpected device list payload: invalid device at row {row}")
    return devices


def new_session_id() -> str:
    """Return a UUIDv1 string matching the mobile app's session id format."""
    return str(uuid.uuid1())


class ArmMEClient:
    """Client for https://api.srnservices.net using OWIN /Token.

    Mirrors the app's headers:
      User-Agent: Dart/3.2 (dart:io)
      Authorization: Bearer <access_token>
    """

    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        *,
        client_id: str = DEFAULT_CLIENT_ID,
        client_secret: str = DEFAULT_CLIENT_SECRET,
        session: requests.Session | None = None,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        """Initialize the ArmME client session."""
        self.base = base_url.rstrip("/")
        self.client_id = client_id
        self.client_secret = client_secret
        self.s = session or requests.Session()
        self.timeout = timeout

        if user_agent:
            self.s.headers["User-Agent"] = user_agent
        self.s.headers.setdefault("Accept", "application/json")

        self._token: TokenBundle | None = None
        self._exp_ts: float = 0.0
        self._control_lock = RLock()
        self._uncertain: set[int] = set()

    # ---------- Auth ----------

    def login_password(
        self,
        username: str,
        password: str,
        *,
        scope: str | None = None,
    ) -> TokenBundle:
        """POST /Token with grant_type=password (+ client_id/client_secret)."""
        form = {
            "grant_type": "password",
            "username": username,
            "password": password,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }
        if scope:
            form["scope"] = scope

        token_bundle = self._request_token(form)
        self._install_token(token_bundle)
        return token_bundle

    def refresh(self) -> TokenBundle:
        """POST /Token with grant_type=refresh_token."""
        if not self._token or not self._token.refresh_token:
            raise ArmMEAuthError("No refresh_token available")

        refresh_token = self._token.refresh_token
        form = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }
        token_bundle = self._request_token(form)
        if not token_bundle.refresh_token:
            token_bundle.refresh_token = refresh_token
        self._install_token(token_bundle)
        return token_bundle

    def _request_token(self, form: dict[str, str]) -> TokenBundle:
        try:
            response = self.s.post(f"{self.base}/Token", data=form, timeout=self.timeout)
        except requests.RequestException:
            pass
        else:
            return self._parse_token_response(response)
        raise ArmMERequestError("POST /Token -> transport error")

    @staticmethod
    def _parse_token_response(response: requests.Response) -> TokenBundle:
        status = response.status_code
        if status not in (200, 400, 401):
            raise ArmMERequestError(f"POST /Token -> {status}")

        try:
            data = response.json()
        except ValueError:
            data = None

        return _parse_token_data(status, data)

    def _install_token(self, bundle: TokenBundle) -> None:
        try:
            expiry = time.time() + bundle.expires_in - 30
        except OverflowError:
            raise ArmMERequestError("POST /Token returned an invalid token lifetime") from None
        self.s.headers["Authorization"] = f"Bearer {bundle.access_token}"
        self._token = bundle
        self._exp_ts = expiry

    def _ensure_token(self) -> None:
        if not self._token:
            raise ArmMEAuthError("Not authenticated")
        if time.time() >= self._exp_ts and self._token.refresh_token:
            self.refresh()

    # ---------- HTTP helpers ----------

    def _url(self, path: str) -> str:
        return path if path.startswith("http") else f"{self.base}/{path.lstrip('/')}"

    def _request(
        self,
        method: str,
        path: str,
        *,
        retry_on_401: bool = True,
        **kwargs: Any,
    ) -> requests.Response:
        """Perform an authenticated request with optional 401 retry."""
        self._ensure_token()
        private = _panel_endpoint(path) is not None
        if private:
            # The path or request body can include the panel code.
            kwargs["allow_redirects"] = False
        if method != "GET" and (private or path == _CLOSE_CONNECTION):
            retry_on_401 = False
        response = self._send(method, path, **kwargs)
        if (
            response.status_code == 401
            and retry_on_401
            and self._token
            and self._token.refresh_token
        ):
            logger.debug("401 encountered, attempting token refresh")
            self.refresh()
            response = self._send(method, path, **kwargs)

        self._ensure_status(response, method, path)
        return response

    def _send(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        try:
            return self.s.request(method, self._url(path), timeout=self.timeout, **kwargs)
        except requests.RequestException:
            endpoint = _panel_endpoint(path)
            if endpoint is None:
                raise
        # Requests exceptions can contain the original URL. Do not chain them.
        raise ArmMERequestError(f"{method.upper()} {endpoint} -> transport error")

    @staticmethod
    def _decode_json(response: requests.Response, path: str) -> Any:
        try:
            return response.json()
        except requests.exceptions.JSONDecodeError:
            endpoint = _panel_endpoint(path)
            if endpoint is None:
                raise
        raise ArmMERequestError(f"{endpoint} returned invalid JSON")

    def get(self, path: str, **kwargs: Any) -> requests.Response:
        """Issue a GET request using the authenticated session."""
        return self._request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> requests.Response:
        """Issue a POST request using the authenticated session."""
        return self._request("POST", path, **kwargs)

    def put(self, path: str, **kwargs: Any) -> requests.Response:
        """Issue a PUT request using the authenticated session."""
        return self._request("PUT", path, **kwargs)

    def delete(self, path: str, **kwargs: Any) -> requests.Response:
        """Issue a DELETE request using the authenticated session."""
        return self._request("DELETE", path, **kwargs)

    def get_json(self, path: str, **kwargs: Any) -> Any:
        """Return JSON decoded response for a GET request."""
        return self._decode_json(self.get(path, **kwargs), path)

    def post_json(self, path: str, payload: Any, **kwargs: Any) -> Any:
        """POST JSON payload and return decoded response."""
        headers = kwargs.pop("headers", {})
        headers = {"Content-Type": "application/json", **headers}
        response = self.post(path, json=payload, headers=headers, **kwargs)
        return self._decode_json(response, path)

    def _ensure_status(
        self,
        response: requests.Response,
        method: str,
        path: str,
    ) -> None:
        """Ensure the response status is 200; raise on error."""
        if response.status_code == 200:
            return

        status = "409 Conflict" if response.status_code == 409 else str(response.status_code)
        endpoint = _panel_endpoint(path)
        if endpoint is not None:
            # The path and error body may contain private panel details.
            raise ArmMERequestError(f"{method.upper()} {endpoint} -> {status}")

        detail = self._format_error_detail(response)
        raise ArmMERequestError(f"{method.upper()} {path} -> {status}: {detail}")

    @staticmethod
    def _format_error_detail(response: requests.Response) -> str:
        """Extract a human-readable error description from a response."""
        try:
            payload = response.json()
        except ValueError:
            text = response.text.strip()
            return text or "<empty response>"

        if isinstance(payload, dict):
            for key in ("Message", "message", "error_description", "error", "detail"):
                value = payload.get(key)
                if value:
                    return str(value)
            return json.dumps(payload, ensure_ascii=False)

        return json.dumps(payload, ensure_ascii=False)

    # ---------- Domain: devices & config ----------

    def list_devices(self) -> list[DeviceSummary]:
        """List devices or raise if the response cannot be parsed."""
        try:
            data = self.get_json(f"/api/mydevices/list/{self.client_id}")
        except requests.exceptions.JSONDecodeError:
            data = None
        return _parse_devices(data)

    def _find_device(self, predicate: Any) -> DeviceSummary | None:
        for device in self.list_devices():
            if predicate(device):
                return device
        return None

    def get_device_by_serial(self, serial_no: str) -> DeviceSummary | None:
        """Return the first device matching the provided serial number."""
        serial = str(serial_no)
        return self._find_device(lambda device: device.serial_no == serial)

    def get_device_by_id(self, device_id: int) -> DeviceSummary | None:
        """Return the first device matching the provided numeric identifier."""
        ident = int(device_id)
        return self._find_device(lambda device: device.device_id == ident)

    def get_device_capability(self, device_id: int) -> DeviceCapability:
        """GET /api/AlarmPanelConfig/GetDeviceCapability/{client_id}/{device_id}."""
        data = self.get_json(f"{_CAPABILITY}/{self.client_id}/{int(device_id)}")
        return _parse_capability(data)

    def get_device_properties(self, device_id: int) -> DeviceProperties:
        """GET /api/AlarmPanelConfig/GetDeviceProperties and parse DeviceConfig."""
        data = self.get_json(
            f"/api/AlarmPanelConfig/GetDeviceProperties/{self.client_id}/{int(device_id)}"
        )
        return _parse_panel_object(
            data, DeviceProperties.from_json, "/api/AlarmPanelConfig/GetDeviceProperties"
        )

    def get_device_realtime_properties(self, device_id: int) -> DeviceRealtimeProperties:
        """Read current communicator properties without a panel code or session."""
        data = self.get_json(f"{_REALTIME_PROPERTIES}/{int(device_id)}")
        return _parse_panel_object(data, DeviceRealtimeProperties.from_json, _REALTIME_PROPERTIES)

    def get_company_info_for_device(self, device_id: int) -> CompanyInfo:
        """GET /api/company/GetCompanyInfoForDevice/{device_id}."""
        data = self.get_json(f"/api/company/GetCompanyInfoForDevice/{int(device_id)}")
        return CompanyInfo.from_json(data)

    def get_account_profile(self) -> AccountProfile:
        """GET /api/Account/Profile for the authenticated user."""
        data = self.get_json("/api/Account/Profile")
        if not isinstance(data, dict):
            raise ArmMERequestError(f"Unexpected account profile payload: {data!r}")
        return AccountProfile.from_json(data)

    def get_com_status(
        self,
        device_type_id: int,
        device_id: int,
        panel_code: str,
        *,
        rep: int = 0,
        session_id: str,
    ) -> ComStatus:
        """Get communicator status for the current session.

        The panel code argument is retained for compatibility; this read does not send it.
        """
        path = (
            f"{_COM_STATUS}/{int(device_type_id)}/{int(device_id)}/"
            f"{self.client_id}/{int(rep)}/{session_id}"
        )
        return _parse_panel_object(self.get_json(path), ComStatus.from_json, _COM_STATUS)

    def get_app_versions(self) -> AppVersionInfo:
        """GET /api/Maintenance/AllAppVersions/{client_id}."""
        path = f"/api/Maintenance/AllAppVersions/{self.client_id}"
        data = self.get_json(path)
        if not isinstance(data, dict):
            raise ArmMERequestError(f"Unexpected maintenance payload: {data!r}")
        return AppVersionInfo.from_json(data)

    # ---------- Domain: push ----------

    def register_phone(self, mobile_device_id: str, fcm_token: str) -> OperationResult:
        """POST /api/Push/RegisterPhone with MobileDeviceId, Token, MobileClientId."""
        payload = {
            "MobileDeviceId": mobile_device_id,
            "Token": fcm_token,
            "MobileClientId": self.client_id,
        }
        endpoint = "/api/Push/RegisterPhone"
        return _parse_panel_object(
            self.post_json(endpoint, payload=payload), OperationResult.from_json, endpoint
        )

    # ---------- Domain: device connection ----------

    def ping_device(self, device_id: int) -> PingResult:
        """GET /api/DeviceConnection/ping/{device_id}."""
        data = self.get_json(f"/api/DeviceConnection/ping/{int(device_id)}")
        return _parse_panel_object(data, PingResult.from_json, "/api/DeviceConnection/ping")

    def open_connection(
        self,
        device_id: int,
        device_type_id: int,
        panel_code: str,
        *,
        app_version: str | None = None,
        longitude: float | None = None,
        latitude: float | None = None,
        accuracy: float | None = None,
    ) -> DeviceOpenInfo:
        """POST /api/DeviceConnection/Open with optional version and geo metadata."""
        if device_id in self._uncertain:
            raise PanelSessionError("Previous panel session unconfirmed; refusing to reopen")
        payload: dict[str, Any] = {
            "deviceId": int(device_id),
            "deviceTypeId": int(device_type_id),
            "PanelCode": panel_code,
            "MobileClientId": self.client_id,
        }
        if app_version:
            payload["data"] = json.dumps({"appVersion": app_version})
        if longitude is not None:
            payload["Longitude"] = float(longitude)
        if latitude is not None:
            payload["Latitude"] = float(latitude)
        if accuracy is not None:
            payload["Accuracy"] = float(accuracy)

        data = self.post_json(_OPEN_CONNECTION, payload=payload)
        return _parse_panel_object(data, DeviceOpenInfo.from_json, _OPEN_CONNECTION, panel_code)

    def close_connection(self, device_id: int) -> OperationResult:
        """Close the panel connection and return its reported acknowledgement."""
        payload = {
            "deviceId": int(device_id),
            "MobileClientId": self.client_id,
        }
        try:
            data = self.post_json(_CLOSE_CONNECTION, payload=payload)
        except requests.exceptions.JSONDecodeError:
            data = None

        if isinstance(data, dict) and isinstance(data.get("Succeeded"), bool):
            try:
                return OperationResult.from_json(data)
            except (TypeError, ValueError, OverflowError):
                pass
        raise ArmMERequestError(f"Unexpected {_CLOSE_CONNECTION} payload")

    # ---------- Domain: alarm system ----------

    def com_settings_status(
        self,
        device_id: int,
        device_type_id: int,
        *,
        session_id: str,
        rep: int = 0,
    ) -> list[ComSettingStatus]:
        """POST /api/AlarmSystem/ComSettingsStatus."""
        payload = {
            "DeviceId": int(device_id),
            "DeviceTypeId": int(device_type_id),
            "MobileClientId": self.client_id,
            "Rep": int(rep),
            "SessionId": session_id,
        }
        data = self.post_json("/api/AlarmSystem/ComSettingsStatus", payload=payload)
        if not isinstance(data, list):
            raise ArmMERequestError("Unexpected payload for ComSettingsStatus")
        return [
            _parse_panel_object(item, ComSettingStatus.from_json, "ComSettingsStatus")
            for item in data
        ]

    def partition_status_all(
        self,
        device_type_id: int,
        device_id: int,
        panel_code: str,
        *,
        session_id: str,
        rep: int = 0,
    ) -> list[PartitionStatus] | ApiFailure:
        """GET partition status for all partitions or return the failure payload."""
        path = (
            f"{_PARTITION_STATUS}/{int(device_type_id)}/{int(device_id)}/{panel_code}/"
            f"{self.client_id}/{int(rep)}/{session_id}"
        )
        return _parse_panel_status(
            self.get_json(path), PartitionStatus.from_json, _PARTITION_STATUS, panel_code
        )

    def zone_status(
        self,
        device_type_id: int,
        device_id: int,
        panel_code: str,
        partition: int,
        *,
        session_id: str,
        rep: int = 0,
    ) -> list[ZoneStatus] | ApiFailure:
        """GET zone status or return the failure payload when the API reports error."""
        path = (
            f"{_ZONE_STATUS}/{int(device_type_id)}/{int(device_id)}/"
            f"{panel_code}/{int(partition)}/{self.client_id}/{int(rep)}/{session_id}"
        )
        return _parse_panel_status(
            self.get_json(path), ZoneStatus.from_json, _ZONE_STATUS, panel_code
        )

    # Keep the existing keyword arguments for callers of this public API.
    def set_zone_bypass(  # noqa: PLR0913
        self,
        device_type_id: int,
        device_id: int,
        panel_code: str,
        *,
        partition: int,
        zone: int,
        bypass: bool,
        session_id: str,
        rep: int = 0,
        longitude: float | None = None,
        latitude: float | None = None,
        accuracy: float | None = None,
    ) -> OperationResult:
        """POST /api/AlarmSystem/ZoneBypass with an explicit bypass state."""
        if type(bypass) is not bool:
            raise ValueError("bypass must be a boolean")
        payload: dict[str, Any] = {
            "DeviceTypeId": int(device_type_id),
            "DeviceId": int(device_id),
            "PanelCode": panel_code,
            "Partition": int(partition),
            "ZoneId": int(zone),
            "State": bypass,
            "MobileClientId": self.client_id,
            "Rep": int(rep),
            "SessionId": session_id,
        }
        if longitude is not None:
            payload["Longitude"] = float(longitude)
        if latitude is not None:
            payload["Latitude"] = float(latitude)
        if accuracy is not None:
            payload["Accuracy"] = float(accuracy)
        data = self.post_json(_ZONE_BYPASS, payload=payload)
        return _parse_panel_object(data, OperationResult.from_json, _ZONE_BYPASS, panel_code)

    def bypass_zone(
        self,
        device_type_id: int,
        device_id: int,
        panel_code: str,
        *,
        partition: int,
        zone: int,
        session_id: str,
        rep: int = 0,
        longitude: float | None = None,
        latitude: float | None = None,
        accuracy: float | None = None,
    ) -> OperationResult:
        """Convenience wrapper to bypass a single zone."""
        return self.set_zone_bypass(
            device_type_id,
            device_id,
            panel_code,
            partition=partition,
            zone=zone,
            bypass=True,
            session_id=session_id,
            rep=rep,
            longitude=longitude,
            latitude=latitude,
            accuracy=accuracy,
        )

    def get_device_notification_subscriptions(
        self,
        device_id: int,
        mobile_device_id: str,
        *,
        fsk_device_id: int | None = None,
    ) -> DeviceNotificationSubscriptions:
        """POST /api/Push/GetDeviceNotificationSubscriptions for a device."""
        payload = {
            "DeviceId": int(device_id),
            "FSKDeviceId": int(fsk_device_id or device_id),
            "MobileDeviceId": mobile_device_id,
            "MobileClientId": self.client_id,
        }
        data = self.post_json("/api/Push/GetDeviceNotificationSubscriptions", payload=payload)
        if not isinstance(data, dict):
            raise ArmMERequestError(
                f"Unexpected device notification subscriptions payload: {data!r}"
            )
        return DeviceNotificationSubscriptions.from_json(data)

    def set_com_output(
        self,
        device_type_id: int,
        device_id: int,
        *,
        command_id: int,
        relay_id: int,
        output_id: int,
        session_id: str,
        rep: int = 0,
    ) -> OperationResult:
        """POST /api/AlarmSystem/ComOutputSet to control relays."""
        payload = {
            "DeviceTypeId": int(device_type_id),
            "DeviceId": int(device_id),
            "CommandId": int(command_id),
            "RelayId": int(relay_id),
            "OutputId": int(output_id),
            "Rep": int(rep),
            "SessionId": session_id,
        }
        data = self.post_json(_COM_OUTPUT_SET, payload=payload)
        return _parse_panel_object(data, OperationResult.from_json, _COM_OUTPUT_SET)

    def set_device_notification_subscriptions(
        self,
        device_id: int,
        mobile_device_id: str,
        *,
        g1_emergency: bool,
        g2_other: bool,
        g3_power_monitoring: bool,
        g4_device_state: bool,
        g5_health_check: bool,
        g6_zone_bypass: bool,
        partition_filter: Iterable[int] | None = None,
        source: str | None = None,
    ) -> None:
        """POST /api/Push/SetDeviceNotificationSubscriptions to update settings."""
        payload: dict[str, object] = {
            "MobileClientId": self.client_id,
            "MobileDeviceId": mobile_device_id,
            "DeviceId": int(device_id),
            "Source": source or self.client_id,
            "G1_Emergency": bool(g1_emergency),
            "G2_Other": bool(g2_other),
            "G3_PowerMonitoring": bool(g3_power_monitoring),
            "G4_DeviceState": bool(g4_device_state),
            "G5_HealthCheck": bool(g5_health_check),
            "G6_ZoneBypass": bool(g6_zone_bypass),
        }
        if partition_filter is not None:
            payload["PartitionFilter"] = [int(x) for x in partition_filter]
        response = self.post("/api/Push/SetDeviceNotificationSubscriptions", json=payload)
        if response.status_code != 200:
            raise ArmMERequestError(
                "POST /api/Push/SetDeviceNotificationSubscriptions -> "
                f"{response.status_code}: {self._format_error_detail(response)}"
            )

    def get_account_subscriptions(self) -> AccountSubscriptions:
        """GET /api/Account/Subscriptions/list for the current user."""
        data = self.get_json("/api/Account/Subscriptions/list")
        if not isinstance(data, dict):
            raise ArmMERequestError(f"Unexpected account subscriptions payload: {data!r}")
        return AccountSubscriptions.from_json(data)

    def rename_zone(
        self,
        device_id: int,
        zone_number: int,
        name: str,
    ) -> OperationResult:
        """POST /api/mydevices/config/rename/zone to rename a zone."""
        payload = {
            "DeviceId": int(device_id),
            "ZoneNumber": int(zone_number),
            "Name": name,
        }
        endpoint = "/api/mydevices/config/rename/zone"
        data = self.post_json(endpoint, payload=payload)
        return _parse_panel_object(data, OperationResult.from_json, endpoint)

    def unbypass_zone(
        self,
        device_type_id: int,
        device_id: int,
        panel_code: str,
        *,
        partition: int,
        zone: int,
        session_id: str,
        rep: int = 0,
        longitude: float | None = None,
        latitude: float | None = None,
        accuracy: float | None = None,
    ) -> OperationResult:
        """Convenience wrapper to restore a zone from bypass."""
        return self.set_zone_bypass(
            device_type_id,
            device_id,
            panel_code,
            partition=partition,
            zone=zone,
            bypass=False,
            session_id=session_id,
            rep=rep,
            longitude=longitude,
            latitude=latitude,
            accuracy=accuracy,
        )

    def away_arm(
        self,
        device_type_id: int,
        device_id: int,
        panel_code: str,
        *,
        partition: int,
        session_id: str,
        rep: int = 0,
    ) -> OperationResult:
        """POST /api/AlarmSystem/AwayArm to arm the panel in away mode."""
        payload = {
            "DeviceTypeId": int(device_type_id),
            "DeviceId": int(device_id),
            "PanelCode": panel_code,
            "MobileClientId": self.client_id,
            "Partition": int(partition),
            "Rep": int(rep),
            "SessionId": session_id,
        }
        data = self.post_json(_AWAY_ARM, payload=payload)
        return _parse_panel_object(data, OperationResult.from_json, _AWAY_ARM, panel_code)

    def disarm(
        self,
        device_type_id: int,
        device_id: int,
        panel_code: str,
        *,
        partition: int,
        session_id: str,
        rep: int = 0,
    ) -> OperationResult:
        """POST /api/AlarmSystem/Disarm to disarm the panel."""
        payload = {
            "DeviceTypeId": int(device_type_id),
            "DeviceId": int(device_id),
            "PanelCode": panel_code,
            "Partition": int(partition),
            "MobileClientId": self.client_id,
            "Rep": int(rep),
            "SessionId": session_id,
        }
        data = self.post_json(_DISARM, payload=payload)
        return _parse_panel_object(data, OperationResult.from_json, _DISARM, panel_code)

    def stay_arm(
        self,
        device_type_id: int,
        device_id: int,
        panel_code: str,
        *,
        partition: int,
        stay_id: int = 1,
        session_id: str,
        rep: int = 0,
    ) -> OperationResult:
        """POST /api/AlarmSystem/StayArm to arm the panel in stay mode."""
        payload = {
            "DeviceTypeId": int(device_type_id),
            "DeviceId": int(device_id),
            "PanelCode": panel_code,
            "Partition": int(partition),
            "StayId": int(stay_id),
            "MobileClientId": self.client_id,
            "Rep": int(rep),
            "SessionId": session_id,
        }
        data = self.post_json(_STAY_ARM, payload=payload)
        return _parse_panel_object(data, OperationResult.from_json, _STAY_ARM, panel_code)

    # ---------- Verified HTTPS controls ----------

    def set_partition_mode(
        self,
        device: DeviceSummary,
        panel_code: str,
        *,
        mode: PartitionMode,
        partition: int = 1,
        stay_id: int = 1,
    ) -> PartitionStatus:
        """Set away, stay, sleep or disarm and return the confirmed partition state."""
        result = self._control(device, panel_code, PartitionCommand(partition, mode, stay_id))
        assert isinstance(result, PartitionStatus)
        return result

    def set_zone_bypass_verified(
        self,
        device: DeviceSummary,
        panel_code: str,
        *,
        zone: int,
        bypass: bool,
        partition: int = 1,
    ) -> ZoneStatus:
        """Set or remove one bypass and return the confirmed zone state."""
        result = self._control(device, panel_code, ZoneCommand(partition, zone, bypass))
        assert isinstance(result, ZoneStatus)
        return result

    def _verified_post(self, path: str, payload: dict[str, object]) -> object:
        # Already authenticated. Don't refresh, redirect or replay even on a 401.
        try:
            response = self._send("POST", path, json=payload, allow_redirects=False)
            if response.status_code == 401 and path != _CLOSE_CONNECTION:
                raise ArmMEAuthError("ArmME rejected the panel credentials")
            if response.status_code == 200:
                return response.json()
        except (ArmMERequestError, requests.RequestException, ValueError, RecursionError):
            pass
        if path in (_OPEN_CONNECTION, _CLOSE_CONNECTION):
            raise PanelSessionError(f"{path} not confirmed")
        raise CommandUnconfirmedError("Command acknowledgement unavailable")

    @contextmanager
    def _control_session(self, device: DeviceSummary, code: str) -> Iterator[str]:
        # Only a confirmed close or an explicit refusal makes another open safe.
        self._ensure_token()
        common: dict[str, object] = {"deviceId": device.device_id, "MobileClientId": self.client_id}
        self._uncertain.add(device.device_id)
        try:
            data = self._verified_post(
                _OPEN_CONNECTION,
                {
                    **common,
                    "deviceTypeId": device.device_type_id,
                    "PanelCode": code,
                    "data": json.dumps({"appVersion": DEFAULT_APP_VERSION}),
                },
            )
        except ArmMEAuthError:
            self._uncertain.discard(device.device_id)
            raise
        opened = data.get("Succeeded") if isinstance(data, dict) else None
        if type(opened) not in (int, bool) or opened not in (0, 1):
            raise PanelSessionError("Panel open not confirmed")
        if not opened:
            self._uncertain.discard(device.device_id)
            raise CommandRejectedError("Panel session rejected")
        try:
            yield new_session_id()
        finally:
            data = self._verified_post(_CLOSE_CONNECTION, common)
            if not isinstance(data, dict) or data.get("Succeeded") is not True:
                raise PanelSessionError("Panel close not confirmed")
            self._uncertain.discard(device.device_id)

    def _control(
        self, device: DeviceSummary, code: str, command: PartitionCommand | ZoneCommand
    ) -> PartitionStatus | ZoneStatus:
        validate_target(device, code, command.partition)
        with self._control_lock:
            if device.device_id in self._uncertain:
                raise PanelSessionError("Previous panel session unconfirmed; refusing to reopen")
            cap = self.get_device_capability(device.device_id)
            check_capability(command, device, cap)
            with self._control_session(device, code) as sid:
                path = status_path(command, device, code, self.client_id, sid)
                current = command.observe(self.get_json(path), cap, before_write=True)
                if current is not None:
                    return current
                payload = command_payload(command, device, code, self.client_id, sid)
                check_acknowledgement(self._verified_post(command.endpoint, payload))
                for delay in READ_DELAYS:
                    if delay:
                        time.sleep(delay)
                    try:
                        state = command.observe(self.get_json(path), cap)
                    except ArmMERequestError:
                        break
                    if state is not None:
                        return state
                raise CommandUnconfirmedError("Requested state not confirmed")

    # ---------- Convenience helpers ----------

    def start_session(
        self,
        device: DeviceSummary,
        panel_code: str,
        *,
        app_version: str = DEFAULT_APP_VERSION,
        longitude: float | None = None,
        latitude: float | None = None,
        accuracy: float | None = None,
        session_id: str | None = None,
    ) -> tuple[str, DeviceOpenInfo]:
        """Return a session id and open info only after the panel confirms success."""
        sid = session_id or new_session_id()
        open_info = self.open_connection(
            device_id=device.device_id,
            device_type_id=device.device_type_id,
            panel_code=panel_code,
            app_version=app_version,
            longitude=longitude,
            latitude=latitude,
            accuracy=accuracy,
        )
        if not open_info.succeeded:
            raise ArmMERequestError(f"POST {_OPEN_CONNECTION}: session not confirmed")
        return sid, open_info

    @contextmanager
    def panel_session(
        self,
        device: DeviceSummary,
        panel_code: str,
        *,
        app_version: str = DEFAULT_APP_VERSION,
        longitude: float | None = None,
        latitude: float | None = None,
        accuracy: float | None = None,
        session_id: str | None = None,
    ) -> Iterator[tuple[str, DeviceOpenInfo]]:
        """Yield a confirmed session and attempt to close it on exit."""
        logger.info("Opening connection for device %s", device.device_id)
        opened = self.start_session(
            device,
            panel_code,
            app_version=app_version,
            longitude=longitude,
            latitude=latitude,
            accuracy=accuracy,
            session_id=session_id,
        )

        body_failed = True
        try:
            yield opened
            body_failed = False
        finally:
            logger.info("Closing connection for device %s", device.device_id)
            try:
                if not self.close_connection(device.device_id).succeeded:
                    raise ArmMERequestError(
                        f"POST {_CLOSE_CONNECTION}: session close not confirmed"
                    )
            except Exception:
                # Cleanup must not hide the original error from the caller's block.
                if not body_failed:
                    raise
                logger.warning(
                    "Could not confirm closing connection for device %s", device.device_id
                )

    def read_snapshot(
        self, device: DeviceSummary, panel_code: str, *, partition: int = 1
    ) -> PanelSnapshot:
        """Read all partitions, the selected partition's zones, and the communicator."""
        if type(partition) is not int or partition < 1:
            raise ValueError("partition must be a positive integer")

        result: PanelSnapshot | ArmMERequestError
        with self._control_lock, self.panel_session(device, panel_code) as (sid, _):
            try:
                result = self._read_snapshot(device, panel_code, partition, sid)
            except ArmMERequestError as error:
                # Observe the close result before marking a failed read as retryable.
                result = error
        if isinstance(result, ArmMERequestError):
            raise _SnapshotReadError(str(result)) from result
        return result

    def _read_snapshot(
        self, device: DeviceSummary, panel_code: str, partition: int, session_id: str
    ) -> PanelSnapshot:
        request_args = (device.device_type_id, device.device_id, panel_code)
        partitions = self.partition_status_all(*request_args, session_id=session_id)
        if isinstance(partitions, ApiFailure):
            raise ArmMERequestError("Panel snapshot partition status is unavailable")
        zones = self.zone_status(*request_args, partition=partition, session_id=session_id)
        if isinstance(zones, ApiFailure):
            raise ArmMERequestError("Panel snapshot zone status is unavailable")
        communicator = self.get_com_status(*request_args, session_id=session_id)
        return PanelSnapshot(
            device.device_id, partition, tuple(partitions), tuple(zones), communicator
        )

    def watch_panel(
        self,
        device: DeviceSummary,
        panel_code: str,
        *,
        partition: int = 1,
        interval: float = 60.0,
        max_backoff: float = 300.0,
        stop_event: Event | None = None,
    ) -> Iterator[PanelStateUpdate]:
        """Poll over HTTPS, yielding only status changes or availability transitions."""
        if not 0 < interval <= max_backoff <= TIMEOUT_MAX:
            raise ValueError(f"Require 0 < interval <= max_backoff <= {TIMEOUT_MAX} seconds")

        stop = stop_event if stop_event is not None else Event()
        delay = interval
        reported = False
        last_snapshot: PanelSnapshot | None = None
        while not stop.is_set():
            snapshot: PanelSnapshot | None
            try:
                snapshot = self.read_snapshot(device, panel_code, partition=partition)
            except _SnapshotReadError:
                snapshot = None
                wait = delay
                delay = min(delay * 2, max_backoff)
            else:
                delay = wait = interval

            if stop.is_set():
                return
            if not reported or snapshot != last_snapshot:
                # The public status models contain mutable arrays and dictionaries.
                last_snapshot = deepcopy(snapshot)
                reported = True
                yield PanelStateUpdate(snapshot)
            if stop.wait(wait):
                return

    @staticmethod
    def map_zone_status_to_names(
        zone_status: Iterable[ZoneStatus],
        zone_names: dict[str, str],
    ) -> list[tuple[str, bool, bool]]:
        """Return list of (friendly_name, is_active, bypassed) tuples for zones."""
        named_status: list[tuple[str, bool, bool]] = []
        for index, status in enumerate(zone_status, start=1):
            name = zone_names.get(str(index), f"Zone {index}")
            named_status.append((name, status.is_active, status.bypassed))
        return named_status

    def poll_loop(
        self,
        device: DeviceSummary,
        panel_code: str,
        *,
        partition: int = 1,
        app_version: str = DEFAULT_APP_VERSION,
        session_id: str | None = None,
    ) -> None:
        """Poll the panel and attempt to close each confirmed session."""
        with self.panel_session(
            device, panel_code, app_version=app_version, session_id=session_id
        ) as (sid, _):
            props = self.get_device_properties(device.device_id)
            zones = self.zone_status(
                device.device_type_id,
                device.device_id,
                panel_code,
                partition,
                session_id=sid,
            )
            if isinstance(zones, list):
                for name, active, bypassed in self.map_zone_status_to_names(
                    zones, props.names.zone_names
                ):
                    logger.info("%s: active=%s bypassed=%s", name, active, bypassed)
                self._log_panel_status(device, panel_code, sid)
                return

        logger.warning("Zone status failure detected, attempting reconnection")
        with self.panel_session(device, panel_code, app_version=app_version) as (sid, _):
            self._log_panel_status(device, panel_code, sid)

    def _log_panel_status(self, device: DeviceSummary, panel_code: str, session_id: str) -> None:
        com_status = self.get_com_status(
            device.device_type_id,
            device.device_id,
            panel_code,
            session_id=session_id,
        )
        logger.info(
            "Com status: ac_fail=%s voltage=%s version=%s inputs=%s outputs=%s",
            com_status.ac_fail,
            com_status.system_voltage,
            com_status.version_number,
            com_status.inputs,
            com_status.outputs,
        )

        partitions = self.partition_status_all(
            device.device_type_id,
            device.device_id,
            panel_code,
            session_id=session_id,
        )
        if isinstance(partitions, list):
            for idx, partition_status in enumerate(partitions, start=1):
                logger.info(
                    "Partition %s: away=%s stay=%s alarmed=%s",
                    idx,
                    partition_status.away_armed,
                    partition_status.stay_armed1,
                    partition_status.alarmed,
                )
