"""Partition membership is an optional observation, never a list of zone states."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import wraps
from typing import Any

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest
import requests

from pyfskelec import (
    ArmMEAuthError,
    ArmMEClient,
    ArmMERequestError,
    DeviceCapability,
    DeviceSummary,
    PanelSessionError,
    PanelSnapshot,
    ZoneAssignments,
    async_client,
)
from pyfskelec._assignments import parse_assignments
from pyfskelec._protocol import _panel_endpoint
from pyfskelec.async_client import AsyncArmMEClient, MonitoringSnapshot

_BOTH = pytest.mark.parametrize("transport", ["async", "sync"])
_DEVICE = DeviceSummary.from_json(
    {"DeviceId": 42, "DeviceTypeId": 7, "IsRest": True, "Enabled": True}
)
_CODE = "001279"
_CAP = DeviceCapability.from_json(
    {
        "DeviceTypeId": 7,
        "RestApi": True,
        "HasPanel": True,
        "Partitions": 8,
        "Zones": 64,
        "PartitionStatus": True,
        "ZoneStatus": True,
        "ZonePartitionStatus": True,
    }
)
_READ = "ZonePartitionStatus"
_MEMBER = {"Zone": 64, "IsInPartition": True}
_ROWS = [_MEMBER, {"Zone": 1, "IsInPartition": False, "Partition": 7}]
_STATUS = {"AwayArmed": False, "Alarmed": False, "StayArmed1": False}
_REPLIES: dict[str, object] = {
    "Token": {"access_token": "fixture", "refresh_token": "more"},
    "Open": {"Succeeded": True},
    "Close": {"Succeeded": True},
    "PartitionStatus": {**_STATUS, "Partition": 7},
    "PartitionStatusAll": [_STATUS] * 8,
    "ZoneStatus": [{"IsActive": False, "Bypassed": False}] * 64,
    "ComStatus": {"Inputs": [], "Outputs": []},
    _READ: _ROWS,
}


def _run[**P](test: Callable[P, Coroutine[Any, Any, None]]) -> Callable[P, None]:
    @wraps(test)
    def run(*args: P.args, **kwargs: P.kwargs) -> None:
        asyncio.run(test(*args, **kwargs))

    return run


class _Server:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.paths: dict[str, str] = {}
        self.replies = dict(_REPLIES)
        self.wait = False
        self.started = asyncio.Event()
        self.resume = asyncio.Event()
        self.sdk: ArmMEClient | AsyncArmMEClient

    async def respond(self, request: web.Request) -> web.Response:
        name = "Token" if request.path == "/Token" else request.path.split("/")[3]
        self.calls.append(name)
        self.paths[name] = request.path
        if name == _READ:
            assert request.method == "GET"
            assert request.headers["Authorization"] == "Bearer fixture"
            if self.wait:
                self.started.set()
                await self.resume.wait()
        data = self.replies[name]
        return data if isinstance(data, web.Response) else web.json_response(data)

    async def read(
        self, device: DeviceSummary = _DEVICE, /, **options: Any
    ) -> MonitoringSnapshot | PanelSnapshot:
        options.setdefault("capability", _CAP)
        if options.pop("request", True):
            options.setdefault("include_zone_assignments", True)
        if isinstance(self.sdk, ArmMEClient):
            return await asyncio.to_thread(
                self.sdk.read_snapshot, device, _CODE, partition=7, **options
            )
        return await self.sdk.read_snapshot(device, _CODE, partition=7, **options)


@asynccontextmanager
async def _panel(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> AsyncIterator[_Server]:
    cloud = _Server()
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", cloud.respond)
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(raise_for_status=True) as session,
    ):
        base = str(server.make_url("/")).rstrip("/")
        monkeypatch.setattr(async_client, "DEFAULT_BASE_URL", base)
        monkeypatch.setattr(async_client, "DEFAULT_CLIENT_SECRET", "fixture")
        with requests.Session() as sync:
            sync.trust_env = False
            if transport == "async":
                cloud.sdk = AsyncArmMEClient(session, timeout=3)
                await cloud.sdk.login_password("test", "test")
            else:
                cloud.sdk = ArmMEClient(
                    base, client_secret="fixture", session=sync, timeout=3
                )
                await asyncio.to_thread(cloud.sdk.login_password, "test", "test")
            cloud.calls.clear()
            yield cloud


@_BOTH
@pytest.mark.parametrize("bulk", [True, False])
@_run
async def test_numbered_membership(
    monkeypatch: pytest.MonkeyPatch, transport: str, bulk: bool
) -> None:
    """Keep the original one-based rows even when all activity values match."""
    async with _panel(monkeypatch, transport) as panel:
        snapshot = await panel.read(capability=replace(_CAP, partition_all_status=bulk))
        assert panel.calls == [
            "Open",
            "PartitionStatusAll" if bulk else "PartitionStatus",
            "ZoneStatus",
            "ComStatus",
            _READ,
            "Close",
        ]
        path = panel.paths[_READ]
        assert path == panel.paths["ZoneStatus"].replace("/ZoneStatus/", f"/{_READ}/")
        assert f"/7/42/{_CODE}/7/" in path
        assert _panel_endpoint(path) == "/api/AlarmSystem/ZonePartitionStatus"
        links = snapshot.zone_assignments
        assert isinstance(links, ZoneAssignments)
        assert links.partition == snapshot.partition == 7
        assert links.included == {64}
        assert links.excluded == {1}
        assert links.contains(64) is True
        assert links.contains(1) is False
        assert links.contains(2) is None
        assert len(snapshot.zones) == 64
        assert snapshot.zones[0] == snapshot.zones[-1]
        assert "zone_assignments" not in repr(snapshot)
        assert "included" not in repr(links)


@_BOTH
@pytest.mark.parametrize(
    "options",
    [
        {"include_zone_assignments": False},
        {"request": False},
        {"capability": None},
        {"capability": replace(_CAP, zone_partition_status=False)},
        {"capability": replace(_CAP, zones=0)},
    ],
)
@_run
async def test_no_probe(
    monkeypatch: pytest.MonkeyPatch, transport: str, options: dict[str, object]
) -> None:
    """Skip unrequested or unsupported lookups."""
    async with _panel(monkeypatch, transport) as panel:
        snapshot = await panel.read(**options)
        assert snapshot.zone_assignments is None
        assert _READ not in panel.calls


@_BOTH
@_run
async def test_reject_before_open(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Validate scope even when status normally comes from a bulk read."""
    denied = DeviceSummary.from_json(
        {
            "DeviceId": 42,
            "DeviceTypeId": 7,
            "Enabled": True,
            "IsRest": True,
            "PartitionAccess": [{"Partition": 1}],
        }
    )
    bulk = replace(_CAP, partition_all_status=True)
    async with _panel(monkeypatch, transport) as panel:
        with pytest.raises(ValueError):
            await panel.read(include_zone_assignments=1)
        with pytest.raises(ArmMERequestError):
            await panel.read(denied, capability=bulk)
        with pytest.raises(ArmMERequestError):
            await panel.read(capability=replace(bulk, partitions=6))
        with pytest.raises(ArmMERequestError):
            await panel.read(replace(_DEVICE, is_rest=False))
        assert not panel.calls


