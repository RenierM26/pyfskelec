"""Offline tests for the client APIs used by Home Assistant."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
import requests

from pyfskelec import (
    ApiFailure,
    ArmMEClient,
    ArmMERequestError,
    DeviceConfigNames,
    PartitionStatus,
    ZoneStatus,
)


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[ArmMEClient]:
    """Make any unmocked HTTP request fail before reaching the network."""

    def unexpected_request(*args: object, **kwargs: object) -> None:
        pytest.fail("Unit tests must not make real HTTP requests")

    with requests.Session() as session:
        monkeypatch.setattr(session, "request", unexpected_request)
        yield ArmMEClient(
            base_url="https://example.invalid",
            client_id="test-client",
            client_secret="unused",
            session=session,
        )


def test_device_discovery(client: ArmMEClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        client,
        "get_json",
        lambda _: [
            {"DeviceId": 2, "Name": "Example", "SerialNo": "001"},
            {"DeviceId": 3, "Name": "Other", "SerialNo": "002"},
        ],
    )

    first, second = client.list_devices()
    assert (first.device_id, first.name, first.serial_no) == (2, "Example", "001")
    assert client.get_device_by_id(3) == second
    assert client.get_device_by_serial("001") == first
    assert client.get_device_by_id(4) is None


def test_device_discovery_rejects_wrong_payload_shape(
    client: ArmMEClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client, "get_json", lambda _: {"devices": []})

    with pytest.raises(ArmMERequestError, match="Unexpected device list payload"):
        client.list_devices()


def test_device_properties_preserve_config_names(
    client: ArmMEClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        client,
        "get_json",
        lambda _: {
            "DeviceId": 2,
            "DeviceConfig": (
                '{"DeviceName": "Example", "ZoneNames": {"1": "Entry"}, '
                '"PartitionNames": {"1": "Downstairs"}}'
            ),
            "Network": 0,
            "SS1": 0,
        },
    )

    properties = client.get_device_properties(2)

    assert properties.device_id == 2
    assert properties.network == 0
    assert properties.ss1 == 0.0
    assert properties.names.device_name == "Example"
    assert properties.names.zone_names == {"1": "Entry"}
    assert properties.names.partition_names == {"1": "Downstairs"}


@pytest.mark.parametrize(
    "raw",
    [None, "", "{", "{}", "null", "[]", '"not an object"', "0", "false"],
    ids=[
        "none",
        "empty",
        "invalid",
        "object",
        "null",
        "array",
        "string",
        "int",
        "bool",
    ],
)
def test_device_properties_default_when_config_names_unavailable(
    client: ArmMEClient, monkeypatch: pytest.MonkeyPatch, raw: str | None
) -> None:
    monkeypatch.setattr(
        client, "get_json", lambda _: {"DeviceId": 2, "DeviceConfig": raw}
    )

    properties = client.get_device_properties(2)

    assert properties.device_id == 2
    assert properties.names == DeviceConfigNames(
        None, {}, {}, None, None, None, None, None
    )


def test_partition_and_zone_payloads_keep_reported_state(
    client: ArmMEClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        client, "get_json", lambda _: [{"AwayArmed": True, "Alarmed": False}]
    )
    assert client.partition_status_all(1, 2, "fixture", session_id="fixture") == [
        PartitionStatus(
            ac_fail=False, away_armed=True, stay_armed1=False, alarmed=False
        )
    ]

    monkeypatch.setattr(
        client, "get_json", lambda _: [{"IsActive": False, "Bypassed": True}]
    )
    assert client.zone_status(1, 2, "fixture", 1, session_id="fixture") == [
        ZoneStatus(is_active=False, bypassed=True)
    ]


def test_status_failure_stays_distinct_from_an_empty_status_list(
    client: ArmMEClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client, "get_json", lambda _: [])
    assert client.partition_status_all(1, 2, "fixture", session_id="fixture") == []

    monkeypatch.setattr(
        client,
        "get_json",
        lambda _: {"Succeeded": False, "CustomErrorCode": 0, "Message": "Unavailable"},
    )
    assert client.partition_status_all(
        1, 2, "fixture", session_id="fixture"
    ) == ApiFailure(
        succeeded=False,
        apn_error_code=None,
        custom_error_code=0,
        message="Unavailable",
        level=None,
    )
