"""Test the authenticated device realtime properties read without live I/O."""

from __future__ import annotations

from collections.abc import Iterator
from io import BytesIO
import json
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
import requests

import pyfskelec
from pyfskelec import ArmMEClient, ArmMERequestError

_ROUTE = "/api/AlarmPanelConfig/GetDeviceRealtimeProperties"
_DEVICE_ID = 918204
_PRIVATE = "fixture-private-device-detail"


def _reply(payload: object, status: int = 200) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    body = payload if isinstance(payload, str) else json.dumps(payload)
    response.raw = BytesIO(body.encode())
    response.encoding = "utf-8"
    return response


@pytest.fixture
def authorized(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[ArmMEClient, Mock]]:
    """Log in using a canned response; never send anything over the network."""
    with requests.Session() as session:
        send = Mock(side_effect=[_reply({"access_token": "fixture-token"})])
        monkeypatch.setattr(session, "send", send)
        client = ArmMEClient(
            base_url="https://example.invalid",
            client_id="fixture-client",
            client_secret="unused",
            session=session,
        )
        client.login_password("fixture-user", "unused")
        yield client, send


def test_realtime_properties_are_fetched_without_a_panel_session(
    authorized: tuple[ArmMEClient, Mock],
) -> None:
    """Fetch communicator properties without opening a panel session."""
    client, send = authorized
    send.side_effect = [
        _reply(
            {
                "AlwaysAvailableEnabled": True,
                "SS1": 12.5,
                "SS2": -3,
                "SerialProtocol": "fixture-protocol",
                "SerialReady": False,
                "SerialState": 0,
                "SigFoxEnabled": False,
                "VersionNumber": "fixture-version",
                "WirelessEnabled": True,
            }
        )
    ]

    info = client.get_device_realtime_properties(_DEVICE_ID)

    assert info == pyfskelec.DeviceRealtimeProperties(
        always_available_enabled=True,
        ss1=12.5,
        ss2=-3.0,
        serial_protocol="fixture-protocol",
        serial_ready=False,
        serial_state=0,
        sigfox_enabled=False,
        version_number="fixture-version",
        wireless_enabled=True,
    )
    assert type(info.ss2) is float
    assert send.call_count == 2
    login = send.call_args_list[0].args[0]
    read = send.call_args_list[1].args[0]
    assert login.method == "POST" and urlsplit(login.url).path == "/Token"
    assert (read.method, read.url, read.body) == (
        "GET",
        f"https://example.invalid{_ROUTE}/{_DEVICE_ID}",
        None,
    )
    assert read.headers["Authorization"] == "Bearer fixture-token"


def test_missing_and_null_fields_are_unknown_but_false_is_preserved(
    authorized: tuple[ArmMEClient, Mock],
) -> None:
    """Preserve explicit false values while leaving absent readings unknown."""
    client, send = authorized
    send.side_effect = [
        _reply(
            {"SerialReady": False, "SS1": None, "VersionNumber": None, "NewField": True}
        )
    ]

    assert client.get_device_realtime_properties(
        _DEVICE_ID
    ) == pyfskelec.DeviceRealtimeProperties(serial_ready=False)


def test_known_null_field_in_a_partial_response(
    authorized: tuple[ArmMEClient, Mock],
) -> None:
    """Accept a partial response containing a known field set to null."""
    client, send = authorized
    send.side_effect = [_reply({"SS2": None})]

    assert (
        client.get_device_realtime_properties(_DEVICE_ID)
        == pyfskelec.DeviceRealtimeProperties()
    )


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {},
        {"UnrelatedField": _PRIVATE},
        {"Succeeded": True},
        {"Succeeded": False, "SS1": 42, "Message": _PRIVATE},
        {"Succeeded": "false", "SS1": 42},
        {"AlwaysAvailableEnabled": 1},
        {"SerialReady": "false"},
        {"SigFoxEnabled": []},
        {"WirelessEnabled": 0},
        {"SS1": True},
        {"SS1": "12.5"},
        {"SS1": float("nan")},
        {"SS2": float("inf")},
        {"SS2": 10**320},
        {"SerialState": False},
        {"SerialState": 1.25},
        {"SerialProtocol": 10},
        {"VersionNumber": {_PRIVATE: "malformed"}},
    ],
)
def test_malformed_realtime_responses_have_a_safe_sdk_error(
    authorized: tuple[ArmMEClient, Mock], payload: object
) -> None:
    """Return a sanitized SDK error for malformed telemetry."""
    client, send = authorized
    send.side_effect = [_reply(payload)]

    with pytest.raises(ArmMERequestError) as err:
        client.get_device_realtime_properties(_DEVICE_ID)

    assert str(err.value) == f"Unexpected {_ROUTE} payload"
    assert _PRIVATE not in str(err.value)
    assert err.value.__context__ is None


@pytest.mark.parametrize(
    ("result", "message"),
    [
        (_reply({"Message": _PRIVATE}, status=503), f"GET {_ROUTE} -> 503"),
        (_reply(f"<html>{_PRIVATE}</html>"), f"{_ROUTE} returned invalid JSON"),
        (
            requests.Timeout(f"{_ROUTE}/{_DEVICE_ID} {_PRIVATE}"),
            f"GET {_ROUTE} -> transport error",
        ),
    ],
)
def test_realtime_transport_errors_do_not_echo_response_or_device_id(
    authorized: tuple[ArmMEClient, Mock],
    result: requests.Response | Exception,
    message: str,
) -> None:
    """Redact the device ID and response from telemetry transport errors."""
    client, send = authorized
    send.side_effect = [result]

    with pytest.raises(ArmMERequestError) as err:
        client.get_device_realtime_properties(_DEVICE_ID)

    assert str(err.value) == message
    assert str(_DEVICE_ID) not in str(err.value)
    assert _PRIVATE not in str(err.value)
    assert err.value.__context__ is None
