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
from dataclasses import replace
import json
import logging
import re
from threading import TIMEOUT_MAX, Event, RLock
import time
from typing import Any, TypeVar
from urllib.parse import quote, quote_plus, urlsplit
import uuid

import requests

from . import _assignments, _wifi
from ._controls import (
    READ_DELAYS,
    PartitionCommand,
    PartitionMode,
    Verification,
    ZoneCommand,
    check_acknowledgement,
    check_capability,
    command_payload,
    status_path,
    validate_target,
)
from ._protocol import (
    _AWAY_ARM,
    _CAPABILITY,
    _CLOSE_CONNECTION,
    _COM_OUTPUT_SET,
    _COM_STATUS,
    _DEVICES,
    _DISARM,
    _OPEN_CONNECTION,
    _PARTITION_STATUS,
    _PROPERTIES,
    _REALTIME_PROPERTIES,
    _STAY_ARM,
    _ZONE_BYPASS,
    _ZONE_STATUS,
    _panel_endpoint,
    _parse_capability,
    _parse_devices,
    _parse_panel_object,
    _parse_panel_status,
    _parse_single_partition,
    _parse_token_data,
    close_payload,
    communicator_path,
    new_session_id,
    open_payload,
    panel_action_payload,
    panel_status_path,
    single_partition_path,
    use_single_partition_status,
)
from ._session import PanelSessions, parse_open_info, require_close, require_open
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
    PanelOpenNotSentError,
    PanelOpenRejectedError,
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
    PanelHealth,
    PanelSnapshot,
    PanelStateUpdate,
    PartitionStatus,
    PingResult,
    TokenBundle,
    ZoneAssignments,
    ZoneStatus,
)

# Preserve the pre-extraction wildcard API without exporting new wire helpers.
__all__ = [
    "DEFAULT_APP_VERSION",
    "DEFAULT_BASE_URL",
    "DEFAULT_CLIENT_ID",
    "DEFAULT_CLIENT_SECRET",
    "DEFAULT_TIMEOUT",
    "DEFAULT_USER_AGENT",
    "READ_DELAYS",
    "TIMEOUT_MAX",
    "AccountProfile",
    "AccountSubscriptions",
    "Any",
    "ApiFailure",
    "AppVersionInfo",
    "ArmMEAuthError",
    "ArmMEClient",
    "ArmMERequestError",
    "Callable",
    "ComSettingStatus",
    "ComStatus",
    "CommandRejectedError",
    "CommandUnconfirmedError",
    "CompanyInfo",
    "DeviceCapability",
    "DeviceNotificationSubscriptions",
    "DeviceOpenInfo",
    "DeviceProperties",
    "DeviceRealtimeProperties",
    "DeviceSummary",
    "Event",
    "Iterable",
    "Iterator",
    "OperationResult",
    "PanelOpenNotSentError",
    "PanelOpenRejectedError",
    "PanelSessionError",
    "PanelSnapshot",
    "PanelStateUpdate",
    "PartitionCommand",
    "PartitionMode",
    "PartitionStatus",
    "PingResult",
    "RLock",
    "TokenBundle",
    "TypeVar",
    "ZoneCommand",
    "ZoneStatus",
    "annotations",
    "check_acknowledgement",
    "check_capability",
    "command_payload",
    "contextmanager",
    "deepcopy",
    "json",
    "logger",
    "logging",
    "new_session_id",
    "quote",
    "quote_plus",
    "re",
    "requests",
    "status_path",
    "time",
    "urlsplit",
    "uuid",
    "validate_target",
]

logger = logging.getLogger(__name__)


