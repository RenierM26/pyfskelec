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
    """Decode the device list returned by the authenticated endpoint."""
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
    """Reject discovery responses that are not lists."""
    monkeypatch.setattr(client, "get_json", lambda _: {"devices": []})

    with pytest.raises(ArmMERequestError, match="Unexpected device list payload"):
        client.list_devices()


@pytest.mark.parametrize(
    "row",
    [
        None,
        [],
        {"DeviceId": "fixture-private-device"},
        {"DeviceId": None},
        {"DeviceId": float("inf")},
        {"PartitionAccess": {}},
        {"PartitionAccess": [{"Partition": 1}, None]},
        {"PartitionAccess": [{"Role": "fixture-private-device"}]},
    ],
    ids=[
        "null-row",
        "array-row",
        "invalid-device-id",
        "null-device-id",
        "unrepresentable-device-id",
        "partition-access-object",
        "invalid-access-row",
        "invalid-access-role",
    ],
)
def test_device_discovery_rejects_invalid_rows(
    client: ArmMEClient, monkeypatch: pytest.MonkeyPatch, row: object
) -> None:
    """Refuse malformed device rows instead of silently skipping them."""
    monkeypatch.setattr(client, "get_json", lambda _: [{"DeviceId": 2}, row])

    with pytest.raises(
        ArmMERequestError, match=r"Unexpected device list payload.*row 2"
    ) as exc:
        client.list_devices()

    assert "fixture-private-device" not in str(exc.value)
    assert exc.value.__context__ is None


@pytest.mark.parametrize(
    ("method", "value"),
    [("get_device_by_id", 2), ("get_device_by_serial", "001")],
)
def test_device_lookup_does_not_hide_a_malformed_list(
    client: ArmMEClient, monkeypatch: pytest.MonkeyPatch, method: str, value: int | str
) -> None:
    """Propagate a malformed device list rather than reporting a missing device."""
    monkeypatch.setattr(
        client, "get_json", lambda _: [{"DeviceId": 2, "SerialNo": "001"}, None]
    )

    with pytest.raises(
        ArmMERequestError, match=r"Unexpected device list payload.*row 2"
    ):
        getattr(client, method)(value)


def test_empty_device_list_is_valid(
    client: ArmMEClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Accept a successful discovery response with no devices."""
    monkeypatch.setattr(client, "get_json", lambda _: [])

    assert client.list_devices() == []
    assert client.get_device_by_id(2) is None
    assert client.get_device_by_serial("001") is None


def test_device_discovery_preserves_partition_roles_and_optional_defaults(
    client: ArmMEClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retain partition roles and defaults for omitted device fields."""
    monkeypatch.setattr(
        client,
        "get_json",
        lambda _: [
            {"DeviceId": "2", "PartitionAccess": [{"Partition": 1, "Role": "3"}]},
            {"DeviceId": 3, "PartitionAccess": None},
            {"DeviceId": 4, "PartitionAccess": []},
        ],
    )

    first, second, third = client.list_devices()
    assert first.device_id == 2
    assert [(access.partition, access.role) for access in first.partition_access] == [
        (1, 3)
    ]
    assert second.partition_access == third.partition_access == []


def test_device_properties_preserve_config_names(
    client: ArmMEClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Read the label maps embedded in the panel configuration."""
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
    """Use empty labels when device configuration is unavailable."""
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
    """Preserve the flags reported for partitions and zones."""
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
    """Distinguish a failed status request from a valid empty list."""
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
