"""Exercise both public clients over real loopback HTTP, without a live account."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import wraps
import traceback
from typing import Any
from uuid import UUID

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest
import requests

from pyfskelec import (
    AlarmState,
    ArmMEAuthError,
    ArmMEClient,
    ArmMERequestError,
    CommandRejectedError,
    CommandUnconfirmedError,
    DeviceSummary,
    PanelOpenRejectedError,
    PanelSessionError,
    PartitionAccess,
    PartitionStatus,
    ZoneStatus,
    _controls,
    async_client,
    client,
)
from pyfskelec.async_client import AsyncArmMEClient
from pyfskelec.const import DEFAULT_CLIENT_ID

_BOTH = pytest.mark.parametrize("transport", ["async", "sync"])
_DEVICE = DeviceSummary.from_json(
    {"DeviceId": 42, "DeviceTypeId": 7, "IsRest": True, "Enabled": True}
)
_CODE = "001279"
_CAP = {
    "DeviceTypeId": 7,
    "RestApi": True,
    "HasPanel": True,
    "Partitions": 2,
    "Zones": 3,
    "StayArms": 2,
    "PartitionAllStatus": True,
    "ZoneStatus": True,
    "ZoneBypass": True,
    "AwayArm": True,
    "StayArm": True,
    "SleepArm": True,
    "Disarm": True,
}
_OFF = {
    "AwayArmed": False,
    "StayArmed1": False,
    "StayArmed2": False,
    "SleepArmed": False,
    "Alarmed": False,
}
_AWAY = {**_OFF, "AwayArmed": True}
_ZONE = {"IsActive": False, "Bypassed": False}
_ZEROS = {"Latitude": 0.0, "Longitude": 0.0, "Accuracy": 0.0}
_READ = "PartitionStatusAll"
_CAPS = "GetDeviceCapability"
_OK = {"Succeeded": True}
_INITIAL: dict[str, object] = {
    "Token": {"access_token": "fixture", "refresh_token": "more"},
    _CAPS: _CAP,
    _READ: [_AWAY, _OFF],
    "ZoneStatus": [_ZONE, _ZONE],
    "ComStatus": {"Inputs": [], "Outputs": []},
}


def _run[**P](test: Callable[P, Coroutine[Any, Any, None]]) -> Callable[P, None]:
    @wraps(test)
    def run(*args: P.args, **kwargs: P.kwargs) -> None:
        asyncio.run(test(*args, **kwargs))

    return run


class _Panel:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.paths: list[str] = []
        self.writes: list[dict[str, object]] = []
        self.replies: dict[str, list[object]] = {}
        self.block: str | None = None
        self.started = asyncio.Event()
        self.resume = asyncio.Event()
        self.sdk: ArmMEClient | AsyncArmMEClient

    async def respond(self, request: web.Request) -> web.Response:
        name = "Token" if request.path == "/Token" else request.path.split("/")[3]
        self.calls.append(name)
        self.paths.append(request.path)
        if name != "Token":
            assert request.headers["Authorization"] == "Bearer fixture"
            if name in (_CAPS, _READ, "PartitionStatus", "ZoneStatus", "ComStatus"):
                assert request.method == "GET"
            else:
                assert request.method == "POST"
                if name not in ("Open", "Close"):
                    self.writes.append(await request.json())
        if name == self.block:
            self.started.set()
            await self.resume.wait()
        queue = self.replies.get(name)
        reply = queue.pop(0) if queue else _INITIAL.get(name, _OK)
        if isinstance(reply, web.Response):
            return reply
        return web.json_response(reply)

    async def invoke(
        self,
        method: str = "set_partition_mode",
        *,
        device: DeviceSummary = _DEVICE,
        code: str = _CODE,
        **kwargs: Any,
    ) -> Any:
        fn = getattr(self.sdk, method)
        if isinstance(self.sdk, ArmMEClient):
            return await asyncio.to_thread(fn, device, code, partition=2, **kwargs)
        return await fn(device, code, partition=2, **kwargs)


@asynccontextmanager
async def _server(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> AsyncIterator[_Panel]:
    panel = _Panel()
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", panel.respond)
    async with (
        TestServer(app) as server,
        aiohttp.ClientSession(raise_for_status=True) as session,
    ):
        base = str(server.make_url("/")).rstrip("/")
        monkeypatch.setattr(async_client, "DEFAULT_BASE_URL", base)
        monkeypatch.setattr(async_client, "DEFAULT_CLIENT_SECRET", "fixture")
        for module in (async_client, client):
            monkeypatch.setattr(module, "READ_DELAYS", (0, 0.001, 0.001))
        with requests.Session() as sync_session:
            sync_session.trust_env = False
            if transport == "async":
                panel.sdk = AsyncArmMEClient(session, timeout=3)
                await panel.sdk.login_password("test", "test")
            else:
                panel.sdk = ArmMEClient(
                    base, client_secret="fixture", session=sync_session, timeout=3
                )
                await asyncio.to_thread(panel.sdk.login_password, "test", "test")
            panel.calls.clear()
            panel.paths.clear()
            yield panel


@_BOTH
@pytest.mark.parametrize(
    ("mode", "profile", "action", "flag", "extra"),
    [
        ("away", 1, "AwayArm", "AwayArmed", {}),
        ("stay", 1, "StayArm", "StayArmed1", {"StayId": 1}),
        ("stay", 2, "StayArm", "StayArmed2", {"StayId": 2}),
        ("sleep", 1, "SleepArm", "SleepArmed", _ZEROS),
        ("disarm", 1, "Disarm", "StayArmed2", {}),
        ("disarm", 1, "Disarm", "SleepArmed", {}),
    ],
)
@_run
async def test_verified_mode(
    monkeypatch: pytest.MonkeyPatch,
    transport: str,
    mode: str,
    profile: int,
    action: str,
    flag: str,
    extra: dict[str, object],
) -> None:
    """Confirm mode changes from a new partition reading after one write."""
    async with _server(monkeypatch, transport) as panel:
        before, after = _OFF, {**_OFF, flag: True}
        if mode == "disarm":
            before, after = after, before
        # The other partition already reports the target. Only row 2 matters.
        panel.replies[_READ] = [[after, before], [after, before], [before, after]]
        result = await panel.invoke(mode=mode, stay_id=profile)
        assert result == PartitionStatus.from_json(after)
        assert panel.calls == [_CAPS, "Open", _READ, action, _READ, _READ, "Close"]
        sid = panel.paths[2].split("/")[-1]
        UUID(sid)
        assert (
            panel.paths[0]
            == f"/api/AlarmPanelConfig/GetDeviceCapability/{DEFAULT_CLIENT_ID}/42"
        )
        assert panel.paths[3] == f"/api/AlarmSystem/{action}"
        path = f"/api/AlarmSystem/PartitionStatusAll/7/42/{_CODE}/{DEFAULT_CLIENT_ID}/0/{sid}"
        assert panel.paths.count(path) == 3
        assert panel.writes == [
            {
                "DeviceId": 42,
                "DeviceTypeId": 7,
                "PanelCode": _CODE,
                "Partition": 2,
                "SessionId": sid,
                "MobileClientId": DEFAULT_CLIENT_ID,
                "Rep": 0,
                **extra,
            }
        ]


@_BOTH
@pytest.mark.parametrize("bypass", [True, False])
@_run
async def test_verified_zone(
    monkeypatch: pytest.MonkeyPatch, transport: str, bypass: bool
) -> None:
    """Verify the selected zone after a single bypass change."""
    async with _server(monkeypatch, transport) as panel:
        before, after = {**_ZONE, "Bypassed": not bypass}, {**_ZONE, "Bypassed": bypass}
        panel.replies["ZoneStatus"] = [
            [after, before],
            [before, after],
            [before, after],
        ]
        for _ in range(2):
            assert await panel.invoke(
                "set_zone_bypass_verified", zone=2, bypass=bypass
            ) == ZoneStatus.from_json(after)
        assert panel.calls == [
            _CAPS,
            "Open",
            "ZoneStatus",
            "ZoneBypass",
            "ZoneStatus",
            "Close",
            _CAPS,
            "Open",
            "ZoneStatus",
            "Close",
        ]
        sid = panel.paths[2].split("/")[-1]
        assert (
            panel.paths[2]
            == panel.paths[4]
            == f"/api/AlarmSystem/ZoneStatus/7/42/{_CODE}/2/{DEFAULT_CLIENT_ID}/0/{sid}"
        )
        assert panel.paths[8] != panel.paths[2]
        assert panel.writes == [
            {
                "DeviceId": 42,
                "DeviceTypeId": 7,
                "PanelCode": _CODE,
                "Partition": 2,
                "SessionId": sid,
                "MobileClientId": DEFAULT_CLIENT_ID,
                "Rep": 0,
                "ZoneId": 2,
                "State": bypass,
                **_ZEROS,
            }
        ]
        assert panel.writes[0]["State"] is bypass


@_BOTH
@_run
async def test_panel_wide_access(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """The account scope is panel-wide, but every request still targets partition 2."""
    device = DeviceSummary.from_json(
        {
            "DeviceId": 42,
            "DeviceTypeId": 7,
            "IsRest": True,
            "Enabled": True,
            "PartitionAccess": [{"Partition": -1, "Role": 1}],
        }
    )
    async with _server(monkeypatch, transport) as panel:
        bypassed = {**_ZONE, "Bypassed": True}
        panel.replies["ZoneStatus"] = [[bypassed, _ZONE], [_ZONE, bypassed]]
        result = await panel.invoke(
            "set_zone_bypass_verified", device=device, zone=2, bypass=True
        )
        assert result == ZoneStatus.from_json(bypassed)
        assert panel.calls == [
            _CAPS,
            "Open",
            "ZoneStatus",
            "ZoneBypass",
            "ZoneStatus",
            "Close",
        ]
        assert f"/ZoneStatus/7/42/{_CODE}/2/" in panel.paths[2]
        assert panel.paths[2] == panel.paths[4]
        assert [(w["Partition"], w["ZoneId"]) for w in panel.writes] == [(2, 2)]
        assert device.partition_access == [PartitionAccess(partition=-1, role=1)]

        panel.calls.clear()
        panel.replies[_READ] = [[_AWAY, _OFF], [_OFF, _AWAY]]
        assert await panel.invoke(
            device=device, mode="away"
        ) == PartitionStatus.from_json(_AWAY)
        assert panel.calls == [_CAPS, "Open", _READ, "AwayArm", _READ, "Close"]
        assert panel.writes[-1]["Partition"] == 2


@_BOTH
@_run
async def test_partition_scope_limits(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Neither an unrelated row nor a wildcard can override target checks."""
    async with _server(monkeypatch, transport) as panel:
        for number in (-2, 0, 1):
            restricted = replace(_DEVICE, partition_access=[PartitionAccess(number, 1)])
            with pytest.raises(CommandRejectedError):
                await panel.invoke(
                    "set_zone_bypass_verified", device=restricted, zone=2, bypass=True
                )
        assert not panel.calls
        device = replace(_DEVICE, partition_access=[PartitionAccess(-1, 1)])
        for field, value in (("Partitions", 1), ("Zones", 1), ("ZoneBypass", False)):
            panel.replies[_CAPS] = [{**_CAP, field: value}]
            with pytest.raises(CommandRejectedError):
                await panel.invoke(
                    "set_zone_bypass_verified", device=device, zone=2, bypass=True
                )
        assert panel.calls == [_CAPS] * 3
        assert not panel.writes