@_BOTH
@pytest.mark.parametrize(
    "failure", ["invalid", "deep", "redirect", "unavailable", "rejected"]
)
@_run
async def test_optional_failure(
    monkeypatch: pytest.MonkeyPatch, transport: str, failure: str
) -> None:
    """An unavailable or malformed assignment does not erase status."""
    async with _panel(monkeypatch, transport) as panel:
        panel.replies[_READ] = {
            "invalid": web.Response(text=_CODE + "!"),
            "deep": web.Response(text="[" * 2000 + "]" * 2000),
            "redirect": web.Response(status=302, headers={"Location": "/Token"}),
            "unavailable": web.Response(status=404, text=_CODE),
            "rejected": {"Succeeded": False},
        }[failure]
        snapshot = await panel.read()
        assert snapshot.zone_assignments is None
        assert len(snapshot.zones) == 64
        assert panel.calls[-2:] == [_READ, "Close"]


@_BOTH
@_run
async def test_preserve_auth_and_close(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Do not soften authentication or session failures."""
    async with _panel(monkeypatch, transport) as panel:
        panel.replies[_READ] = web.Response(status=401, text=_CODE)
        with pytest.raises(ArmMEAuthError) as err:
            await panel.read()
        assert _CODE not in str(err.value)
        assert panel.calls[-2:] == [_READ, "Close"]
    async with _panel(monkeypatch, transport) as panel:
        panel.replies["Close"] = {"Succeeded": False}
        with pytest.raises(PanelSessionError):
            await panel.read()
        assert panel.calls[-2:] == [_READ, "Close"]


@_run
async def test_cancel_assignment_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancellation closes the session and propagates."""
    async with _panel(monkeypatch, "async") as panel, asyncio.timeout(5):
        panel.wait = True
        task = asyncio.create_task(panel.read())
        try:
            await panel.started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert panel.calls[-2:] == [_READ, "Close"]
        finally:
            panel.resume.set()


@pytest.mark.parametrize(
    "unknown",
    [
        [],
        None,
        {},
        _MEMBER,
        [{"Zone": -1, "IsInPartition": True}],
        [{"Zone": -1}, _MEMBER],
        [_MEMBER, _MEMBER],
        [_MEMBER, dict(_MEMBER, IsInPartition=False)],
        [_MEMBER, {}],
        [_MEMBER, 42],
        [{"Zone": 1}],
        [{"Zone": 1, "IsInPartition": None}],
        [dict(_MEMBER, Zone=True)],
        [dict(_MEMBER, Zone=0)],
        [dict(_MEMBER, Zone=65)],
        [dict(_MEMBER, Zone="3")],
        [dict(_MEMBER, Partition=True)],
        [dict(_MEMBER, Partition=2)],
        [dict(_MEMBER, IsInPartition=1)],
        [dict(_MEMBER, Succeeded=False)],
        [dict(_MEMBER, Succeeded=1)],
    ],
)
def test_ambiguous_assignments(unknown: object) -> None:
    """Do not use even part of an inconsistent reply."""
    assert parse_assignments(unknown, 7, 64) is None


def test_confirmed_empty_partition() -> None:
    """Only the explicit sentinel excludes every valid zone."""
    links = parse_assignments([{"Zone": -1}], 7, 64)
    assert links is not None
    assert not links.included
    assert links.contains(1) is False
    assert links.contains(64) is False
    for invalid in (0, 65, True):
        with pytest.raises(ValueError):
            links.contains(invalid)
