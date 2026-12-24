"""Safety regressions for status, capability and action flags."""

from __future__ import annotations

from collections.abc import Iterator
from io import BytesIO
import json
from unittest.mock import Mock

import pytest
import requests

from pyfskelec import (
    ArmMEClient,
    ArmMERequestError,
    DeviceCapability,
    PartitionStatus,
    ZoneStatus,
)


def _response(data: object, status: int = 200) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response.raw = BytesIO(json.dumps(data).encode())
    return response


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[ArmMEClient, Mock]]:
    with requests.Session() as session:
        request = Mock(return_value=_response({"access_token": "demo", "refresh_token": "refresh"}))
        monkeypatch.setattr(session, "request", request)
        client = ArmMEClient("https://fixture.invalid", client_secret="fixture", session=session)
        client.login_password("demo", "demo")
        request.reset_mock()
        yield client, request


@pytest.mark.parametrize(
    ("wire", "expected"), [(True, True), (False, False), (0, False), (1, True)]
)
def test_explicit_binary_flags(
    transport: tuple[ArmMEClient, Mock], wire: object, expected: bool
) -> None:
    client, request = transport
    request.return_value = _response({"SleepArm": wire, "ZoneBypass": wire, "PanelOutputSet": wire})
    capability = client.get_device_capability(42)
    assert capability.sleep_arm is capability.zone_bypass is capability.panel_output_set is expected
    request.return_value = _response({"Succeeded": wire})
    assert client.away_arm(7, 42, "1234", partition=1, session_id="fixture").succeeded is expected


@pytest.mark.parametrize("wire", ["false", "0", "true", "1", 2, -1, 1.0, [], {}])
def test_malformed_flags_never_authorize_or_acknowledge(
    transport: tuple[ArmMEClient, Mock], wire: object
) -> None:
    client, request = transport
    for name in ("SleepArm", "ZoneBypass", "PanelOutputSet", "Disarm", "RestApi", "HasPanel"):
        request.return_value = _response({name: wire})
        with pytest.raises(ArmMERequestError, match="GetDeviceCapability"):
            client.get_device_capability(42)
    request.return_value = _response({"Succeeded": wire, "Message": "secret"})
    with pytest.raises(ArmMERequestError, match="AwayArm") as error:
        client.away_arm(7, 42, "1234", partition=1, session_id="fixture")
    assert "secret" not in str(error.value)


def test_low_level_bypass_requires_an_explicit_boolean(transport: tuple[ArmMEClient, Mock]) -> None:
    client, request = transport
    with pytest.raises(ValueError, match="boolean"):
        client.set_zone_bypass(
            7, 42, "1234", partition=1, zone=1, bypass=json.loads('"false"'), session_id="fixture"
        )
    request.assert_not_called()


def test_absent_capabilities_do_not_enable_features() -> None:
    caps = DeviceCapability.from_json({"SleepArm": None})
    assert not caps.sleep_arm and not caps.zone_bypass and caps.has_panel is None


@pytest.mark.parametrize("status", [401, 307, 308])
def test_panel_writes_never_redirect_or_replay(
    transport: tuple[ArmMEClient, Mock], status: int
) -> None:
    client, request = transport
    request.return_value = _response({"Message": "private"}, status)
    with pytest.raises(ArmMERequestError):
        client.disarm(7, 42, "1234", partition=1, session_id="fixture")
    request.assert_called_once()
    assert request.call_args.kwargs["allow_redirects"] is False


@pytest.mark.parametrize(
    ("wire", "expected"), [(True, True), (False, False), (1, True), (0, False), (None, None)]
)
def test_rest_diagnostic_flags(wire: object, expected: bool | None) -> None:
    partition = PartitionStatus.from_json(
        {
            "AwayArmed": False,
            "Alarmed": False,
            "ArmFail": wire,
            "BattFail": wire,
            "ResetRequired": wire,
            "ExitDelay": wire,
        }
    )
    zone = ZoneStatus.from_json({"IsActive": False, "Bypassed": False, "BattLow": wire})
    assert partition.arm_failed is partition.battery_failure is expected
    assert partition.reset_required is partition.exit_delay is expected
    assert zone.battery_low is expected
    legacy = PartitionStatus.from_json({"AwayArmed": False, "Alarmed": False})
    assert (
        legacy.arm_failed
        is legacy.battery_failure
        is legacy.reset_required
        is legacy.exit_delay
        is None
    )
    assert ZoneStatus.from_json({"IsActive": False, "Bypassed": False}).battery_low is None


@pytest.mark.parametrize("name", ["ArmFail", "BattFail", "ResetRequired", "ExitDelay", "BattLow"])
def test_do_not_guess_status_types(name: str) -> None:
    with pytest.raises(ValueError, match=name):
        if name == "BattLow":
            ZoneStatus.from_json({"IsActive": True, "Bypassed": False, name: "false"})
        else:
            PartitionStatus.from_json({"AwayArmed": False, "Alarmed": False, name: "false"})
