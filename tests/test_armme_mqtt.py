"""ArmME 5.2.9 v1 message replay; no app files, real serials or accounts."""

from __future__ import annotations

import json

import pytest

from pyfskelec import ArmMERequestError
from pyfskelec._armme_mqtt import ArmMEFeed

_PANEL = "Dev/ArmMe/v1/Out/123/Panel"
_STATUS = "Dev/ArmMe/v1/Out/123/Status"


@pytest.mark.parametrize(
    ("mask", "name"),
    [
        (0x01, "away_armed"),
        (0x02, "away_armed"),
        (0x04, "stay_armed1"),
        (0x08, "sleep_armed"),
        (0x40, "sleep_armed"),
        (0x80, "arm_failed"),
        (0x100, "alarmed"),
        (0x200, "panic_alarmed"),
        (0x400, "silent_alarmed"),
        (0x800, "burglar_alarmed"),
        (0x1000, "medical_alarmed"),
        (0x2000, "other_alarmed"),
        (0x4000, "other_alarmed"),
        (0x8000, "not_ready_status"),
        (0x40000, "ac_fail"),
        (0x80000, "battery_failure"),
    ],
)
def test_partition_flags(mask: int, name: str) -> None:
    """Decode the selected partition bit without changing another partition."""
    feed = ArmMEFeed(42, "123", panel=True)
    data = {"PST": [{"IND": 4, "STA": mask}, {"IND": 1, "STA": 0}]}
    state = feed.decode(_PANEL, json.dumps(data).encode())
    assert state is not None
    assert state.partitions[4].status == mask
    assert getattr(state.partitions[4], name) is True
    assert getattr(state.partitions[1], name) is False
    assert state.partitions[4].alarmed == (name == "alarmed")


@pytest.mark.parametrize(("word", "index"), [(8, 2), (16, 3), (32, 4)])
def test_partial_arm_indices(word: int, index: int) -> None:
    """Map a partial-arm bit to its one-based profile number."""
    feed = ArmMEFeed(42, "123", panel=True)
    state = feed.decode(_PANEL, json.dumps({"PST": [{"IND": 1, "STA": word}]}).encode())
    assert state is not None
    flags = state.partitions[1].additional_stay_armed
    assert [key for key, value in flags.items() if value] == [index]


@pytest.mark.parametrize(
    ("word", "name"),
    [
        (1, "is_active"),
        (2, "alarmed"),
        (4, "manual_bypassed"),
        (8, "auto_bypassed"),
        (16, "battery_low"),
        (32, "tamper"),
        (64, "supervision_fault"),
    ],
)
def test_zone_flags(word: int, name: str) -> None:
    """Preserve the zone word and derive only the flags it reports."""
    feed = ArmMEFeed(42, "123", panel=True)
    state = feed.decode(_PANEL, json.dumps({"ZST": [{"IND": 9, "STA": word}]}).encode())
    assert state is not None
    zone = state.zones[9]
    assert getattr(zone, name) is True
    assert zone.status == word
    assert zone.bypassed == (word in (4, 8))
    assert zone.armed is None and zone.supervision is None


@pytest.mark.parametrize(
    "invalid",
    [
        b"\xff",
        b"not json",
        b"[]",
        b'{"PST":{}}',
        b'{"ZST":[null]}',
        b'{"PST":[{"IND":2,"STA":true}]}',
        b'{"PST":[{"IND":1,"STA":1}],"ZST":[{"IND":2}]}',
        b'{"ZST":[{"IND":true,"STA":1}]}',
        b'{"ZST":[{"IND":0,"STA":1}]}',
        b'{"ZST":[{"IND":1,"STA":-1}]}',
        b'{"ZST":[{"IND":2,"STA":0},{"IND":2,"STA":1}]}',
        b'{"ZST":[{"IND":1,"STA":0,"STA":1}]}',
        b'{"PST":[],"ZST":[]}',
        b'{"CMD":{"ACT":true}}',
    ],
)
def test_malformed_delta_is_atomic_and_does_not_stop_reception(invalid: bytes) -> None:
    """Discard a malformed delta without corrupting the next valid update."""
    feed = ArmMEFeed(42, "123", panel=True)
    assert feed.decode(_PANEL, b'{"ZST":[{"IND":1,"STA":3}]}') is not None
    assert feed.decode(_PANEL, invalid) is None
    state = feed.decode(_PANEL, b'{"PST":[{"IND":3,"STA":0}]}')
    assert state is not None and set(state.partitions) == {3}
    assert set(state.zones) == {1} and state.zones[1].status == 3


def test_communicator_preserves_unreported_values_and_rejects_mistyped_flags() -> None:
    """Merge sparse communicator data without coercing invalid flags."""
    feed = ArmMEFeed(42, "123", panel=False)
    data = b'{"VBA":10,"VUS":5,"GSS":-3,"GCM":"4G","GNW":"test","PAN":"ready","WIC":true,"WIS":false,"ALI":1,"I7H":false,"O2A":true,"Z2A":true}'
    assert feed.decode(_STATUS, data)
    assert feed.decode(_STATUS, b'{"VBA":11,"I7H":0}') is None
    assert feed.decode(_STATUS, b'{"VIN":false}') is None
    assert feed.decode(_STATUS, b'{"WIC":null}') is None
    assert feed.decode(_PANEL, b'{"PST":[{"IND":1,"STA":0}]}') is None
    state = feed.decode(_STATUS, b'{"I1H":true,"I8H":true,"O2A":false}')
    assert state is not None and not state.zones
    com = state.communicator
    assert com.inputs == {1: True, 7: False}
    assert com.outputs == {2: False}
    assert com.zones == {2: True}
    assert com.voltage is None and com.voltage_battery == 10 and com.voltage_usb == 5
    assert (com.gsm_signal_strength, com.gsm_carrier_mode, com.gsm_carrier) == (
        -3,
        "4G",
        "test",
    )
    assert com.wifi_connected and not com.wifi_server
    assert com.active_link == 1 and com.panel_serial_state == "ready"


def test_connection_without_state_is_not_a_snapshot() -> None:
    """Wait for actual state rather than treating connection as a snapshot."""
    feed = ArmMEFeed(42, "123", panel=True)
    assert feed.decode(_PANEL, b'{"CON":{"STA":true}}') is None
    assert feed.decode(_PANEL, b'{"CON":{"STA":true,"ERR":2}}') is None
    with pytest.raises(ArmMERequestError, match="refused"):
        feed.decode(_PANEL, b'{"CON":{"ERR":2}}')