class _SnapshotReadError(ArmMERequestError):
    """A snapshot read failed, but its session was confirmed closed."""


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
        self._sessions = PanelSessions()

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
            response = self.s.post(
                f"{self.base}/Token", data=form, timeout=self.timeout
            )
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
            raise ArmMERequestError(
                "POST /Token returned an invalid token lifetime"
            ) from None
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
            return self.s.request(
                method, self._url(path), timeout=self.timeout, **kwargs
            )
        except requests.RequestException as err:
            endpoint = _panel_endpoint(path)
            if endpoint is None:
                raise
            # Requests explicitly guarantees ConnectTimeout is safe to retry.
            # A generic ConnectionError can also mean the reply was lost.
            unsent = (
                method == "POST"
                and path == _OPEN_CONNECTION
                and kwargs.get("allow_redirects") is False
                and isinstance(err, requests.ConnectTimeout)
            )
        if unsent:
            raise PanelOpenNotSentError("Panel Open could not connect")
        # Requests exceptions can contain the original URL. Do not chain them.
        raise ArmMERequestError(f"{method.upper()} {endpoint} -> transport error")

    @staticmethod
    def _decode_json(response: requests.Response, path: str) -> Any:
        try:
            return response.json()
        except (ValueError, RecursionError):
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

        status = (
            "409 Conflict" if response.status_code == 409 else str(response.status_code)
        )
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
            data = self.get_json(f"{_DEVICES}/{self.client_id}")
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
        data = self.get_json(f"{_PROPERTIES}/{self.client_id}/{int(device_id)}")
        return _parse_panel_object(data, DeviceProperties.from_json, _PROPERTIES)

    def get_device_realtime_properties(
        self, device_id: int
    ) -> DeviceRealtimeProperties:
        """Read current communicator properties without a panel code or session."""
        data = self.get_json(f"{_REALTIME_PROPERTIES}/{int(device_id)}")
        return _parse_panel_object(
            data, DeviceRealtimeProperties.from_json, _REALTIME_PROPERTIES
        )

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
        path = communicator_path(
            device_type_id, device_id, self.client_id, session_id, rep
        )
        return _parse_panel_object(
            self.get_json(path), ComStatus.from_json, _COM_STATUS
        )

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
            self.post_json(endpoint, payload=payload),
            OperationResult.from_json,
            endpoint,
        )

    # ---------- Domain: device connection ----------

    def ping_device(self, device_id: int) -> PingResult:
        """GET /api/DeviceConnection/ping/{device_id}."""
        data = self.get_json(f"/api/DeviceConnection/ping/{int(device_id)}")
        return _parse_panel_object(
            data, PingResult.from_json, "/api/DeviceConnection/ping"
        )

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
        payload = open_payload(
            device_id,
            device_type_id,
            panel_code,
            self.client_id,
            app_version,
            longitude=longitude,
            latitude=latitude,
            accuracy=accuracy,
        )
        device_id = int(device_id)
        with self._control_lock:
            self._sessions.check(device_id)
            self._ensure_token()
            self._sessions.begin(device_id)
            try:
                status, data = self._session_post(_OPEN_CONNECTION, payload)
            except PanelOpenNotSentError:
                self._sessions.open_not_sent(device_id)
                raise
            reply = self._sessions.opened(device_id, status, data)
            try:
                return parse_open_info(reply, panel_code)
            except ArmMERequestError:
                # A successful open must be closed even when optional metadata
                # cannot be parsed and the caller never receives a session.
                if self._sessions.pending(device_id):
                    require_close(self.close_connection(device_id))
                raise

    def _session_post(
        self, path: str, payload: dict[str, object]
    ) -> tuple[int, object]:
        """Dispatch a managed session request once, with no redirect or refresh."""
        try:
            response = self._send("POST", path, json=payload, allow_redirects=False)
            if response.status_code != 200:
                return response.status_code, None
            return 200, response.json()
        except PanelOpenNotSentError:
            raise
        except (
            ArmMERequestError,
            requests.RequestException,
            ValueError,
            RecursionError,
        ):
            pass
        raise PanelSessionError(f"{path} not confirmed")

    def close_connection(self, device_id: int) -> OperationResult:
        """Close the panel connection and return its reported acknowledgement."""
        device_id = int(device_id)
        payload = close_payload(device_id, self.client_id)
        with self._control_lock:
            if self._sessions.pending(device_id):
                status, data = self._session_post(_CLOSE_CONNECTION, payload)
            else:
                # Preserve the standalone, authenticated low-level close API.
                status = 200
                try:
                    data = self.post_json(_CLOSE_CONNECTION, payload=payload)
                except requests.exceptions.JSONDecodeError:
                    data = None
            return self._sessions.closed(device_id, status, data)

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
        path = panel_status_path(
            device_type_id, device_id, panel_code, self.client_id, session_id, rep
        )
        return _parse_panel_status(
            self.get_json(path),
            PartitionStatus.from_json,
            _PARTITION_STATUS,
            panel_code,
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
        path = panel_status_path(
            device_type_id,
            device_id,
            panel_code,
            self.client_id,
            session_id,
            rep,
            partition=int(partition),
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
        payload = panel_action_payload(
            device_type_id,
            device_id,
            panel_code,
            partition,
            self.client_id,
            session_id,
            rep,
        )
        payload.update(ZoneId=int(zone), State=bypass)
        if longitude is not None:
            payload["Longitude"] = float(longitude)
        if latitude is not None:
            payload["Latitude"] = float(latitude)
        if accuracy is not None:
            payload["Accuracy"] = float(accuracy)
        data = self.post_json(_ZONE_BYPASS, payload=payload)
        return _parse_panel_object(
            data, OperationResult.from_json, _ZONE_BYPASS, panel_code
        )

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
        data = self.post_json(
            "/api/Push/GetDeviceNotificationSubscriptions", payload=payload
        )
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
        response = self.post(
            "/api/Push/SetDeviceNotificationSubscriptions", json=payload
        )
        if response.status_code != 200:
            raise ArmMERequestError(
                "POST /api/Push/SetDeviceNotificationSubscriptions -> "
                f"{response.status_code}: {self._format_error_detail(response)}"
            )

    def get_account_subscriptions(self) -> AccountSubscriptions:
        """GET /api/Account/Subscriptions/list for the current user."""
        data = self.get_json("/api/Account/Subscriptions/list")
        if not isinstance(data, dict):
            raise ArmMERequestError(
                f"Unexpected account subscriptions payload: {data!r}"
            )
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
        payload = panel_action_payload(
            device_type_id,
            device_id,
            panel_code,
            partition,
            self.client_id,
            session_id,
            rep,
        )
        data = self.post_json(_AWAY_ARM, payload=payload)
        return _parse_panel_object(
            data, OperationResult.from_json, _AWAY_ARM, panel_code
        )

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
        payload = panel_action_payload(
            device_type_id,
            device_id,
            panel_code,
            partition,
            self.client_id,
            session_id,
            rep,
        )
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
        payload = panel_action_payload(
            device_type_id,
            device_id,
            panel_code,
            partition,
            self.client_id,
            session_id,
            rep,
        )
        payload["StayId"] = int(stay_id)
        data = self.post_json(_STAY_ARM, payload=payload)
        return _parse_panel_object(
            data, OperationResult.from_json, _STAY_ARM, panel_code
        )

    # ---------- Verified HTTPS controls ----------

    def set_partition_mode(
        self,
        device: DeviceSummary,
        panel_code: str,
        *,
        mode: PartitionMode,
        partition: int = 1,
        stay_id: int = 1,
        allow_single_stay: bool = False,
        allow_single_arm: bool = False,
    ) -> PartitionStatus:
        """Verify a mode change; single-status arming needs explicit opt-in."""
        result = self._control(
            device,
            panel_code,
            PartitionCommand(
                partition,
                mode,
                stay_id,
                allow_single_stay=allow_single_stay,
                allow_single_arm=allow_single_arm,
            ),
        )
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
            if response.status_code == 401:
                raise ArmMEAuthError("ArmME rejected the panel credentials")
            if response.status_code == 200:
                return response.json()
        except (
            ArmMERequestError,
            requests.RequestException,
            ValueError,
            RecursionError,
        ):
            pass
        raise CommandUnconfirmedError("Command acknowledgement unavailable")

    def _control(
        self, device: DeviceSummary, code: str, command: PartitionCommand | ZoneCommand
    ) -> PartitionStatus | ZoneStatus:
        validate_target(device, code, command.partition)
        with self._control_lock:
            self._sessions.check(device.device_id)
            cap = self.get_device_capability(device.device_id)
            check_capability(command, device, cap)
            sid, _ = self.start_session(device, code)
            with self._closing_session(device.device_id):
                verification = Verification(command, cap)
                path = status_path(
                    command, device, code, self.client_id, sid, capability=cap
                )
                current = verification.observe(
                    self.get_json(path, retry_on_401=not verification.single),
                    before_write=True,
                )
                if current is not None:
                    return current
                payload = command_payload(command, device, code, self.client_id, sid)
                check_acknowledgement(self._verified_post(command.endpoint, payload))
                for delay in verification.delays(READ_DELAYS):
                    if delay:
                        time.sleep(delay)
                    try:
                        state = verification.observe(
                            self.get_json(path, retry_on_401=not verification.single)
                        )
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
        require_open(open_info.succeeded)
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
        with self._control_lock:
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
            with self._closing_session(device.device_id, preserve_body_error=True):
                yield opened

    @contextmanager
    def _closing_session(
        self, device_id: int, *, preserve_body_error: bool = False
    ) -> Iterator[None]:
        """Close once and retain the guard if cleanup fails."""
        body_failed = True
        try:
            yield
            body_failed = False
        finally:
            try:
                require_close(self.close_connection(device_id))
            except Exception:
                if not body_failed or not preserve_body_error:
                    raise
                # Preserve the caller's original exception in public panel_session.
                logger.warning(
                    "Could not confirm closing connection for device %s", device_id
                )

    def _wifi_diagnostics(
        self, device: DeviceSummary, sid: str, mode: _wifi.WifiMode
    ) -> _wifi.Probe:
        deadline = time.monotonic() + 8

        def post(path: str) -> object:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _wifi.WifiOutcome.TIMEOUT
            payload = _wifi.payload(
                path, device.device_id, device.device_type_id, self.client_id, sid
            )
            try:
                response = self.s.request(
                    "POST",
                    self._url(path),
                    json=payload,
                    timeout=min(remaining, self.timeout),
                    allow_redirects=False,
                )
                if response.status_code == 401:
                    raise ArmMEAuthError("ArmME authentication rejected")
                if response.status_code != 200:
                    return _wifi.WifiOutcome.REQUEST_FAILED
                return response.json()
            except requests.Timeout:
                return _wifi.WifiOutcome.TIMEOUT
            except (ValueError, RecursionError):
                return _wifi.WifiOutcome.INVALID_RESPONSE
            except requests.RequestException:
                return _wifi.WifiOutcome.REQUEST_FAILED

        probe = _wifi.Probe(mode, device.device_id)
        steps = probe.steps()
        path = next(steps, None)
        while path is not None:
            reply = post(path)
            try:
                path = steps.send(reply)
            except StopIteration:
                break
        return probe

    def _zone_assignments(
        self,
        device: DeviceSummary,
        panel_code: str,
        partition: int,
        sid: str,
        limit: int | None,
    ) -> ZoneAssignments | None:
        if limit is None:
            return None
        path = _assignments.assignment_path(
            device, panel_code, partition, self.client_id, sid
        )
        # One optional GET in the open session, with no redirects or retries.
        try:
            response = self._send("GET", path, allow_redirects=False)
            status = response.status_code
            data = self._decode_json(response, path) if status == 200 else None
        except (ArmMERequestError, ValueError, RecursionError):
            return None
        if status == 401:
            raise ArmMEAuthError("ArmME authentication rejected")
        return _assignments.parse_assignments(data, partition, limit)

    def read_snapshot(
        self,
        device: DeviceSummary,
        panel_code: str,
        *,
        partition: int = 1,
        wifi: _wifi.WifiMode = "off",
        capability: DeviceCapability | None = None,
        include_zone_assignments: bool = False,
    ) -> PanelSnapshot:
        """Poll once, using the supplied capability to select the status route.

        Only network/full reads IPs; only signal/full scans.
        Opt into separate zone membership with a current capability.
        """
        _wifi.validate_mode(wifi)
        if type(partition) is not int or partition < 1:
            raise ValueError("partition must be a positive integer")

        single = use_single_partition_status(device, capability, partition)
        limit = _assignments.assignment_limit(
            device,
            capability,
            partition,
            panel_code,
            requested=include_zone_assignments,
        )
        result: PanelSnapshot | ArmMERequestError
        with self.panel_session(device, panel_code) as (sid, info):
            try:
                snapshot = self._read_snapshot(
                    device, panel_code, partition, sid, single=single
                )
                assignments = self._zone_assignments(
                    device, panel_code, partition, sid, limit
                )
                probe = self._wifi_diagnostics(device, sid, wifi)
                result = replace(
                    snapshot,
                    wifi=probe.wifi,
                    zone_assignments=assignments,
                    wifi_report=probe.report,
                    health=PanelHealth.from_session(info, snapshot.communicator),
                    signal_sim1=info.ss1,
                    signal_sim2=info.ss2,
                    sigfox_enabled=info.sigfox_enabled
                    if isinstance(info.sigfox_enabled, bool)
                    else None,
                )
            except ArmMERequestError as error:
                # Observe the close result before marking a failed read as retryable.
                result = error
        if isinstance(result, ArmMERequestError):
            raise _SnapshotReadError(str(result)) from result
        return result

    def _read_snapshot(
        self,
        device: DeviceSummary,
        panel_code: str,
        partition: int,
        session_id: str,
        *,
        single: bool,
    ) -> PanelSnapshot:
        request_args = (device.device_type_id, device.device_id, panel_code)
        selected = None
        if single:
            path = single_partition_path(
                device, panel_code, partition, self.client_id, session_id
            )
            selected = _parse_single_partition(
                self.get_json(path), partition, panel_code
            )
            partitions: list[PartitionStatus] = []
        else:
            rows = self.partition_status_all(*request_args, session_id=session_id)
            if isinstance(rows, ApiFailure):
                raise ArmMERequestError(
                    "Panel snapshot partition status is unavailable"
                )
            partitions = rows
        zones = self.zone_status(
            *request_args, partition=partition, session_id=session_id
        )
        if isinstance(zones, ApiFailure):
            raise ArmMERequestError("Panel snapshot zone status is unavailable")
        communicator = self.get_com_status(*request_args, session_id=session_id)
        return PanelSnapshot(
            device.device_id,
            partition,
            tuple(partitions),
            tuple(zones),
            communicator,
            single_partition=selected,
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
        capability: DeviceCapability | None = None,
    ) -> Iterator[PanelStateUpdate]:
        """Poll over HTTPS, yielding only status changes or availability transitions."""
        if not 0 < interval <= max_backoff <= TIMEOUT_MAX:
            raise ValueError(
                f"Require 0 < interval <= max_backoff <= {TIMEOUT_MAX} seconds"
            )

        stop = stop_event if stop_event is not None else Event()
        delay = interval
        reported = False
        last_snapshot: PanelSnapshot | None = None
        while not stop.is_set():
            snapshot: PanelSnapshot | None
            try:
                snapshot = self.read_snapshot(
                    device, panel_code, partition=partition, capability=capability
                )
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
        with self.panel_session(device, panel_code, app_version=app_version) as (
            sid,
            _,
        ):
            self._log_panel_status(device, panel_code, sid)

    def _log_panel_status(
        self, device: DeviceSummary, panel_code: str, session_id: str
    ) -> None:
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
