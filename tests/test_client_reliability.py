"""Offline regression tests for authentication, reported state, and session cleanup."""

from __future__ import annotations

from collections.abc import Iterator
from functools import partial
from io import BytesIO
import json
import traceback
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
import requests

from pyfskelec import (
    ArmMEAuthError,
    ArmMEClient,
    ArmMERequestError,
    DeviceSummary,
    PanelOpenNotSentError,
    PanelSessionError,
    PartitionStatus,
    ZoneStatus,
)

_SECRET = "fixture-only-credential"
_DEVICE = DeviceSummary.from_json({"DeviceId": 2, "DeviceTypeId": 1})
_SESSION = "fixture-session"


def _reply(data: object, status: int = 200) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    text = data if isinstance(data, str) else json.dumps(data)
    response.raw = BytesIO(text.encode())
    response.encoding = "utf-8"
    return response


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[ArmMEClient, Mock]]:
    """Use a real requests Session, but allow only fixture responses."""
    with requests.Session() as session:
        request = Mock(side_effect=AssertionError("Unexpected HTTP request"))
        monkeypatch.setattr(session, "request", request)
        yield (
            ArmMEClient(
                base_url="https://example.invalid",
                client_id="fixture",
                client_secret="unused",
                session=session,
            ),
            request,
        )


@pytest.fixture
def authorized(transport: tuple[ArmMEClient, Mock]) -> tuple[ArmMEClient, Mock]:
    """Supply a signed-in client with a mocked request transport."""
    client, request = transport
    request.side_effect = [
        _reply({"access_token": _SECRET, "refresh_token": "fixture-refresh"})
    ]
    client.login_password("fixture-user", "unused")
    request.reset_mock()
    return client, request


def _assert_no_credential(error: Exception) -> None:
    assert _SECRET not in "".join(traceback.format_exception(error))


def test_only_connect_timeout_proves_open_was_unsent(
    authorized: tuple[ArmMEClient, Mock],
) -> None:
    """Only classify a connect timeout as a definitely unsent Open."""
    client, request = authorized
    request.side_effect = [
        requests.ConnectTimeout(_SECRET),
        _reply({"Succeeded": True}),
        _reply({"Succeeded": True}),
        requests.ReadTimeout(_SECRET),
    ]
    with pytest.raises(PanelOpenNotSentError) as failure:
        client.start_session(_DEVICE, "0001")
    _assert_no_credential(failure.value)
    assert failure.value.__context__ is None
    assert _operations(request) == ["Open"]
    with client.panel_session(_DEVICE, "0001"):
        pass
    with pytest.raises(PanelSessionError):
        client.start_session(_DEVICE, "0001")
    with pytest.raises(PanelSessionError, match="refusing"):
        client.start_session(_DEVICE, "0001")
    assert _operations(request) == ["Open", "Open", "Close", "Open"]


@pytest.mark.parametrize("refresh", [False, True], ids=["login", "refresh"])
def test_invalid_grant_requests_reauthentication(
    authorized: tuple[ArmMEClient, Mock], refresh: bool
) -> None:
    """Prompt for new credentials on an invalid login or refresh grant."""
    client, request = authorized
    request.side_effect = [
        _reply(
            {"error": "invalid_grant", "error_description": f"Rejected {_SECRET}"}, 400
        )
    ]

    authenticate = (
        client.refresh
        if refresh
        else partial(client.login_password, "fixture-user", _SECRET)
    )
    with pytest.raises(ArmMEAuthError, match="invalid_grant") as error:
        authenticate()

    _assert_no_credential(error.value)
    assert client.s.headers["Authorization"] == f"Bearer {_SECRET}"


@pytest.mark.parametrize(
    ("status", "payload"),
    [
        (400, {"error": "unsupported_grant_type", "error_description": _SECRET}),
        (401, {"error": "invalid_client", "error_description": _SECRET}),
        (429, {"error": "invalid_grant", "error_description": _SECRET}),
        (503, {"error": "invalid_grant", "error_description": _SECRET}),
        (400, f"not valid JSON: {_SECRET}"),
    ],
)
def test_other_token_http_errors_are_request_errors_without_remote_details(
    transport: tuple[ArmMEClient, Mock], status: int, payload: object
) -> None:
    """Report other token HTTP failures without including the server body."""
    client, request = transport
    request.side_effect = [_reply(payload, status)]

    with pytest.raises(ArmMERequestError, match=f"POST /Token -> {status}") as error:
        client.login_password("fixture-user", _SECRET)

    _assert_no_credential(error.value)
    assert "Authorization" not in client.s.headers


