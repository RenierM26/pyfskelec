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

import json
import time
from typing import Any

import requests

from .exceptions import ArmMEAuthError, ArmMERequestError
from .models import (
    ApiFailure,
    CompanyInfo,
    ComSettingStatus,
    DeviceCapability,
    DeviceOpenInfo,
    DeviceProperties,
    DeviceSummary,
    OperationResult,
    PartitionStatus,
    PingResult,
    TokenBundle,
    ZoneStatus,
)

# =========================
# Client
# =========================


class ArmMEClient:
    """Client for https://api.srnservices.net using OWIN /Token.

    Mirrors the app's headers:
      User-Agent: Dart/3.2 (dart:io)
      Authorization: Bearer <access_token>
    """

    def __init__(
        self,
        base_url: str = "https://api.srnservices.net",
        *,
        client_id: str = "android_mirhino",
        client_secret: str,
        session: requests.Session | None = None,
        user_agent: str | None = "Dart/3.2 (dart:io)",
        timeout: float = 20.0,
    ) -> None:
        """Initialize the ArmME client session."""
        self.base = base_url.rstrip("/")
        self.client_id = client_id
        self.client_secret = client_secret
        self.s = session or requests.Session()
        self.timeout = timeout

        # Mirror app defaults
        if user_agent:
            self.s.headers["User-Agent"] = user_agent
        self.s.headers.setdefault("Accept", "application/json")

        self._token: TokenBundle | None = None
        self._exp_ts: float = 0.0

    # ---------- Auth ----------

    def login_password(
        self, username: str, password: str, *, scope: str | None = None
    ) -> TokenBundle:
        """POST /Token with grant_type=password (+ client_id/client_secret)."""
        url = f"{self.base}/Token"
        form = {
            "grant_type": "password",
            "username": username,
            "password": password,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }
        if scope:
            form["scope"] = scope

        r = self.s.post(url, data=form, timeout=self.timeout)
        if r.status_code != 200:
            raise ArmMEAuthError(f"Login failed {r.status_code}: {r.text}")

        tb = TokenBundle.from_json(r.json())
        self._install_token(tb)
        return tb

    def refresh(self) -> TokenBundle:
        """POST /Token with grant_type=refresh_token."""
        if not self._token or not self._token.refresh_token:
            raise ArmMEAuthError("No refresh_token available")

        url = f"{self.base}/Token"
        form = {
            "grant_type": "refresh_token",
            "refresh_token": self._token.refresh_token,
            "client_id": self.client_id,
            "client_secret": self.client_secret,
        }
        r = self.s.post(url, data=form, timeout=self.timeout)
        if r.status_code != 200:
            raise ArmMEAuthError(f"Refresh failed {r.status_code}: {r.text}")

        tb = TokenBundle.from_json(r.json())
        if not tb.refresh_token and self._token.refresh_token:
            tb.refresh_token = self._token.refresh_token
        self._install_token(tb)
        return tb

    def _install_token(self, tb: TokenBundle) -> None:
        self._token = tb
        self.s.headers["Authorization"] = f"Bearer {tb.access_token}"
        # Refresh slightly early
        self._exp_ts = time.time() + int(tb.expires_in) - 30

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
        r = self.s.request(method, self._url(path), timeout=self.timeout, **kwargs)
        if (
            r.status_code == 401
            and retry_on_401
            and self._token
            and self._token.refresh_token
        ):
            self.refresh()
            r = self.s.request(method, self._url(path), timeout=self.timeout, **kwargs)
        if r.status_code == 200:
            return r

        error_detail = self._format_error_detail(r)
        if r.status_code == 409:
            raise ArmMERequestError(
                f"{method.upper()} {path} -> 409 Conflict: {error_detail}"
            )
        raise ArmMERequestError(
            f"{method.upper()} {path} -> {r.status_code}: {error_detail}"
        )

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
        return self.get(path, **kwargs).json()

    def post_json(self, path: str, payload: Any, **kwargs: Any) -> Any:
        """POST JSON payload and return decoded response."""
        hdrs = kwargs.pop("headers", {})
        hdrs = {"Content-Type": "application/json", **hdrs}
        return self.post(path, json=payload, headers=hdrs, **kwargs).json()

    @staticmethod
    def _format_error_detail(response: requests.Response) -> str:
        """Extract a human-readable error description from a response."""
        try:
            data = response.json()
        except ValueError:
            text = response.text.strip()
            return text or "<empty response>"

        if isinstance(data, dict):
            for key in ("Message", "message", "error_description", "error", "detail"):
                value = data.get(key)
                if value:
                    return str(value)
            # Fall back to compact JSON representation
            return json.dumps(data, ensure_ascii=False)

        return json.dumps(data, ensure_ascii=False)

    # ---------- Domain: devices & config ----------

    def list_devices(self) -> list[DeviceSummary]:
        """GET /api/mydevices/list/{client_id} and parse the results."""
        data = self.get_json(f"/api/mydevices/list/{self.client_id}")
        if not isinstance(data, list):
            raise ArmMERequestError(f"Unexpected device list payload: {data!r}")
        return [DeviceSummary.from_json(d) for d in data]

    def get_device_by_serial(self, serial_no: str) -> DeviceSummary | None:
        """Return the first device matching the provided serial number."""
        serial_no = str(serial_no)
        for dev in self.list_devices():
            if dev.serial_no == serial_no:
                return dev
        return None

    def get_device_by_id(self, device_id: int) -> DeviceSummary | None:
        """Return the first device matching the provided numeric identifier."""
        for dev in self.list_devices():
            if dev.device_id == device_id:
                return dev
        return None

    def get_device_capability(self, device_id: int) -> DeviceCapability:
        """GET /api/AlarmPanelConfig/GetDeviceCapability/{client_id}/{device_id}."""
        data = self.get_json(
            f"/api/AlarmPanelConfig/GetDeviceCapability/{self.client_id}/{int(device_id)}"
        )
        return DeviceCapability.from_json(data)

    def get_device_properties(self, device_id: int) -> DeviceProperties:
        """GET /api/AlarmPanelConfig/GetDeviceProperties and parse DeviceConfig."""
        data = self.get_json(
            f"/api/AlarmPanelConfig/GetDeviceProperties/{self.client_id}/{int(device_id)}"
        )
        return DeviceProperties.from_json(data)

    def get_company_info_for_device(self, device_id: int) -> CompanyInfo:
        """GET /api/company/GetCompanyInfoForDevice/{device_id}."""
        data = self.get_json(f"/api/company/GetCompanyInfoForDevice/{int(device_id)}")
        return CompanyInfo.from_json(data)

    # ---------- Domain: push ----------
    def register_phone(self, mobile_device_id: str, fcm_token: str) -> OperationResult:
        """POST /api/Push/RegisterPhone with MobileDeviceId, Token, MobileClientId."""
        body = {
            "MobileDeviceId": mobile_device_id,
            "Token": fcm_token,
            "MobileClientId": self.client_id,
        }
        data = self.post_json("/api/Push/RegisterPhone", payload=body)
        return OperationResult.from_json(data)

    # ---------- Domain: device connection ----------
    def ping_device(self, device_id: int) -> PingResult:
        """GET /api/DeviceConnection/ping/{device_id}."""
        data = self.get_json(f"/api/DeviceConnection/ping/{int(device_id)}")
        return PingResult.from_json(data)

    def open_connection(
        self,
        device_id: int,
        device_type_id: int,
        panel_code: str,
        *,
        app_version: str | None = None,  # e.g. "5.2.3|1417"
        longitude: float | None = None,
        latitude: float | None = None,
        accuracy: float | None = None,
    ) -> DeviceOpenInfo:
        """POST /api/DeviceConnection/Open with optional version and geo metadata."""
        body: dict[str, Any] = {
            "deviceId": int(device_id),
            "deviceTypeId": int(device_type_id),
            "PanelCode": panel_code,
            "MobileClientId": self.client_id,
        }
        if app_version:
            body["data"] = json.dumps({"appVersion": app_version})
        if longitude is not None:
            body["Longitude"] = float(longitude)
        if latitude is not None:
            body["Latitude"] = float(latitude)
        if accuracy is not None:
            body["Accuracy"] = float(accuracy)

        data = self.post_json("/api/DeviceConnection/Open", payload=body)
        return DeviceOpenInfo.from_json(data)

    def close_connection(self, device_id: int) -> OperationResult:
        """POST /api/DeviceConnection/Close."""
        body = {
            "deviceId": int(device_id),
            "MobileClientId": self.client_id,
        }
        data = self.post_json("/api/DeviceConnection/Close", payload=body)
        return OperationResult.from_json(data)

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
        body = {
            "DeviceId": int(device_id),
            "DeviceTypeId": int(device_type_id),
            "MobileClientId": self.client_id,
            "Rep": int(rep),
            "SessionId": session_id,
        }
        data = self.post_json("/api/AlarmSystem/ComSettingsStatus", payload=body)
        if not isinstance(data, list):
            raise ArmMERequestError(
                f"Unexpected payload for ComSettingsStatus: {data!r}"
            )
        return [ComSettingStatus.from_json(x) for x in data]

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
        path = f"/api/AlarmSystem/PartitionStatusAll/{int(device_type_id)}/{int(device_id)}/{panel_code}/{self.client_id}/{int(rep)}/{session_id}"
        data = self.get_json(path)
        if isinstance(data, list):
            return [PartitionStatus.from_json(x) for x in data]
        return ApiFailure.from_json(data)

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
        path = f"/api/AlarmSystem/ZoneStatus/{int(device_type_id)}/{int(device_id)}/{panel_code}/{int(partition)}/{self.client_id}/{int(rep)}/{session_id}"
        data = self.get_json(path)
        if isinstance(data, list):
            return [ZoneStatus.from_json(x) for x in data]
        return ApiFailure.from_json(data)
