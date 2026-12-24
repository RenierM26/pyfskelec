"""Optional native aiohttp client for ArmME monitoring and verified controls."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from copy import deepcopy
from dataclasses import dataclass, field
import json
import math
from time import monotonic
from typing import Any, TypeVar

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
from .client import (
    _CAPABILITY,
    _CLOSE_CONNECTION,
    _COM_STATUS,
    _OPEN_CONNECTION,
    _PARTITION_STATUS,
    _REALTIME_PROPERTIES,
    _ZONE_STATUS,
    _parse_capability,
    _parse_devices,
    _parse_panel_object,
    _parse_panel_status,
    _parse_token_data,
    new_session_id,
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
    ArmMEError,
    ArmMERequestError,
    CommandUnconfirmedError,
    PanelSessionError,
)
from .models import (
    ApiFailure,
    ComStatus,
    DeviceCapability,
    DeviceOpenInfo,
    DeviceProperties,
    DeviceRealtimeProperties,
    DeviceSummary,
    PartitionStatus,
    TokenBundle,
    ZoneStatus,
)

try:
    import aiohttp
except ModuleNotFoundError as error:
    if error.name != "aiohttp":
        raise
    raise ImportError("Install pyfskelec[async] for native HTTPS polling") from None

__all__ = ["AsyncArmMEClient", "MonitoringSnapshot", "PanelSessionError"]
_T = TypeVar("_T")


@dataclass(frozen=True)
class MonitoringSnapshot:
    """Compare reported values, not session IDs or the time of each poll."""

    device_id: int = field(repr=False)
    partition: int
    partitions: tuple[PartitionStatus, ...]
    zones: tuple[ZoneStatus, ...]
    signal_sim1: float | None
    signal_sim2: float | None
    communicator: ComStatus | None
    communicator_cached: bool = field(compare=False)


async def _settle(task: asyncio.Task[_T]) -> _T:
    """Settle a dispatched panel POST before releasing the session on cancellation."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            with suppress(asyncio.CancelledError, ArmMEError):
                await asyncio.shield(task)
        if not task.cancelled():
            task.exception()  # Observe failure even when propagating cancellation.
        raise


