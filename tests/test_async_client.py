"""Exercise the coordinator API against a loopback server, never the cloud."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import wraps
import json
import traceback
from typing import Any
from uuid import UUID

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest

from pyfskelec import (
    ArmMEAuthError,
    ArmMERequestError,
    CommandRejectedError,
    ControlTarget,
    DeviceCapability,
    DeviceConfigNames,
    DeviceSummary,
    PanelIdentityError,
    PanelOpenNotSentError,
    PartitionStatus,
    RefreshCredential,
    async_client,
    panel_inventory,
)
from pyfskelec.async_client import AsyncArmMEClient, PanelSessionError
from pyfskelec.const import DEFAULT_APP_VERSION, DEFAULT_CLIENT_ID

_CODE = "001234"
_PASSWORD = "fixture-password"
_DEVICE_ROW = {"DeviceId": 42, "DeviceTypeId": 7, "Enabled": True, "IsRest": True}
_DEVICE = DeviceSummary.from_json(_DEVICE_ROW)
_POLL = ["Open", "PartitionStatusAll", "ZoneStatus", "ComStatus", "Close"]
_DEFAULTS: dict[str, object] = {
    "Token": {"access_token": "fixture-token", "refresh_token": "fixture-refresh"},
    "list": [_DEVICE_ROW],
    "GetDeviceProperties": {
        "DeviceId": 42,
        "DeviceConfig": '{"ZoneNames":{"1":"Gate"}}',
    },
    "GetDeviceRealtimeProperties": {"SS1": -65, "SerialReady": False},
    "Open": {"Succeeded": True, "SS1": -61, "SS2": 0},
    "PartitionStatusAll": [{"AwayArmed": False, "Alarmed": True}],
    "ZoneStatus": [{"IsActive": True, "Bypassed": False}],
    "ComStatus": {"Inputs": [True], "Outputs": [False], "SystemVoltage": 12.7},
    "Close": {"Succeeded": True},
}


def _run[**P](test: Callable[P, Coroutine[Any, Any, None]]) -> Callable[P, None]:
    @wraps(test)
    def run(*args: P.args, **kwargs: P.kwargs) -> None:
        asyncio.run(test(*args, **kwargs))

    return run


class _Cloud:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.paths: list[str] = []
        self.auth: list[str | None] = []
        self.posts: list[dict[str, object]] = []
        self.grants: list[tuple[str, str]] = []
        self.replies: dict[str, list[object]] = {}
        self.pause_at: str | None = None
        self.started = asyncio.Event()
        self.resume = asyncio.Event()
        self.now = 0
        self.step = 0

    async def respond(self, request: web.Request) -> web.Response:
        path = request.path
        name = "Token" if path == "/Token" else path.split("/")[3]
        if name == "Wifi":
            name = path.split("/")[4]
        self.calls.append(name)
        self.paths.append(path)
        self.auth.append(request.headers.get("Authorization"))
        if name == "Token":
            form = await request.post()
            assert request.method == "POST" and form["client_id"] == DEFAULT_CLIENT_ID
            assert form["client_secret"]
            self.grants.append(
                (str(form["grant_type"]), str(form.get("refresh_token", "")))
            )
        elif name in (
            "Open",
            "Close",
            "ComSettingsStatus",
            "ConnectionStatus",
            "LinkStatus",
            "GetConnectionInfo",
            "GetSettings",
            "Scan",
        ):
            assert request.method == "POST"
            self.posts.append(await request.json())
        else:
            assert request.method == "GET"
        if name not in ("Token", "Close"):
            self.now += self.step
        if name == self.pause_at:
            self.started.set()
            await self.resume.wait()
        queue = self.replies.get(name)
        reply = queue.pop(0) if queue else _DEFAULTS[name]
        if isinstance(reply, web.Response):
            return reply
        return web.json_response(reply)


@asynccontextmanager
async def _server(
    monkeypatch: pytest.MonkeyPatch,
    *,
    interval: float = 0,
    request_timeout: float = 3,
    login: bool = True,
) -> AsyncIterator[tuple[_Cloud, AsyncArmMEClient]]:
    cloud = _Cloud()
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", cloud.respond)
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(
            headers={"User-Agent": "shared"}, raise_for_status=True
        ) as session,
    ):
        monkeypatch.setattr(
            async_client, "DEFAULT_BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        monkeypatch.setattr(
            async_client, "DEFAULT_CLIENT_SECRET", "fixture-client-secret"
        )
        monkeypatch.setattr(async_client, "monotonic", lambda: cloud.now)
        client = AsyncArmMEClient(
            session, timeout=request_timeout, communicator_interval=interval
        )
        try:
            if login:
                await client.login_password("fixture-user", "fixture-password")
            yield cloud, client
        finally:
            cloud.resume.set()
        assert not session.closed
        assert dict(session.headers) == {"User-Agent": "shared"}


@pytest.mark.parametrize("cancel", [False, True])
@_run
async def test_unsent_open_releases_only_its_own_guard(
    monkeypatch: pytest.MonkeyPatch, cancel: bool
) -> None:
    """Release an unsent Open without clearing another panel's session guard."""
    async with _server(monkeypatch) as (cloud, client), asyncio.timeout(5):
        cloud.replies["Open"] = [web.Response(status=503)]
        other = replace(_DEVICE, device_id=43)
        with pytest.raises(PanelSessionError):
            await client.read_snapshot(other, _CODE)
        started = asyncio.Event()
        release = asyncio.Event()

        async def refuse(self: Any, req: Any, **kwargs: Any) -> None:
            started.set()
            await release.wait()
            raise aiohttp.ClientConnectorError(req.connection_key, OSError(_PASSWORD))

        with monkeypatch.context() as patch:
            patch.setattr(aiohttp.BaseConnector, "connect", refuse)
            poll = asyncio.create_task(client.read_snapshot(_DEVICE, _CODE))
            await started.wait()
            assert client.panel_session_pending(42)
            if cancel:
                poll.cancel()
                await asyncio.sleep(0)
            release.set()
            if cancel:
                with pytest.raises(asyncio.CancelledError) as cancelled:
                    await poll
                assert isinstance(cancelled.value.__cause__, PanelOpenNotSentError)
            else:
                with pytest.raises(PanelOpenNotSentError) as failure:
                    await poll
                assert failure.value.__context__ is None
                assert _PASSWORD not in "".join(
                    traceback.format_exception(failure.value)
                )
        assert not client.panel_session_pending(42)
        assert client.panel_session_pending(43)
        assert cloud.calls == ["Token", "Open"]
        await client.read_snapshot(_DEVICE, _CODE)
        assert cloud.calls == ["Token", "Open", *_POLL]


@_run
async def test_connector_deadline_is_not_a_lost_open_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Distinguish connection timeout before delivery from a missing Open reply."""
    async with _server(monkeypatch, request_timeout=0.25) as (cloud, client):

        async def stall(*args: Any, **kwargs: Any) -> None:
            await asyncio.Future[None]()

        with monkeypatch.context() as patch:
            # Force a new pool key, without ever connecting to another service.
            patch.setattr(async_client, "DEFAULT_BASE_URL", "http://127.0.0.1:1")
            patch.setattr(aiohttp.TCPConnector, "_create_connection", stall)
            with pytest.raises(PanelOpenNotSentError):
                await client.read_snapshot(_DEVICE, _CODE)
        assert cloud.calls == ["Token"]
        await client.read_snapshot(_DEVICE, _CODE)
        assert cloud.calls == ["Token", *_POLL]


@pytest.mark.parametrize("case", ["recover", "exhausted", "deadline", "tls", "lost"])
@_run
async def test_close_only_retries_unsent_connections(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Retry Close only when the failed connection sent nothing."""
    original = aiohttp.BaseConnector.connect
    attempts = 0

    async def connect(self: Any, req: Any, **kwargs: Any) -> Any:
        nonlocal attempts
        if req.url.path.endswith("/Close"):
            attempts += 1
            if case == "tls":
                raise aiohttp.ClientConnectorSSLError(
                    req.connection_key, OSError(_PASSWORD)
                )
            if case == "lost":
                raise aiohttp.ServerDisconnectedError(_PASSWORD)
            if attempts < 3 or case == "exhausted":
                raise aiohttp.ClientConnectorError(
                    req.connection_key, OSError(_PASSWORD)
                )
        return await original(self, req, **kwargs)

    async with (
        _server(monkeypatch, request_timeout=0.4) as (cloud, client),
        asyncio.timeout(3),
    ):
        monkeypatch.setattr(aiohttp.BaseConnector, "connect", connect)
        if case != "deadline":
            monkeypatch.setattr(async_client, "_CLOSE_DELAYS", (0, 0))
        if case == "recover":
            await client.read_snapshot(_DEVICE, _CODE)
            assert not client.panel_session_pending(42)
            assert cloud.calls == ["Token", *_POLL]
        else:
            with pytest.raises(PanelSessionError) as failure:
                await client.read_snapshot(_DEVICE, _CODE)
            assert _PASSWORD not in "".join(traceback.format_exception(failure.value))
            assert client.panel_session_pending(42)
            with pytest.raises(PanelSessionError, match="refusing"):
                await client.read_snapshot(_DEVICE, _CODE)
            assert cloud.calls == ["Token", *_POLL[:-1]]
        assert attempts == (3 if case in ("recover", "exhausted") else 1)


