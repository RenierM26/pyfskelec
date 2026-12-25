"""Exercise the CLI with real client code and no network transport."""

from __future__ import annotations

from io import BytesIO
import json
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

from pyfskelec import __main__ as cli

_CODE = "fixture-code"
_PASSWORD = "fixture-password"
_ACCOUNT_REQUESTS = [
    "/Token",
    "/api/Account/Profile",
    "/api/mydevices/list/fixture-client",
]
_FIRST: dict[str, str | int] = {
    "DeviceId": 1,
    "DeviceTypeId": 1,
    "Name": "First",
    "SerialNo": "FIRST",
}
_SECOND: dict[str, str | int] = {
    "DeviceId": 2,
    "DeviceTypeId": 1,
    "Name": "Selected",
    "SerialNo": "SECOND",
}


@pytest.fixture(autouse=True)
def transport(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Intercept every HTTP call made by the CLI's client."""
    request = Mock(side_effect=AssertionError("Unexpected HTTP request"))
    monkeypatch.setattr(requests.Session, "request", request)
    return request


def _args(*, serial: str | None = None, prompt: bool = False) -> list[str]:
    args = ["operator@example.invalid"]
    if serial is not None:
        args.append(serial)
    args.extend(
        [
            _CODE,
            "--base-url",
            "https://example.invalid",
            "--client-id",
            "fixture-client",
            "--client-secret",
            "fixture-client-secret",
        ]
    )
    if not prompt:
        args.extend(["--password", _PASSWORD])
    return args


def _reply(data: object, status: int = 200) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response.raw = BytesIO(json.dumps(data).encode())
    response.encoding = "utf-8"
    return response


def _discovery(devices: list[dict[str, str | int]]) -> list[requests.Response]:
    return [
        _reply({"access_token": "fixture-access"}),
        _reply({"FirstName": "Example", "LastName": "Operator"}),
        _reply(devices),
    ]


def _paths(transport: Mock) -> list[str]:
    urls = [urlsplit(call.args[1]) for call in transport.call_args_list]
    assert all(url.hostname == "example.invalid" for url in urls)
    return [url.path for url in urls]


@pytest.mark.parametrize(
    ("args", "status"),
    [
        (["--help"], 0),
        ([], 2),
        ([*_args(), "--unsupported"], 2),
    ],
    ids=["help", "missing-arguments", "unknown-option"],
)
def test_argument_exit_does_not_contact_api(
    transport: Mock, args: list[str], status: int
) -> None:
    """Exit during argument handling without contacting the provider."""
    with pytest.raises(SystemExit) as exc:
        cli.main(args)

    assert exc.value.code == status
    transport.assert_not_called()


def test_prompts_for_password_and_handles_empty_account(
    transport: Mock, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Prompt for a password and handle an account with no panels."""
    transport.side_effect = _discovery([])
    prompt = Mock(return_value=_PASSWORD)
    monkeypatch.setattr(cli, "getpass", prompt)

    assert cli.main(_args(prompt=True)) == 0

    prompt.assert_called_once_with("Password: ")
    assert _paths(transport) == _ACCOUNT_REQUESTS
    body = transport.call_args_list[0].kwargs["data"]
    fields = body if isinstance(body, dict) else parse_qs(body)
    assert fields["password"] in (_PASSWORD, [_PASSWORD])
    assert capsys.readouterr().out == ""


def test_unknown_serial_returns_one_without_opening_a_session(
    transport: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    """Return exit code 1 for a missing serial without sending a PIN."""
    transport.side_effect = _discovery([_FIRST])

    assert cli.main(_args(serial="UNKNOWN")) == 1

    assert _paths(transport) == _ACCOUNT_REQUESTS
    assert "No device with serial UNKNOWN" in caplog.text


def test_credential_rejection_returns_two_without_exposing_password(
    transport: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    """Return exit code 2 for refused credentials without printing them."""
    transport.side_effect = [
        _reply({"error": "invalid_grant", "error_description": _PASSWORD}, 400)
    ]

    assert cli.main(_args()) == 2

    assert _paths(transport) == ["/Token"]
    assert "Authentication failed" in caplog.text
    assert _PASSWORD not in caplog.text


def test_poll_error_returns_three_and_closes_selected_panel(
    transport: Mock,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Close the selected panel and return exit code 3 after a poll error."""
    transport.side_effect = [
        *_discovery([_FIRST, _SECOND]),
        _reply({"Succeeded": True}),
        _reply({"Message": "fixture poll failure"}, 503),
        _reply({"Succeeded": True}),
    ]

    assert cli.main(_args(serial="SECOND")) == 3

    target = json.loads(capsys.readouterr().out)
    assert (target["name"], target["serial_no"]) == ("Selected", "SECOND")
    paths = _paths(transport)
    assert paths[:3] == _ACCOUNT_REQUESTS
    assert [path.split("/")[3] for path in paths[3:]] == [
        "Open",
        "GetDeviceProperties",
        "Close",
    ]
    assert paths[4].endswith("/fixture-client/2")
    assert "API error" in caplog.text
    assert "fixture poll failure" in caplog.text
    assert _CODE not in caplog.text


def test_poll_without_serial_uses_first_panel_and_closes_it(
    transport: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    """Poll the first panel when no serial is supplied and close it afterwards."""
    transport.side_effect = [
        *_discovery([_FIRST, _SECOND]),
        _reply({"Succeeded": True}),
        _reply({"DeviceId": 1}),
        _reply([{"IsActive": False, "Bypassed": False}]),
        _reply({}),
        _reply([{"AwayArmed": False, "Alarmed": False}]),
        _reply({"Succeeded": True}),
    ]

    assert cli.main(_args()) == 0

    assert json.loads(capsys.readouterr().out)["serial_no"] == "FIRST"
    paths = _paths(transport)
    assert [path.split("/")[3] for path in paths[3:]] == [
        "Open",
        "GetDeviceProperties",
        "ZoneStatus",
        "ComStatus",
        "PartitionStatusAll",
        "Close",
    ]
    assert paths[4].endswith("/fixture-client/1")