def test_token_transport_error_is_safe(transport: tuple[ArmMEClient, Mock]) -> None:
    """Keep credentials out of token transport errors."""
    client, request = transport
    request.side_effect = requests.Timeout(f"Timed out while handling {_SECRET}")

    with pytest.raises(ArmMERequestError, match="transport error") as error:
        client.login_password("fixture-user", _SECRET)

    _assert_no_credential(error.value)


def _token_state(client: ArmMEClient) -> tuple[object, float, object]:
    # Verify that auth failures don't partially update the installed client state.
    return client._token, client._exp_ts, client.s.headers.get("Authorization")  # noqa: SLF001


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param([], id="not-an-object"),
        pytest.param({}, id="no-access-token"),
        pytest.param({"access_token": ""}, id="empty-access-token"),
        pytest.param({"access_token": 7}, id="non-string-access-token"),
        pytest.param(
            {"access_token": f"{_SECRET}\ninvalid"}, id="invalid-header-value"
        ),
        pytest.param(
            {"access_token": "new", "refresh_token": 7}, id="non-string-refresh-token"
        ),
        pytest.param(
            {"access_token": "new", "token_type": "unsupported"}, id="unsupported-type"
        ),
        pytest.param(
            {"access_token": "new", "expires_in": _SECRET}, id="malformed-lifetime"
        ),
        pytest.param(
            {"access_token": "new", "expires_in": True}, id="boolean-lifetime"
        ),
        pytest.param({"access_token": "new", "expires_in": 0}, id="expired-on-arrival"),
        pytest.param(
            {"access_token": "new", "expires_in": 10**400}, id="lifetime-overflow"
        ),
        pytest.param(f"not valid JSON: {_SECRET}", id="invalid-json"),
    ],
)
def test_failed_refresh_preserves_the_installed_state(
    authorized: tuple[ArmMEClient, Mock], payload: object
) -> None:
    """Preserve working tokens and headers when refresh fails."""
    client, request = authorized
    before = _token_state(client)
    request.side_effect = [_reply(payload)]

    with pytest.raises(ArmMERequestError, match="POST /Token returned") as error:
        client.refresh()

    after = _token_state(client)
    assert after[0] is before[0]
    assert after[1:] == before[1:]
    _assert_no_credential(error.value)
    request.side_effect = [_reply([])]
    assert client.list_devices() == []


@pytest.mark.parametrize("refresh_token", [None, "", "new-refresh"])
def test_valid_refresh_keeps_defaults_and_rotates_tokens_when_returned(
    authorized: tuple[ArmMEClient, Mock], refresh_token: str | None
) -> None:
    """Retain token defaults unless the server supplies replacements."""
    client, request = authorized
    payload = {"access_token": "new-access", "expires_in": "3600"}
    if refresh_token is not None:
        payload["refresh_token"] = refresh_token
    request.side_effect = [_reply(payload)]

    token = client.refresh()

    assert token.token_type == "bearer"
    assert token.expires_in == 3600
    assert token.refresh_token == (refresh_token or "fixture-refresh")
    assert client.s.headers["Authorization"] == "Bearer new-access"
    assert request.call_args.kwargs["data"]["refresh_token"] == "fixture-refresh"


def test_token_representation_omits_credentials(
    authorized: tuple[ArmMEClient, Mock],
) -> None:
    """Keep secrets out of the token object's representation."""
    client, request = authorized
    request.side_effect = [
        _reply({"access_token": _SECRET, "refresh_token": "fixture-refresh"})
    ]

    bundle = client.refresh()

    assert bundle.access_token == _SECRET
    assert bundle.raw == {"access_token": _SECRET, "refresh_token": "fixture-refresh"}
    assert _SECRET not in repr(bundle)
    assert "fixture-refresh" not in repr(bundle)


