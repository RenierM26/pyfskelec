"""Exercise the read-only watcher with a real client and canned HTTP replies."""

from __future__ import annotations

from collections.abc import Iterator
from io import BytesIO
import json
from threading import Event
import traceback
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
import requests

from pyfskelec import (
    ArmMEAuthError,
    ArmMEClient,
    ArmMERequestError,
    DeviceCapability,
    DeviceSummary,
)

_DEVICE = DeviceSummary.from_json({"DeviceId": 2, "DeviceTypeId": 1})
_CODE = "fixture-panel-code"
_VOLTAGE = 12.7
_OPEN = "/api/DeviceConnection/Open"
_CLOSE = "/api/DeviceConnection/Close"
_PARTITIONS = "/api/AlarmSystem/PartitionStatusAll/"
_ZONES = "/api/AlarmSystem/ZoneStatus/"
_COMM = "/api/AlarmSystem/ComStatus/"


class _StopAfterWaits(Event):
    """Record the delay without sleeping and stop the iterator at the limit."""

    def __init__(self, count: int) -> None:
        super().__init__()
        self.count = count
        self.delays: list[float | None] = []

    def wait(self, timeout: float | None = None) -> bool:
        self.delays.append(timeout)
        if len(self.delays) >= self.count:
            self.set()
        return self.is_set()


def _response(payload: object) -> requests.Response:
    response = requests.Response()
    response.status_code = 200
    response.encoding = "utf-8"
    response.raw = BytesIO(json.dumps(payload).encode())
    return response


def _sample(*, active: bool = False) -> list[requests.Response]:
    return [
        _response({"Succeeded": True}),
        _response([{"AwayArmed": False, "Alarmed": True}]),
        _response([{"IsActive": active, "Bypassed": False}]),
        _response({"Inputs": [True], "Outputs": [False], "SystemVoltage": _VOLTAGE}),
        _response({"Succeeded": True}),
    ]


@pytest.fixture
def authorized(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[ArmMEClient, Mock]]:
    """Intercept all requests, including login, before any network I/O."""
    with requests.Session() as session:
        request = Mock(side_effect=[_response({"access_token": "fixture-token"})])
        monkeypatch.setattr(session, "request", request)
        client = ArmMEClient(
            base_url="https://example.invalid",
            client_id="fixture",
            client_secret="unused",
            session=session,
        )
        client.login_password("fixture-user", "unused")
        request.reset_mock()
        yield client, request


def _calls(request: Mock) -> list[tuple[str, str]]:
    return [
        (call.args[0], urlsplit(call.args[1]).path) for call in request.call_args_list
    ]


def test_read_snapshot_uses_one_session_for_ordered_complete_status(
    authorized: tuple[ArmMEClient, Mock],
) -> None:
    """Read all requested status sections in order within one session."""
    client, request = authorized
    request.side_effect = _sample(active=True)

    snapshot = client.read_snapshot(_DEVICE, _CODE, partition=2)

    assert (snapshot.device_id, snapshot.partition) == (2, 2)
    assert snapshot.partitions[0].alarmed
    assert isinstance(snapshot.partitions, tuple)
    assert snapshot.zones[0].is_active
    assert isinstance(snapshot.zones, tuple)
    assert snapshot.communicator.system_voltage == _VOLTAGE
    calls = _calls(request)
    session_id = calls[1][1].rsplit("/", 1)[1]
    assert session_id
    assert calls == [
        ("POST", _OPEN),
        ("GET", f"{_PARTITIONS}1/2/{_CODE}/fixture/0/{session_id}"),
        ("GET", f"{_ZONES}1/2/{_CODE}/2/fixture/0/{session_id}"),
        ("GET", f"{_COMM}1/2/fixture/0/{session_id}"),
        ("POST", _CLOSE),
    ]


