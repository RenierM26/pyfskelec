"""Optional native aiohttp client for ArmME monitoring and verified controls."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable as _Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from copy import deepcopy
from dataclasses import dataclass as _dataclass, field as _field, replace
import json as _json
import math
from time import monotonic
from types import SimpleNamespace as _SimpleNamespace
from typing import Any

from . import _assignments, _async_transport, _wifi
from ._async_transport import (
    _CloseNotSent,
    _TransportError,
    _TransportTimeout,
    aiohttp,
    wifi_scan_trace,
)
from ._auth import AccountAuth, RefreshCredential
from ._controls import (
    READ_DELAYS,
    ControlTarget,
    PartitionCommand,
    PartitionMode,
    Verification,
    ZoneCommand,
    check_acknowledgement,
    check_capability,
    command_payload,
    status_path,
    valid_panel_code,
    validate_control_request,
    validate_target,
)
from ._monitoring import PanelReader as _PanelReader
from ._protocol import (
    _CAPABILITY,
    _CLOSE_CONNECTION,
    _COM_STATUS,
    _DEVICES,
    _OPEN_CONNECTION,
    _PROPERTIES,
    _REALTIME_PROPERTIES,
    _parse_capability,
    _parse_devices,
    _parse_panel_object,
    _parse_token_data,
    close_payload,
    communicator_path,
    new_session_id,
    open_payload,
    panel_status_path as _panel_status_path,
    single_partition_path as _single_partition_path,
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
    ArmMEError,
    ArmMERequestError,
    CommandRejectedError,
    CommandUnconfirmedError,
    PanelIdentityError,
    PanelOpenNotSentError,
    PanelOpenRejectedError,
    PanelSessionError,
)
from .inventory import panel_inventory, resolve_panel_metadata
from .models import (
    ApiFailure as _ApiFailure,
    ComStatus,
    DeviceCapability,
    DeviceConfigNames,
    DeviceOpenInfo,
    DeviceProperties,
    DeviceRealtimeProperties,
    DeviceSummary,
    PanelHealth,
    PartitionStatus,
    TokenBundle,
    ZoneAssignments,
    ZoneStatus,
)
from .panel import MonitoringSnapshot, PanelBatch, PanelView

# Preserve named imports alongside the documented __all__.
ApiFailure = _ApiFailure
json = _json
SimpleNamespace = _SimpleNamespace
dataclass = _dataclass
field = _field
panel_status_path = _panel_status_path
single_partition_path = _single_partition_path

__all__ = [
    "AsyncArmMEClient",
    "ControlTarget",
    "MonitoringSnapshot",
    "PanelBatch",
    "PanelOpenNotSentError",
    "PanelSessionError",
    "PanelView",
    "wifi_scan_trace",
]
_CLOSE_DELAYS = (1, 2, 4, 8)


def _valid_scope(
    selection: tuple[int, ...], allowed: tuple[int, ...], primary: int
) -> bool:
    """Reject malformed or widening selections before opening a panel session."""
    return (
        type(selection) is tuple
        and len(selection) <= len(allowed)
        and all(type(n) is int and n in allowed for n in selection)
        and primary in selection
        and len(set(selection)) == len(selection)
    )


@contextmanager
def _before_open() -> Iterator[None]:
    """Only preparation failed; the panel transaction has not started."""
    try:
        yield
    except _TransportError:
        raise PanelOpenNotSentError("Panel transaction could not start") from None


async def _settle[T](task: asyncio.Task[T]) -> T:
    """Settle a dispatched POST before releasing the client lock on cancellation."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError as cancelled:
        while not task.done():
            with suppress(asyncio.CancelledError, ArmMEError):
                await asyncio.shield(task)
        if not task.cancelled():
            # Preserve a definite Open outcome on this cancellation only.
            failure = task.exception()
            if isinstance(failure, (PanelOpenRejectedError, PanelOpenNotSentError)):
                raise cancelled from failure
        raise