@pytest.mark.parametrize(
    "row",
    [
        {"Alarmed": False},
        {"AwayArmed": False},
        {"AwayArmed": "false", "Alarmed": False},
        {"AwayArmed": False, "Alarmed": 2},
        {"AwayArmed": False, "Alarmed": False, "StayArmed1": None},
        {"AwayArmed": False, "Alarmed": False, "AcFail": []},
    ],
)
def test_partition_states_reject_missing_or_invalid_flags(
    authorized: tuple[ArmMEClient, Mock], row: object
) -> None:
    """Reject partitions missing required flags or reporting invalid values."""
    client, request = authorized
    request.side_effect = [_reply([row])]

    with pytest.raises(ArmMERequestError, match="PartitionStatusAll"):
        client.partition_status_all(1, 2, "fixture-code", session_id=_SESSION)


@pytest.mark.parametrize(
    "row",
    [
        {"Bypassed": False},
        {"IsActive": False},
        {"IsActive": "false", "Bypassed": False},
        {"IsActive": False, "Bypassed": None},
        {"IsActive": 1.0, "Bypassed": False},
    ],
)
def test_zone_states_reject_missing_or_invalid_flags(
    authorized: tuple[ArmMEClient, Mock], row: object
) -> None:
    """Reject zone rows with absent or invalid required flags."""
    client, request = authorized
    request.side_effect = [_reply([row])]

    with pytest.raises(ArmMERequestError, match="ZoneStatus"):
        client.zone_status(1, 2, "fixture-code", 1, session_id=_SESSION)


def test_reported_booleans_and_binary_integers_are_preserved(
    authorized: tuple[ArmMEClient, Mock],
) -> None:
    """Decode boolean and binary integer flags without losing false values."""
    client, request = authorized
    request.side_effect = [
        _reply([{"AwayArmed": 0, "StayArmed1": 1, "Alarmed": False}]),
        _reply([{"IsActive": True, "Bypassed": 0}]),
    ]

    assert client.partition_status_all(1, 2, "fixture-code", session_id=_SESSION) == [
        PartitionStatus(
            ac_fail=False, away_armed=False, stay_armed1=True, alarmed=False
        )
    ]
    assert client.zone_status(1, 2, "fixture-code", 1, session_id=_SESSION) == [
        ZoneStatus(is_active=True, bypassed=False)
    ]


def _operations(request: Mock) -> list[str]:
    return [
        urlsplit(call.args[1]).path.split("/")[3] for call in request.call_args_list
    ]


@pytest.mark.parametrize(
    "result", [{"Succeeded": False}, {"Succeeded": "false"}, {"SS1": 0.0}]
)
def test_unconfirmed_open_never_starts_polling_or_cleanup(
    authorized: tuple[ArmMEClient, Mock], result: object
) -> None:
    """Never read or close a session whose Open was not confirmed."""
    client, request = authorized
    request.side_effect = [_reply(result)]

    with pytest.raises(ArmMERequestError, match="DeviceConnection/Open"):
        client.poll_loop(_DEVICE, "fixture-code", session_id=_SESSION)

    assert _operations(request) == ["Open"]


@pytest.mark.parametrize("close_status", [200, 503])
def test_mid_poll_error_closes_the_session_without_masking_the_failure(
    authorized: tuple[ArmMEClient, Mock], close_status: int
) -> None:
    """Close after a failed poll and preserve the original read error."""
    client, request = authorized
    request.side_effect = [
        _reply({"Succeeded": True}),
        _reply({"Message": "primary poll error"}, 503),
        _reply({"Message": "secondary close error"}, close_status),
    ]

    with pytest.raises(ArmMERequestError, match="primary poll error"):
        client.poll_loop(_DEVICE, "fixture-code", session_id=_SESSION)

    assert _operations(request) == ["Open", "GetDeviceProperties", "Close"]