@pytest.mark.parametrize(
    "stage", ["refresh", "capability", "capability_refresh", "active", "metadata"]
)
@_run
async def test_transport_failures_before_open(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    """Only failed transaction preparation is evidence that Open was not sent."""
    async with _server(monkeypatch) as (cloud, client):
        original = aiohttp.BaseConnector.connect
        endpoint = {
            "refresh": "Token",
            "capability": "GetDeviceCapability",
            "capability_refresh": "Token",
            "active": "ZoneStatus",
            "metadata": "GetDeviceCapability",
        }[stage]
        if stage == "refresh":
            cloud.now += 3601
        if stage == "capability_refresh":
            cloud.replies["GetDeviceCapability"] = [web.Response(status=401)]

        async def disconnect(self: Any, req: Any, **kwargs: Any) -> Any:
            if endpoint in req.url.path.split("/"):
                raise aiohttp.ServerDisconnectedError(_PASSWORD)
            return await original(self, req, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(aiohttp.BaseConnector, "connect", disconnect)
            operation: Awaitable[object]
            if stage == "metadata":
                operation = client.get_device_capability(42)
            elif stage in ("capability", "capability_refresh"):
                operation = client.set_partition_mode(_DEVICE, _CODE, mode="away")
            else:
                operation = client.read_snapshot(_DEVICE, _CODE)
            with pytest.raises(ArmMERequestError) as failure:
                await operation
        assert isinstance(failure.value, PanelOpenNotSentError) is (
            stage not in ("active", "metadata")
        )
        assert _PASSWORD not in "".join(traceback.format_exception(failure.value))
        assert not client.panel_session_pending(42)
        assert cloud.calls == {
            "active": ["Token", "Open", "PartitionStatusAll", "Close"],
            "capability_refresh": ["Token", "GetDeviceCapability"],
        }.get(stage, ["Token"])
        await client.read_snapshot(_DEVICE, _CODE)
        assert cloud.calls[-len(_POLL) :] == _POLL
        assert "AwayArm" not in cloud.calls


@_run
async def test_discovery_and_wire_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    """Check discovery paths, authentication and decoded device metadata."""
    async with _server(monkeypatch) as (cloud, client):
        assert await client.get_device_by_id(42) == _DEVICE
        assert await client.get_device_by_id(99) is None
        assert (await client.get_device_properties(42)).names.zone_names == {
            "1": "Gate"
        }
        assert (await client.get_device_realtime_properties(42)).serial_ready is False
        result = await client.read_snapshot(_DEVICE, _CODE, partition=2)
        assert (result.device_id, result.partition) == (42, 2)
        assert (result.signal_sim1, result.signal_sim2) == (-61, 0)
        assert result.partitions[0].alarmed and result.zones[0].is_active
        assert result.communicator and result.communicator.inputs == [True]
        assert not result.communicator_cached
        assert _CODE not in repr(result)
        assert cloud.grants == [("password", "")]
        assert cloud.auth == [None] + ["Bearer fixture-token"] * 9
        sid = cloud.paths[-4].split("/")[-1]
        assert UUID(sid).version == 1
        suffix = f"{DEFAULT_CLIENT_ID}/0/{sid}"
        assert cloud.paths == [
            "/Token",
            f"/api/mydevices/list/{DEFAULT_CLIENT_ID}",
            f"/api/mydevices/list/{DEFAULT_CLIENT_ID}",
            f"/api/AlarmPanelConfig/GetDeviceProperties/{DEFAULT_CLIENT_ID}/42",
            "/api/AlarmPanelConfig/GetDeviceRealtimeProperties/42",
            "/api/DeviceConnection/Open",
            f"/api/AlarmSystem/PartitionStatusAll/7/42/{_CODE}/{suffix}",
            f"/api/AlarmSystem/ZoneStatus/7/42/{_CODE}/2/{suffix}",
            f"/api/AlarmSystem/ComStatus/7/42/{suffix}",
            "/api/DeviceConnection/Close",
        ]
        assert cloud.posts == [
            {
                "deviceId": 42,
                "deviceTypeId": 7,
                "PanelCode": _CODE,
                "MobileClientId": DEFAULT_CLIENT_ID,
                "data": json.dumps({"appVersion": DEFAULT_APP_VERSION}),
            },
            {"deviceId": 42, "MobileClientId": DEFAULT_CLIENT_ID},
        ]


@pytest.mark.parametrize(("interval", "count"), [(0, 50), (300, 41)])
@_run
async def test_coordinator_poll_budget(
    monkeypatch: pytest.MonkeyPatch, interval: int, count: int
) -> None:
    """Count the requests per poll with and without communicator caching."""
    async with _server(monkeypatch, interval=interval) as (cloud, client):
        samples = []
        for tick in range(10):
            cloud.now = tick * 30
            sample = await client.read_snapshot(_DEVICE, _CODE)
            assert sample.communicator_cached is bool(tick and interval)
            samples.append(sample)
        assert len(cloud.calls[1:]) == count
        assert all(sample == samples[0] for sample in samples)
        for name in ("Open", "PartitionStatusAll", "ZoneStatus", "Close"):
            assert cloud.calls.count(name) == 10
        assert len({p.split("/")[-1] for p in cloud.paths if "/ZoneStatus/" in p}) == 10
        cloud.now = 300
        cloud.replies["ZoneStatus"] = [[{"IsActive": False, "Bypassed": False}]]
        changed = await client.read_snapshot(_DEVICE, _CODE)
        assert changed != samples[0] and not changed.communicator_cached
        assert cloud.calls[-5:] == _POLL


@_run
async def test_cache_isolated_by_device_and_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep telemetry caches separate across panels and account changes."""
    async with _server(monkeypatch, interval=300) as (cloud, client):
        first = await client.read_snapshot(_DEVICE, _CODE)
        assert first.communicator
        first.communicator.inputs.clear()
        assert not (
            await client.read_snapshot(replace(_DEVICE, device_id=43), _CODE)
        ).communicator_cached
        again = await client.read_snapshot(_DEVICE, _CODE)
        assert (
            again.communicator_cached
            and again.communicator
            and again.communicator.inputs == [True]
        )
        again.communicator.inputs.clear()
        fresh = await client.read_snapshot(_DEVICE, _CODE)
        assert fresh.communicator and fresh.communicator.inputs == [True]
        await client.login_password("second-user", "fixture-password")
        assert not (await client.read_snapshot(_DEVICE, _CODE)).communicator_cached
        assert cloud.calls.count("ComStatus") == 3


@pytest.mark.parametrize(
    "bad",
    [
        503,
        {},
        {"Succeeded": False},
        {"Inputs": [1]},
        {"Succeeded": "false", "AcFail": False},
    ],
)
@_run
async def test_optional_telemetry_degrades_and_recovers(
    monkeypatch: pytest.MonkeyPatch, bad: object
) -> None:
    """Allow a failed optional read to recover on a later poll."""
    async with _server(monkeypatch, interval=300) as (cloud, client):
        first = await client.read_snapshot(_DEVICE, _CODE)
        cloud.now = 300
        cloud.replies["ComStatus"] = [web.Response(status=503) if bad == 503 else bad]
        partial = await client.read_snapshot(_DEVICE, _CODE)
        assert partial.communicator is None and not partial.communicator_cached
        assert partial.partitions == first.partitions and partial.zones == first.zones
        assert partial != first and cloud.calls[-1] == "Close"
        assert await client.read_snapshot(_DEVICE, _CODE) == first
        assert cloud.calls.count("ComStatus") == 3


@pytest.mark.parametrize(
    ("name", "bad"),
    [
        ("Open", {"Succeeded": True, "SS1": "invalid"}),
        ("Open", {"Succeeded": True, "SS2": "nan"}),
        ("PartitionStatusAll", {"Succeeded": False, "Message": _CODE}),
        ("PartitionStatusAll", [{"AwayArmed": 4, "Alarmed": True}]),
        ("ZoneStatus", {"Succeeded": False}),
        ("ZoneStatus", [{"IsActive": "false", "Bypassed": True}]),
        ("ZoneStatus", 302),
    ],
)
@_run
async def test_read_failure_closes_before_next_poll(
    monkeypatch: pytest.MonkeyPatch, name: str, bad: object
) -> None:
    """Finish closing a failed read before starting another session."""
    async with _server(monkeypatch) as (cloud, client):
        if bad == 302:
            bad = web.Response(
                status=302, headers={"Location": "/api/AlarmSystem/ComStatus"}
            )
        cloud.replies[name] = [bad]
        with pytest.raises(ArmMERequestError) as error:
            await client.read_snapshot(_DEVICE, _CODE)
        assert _CODE not in "".join(traceback.format_exception(error.value))
        assert cloud.calls == ["Token", *_POLL[: _POLL.index(name) + 1], "Close"]
        await client.read_snapshot(_DEVICE, _CODE)
        assert cloud.calls[-5:] == _POLL


@pytest.mark.parametrize(
    ("name", "bad"),
    [
        ("Open", {}),
        ("Open", 500),
        ("Open", "broken"),
        ("Close", {"Succeeded": False}),
        ("Close", {"Succeeded": 1}),
        ("Close", 401),
        ("Close", "broken"),
    ],
)
@_run
async def test_ambiguous_session_blocks_only_that_device(
    monkeypatch: pytest.MonkeyPatch, name: str, bad: object
) -> None:
    """Block the affected device without disabling an independent panel."""
    async with _server(monkeypatch) as (cloud, client):
        if bad == "broken":
            bad = web.Response(text=f"failure {_CODE}")
        elif isinstance(bad, int):
            bad = web.Response(status=bad)
        cloud.replies[name] = [bad]
        with pytest.raises(PanelSessionError) as error:
            await client.read_snapshot(_DEVICE, _CODE)
        assert _CODE not in "".join(traceback.format_exception(error.value))
        with pytest.raises(PanelSessionError, match="refusing"):
            await client.read_snapshot(_DEVICE, _CODE)
        assert cloud.calls == ["Token", *_POLL[: _POLL.index(name) + 1]]
        await client.read_snapshot(replace(_DEVICE, device_id=43), _CODE)
        assert cloud.calls[-5:] == _POLL


@pytest.mark.parametrize("name", ["Open", "Close"])
@_run
async def test_timeout_blocks_reopen(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Prevent another Open after an ambiguous session timeout."""
    async with _server(monkeypatch, request_timeout=0.25) as (cloud, client):
        cloud.pause_at = name
        with pytest.raises(PanelSessionError):
            await client.read_snapshot(_DEVICE, _CODE)
        assert cloud.started.is_set()
        cloud.resume.set()
        with pytest.raises(PanelSessionError, match="refusing"):
            await client.read_snapshot(_DEVICE, _CODE)
        assert cloud.calls.count("Open") == 1


@pytest.mark.parametrize("name", ["Open", "ZoneStatus", "Close"])
@_run
async def test_cancellation_serializes_cleanup(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Wait for cleanup before allowing a queued transaction to begin."""
    async with _server(monkeypatch) as (cloud, client), asyncio.timeout(5):
        cloud.pause_at = name
        first = asyncio.create_task(client.read_snapshot(_DEVICE, _CODE))
        await cloud.started.wait()
        first.cancel()
        second = asyncio.create_task(client.read_snapshot(_DEVICE, _CODE))
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.sleep(0)
        assert cloud.calls.count("Open") == 1
        cloud.resume.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        await second
        assert cloud.calls[1:-5] == (
            _POLL if name == "Close" else [*_POLL[: _POLL.index(name) + 1], "Close"]
        )
        assert cloud.calls[-5:] == _POLL


@_run
async def test_cancel_with_failed_cleanup_preserves_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the device blocked if a cancelled read cannot confirm cleanup."""
    async with _server(monkeypatch) as (cloud, client), asyncio.timeout(5):
        cloud.pause_at = "Open"
        cloud.replies["Close"] = [{"Succeeded": False}]
        task = asyncio.create_task(client.read_snapshot(_DEVICE, _CODE))
        await cloud.started.wait()
        task.cancel()
        cloud.resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        with pytest.raises(PanelSessionError, match="refusing"):
            await client.read_snapshot(_DEVICE, _CODE)
        assert cloud.calls == ["Token", "Open", "Close"]


@pytest.mark.parametrize(
    "operation",
    ["restore", "refresh", "automatic", "retry", "before_open", "during_read"],
)
@_run
async def test_cancel_during_rotation(
    monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    """Finish one rotating grant under the lock, but not the cancelled operation."""
    restore = operation == "restore"
    async with (
        _server(monkeypatch, login=not restore) as (cloud, client),
        asyncio.timeout(5),
    ):
        cloud.pause_at = "Token"
        cloud.replies["Token"] = [
            {"access_token": "replacement", "refresh_token": "rotated"}
        ]
        if operation in ("automatic", "before_open"):
            cloud.now = 3570
        if operation == "retry":
            cloud.replies["list"] = [web.Response(status=401)]
        if operation == "during_read":
            cloud.replies["PartitionStatusAll"] = [web.Response(status=401)]

        async def run() -> None:
            if restore:
                await client.login_refresh(RefreshCredential("fixture-refresh", None))
            elif operation == "refresh":
                await client.refresh()
            elif operation in ("before_open", "during_read"):
                await client.read_snapshot(_DEVICE, _CODE)
            else:
                await client.list_devices()

        original = asyncio.create_task(run())
        await cloud.started.wait()
        original.cancel()
        await asyncio.sleep(0)
        original.cancel()
        queued = asyncio.create_task(client.list_devices())
        await asyncio.sleep(0)
        cloud.resume.set()
        with pytest.raises(asyncio.CancelledError):
            await original
        await queued
        assert client.export_refresh_credential() == RefreshCredential("rotated", None)
        assert client.auth_diagnostics.refreshes == 1
        expected = [] if restore else ["Token"]
        if operation == "retry":
            expected.append("list")
        if operation == "during_read":
            expected.extend(["Open", "PartitionStatusAll", "Token", "Close"])
            assert cloud.auth[-2] == "Bearer replacement"
        else:
            expected.append("Token")
        assert cloud.calls == [*expected, "list"]
        assert not client.panel_session_pending(_DEVICE.device_id)
        assert cloud.auth[-1] == "Bearer replacement"
        assert cloud.grants[-1] == ("refresh_token", "fixture-refresh")


@pytest.mark.parametrize("rejected", [True, False])
@_run
async def test_cancel_during_unsuccessful_refresh(
    monkeypatch: pytest.MonkeyPatch, *, rejected: bool
) -> None:
    """Retire only a definitively refused credential, even during cancellation."""
    async with _server(monkeypatch) as (cloud, client), asyncio.timeout(5):
        previous = client.export_refresh_credential()
        assert previous is not None
        cloud.pause_at = "Token"
        cloud.replies["Token"] = [
            web.json_response({"error": "invalid_grant"}, status=400)
            if rejected
            else web.Response(status=503)
        ]
        task = asyncio.create_task(client.refresh())
        await cloud.started.wait()
        task.cancel()
        cloud.resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert client.export_refresh_credential() == (None if rejected else previous)
        assert client.auth_diagnostics.refreshes == 0
        assert cloud.calls == ["Token", "Token"]


@pytest.mark.parametrize("remaining", [30, 34, 300])
@_run
async def test_panel_budget_before_open(
    monkeypatch: pytest.MonkeyPatch, remaining: int
) -> None:
    """Allow time for a slow scoped poll to close, without refreshing healthy grants."""
    async with _server(monkeypatch, request_timeout=20) as (cloud, client):
        cloud.now = 3600 - remaining
        cloud.step = 5
        cloud.replies["Token"] = [{"access_token": "renewed"}]
        cloud.replies["PartitionStatusAll"] = [
            [
                {"Partition": n, "Alarmed": False, "AwayArmed": n == 7}
                for n in range(1, 9)
            ]
        ]
        cloud.replies["ZonePartitionStatus"] = [
            [{"Zone": 1, "IsInPartition": True}]
        ] * 2
        batch = await client.read_panel(
            _SCOPED, _CODE, capability=_inventory_cap(), partition=7
        )
        assert batch.primary.partition_available
        assert not client.panel_session_pending(_DEVICE.device_id)
        token = "renewed" if remaining < 300 else "fixture-token"
        grants = 2 if remaining < 300 else 1
        assert cloud.calls == [
            *(["Token"] * grants),
            "Open",
            "PartitionStatusAll",
            "ZoneStatus",
            "ZonePartitionStatus",
            "ZoneStatus",
            "ZonePartitionStatus",
            "ComStatus",
            "Close",
        ]
        assert cloud.auth[grants:] == [f"Bearer {token}"] * 8
        await client.read_snapshot(_DEVICE, _CODE)
        assert cloud.calls[-5:] == _POLL


@_run
async def test_renew_during_slow_panel_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """A long poll needs fresh access before a later read, not a replay of Close."""
    async with _server(monkeypatch, request_timeout=20) as (cloud, client):
        cloud.now = 3600 - 64
        cloud.step = 18
        cloud.replies["Token"] = [{"access_token": "renewed"}]
        await client.read_snapshot(_DEVICE, _CODE)
        assert cloud.calls.count("Token") == 2
        assert cloud.calls[1] == "Open"
        assert [name for name in cloud.calls if name != "Token"] == _POLL
        assert cloud.auth[-2:] == ["Bearer renewed"] * 2
        assert not client.panel_session_pending(_DEVICE.device_id)


@pytest.mark.parametrize("bulk", [True, False])
@_run
async def test_secondary_renewal_failure(
    monkeypatch: pytest.MonkeyPatch, *, bulk: bool
) -> None:
    """A failed grant is not an absent secondary status or permission to retry."""
    async with _server(monkeypatch, request_timeout=20) as (cloud, client):
        cloud.now = 3600 - (55 if bulk else 50)
        cloud.step = 5
        rows = [
            {"Partition": n, "Alarmed": False, "AwayArmed": n == 7} for n in range(1, 9)
        ]
        cloud.replies["PartitionStatusAll"] = [rows]
        cloud.replies["PartitionStatus"] = [rows[6], rows[1]]
        cloud.replies["Token"] = [web.Response(status=503)]
        with pytest.raises(ArmMERequestError, match="503"):
            await client.read_panel(
                _SCOPED,
                _CODE,
                partition=7,
                capability=_inventory_cap(bulk=bulk),
                include_zone_assignments=False,
            )
        reads = ["PartitionStatusAll", "ZoneStatus"] if bulk else ["PartitionStatus"]
        assert cloud.calls == ["Token", "Open", *reads, "Token", "Close"]
        assert not client.panel_session_pending(_DEVICE.device_id)


@_run
async def test_panel_window_does_not_apply_to_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the ordinary account margin, even with a longer custom panel timeout."""
    async with _server(monkeypatch, request_timeout=35) as (cloud, client):
        cloud.now = 3600 - 65
        await client.list_devices()
        assert cloud.calls == ["Token", "list"]
        cloud.replies["Token"] = [{"access_token": "renewed"}]
        await client.read_snapshot(_DEVICE, _CODE)
        assert cloud.calls == ["Token", "list", "Token", *_POLL]


@_run
async def test_short_rotation_stops_before_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep a valid rotation but decline Open if even the new budget is too short."""
    async with _server(monkeypatch, request_timeout=20) as (cloud, client):
        cloud.now = 3570
        cloud.replies["Token"] = [
            {"access_token": "new", "expires_in": 34, "refresh_token": "rotated"}
        ]
        with pytest.raises(ArmMERequestError, match="expires too soon"):
            await client.read_snapshot(_DEVICE, _CODE)
        assert cloud.calls == ["Token", "Token"]
        assert not client.panel_session_pending(_DEVICE.device_id)
        assert client.export_refresh_credential() == RefreshCredential("rotated", None)


@_run
async def test_refresh_early_and_retry_only_a_get(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Renew credentials before expiry and replay only a safe GET."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.now = 3570
        cloud.replies["Token"] = [{"access_token": "second"}, {"access_token": "third"}]
        cloud.replies["ZoneStatus"] = [web.Response(status=401)]
        await client.read_snapshot(_DEVICE, _CODE)
        assert cloud.calls == [
            "Token",
            "Token",
            "Open",
            "PartitionStatusAll",
            "ZoneStatus",
            "Token",
            "ZoneStatus",
            "ComStatus",
            "Close",
        ]
        assert cloud.grants == [
            ("password", ""),
            *(("refresh_token", "fixture-refresh"),) * 2,
        ]
        assert cloud.auth == [
            None,
            None,
            *(["Bearer second"] * 3),
            None,
            *(["Bearer third"] * 3),
        ]
        assert (await client.refresh()).access_token == "fixture-token"


@_run
async def test_rejections_do_not_replay_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Do not retry an Open following an explicit refusal."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["Open"] = [web.Response(status=401), {"Succeeded": False}]
        with pytest.raises(ArmMEAuthError):
            await client.read_snapshot(_DEVICE, _CODE)
        with pytest.raises(ArmMERequestError, match="rejected"):
            await client.read_snapshot(_DEVICE, _CODE)
        assert cloud.calls == ["Token", "Open", "Open"]


@_run
async def test_auth_error_not_treated_as_optional(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Propagate authentication failures even on optional reads."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["ComStatus"] = [
            web.Response(status=401),
            web.Response(status=401),
        ]
        with pytest.raises(ArmMEAuthError):
            await client.read_snapshot(_DEVICE, _CODE)
        assert cloud.calls == ["Token", *_POLL[:-1], "Token", "ComStatus", "Close"]


@_run
async def test_refresh_failure_is_not_a_telemetry_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Treat a failed token renewal separately from missing telemetry."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["ComStatus"] = [web.Response(status=401)]
        cloud.replies["Token"] = [web.Response(status=503)]
        with pytest.raises(ArmMERequestError, match="Token"):
            await client.read_snapshot(_DEVICE, _CODE)
        assert cloud.calls == ["Token", *_POLL[:-1], "Token", "Close"]


@_run
async def test_cleanup_error_takes_precedence_over_read_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Surface failed session cleanup even when the status read also failed."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["Open"] = [{"Succeeded": 1}]
        cloud.replies["PartitionStatusAll"] = [web.Response(status=503)]
        cloud.replies["Close"] = [{"Succeeded": False}]
        with pytest.raises(PanelSessionError):
            await client.read_snapshot(_DEVICE, _CODE)
        with pytest.raises(PanelSessionError, match="refusing"):
            await client.read_snapshot(_DEVICE, _CODE)
        assert cloud.calls == ["Token", "Open", "PartitionStatusAll", "Close"]


@_run
async def test_invalid_json_does_not_retain_private_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exclude private response data from JSON errors and exception chains."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["ZoneStatus"] = [web.Response(text=f"private {_CODE}")]
        with pytest.raises(ArmMERequestError) as error:
            await client.read_snapshot(_DEVICE, _CODE)
        assert error.value.__context__ is None
        assert _CODE not in "".join(traceback.format_exception(error.value))
        assert cloud.calls[-1] == "Close"


@_run
async def test_failed_metadata_is_not_an_empty_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Distinguish failed metadata requests from valid empty settings."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["GetDeviceProperties"] = [{"Succeeded": False}]
        with pytest.raises(ArmMERequestError):
            await client.get_device_properties(42)
        assert "Open" not in cloud.calls


@_run
async def test_missing_or_rejected_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Report missing and rejected credentials without disclosing them."""
    async with _server(monkeypatch, login=False) as (cloud, client):
        with pytest.raises(ArmMEAuthError):
            await client.read_snapshot(_DEVICE, _CODE)
        with pytest.raises(ArmMEAuthError):
            await client.refresh()
        cloud.replies["Token"] = [
            web.json_response(
                {"error": "invalid_grant", "error_description": "fixture-password"},
                status=400,
            ),
            web.Response(status=401),
            {"access_token": "bad token"},
        ]
        for error in (ArmMEAuthError, ArmMEAuthError, ArmMERequestError):
            with pytest.raises(error) as caught:
                await client.login_password("fixture-user", _PASSWORD)
            assert _PASSWORD not in "".join(traceback.format_exception(caught.value))
        assert cloud.calls == ["Token"] * 3


@_run
async def test_invalid_inputs_do_not_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reject invalid snapshot arguments before opening the panel."""
    async with _server(monkeypatch) as (cloud, client):
        for bad in ("", "test/123", "\uff11\uff12", " 123"):
            with pytest.raises(ValueError, match="digits"):
                await client.read_snapshot(_DEVICE, bad)
        for partition in (0, -1, True):
            with pytest.raises(ValueError):
                await client.read_snapshot(_DEVICE, _CODE, partition=partition)
        with pytest.raises(ValueError):
            await client.read_snapshot(replace(_DEVICE, device_type_id=0), _CODE)
        for kwargs in (
            {"timeout": 0},
            {"timeout": float("inf")},
            {"communicator_interval": -1},
            {"communicator_interval": float("nan")},
        ):
            async with aiohttp.ClientSession() as session:
                with pytest.raises(ValueError):
                    AsyncArmMEClient(session, **kwargs)
        assert cloud.calls == ["Token"]


@pytest.mark.parametrize(
    "rows",
    [
        [{"ZoneId": 2}],
        [{"ZoneId": 2}, {"ZoneId": 1}],
        [{"ZoneId": 1}, {"ZoneId": 1}],
        *([{"ZoneId": bad}] for bad in (None, True, 0, "1", 1.0)),
        [{"Succeeded": False}],
    ],
)
@_run
async def test_invalid_zone_rows_close_without_publishing(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, object]]
) -> None:
    """Close the session without returning malformed zone data."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["ZoneStatus"] = [
            [dict(row, IsActive=True, Bypassed=True, Tamper=True) for row in rows]
        ]
        with pytest.raises(ArmMERequestError, match=r"zone ordering|Zone status"):
            await client.read_snapshot(_DEVICE, _CODE)
        assert cloud.calls == [
            "Token",
            "Open",
            "PartitionStatusAll",
            "ZoneStatus",
            "Close",
        ]
        assert not client.panel_session_pending(_DEVICE.device_id)


@_run
async def test_ordered_and_legacy_zone_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Accept correctly ordered rows with or without explicit zone IDs."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["ZoneStatus"] = [
            [
                {"ZoneId": 1, "IsActive": True, "Bypassed": False},
                {"ZoneId": 2, "IsActive": False, "Bypassed": True},
            ],
            [{"IsActive": True, "Bypassed": False}],
        ]
        current = await client.read_snapshot(_DEVICE, _CODE)
        assert [zone.bypassed for zone in current.zones] == [False, True]
        legacy = await client.read_snapshot(_DEVICE, _CODE)
        assert legacy.zones == current.zones[:1]


@pytest.mark.parametrize("success", [True, False])
@_run
async def test_session_guard_after_cancelled_close(
    monkeypatch: pytest.MonkeyPatch, success: bool
) -> None:
    """Preserve session safety when the caller cancels during Close."""
    async with _server(monkeypatch) as (cloud, client), asyncio.timeout(5):
        cloud.pause_at = "Close"
        cloud.replies["Close"] = [{"Succeeded": success}]
        task = asyncio.create_task(client.read_snapshot(_DEVICE, _CODE))
        await cloud.started.wait()
        task.cancel()
        cloud.resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert client.panel_session_pending(_DEVICE.device_id) is not success
        assert not client.panel_session_pending(99)
        assert cloud.calls.count("Close") == 1


_WIFI = ["ComSettingsStatus", "ConnectionStatus", "LinkStatus", "GetSettings", "Scan"]


def _wifi_replies(cloud: _Cloud) -> None:
    """Model encrypted and open networks without using actual identifiers."""
    cloud.replies.update(
        {
            "ComSettingsStatus": [
                [{"Setting": 4, "IsAvailable": True, "Status": True}]
            ],
            "ConnectionStatus": [{"Succeeded": True, "CustomErrorCode": -1}],
            "LinkStatus": [{"Succeeded": True, "CustomErrorCode": -1}],
            "GetSettings": [{"SSID": "fixture-network", "Password": _PASSWORD}],
            "Scan": [
                [
                    {"SSID": "other-network", "Strength": 4},
                    {"SSID": "fixture-network", "Strength": 2},
                ]
            ],
        }
    )


@_run
async def test_wifi_wire_and_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep reads in the same session and never send the code to a Wi-Fi endpoint."""
    async with _server(monkeypatch) as (cloud, client):
        _wifi_replies(cloud)
        cloud.replies["Open"] = [{"Succeeded": True, "SigFoxEnabled": False}]
        snapshot = await client.read_snapshot(_DEVICE, _CODE, wifi="signal")
        assert cloud.calls == ["Token", *_POLL[:-1], *_WIFI, "Close"]
        assert cloud.paths[-6:-1] == [
            "/api/AlarmSystem/ComSettingsStatus",
            *[f"/api/AlarmSystem/Wifi/{name}" for name in _WIFI[1:]],
        ]
        sid = cloud.paths[2].split("/")[-1]
        for index, body in enumerate(cloud.posts[1:-1]):
            assert body == {
                "DeviceId": 42 if not index else "42",
                "DeviceTypeId": 7,
                "MobileClientId": DEFAULT_CLIENT_ID,
                "Rep": 0,
                "SessionId": sid,
            }
        assert snapshot.sigfox_enabled is False
        assert snapshot.wifi and snapshot.wifi.signal_bars == 2
        assert snapshot.wifi.server_connected is True
        assert all(
            s not in repr(snapshot)
            for s in ("fixture-network", "other-network", _PASSWORD)
        )
        _wifi_replies(cloud)
        status = await client.read_snapshot(_DEVICE, _CODE, wifi="status")
        assert (
            status.wifi
            and status.wifi.server_connected
            and status.wifi.signal_bars is None
        )
        assert cloud.calls[-4:] == [*_WIFI[:3], "Close"]
        off = await client.read_snapshot(_DEVICE, _CODE)
        assert off.wifi is None and cloud.calls[-5:] == _POLL


@pytest.mark.parametrize(
    "settings",
    [
        [],
        None,
        {"Succeeded": False},
        [{"Setting": 2, "IsAvailable": True, "Status": True}],
        [{"Setting": 4, "Status": True}],
        [{"Setting": 4, "IsAvailable": True, "Status": True}] * 2,
        [{"Setting": 4, "IsAvailable": "yes", "Status": True}],
    ],
)
@_run
async def test_wifi_requires_supported_setting(
    monkeypatch: pytest.MonkeyPatch, settings: object
) -> None:
    """Reject missing or ambiguous capabilities before querying the radio."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["ComSettingsStatus"] = [settings]
        data = await client.read_snapshot(_DEVICE, _CODE, wifi="signal")
        assert data.wifi is None and data.partitions and data.zones
        assert cloud.calls == ["Token", *_POLL[:-1], _WIFI[0], "Close"]


@pytest.mark.parametrize(
    ("op", "reply", "calls", "router", "server", "level"),
    [
        ("ConnectionStatus", {"Succeeded": False}, 2, None, None, None),
        ("ConnectionStatus", {"Succeeded": 1}, 2, None, None, None),
        (
            "ConnectionStatus",
            {"Succeeded": True, "CustomErrorCode": 5},
            2,
            None,
            None,
            None,
        ),
        ("LinkStatus", web.Response(status=503), 5, True, None, 2),
        ("LinkStatus", {"Succeeded": False}, 5, True, None, 2),
        ("GetSettings", {"SSID": ""}, 4, True, True, None),
        (
            "GetSettings",
            {"SSID": "fixture-network", "Succeeded": False},
            4,
            True,
            True,
            None,
        ),
        ("Scan", web.Response(text="not JSON"), 5, True, True, None),
        ("Scan", [{"SSID": "other-network", "Strength": 4}], 5, True, True, None),
        ("Scan", [{"SSID": "fixture-network", "Strength": True}], 5, True, True, None),
        ("Scan", [{"SSID": "fixture-network", "Strength": 0}], 5, True, True, None),
        ("Scan", [{"SSID": "fixture-network", "Strength": 5}], 5, True, True, 4),
    ],
)
@_run
async def test_wifi_partial(
    monkeypatch: pytest.MonkeyPatch,
    op: str,
    reply: object,
    calls: int,
    router: bool | None,
    server: bool | None,
    level: int | None,
) -> None:
    """Keep verified readings without inferring a route or a zero signal level."""
    async with _server(monkeypatch) as (cloud, client):
        _wifi_replies(cloud)
        cloud.replies[op] = [reply]
        snap = await client.read_snapshot(_DEVICE, _CODE, wifi="signal")
        assert snap.partitions and snap.zones and snap.wifi
        assert (
            snap.wifi.router_connected,
            snap.wifi.server_connected,
            snap.wifi.signal_bars,
        ) == (router, server, level)
        assert not hasattr(snap.wifi, "active_path")
        assert cloud.calls == ["Token", *_POLL[:-1], *_WIFI[:calls], "Close"]


@_run
async def test_wifi_auth_and_close(monkeypatch: pytest.MonkeyPatch) -> None:
    """Do not retry a 401 or swallow a lost Close behind optional telemetry."""
    async with _server(monkeypatch) as (cloud, client):
        _wifi_replies(cloud)
        cloud.replies["LinkStatus"] = [web.Response(status=401)]
        with pytest.raises(ArmMEAuthError):
            await client.read_snapshot(_DEVICE, _CODE, wifi="signal")
        assert cloud.calls == ["Token", *_POLL[:-1], *_WIFI[:3], "Close"]
        _wifi_replies(cloud)
        cloud.replies["Close"] = [web.Response(status=500)]
        with pytest.raises(PanelSessionError):
            await client.read_snapshot(_DEVICE, _CODE, wifi="signal")
        assert client.panel_session_pending(_DEVICE.device_id)
        assert cloud.calls.count("Open") == cloud.calls.count("Close") == 2


@_run
async def test_cancel_wifi_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    """Do not let Close race a dispatched scan or repeat the scan on cancellation."""
    async with _server(monkeypatch) as (cloud, client):
        _wifi_replies(cloud)
        cloud.pause_at = "Scan"
        task = asyncio.create_task(client.read_snapshot(_DEVICE, _CODE, wifi="signal"))
        await asyncio.wait_for(cloud.started.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        assert "Close" not in cloud.calls
        cloud.resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cloud.calls == ["Token", *_POLL[:-1], *_WIFI, "Close"]
        assert not client.panel_session_pending(_DEVICE.device_id)


@_run
async def test_wifi_timeout_preserves_alarm(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retain a positive association when the link query times out."""
    async with _server(monkeypatch, request_timeout=0.3) as (cloud, client):
        _wifi_replies(cloud)
        cloud.pause_at = "LinkStatus"
        try:
            data = await client.read_snapshot(_DEVICE, _CODE, wifi="status")
        finally:
            cloud.resume.set()
        assert data.partitions and data.wifi and data.wifi.router_connected
        assert data.wifi.server_connected is None
        assert cloud.calls == ["Token", *_POLL[:-1], *_WIFI[:3], "Close"]


_LAN = {
    "LocalIP": "192.0.2.42",
    "GatewayIP": "192.0.2.1",
    "Netmask": "255.255.255.0",
}


@_run
async def test_network_snapshot_is_private_and_scan_free(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read connection info once, excluding addresses from repr and later polls."""
    async with _server(monkeypatch) as (cloud, client):
        _wifi_replies(cloud)
        cloud.replies["GetConnectionInfo"] = [
            {**_LAN, "DeviceId": "42", "SSID": "fixture-network", "Password": _PASSWORD}
        ]
        snap = await client.read_snapshot(_DEVICE, _CODE, wifi="network")
        assert cloud.calls == [
            "Token",
            *_POLL[:-1],
            *_WIFI[:3],
            "GetConnectionInfo",
            "Close",
        ]
        assert cloud.paths[-2] == "/api/AlarmSystem/Wifi/GetConnectionInfo"
        assert cloud.posts[-2] == {
            "DeviceId": "42",
            "DeviceTypeId": 7,
            "MobileClientId": DEFAULT_CLIENT_ID,
            "Rep": 0,
            "SessionId": cloud.paths[2].split("/")[-1],
        }
        assert snap.wifi and snap.wifi.signal_bars is None
        assert (snap.wifi.local_ip, snap.wifi.gateway_ip, snap.wifi.netmask) == (
            "192.0.2.42",
            "192.0.2.1",
            "255.255.255.0",
        )
        for private in (*_LAN.values(), "fixture-network", _PASSWORD):
            assert private not in repr(snap)
            assert private not in repr(snap.wifi)
        _wifi_replies(cloud)
        next_poll = await client.read_snapshot(_DEVICE, _CODE, wifi="status")
        assert next_poll.wifi and next_poll.wifi.local_ip is None
        assert next_poll.wifi.gateway_ip is next_poll.wifi.netmask is None
        assert cloud.calls.count("GetConnectionInfo") == 1


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        {"Succeeded": False},
        {"Succeeded": 1},
        {"CustomErrorCode": 8},
        {"ModelErrors": ["fixture"]},
        {"DeviceId": 43},
        {"DeviceId": 42.0},
        {"DeviceId": None},
        {"DeviceId": True},
        web.Response(status=503),
        web.Response(status=200, text="invalid response"),
    ],
)
@_run
async def test_unusable_network_info_keeps_signal_and_link(
    monkeypatch: pytest.MonkeyPatch,
    bad: object,
) -> None:
    """Keep confirmed facts, but never consume refused or misrouted addresses."""
    async with _server(monkeypatch) as (cloud, client):
        _wifi_replies(cloud)
        cloud.replies["GetConnectionInfo"] = [
            {**_LAN, **bad} if isinstance(bad, dict) else bad
        ]
        result = await client.read_snapshot(_DEVICE, _CODE, wifi="full")
        assert result.partitions and result.wifi
        assert result.wifi.server_connected is True
        assert result.wifi.signal_bars == 2
        assert (
            result.wifi.local_ip
            is result.wifi.gateway_ip
            is result.wifi.netmask
            is None
        )
        assert cloud.calls == [
            "Token",
            *_POLL[:-1],
            *_WIFI[:3],
            "GetConnectionInfo",
            *_WIFI[3:],
            "Close",
        ]


@pytest.mark.parametrize(
    ("raw", "mask"),
    [
        (True, 24),
        (3221226026, "24"),
        ("0.0.0.0", "0.0.0.0"),
        ("192.0.2.42/24", "255.0.255.0"),
        ("192.0.2.999", "0.0.0.255"),
        ("https://example.invalid", "fixture"),
        ("127.0.0.1", "255.255.255.256"),
        ("224.0.0.1", None),
        ("255.255.255.255", False),
    ],
)
@_run
async def test_network_validates_fields_independently(
    monkeypatch: pytest.MonkeyPatch,
    raw: object,
    mask: object,
) -> None:
    """Do not coerce invalid addresses or invert a host mask into a subnet mask."""
    async with _server(monkeypatch) as (cloud, client):
        _wifi_replies(cloud)
        cloud.replies["GetConnectionInfo"] = [
            {**_LAN, "LocalIP": raw, "Netmask": mask, "DeviceId": 42, "Succeeded": True}
        ]
        result = await client.read_snapshot(_DEVICE, _CODE, wifi="network")
        assert result.wifi and result.wifi.gateway_ip == "192.0.2.1"
        assert result.wifi.local_ip is result.wifi.netmask is None


@_run
async def test_full_without_link_skips_addresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A router connection alone permits a scan, not the extra IP request."""
    async with _server(monkeypatch) as (cloud, client):
        _wifi_replies(cloud)
        cloud.replies["LinkStatus"] = [{"Succeeded": False}]
        snap = await client.read_snapshot(_DEVICE, _CODE, wifi="full")
        assert snap.wifi and snap.wifi.signal_bars == 2
        assert snap.wifi.server_connected is None and snap.wifi.local_ip is None
        assert cloud.calls == ["Token", *_POLL[:-1], *_WIFI, "Close"]


@_run
async def test_network_auth_and_session_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """An address failure cannot trigger a POST replay or defeat the session guard."""
    async with _server(monkeypatch) as (cloud, client):
        _wifi_replies(cloud)
        cloud.replies["GetConnectionInfo"] = [web.Response(status=401)]
        with pytest.raises(ArmMEAuthError):
            await client.read_snapshot(_DEVICE, _CODE, wifi="full")
        assert cloud.calls == [
            "Token",
            *_POLL[:-1],
            *_WIFI[:3],
            "GetConnectionInfo",
            "Close",
        ]
        _wifi_replies(cloud)
        cloud.replies["GetConnectionInfo"] = [_LAN]
        cloud.replies["Close"] = [web.Response(status=500)]
        with pytest.raises(PanelSessionError) as error:
            await client.read_snapshot(_DEVICE, _CODE, wifi="network")
        assert client.panel_session_pending(_DEVICE.device_id)
        assert not any(x in str(error.value) for x in _LAN.values())
        assert (
            cloud.calls.count("Open")
            == cloud.calls.count("GetConnectionInfo")
            == cloud.calls.count("Close")
            == 2
        )


@pytest.mark.parametrize(
    "row",
    [
        {"Setting": "4", "IsAvailable": True, "Status": True},
        {"Setting": 4, "IsAvailable": 1, "Status": 1},
    ],
)
@_run
async def test_wifi_legacy_settings(
    monkeypatch: pytest.MonkeyPatch, row: dict[str, object]
) -> None:
    """Support the setting encodings already understood by ComSettingStatus."""
    async with _server(monkeypatch) as (cloud, client):
        _wifi_replies(cloud)
        cloud.replies["ComSettingsStatus"] = [[row]]
        data = await client.read_snapshot(_DEVICE, _CODE, wifi="signal")
        assert data.wifi and data.wifi.signal_bars == 2
        assert data.wifi.server_connected is True
        assert cloud.calls == ["Token", *_POLL[:-1], *_WIFI, "Close"]


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([{"Setting": "4", "IsAvailable": 0, "Status": 1}], (False, None)),
        ([{"Setting": 4, "IsAvailable": 1, "Status": 0}], (True, False)),
        ([{"Setting": "4", "IsAvailable": 1, "Status": "1"}], (True, None)),
        ([{"Setting": "4", "IsAvailable": 1, "Status": 2}], (True, None)),
        ([{"Setting": 4, "IsAvailable": "1", "Status": 1}], None),
        ([{"Setting": 4.0, "IsAvailable": 1, "Status": 1}], None),
        ([{"Setting": "04", "IsAvailable": 1, "Status": 1}], None),
        (
            [
                {"Setting": 4, "IsAvailable": True, "Status": True},
                {"Setting": "4", "IsAvailable": 1, "Status": 1},
            ],
            None,
        ),
    ],
)
@_run
async def test_wifi_skip_unconfirmed_settings(
    monkeypatch: pytest.MonkeyPatch,
    rows: list[dict[str, object]],
    expected: tuple[bool, bool | None] | None,
) -> None:
    """Do not infer support or start a scan from ambiguous or invalid flags."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["ComSettingsStatus"] = [rows]
        data = await client.read_snapshot(_DEVICE, _CODE, wifi="full")
        assert data.partitions and data.zones
        assert (
            (data.wifi.available, data.wifi.enabled) if data.wifi else None
        ) == expected
        assert cloud.calls == ["Token", *_POLL[:-1], _WIFI[0], "Close"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), (False, False), (True, True)],
)
@_run
async def test_session_health_snapshot(
    monkeypatch: pytest.MonkeyPatch, value: bool | None, expected: bool | None
) -> None:
    """Keep clear flags distinct from omission without extra panel requests."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["Open"] = [
            {
                "Succeeded": True,
                "SerialReady": value,
                "SerialState": 0,
                "WirelessEnabled": value,
                "AlwaysAvailableEnabled": value,
                "Message": "private-message",
            }
        ]
        cloud.replies["ComStatus"] = [
            {"SystemVoltage": 12.7} if value is None else {"AcFail": value}
        ]
        data = await client.read_snapshot(_DEVICE, _CODE)
        assert data.health.serial_ready is expected
        assert data.health.serial_state == 0
        assert data.health.wireless_enabled is expected
        assert data.health.always_available_enabled is expected
        assert data.health.communicator_ac_failure is expected
        assert data.communicator is not None
        assert data.communicator.ac_fail is (value is True)
        assert data.communicator.ac_fail_reported is (value is not None)
        assert data.wifi_report.status == "not_requested"
        assert "private-message" not in repr(data)
        assert cloud.calls == ["Token", *_POLL]


@pytest.mark.parametrize("raw", [True, 2.5, {}, "invalid"])
@_run
async def test_optional_open_telemetry_malformed(
    monkeypatch: pytest.MonkeyPatch, raw: object
) -> None:
    """An unusable serial-state value must not change session handling."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["Open"] = [
            {
                "Succeeded": True,
                "SerialState": raw,
                "WirelessEnabled": "no",
                "AlwaysAvailableEnabled": {},
                "SerialReady": 2,
            }
        ]
        data = await client.read_snapshot(_DEVICE, _CODE)
        assert data.health.serial_state is data.health.serial_ready is None
        assert (
            data.health.wireless_enabled is data.health.always_available_enabled is None
        )
        assert data.partitions and data.zones
        assert cloud.calls == ["Token", *_POLL]


@pytest.mark.parametrize(
    ("endpoint", "response", "status", "signal"),
    [
        ("ComSettingsStatus", [], "invalid_response", "not_requested"),
        (
            "ComSettingsStatus",
            [{"Setting": 4, "IsAvailable": 0}],
            "unsupported",
            "not_requested",
        ),
        (
            "ComSettingsStatus",
            [{"Setting": 4, "IsAvailable": 1, "Status": 0}],
            "disabled",
            "not_requested",
        ),
        (
            "ConnectionStatus",
            {"Succeeded": False},
            "router_unconfirmed",
            "not_requested",
        ),
        ("ConnectionStatus", {"Succeeded": 1}, "invalid_response", "not_requested"),
        ("LinkStatus", {"Succeeded": False}, "server_unconfirmed", "ok"),
        ("LinkStatus", web.Response(status=503), "request_failed", "ok"),
        ("LinkStatus", web.Response(text="not-json"), "invalid_response", "ok"),
        ("GetSettings", {"Password": "private"}, "ok", "invalid_response"),
        ("Scan", [{"SSID": "other", "Strength": 4}], "ok", "network_not_found"),
        (
            "Scan",
            [{"SSID": "fixture-network", "Strength": 0}],
            "ok",
            "invalid_response",
        ),
        ("Scan", web.Response(status=503), "ok", "request_failed"),
    ],
)
@_run
async def test_wifi_private_outcomes(
    monkeypatch: pytest.MonkeyPatch,
    endpoint: str,
    response: object,
    status: str,
    signal: str,
) -> None:
    """Keep independent status and scan outcomes without retaining raw replies."""
    async with _server(monkeypatch) as (cloud, client):
        _wifi_replies(cloud)
        cloud.replies[endpoint] = [response]
        data = await client.read_snapshot(_DEVICE, _CODE, wifi="signal")
        assert data.wifi_report.status == status
        assert data.wifi_report.signal == signal
        assert data.wifi_report.network == "not_requested"
        assert data.partitions and data.zones and cloud.calls[-1] == "Close"
        assert not any(
            s in repr(data)
            for s in ("fixture-network", "private", "other-network", _PASSWORD)
        )


@_run
async def test_wifi_diagnostic_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """Time out only the affected optional stage and finish the same session."""
    async with _server(monkeypatch, request_timeout=0.25) as (cloud, client):
        _wifi_replies(cloud)
        cloud.pause_at = "LinkStatus"
        try:
            data = await client.read_snapshot(_DEVICE, _CODE, wifi="status")
        finally:
            cloud.resume.set()
        assert data.wifi_report.status == "timeout"
        assert data.wifi and data.wifi.router_connected
        assert data.wifi.server_connected is None and cloud.calls[-1] == "Close"


@_run
async def test_no_communicator_report(monkeypatch: pytest.MonkeyPatch) -> None:
    """No communicator telemetry is not a confirmed healthy power supply."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["ComStatus"] = [{}]
        data = await client.read_snapshot(_DEVICE, _CODE)
        assert data.communicator is None
        assert data.health.communicator_ac_failure is None
        assert data.partition_available


_SINGLE = DeviceCapability.from_json(
    {
        "DeviceTypeId": 7,
        "Partitions": 8,
        "PartitionStatus": True,
        "PartitionAllStatus": False,
    }
)
_SINGLE_ROW = {"AwayArmed": False, "Alarmed": True}


@pytest.mark.parametrize("number", [1, 7])
@_run
async def test_single_partition_snapshot(
    monkeypatch: pytest.MonkeyPatch, number: int
) -> None:
    """Request and expose exactly the selected status and its zones in one session."""
    async with _server(monkeypatch) as (cloud, client):
        reply = {**_SINGLE_ROW, "Partition": number} if number == 1 else _SINGLE_ROW
        cloud.replies["PartitionStatus"] = [reply]
        snapshot = await client.read_snapshot(
            _DEVICE, _CODE, partition=number, capability=_SINGLE
        )
        row = snapshot.selected_partition
        assert row is not None and row.alarmed
        assert snapshot.partition_available
        assert snapshot.partitions == ()
        assert snapshot.partition_statuses == {number: row}
        assert snapshot.zones[0].is_active
        assert cloud.calls == [
            "Token",
            "Open",
            "PartitionStatus",
            "ZoneStatus",
            "ComStatus",
            "Close",
        ]
        sid = cloud.paths[2].rsplit("/", 1)[1]
        assert sid
        suffix = f"7/42/{_CODE}/{number}/{DEFAULT_CLIENT_ID}/0/{sid}"
        assert cloud.paths[2:4] == [
            f"/api/AlarmSystem/{kind}/{suffix}"
            for kind in ("PartitionStatus", "ZoneStatus")
        ]


@pytest.mark.parametrize(
    "reply",
    [
        None,
        [],
        [_SINGLE_ROW],
        {},
        {"Message": _CODE},
        {"Alarmed": True},
        {**_SINGLE_ROW, "Succeeded": False},
        {**_SINGLE_ROW, "Partition": True},
        {**_SINGLE_ROW, "Partition": 7},
        {**_SINGLE_ROW, "Partition": "1"},
        {**_SINGLE_ROW, "AwayArmed": _CODE},
    ],
)
@_run
async def test_invalid_single_partition(
    monkeypatch: pytest.MonkeyPatch, reply: object
) -> None:
    """Do not continue, retry a different endpoint or echo an invalid status."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["PartitionStatus"] = [reply]
        with pytest.raises(ArmMERequestError) as raised:
            await client.read_snapshot(_DEVICE, _CODE, capability=_SINGLE)
        assert _CODE not in "".join(traceback.format_exception(raised.value))
        assert cloud.calls == ["Token", "Open", "PartitionStatus", "Close"]
        assert not client.panel_session_pending(_DEVICE.device_id)


@pytest.mark.parametrize(
    "capability",
    [
        replace(_SINGLE, partition_all_status=True),
        replace(_SINGLE, partition_status=False),
    ],
)
@_run
async def test_bulk_snapshot_route(
    monkeypatch: pytest.MonkeyPatch, capability: DeviceCapability
) -> None:
    """Use the existing bulk route when supported or when neither flag is known."""
    async with _server(monkeypatch) as (cloud, client):
        snapshot = await client.read_snapshot(_DEVICE, _CODE, capability=capability)
        assert cloud.calls == ["Token", *_POLL]
        assert snapshot.single_partition is None
        assert snapshot.partition_statuses == {1: snapshot.partitions[0]}


@pytest.mark.parametrize(
    ("capability", "partition"), [(replace(_SINGLE, device_type_id=8), 7), (_SINGLE, 1)]
)
@_run
async def test_unverified_single_target(
    monkeypatch: pytest.MonkeyPatch, capability: DeviceCapability, partition: int
) -> None:
    """Reject a wrong device type or a missing assignment before Open."""
    async with _server(monkeypatch) as (cloud, client):
        device = DeviceSummary.from_json(
            {**_DEVICE_ROW, "PartitionAccess": [{"Partition": 7}]}
        )
        with pytest.raises(ArmMERequestError):
            await client.read_snapshot(
                device, _CODE, partition=partition, capability=capability
            )
        assert cloud.calls == ["Token"]


@_run
async def test_single_partition_close_required(monkeypatch: pytest.MonkeyPatch) -> None:
    """An uncertain Close still blocks a second Open on single-only panels."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["PartitionStatus"] = [_SINGLE_ROW]
        cloud.replies["Close"] = [web.Response(status=503)]
        for _ in range(2):
            with pytest.raises(PanelSessionError):
                await client.read_snapshot(_DEVICE, _CODE, capability=_SINGLE)
        assert cloud.calls == [
            "Token",
            "Open",
            "PartitionStatus",
            "ZoneStatus",
            "ComStatus",
            "Close",
        ]
        assert client.panel_session_pending(_DEVICE.device_id)


@pytest.mark.parametrize("route", ["PartitionStatusAll", "PartitionStatus"])
@_run
async def test_no_status_route_fallback(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    """A 404 on the advertised route never causes a speculative second read."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies[route] = [web.Response(status=404)]
        cap = replace(_SINGLE, partition_all_status=route == "PartitionStatusAll")
        with pytest.raises(ArmMERequestError):
            await client.read_snapshot(_DEVICE, _CODE, capability=cap)
        assert cloud.calls == ["Token", "Open", route, "Close"]


def _inventory_cap(*, bulk: bool = True) -> DeviceCapability:
    return DeviceCapability.from_json(
        {
            "DeviceTypeId": 7,
            "Partitions": 8,
            "Zones": 64,
            "StayArms": 3,
            "StayArm": True,
            "PartitionAllStatus": bulk,
            "PartitionStatus": True,
            "ZoneStatus": True,
            "ZonePartitionStatus": True,
        }
    )


_SCOPED = DeviceSummary.from_json(
    {**_DEVICE_ROW, "PartitionAccess": [{"Partition": 2}, {"Partition": 7}]}
)


def test_access_inventory() -> None:
    """Preserve gaps and custom names, not placeholders or invented modes."""
    names = DeviceConfigNames.from_json_string(
        '{"ButtonNames":{"StayArm1":" ","StayArm3":"Garden","StayArm4":"Invalid"}}'
    )
    cap = _inventory_cap()
    catalog = panel_inventory(_SCOPED, cap, names)
    assert catalog.partitions == (2, 7)
    assert [p.name for p in catalog.profiles] == ["Stay 1", "Stay 2", "Garden"]
    assert "Garden" not in repr(catalog)
    row = PartitionStatus.from_json(
        {"AwayArmed": False, "Alarmed": False, "StayArmed2": False, "StayArmed3": True}
    )
    assert [p.active(row) for p in catalog.profiles] == [None, False, True]
    assert catalog.profiles[0].active(replace(row, stay_armed1=True))
    assert not panel_inventory(_DEVICE, replace(cap, stay_arm=False)).profiles
    for bad in (
        replace(cap, device_type_id=2),
        replace(cap, partitions=9999),
        replace(cap, zones=-1),
        replace(cap, stay_arms=9999),
    ):
        with pytest.raises(ArmMERequestError):
            panel_inventory(_DEVICE, bad)


@pytest.mark.parametrize("bulk", [True, False])
@_run
async def test_scoped_read(monkeypatch: pytest.MonkeyPatch, bulk: bool) -> None:
    """Only read assigned rows, with one Open, Close and session ID."""
    async with _server(monkeypatch) as (cloud, client):
        rows = [
            {"Partition": n, "Alarmed": False, "AwayArmed": n == 7} for n in range(1, 9)
        ]
        cloud.replies["PartitionStatusAll"] = [rows]
        cloud.replies["PartitionStatus"] = [rows[6], rows[1]]
        cloud.replies["ZoneStatus"] = [
            [{"ZoneId": 1, "IsActive": True, "Bypassed": False}]
        ] * 2
        cloud.replies["ZonePartitionStatus"] = [
            [{"Zone": 1, "IsInPartition": True}]
        ] * 2
        result = await client.read_panel(
            _SCOPED, _CODE, capability=_inventory_cap(bulk=bulk), partition=7
        )
        assert (
            result.primary.selected_partition
            and result.primary.selected_partition.away_armed
        )
        assert not result.primary.partitions
        assert set(result.primary.partition_statuses) == {2, 7}
        assert not result.primary.partition_statuses[2].away_armed
        assert set(result.extra_zones) == {2}
        assert result.identified_zones == {2: {1}, 7: {1}}
        assert result.assignments[7] and result.assignments[7].contains(1)
        assert cloud.calls.count("Open") == cloud.calls.count("Close") == 1
        assert cloud.calls.count("PartitionStatusAll") == int(bulk)
        assert cloud.calls.count("PartitionStatus") == (0 if bulk else 2)
        assert cloud.calls.count("ComStatus") == 1
        assert (
            len(
                {
                    p.split("/")[-1]
                    for p in cloud.paths
                    if "/AlarmSystem/" in p and "Status" in p
                }
            )
            == 1
        )
        assert {int(p.split("/")[7]) for p in cloud.paths if "/ZoneStatus/" in p} == {
            2,
            7,
        }


@_run
async def test_batch_missing_and_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never compact a short response, read a missing row or fall back."""
    async with _server(monkeypatch) as (cloud, client):
        cap = _inventory_cap()
        with pytest.raises(ArmMERequestError):
            await client.read_panel(_SCOPED, _CODE, capability=cap, partition=1)
        assert cloud.calls == ["Token"]
        observation = await client.read_panel(
            _SCOPED, _CODE, capability=cap, partition=7
        )
        assert not observation.primary.partition_available
        assert not observation.extra_zones and not observation.primary.zones
        assert "ZoneStatus" not in cloud.calls
        assert cloud.calls[-1] == "Close"


@_run
async def test_batch_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancel during status without a second Open or an abandoned session."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.pause_at = "PartitionStatusAll"
        task = asyncio.create_task(
            client.read_panel(_SCOPED, _CODE, capability=_inventory_cap(), partition=2)
        )
        await asyncio.wait_for(cloud.started.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cloud.calls == ["Token", "Open", "PartitionStatusAll", "Close"]
        cloud.resume.set()


@_run
async def test_batch_rejected_login(monkeypatch: pytest.MonkeyPatch) -> None:
    """An expired login isn't an absent secondary; stop before reading zones."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["PartitionStatus"] = [
            {"Partition": 7, "Alarmed": False, "AwayArmed": False},
            web.json_response({}, status=401),
        ]
        with pytest.raises(ArmMEAuthError):
            await client.read_panel(
                _SCOPED, _CODE, capability=_inventory_cap(bulk=False), partition=7
            )
        assert cloud.calls == [
            "Token",
            "Open",
            "PartitionStatus",
            "PartitionStatus",
            "Close",
        ]


@pytest.mark.parametrize("bulk", [True, False])
@_run
async def test_zone_scope_keeps_statuses(
    monkeypatch: pytest.MonkeyPatch, bulk: bool
) -> None:
    """A zone filter never narrows the alarms or changes the primary selector."""
    async with _server(monkeypatch) as (cloud, client):
        rows = [
            {"Partition": n, "Alarmed": False, "AwayArmed": n == 2} for n in range(1, 9)
        ]
        cloud.replies["PartitionStatusAll"] = [rows]
        cloud.replies["PartitionStatus"] = [rows[6], rows[1]]
        cloud.replies["ZoneStatus"] = [
            [{"ZoneId": 1, "IsActive": True, "Bypassed": False}]
        ]
        cloud.replies["ZonePartitionStatus"] = [[{"Zone": 1, "IsInPartition": True}]]
        batch = await client.read_panel(
            _SCOPED,
            _CODE,
            capability=_inventory_cap(bulk=bulk),
            partition=7,
            zone_partitions=(7,),
        )
        assert set(batch.primary.partition_statuses) == {2, 7}
        assert batch.primary.partition_statuses[2].away_armed
        assert batch.primary.zones[0].is_active and not batch.extra_zones
        assert batch.identified_zones == {7: {1}}
        assert set(batch.assignments) == {7}
        assert [int(p.split("/")[7]) for p in cloud.paths if "/Zone" in p] == [7, 7]
        assert cloud.calls == [
            "Token",
            "Open",
            *(["PartitionStatusAll"] if bulk else ["PartitionStatus"] * 2),
            "ZoneStatus",
            "ZonePartitionStatus",
            "ComStatus",
            "Close",
        ]


@pytest.mark.parametrize(
    "selection", [(), (2,), (7, 1), (7, 9), (7, 7), (7, True), (7, 2.0), (7, "2"), "7"]
)
@_run
async def test_zone_scope_validation(
    monkeypatch: pytest.MonkeyPatch, selection: Any
) -> None:
    """Reject invalid, unauthorized or primary-less selections before Open."""
    async with _server(monkeypatch) as (cloud, client):
        with pytest.raises(ArmMERequestError):
            await client.read_panel(
                _SCOPED,
                _CODE,
                capability=_inventory_cap(),
                partition=7,
                zone_partitions=selection,
            )
        assert cloud.calls == ["Token"]


@_run
async def test_zone_scope_missing_primary(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never fill a gap in the primary status from an otherwise visible sibling."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["PartitionStatusAll"] = [
            [{"Partition": n, "Alarmed": False, "AwayArmed": False} for n in (1, 2)]
        ]
        batch = await client.read_panel(
            _SCOPED,
            _CODE,
            capability=_inventory_cap(),
            partition=7,
            zone_partitions=(7,),
        )
        assert set(batch.primary.partition_statuses) == {2}
        assert not batch.primary.partition_available
        assert not batch.primary.zones and not batch.extra_zones
        assert not batch.assignments and not batch.identified_zones
        assert cloud.calls == [
            "Token",
            "Open",
            "PartitionStatusAll",
            "ComStatus",
            "Close",
        ]


@_run
async def test_zone_scope_auth_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """An expired login during a selected read stops the batch without a retry."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["PartitionStatusAll"] = [
            [
                {"Partition": n, "Alarmed": False, "AwayArmed": False}
                for n in range(1, 9)
            ]
        ]
        cloud.replies["ZoneStatus"] = [web.json_response({}, status=401)]
        with pytest.raises(ArmMEAuthError):
            await client.read_panel(
                _SCOPED,
                _CODE,
                capability=_inventory_cap(),
                partition=2,
                zone_partitions=(2,),
            )
        assert cloud.calls == [
            "Token",
            "Open",
            "PartitionStatusAll",
            "ZoneStatus",
            "Close",
        ]


@_run
async def test_zone_scope_subset(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read selected sources in normal primary-first order, without probing others."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["PartitionStatusAll"] = [
            [
                {"Partition": n, "Alarmed": False, "AwayArmed": False}
                for n in range(1, 9)
            ]
        ]
        batch = await client.read_panel(
            _DEVICE,
            _CODE,
            capability=replace(_inventory_cap(), zone_partition_status=False),
            partition=7,
            zone_partitions=(2, 7),
        )
        assert len(batch.primary.partition_statuses) == 8
        assert batch.primary.zones and set(batch.extra_zones) == {2}
        assert set(batch.identified_zones) == {2, 7} and not batch.assignments
        assert [int(p.split("/")[7]) for p in cloud.paths if "/ZoneStatus/" in p] == [
            7,
            2,
        ]
        assert cloud.calls == [
            "Token",
            "Open",
            "PartitionStatusAll",
            "ZoneStatus",
            "ZoneStatus",
            "ComStatus",
            "Close",
        ]


@_run
async def test_cancel_selected_zone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancellation during the selected read still closes the single session."""
    async with _server(monkeypatch) as (cloud, client), asyncio.timeout(5):
        cloud.pause_at = "ZoneStatus"
        task = asyncio.create_task(
            client.read_panel(
                _DEVICE,
                _CODE,
                capability=_inventory_cap(),
                partition=1,
                zone_partitions=(1,),
            )
        )
        await cloud.started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cloud.calls == [
            "Token",
            "Open",
            "PartitionStatusAll",
            "ZoneStatus",
            "Close",
        ]
        cloud.resume.set()


@_run
async def test_read_panel_view(monkeypatch: pytest.MonkeyPatch) -> None:
    """The async result is directly usable without a second metadata or status read."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["PartitionStatusAll"] = [
            [
                {
                    "Partition": n,
                    "Alarmed": False,
                    "AwayArmed": False,
                    "StayArmed3": n == 7,
                }
                for n in range(1, 9)
            ]
        ]
        cloud.replies["ZoneStatus"] = [
            [{"ZoneId": 1, "IsActive": True, "Bypassed": False}]
        ]
        cloud.replies["ZonePartitionStatus"] = [[{"Zone": 1, "IsInPartition": True}]]
        panel = await client.read_panel(
            _SCOPED,
            _CODE,
            partition=7,
            capability=_inventory_cap(),
            zone_partitions=(7,),
            names=DeviceConfigNames.from_json_string(
                '{"ButtonNames":{"StayArm3":"Garden"}}'
            ),
        )
        partition = panel.partition(7)
        assert partition and partition.stay_profiles[2].name == "Garden"
        assert partition.active_stay_profiles == (3,) and partition.supported_modes == {
            "stay"
        }
        assert panel.partition(2) and not panel.partition(1)
        assert (
            panel.zone_partitions(1) == (7,) and panel.zone(1) and not panel.zone(1, 2)
        )
        assert cloud.calls == [
            "Token",
            "Open",
            "PartitionStatusAll",
            "ZoneStatus",
            "ZonePartitionStatus",
            "ComStatus",
            "Close",
        ]


_CONTROL_CAP = {
    "DeviceTypeId": 7,
    "Partitions": 2,
    "PartitionAllStatus": True,
    "AwayArm": True,
    "Zones": 1,
    "ZoneStatus": True,
    "ZoneBypass": True,
}
_PREFLIGHT = ["GetDeviceCapability", "list", "GetDeviceProperties"]


@_run
async def test_fresh_control_target(monkeypatch: pytest.MonkeyPatch) -> None:
    """A restored grant works, but approval and capability last one command."""
    previous = DeviceSummary.from_json(
        {**_DEVICE_ROW, "PartitionAccess": [{"Partition": 2}]}
    )
    decisions: list[ControlTarget] = []

    def approve(target: ControlTarget) -> bool:
        decisions.append(target)
        assert target.device.has_partition_access(1)
        assert target.names.zone_names == {"1": "Gate"}
        assert "Gate" not in repr(target)
        return target.capability.away_arm

    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["GetDeviceCapability"] = [
            _CONTROL_CAP,
            {**_CONTROL_CAP, "AwayArm": False},
        ]
        cloud.replies["PartitionStatusAll"] = [
            [{"Partition": 1, "Alarmed": False, "AwayArmed": True}]
        ]
        state = await client.set_partition_mode(
            previous, _CODE, mode="away", approve_target=approve
        )
        assert state.away_armed
        assert cloud.calls == [
            "Token",
            *_PREFLIGHT,
            "Open",
            "PartitionStatusAll",
            "Close",
        ]
        cloud.calls.clear()
        with pytest.raises(CommandRejectedError):
            await client.set_partition_mode(
                previous, _CODE, mode="away", approve_target=approve
            )
        assert cloud.calls == _PREFLIGHT
        assert len(decisions) == 2 and not client.panel_session_pending(42)


@pytest.mark.parametrize("bypass", [False, True])
@_run
async def test_control_target_cannot_grant_access(
    monkeypatch: pytest.MonkeyPatch, bypass: bool
) -> None:
    """Even accidental mutation inside the callback cannot override a denial."""
    decisions: list[int] = []

    def approve(target: ControlTarget) -> bool:
        assert not target.device.has_partition_access(1)
        decisions.append(target.device.device_id)
        target.device.partition_access.clear()
        return True

    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["GetDeviceCapability"] = [_CONTROL_CAP]
        cloud.replies["list"] = [
            [{**_DEVICE_ROW, "PartitionAccess": [{"Partition": 2}]}]
        ]
        request = (
            client.set_zone_bypass_verified(
                _DEVICE, _CODE, zone=1, bypass=True, approve_target=approve
            )
            if bypass
            else client.set_partition_mode(
                _DEVICE, _CODE, mode="away", approve_target=approve
            )
        )
        with pytest.raises(CommandRejectedError):
            await request
        assert decisions == [42] and cloud.calls == ["Token", *_PREFLIGHT]
        assert not client.panel_session_pending(42)


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [_DEVICE_ROW, _DEVICE_ROW],
        [{**_DEVICE_ROW, "SerialNo": "changed"}],
        [{**_DEVICE_ROW, "DeviceTypeId": 8}],
    ],
)
@_run
async def test_control_approval_needs_one_identity(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, object]]
) -> None:
    """Never offer ambiguous or changed identities to the policy callback."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["GetDeviceCapability"] = [_CONTROL_CAP]
        cloud.replies["list"] = [rows]
        with pytest.raises(PanelIdentityError):
            await client.set_partition_mode(
                replace(_DEVICE, serial_no="original"),
                _CODE,
                mode="away",
                approve_target=lambda _: pytest.fail("unexpected approval"),
            )
        assert "Open" not in cloud.calls and not client.panel_session_pending(42)


@_run
async def test_cancel_control_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancelling metadata does not leave a pending Open or hold the lock."""
    async with _server(monkeypatch) as (cloud, client), asyncio.timeout(5):
        cloud.replies["GetDeviceCapability"] = [_CONTROL_CAP, _CONTROL_CAP]
        cloud.pause_at = "GetDeviceProperties"
        task = asyncio.create_task(
            client.set_partition_mode(
                _DEVICE, _CODE, mode="away", approve_target=lambda _: True
            )
        )
        await cloud.started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        cloud.resume.set()
        assert not client.panel_session_pending(42)
        state = await client.set_zone_bypass_verified(
            _DEVICE, _CODE, zone=1, bypass=False, approve_target=lambda _: True
        )
        assert not state.bypassed
        assert cloud.calls == [
            "Token",
            *_PREFLIGHT,
            *_PREFLIGHT,
            "Open",
            "ZoneStatus",
            "Close",
        ]