@pytest.mark.parametrize(
    "failed_read", [1, 2, 3], ids=["partitions", "zones", "communicator"]
)
def test_read_snapshot_rejects_failed_sections_and_closes(
    authorized: tuple[ArmMEClient, Mock], failed_read: int
) -> None:
    """Close the session if any required snapshot section fails."""
    client, request = authorized
    responses = _sample()
    request.side_effect = [
        *responses[:failed_read],
        _response({"Succeeded": False, "Message": _CODE}),
        responses[-1],
    ]

    with pytest.raises(ArmMERequestError) as exc:
        client.read_snapshot(_DEVICE, _CODE)

    assert _CODE not in "".join(traceback.format_exception(exc.value))
    assert request.call_count == failed_read + 2
    assert _calls(request)[-1] == ("POST", _CLOSE)


def test_watch_deduplicates_state_and_unavailability_then_reports_recovery(
    authorized: tuple[ArmMEClient, Mock],
) -> None:
    """Suppress repeated states and outages but report the first recovery."""
    client, request = authorized
    failed = [
        _response({"Succeeded": True}),
        _response({"Succeeded": False}),
        _response({"Succeeded": True}),
    ]
    request.side_effect = [
        *_sample(),
        *_sample(),
        *_sample(active=True),
        *failed,
        *[
            _response({"Succeeded": True}),
            requests.Timeout("fixture-only timeout"),
            _response({"Succeeded": True}),
        ],
        *[
            _response({"Succeeded": True}),
            _response([None]),
            _response({"Succeeded": True}),
        ],
        *_sample(active=True),
        *_sample(active=True),
    ]
    stop = _StopAfterWaits(8)

    updates = list(
        client.watch_panel(_DEVICE, _CODE, interval=2, max_backoff=5, stop_event=stop)
    )

    assert [update.available for update in updates] == [True, True, False, True]
    assert updates[0].snapshot is not None
    assert updates[1].snapshot is not None
    assert not updates[0].snapshot.zones[0].is_active
    assert updates[1].snapshot.zones[0].is_active
    assert updates[2].snapshot is None
    assert updates[3].snapshot == updates[1].snapshot
    assert stop.delays == [2, 2, 2, 2, 4, 5, 2, 2]
    assert _calls(request).count(("POST", _OPEN)) == 8
    assert _calls(request).count(("POST", _CLOSE)) == 8


def test_watch_reports_unavailable_before_the_first_good_sample(
    authorized: tuple[ArmMEClient, Mock],
) -> None:
    """Report an outage even before the first successful reading."""
    client, request = authorized
    request.side_effect = [
        _response({"Succeeded": True}),
        _response({"Succeeded": False}),
        _response({"Succeeded": True}),
        *_sample(),
    ]
    updates = list(client.watch_panel(_DEVICE, _CODE, stop_event=_StopAfterWaits(2)))

    assert [update.available for update in updates] == [False, True]
    assert updates[0].snapshot is None


def test_watch_does_not_share_mutable_sample_data_with_its_comparison_state(
    authorized: tuple[ArmMEClient, Mock],
) -> None:
    """Keep caller mutations out of the watcher's comparison baseline."""
    client, request = authorized
    request.side_effect = [*_sample(), *_sample()]
    watcher = client.watch_panel(_DEVICE, _CODE, stop_event=_StopAfterWaits(2))

    first = next(watcher)
    assert first.snapshot is not None
    first.snapshot.communicator.inputs.append(False)

    assert list(watcher) == []


@pytest.mark.parametrize("fail_read", [False, True])
def test_watch_propagates_unconfirmed_close_without_a_retry(
    authorized: tuple[ArmMEClient, Mock], fail_read: bool
) -> None:
    """Stop watching after an unconfirmed Close instead of retrying."""
    client, request = authorized
    rejected_close = _response({"Succeeded": False, "Message": _CODE})
    request.side_effect = (
        [
            _response({"Succeeded": True}),
            _response({"Succeeded": False}),
            rejected_close,
        ]
        if fail_read
        else [*_sample()[:-1], rejected_close]
    )
    stop = _StopAfterWaits(2)

    with pytest.raises(ArmMERequestError, match=r"Close.*not confirmed") as exc:
        next(client.watch_panel(_DEVICE, _CODE, stop_event=stop))

    assert _CODE not in "".join(traceback.format_exception(exc.value))
    assert _calls(request).count(("POST", _OPEN)) == 1
    assert _calls(request)[-1] == ("POST", _CLOSE)
    assert stop.delays == []


