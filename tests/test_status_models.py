"""Exercise the app-observed status fields with synthetic responses."""

from __future__ import annotations

from io import BytesIO
import json
from unittest.mock import Mock

import pytest
import requests

from pyfskelec import (
    ArmMEClient,
    ArmMERequestError,
    ComStatus,
    PartitionStatus,
    ZoneStatus,
)

_PARTITION = {"AwayArmed": False, "Alarmed": False}
_ZONE = {"IsActive": True, "Bypassed": False}
_PANEL_CODE = "fixture-panel-code"
_SESSION_ID = "fixture-session"


@pytest.fixture
def client() -> ArmMEClient:
    """Use a non-routable base URL; every response is mocked."""
    return ArmMEClient(
        "https://example.invalid",
        client_id="fixture-client",
        client_secret="unused",
    )


def test_partition_keeps_additional_reported_states() -> None:
    """Preserve additional partition status flags in the parsed model."""
    status = PartitionStatus.from_json(
        {
            **_PARTITION,
            "StayArmed1": 0,
            "StayArmed2": True,
            "StayArmed3": False,
            "StayArmed12": None,
            "StayArmed0": "ignored",
            "StayArmed01": "ignored",
            "StayArmedUnknown": "ignored",
            "SleepArmed": 1,
            "NotReadyStatus": False,
            "PanicAlarmed": None,
            "SilentAlarmed": False,
            "BurglarAlarmed": True,
            "MedicalAlarmed": True,
            "OtherAlarmed": False,
        }
    )

    assert status.stay_armed1 is False
    assert status.additional_stay_armed == {2: True, 3: False, 12: None}
    assert status.sleep_armed is True
    assert status.not_ready_status is False
    assert status.panic_alarmed is None
    assert status.silent_alarmed is False
    assert status.burglar_alarmed is True
    assert status.medical_alarmed is True
    assert status.other_alarmed is False


def test_partition_keeps_legacy_construction_and_missing_defaults() -> None:
    """Keep older partition constructors compatible with optional fields."""
    status = PartitionStatus.from_json(_PARTITION)

    assert status == PartitionStatus(False, False, False, False)
    assert hash(status) == hash(PartitionStatus(False, False, False, False))
    assert status.additional_stay_armed == {}
    assert status.sleep_armed is None
    assert status.not_ready_status is None
    assert status.burglar_alarmed is None


@pytest.mark.parametrize(
    "field", ["SleepArmed", "NotReadyStatus", "StayArmed2", "OtherAlarmed"]
)
def test_partition_rejects_malformed_additional_flags(
    client: ArmMEClient, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    """Reject malformed optional partition flags rather than coercing them."""
    monkeypatch.setattr(
        client, "get_json", lambda _: [{**_PARTITION, field: _PANEL_CODE}]
    )

    with pytest.raises(
        ArmMERequestError,
        match="Unexpected /api/AlarmSystem/PartitionStatusAll payload",
    ) as err:
        client.partition_status_all(1, 2, _PANEL_CODE, session_id=_SESSION_ID)

    assert _PANEL_CODE not in str(err.value)


def test_zone_keeps_additional_reported_states() -> None:
    """Preserve additional zone state when the panel supplies it."""
    status = ZoneStatus.from_json(
        {
            **_ZONE,
            "Alarmed": True,
            "Tamper": False,
            "Armed": 1,
            "Supervision": 0,
            "SupervisionFault": None,
            "AutoBypassed": False,
            "ManualBypassed": True,
            "Status": 0,
        }
    )

    assert status.is_active is True
    assert status.bypassed is False
    assert status.alarmed is True
    assert status.tamper is False
    assert status.armed is True
    assert status.supervision is False
    assert status.supervision_fault is None
    assert status.auto_bypassed is False
    assert status.manual_bypassed is True
    assert type(status.status) is int and status.status == 0


def test_zone_keeps_legacy_construction_and_missing_defaults() -> None:
    """Leave new zone fields optional for older callers and responses."""
    status = ZoneStatus.from_json({**_ZONE, "Status": None})

    assert status == ZoneStatus(True, False)
    assert status.alarmed is None
    assert status.armed is None
    assert status.supervision is None
    assert status.manual_bypassed is None
    assert status.status is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("Tamper", "false"),
        ("ManualBypassed", 2),
        ("Status", True),
        ("Status", "1"),
        ("Status", 1.0),
    ],
)
def test_zone_rejects_malformed_additional_fields(
    client: ArmMEClient, monkeypatch: pytest.MonkeyPatch, field: str, value: object
) -> None:
    """Reject invalid values in optional zone fields."""
    monkeypatch.setattr(client, "get_json", lambda _: [{**_ZONE, field: value}])

    with pytest.raises(
        ArmMERequestError, match="Unexpected /api/AlarmSystem/ZoneStatus payload"
    ):
        client.zone_status(1, 2, _PANEL_CODE, 1, session_id=_SESSION_ID)


