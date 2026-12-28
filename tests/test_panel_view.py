"""Scoped HTTPS observations, independent of Home Assistant and network access."""

from __future__ import annotations

import asyncio
from dataclasses import replace

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest

from pyfskelec import (
    AlarmState,
    DeviceCapability,
    DeviceConfigNames,
    DeviceProperties,
    DeviceSummary,
    PanelIdentityError,
    PartitionStatus,
    ZoneAssignments,
    ZoneStatus,
    panel_inventory,
    resolve_panel_metadata,
    supported_modes,
)
from pyfskelec.async_client import (
    MonitoringSnapshot,
    PanelBatch,
    PanelView,
    wifi_scan_trace,
)

_DEVICE = DeviceSummary.from_json(
    {
        "DeviceId": 12,
        "DeviceTypeId": 9,
        "Enabled": True,
        "IsRest": True,
        "PartitionAccess": [{"Partition": 2}, {"Partition": 7}],
    }
)
_CAP = DeviceCapability.from_json(
    {
        "DeviceTypeId": 9,
        "Partitions": 8,
        "Zones": 2,
        "PartitionAllStatus": True,
        "PartitionStatus": True,
        "StayArm": True,
        "StayArms": 2,
        "AwayArm": True,
        "SleepArm": True,
        "Disarm": True,
        "ZoneStatus": True,
        "ZonePartitionStatus": True,
        "ZoneBypass": True,
    }
)
_NAMES = DeviceConfigNames.from_json_string('{"ButtonNames":{"StayArm2":"Back yard"}}')
_CLEAR = PartitionStatus.from_json(
    {
        "AwayArmed": False,
        "Alarmed": False,
        "StayArmed1": False,
        "StayArmed2": False,
        "SleepArmed": False,
    }
)
_STAY = PartitionStatus.from_json(
    {"AwayArmed": False, "Alarmed": False, "StayArmed2": True}
)
_SHORT = PartitionStatus.from_json(
    {"AwayArmed": False, "Alarmed": False, "StayArmed1": False, "SleepArmed": False}
)
_Z = ZoneStatus(True, False)
_OTHER = ZoneStatus(False, False)
_LINKS = ZoneAssignments(
    partition=7, zone_count=2, included=frozenset({1}), excluded=frozenset({2})
)


def _view() -> PanelView:
    return PanelView(
        MonitoringSnapshot(
            12,
            7,
            (),
            (_Z, _OTHER),
            None,
            None,
            None,
            False,
            scoped={7: _STAY, 2: _CLEAR},
        ),
        {2: (_OTHER,)},
        {7: _LINKS, 2: replace(_LINKS, partition=2)},
        {7: frozenset({1, 2}), 2: frozenset({1})},
        device=_DEVICE,
        capability=_CAP,
        inventory=panel_inventory(_DEVICE, _CAP, _NAMES),
    )


def test_panel_metadata() -> None:
    """Only bind serials and labels to their device."""
    properties = DeviceProperties.from_json(
        {
            "DeviceId": 12,
            "SerialNo": "late",
            "DeviceConfig": '{"ZoneNames":{"1":"Door"}}',
        }
    )
    device, names = resolve_panel_metadata(_DEVICE, properties)
    assert device.serial_no == "late" and not _DEVICE.serial_no
    assert names.zone_names and names.zone_names["1"] == "Door"
    unrelated = replace(properties, device_id=23)
    with pytest.raises(PanelIdentityError):
        resolve_panel_metadata(
            device, replace(properties, serial_no="changed"), verify_id=False
        )
    with pytest.raises(PanelIdentityError):
        resolve_panel_metadata(_DEVICE, unrelated, numeric_fallback=True)
    with pytest.raises(PanelIdentityError):
        resolve_panel_metadata(_DEVICE, replace(unrelated, serial_no=""))
    with pytest.raises(PanelIdentityError):
        resolve_panel_metadata(replace(device, enabled=False), properties)
    for bound, labels in (
        resolve_panel_metadata(_DEVICE, unrelated, verify_id=False),
        resolve_panel_metadata(
            _DEVICE, replace(unrelated, serial_no=""), numeric_fallback=True
        ),
    ):
        assert bound is _DEVICE and not labels.zone_names