@pytest.mark.parametrize("scoped_first", [True, False])
@_run
async def test_shared_poll_lifecycle(
    monkeypatch: pytest.MonkeyPatch, scoped_first: bool
) -> None:
    """Both read paths share confirmed telemetry and the uncertain-Close guard."""
    cap = DeviceCapability.from_json(_CONTROL_CAP)
    async with _server(monkeypatch, interval=300) as (cloud, client):

        async def poll(scoped: bool) -> bool:
            if scoped:
                view = await client.read_panel(
                    _DEVICE, _CODE, capability=cap, partition=1
                )
                return view.primary.communicator_cached
            observation = await client.read_snapshot(_DEVICE, _CODE, capability=cap)
            return observation.communicator_cached

        assert not await poll(scoped_first)
        assert await poll(not scoped_first)
        assert cloud.calls.count("ComStatus") == 1
        assert cloud.calls.count("Open") == cloud.calls.count("Close") == 2
        cloud.now += 301
        cloud.replies["Close"] = [web.Response(status=503)]
        with pytest.raises(PanelSessionError):
            await poll(scoped_first)
        assert client.panel_session_pending(42)
        assert cloud.calls.count("ComStatus") == 2
        cloud.calls.clear()
        with pytest.raises(PanelSessionError):
            await poll(not scoped_first)
        assert not cloud.calls