@pytest.mark.parametrize("number", [True, -1.0, -1.5, 1.9, "-1.0", " -1"])
def test_no_lossy_partition_access(number: object) -> None:
    """Coercion must not turn malformed data into a wildcard or numbered access."""
    with pytest.raises(ValueError):
        DeviceSummary.from_json({"PartitionAccess": [{"Partition": number, "Role": 1}]})


def test_partition_access_scope() -> None:
    """Account scope is separate from advertised bounds and panel authorization."""
    all_partitions = replace(_DEVICE, partition_access=[PartitionAccess(-1, 1)])
    restricted = DeviceSummary.from_json(
        {"PartitionAccess": [{"Partition": "2", "Role": "3"}]}
    )
    for device in (_DEVICE, restricted, all_partitions):
        assert not device.has_partition_access(-1)
        assert not device.has_partition_access(0)
        assert not device.has_partition_access(True)
        assert device.has_partition_access(2)
    assert not restricted.has_partition_access(1)
    assert all_partitions.has_partition_access(1)
    assert all_partitions.has_partition_access(8)


@_BOTH
@_run
async def test_validate_before_open(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Reject unsupported operations and bad arguments before Open."""
    async with _server(monkeypatch, transport) as panel:
        for change in (
            {"enabled": False},
            {"is_rest": False},
            {"is_rest": None},
            {"partition_access": [PartitionAccess(partition=1, role=1)]},
        ):
            with pytest.raises(CommandRejectedError):
                await panel.invoke(device=replace(_DEVICE, **change), mode="disarm")
        for kwargs in (
            {"mode": "panic"},
            {"mode": "stay", "stay_id": True},
            {"mode": "away", "stay_id": 2},
            {"mode": "sleep", "code": "1/2"},
        ):
            with pytest.raises(ValueError):
                await panel.invoke(**kwargs)
        with pytest.raises(ValueError):
            await panel.invoke("set_zone_bypass_verified", zone=1, bypass="false")
        assert not panel.calls
        for name, value in (
            ("DeviceTypeId", 9),
            ("Partitions", 1),
            ("HasPanel", False),
            ("RestApi", False),
            ("PartitionAllStatus", False),
            ("StayArm", False),
            ("StayArms", 1),
        ):
            panel.replies[_CAPS] = [{**_CAP, name: value}]
            with pytest.raises(CommandRejectedError):
                await panel.invoke(mode="stay", stay_id=2)
        for name in ("ZoneStatus", "ZoneBypass", "Zones"):
            panel.replies[_CAPS] = [{**_CAP, name: 0}]
            with pytest.raises(CommandRejectedError):
                await panel.invoke("set_zone_bypass_verified", zone=2, bypass=True)
        for data in (
            {**_CAP, "Succeeded": False},
            {**_CAP, "AwayArm": "false"},
            {**_CAP, "Partitions": True},
        ):
            panel.replies[_CAPS] = [data]
            with pytest.raises(ArmMERequestError):
                await panel.invoke(mode="away")
        assert set(panel.calls) == {_CAPS}


@_BOTH
@_run
async def test_preflight_no_write(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Skip writes for requests already satisfied by the live state."""
    async with _server(monkeypatch, transport) as panel:
        panel.replies[_READ] = [[_OFF, _AWAY]]
        assert await panel.invoke(mode="away") == PartitionStatus.from_json(_AWAY)
        assert await panel.invoke(mode="disarm") == PartitionStatus.from_json(_OFF)
        for name in ("SleepArmed", "StayArmed1", "StayArmed2"):
            panel.replies[_READ] = [
                [_OFF, {k: v for k, v in _OFF.items() if k != name}]
            ]
            with pytest.raises(ArmMERequestError):
                await panel.invoke(mode="disarm")
        for name in ("Alarmed", "ExitDelay", "ResetRequired", "StayArmed2"):
            panel.replies[_READ] = [[_OFF, {**_OFF, name: True}]]
            with pytest.raises(CommandRejectedError):
                await panel.invoke(mode="away")
        for bad in (
            [_OFF],
            [_OFF, None],
            {"Succeeded": False},
            [_AWAY, {**_OFF, "AwayArmed": "false"}],
        ):
            panel.replies[_READ] = [bad]
            with pytest.raises(ArmMERequestError):
                await panel.invoke(mode="away")
        assert not panel.writes
        assert panel.calls.count("Open") == panel.calls.count("Close")


@_BOTH
@_run
async def test_no_replay_or_secret_echo(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Never repeat a failed command or expose its panel code."""
    async with _server(monkeypatch, transport) as panel:
        for reply, error in (
            ({"Succeeded": False, "Message": _CODE}, CommandRejectedError),
            ({"Succeeded": 0}, CommandRejectedError),
            ({"Succeeded": "false"}, CommandUnconfirmedError),
            ({}, CommandUnconfirmedError),
            (web.Response(text=_CODE), CommandUnconfirmedError),
            (web.Response(status=401, text=_CODE), ArmMEAuthError),
            (
                web.Response(
                    status=307, headers={"Location": "/api/AlarmSystem/Replay"}
                ),
                CommandUnconfirmedError,
            ),
            (web.Response(status=503, text=_CODE), CommandUnconfirmedError),
        ):
            panel.calls.clear()
            panel.replies["AwayArm"] = [reply]
            with pytest.raises(error) as raised:
                await panel.invoke(mode="away")
            assert _CODE not in "".join(traceback.format_exception(raised.value))
            assert panel.calls == [_CAPS, "Open", _READ, "AwayArm", "Close"]


@_BOTH
@_run
async def test_ack_is_not_proof(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Require the requested state as well as a command acknowledgement."""
    async with _server(monkeypatch, transport) as panel:
        for state in (
            _OFF,
            {**_AWAY, "ExitDelay": True},
            {**_AWAY, "ArmFail": True},
            {**_AWAY, "SleepArmed": True},
            {**_AWAY, "Alarmed": True},
        ):
            panel.calls.clear()
            panel.replies[_READ] = [[_OFF, _OFF], *([_AWAY, state] for _ in range(3))]
            with pytest.raises(CommandUnconfirmedError):
                await panel.invoke(mode="away")
            assert panel.calls == [
                _CAPS,
                "Open",
                _READ,
                "AwayArm",
                _READ,
                _READ,
                _READ,
                "Close",
            ]
        panel.replies[_READ] = [
            [_OFF, _AWAY],
            [_OFF, {"AwayArmed": False, "Alarmed": False}],
        ]
        with pytest.raises(CommandUnconfirmedError):
            await panel.invoke(mode="disarm")
        panel.replies["ZoneStatus"] = [[_ZONE, _ZONE], [_ZONE]]
        with pytest.raises(CommandUnconfirmedError):
            await panel.invoke("set_zone_bypass_verified", zone=2, bypass=True)
        assert panel.calls.count("ZoneBypass") == panel.calls.count("Disarm") == 1


@_BOTH
@_run
async def test_validate_session_and_target(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Validate the session inputs and target before using the panel."""
    async with _server(monkeypatch, transport) as panel:
        if isinstance(panel.sdk, AsyncArmMEClient):
            assert (await panel.sdk.get_device_capability(42)).stay_arms == 2
        with pytest.raises(ValueError):
            await panel.invoke(device=replace(_DEVICE, device_id=0), mode="away")
        for reply, error in (
            (web.Response(status=401), ArmMEAuthError),
            ({"Succeeded": False}, ArmMERequestError),
        ):
            panel.replies["Open"] = [reply]
            with pytest.raises(error):
                await panel.invoke(mode="away")
        assert panel.calls.count("Open") == 2
        assert "Close" not in panel.calls and "Token" not in panel.calls
        for row in ({"Partition": 1}, {"StayArmed3": None}, {"SleepArmed": None}):
            panel.replies[_READ] = [[_OFF, {**_OFF, **row}]]
            with pytest.raises(ArmMERequestError):
                await panel.invoke(mode="away")
        for zone in ({"ZoneId": 1}, {"Bypassed": "false"}):
            panel.replies["ZoneStatus"] = [[_ZONE, {**_ZONE, **zone}]]
            with pytest.raises(ArmMERequestError):
                await panel.invoke("set_zone_bypass_verified", zone=2, bypass=True)
        assert panel.calls.count("Close") == 5
        assert not panel.writes


@_BOTH
@pytest.mark.parametrize("step", ["Open", "Close"])
@_run
async def test_uncertain_session_blocks_reopen(
    monkeypatch: pytest.MonkeyPatch, transport: str, step: str
) -> None:
    """Keep a device with an uncertain session blocked on subsequent calls."""
    async with _server(monkeypatch, transport) as panel:
        panel.replies[step] = [{"Succeeded": "true"}]
        panel.replies[_READ] = [[_OFF, _OFF], [_OFF, _AWAY]]
        with pytest.raises(PanelSessionError):
            await panel.invoke(mode="away")
        with pytest.raises(PanelSessionError):
            await panel.invoke(mode="away")
        with pytest.raises(PanelSessionError):
            await panel.invoke("read_snapshot")
        assert panel.calls.count("Open") == 1
        assert (
            panel.calls.count("Close")
            == panel.calls.count("AwayArm")
            == int(step == "Close")
        )


@pytest.mark.parametrize("operation", ["poll", "arm", "bypass"])
@_run
async def test_cancelled_open_preserves_refusal(
    monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    """A settled refusal belongs to this cancellation, not the next transaction."""
    async with _server(monkeypatch, "async") as panel:
        assert isinstance(panel.sdk, AsyncArmMEClient)
        panel.block = "Open"
        panel.replies["Open"] = [{"Succeeded": False, "Message": _CODE}]
        async with asyncio.timeout(3):
            if operation == "poll":
                call = panel.invoke("read_snapshot")
            elif operation == "arm":
                call = panel.invoke(mode="away")
            else:
                call = panel.invoke("set_zone_bypass_verified", zone=1, bypass=True)
            task = asyncio.create_task(call)
            await panel.started.wait()
            task.cancel("stop")
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
            panel.resume.set()
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await task
        assert task.cancelled()
        assert cancelled.value.args == ("stop",)
        assert isinstance(cancelled.value.__cause__, PanelOpenRejectedError)
        assert _CODE not in "".join(traceback.format_exception(cancelled.value))
        assert panel.calls == (["Open"] if operation == "poll" else [_CAPS, "Open"])
        assert not panel.writes
        assert not panel.sdk.panel_session_pending(_DEVICE.device_id)

        # A later accepted Open is still closed once, even if also cancelled.
        panel.calls.clear()
        panel.started.clear()
        panel.resume.clear()
        async with asyncio.timeout(3):
            next_task = asyncio.create_task(panel.invoke("read_snapshot", code="0033"))
            await panel.started.wait()
            next_task.cancel()
            panel.resume.set()
            with pytest.raises(asyncio.CancelledError) as later:
                await next_task
        assert later.value.__cause__ is None
        assert panel.calls == ["Open", "Close"]
        assert not panel.sdk.panel_session_pending(_DEVICE.device_id)


@pytest.mark.parametrize("stage", ["uncertain_open", "auth", "action", "close"])
@_run
async def test_cancelled_post_does_not_invent_open_refusal(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    """Do not interpret a cancelled command as a refused Open."""
    async with _server(monkeypatch, "async") as panel:
        assert isinstance(panel.sdk, AsyncArmMEClient)
        if stage == "action":
            panel.block = "AwayArm"
            panel.replies["AwayArm"] = [{"Succeeded": False}]
        elif stage == "close":
            # Refuse the write before cancelling its Close: neither refusal
            # is an Open refusal, and no post-write verification is needed.
            panel.block = "Close"
            panel.replies["AwayArm"] = [{"Succeeded": False}]
            panel.replies["Close"] = [{"Succeeded": False}]
        else:
            panel.block = "Open"
            panel.replies["Open"] = [
                web.Response(status=401 if stage == "auth" else 503)
            ]
        async with asyncio.timeout(3):
            task = asyncio.create_task(panel.invoke(mode="away"))
            await panel.started.wait()
            task.cancel()
            await asyncio.sleep(0)
            panel.resume.set()
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await task
        assert cancelled.value.__cause__ is None
        assert panel.sdk.panel_session_pending(_DEVICE.device_id) == (
            stage in ("uncertain_open", "close")
        )
        expected = [_CAPS, "Open"]
        if stage in ("action", "close"):
            expected.extend([_READ, "AwayArm", "Close"])
        assert panel.calls == expected


@_run
async def test_cancellation_waits_for_command_before_close_and_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Settle a cancelled command before Close and the next poll."""
    async with _server(monkeypatch, "async") as panel:
        panel.block = "SleepArm"
        task = asyncio.create_task(panel.invoke(mode="sleep"))
        await asyncio.wait_for(panel.started.wait(), timeout=2)
        task.cancel()
        poll = asyncio.create_task(panel.invoke("read_snapshot"))
        await asyncio.sleep(0)
        assert panel.calls[-1] == "SleepArm"
        panel.resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await poll
        assert panel.calls == [
            _CAPS,
            "Open",
            _READ,
            "SleepArm",
            "Close",
            "Open",
            _READ,
            "ZoneStatus",
            "ComStatus",
            "Close",
        ]


@_BOTH
@pytest.mark.parametrize("step", ["Open", "Close", "ReadAndClose"])
@_run
async def test_uncertain_poll_blocks_poll_and_command(
    monkeypatch: pytest.MonkeyPatch, transport: str, step: str
) -> None:
    """Block both polling and controls after an uncertain session."""
    async with _server(monkeypatch, transport) as panel:
        if step == "Open":
            panel.replies["Open"] = [{"Succeeded": "true"}]
        else:
            panel.replies["Close"] = [{"Succeeded": False}]
        if step == "ReadAndClose":
            panel.replies[_READ] = [{"Succeeded": False}]
        with pytest.raises(PanelSessionError):
            await panel.invoke("read_snapshot")
        expected = {
            "Open": ["Open"],
            "Close": ["Open", _READ, "ZoneStatus", "ComStatus", "Close"],
            "ReadAndClose": ["Open", _READ, "Close"],
        }
        assert panel.calls == expected[step]
        with pytest.raises(PanelSessionError, match="refusing"):
            await panel.invoke("read_snapshot")
        with pytest.raises(PanelSessionError, match="refusing"):
            await panel.invoke(mode="away")
        assert panel.calls == expected[step]
        other = replace(_DEVICE, device_id=43)
        assert (await panel.invoke("read_snapshot", device=other)).device_id == 43
        assert not panel.writes


@_BOTH
@pytest.mark.parametrize("value", ["not-a-number", "inf"])
@_run
async def test_open_ack_precedes_metadata_parsing(
    monkeypatch: pytest.MonkeyPatch, transport: str, value: str
) -> None:
    """Close a confirmed session even if parsing its metadata fails."""
    async with _server(monkeypatch, transport) as panel:
        panel.replies["Open"] = [{"Succeeded": 1, "SS1": value}]
        with pytest.raises(ArmMERequestError):
            await panel.invoke("read_snapshot")
        assert panel.calls == ["Open", "Close"]
        await panel.invoke("read_snapshot")
        assert panel.calls[2:] == ["Open", _READ, "ZoneStatus", "ComStatus", "Close"]


@_BOTH
@_run
async def test_open_rejection_is_distinct_from_write_refusal(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """A credential prompt must not be triggered by refusal of the action itself."""
    async with _server(monkeypatch, transport) as panel:
        for method, kwargs, calls in (
            ("read_snapshot", {}, ["Open"]),
            ("set_partition_mode", {"mode": "away"}, [_CAPS, "Open"]),
            ("set_zone_bypass_verified", {"zone": 1, "bypass": True}, [_CAPS, "Open"]),
        ):
            panel.calls.clear()
            panel.replies["Open"] = [{"Succeeded": False, "Message": _CODE}]
            with pytest.raises(CommandRejectedError) as rejected:
                await panel.invoke(method, **kwargs)
            assert panel.calls == calls
            assert not panel.writes
            assert _CODE not in "".join(traceback.format_exception(rejected.value))
            assert isinstance(rejected.value, PanelOpenRejectedError)

        panel.calls.clear()
        panel.replies["AwayArm"] = [{"Succeeded": False, "Message": _CODE}]
        with pytest.raises(CommandRejectedError) as refused:
            await panel.invoke(mode="away")
        assert not isinstance(refused.value, PanelOpenRejectedError)
        assert panel.calls == [_CAPS, "Open", _READ, "AwayArm", "Close"]
        assert len(panel.writes) == 1


@_BOTH
@_run
async def test_refused_session_does_not_require_cleanup_or_block_next_poll(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Skip Close after a refused Open and allow a later independent poll."""
    async with _server(monkeypatch, transport) as panel:
        panel.replies["Open"] = [{"Succeeded": 0}, web.Response(status=401)]
        with pytest.raises(CommandRejectedError):
            await panel.invoke("read_snapshot")
        with pytest.raises(ArmMEAuthError):
            await panel.invoke("read_snapshot")
        await panel.invoke("read_snapshot")
        assert panel.calls == [
            "Open",
            "Open",
            "Open",
            _READ,
            "ZoneStatus",
            "ComStatus",
            "Close",
        ]


@_BOTH
@_run
async def test_partial_snapshot_and_recovery(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Represent a missing partition as unavailable until a complete report."""
    async with _server(monkeypatch, transport) as panel:
        panel.replies[_READ] = [[], [_AWAY], [_AWAY, {**_OFF, "StayArmed2": True}]]
        for _ in range(2):
            partial = await panel.invoke("read_snapshot")
            assert not partial.partition_available
            assert partial.selected_partition is None
            assert partial.alarm_state is AlarmState.UNKNOWN
            assert len(partial.zones) == 2
        complete = await panel.invoke("read_snapshot")
        assert complete.partition_available
        assert complete.selected_partition is complete.partitions[1]
        assert complete.alarm_state is AlarmState.ARMED_STAY
        assert complete.selected_partition.active_stay_profiles == {2}
        assert panel.calls == ["Open", _READ, "ZoneStatus", "ComStatus", "Close"] * 3


@_BOTH
@_run
async def test_mismatched_partition_number_fails_closed(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Reject a status row that identifies another partition."""
    async with _server(monkeypatch, transport) as panel:
        panel.replies[_READ] = [[{**_AWAY, "Partition": 2}, {**_OFF, "Partition": 1}]]
        with pytest.raises(ArmMERequestError, match="partition ordering"):
            await panel.invoke("read_snapshot")
        assert panel.calls == ["Open", _READ, "Close"]


@_BOTH
@_run
async def test_conflicting_or_failed_preflight_does_not_send_disarm(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Do not disarm on a conflicting or failed initial reading."""
    async with _server(monkeypatch, transport) as panel:
        for flags in ({"AwayArmed": True, "StayArmed2": True}, {"ArmFail": True}):
            panel.replies[_READ] = [[_OFF, {**_OFF, **flags}]]
            with pytest.raises(CommandRejectedError):
                await panel.invoke(mode="disarm")
        assert not panel.writes
        assert panel.calls.count("Close") == 2


@_BOTH
@_run
async def test_alarm_still_active_after_disarm_is_not_success(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Do not confirm disarm while the alarm remains active."""
    async with _server(monkeypatch, transport) as panel:
        panel.replies[_READ] = [
            [_OFF, _AWAY],
            *([_OFF, {**_OFF, "PanicAlarmed": True}] for _ in range(3)),
        ]
        with pytest.raises(CommandUnconfirmedError):
            await panel.invoke(mode="disarm")
        assert panel.calls.count("Disarm") == 1
        assert panel.calls[-1] == "Close"


@_BOTH
@_run
async def test_failed_partition_row_cannot_be_disarmed(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Never disarm using a failed partition report."""
    async with _server(monkeypatch, transport) as panel:
        panel.replies[_READ] = [[_AWAY, {**_OFF, "Succeeded": False}]]
        with pytest.raises(ArmMERequestError, match="Partition status not confirmed"):
            await panel.invoke("read_snapshot")
        assert panel.calls == ["Open", _READ, "Close"]


_SINGLE = "PartitionStatus"
_SINGLE_CAP = {
    **_CAP,
    "PartitionStatus": True,
    "PartitionAllStatus": False,
    "StayArms": 1,
    "SleepArm": False,
    "StatusDelay": 4,
}
_READY = {
    "Partition": 2,
    "AwayArmed": False,
    "StayArmed1": False,
    "Alarmed": False,
    "NotReadyStatus": False,
    "ExitDelay": False,
    "ArmFail": False,
    "ResetRequired": False,
}
_STAY = {**_READY, "StayArmed1": True}
_EXITING = {**_STAY, "ExitDelay": True}


def _single_stay(panel: _Panel, *reports: object) -> None:
    panel.replies[_CAPS] = [_SINGLE_CAP]
    panel.replies[_SINGLE] = list(reports)


@_BOTH
@_run
async def test_single_stay_verified(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """One POST to partition 2; read beyond the ordinary two-second window."""
    monkeypatch.setattr(_controls, "_EXIT_SECONDS", 0.001)
    monkeypatch.setattr(_controls, "_PENDING_SECONDS", 0.001)
    async with _server(monkeypatch, transport) as panel:
        _single_stay(panel, _READY, _READY, _EXITING, _EXITING, _STAY)
        result = await panel.invoke(mode="stay", allow_single_stay=True)
        assert result == PartitionStatus.from_json(_STAY)
        assert panel.calls == [
            _CAPS,
            "Open",
            _SINGLE,
            "StayArm",
            *([_SINGLE] * 4),
            "Close",
        ]
        sid = panel.paths[2].split("/")[-1]
        UUID(sid)
        path = f"/api/AlarmSystem/PartitionStatus/7/42/{_CODE}/2/{DEFAULT_CLIENT_ID}/0/{sid}"
        assert panel.paths.count(path) == 5
        assert panel.writes == [
            {
                "DeviceId": 42,
                "DeviceTypeId": 7,
                "PanelCode": _CODE,
                "Partition": 2,
                "SessionId": sid,
                "MobileClientId": DEFAULT_CLIENT_ID,
                "Rep": 0,
                "StayId": 1,
            }
        ]


def test_single_stay_cadence() -> None:
    """Only a validated exit delay changes the next wait, with a hard read limit."""
    command = _controls.PartitionCommand(2, "stay", allow_single_stay=True)
    cap = client.DeviceCapability.from_json(_SINGLE_CAP)
    checks = _controls.Verification(command, cap)
    delays = checks.delays(_controls.READ_DELAYS)
    assert next(delays) == 0
    for report, wait in ((_READY, 1), (_EXITING, 5), (_EXITING, 5), (_READY, 1)):
        assert checks.observe(report) is None
        assert next(delays) == wait
    assert list(delays) == []


@_BOTH
@_run
async def test_single_stay_already_armed(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """A validated matching object requires no command even without a number."""
    async with _server(monkeypatch, transport) as panel:
        _single_stay(
            panel, {key: value for key, value in _STAY.items() if key != "Partition"}
        )
        result = await panel.invoke(mode="stay", allow_single_stay=True)
        assert result.alarm_state == AlarmState.ARMED_STAY
        assert panel.calls == [_CAPS, "Open", _SINGLE, "Close"]
        assert not panel.writes


@_BOTH
@_run
async def test_single_stay_scope(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """No inferred Stay permission, automatic fallback or other single-route actions."""
    async with _server(monkeypatch, transport) as panel:
        for mode, profile, opt in (
            ("away", 1, True),
            ("disarm", 1, True),
            ("sleep", 1, True),
            ("stay", 2, True),
            ("stay", 1, 1),
        ):
            with pytest.raises(ValueError):
                await panel.invoke(mode=mode, stay_id=profile, allow_single_stay=opt)
        denied = replace(_DEVICE, partition_access=[PartitionAccess(1, 1)])
        with pytest.raises(CommandRejectedError):
            await panel.invoke(mode="stay", device=denied, allow_single_stay=True)
        assert not panel.calls
        for mode in ("stay", "disarm", "sleep", "away"):
            _single_stay(panel)
            with pytest.raises(CommandRejectedError):
                await panel.invoke(mode=mode)
        caps = [
            {k: v for k, v in _SINGLE_CAP.items() if k != "StayArm"},
            {**_SINGLE_CAP, "StayArm": False},
            {**_SINGLE_CAP, "StayArms": 0},
            {**_SINGLE_CAP, "PartitionStatus": False},
            {**_SINGLE_CAP, "Partitions": 1},
            {**_SINGLE_CAP, "DeviceTypeId": 4},
            {**_SINGLE_CAP, "RestApi": False},
            {**_SINGLE_CAP, "HasPanel": False},
        ]
        for cap in caps:
            panel.replies[_CAPS] = [cap]
            with pytest.raises(CommandRejectedError):
                await panel.invoke(mode="stay", allow_single_stay=True)
        assert panel.calls == [_CAPS] * (4 + len(caps))
        assert not panel.writes


@_BOTH
@_run
async def test_single_stay_prefers_bulk(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Opt-in never probes the single route after a failed bulk read."""
    async with _server(monkeypatch, transport) as panel:
        panel.replies[_CAPS] = [{**_CAP, "PartitionStatus": True}]
        panel.replies[_READ] = [web.Response(status=404)]
        with pytest.raises(ArmMERequestError):
            await panel.invoke(mode="stay", allow_single_stay=True)
        assert panel.calls == [_CAPS, "Open", _READ, "Close"]
        assert not panel.writes


_BAD_SINGLE: list[object] = [
    [_READY],
    {},
    {**_READY, "Partition": 1},
    {**_READY, "Partition": True},
    {**_READY, "Succeeded": False},
    {**_READY, "Succeeded": 1},
    {**_READY, "StayArmed1": "false"},
    {**_READY, "NotReadyStatus": True},
    {**_READY, "AwayArmed": True},
    {**_READY, "ExitDelay": True},
    {**_READY, "ArmFail": True},
    {**_READY, "ResetRequired": True},
    {**_READY, "Alarmed": True},
    {**_READY, "PanicAlarmed": True},
    {**_READY, "StayArmed2": True},
    {**_READY, "SleepArmed": True},
    {**_STAY, "AwayArmed": True},
    {**_STAY, "StayArmed2": True},
    {**_STAY, "StayArmed3": False, "StayArmed1": False},
    *(
        {k: v for k, v in _READY.items() if k != key}
        for key in _READY
        if key != "Partition"
    ),
]


@_BOTH
@pytest.mark.parametrize("report", _BAD_SINGLE)
@_run
async def test_single_stay_unsafe_preflight(
    monkeypatch: pytest.MonkeyPatch, transport: str, report: object
) -> None:
    """Never send Stay on a mismatched, incomplete or unsafe preflight."""
    async with _server(monkeypatch, transport) as panel:
        _single_stay(panel, report)
        with pytest.raises(ArmMERequestError):
            await panel.invoke(mode="stay", allow_single_stay=True)
        assert not panel.writes
        assert panel.calls == [_CAPS, "Open", _SINGLE, "Close"]


@_BOTH
@pytest.mark.parametrize(
    "report",
    [
        {**_STAY, "Alarmed": True},
        {**_STAY, "ArmFail": True},
        {**_STAY, "ResetRequired": True},
        {**_STAY, "NotReadyStatus": None},
        {**_STAY, "ExitDelay": None},
        {**_STAY, "Partition": 1},
        {**_STAY, "StayArmed2": True},
        {**_STAY, "AwayArmed": True},
        {**_STAY, "Succeeded": False},
        {"Succeeded": True},
        [_STAY],
    ],
)
@_run
async def test_single_stay_unconfirmed(
    monkeypatch: pytest.MonkeyPatch, transport: str, report: object
) -> None:
    """A bad read-back stops verification even if a later row might match."""
    async with _server(monkeypatch, transport) as panel:
        _single_stay(panel, _READY, report, _STAY)
        with pytest.raises(CommandUnconfirmedError):
            await panel.invoke(mode="stay", allow_single_stay=True)
        assert panel.calls == [_CAPS, "Open", _SINGLE, "StayArm", _SINGLE, "Close"]
        assert len(panel.writes) == 1


@_BOTH
@_run
async def test_single_stay_pending_limit(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """A Stay flag during exit delay is not success, even after repeated reads."""
    monkeypatch.setattr(_controls, "_EXIT_SECONDS", 0.001)
    async with _server(monkeypatch, transport) as panel:
        _single_stay(panel, _READY, *([_EXITING] * 5), _STAY)
        with pytest.raises(CommandUnconfirmedError):
            await panel.invoke(mode="stay", allow_single_stay=True)
        assert panel.calls == [
            _CAPS,
            "Open",
            _SINGLE,
            "StayArm",
            *([_SINGLE] * 5),
            "Close",
        ]
        assert len(panel.writes) == 1


@_BOTH
@pytest.mark.parametrize("failure", ["preflight", "command", "readback"])
@_run
async def test_single_stay_no_replay(
    monkeypatch: pytest.MonkeyPatch, transport: str, failure: str
) -> None:
    """Do not repeat a code-bearing request on a rejected credential."""
    async with _server(monkeypatch, transport) as panel:
        denied = web.Response(status=401, text=_CODE)
        _single_stay(
            panel,
            denied if failure == "preflight" else _READY,
            denied if failure == "readback" else _STAY,
        )
        if failure == "command":
            panel.replies["StayArm"] = [denied]
        with pytest.raises((ArmMERequestError, ArmMEAuthError)) as err:
            await panel.invoke(mode="stay", allow_single_stay=True)
        assert _CODE not in "".join(traceback.format_exception(err.value))
        if failure == "readback":
            assert isinstance(err.value, CommandUnconfirmedError)
        assert "Token" not in panel.calls
        assert panel.calls.count(_SINGLE) == (2 if failure == "readback" else 1)
        assert len(panel.writes) == (0 if failure == "preflight" else 1)
        assert panel.calls[-1] == "Close"


@_BOTH
@_run
async def test_single_stay_close_guard(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """A confirmed observation never overrides an uncertain Close."""
    async with _server(monkeypatch, transport) as panel:
        _single_stay(panel, _READY, _STAY)
        panel.replies["Close"] = [{"Succeeded": False}]
        with pytest.raises(PanelSessionError):
            await panel.invoke(mode="stay", allow_single_stay=True)
        with pytest.raises(PanelSessionError):
            await panel.invoke(mode="stay", allow_single_stay=True)
        assert panel.calls == [_CAPS, "Open", _SINGLE, "StayArm", _SINGLE, "Close"]


@_run
async def test_single_stay_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let an in-flight write settle before Close, then propagate cancellation."""
    async with _server(monkeypatch, "async") as panel, asyncio.timeout(5):
        _single_stay(panel, _READY, _STAY)
        panel.block = "StayArm"
        task = asyncio.create_task(panel.invoke(mode="stay", allow_single_stay=True))
        await panel.started.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert "Close" not in panel.calls
        panel.resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert panel.calls == [_CAPS, "Open", _SINGLE, "StayArm", "Close"]


@_BOTH
@_run
async def test_single_requires_other_modes(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Stay 1 does not relax visibility of other supported profiles or sleep."""
    async with _server(monkeypatch, transport) as panel:
        for changes in ({"StayArms": 2}, {"SleepArm": True}):
            panel.replies[_CAPS] = [{**_SINGLE_CAP, **changes}]
            panel.replies[_SINGLE] = [_READY]
            with pytest.raises(ArmMERequestError):
                await panel.invoke(mode="stay", allow_single_stay=True)
        assert not panel.writes
        assert panel.calls.count("Close") == 2


@_BOTH
@_run
async def test_single_unreadable_confirmation(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """An unreadable JSON response after a write is an uncertain outcome."""
    async with _server(monkeypatch, transport) as panel:
        _single_stay(panel, _READY, web.Response(text="[" * 2000 + "]" * 2000))
        with pytest.raises(CommandUnconfirmedError):
            await panel.invoke(mode="stay", allow_single_stay=True)
        assert panel.calls == [_CAPS, "Open", _SINGLE, "StayArm", _SINGLE, "Close"]


@_BOTH
@pytest.mark.parametrize(
    ("mode", "flag", "profile", "endpoint"),
    [
        ("away", "AwayArmed", 1, "AwayArm"),
        ("sleep", "SleepArmed", 1, "SleepArm"),
        ("stay", "StayArmed2", 2, "StayArm"),
    ],
)
@_run
async def test_individual_arming(
    monkeypatch: pytest.MonkeyPatch,
    transport: str,
    mode: str,
    flag: str,
    profile: int,
    endpoint: str,
) -> None:
    """An explicit arm opt-in verifies the selected mode on the same target."""
    async with _server(monkeypatch, transport) as panel:
        ready = {**_READY, "StayArmed2": False, "SleepArmed": False}
        panel.replies[_CAPS] = [
            {**_SINGLE_CAP, "AwayArm": True, "StayArms": 2, "SleepArm": True}
        ]
        panel.replies[_SINGLE] = [ready, {**ready, flag: True}]
        result = await panel.invoke(mode=mode, stay_id=profile, allow_single_arm=True)
        assert result == PartitionStatus.from_json({**ready, flag: True})
        assert panel.calls == [_CAPS, "Open", _SINGLE, endpoint, _SINGLE, "Close"]
        assert len(panel.writes) == 1 and panel.writes[0]["Partition"] == 2
        assert panel.writes[0].get("StayId") == (2 if mode == "stay" else None)


@_BOTH
@_run
async def test_individual_arm_boundaries(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """No disarm, no ambiguous opt-in and no arm over a conflicting mode."""
    async with _server(monkeypatch, transport) as panel:
        with pytest.raises(ValueError):
            await panel.invoke(mode="disarm", allow_single_arm=True)
        with pytest.raises(ValueError):
            await panel.invoke(
                mode="stay", allow_single_arm=True, allow_single_stay=True
            )
        assert not panel.calls
        _single_stay(panel, _STAY)
        with pytest.raises(CommandRejectedError):
            await panel.invoke(mode="away", allow_single_arm=True)
        assert not panel.writes