def test_scoped_profiles() -> None:
    """Preserve incomplete flags, custom labels and active IDs."""
    view = _view()
    assert isinstance(view, PanelBatch)
    assert view.partition(1) is None and view.partition(True) is None
    assert set(view.partition_statuses) == {7, 2}
    row = view.partition(7)
    assert row is not None and row.alarm_state == AlarmState.ARMED_STAY
    assert row.supported_modes == {"away", "stay", "sleep", "disarm"}
    assert row.active_stay_profiles == (2,)
    assert [(p.number, p.name, p.active) for p in row.stay_profiles] == [
        (1, "Stay 1", None),
        (2, "Back yard", True),
    ]
    assert "Back yard" not in repr(row.stay_profiles)
    clear = view.partition(2)
    assert clear and clear.active_stay_profiles == ()
    short = replace(view, primary=view.primary.with_partition(7, _SHORT)).partition(7)
    assert (
        short
        and short.active_stay_profiles is None
        and short.alarm_state == AlarmState.UNKNOWN
    )
    assert row.status is _STAY
    manual = replace(view, inventory=None).partition(7)
    assert manual and not manual.stay_profiles and manual.active_stay_profiles == (2,)


def test_status_sources_and_verified_updates() -> None:
    """Never infer a missing partition or overwrite a sibling row."""
    view = _view()
    missing = replace(view.primary, scoped={7: _STAY}, single_partition=_STAY)
    assert missing.partition_status(2, {2: _CLEAR}) is None
    assert missing.partition_status(True) is None
    with pytest.raises(ValueError):
        missing.with_partition(2, _CLEAR)
    assert missing.with_partition(7, _CLEAR).single_partition is _CLEAR
    single = replace(missing, scoped=None)
    assert single.partition_status(7) is _STAY
    assert single.with_partition(7, _CLEAR).selected_partition is _CLEAR
    assert single.partition_status(2, {2: _CLEAR}) is _CLEAR
    individual = replace(view, primary=single, extra_statuses={2: _CLEAR, 5: _STAY})
    assert individual.partition_statuses == {2: _CLEAR, 7: _STAY}
    bulk = replace(single, single_partition=None, partitions=(_CLEAR, _STAY))
    assert bulk.partition_status(7) is None
    assert bulk.with_partition(2, _CLEAR).partitions == (_CLEAR, _CLEAR)
    assert bulk.partition_status(0) is None and bulk.partition_status(1) is _CLEAR


def test_zone_identity_and_partial_grants() -> None:
    """Hide unknown membership for partial grants and require positive links."""
    view = _view()
    assert view.zone_partitions(1) == (7, 2)
    assert view.zone_partitions(2) == ()
    assert view.zone(1) is _Z and view.zone(1, 7) is _Z and view.zone(1, 2) is _OTHER
    assert view.zone(2) is None and view.zone(True) is None
    assert view.can_bypass(7, 1) and not view.can_bypass(7, 2)
    assert not view.can_bypass(7, True) and not view.can_bypass(1, 1)
    missing = replace(view, assignments={7: None, 2: _LINKS})
    assert missing.zone_membership(1, 2) is None and missing.zone(1, 2) is None
    assert missing.zone(1) is None and not missing.can_bypass(7, 1)
    manual = replace(missing, inventory=None)
    assert manual.zone(1) is _Z and manual.can_bypass(7, 1)
    assert not manual.zone_partitions(1)
    revoked = replace(
        view, device=replace(_DEVICE, partition_access=_DEVICE.partition_access[:1])
    )
    assert revoked.zone_partitions(1) == (2,) and revoked.zone(1) is None
    assert revoked.partition(7) is None and not revoked.can_bypass(7, 1)
    assert not replace(view, device=replace(_DEVICE, device_id=99)).partition_statuses