def test_watch_does_not_repeat_an_unconfirmed_open(
    authorized: tuple[ArmMEClient, Mock],
) -> None:
    """Never repeat an Open whose outcome is unknown."""
    client, request = authorized
    request.side_effect = [_response({"Succeeded": False})]

    with pytest.raises(ArmMERequestError, match=r"Open.*not confirmed"):
        next(client.watch_panel(_DEVICE, _CODE))

    assert _calls(request) == [("POST", _OPEN)]


@pytest.mark.parametrize("persistent", [True, False])
def test_watch_status_unauthorized(
    authorized: tuple[ArmMEClient, Mock], *, persistent: bool
) -> None:
    """Refresh once, then stop on another 401 or return a valid retry."""
    client, request = authorized
    grant = {"access_token": "fixture-access", "refresh_token": "fixture-refresh"}
    request.side_effect = [_response(grant)]
    client.login_password("fixture-user", "unused")
    request.reset_mock()
    sample = _sample()
    denied = _response({"Message": _CODE})
    denied.status_code = 401
    retry = _response({"Message": _CODE})
    retry.status_code = 401
    request.side_effect = [
        sample[0],
        denied,
        _response(grant),
        *([retry, sample[-1]] if persistent else sample[1:]),
    ]
    stop = _StopAfterWaits(1)
    watcher = client.watch_panel(_DEVICE, _CODE, stop_event=stop)
    if persistent:
        with pytest.raises(ArmMEAuthError) as error:
            next(watcher)
        assert _CODE not in str(error.value)
    else:
        assert next(watcher).available
    assert not stop.delays
    calls = _calls(request)
    assert calls[0] == ("POST", _OPEN)
    assert calls[2] == ("POST", "/Token")
    assert calls[1] == calls[3]
    assert calls[-1] == ("POST", _CLOSE)
    assert len(calls) == (5 if persistent else 7)
    assert client.auth_diagnostics.refreshes == 1