@pytest.mark.parametrize("bulk", [True, False])
@_run
async def test_primary_only_panel_scope(
    monkeypatch: pytest.MonkeyPatch, bulk: bool
) -> None:
    """Narrow a recovery probe without editing grants or leaking bulk siblings."""
    async with _server(monkeypatch) as (cloud, client):
        rows = [
            {"Partition": n, "Alarmed": n == 2, "AwayArmed": False} for n in range(1, 9)
        ]
        cloud.replies["PartitionStatusAll"] = [rows]
        cloud.replies["PartitionStatus"] = [rows[6]]
        cloud.replies["ZoneStatus"] = [
            [{"ZoneId": 1, "IsActive": True, "Bypassed": False}]
        ]
        cloud.replies["ZonePartitionStatus"] = [[{"Zone": 1, "IsInPartition": True}]]
        grants = _SCOPED.partition_access.copy()
        view = await client.read_panel(
            _SCOPED,
            _CODE,
            capability=_inventory_cap(bulk=bulk),
            partition=7,
            partitions=(7,),
        )
        assert view.device is _SCOPED and _SCOPED.partition_access == grants
        assert _SCOPED.has_partition_access(2) and not view.visible_partition(2)
        assert view.inventory and view.inventory.partitions == (7,)
        assert view.partition(7) and not view.partition(2)
        assert not view.primary.partitions and view.primary.partition_status(2) is None
        assert (
            set(view.primary.partition_statuses) == set(view.partition_statuses) == {7}
        )
        assert not view.extra_zones and set(view.assignments) == set(
            view.identified_zones
        ) == {7}
        assert view.zone_partitions(1) == (7,)
        assert view.zone(1) and view.zone(1, 2) is None and not view.can_bypass(2, 1)
        assert cloud.calls == [
            "Token",
            "Open",
            "PartitionStatusAll" if bulk else "PartitionStatus",
            "ZoneStatus",
            "ZonePartitionStatus",
            "ComStatus",
            "Close",
        ]
        assert all(
            path.split("/")[7] == "7"
            for path in cloud.paths
            if "/PartitionStatus/" in path or "/Zone" in path
        )