def test_short_zones_never_copy_activity() -> None:
    """Keep confirmed identity only until an explicit or anonymous replacement."""
    view = _view()
    short = replace(view, extra_zones={}, identified_zones={7: frozenset({1})})
    kept = short.with_previous_zone_ids(view.identified_zones)
    assert kept.zone_partitions(1) == (7, 2) and kept.zone(1, 2) is None
    assert not kept.can_bypass(2, 1)
    anonymous = replace(short, extra_zones={2: (_OTHER,)}).with_previous_zone_ids(
        view.identified_zones
    )
    assert anonymous.zone_partitions(1) == (7,)
    unlinked = replace(short, assignments={7: _LINKS}).with_previous_zone_ids(
        view.identified_zones
    )
    assert unlinked.zone_partitions(1) == (7,)
    assert short.identified_zones == {7: {1}}


def test_mode_limits() -> None:
    """Individual reads never advertise disarm or bypass."""
    cap = replace(_CAP, partition_all_status=False)
    assert cap.single_partition_only and cap.supports_stay(2)
    assert not cap.supports_stay(True) and not cap.supports_stay(3)
    assert supported_modes(_DEVICE, cap, 2) == {"away", "stay", "sleep"}
    assert not supported_modes(_DEVICE, cap, 1)
    assert not supported_modes(_DEVICE, replace(cap, partition_status=False), 2)
    assert not supported_modes(_DEVICE, replace(cap, device_type_id=8), 2)
    assert not supported_modes(replace(_DEVICE, is_rest=None), cap, 2)
    assert not replace(_view(), capability=cap).can_bypass(7, 1)


def test_scan_trace() -> None:
    """A failed scan still counts, unrelated traffic does not."""

    async def unexpected(_request: web.Request) -> web.Response:
        return web.Response(status=503)

    async def check() -> None:
        calls: list[bool] = []
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", unexpected)
        async with (
            TestServer(app) as server,
            aiohttp.ClientSession(
                trace_configs=[wifi_scan_trace(lambda: calls.append(True))]
            ) as session,
        ):
            path = server.make_url("/api/AlarmSystem/Wifi/Scan")
            async with (
                session.get(path),
                session.post(server.make_url("/api/AlarmSystem/Wifi/GetSettings")),
            ):
                assert calls == []
            async with session.post(path) as response:
                assert response.status == 503 and calls == [True]

    asyncio.run(check())


def test_confirmed_links_refresh_on_change() -> None:
    """Neither new labels nor cached links can grant access or mask a move."""
    view = _view()
    before = replace(view)
    assert view.zone_partitions(1) == (7, 2)
    assert view.zone_partitions(True) == ()
    assert before == view and repr(before) == repr(view)
    view.identified_zones.pop(7)
    assert view.zone_partitions(1) == (2,)
    view.assignments[2] = _LINKS  # Response for the wrong partition.
    assert not view.zone_partitions(1)
    view.assignments[2] = replace(_LINKS, partition=2)
    assert view.zone_partitions(1) == (2,)
    restricted = replace(
        view, device=replace(_DEVICE, partition_access=_DEVICE.partition_access.copy())
    )
    assert restricted.zone_partitions(1) == (2,)
    restricted.device.partition_access.pop(0)
    assert not restricted.zone_partitions(1)


def test_no_links_without_assignment_support() -> None:
    """Stale evidence from a previously supported route cannot join feeds."""
    view = replace(_view(), capability=replace(_CAP, zone_partition_status=False))
    assert view.zone_partitions(1) == ()
    empty = replace(_view(), assignments={})
    assert empty.with_previous_zone_ids(view.identified_zones) is empty
    assert not empty.zone_partitions(1)
