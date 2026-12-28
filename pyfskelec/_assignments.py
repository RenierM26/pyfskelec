"""Read-only partition assignment policy for HTTPS snapshots."""

from __future__ import annotations

from ._controls import control_blocked_reason, valid_panel_code
from ._protocol import _ZONE_PARTITION_STATUS
from .exceptions import ArmMERequestError
from .models import DeviceCapability, DeviceSummary, ZoneAssignments


def assignment_limit(
    device: DeviceSummary,
    capability: DeviceCapability | None,
    partition: int,
    panel_code: str,
    *,
    requested: bool,
) -> int | None:
    """Select one optional read before Open, never probe an unsupported route."""
    if type(requested) is not bool:
        raise ValueError("include_zone_assignments must be a boolean")
    if (
        not requested
        or capability is None
        or capability.zone_partition_status is not True
    ):
        return None
    if not valid_panel_code(panel_code) or any(
        type(number) is not int or number < 1
        for number in (device.device_id, device.device_type_id)
    ):
        raise ValueError("Invalid device or panel code")
    if control_blocked_reason(device, capability, partition) is not None:
        raise ArmMERequestError("Zone assignments outside available panel scope")
    return capability.zones if capability.zones > 0 else None


def assignment_path(
    device: DeviceSummary,
    panel_code: str,
    partition: int,
    client_id: str,
    session_id: str,
) -> str:
    """Read links for the same device, partition and session as ZoneStatus."""
    return (
        f"{_ZONE_PARTITION_STATUS}/{device.device_type_id}/{device.device_id}/"
        f"{panel_code}/{partition}/{client_id}/0/{session_id}"
    )


def parse_assignments(
    data: object, partition: int, limit: int
) -> ZoneAssignments | None:
    """Reject an ambiguous response as a whole; never compact zone numbers."""
    if not isinstance(data, list) or not data:
        return None
    included: set[int] = set()
    excluded: set[int] = set()
    for row in data:
        if not isinstance(row, dict) or row.get("Succeeded", True) is not True:
            return None
        target = row.get("Partition", partition)
        if type(target) is not int or target != partition:
            return None
        zone = row.get("Zone")
        member = row.get("IsInPartition")
        if type(zone) is not int:
            return None
        # Only the singleton marker can establish a fully empty partition.
        if zone == -1 and len(data) == 1 and (member is None or member is False):
            break
        if (
            not 1 <= zone <= limit
            or type(member) is not bool
            or zone in included
            or zone in excluded
        ):
            return None
        (included if member else excluded).add(zone)
    return ZoneAssignments(
        partition=partition,
        zone_count=limit,
        included=frozenset(included),
        excluded=frozenset(excluded),
    )