@pytest.mark.parametrize("bulk", [True, False])
@_run
async def test_panel_and_zone_scopes(
    monkeypatch: pytest.MonkeyPatch, bulk: bool
) -> None:
    """Preserve primary-first request order and allow a narrower zone subset."""
    async with _server(monkeypatch) as (cloud, client):
        rows = [
            {"Partition": n, "Alarmed": False, "AwayArmed": False} for n in range(1, 9)
        ]
        cloud.replies["PartitionStatusAll"] = [rows]
        cloud.replies["PartitionStatus"] = [rows[6], rows[1], rows[3]]
        view = await client.read_panel(
            _DEVICE,
            _CODE,
            capability=_inventory_cap(bulk=bulk),
            partition=7,
            partitions=(4, 7, 2),
            zone_partitions=(4, 7),
            include_zone_assignments=False,
        )
        assert tuple(view.partition_statuses) == (7, 2, 4)
        assert view.inventory and view.inventory.partitions == (2, 4, 7)
        assert view.partition(2) and not view.partition(1)
        assert set(view.extra_zones) == {4} and not view.assignments
        assert view.zone(1) is None
        assert [
            int(p.split("/")[7]) for p in cloud.paths if "/PartitionStatus/" in p
        ] == ([] if bulk else [7, 2, 4])
        assert [int(p.split("/")[7]) for p in cloud.paths if "/ZoneStatus/" in p] == [
            7,
            4,
        ]
        assert cloud.calls.count("Open") == cloud.calls.count("Close") == 1