def test_close_failure_is_visible_when_poll_otherwise_succeeds(
    authorized: tuple[ArmMEClient, Mock],
) -> None:
    """Report a Close failure even if all status reads succeeded."""
    client, request = authorized
    request.side_effect = [
        _reply({"Succeeded": True}),
        _reply({"DeviceId": 2}),
        _reply([{"IsActive": False, "Bypassed": False}]),
        _reply({}),
        _reply([{"AwayArmed": False, "Alarmed": False}]),
        _reply({"Message": "close error"}, 503),
    ]

    with pytest.raises(ArmMERequestError, match="close error"):
        client.poll_loop(_DEVICE, "fixture-code", session_id=_SESSION)

    assert _operations(request).count("Close") == 1


@pytest.mark.parametrize(
    "reopen", [False, True], ids=["rejected-reopen", "successful-reopen"]
)
def test_zone_failure_closes_only_sessions_that_opened(
    authorized: tuple[ArmMEClient, Mock], reopen: bool
) -> None:
    """Clean up after a failed zone read only if Open succeeded."""
    client, request = authorized
    prefix = ["Open", "GetDeviceProperties", "ZoneStatus", "Close", "Open"]
    replies = [
        _reply({"Succeeded": True}),
        _reply({"DeviceId": 2}),
        _reply({"Succeeded": False}),
        _reply({"Succeeded": True}),
        _reply({"Succeeded": reopen}),
    ]
    if not reopen:
        request.side_effect = replies
        with pytest.raises(ArmMERequestError, match="DeviceConnection/Open"):
            client.poll_loop(_DEVICE, "fixture-code", session_id=_SESSION)
        assert _operations(request) == prefix
        return

    replies.extend(
        [
            _reply({}),
            _reply([{"AwayArmed": True, "Alarmed": False}]),
            _reply({"Succeeded": True}),
        ]
    )
    request.side_effect = replies
    client.poll_loop(_DEVICE, "fixture-code", session_id=_SESSION)
    assert _operations(request) == [*prefix, "ComStatus", "PartitionStatusAll", "Close"]


@pytest.mark.parametrize("succeeded", [False, "false"], ids=["rejected", "malformed"])
def test_unconfirmed_close_fails_an_otherwise_successful_poll(
    authorized: tuple[ArmMEClient, Mock], succeeded: object
) -> None:
    """Do not return a successful poll when Close is uncertain."""
    client, request = authorized
    request.side_effect = [
        _reply({"Succeeded": True}),
        _reply({"DeviceId": 2}),
        _reply([{"IsActive": False, "Bypassed": False}]),
        _reply({}),
        _reply([{"AwayArmed": False, "Alarmed": False}]),
        _reply({"Succeeded": succeeded, "Message": _SECRET}),
    ]

    with pytest.raises(ArmMERequestError, match="DeviceConnection/Close") as exc:
        client.poll_loop(_DEVICE, "fixture-code", session_id=_SESSION)

    _assert_no_credential(exc.value)
    assert _operations(request) == [
        "Open",
        "GetDeviceProperties",
        "ZoneStatus",
        "ComStatus",
        "PartitionStatusAll",
        "Close",
    ]


def test_rejected_close_prevents_reconnection(
    authorized: tuple[ArmMEClient, Mock],
) -> None:
    """Block the next connection after an explicit Close refusal."""
    client, request = authorized
    request.side_effect = [
        _reply({"Succeeded": True}),
        _reply({"DeviceId": 2}),
        _reply({"Succeeded": False}),
        _reply({"Succeeded": False, "Message": _SECRET}),
        # An old client could mistakenly reopen and finish normally.
        _reply({"Succeeded": True}),
        _reply({}),
        _reply([{"AwayArmed": False, "Alarmed": False}]),
        _reply({"Succeeded": True}),
    ]

    with pytest.raises(ArmMERequestError, match="DeviceConnection/Close") as exc:
        client.poll_loop(_DEVICE, "fixture-code", session_id=_SESSION)

    _assert_no_credential(exc.value)
    assert _operations(request) == [
        "Open",
        "GetDeviceProperties",
        "ZoneStatus",
        "Close",
    ]


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {"Message": _SECRET},
        {"Succeeded": 1},
        {"Succeeded": "true"},
        {"Succeeded": True, "CustomErrorCode": [_SECRET]},
        f"not JSON: {_SECRET}",
    ],
    ids=[
        "null",
        "array",
        "missing-flag",
        "numeric-flag",
        "string-flag",
        "bad-code",
        "bad-json",
    ],
)
def test_close_connection_rejects_malformed_acknowledgements(
    authorized: tuple[ArmMEClient, Mock], payload: object
) -> None:
    """Reject malformed Close replies rather than guessing success."""
    client, request = authorized
    request.side_effect = [_reply(payload)]

    with pytest.raises(ArmMERequestError, match="DeviceConnection/Close") as exc:
        client.close_connection(_DEVICE.device_id)

    _assert_no_credential(exc.value)
    assert _operations(request) == ["Close"]


