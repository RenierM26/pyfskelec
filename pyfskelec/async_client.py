"""Optional native aiohttp client for ArmME monitoring and verified controls."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from copy import deepcopy
from dataclasses import dataclass, field, replace
import json
import math
from time import monotonic
from typing import Any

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
    valid_panel_code,
    validate_target,
)
from ._protocol import (
    _CAPABILITY,
    _CLOSE_CONNECTION,
    _COM_STATUS,
    _DEVICES,
    _OPEN_CONNECTION,
    _PARTITION_STATUS,
    _PROPERTIES,
    _REALTIME_PROPERTIES,
    _ZONE_STATUS,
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
    ArmMEError,
    ArmMERequestError,
    CommandUnconfirmedError,
    PanelOpenNotSentError,
    PanelOpenRejectedError,
    PanelSessionError,
)
from .inventory import panel_inventory
from .models import (
    ApiFailure,
    ComStatus,
    DeviceCapability,
    DeviceOpenInfo,
    DeviceProperties,
    DeviceRealtimeProperties,
    DeviceSummary,
    PanelHealth,
    PartitionStatus,
    TokenBundle,
    ZoneAssignments,
    ZoneStatus,
    _PartitionView,
)

try:
    import aiohttp
except ModuleNotFoundError as error:
    if error.name != "aiohttp":
        raise
    raise ImportError("Install pyfskelec[async] for native HTTPS polling") from None

__all__ = [
    "AsyncArmMEClient",
    "MonitoringSnapshot",
    "PanelBatch",
    "PanelOpenNotSentError",
    "PanelSessionError",
]
_CLOSE_DELAYS = (1, 2, 4, 8)


class _TransportError(ArmMERequestError):
    """A request failed in transit; delivery of that request is unknown."""


@contextmanager
def _before_open() -> Iterator[None]:
    """Only preparation failed; the panel transaction has not started."""
    try:
        yield
    except _TransportError:
        raise PanelOpenNotSentError("Panel transaction could not start") from None


class _TransportTimeout(_TransportError):
    """Distinguish a timeout without retaining the request or response."""


def _transport_error(error: BaseException) -> type[_TransportError]:
    return _TransportTimeout if isinstance(error, TimeoutError) else _TransportError


class _CloseNotSent(ArmMERequestError):
    """A transient failure acquiring a connection, before sending Close."""


@dataclass(frozen=True)
class MonitoringSnapshot(_PartitionView):
    """Compare reported values, not session IDs or the time of each poll."""

    device_id: int = field(repr=False)
    partition: int
    partitions: tuple[PartitionStatus, ...]
    zones: tuple[ZoneStatus, ...]
    signal_sim1: float | None
    signal_sim2: float | None
    communicator: ComStatus | None
    communicator_cached: bool = field(compare=False)
    wifi: _wifi.WifiDiagnostics | None = None
    sigfox_enabled: bool | None = None
    health: PanelHealth = field(default_factory=PanelHealth)
    wifi_report: _wifi.WifiReport = field(default_factory=_wifi.WifiReport)
    single_partition: PartitionStatus | None = None
    zone_assignments: ZoneAssignments | None = field(default=None, repr=False)
    # A scoped batch never exposes unauthorized bulk rows through the raw tuple.
    scoped: dict[int, PartitionStatus] | None = field(default=None, repr=False)

    @property
    def partition_statuses(self) -> dict[int, PartitionStatus]:
        """Return observed, authorized rows keyed by original partition ID."""
        return (
            self.scoped.copy()
            if self.scoped is not None
            else super().partition_statuses
        )

    @property
    def selected_partition(self) -> PartitionStatus | None:
        """Keep gaps in a scoped bulk response."""
        return (
            self.scoped.get(self.partition)
            if self.scoped is not None
            else super().selected_partition
        )


@dataclass(frozen=True, slots=True)
class PanelBatch:
    """Single-session HTTPS observations; no guessed zone associations."""

    primary: MonitoringSnapshot
    extra_zones: dict[int, tuple[ZoneStatus, ...]] = field(repr=False)
    assignments: dict[int, ZoneAssignments | None] = field(repr=False)
    identified_zones: dict[int, frozenset[int]] = field(repr=False)


@dataclass(frozen=True, slots=True)
class _ReadScope:
    device: DeviceSummary
    pin: str = field(repr=False)
    sid: str = field(repr=False)
    capability: DeviceCapability
    primary: int

    def path(self, zone_partition: int | None = None) -> str:
        """Use the same session for all explicitly scoped reads."""
        return panel_status_path(
            self.device.device_type_id,
            self.device.device_id,
            self.pin,
            DEFAULT_CLIENT_ID,
            self.sid,
            partition=zone_partition,
        )


async def _settle[T](task: asyncio.Task[T]) -> T:
    """Settle a dispatched panel POST before releasing the session on cancellation."""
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
        timeout = self._timeout
        if path in (_OPEN_CONNECTION, _CLOSE_CONNECTION) and timeout.total is not None:
            # A total timeout alone cannot tell us whether a POST was sent.
            # Give pool/socket acquisition a distinct, earlier deadline. Do not
            # let aiohttp round it up to the total timeout on longer requests.
            timeout = aiohttp.ClientTimeout(
                total=timeout.total,
                connect=timeout.total * 0.9,
                ceil_threshold=math.inf,
            )
        received = False
        failure: type[ArmMERequestError] = _TransportError
        try:
            async with self._session.request(
                method,
                DEFAULT_BASE_URL + path,
                headers=headers,
                data=form,
                json=payload,
                allow_redirects=False,
                raise_for_status=False,
                timeout=timeout,
            ) as response:
                received = True
                status = response.status
                if status != 200 and not (form is not None and status == 400):
                    return status, None
                body = await response.read()
        except (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError) as err:
            # Only connector-specific failures before a response are conclusive.
            # Never retry TLS validation errors, HTTP errors or lost replies.
            if not received and method == "POST" and path == _OPEN_CONNECTION:
                failure = PanelOpenNotSentError
            elif (
                not received
                and method == "POST"
                and path == _CLOSE_CONNECTION
                and not isinstance(err, aiohttp.ClientSSLError)
            ):
                failure = _CloseNotSent
            else:
                failure = _transport_error(err)
        except (aiohttp.ClientError, TimeoutError, OSError) as err:
            failure = _transport_error(err)
        except ValueError:
            failure = ArmMERequestError
        else:
            try:
                return status, json.loads(body)
            except (ValueError, RecursionError):
                pass
            raise ArmMERequestError("Invalid ArmME JSON response")
        # Keep URLs, PINs and response bodies out of the exception chain.
        raise failure("ArmME HTTPS request failed")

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

    async def _get(
        self, path: str, *, optional: bool = False, retry_on_401: bool = True
    ) -> object:
        # Only idempotent reads may be retried. Never replay a panel open or close.
        for attempt in range(2):
            if attempt:
                # A refresh failure affects the whole session, even on an optional GET.
                await self._refresh()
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
            await self._ensure_token()
            return await self._get(path)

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
        data = await self._get(f"{_CAPABILITY}/{DEFAULT_CLIENT_ID}/{int(device_id)}")
        return _parse_capability(data)

    async def get_device_capability(self, device_id: int) -> DeviceCapability:
        """Read the advertised operations and limits for one panel."""
        async with self._lock:
            await self._ensure_token()
            return await self._capability(device_id)

    async def get_device_properties(self, device_id: int) -> DeviceProperties:
        """Read configuration and zone names without opening the panel."""
        endpoint = _PROPERTIES
        data = await self._metadata(f"{endpoint}/{DEFAULT_CLIENT_ID}/{int(device_id)}")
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
            await self._ensure_token()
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
    ) -> PartitionStatus:
        """Verify a mode change; single-status arming needs explicit opt-in."""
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
    ) -> ZoneStatus:
        """Set or remove one bypass and return the confirmed zone state."""
        result = await self._control(
            device, panel_code, ZoneCommand(partition, zone, bypass)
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

    async def _control(
        self, device: DeviceSummary, code: str, command: PartitionCommand | ZoneCommand
    ) -> PartitionStatus | ZoneStatus:
        validate_target(device, code, command.partition)
        async with self._lock:
            self._sessions.check(device.device_id)
            with _before_open():
                await self._ensure_token()
                cap = await self._capability(device.device_id)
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
        # One optional GET in the open session, with no redirects or retries.
        try:
            status, data = await self._send("GET", path)
        except ArmMERequestError:
            return None
        if status == 401:
            raise ArmMEAuthError("ArmME authentication rejected")
        return _assignments.parse_assignments(data, partition, limit)

    async def _batch_get(self, path: str) -> object:
        """Do not retry or mistake an expired login for an absent secondary."""
        status, data = await self._send("GET", path)
        if status == 401:
            raise ArmMEAuthError("ArmME authentication rejected")
        if status != 200:
            raise ArmMERequestError(f"ArmME status request failed: HTTP {status}")
        return data

    async def _batch_status(
        self, scope: _ReadScope, numbers: tuple[int, ...]
    ) -> dict[int, PartitionStatus]:
        if scope.capability.partition_all_status:
            rows = _parse_panel_status(
                await self._batch_get(scope.path()),
                PartitionStatus.from_json,
                _PARTITION_STATUS,
                scope.pin,
            )
            if isinstance(rows, ApiFailure):
                raise ArmMERequestError("Partition status unavailable")
            return {n: rows[n - 1] for n in numbers if n <= len(rows)}
        result = {}
        for n in numbers:
            path = single_partition_path(
                scope.device, scope.pin, n, DEFAULT_CLIENT_ID, scope.sid
            )
            try:
                result[n] = _parse_single_partition(
                    await self._batch_get(path), n, scope.pin
                )
            except ArmMERequestError as err:
                if n == scope.primary or isinstance(err, _TransportError):
                    raise
        return result

    async def _batch_zones(
        self, scope: _ReadScope, n: int
    ) -> tuple[tuple[ZoneStatus, ...], frozenset[int]]:
        data = await self._batch_get(scope.path(n))
        rows = _parse_panel_status(data, ZoneStatus.from_json, _ZONE_STATUS, scope.pin)
        if isinstance(rows, ApiFailure) or len(rows) > scope.capability.zones:
            raise ArmMERequestError("Invalid zone report")
        # The parser already verified every explicit ID against its position.
        ids = (
            frozenset(k for k, item in enumerate(data, 1) if "ZoneId" in item)
            if isinstance(data, list)
            else frozenset()
        )
        return tuple(rows), ids

    async def _batch_links(
        self,
        scope: _ReadScope,
        statuses: dict[int, PartitionStatus],
        limit: int | None,
        zone_partitions: tuple[int, ...] | None,
    ) -> PanelBatch:
        links: dict[int, ZoneAssignments | None] = {}
        zones: dict[int, tuple[ZoneStatus, ...]] = {}
        identified: dict[int, frozenset[int]] = {}
        if scope.capability.zone_status and scope.capability.zones:
            for n in statuses:
                if zone_partitions is not None and n not in zone_partitions:
                    continue
                try:
                    zones[n], identified[n] = await self._batch_zones(scope, n)
                except ArmMERequestError as err:
                    if n == scope.primary or isinstance(err, _TransportError):
                        raise
                    continue
                if limit is not None:
                    links[n] = await self._zone_assignments(
                        scope.device, scope.pin, n, scope.sid, limit
                    )
        primary = MonitoringSnapshot(
            scope.device.device_id,
            scope.primary,
            (),
            zones.pop(scope.primary, ()),
            None,
            None,
            None,
            False,
            single_partition=None
            if scope.capability.partition_all_status
            else statuses[scope.primary],
            scoped=statuses,
        )
        return PanelBatch(primary, zones, links, identified)

    async def read_panel(
        self,
        device: DeviceSummary,
        panel_code: str,
        *,
        capability: DeviceCapability,
        partition: int,
        include_zone_assignments: bool = True,
        zone_partitions: tuple[int, ...] | None = None,
        wifi: _wifi.WifiMode = "off",
    ) -> PanelBatch:
        """Observe assigned HTTPS partitions in one guarded session.

        Use partition_statuses rather than the positional partitions tuple.
        Missing secondary reports are unavailable, never filled from another
        target. Caller supplies a freshly verified device and capability.

        By default read zones for every reporting partition. Pass a tuple
        of distinct granted numbers including the primary to limit zone
        status and membership requests, without filtering alarm states.
        """
        _wifi.validate_mode(wifi)
        inventory = panel_inventory(device, capability)
        if (
            type(partition) is not int
            or partition not in inventory.partitions
            or not (capability.partition_status or capability.partition_all_status)
            or device.is_rest is not True
            or not valid_panel_code(panel_code)
        ):
            raise ArmMERequestError("Unavailable HTTPS panel scope")
        if zone_partitions is not None and (
            type(zone_partitions) is not tuple
            or len(zone_partitions) > len(inventory.partitions)
            or any(
                type(n) is not int or n not in inventory.partitions
                for n in zone_partitions
            )
            or partition not in zone_partitions
            or len(set(zone_partitions)) != len(zone_partitions)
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
        async with self._lock:
            async with self._panel(device, panel_code) as info:
                scope = _ReadScope(
                    device, panel_code, new_session_id(), capability, partition
                )
                statuses = await self._batch_status(scope, numbers)
                batch = await self._batch_links(scope, statuses, limit, zone_partitions)
                com, cached = await self._communicator(device, scope.sid)
                probe = await self._wifi_diagnostics(device, scope.sid, wifi)
            if com is not None and not cached and self._interval:
                self._telemetry[device.device_id] = (monotonic(), deepcopy(com))
            snapshot = replace(
                batch.primary,
                signal_sim1=info.ss1,
                signal_sim2=info.ss2,
                communicator=com,
                communicator_cached=cached,
                wifi=probe.wifi,
                wifi_report=probe.report,
                health=PanelHealth.from_session(info, com),
                sigfox_enabled=info.sigfox_enabled
                if isinstance(info.sigfox_enabled, bool)
                else None,
            )
            return replace(batch, primary=snapshot)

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
        async with self._lock:
            async with self._panel(device, panel_code) as info:
                sid = new_session_id()
                args = (
                    device.device_type_id,
                    device.device_id,
                    panel_code,
                    DEFAULT_CLIENT_ID,
                    sid,
                )
                selected = None
                if single:
                    path = single_partition_path(
                        device, panel_code, partition, DEFAULT_CLIENT_ID, sid
                    )
                    selected = _parse_single_partition(
                        await self._get(path), partition, panel_code
                    )
                    parts: list[PartitionStatus] = []
                else:
                    rows = _parse_panel_status(
                        await self._get(panel_status_path(*args)),
                        PartitionStatus.from_json,
                        _PARTITION_STATUS,
                        panel_code,
                    )
                    if isinstance(rows, ApiFailure):
                        raise ArmMERequestError("Partition status unavailable")
                    parts = rows
                zones = _parse_panel_status(
                    await self._get(panel_status_path(*args, partition=partition)),
                    ZoneStatus.from_json,
                    _ZONE_STATUS,
                    panel_code,
                )
                if isinstance(zones, ApiFailure):
                    raise ArmMERequestError("Zone status unavailable")
                com, cached = await self._communicator(device, sid)
                assignments = await self._zone_assignments(
                    device, panel_code, partition, sid, limit
                )
                probe = await self._wifi_diagnostics(device, sid, wifi)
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
                wifi=probe.wifi,
                wifi_report=probe.report,
                single_partition=selected,
                zone_assignments=assignments,
                health=PanelHealth.from_session(info, com),
                sigfox_enabled=info.sigfox_enabled
                if isinstance(info.sigfox_enabled, bool)
                else None,
            )