class AsyncArmMEClient(AccountAuth):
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
        # Reserve one request plus a chance to renew or Close. aiohttp can
        # round a request deadline up to the next second.
        self._panel_window = 2 * (timeout + 1)
        self._interval = communicator_interval
        self._lock = asyncio.Lock()
        super().__init__()
        self._sessions = PanelSessions()
        self._telemetry: dict[int, tuple[float, ComStatus]] = {}

    def panel_session_pending(self, device_id: int) -> bool:
        """Return whether an Open is in progress or still needs confirmed cleanup.

        Check after awaiting a transaction (including cancellation) before
        replacing this client. A true result is not permission to retry Close.
        """
        return self._sessions.pending(device_id)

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
        return await _async_transport.send(
            self._session,
            self._timeout,
            DEFAULT_BASE_URL,
            method,
            path,
            headers,
            form,
            payload,
        )

    async def _authenticate(
        self, form: dict[str, str], previous: RefreshCredential | None = None
    ) -> TokenBundle:
        form.update(client_id=DEFAULT_CLIENT_ID, client_secret=DEFAULT_CLIENT_SECRET)
        status, data = await self._send("POST", "/Token", form=form)
        bundle = _parse_token_data(status, data, refresh=previous is not None)
        return self._install_token(bundle, monotonic(), previous)

    async def login_password(self, username: str, password: str) -> TokenBundle:
        """Sign in without retaining the password for automatic retries."""
        async with self._lock:
            bundle = await self._authenticate(
                {"grant_type": "password", "username": username, "password": password}
            )
            self._telemetry.clear()
            return bundle

    async def login_refresh(self, credential: RefreshCredential) -> TokenBundle:
        """Sign in on a new client using a caller-stored refresh credential."""
        async with self._lock:
            return await self._refresh(self._restore(credential))

    async def _refresh(self, saved: RefreshCredential | None = None) -> TokenBundle:
        # The issuer may already have retired the previous credential. Settle
        # only this bounded exchange (including rejection/rotation), never the
        # cancelled read or command that triggered it. The caller owns the lock.
        return await _settle(asyncio.create_task(self._exchange_refresh(saved)))

    async def _exchange_refresh(self, saved: RefreshCredential | None) -> TokenBundle:
        with self._refresh_grant(monotonic(), saved) as previous:
            return await self._authenticate(
                {
                    "grant_type": "refresh_token",
                    "refresh_token": previous.refresh_token,
                },
                previous,
            )

    async def refresh(self) -> TokenBundle:
        """Refresh credentials under the same lock as the panel transaction."""
        async with self._lock:
            return await self._refresh()

    async def _ensure_token(self, *, panel: bool = False, force: bool = False) -> None:
        reserve = self._panel_window if panel else 0
        if force or self._needs_refresh(monotonic(), reserve=reserve):
            await self._refresh()
            self._check_renewal(monotonic(), reserve=reserve)

    async def _get(
        self,
        path: str,
        *,
        optional: bool = False,
        retry_on_401: bool = True,
        panel: bool = True,
    ) -> object:
        # Only idempotent reads may be retried. Never replay a panel open or close.
        for attempt in range(2):
            # Renewal failure affects the whole transaction, even on an optional GET.
            await self._ensure_token(panel=panel, force=bool(attempt))
            try:
                status, data = await self._send("GET", path)
                if status == 200:
                    return data
                if status != 401 or not retry_on_401:
                    raise ArmMERequestError(
                        f"ArmME status request failed: HTTP {status}"
                    )
            except ArmMERequestError:
                if optional:
                    return None
                raise
        raise ArmMEAuthError("ArmME authentication rejected")

    async def _metadata(self, path: str) -> object:
        async with self._lock:
            return await self._get(path, panel=False)

    async def list_devices(self) -> list[DeviceSummary]:
        """Return the devices on the authenticated account."""
        data = await self._metadata(f"{_DEVICES}/{DEFAULT_CLIENT_ID}")
        return _parse_devices(data)

    async def get_device_by_id(self, device_id: int) -> DeviceSummary | None:
        """Select a configured panel during coordinator setup."""
        return next(
            (d for d in await self.list_devices() if d.device_id == device_id), None
        )

    async def _capability(self, device_id: int) -> DeviceCapability:
        data = await self._get(
            f"{_CAPABILITY}/{DEFAULT_CLIENT_ID}/{int(device_id)}", panel=False
        )
        return _parse_capability(data)

    async def get_device_capability(self, device_id: int) -> DeviceCapability:
        """Read the advertised operations and limits for one panel."""
        async with self._lock:
            return await self._capability(device_id)

    async def get_device_properties(self, device_id: int) -> DeviceProperties:
        """Read configuration and zone names without opening the panel."""
        async with self._lock:
            return await self._properties(device_id)

    async def _properties(self, device_id: int) -> DeviceProperties:
        endpoint = _PROPERTIES
        data = await self._get(
            f"{endpoint}/{DEFAULT_CLIENT_ID}/{int(device_id)}", panel=False
        )
        if isinstance(data, dict) and data.get("Succeeded", True) is not True:
            raise ArmMERequestError("Device properties unavailable")
        return _parse_panel_object(data, DeviceProperties.from_json, endpoint)

    async def get_device_realtime_properties(
        self, device_id: int
    ) -> DeviceRealtimeProperties:
        """Read communicator metadata without a panel code or open session."""
        data = await self._metadata(f"{_REALTIME_PROPERTIES}/{int(device_id)}")
        return _parse_panel_object(
            data, DeviceRealtimeProperties.from_json, _REALTIME_PROPERTIES
        )

    async def _session_post(
        self, path: str, payload: dict[str, object]
    ) -> tuple[int, object]:
        try:
            if path == _CLOSE_CONNECTION:
                # Backoff and all connection attempts share one request budget.
                async with asyncio.timeout(self._timeout.total):
                    for delay in _CLOSE_DELAYS:
                        try:
                            return await self._send("POST", path, payload=payload)
                        except _CloseNotSent:
                            await asyncio.sleep(delay)
                    return await self._send("POST", path, payload=payload)
            return await self._send("POST", path, payload=payload)
        except PanelOpenNotSentError:
            raise
        except (ArmMERequestError, TimeoutError):
            pass
        raise PanelSessionError(f"{path} not confirmed")

    async def _open(self, device: DeviceSummary, code: str) -> dict[str, Any]:
        payload = open_payload(
            device.device_id,
            device.device_type_id,
            code,
            DEFAULT_CLIENT_ID,
            DEFAULT_APP_VERSION,
        )
        self._sessions.begin(device.device_id)
        try:
            status, data = await self._session_post(_OPEN_CONNECTION, payload)
        except PanelOpenNotSentError:
            self._sessions.open_not_sent(device.device_id)
            raise
        reply = self._sessions.opened(device.device_id, status, data)
        require_open(reply["Succeeded"])
        return reply

    async def _close(self, device_id: int) -> None:
        status, data = await self._session_post(
            _CLOSE_CONNECTION,
            close_payload(device_id, DEFAULT_CLIENT_ID),
        )
        require_close(self._sessions.closed(device_id, status, data))

    @asynccontextmanager
    async def _panel(
        self, device: DeviceSummary, code: str
    ) -> AsyncIterator[DeviceOpenInfo]:
        self._sessions.check(device.device_id)
        with _before_open():
            await self._ensure_token(panel=True)
        opening = asyncio.create_task(self._open(device, code))
        cancelled = False
        try:
            data = await _settle(opening)
            yield parse_open_info(data, code)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            # A malformed optional field or cancellation after a confirmed open
            # still requires exactly one close, even before the first status read.
            if (
                opening.done()
                and not opening.cancelled()
                and opening.exception() is None
            ):
                try:
                    await _settle(asyncio.create_task(self._close(device.device_id)))
                except PanelSessionError:
                    # Preserve cancellation. The next read still sees the guard.
                    if not cancelled:
                        raise

    async def _communicator(
        self, device: DeviceSummary, sid: str
    ) -> tuple[ComStatus | None, bool]:
        cached = self._telemetry.get(device.device_id)
        if cached and monotonic() - cached[0] < self._interval:
            return deepcopy(cached[1]), True
        self._telemetry.pop(device.device_id, None)
        path = communicator_path(
            device.device_type_id, device.device_id, DEFAULT_CLIENT_ID, sid
        )
        data = await self._get(path, optional=True)
        if (
            not isinstance(data, dict)
            or data.get("Succeeded", True) is not True
            or not any(
                data.get(key) is not None
                for key in (
                    "AcFail",
                    "Inputs",
                    "Outputs",
                    "SystemVoltage",
                    "VersionNumber",
                )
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
        allow_single_stay: bool = False,
        allow_single_arm: bool = False,
        approve_target: Callable[[ControlTarget], bool] | None = None,
    ) -> PartitionStatus:
        """Verify a mode change; single-status arming needs explicit opt-in.

        With approve_target, refresh identity, capabilities and grants under
        the command lock. The synchronous callback must return True before
        Open. It cannot replace the SDK's access and verification checks.
        """
        result = await self._control(
            device,
            panel_code,
            PartitionCommand(
                partition,
                mode,
                stay_id,
                allow_single_stay=allow_single_stay,
                allow_single_arm=allow_single_arm,
            ),
            approve_target,
        )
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
        approve_target: Callable[[ControlTarget], bool] | None = None,
    ) -> ZoneStatus:
        """Verify one bypass with the same optional approval as set_partition_mode."""
        result = await self._control(
            device, panel_code, ZoneCommand(partition, zone, bypass), approve_target
        )
        assert isinstance(result, ZoneStatus)
        return result

    async def _send_command(self, endpoint: str, payload: dict[str, object]) -> None:
        try:
            status, data = await self._send("POST", endpoint, payload=payload)
        except ArmMERequestError:
            raise CommandUnconfirmedError(
                "Command acknowledgement unavailable"
            ) from None
        if status == 401:
            raise ArmMEAuthError("ArmME rejected the command credentials")
        if status != 200:
            raise CommandUnconfirmedError(f"Command not confirmed: HTTP {status}")
        check_acknowledgement(data)

    async def _control_target(
        self, expected: DeviceSummary, capability: DeviceCapability
    ) -> ControlTarget:
        """Resolve a single, unambiguous target without re-entering the lock."""
        devices = _parse_devices(
            await self._get(f"{_DEVICES}/{DEFAULT_CLIENT_ID}", panel=False)
        )
        matches = [d for d in devices if d.device_id == expected.device_id]
        if len(matches) != 1 or not capability.matches_device(expected):
            raise PanelIdentityError("Missing or inconsistent control target")
        device, names = resolve_panel_metadata(
            matches[0], await self._properties(expected.device_id)
        )
        if not capability.matches_device(device) or (
            expected.serial_no and device.serial_no != expected.serial_no
        ):
            raise PanelIdentityError("Changed control identity")
        return ControlTarget(device, capability, names)

    async def _control(
        self,
        device: DeviceSummary,
        code: str,
        command: PartitionCommand | ZoneCommand,
        approve_target: Callable[[ControlTarget], bool] | None,
    ) -> PartitionStatus | ZoneStatus:
        if approve_target is None:
            validate_target(device, code, command.partition)
        else:
            # A previously denied grant can be restored, but only a fresh
            # listing in this same transaction may establish that.
            validate_control_request(device, code, command.partition)
        async with self._lock:
            self._sessions.check(device.device_id)
            with _before_open():
                cap = await self._capability(device.device_id)
                if approve_target is not None:
                    target = await self._control_target(device, cap)
                    device = target.device
                    # Do not share mutable nested account data with a callback
                    # that could inadvertently change the target we validate.
                    if approve_target(deepcopy(target)) is not True:
                        raise CommandRejectedError("Target not approved")
                    validate_target(device, code, command.partition)
            check_capability(command, device, cap)
            async with self._panel(device, code):
                sid = new_session_id()
                verification = Verification(command, cap)
                path = status_path(
                    command, device, code, DEFAULT_CLIENT_ID, sid, capability=cap
                )
                current = verification.observe(
                    await self._get(path, retry_on_401=not verification.single),
                    before_write=True,
                )
                if current is not None:
                    return current
                await self._ensure_token(panel=True)
                payload = command_payload(command, device, code, DEFAULT_CLIENT_ID, sid)
                # Cancellation must not let Close overtake an in-flight command.
                await _settle(
                    asyncio.create_task(self._send_command(command.endpoint, payload))
                )
                for delay in verification.delays(READ_DELAYS):
                    if delay:
                        await asyncio.sleep(delay)
                    try:
                        state = verification.observe(
                            await self._get(path, retry_on_401=not verification.single)
                        )
                    except ArmMERequestError:
                        break
                    if state is not None:
                        return state
                raise CommandUnconfirmedError("Requested state not confirmed")

    async def _wifi_diagnostics(
        self, device: DeviceSummary, sid: str, mode: _wifi.WifiMode
    ) -> _wifi.Probe:
        if mode != "off":
            await self._ensure_token(panel=True)
        # Bound the whole optional sequence, not each read independently.
        deadline = asyncio.get_running_loop().time() + 8

        async def request(path: str) -> object:
            payload = _wifi.payload(
                path, device.device_id, device.device_type_id, DEFAULT_CLIENT_ID, sid
            )
            try:
                async with asyncio.timeout_at(deadline):
                    status, data = await self._send("POST", path, payload=payload)
            except TimeoutError:
                # Do not replace cancellation in _settle with an expired deadline.
                return _wifi.WifiOutcome.TIMEOUT
            if status == 401:
                raise ArmMEAuthError("ArmME authentication rejected")
            return data if status == 200 else _wifi.WifiOutcome.REQUEST_FAILED

        async def post(path: str) -> object:
            if asyncio.get_running_loop().time() >= deadline:
                return _wifi.WifiOutcome.TIMEOUT
            try:
                # Settle a dispatched POST before Close, even on cancellation.
                return await _settle(asyncio.create_task(request(path)))
            except _TransportTimeout:
                return _wifi.WifiOutcome.TIMEOUT
            except _TransportError:
                return _wifi.WifiOutcome.REQUEST_FAILED
            except ArmMERequestError:
                return _wifi.WifiOutcome.INVALID_RESPONSE

        probe = _wifi.Probe(mode, device.device_id)
        steps = probe.steps()
        path = next(steps, None)
        while path is not None:
            reply = await post(path)
            try:
                path = steps.send(reply)
            except StopIteration:
                break
        return probe

    async def _zone_assignments(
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
            device, panel_code, partition, DEFAULT_CLIENT_ID, sid
        )
        await self._ensure_token(panel=True)
        # One optional GET in the open session, with no redirects or retries.
        try:
            status, data = await self._send("GET", path)
        except ArmMERequestError:
            return None
        if status == 401:
            raise ArmMEAuthError("ArmME authentication rejected")
        return _assignments.parse_assignments(data, partition, limit)

    async def _batch_get(self, path: str) -> object:
        """The reader checks access before entering optional-row error handling."""
        status, data = await self._send("GET", path)
        if status == 401:
            raise ArmMEAuthError("ArmME authentication rejected")
        if status != 200:
            raise ArmMERequestError(f"ArmME status request failed: HTTP {status}")
        return data

    async def read_panel(
        self,
        device: DeviceSummary,
        panel_code: str,
        *,
        capability: DeviceCapability,
        partition: int,
        names: DeviceConfigNames | None = None,
        include_zone_assignments: bool = True,
        partitions: tuple[int, ...] | None = None,
        zone_partitions: tuple[int, ...] | None = None,
        wifi: _wifi.WifiMode = "off",
    ) -> PanelView:
        """Observe assigned HTTPS partitions in one guarded session.

        Use partition(number) for a scoped view or primary.partition_statuses
        for observed rows. Optional verified names label Stay profiles.
        Missing secondary reports are unavailable, never filled from another
        target. Caller supplies a freshly verified device and capability.

        By default read all assigned partitions. Use partitions to narrow
        alarm and zone reads, and zone_partitions to further limit just
        zone and membership requests. Each selection must include the
        primary and contain only distinct, granted partition numbers.
        """
        _wifi.validate_mode(wifi)
        inventory = panel_inventory(device, capability, names)
        if (
            type(partition) is not int
            or partition not in inventory.partitions
            or not (capability.partition_status or capability.partition_all_status)
            or device.is_rest is not True
            or not valid_panel_code(panel_code)
        ):
            raise ArmMERequestError("Unavailable HTTPS panel scope")
        if partitions is not None:
            if not _valid_scope(partitions, inventory.partitions, partition):
                raise ArmMERequestError("Unavailable HTTPS panel scope")
            # Narrow the view and reads, never the device's real grants or roles.
            inventory = replace(
                inventory,
                partitions=tuple(n for n in inventory.partitions if n in partitions),
            )
        if zone_partitions is not None and not _valid_scope(
            zone_partitions, inventory.partitions, partition
        ):
            raise ArmMERequestError("Unavailable HTTPS zone scope")
        limit = _assignments.assignment_limit(
            device,
            capability,
            partition,
            panel_code,
            requested=include_zone_assignments,
        )
        numbers = (partition, *(n for n in inventory.partitions if n != partition))

        async def read(sid: str) -> PanelBatch:
            reader = _PanelReader(
                device,
                panel_code,
                sid,
                DEFAULT_CLIENT_ID,
                partition,
                self._batch_get,
                self._zone_assignments,
            )
            return await reader.batch(
                capability,
                numbers,
                limit,
                zone_partitions,
                ensure_access=lambda: self._ensure_token(panel=True),
            )

        batch = await self._monitor(device, panel_code, wifi, read)
        return PanelView(
            batch.primary,
            batch.extra_zones,
            batch.assignments,
            batch.identified_zones,
            device=device,
            capability=capability,
            inventory=inventory,
        )

    async def read_snapshot(
        self,
        device: DeviceSummary,
        panel_code: str,
        *,
        partition: int = 1,
        wifi: _wifi.WifiMode = "off",
        capability: DeviceCapability | None = None,
        include_zone_assignments: bool = False,
    ) -> MonitoringSnapshot:
        """Poll once, using the supplied capability to select the status route.

        Only network/full reads IPs; only signal/full scans.
        Opt into separate zone membership with a current capability.
        """
        _wifi.validate_mode(wifi)
        if any(
            type(n) is not int or n < 1
            for n in (device.device_id, device.device_type_id, partition)
        ):
            raise ValueError(
                "Device ID, device type and partition must be positive integers"
            )
        if not valid_panel_code(panel_code):
            raise ValueError("panel_code must be a string of digits")
        single = use_single_partition_status(device, capability, partition)
        limit = _assignments.assignment_limit(
            device,
            capability,
            partition,
            panel_code,
            requested=include_zone_assignments,
        )

        async def read(sid: str) -> PanelBatch:
            reader = _PanelReader(
                device,
                panel_code,
                sid,
                DEFAULT_CLIENT_ID,
                partition,
                self._get,
                self._zone_assignments,
            )
            return await reader.snapshot(single)

        batch = await self._monitor(device, panel_code, wifi, read, primary_limit=limit)
        return batch.primary

    async def _monitor(
        self,
        device: DeviceSummary,
        panel_code: str,
        wifi: _wifi.WifiMode,
        read: Callable[[str], _Awaitable[PanelBatch]],
        *,
        primary_limit: int | None = None,
    ) -> PanelBatch:
        """One transaction, with telemetry published only after a confirmed Close."""
        async with self._lock:
            async with self._panel(device, panel_code) as info:
                sid = new_session_id()
                batch = await read(sid)
                com, cached = await self._communicator(device, sid)
                # Legacy snapshots read links after ComStatus. Scoped batches
                # read them alongside each selected partition's zones.
                assignments = None
                if primary_limit is not None:
                    assignments = await self._zone_assignments(
                        device, panel_code, batch.primary.partition, sid, primary_limit
                    )
                probe = await self._wifi_diagnostics(device, sid, wifi)
            if com is not None and not cached and self._interval:
                self._telemetry[device.device_id] = (monotonic(), deepcopy(com))
            primary = replace(
                batch.primary,
                signal_sim1=info.ss1,
                signal_sim2=info.ss2,
                communicator=com,
                communicator_cached=cached,
                wifi=probe.wifi,
                wifi_report=probe.report,
                zone_assignments=assignments,
                health=PanelHealth.from_session(info, com),
                sigfox_enabled=info.sigfox_enabled
                if isinstance(info.sigfox_enabled, bool)
                else None,
            )
            return replace(batch, primary=primary)
