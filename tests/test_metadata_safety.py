"""Device metadata and state refusals at the SDK boundary."""

import json

import pytest

from pyfskelec import (
    CommandRejectedError,
    DeviceCapability,
    DeviceConfigNames,
    DeviceProperties,
    DeviceSummary,
    PartitionStateRejectedError,
)
from pyfskelec._controls import PartitionCommand, check_acknowledgement


@pytest.mark.parametrize(
    ("key", "attr", "fallback"),
    [
        ("ZoneNames", "zone_names", {}),
        ("UserNames", "user_names", {}),
        ("PartitionNames", "partition_names", None),
        ("InputNames", "input_names", None),
        ("OutputNames", "output_names", None),
        ("ButtonNames", "button_names", None),
        ("PanelOutputNames", "panel_output_names", None),
    ],
)
@pytest.mark.parametrize("bad", [[], ["bad"], {"1": 7}, "invalid"])
def test_invalid_maps_are_isolated(
    key: str, attr: str, fallback: object, bad: object
) -> None:
    """Keep valid name maps when an unrelated map is malformed."""
    other = "ZoneNames" if key == "PartitionNames" else "PartitionNames"
    names = DeviceConfigNames.from_json_string(
        json.dumps({key: bad, other: {"2": "Valid"}})
    )
    assert names.invalid_fields == {key}
    assert getattr(names, attr) == fallback
    assert (names.zone_names if other == "ZoneNames" else names.partition_names) == {
        "2": "Valid"
    }


def test_invalid_config_and_conflicting_serial() -> None:
    """Distinguish invalid configuration from a serial mismatch."""
    assert not DeviceConfigNames.from_json_string(None).invalid_fields
    assert DeviceConfigNames.from_json_string("{").invalid_fields == {"DeviceConfig"}
    assert DeviceConfigNames.from_json_string("[]").invalid_fields == {"DeviceConfig"}
    assert DeviceConfigNames.from_json_string(
        '{"DeviceName":false}'
    ).invalid_fields == {"DeviceName"}
    assert not DeviceSummary.from_json({"SerialNo": None}).serial_no
    props = DeviceProperties.from_json(
        {
            "DeviceId": 42,
            "SerialNo": "S",
            "DeviceConfig": json.dumps({"PartitionNames": {"1": "Home"}}),
        }
    )
    assert props.names_for(42, serial_no="S").partition_names == {"1": "Home"}
    assert not props.names_for(42, serial_no="OTHER").partition_names


def test_observed_row_only_for_pre_write_refusal() -> None:
    """Attach the observed partition only to pre-write state refusals."""
    cap = DeviceCapability.from_json({"DeviceTypeId": 7, "Partitions": 1})
    row = {"Partition": 1, "AwayArmed": False, "Alarmed": True, "StayArmed1": False}
    with pytest.raises(PartitionStateRejectedError) as rejected:
        PartitionCommand(1, "away").observe([row], cap, before_write=True)
    assert rejected.value.status.alarmed
    assert isinstance(rejected.value, CommandRejectedError)
    assert "Alarmed" not in repr(rejected.value)
    with pytest.raises(CommandRejectedError) as write:
        check_acknowledgement({"Succeeded": False})
    assert not isinstance(write.value, PartitionStateRejectedError)
