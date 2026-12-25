"""Conservative alarm-state interpretation for HTTPS and MQTT reports."""

from __future__ import annotations

import json

import pytest

from pyfskelec import AlarmState, DeviceCapability, PartitionStatus
from pyfskelec._armme_mqtt import ArmMEFeed

_OFF = {"AwayArmed": False, "Alarmed": False, "StayArmed1": False, "SleepArmed": False}


@pytest.mark.parametrize(
    ("flags", "state"),
    [
        ({}, AlarmState.DISARMED),
        ({"AwayArmed": True}, AlarmState.ARMED_AWAY),
        ({"StayArmed1": True}, AlarmState.ARMED_STAY),
        ({"StayArmed2": 1}, AlarmState.ARMED_STAY),
        ({"SleepArmed": True}, AlarmState.ARMED_SLEEP),
        ({"ExitDelay": True, "AwayArmed": True}, AlarmState.ARMING),
        ({"ArmFail": True}, AlarmState.ARM_FAILED),
        ({"Alarmed": True, "ExitDelay": True}, AlarmState.TRIGGERED),
        ({"SilentAlarmed": True, "ArmFail": True}, AlarmState.TRIGGERED),
        ({"StayArmed2": True, "StayArmed1": True}, AlarmState.UNKNOWN),
        ({"StayArmed2": True, "SleepArmed": True}, AlarmState.UNKNOWN),
        ({"AwayArmed": True, "SleepArmed": True}, AlarmState.UNKNOWN),
        ({"AwayArmed": True, "ArmFail": True}, AlarmState.UNKNOWN),
        ({"ExitDelay": True, "ArmFail": True}, AlarmState.UNKNOWN),
        ({"StayArmed2": None}, AlarmState.UNKNOWN),
        ({"StayArmed3": False}, AlarmState.UNKNOWN),
        ({"SleepArmed": None}, AlarmState.UNKNOWN),
    ],
)
def test_reported_modes(flags: dict[str, object], state: AlarmState) -> None:
    """Map reported partition flags to the corresponding alarm state."""
    assert PartitionStatus.from_json({**_OFF, **flags}).alarm_state is state


def test_stay_presence_affects_equality_but_keeps_legacy_bool() -> None:
    """Preserve the legacy boolean while tracking whether stay mode was reported."""
    missing = PartitionStatus.from_json(
        {k: v for k, v in _OFF.items() if k != "StayArmed1"}
    )
    explicit = PartitionStatus.from_json(_OFF)
    assert missing.stay_armed1 is explicit.stay_armed1 is False
    assert not missing.stay_armed1_reported and explicit.stay_armed1_reported
    assert missing.alarm_state is AlarmState.UNKNOWN
    assert explicit.alarm_state is AlarmState.DISARMED
    assert missing != explicit
    assert PartitionStatus.from_json(
        {**_OFF, "StayArmed1": 1, "StayArmed3": True}
    ).active_stay_profiles == {1, 3}


def test_advertised_modes_must_be_accounted_for() -> None:
    """Do not infer disarmed when a supported mode is unreported."""
    secondary = DeviceCapability.from_json({"SleepArm": True, "StayArms": 2})
    assert (
        PartitionStatus.from_json(_OFF).alarm_state_for(secondary) is AlarmState.UNKNOWN
    )
    complete = PartitionStatus.from_json({**_OFF, "StayArmed2": False})
    assert complete.alarm_state_for(secondary) is AlarmState.DISARMED
    no_sleep = DeviceCapability.from_json({"SleepArm": False, "StayArms": 1})
    row = PartitionStatus.from_json(
        {k: v for k, v in _OFF.items() if k != "SleepArmed"}
    )
    assert row.alarm_state is AlarmState.UNKNOWN
    assert row.alarm_state_for(no_sleep) is AlarmState.DISARMED
    assert row.alarm_state_for(secondary) is AlarmState.UNKNOWN


@pytest.mark.parametrize(
    ("mask", "state"),
    [
        (0, AlarmState.DISARMED),
        (0x01, AlarmState.ARMED_AWAY),
        (0x04, AlarmState.ARMED_STAY),
        (0x08, AlarmState.UNKNOWN),  # the app maps this bit to both Stay 2 and Sleep
        (0x40, AlarmState.ARMED_SLEEP),
        (0x80, AlarmState.ARM_FAILED),
        (0x201, AlarmState.TRIGGERED),
    ],
)
def test_mqtt_uses_same_interpretation(mask: int, state: AlarmState) -> None:
    """Interpret MQTT modes consistently with the HTTPS status model."""
    report = ArmMEFeed(42, "123", panel=True).decode(
        "Dev/ArmMe/v1/Out/123/Panel",
        json.dumps({"PST": [{"IND": 1, "STA": mask}]}).encode(),
    )
    assert report is not None
    partition = report.partitions[1]
    assert partition.stay_armed1_reported
    assert partition.alarm_state is state
    if mask == 0x08:
        assert partition.active_stay_profiles == {2}
        assert partition.sleep_armed is True