class AsyncArmMEClient:
    """Borrow a ClientSession. Use one client per account; the caller schedules reads."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        timeout: float = DEFAULT_TIMEOUT,
        communicator_interval: float = 0,
    ) -> None:
        """Set per-request timeout and minimum seconds between communicator reads."""
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Require a positive, finite timeout")
        if not math.isfinite(communicator_interval) or communicator_interval < 0:
            raise ValueError("Require a nonnegative, finite communicator interval")
        self._session = session
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._interval = communicator_interval
        self._lock = asyncio.Lock()
        self._token: TokenBundle | None = None
        self._expiry = 0.0
        self._uncertain: set[int] = set()
        self._telemetry: dict[int, tuple[float, ComStatus]] = {}

    async def _send(
        self,
        method: str,
        path: str,
        *,
        form: dict[str, str] | None = None,
        payload: dict[str, object] | None = None,
    ) -> tuple[int, object]:
        # Never put a bearer token or the app's User-Agent in HA's shared headers.
        headers = {"Accept": "application/json", "User-Agent": DEFAULT_USER_AGENT}
        if form is None:
            if self._token is None:
                raise ArmMEAuthError("Not authenticated")
            headers["Authorization"] = f"Bearer {self._token.access_token}"
        try:
            async with self._session.request(
                method,
                DEFAULT_BASE_URL + path,
                headers=headers,
                data=form,
                json=payload,
                allow_redirects=False,
                raise_for_status=False,
                timeout=self._timeout,
            ) as response:
                status = response.status
                if status != 200 and not (form is not None and status == 400):
                    return status, None
                body = await response.read()
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError):
            pass
        else:
            try:
                return status, json.loads(body)
            except (ValueError, RecursionError):
                pass
            raise ArmMERequestError("Invalid ArmME JSON response")
        # Keep URLs, PINs and response bodies out of the exception chain.
        raise ArmMERequestError("ArmME HTTPS request failed")

    async def _authenticate(self, form: dict[str, str]) -> TokenBundle:
        form.update(client_id=DEFAULT_CLIENT_ID, client_secret=DEFAULT_CLIENT_SECRET)
        status, data = await self._send("POST", "/Token", form=form)
        if status == 401:
            raise ArmMEAuthError("ArmME authentication rejected")
        bundle = _parse_token_data(status, data)
        if not bundle.refresh_token:
            bundle.refresh_token = form.get("refresh_token")
        try:
            expiry = monotonic() + bundle.expires_in - 30
        except OverflowError:
            raise ArmMERequestError("Invalid token lifetime") from None
        self._token = bundle
        self._expiry = expiry
        return bundle

    async def login_password(self, username: str, password: str) -> TokenBundle:
        """Sign in without retaining the password for automatic retries."""
        async with self._lock:
            bundle = await self._authenticate(
                {"grant_type": "password", "username": username, "password": password}
            )
            self._telemetry.clear()
            return bundle

    async def _refresh(self) -> TokenBundle:
        if not self._token or not self._token.refresh_token:
            raise ArmMEAuthError("No refresh token available")
        return await self._authenticate(
            {"grant_type": "refresh_token", "refresh_token": self._token.refresh_token}
        )

    async def refresh(self) -> TokenBundle:
        """Refresh credentials under the same lock as the panel transaction."""
        async with self._lock:
            return await self._refresh()

    async def _ensure_token(self) -> None:
        if self._token is None:
            raise ArmMEAuthError("Not authenticated")
        if monotonic() >= self._expiry and self._token.refresh_token:
            await self._refresh()

    async def _get(self, path: str, *, optional: bool = False) -> object:
        # Only idempotent reads may be retried. Never replay a panel open or close.
        for attempt in range(2):
            if attempt:
                # A refresh failure affects the whole session, even on an optional GET.
                await self._refresh()
            try:
                status, data = await self._send("GET", path)
                if status == 200:
                    return data
                if status != 401:
                    raise ArmMERequestError(f"ArmME status request failed: HTTP {status}")
            except ArmMERequestError:
                if optional:
                    return None
                raise
        raise ArmMEAuthError("ArmME authentication rejected")

    async def _metadata(self, path: str) -> object:
        async with self._lock:
            await self._ensure_token()
            return await self._get(path)

    async def list_devices(self) -> list[DeviceSummary]:
        """Return the devices on the authenticated account."""
        data = await self._metadata(f"/api/mydevices/list/{DEFAULT_CLIENT_ID}")
        return _parse_devices(data)

    async def get_device_by_id(self, device_id: int) -> DeviceSummary | None:
        """Select a configured panel during coordinator setup."""
        return next((d for d in await self.list_devices() if d.device_id == device_id), None)

    async def _capability(self, device_id: int) -> DeviceCapability:
        data = await self._get(f"{_CAPABILITY}/{DEFAULT_CLIENT_ID}/{int(device_id)}")
        return _parse_capability(data)

    async def get_device_capability(self, device_id: int) -> DeviceCapability:
        """Read the advertised operations and limits for one panel."""
        async with self._lock:
            await self._ensure_token()
            return await self._capability(device_id)

    async def get_device_properties(self, device_id: int) -> DeviceProperties:
        """Read configuration and zone names without opening the panel."""
        endpoint = "/api/AlarmPanelConfig/GetDeviceProperties"
        data = await self._metadata(f"{endpoint}/{DEFAULT_CLIENT_ID}/{int(device_id)}")
        if isinstance(data, dict) and data.get("Succeeded", True) is not True:
            raise ArmMERequestError("Device properties unavailable")
        return _parse_panel_object(data, DeviceProperties.from_json, endpoint)

    async def get_device_realtime_properties(self, device_id: int) -> DeviceRealtimeProperties:
        """Read communicator metadata without a panel code or open session."""
        data = await self._metadata(f"{_REALTIME_PROPERTIES}/{int(device_id)}")
        return _parse_panel_object(data, DeviceRealtimeProperties.from_json, _REALTIME_PROPERTIES)

    async def _session_post(self, path: str, payload: dict[str, object]) -> tuple[int, object]:
        try:
            return await self._send("POST", path, payload=payload)
        except ArmMERequestError:
            raise PanelSessionError(f"{path} not confirmed") from None

    async def _open(self, device: DeviceSummary, code: str) -> dict[str, Any]:
        self._uncertain.add(device.device_id)
        status, data = await self._session_post(
            _OPEN_CONNECTION,
            {
                "deviceId": device.device_id,
                "deviceTypeId": device.device_type_id,
                "PanelCode": code,
                "MobileClientId": DEFAULT_CLIENT_ID,
                "data": json.dumps({"appVersion": DEFAULT_APP_VERSION}),
            },
        )
        if status == 401:
            self._uncertain.discard(device.device_id)
            raise ArmMEAuthError("ArmME rejected the panel session credentials")
        if status == 200 and isinstance(data, dict):
            # DeviceOpenInfo also accepts explicit legacy integer flags.
            succeeded = data.get("Succeeded")
            if succeeded is True or (type(succeeded) is int and succeeded == 1):
                return data
            if succeeded is False or (type(succeeded) is int and succeeded == 0):
                self._uncertain.discard(device.device_id)
                raise ArmMERequestError("Panel session rejected")
        raise PanelSessionError("Panel open not confirmed")

    async def _close(self, device_id: int) -> None:
        status, data = await self._session_post(
            _CLOSE_CONNECTION,
            {"deviceId": device_id, "MobileClientId": DEFAULT_CLIENT_ID},
        )
        if status != 200 or not isinstance(data, dict) or data.get("Succeeded") is not True:
            raise PanelSessionError("Panel close not confirmed")
        self._uncertain.discard(device_id)

    @asynccontextmanager
    async def _panel(self, device: DeviceSummary, code: str) -> AsyncIterator[DeviceOpenInfo]:
        if device.device_id in self._uncertain:
            raise PanelSessionError("Previous panel session unconfirmed; refusing to reopen")
        await self._ensure_token()
        opening = asyncio.create_task(self._open(device, code))
        cancelled = False
        try:
            data = await _settle(opening)
            info = _parse_panel_object(data, DeviceOpenInfo.from_json, _OPEN_CONNECTION, code)
            if any(s is not None and not math.isfinite(s) for s in (info.ss1, info.ss2)):
                raise ArmMERequestError("Invalid panel signal")
            yield info
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            # A malformed optional field or cancellation after a confirmed open
            # still requires exactly one close, even before the first status read.
            if opening.done() and not opening.cancelled() and opening.exception() is None:
                try:
                    await _settle(asyncio.create_task(self._close(device.device_id)))
                except PanelSessionError:
                    # Preserve cancellation. The next read still sees the guard.
                    if not cancelled:
                        raise

    async def _communicator(
        self, device: DeviceSummary, suffix: str
    ) -> tuple[ComStatus | None, bool]:
        cached = self._telemetry.get(device.device_id)
        if cached and monotonic() - cached[0] < self._interval:
            return deepcopy(cached[1]), True
        self._telemetry.pop(device.device_id, None)
        path = f"{_COM_STATUS}/{device.device_type_id}/{device.device_id}/{suffix}"
        data = await self._get(path, optional=True)
        if (
            not isinstance(data, dict)
            or data.get("Succeeded", True) is not True
            or not any(
                data.get(key) is not None
                for key in ("AcFail", "Inputs", "Outputs", "SystemVoltage", "VersionNumber")
            )
        ):
            return None, False
        try:
            result = _parse_panel_object(data, ComStatus.from_json, _COM_STATUS)
        except ArmMERequestError:
            # No stale values on a failed refresh. Never suppress auth failures.
            return None, False
        return result, False

    async def set_partition_mode(
        self,
        device: DeviceSummary,
        panel_code: str,
        *,
        mode: PartitionMode,
        partition: int = 1,
        stay_id: int = 1,
    ) -> PartitionStatus:
        """Set away, stay, sleep or disarm and return the confirmed partition state."""
        result = await self._control(device, panel_code, PartitionCommand(partition, mode, stay_id))
        assert isinstance(result, PartitionStatus)
        return result

    async def set_zone_bypass_verified(
        self,
        device: DeviceSummary,
        panel_code: str,
        *,
        zone: int,
        bypass: bool,
        partition: int = 1,
    ) -> ZoneStatus:
        """Set or remove one bypass and return the confirmed zone state."""
        result = await self._control(device, panel_code, ZoneCommand(partition, zone, bypass))
        assert isinstance(result, ZoneStatus)
        return result

    async def _send_command(self, endpoint: str, payload: dict[str, object]) -> None:
        try:
            status, data = await self._send("POST", endpoint, payload=payload)
        except ArmMERequestError:
            raise CommandUnconfirmedError("Command acknowledgement unavailable") from None
        if status == 401:
            raise ArmMEAuthError("ArmME rejected the command credentials")
        if status != 200:
            raise CommandUnconfirmedError(f"Command not confirmed: HTTP {status}")
        check_acknowledgement(data)

    async def _control(
        self, device: DeviceSummary, code: str, command: PartitionCommand | ZoneCommand
    ) -> PartitionStatus | ZoneStatus:
        validate_target(device, code, command.partition)
        async with self._lock:
            if device.device_id in self._uncertain:
                raise PanelSessionError("Previous panel session unconfirmed; refusing to reopen")
            await self._ensure_token()
            cap = await self._capability(device.device_id)
            check_capability(command, device, cap)
            async with self._panel(device, code):
                sid = new_session_id()
                path = status_path(command, device, code, DEFAULT_CLIENT_ID, sid)
                current = command.observe(await self._get(path), cap, before_write=True)
                if current is not None:
                    return current
                payload = command_payload(command, device, code, DEFAULT_CLIENT_ID, sid)
                # Cancellation must not let Close overtake an in-flight command.
                await _settle(asyncio.create_task(self._send_command(command.endpoint, payload)))
                for delay in READ_DELAYS:
                    if delay:
                        await asyncio.sleep(delay)
                    try:
                        state = command.observe(await self._get(path), cap)
                    except ArmMERequestError:
                        break
                    if state is not None:
                        return state
                raise CommandUnconfirmedError("Requested state not confirmed")

    async def read_snapshot(
        self, device: DeviceSummary, panel_code: str, *, partition: int = 1
    ) -> MonitoringSnapshot:
        """Poll once; return only after confirmed cleanup, with optional telemetry."""
        if any(
            type(n) is not int or n < 1
            for n in (device.device_id, device.device_type_id, partition)
        ):
            raise ValueError("Device ID, device type and partition must be positive integers")
        if (
            not isinstance(panel_code, str)
            or not panel_code.isascii()
            or not panel_code.isdecimal()
        ):
            raise ValueError("panel_code must be a string of digits")
        async with self._lock:
            async with self._panel(device, panel_code) as info:
                prefix = f"{device.device_type_id}/{device.device_id}/{panel_code}"
                suffix = f"{DEFAULT_CLIENT_ID}/0/{new_session_id()}"
                parts = _parse_panel_status(
                    await self._get(f"{_PARTITION_STATUS}/{prefix}/{suffix}"),
                    PartitionStatus.from_json,
                    _PARTITION_STATUS,
                    panel_code,
                )
                if isinstance(parts, ApiFailure):
                    raise ArmMERequestError("Partition status unavailable")
                zones = _parse_panel_status(
                    await self._get(f"{_ZONE_STATUS}/{prefix}/{partition}/{suffix}"),
                    ZoneStatus.from_json,
                    _ZONE_STATUS,
                    panel_code,
                )
                if isinstance(zones, ApiFailure):
                    raise ArmMERequestError("Zone status unavailable")
                com, cached = await self._communicator(device, suffix)
            if com is not None and not cached and self._interval:
                self._telemetry[device.device_id] = (monotonic(), deepcopy(com))
            return MonitoringSnapshot(
                device.device_id,
                partition,
                tuple(parts),
                tuple(zones),
                info.ss1,
                info.ss2,
                com,
                cached,
            )
