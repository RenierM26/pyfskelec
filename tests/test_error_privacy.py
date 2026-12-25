"""Ensure panel credentials do not appear in client error messages."""

from __future__ import annotations

from collections.abc import Iterator
from io import BytesIO
import json
import traceback
from unittest.mock import Mock
from urllib.parse import quote

import pytest
import requests

from pyfskelec import ApiFailure, ArmMEClient, ArmMERequestError

PANEL_CODE = "fixture pin+7319"
SESSION = "fixture-session"


def _response(status: int, body: str) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response.raw = BytesIO(body.encode())
    response.encoding = "utf-8"
    return response


def _json_response(status: int, payload: object) -> requests.Response:
    return _response(status, json.dumps(payload))


@pytest.fixture
def authenticated_client(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[ArmMEClient, Mock]]:
    """Log in via the fake transport; every other request must be explicitly mocked."""
    token = {"access_token": "test-token", "refresh_token": "test-refresh"}
    with requests.Session() as session:
        send = Mock(side_effect=[_json_response(200, token)])
        monkeypatch.setattr(session, "request", send)
        client = ArmMEClient(
            base_url="https://example.invalid",
            client_id="test-client",
            client_secret="unused",
            session=session,
        )
        client.login_password("test-user", "unused")
        send.reset_mock()
        yield client, send


@pytest.mark.parametrize(
    ("operation", "method", "endpoint", "status", "options"),
    [
        ("partition_status_all", "GET", "/api/AlarmSystem/PartitionStatusAll", 409, {}),
        ("zone_status", "GET", "/api/AlarmSystem/ZoneStatus", 503, {"partition": 1}),
        ("open_connection", "POST", "/api/DeviceConnection/Open", 400, {}),
        (
            "set_zone_bypass",
            "POST",
            "/api/AlarmSystem/ZoneBypass",
            400,
            {"partition": 1, "zone": 1, "bypass": True},
        ),
        ("away_arm", "POST", "/api/AlarmSystem/AwayArm", 400, {"partition": 1}),
        ("disarm", "POST", "/api/AlarmSystem/Disarm", 400, {"partition": 1}),
        ("stay_arm", "POST", "/api/AlarmSystem/StayArm", 400, {"partition": 1}),
    ],
)
def test_panel_http_failure_hides_path_parameters_and_response_body(
    authenticated_client: tuple[ArmMEClient, Mock],
    operation: str,
    method: str,
    endpoint: str,
    status: int,
    options: dict[str, int | bool],
) -> None:
    """Keep panel path parameters and response bodies out of HTTP errors."""
    client, send = authenticated_client
    echo = f"Rejected input: {PANEL_CODE}, {quote(PANEL_CODE, safe='')}"
    send.side_effect = [
        _response(status, echo)
        if status == 503
        else _json_response(status, {"Message": echo})
    ]
    kwargs: dict[str, str | int | bool] = dict(options)
    if operation != "open_connection":
        kwargs["session_id"] = SESSION

    with pytest.raises(ArmMERequestError) as error:
        getattr(client, operation)(
            device_type_id=1, device_id=2, panel_code=PANEL_CODE, **kwargs
        )

    message = str(error.value)
    assert message.startswith(f"{method} {endpoint} -> {status}")
    assert "Rejected input:" not in message
    assert "Conflict" in message if status == 409 else "Conflict" not in message
    assert PANEL_CODE not in message
    assert SESSION not in message
    assert quote(PANEL_CODE, safe="") not in message

    assert send.call_count == 1
    assert send.call_args.args[0] == method
    if method == "GET":
        assert f"/{PANEL_CODE}/" in send.call_args.args[1]
    else:
        assert send.call_args.kwargs["json"]["PanelCode"] == PANEL_CODE


def test_token_refresh_does_not_expose_the_retried_request(
    authenticated_client: tuple[ArmMEClient, Mock],
) -> None:
    """Redact the original request even if it runs again after token renewal."""
    client, send = authenticated_client
    send.side_effect = [
        _response(401, "Expired"),
        _json_response(200, {"access_token": "new-test-token"}),
        _json_response(409, {"Message": f"Rejected input: {PANEL_CODE}"}),
    ]

    with pytest.raises(ArmMERequestError, match="409 Conflict") as error:
        client.partition_status_all(1, 2, PANEL_CODE, session_id=SESSION)

    assert PANEL_CODE not in str(error.value)
    assert client.s.headers["Authorization"] == "Bearer new-test-token"
    assert [call.args[0] for call in send.call_args_list] == ["GET", "POST", "GET"]
    assert send.call_args_list[0].args == send.call_args_list[-1].args