@pytest.mark.parametrize("voltage", [None, "12.7", 12.7])
def test_get_com_status_returns_typed_flags_without_changing_the_request(
    client: ArmMEClient, monkeypatch: pytest.MonkeyPatch, voltage: str | float | None
) -> None:
    """Decode communicator flags without changing the request on the wire."""
    get_json = Mock(
        return_value={
            "AcFail": False,
            "Inputs": [True, False],
            "Outputs": [False, True],
            "SystemVoltage": voltage,
            "VersionNumber": "1.2",
        }
    )
    monkeypatch.setattr(client, "get_json", get_json)

    status = client.get_com_status(1, 2, _PANEL_CODE, rep=3, session_id=_SESSION_ID)

    assert status == ComStatus(False, [True, False], [False, True], voltage, "1.2")
    get_json.assert_called_once_with(
        "/api/AlarmSystem/ComStatus/1/2/fixture-client/3/fixture-session"
    )


@pytest.mark.parametrize(
    "payload", [{}, {"AcFail": None, "Inputs": None, "Outputs": None}]
)
def test_get_com_status_keeps_legacy_defaults(
    client: ArmMEClient, monkeypatch: pytest.MonkeyPatch, payload: object
) -> None:
    """Keep legacy communicator defaults for missing fields."""
    monkeypatch.setattr(client, "get_json", lambda _: payload)

    assert client.get_com_status(
        1, 2, _PANEL_CODE, session_id=_SESSION_ID
    ) == ComStatus(False, [], [], None, None)


@pytest.mark.parametrize(
    "payload",
    [
        [_PANEL_CODE],
        {"AcFail": "false"},
        {"AcFail": 1},
        {"AcFail": True, "Inputs": "01"},
        {"Inputs": {}},
        {"Inputs": [True, None]},
        {"Outputs": [False, 0]},
        {"Outputs": [False, _PANEL_CODE]},
        {"Succeeded": False, "Message": _PANEL_CODE},
    ],
)
def test_get_com_status_rejects_bad_shapes_with_a_safe_error(
    client: ArmMEClient, monkeypatch: pytest.MonkeyPatch, payload: object
) -> None:
    """Reject malformed communicator data without exposing its contents."""
    monkeypatch.setattr(client, "get_json", lambda _: payload)

    with pytest.raises(
        ArmMERequestError, match=r"^Unexpected /api/AlarmSystem/ComStatus payload$"
    ) as err:
        client.get_com_status(1, 2, _PANEL_CODE, session_id=_SESSION_ID)

    assert _PANEL_CODE not in str(err.value)
    assert err.value.__context__ is None


def test_get_com_status_http_error_hides_identifiers_and_response_body(
    client: ArmMEClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep device identifiers and HTTP bodies out of communicator errors."""
    token_reply = requests.Response()
    token_reply.status_code = 200
    token_reply.raw = BytesIO(b'{"access_token": "fixture-only"}')
    token_reply.encoding = "utf-8"
    response = requests.Response()
    response.status_code = 409
    response.raw = BytesIO(json.dumps({"Message": _PANEL_CODE}).encode())
    response.encoding = "utf-8"
    monkeypatch.setattr(client.s, "request", Mock(side_effect=[token_reply, response]))
    client.login_password("fixture-user", "unused")

    with pytest.raises(
        ArmMERequestError, match=r"^GET /api/AlarmSystem/ComStatus -> 409 Conflict$"
    ) as err:
        client.get_com_status(1, 2, _PANEL_CODE, session_id=_SESSION_ID)

    assert _PANEL_CODE not in str(err.value)
    assert _SESSION_ID not in str(err.value)