@pytest.mark.parametrize("succeeded", [True, False], ids=["confirmed", "rejected"])
def test_close_connection_preserves_reported_result(
    authorized: tuple[ArmMEClient, Mock], succeeded: bool
) -> None:
    """Preserve the boolean result the panel returned for Close."""
    client, request = authorized
    request.side_effect = [
        _reply({"Succeeded": succeeded, "Message": "fixture", "CustomErrorCode": 5})
    ]

    result = client.close_connection(_DEVICE.device_id)

    assert result.succeeded is succeeded
    assert result.message == "fixture"
    assert result.custom_error_code == 5
    request.assert_called_once_with(
        "POST",
        "https://example.invalid/api/DeviceConnection/Close",
        timeout=client.timeout,
        json={"deviceId": 2, "MobileClientId": "fixture"},
        headers={"Content-Type": "application/json"},
    )


def test_panel_session_yields_confirmed_open_and_closes(
    authorized: tuple[ArmMEClient, Mock],
) -> None:
    """Yield the confirmed Open result and close when the context exits."""
    client, request = authorized
    request.side_effect = [
        _reply({"Succeeded": True, "VersionNumber": "fixture-firmware"}),
        _reply({"Succeeded": True}),
    ]

    with client.panel_session(
        _DEVICE,
        "fixture-code",
        app_version="fixture-version",
        longitude=1.0,
        latitude=2.0,
        accuracy=3.0,
        session_id=_SESSION,
    ) as (sid, info):
        assert _operations(request) == ["Open"]
        assert sid == _SESSION
        assert info.version_number == "fixture-firmware"
        assert info.succeeded is True

    assert _operations(request) == ["Open", "Close"]
    open_payload = request.call_args_list[0].kwargs["json"]
    assert json.loads(open_payload["data"]) == {"appVersion": "fixture-version"}
    assert (
        open_payload["Longitude"],
        open_payload["Latitude"],
        open_payload["Accuracy"],
    ) == (
        1.0,
        2.0,
        3.0,
    )


def test_panel_session_preserves_body_error_when_close_is_rejected(
    authorized: tuple[ArmMEClient, Mock], caplog: pytest.LogCaptureFixture
) -> None:
    """Keep the context body error visible if Close also fails."""
    client, request = authorized
    request.side_effect = [
        _reply({"Succeeded": True}),
        _reply({"Succeeded": False, "Message": _SECRET}),
    ]
    original = RuntimeError("fixture read error")

    with (
        pytest.raises(RuntimeError, match="fixture read error") as exc,
        client.panel_session(_DEVICE, "fixture-code", session_id=_SESSION),
    ):
        raise original

    assert exc.value is original
    assert _operations(request) == ["Open", "Close"]
    assert "Could not confirm closing connection" in caplog.text
    assert _SECRET not in caplog.text


def test_panel_session_does_not_close_an_unconfirmed_open(
    authorized: tuple[ArmMEClient, Mock],
) -> None:
    """Skip cleanup when entering the session failed."""
    client, request = authorized
    request.side_effect = [_reply({"Succeeded": False})]

    with (
        pytest.raises(ArmMERequestError, match="DeviceConnection/Open"),
        client.panel_session(_DEVICE, "fixture-code", session_id=_SESSION),
    ):
        pytest.fail("Unconfirmed session was yielded")

    assert _operations(request) == ["Open"]