def test_watch_surfaces_auth_error_without_a_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Surface authentication failure without opening a panel session."""
    with requests.Session() as session:
        request = Mock(side_effect=AssertionError("Unexpected HTTP request"))
        monkeypatch.setattr(session, "request", request)
        client = ArmMEClient(session=session)

        with pytest.raises(ArmMEAuthError, match="Not authenticated"):
            next(client.watch_panel(_DEVICE, _CODE))

        request.assert_not_called()


def test_watch_respects_early_stop(authorized: tuple[ArmMEClient, Mock]) -> None:
    """Honor a stop request before the first poll."""
    client, request = authorized
    stop = Event()
    stop.set()

    assert list(client.watch_panel(_DEVICE, _CODE, stop_event=stop)) == []
    request.assert_not_called()


@pytest.mark.parametrize(
    ("interval", "max_backoff"),
    [(0, 60), (-1, 60), (10, 5), (float("nan"), 60), (5, float("inf"))],
)
def test_watch_validates_delays_before_opening(
    authorized: tuple[ArmMEClient, Mock], interval: float, max_backoff: float
) -> None:
    """Reject invalid watch intervals before contacting a panel."""
    client, request = authorized

    with pytest.raises(ValueError, match="interval"):
        next(
            client.watch_panel(
                _DEVICE, _CODE, interval=interval, max_backoff=max_backoff
            )
        )

    request.assert_not_called()


def test_snapshot_rejects_invalid_partition_before_opening(
    authorized: tuple[ArmMEClient, Mock],
) -> None:
    """Validate the requested partition before starting a snapshot."""
    client, request = authorized

    with pytest.raises(ValueError, match="partition"):
        client.read_snapshot(_DEVICE, _CODE, partition=0)

    request.assert_not_called()


def test_wifi_snapshot(authorized: tuple[ArmMEClient, Mock]) -> None:
    """Select the configured network and keep both SSIDs and the PIN private."""
    client, request = authorized
    base = _sample()
    request.side_effect = [
        *base[:-1],
        _response([{"Setting": 4, "IsAvailable": True, "Status": True}]),
        _response({"Succeeded": True}),
        _response({"Succeeded": True}),
        _response({"SSID": "fixture-ssid"}),
        _response(
            [{"SSID": "other", "Strength": 4}, {"SSID": "fixture-ssid", "Strength": 1}]
        ),
        base[-1],
    ]
    snapshot = client.read_snapshot(_DEVICE, _CODE, wifi="signal")
    assert snapshot.wifi and snapshot.wifi.signal_bars == 1
    assert snapshot.wifi.router_connected is True
    assert snapshot.wifi.server_connected is True
    assert not hasattr(snapshot.wifi, "active_path")
    assert "fixture-ssid" not in repr(snapshot)
    sid = _calls(request)[1][1].rsplit("/", 1)[-1]
    assert _calls(request)[4:] == [
        ("POST", "/api/AlarmSystem/ComSettingsStatus"),
        *[
            ("POST", "/api/AlarmSystem/Wifi/" + name)
            for name in ("ConnectionStatus", "LinkStatus", "GetSettings", "Scan")
        ],
        ("POST", _CLOSE),
    ]
    for pos, call in enumerate(request.call_args_list[4:-1]):
        assert call.kwargs["allow_redirects"] is False
        assert call.kwargs["json"] == {
            "DeviceId": 2 if not pos else "2",
            "DeviceTypeId": 1,
            "MobileClientId": "fixture",
            "Rep": 0,
            "SessionId": sid,
        }


@pytest.mark.parametrize(
    "reply",
    [
        requests.Timeout("private"),
        _response({"Succeeded": False}),
        _response([{"Setting": 4, "Status": False, "IsAvailable": True}]),
    ],
)
def test_optional_wifi_failure(
    authorized: tuple[ArmMEClient, Mock], reply: object
) -> None:
    """Do not lose the alarm state or start a scan when capability is unverified."""
    client, request = authorized
    base = _sample()
    request.side_effect = [*base[:-1], reply, base[-1]]
    data = client.read_snapshot(_DEVICE, _CODE, wifi="signal")
    assert data.partitions and data.zones
    assert data.wifi is None or data.wifi.enabled is False
    assert _calls(request)[-1] == ("POST", _CLOSE) and request.call_count == 6


def test_wifi_auth_refusal(authorized: tuple[ArmMEClient, Mock]) -> None:
    """No refresh or retry on a Wi-Fi POST, but Close remains mandatory."""
    client, request = authorized
    base = _sample()
    rejection = _response({})
    rejection.status_code = 401
    request.side_effect = [*base[:-1], rejection, base[-1]]
    with pytest.raises(ArmMEAuthError):
        client.read_snapshot(_DEVICE, _CODE, wifi="status")
    assert _calls(request)[-1] == ("POST", _CLOSE) and request.call_count == 6


@pytest.mark.parametrize("full", [False, True])
def test_network_modes_and_sim_signals(
    authorized: tuple[ArmMEClient, Mock], full: bool
) -> None:
    """Read LAN addresses in the same session; scanning requires explicit consent."""
    client, request = authorized
    base = _sample()
    addresses = {
        "LocalIP": "192.0.2.8",
        "GatewayIP": "192.0.2.1",
        "Netmask": "255.255.255.128",
    }
    scan = (
        [
            _response({"SSID": "fixture-network"}),
            _response([{"SSID": "fixture-network", "Strength": 3}]),
        ]
        if full
        else []
    )
    request.side_effect = [
        _response({"Succeeded": True, "SS1": 0, "SS2": 64.5}),
        *base[1:-1],
        _response([{"Setting": 4, "IsAvailable": True, "Status": True}]),
        _response({"Succeeded": True}),
        _response({"Succeeded": True}),
        _response({**addresses, "DeviceId": 2, "CustomErrorCode": -1}),
        *scan,
        base[-1],
    ]
    snap = client.read_snapshot(_DEVICE, _CODE, wifi="full" if full else "network")
    assert (snap.signal_sim1, snap.signal_sim2) == (0.0, 64.5)
    assert snap.wifi and snap.wifi.server_connected is True
    assert (snap.wifi.local_ip, snap.wifi.gateway_ip, snap.wifi.netmask) == tuple(
        addresses.values()
    )
    assert snap.wifi.signal_bars == (3 if full else None)
    assert all(
        val not in repr(snap) for val in (*addresses.values(), "fixture-network")
    )
    calls = _calls(request)
    assert calls[7] == ("POST", "/api/AlarmSystem/Wifi/GetConnectionInfo")
    assert calls[-1] == ("POST", _CLOSE) and len(calls) == 9 + len(scan)
    info = request.call_args_list[7].kwargs
    assert info["allow_redirects"] is False and 0 < info["timeout"] <= 8
    assert info["json"] == {
        "DeviceId": "2",
        "DeviceTypeId": 1,
        "MobileClientId": "fixture",
        "Rep": 0,
        "SessionId": calls[1][1].rsplit("/", 1)[-1],
    }


def test_network_timeout_still_closes(
    authorized: tuple[ArmMEClient, Mock],
) -> None:
    """Missing signals stay unknown and a lost info reply does not erase Wi-Fi."""
    client, request = authorized
    base = _sample()
    request.side_effect = [
        *base[:-1],
        _response([{"Setting": 4, "IsAvailable": True, "Status": True}]),
        _response({"Succeeded": True}),
        _response({"Succeeded": True}),
        requests.Timeout("fixture-timeout"),
        base[-1],
    ]
    snap = client.read_snapshot(_DEVICE, _CODE, wifi="network")
    assert snap.signal_sim1 is snap.signal_sim2 is None
    assert snap.wifi and snap.wifi.server_connected is True
    assert snap.wifi.local_ip is None
    assert request.call_count == 9 and _calls(request)[-1] == ("POST", _CLOSE)


def test_wifi_legacy_settings_snapshot(authorized: tuple[ArmMEClient, Mock]) -> None:
    """Keep status-only polling compatible with numeric flags and a string key."""
    client, request = authorized
    base = _sample()
    request.side_effect = [
        *base[:-1],
        _response([{"Setting": "4", "IsAvailable": 1, "Status": 1}]),
        _response({"Succeeded": True}),
        _response({"Succeeded": True}),
        base[-1],
    ]
    data = client.read_snapshot(_DEVICE, _CODE, wifi="status")
    assert data.wifi and data.wifi.server_connected is True
    assert _calls(request)[-1] == ("POST", _CLOSE)
    assert request.call_count == 8


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        (
            {
                "LocalIP": "192.0.2.1",
                "GatewayIP": "192.0.2.254",
                "Netmask": "255.255.255.0",
            },
            "ok",
        ),
        ({"LocalIP": "192.0.2.1"}, "partial"),
        ({"DeviceId": 999, "LocalIP": "192.0.2.1"}, "invalid_response"),
    ],
)
def test_snapshot_health_and_wifi_outcomes(
    authorized: tuple[ArmMEClient, Mock], address: dict[str, object], expected: str
) -> None:
    """Check the same typed results with a blocking client and no extra Open."""
    client, request = authorized
    base = _sample()
    request.side_effect = [
        _response(
            {
                "Succeeded": True,
                "SerialReady": False,
                "SerialState": "3",
                "WirelessEnabled": True,
            }
        ),
        *base[1:3],
        _response({"AcFail": False}),
        _response([{"Setting": 4, "IsAvailable": 1, "Status": 1}]),
        _response({"Succeeded": True}),
        _response({"Succeeded": True}),
        _response(address),
        _response({"SSID": "fixture-network"}),
        requests.Timeout("private-network"),
        base[-1],
    ]
    data = client.read_snapshot(_DEVICE, _CODE, wifi="full")
    assert data.health.serial_ready is False and data.health.serial_state == 3
    assert data.health.wireless_enabled is True
    assert data.health.communicator_ac_failure is False
    assert data.wifi_report.status == "ok" and data.wifi_report.signal == "timeout"
    assert data.wifi_report.network == expected
    assert all(
        value not in repr(data)
        for value in ("fixture-network", "private-network", "192.0.2.1")
    )
    assert _calls(request)[-1] == ("POST", _CLOSE)


_SINGLE = DeviceCapability.from_json(
    {
        "DeviceTypeId": 1,
        "Partitions": 8,
        "PartitionStatus": True,
        "PartitionAllStatus": False,
    }
)


def test_watch_single_partition(authorized: tuple[ArmMEClient, Mock]) -> None:
    """A lone object without a number belongs to the requested partition."""
    client, request = authorized
    replies = _sample(active=True)
    replies[1] = _response({"AwayArmed": True, "Alarmed": False})
    request.side_effect = replies
    updates = client.watch_panel(_DEVICE, _CODE, partition=7, capability=_SINGLE)
    snapshot = next(updates).snapshot
    assert snapshot is not None and snapshot.partition_available
    row = snapshot.selected_partition
    assert row is not None and row.away_armed
    assert snapshot.partitions == () and snapshot.partition_statuses == {7: row}
    assert snapshot.zones[0].is_active
    calls = _calls(request)
    sid = calls[1][1].rsplit("/", 1)[1]
    assert sid
    assert _CODE not in calls[3][1]
    assert calls == [
        ("POST", _OPEN),
        ("GET", f"/api/AlarmSystem/PartitionStatus/1/2/{_CODE}/7/fixture/0/{sid}"),
        ("GET", f"{_ZONES}1/2/{_CODE}/7/fixture/0/{sid}"),
        ("GET", f"{_COMM}1/2/fixture/0/{sid}"),
        ("POST", _CLOSE),
    ]


def test_single_read_error_privacy(authorized: tuple[ArmMEClient, Mock]) -> None:
    """Do not leak the code-bearing route or the provider body in HTTP errors."""
    client, request = authorized
    rejected = _response({"Message": _CODE})
    rejected.status_code = 404
    request.side_effect = [
        _response({"Succeeded": True}),
        rejected,
        _response({"Succeeded": True}),
    ]
    with pytest.raises(ArmMERequestError) as raised:
        client.read_snapshot(_DEVICE, _CODE, capability=_SINGLE)
    assert _CODE not in "".join(traceback.format_exception(raised.value))
    assert [path.split("/")[3] for _, path in _calls(request)] == [
        "Open",
        "PartitionStatus",
        "Close",
    ]


def test_single_failure_does_not_publish(authorized: tuple[ArmMEClient, Mock]) -> None:
    """A structured refusal with status-like fields is not a sample."""
    client, request = authorized
    request.side_effect = [
        _response({"Succeeded": True}),
        _response({"Succeeded": False, "AwayArmed": False, "Alarmed": False}),
        _response({"Succeeded": True}),
    ]
    update = next(client.watch_panel(_DEVICE, _CODE, capability=_SINGLE))
    assert not update.available
    assert _calls(request)[-1] == ("POST", _CLOSE)


def test_single_denied_before_open(authorized: tuple[ArmMEClient, Mock]) -> None:
    """Reject a target above the advertised limit before submitting the code."""
    client, request = authorized
    with pytest.raises(ArmMERequestError):
        client.read_snapshot(_DEVICE, _CODE, partition=9, capability=_SINGLE)
    request.assert_not_called()
