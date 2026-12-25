"""Check public control preflight and identity helpers without making requests."""

from dataclasses import replace

from pyfskelec import (
    DeviceCapability,
    DeviceProperties,
    DeviceSummary,
    PartitionAccess,
    bypass_blocked_reason,
    control_blocked_reason,
    valid_panel_code,
)

_DEVICE = DeviceSummary.from_json(
    {"DeviceId": 42, "DeviceTypeId": 7, "Enabled": True, "IsRest": True}
)
_CAP = DeviceCapability.from_json(
    {
        "DeviceTypeId": 7,
        "Partitions": 2,
        "ZoneBypass": True,
        "ZoneStatus": True,
        "Zones": 4,
    }
)


def test_control_eligibility() -> None:
    """Explain why a device, partition or account cannot issue controls."""
    assert control_blocked_reason(_DEVICE, _CAP, 1) is None
    assert (
        control_blocked_reason(replace(_DEVICE, enabled=False), _CAP, 1)
        == "device_disabled"
    )
    assert (
        control_blocked_reason(replace(_DEVICE, is_rest=None), _CAP, 1)
        == "https_device_not_confirmed"
    )
    assert (
        control_blocked_reason(_DEVICE, replace(_CAP, device_type_id=8), 1)
        == "device_type_mismatch"
    )
    assert (
        control_blocked_reason(_DEVICE, replace(_CAP, rest_api=False), 1)
        == "rest_api_disabled"
    )
    assert (
        control_blocked_reason(_DEVICE, replace(_CAP, has_panel=False), 1)
        == "panel_not_present"
    )
    for value in (True, 0, 3):
        assert (
            control_blocked_reason(_DEVICE, _CAP, value) == "partition_not_controllable"
        )
    limited = replace(_DEVICE, partition_access=[PartitionAccess(1, 1)])
    assert control_blocked_reason(limited, _CAP, 2) == "partition_not_in_access_list"
    assert control_blocked_reason(limited, _CAP, 1) is None


def test_bypass_eligibility() -> None:
    """Require both zone status and bypass support for bypass controls."""
    assert bypass_blocked_reason(_CAP) is None
    assert (
        bypass_blocked_reason(replace(_CAP, zone_bypass=False))
        == "zone_bypass_not_advertised"
    )
    assert (
        bypass_blocked_reason(replace(_CAP, zone_status=False))
        == "zone_status_not_advertised"
    )
    assert bypass_blocked_reason(replace(_CAP, zones=0)) == "zone_count_missing"


def test_panel_code_format_preserves_zeroes() -> None:
    """Accept numeric codes without losing leading zeroes."""
    assert valid_panel_code("0001")
    for code in (None, False, 1234, "", " 0001", "\uff11\uff12\uff13\uff14", "0001\n"):
        assert not valid_panel_code(code)


def test_names_require_matching_identity() -> None:
    """Return labels only for the requested device identity."""
    props = DeviceProperties.from_json(
        {"DeviceId": 42, "DeviceConfig": '{"ZoneNames":{"1":"Gate"}}'}
    )
    assert props.names_for(42).zone_names == {"1": "Gate"}
    assert props.names_for(43).zone_names == {}
    assert replace(props, device_id=0).names_for(0).zone_names == {}
    assert replace(props, device_id=1).names_for(True).zone_names == {}