@pytest.mark.parametrize(
    ("selection", "zone_selection"),
    [
        ((), None),
        ((2,), None),
        ((7, 1), None),
        ((7, 9), None),
        ((7, 7), None),
        ((7, True), None),
        ((7, 2.0), None),
        ((7, "2"), None),
        ((7, []), None),
        ("7", None),
        ([7], None),
        ((7,), (2, 7)),
        ((7,), (2,)),
        ((7,), ()),
    ],
)
@_run
async def test_reject_widening_panel_scope(
    monkeypatch: pytest.MonkeyPatch, selection: Any, zone_selection: Any
) -> None:
    """Reject unauthorized and ambiguous probes without sending a PIN."""
    async with _server(monkeypatch) as (cloud, client):
        with pytest.raises(ArmMERequestError, match="scope"):
            await client.read_panel(
                _SCOPED,
                _CODE,
                capability=_inventory_cap(),
                partition=7,
                partitions=selection,
                zone_partitions=zone_selection,
            )
        assert cloud.calls == ["Token"]


@_run
async def test_absent_scoped_primary(monkeypatch: pytest.MonkeyPatch) -> None:
    """Do not promote a sibling or start zone reads when the scoped row is absent."""
    async with _server(monkeypatch) as (cloud, client):
        cloud.replies["PartitionStatusAll"] = [
            [{"Partition": n, "Alarmed": False, "AwayArmed": False} for n in (1, 2)]
        ]
        view = await client.read_panel(
            _SCOPED,
            _CODE,
            capability=_inventory_cap(),
            partition=7,
            partitions=(7,),
        )
        assert (
            not view.primary.partition_available and not view.primary.partition_statuses
        )
        assert not view.partition_statuses and not view.assignments
        assert cloud.calls == [
            "Token",
            "Open",
            "PartitionStatusAll",
            "ComStatus",
            "Close",
        ]