def test_panel_transport_error_does_not_log_the_original_exception(
    authenticated_client: tuple[ArmMEClient, Mock],
) -> None:
    """Avoid logging private details from the underlying transport exception."""
    client, send = authenticated_client
    send.side_effect = requests.ConnectionError(f"Connection failed: {PANEL_CODE}")

    with pytest.raises(ArmMERequestError, match="ZoneStatus") as error:
        client.zone_status(1, 2, PANEL_CODE, 1, session_id=SESSION)

    trace = "".join(traceback.format_exception(error.value))
    assert PANEL_CODE not in trace


@pytest.mark.parametrize("body", ["not JSON", f'["{PANEL_CODE}"]'])
def test_invalid_status_payload_raises_a_safe_error(
    authenticated_client: tuple[ArmMEClient, Mock],
    body: str,
) -> None:
    """Describe malformed status data without repeating the payload."""
    client, send = authenticated_client
    send.side_effect = [_response(200, body)]

    with pytest.raises(ArmMERequestError, match="PartitionStatusAll") as error:
        client.partition_status_all(1, 2, PANEL_CODE, session_id=SESSION)

    assert PANEL_CODE not in "".join(traceback.format_exception(error.value))


@pytest.mark.parametrize("operation", ["partition_status_all", "zone_status"])
def test_panel_status_failure_redacts_the_message_and_keeps_the_error_code(
    authenticated_client: tuple[ArmMEClient, Mock], operation: str
) -> None:
    """Keep the error code while removing private status messages."""
    client, send = authenticated_client
    payload = {
        "Succeeded": False,
        "Message": f"Invalid code: {quote(PANEL_CODE, safe='')}",
        "CustomErrorCode": 0,
    }
    send.side_effect = [_json_response(200, payload)]
    kwargs = {"partition": 1} if operation == "zone_status" else {}

    result = getattr(client, operation)(1, 2, PANEL_CODE, session_id=SESSION, **kwargs)

    assert result == ApiFailure(
        succeeded=False,
        apn_error_code=None,
        custom_error_code=0,
        message="Invalid code: [redacted]",
        level=None,
    )


@pytest.mark.parametrize(
    "operation",
    ["open_connection", "set_zone_bypass", "away_arm", "disarm", "stay_arm"],
)
def test_panel_operation_failure_redacts_nested_diagnostics(
    authenticated_client: tuple[ArmMEClient, Mock], operation: str
) -> None:
    """Redact sensitive data inside nested operation diagnostics."""
    client, send = authenticated_client
    payload = {
        "Succeeded": False,
        "Message": f"Invalid code: {PANEL_CODE}",
        "CustomErrorCode": 42,
        "ModelErrors": {
            "PanelCode": [f"Rejected {PANEL_CODE}"],
            "Other": ["Preserve me"],
        },
    }
    send.side_effect = [_json_response(200, payload)]
    kwargs: dict[str, str | int | bool] = {}
    if operation != "open_connection":
        kwargs.update(partition=1, session_id=SESSION)
    if operation == "set_zone_bypass":
        kwargs.update(zone=1, bypass=True)

    result = getattr(client, operation)(
        device_type_id=1, device_id=2, panel_code=PANEL_CODE, **kwargs
    )

    assert result.succeeded is False
    assert result.custom_error_code == 42
    assert result.message == "Invalid code: [redacted]"
    assert result.model_errors == {
        "PanelCode": ["Rejected [redacted]"],
        "Other": ["Preserve me"],
    }


@pytest.mark.parametrize(
    "body",
    ["not JSON: fixture-private-device", '{"Name":"fixture-private-device"}'],
    ids=["invalid-json", "not-a-list"],
)
def test_malformed_device_list_does_not_echo_private_details(
    authenticated_client: tuple[ArmMEClient, Mock], body: str
) -> None:
    """Keep malformed account data out of discovery errors."""
    client, send = authenticated_client
    send.side_effect = [_response(200, body)]

    with pytest.raises(
        ArmMERequestError, match="Unexpected device list payload"
    ) as exc:
        client.list_devices()

    assert "fixture-private-device" not in "".join(
        traceback.format_exception(exc.value)
    )
    assert exc.value.__context__ is None
    send.assert_called_once_with(
        "GET",
        "https://example.invalid/api/mydevices/list/test-client",
        timeout=client.timeout,
    )


def test_http_errors_without_panel_codes_keep_vendor_details(
    authenticated_client: tuple[ArmMEClient, Mock],
) -> None:
    """Preserve useful vendor details for requests without a panel code."""
    client, send = authenticated_client
    send.side_effect = [_json_response(409, {"Message": "Device unavailable"})]

    with pytest.raises(ArmMERequestError, match="409 Conflict: Device unavailable"):
        client.list_devices()
