"""Bounded HTTPS discovery from a verified device and its metadata. No I/O."""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from .exceptions import ArmMERequestError, PanelIdentityError
from .models import (
    DeviceCapability,
    DeviceConfigNames,
    DeviceProperties,
    DeviceSummary,
    PartitionStatus,
)

# Guard against corrupt counts; these are fan-out limits, not model defaults.
MAX_PARTITIONS = 64
MAX_PROFILES = 64
MAX_ZONES = 4096


@dataclass(frozen=True, slots=True)
class StayProfile:
    """One numbered action, independent of its editable display name."""

    number: int
    name: str = field(repr=False)

    def active(self, row: PartitionStatus) -> bool | None:
        """Do not turn an omitted flag into an inactive profile."""
        if self.number == 1:
            return row.stay_armed1 if row.stay_armed1_reported else None
        return row.additional_stay_armed.get(self.number)


@dataclass(frozen=True, slots=True)
class PanelInventory:
    """Declared HTTPS slots, not observed state or permission to write."""

    partitions: tuple[int, ...] = field(repr=False)
    zones: range
    profiles: tuple[StayProfile, ...]
    away: bool
    sleep: bool
    disarm: bool


def resolve_panel_metadata(
    device: DeviceSummary,
    properties: DeviceProperties,
    *,
    verify_id: bool = True,
    numeric_fallback: bool = False,
) -> tuple[DeviceSummary, DeviceConfigNames]:
    """Bind a late serial and accept names only for the requested device.

    Strict by default. Legacy callers can ignore unrelated labels or rely on
    the numeric listing when properties provide no serial. A conflicting
    serial is never accepted, even in those compatibility modes.
    """
    if not device.https_eligible:
        raise PanelIdentityError("Ineligible HTTPS device")
    if (
        device.serial_no
        and properties.serial_no
        and properties.serial_no != device.serial_no
    ):
        raise PanelIdentityError("Inconsistent serial numbers")
    if (
        type(properties.device_id) is not int
        or properties.device_id != device.device_id
    ):
        if verify_id and (not numeric_fallback or properties.serial_no):
            raise PanelIdentityError("Unexpected device ID")
        return device, DeviceConfigNames.from_json_string(None)
    if not device.serial_no and properties.serial_no:
        device = replace(device, serial_no=properties.serial_no)
    return device, properties.names_for(device.device_id, serial_no=device.serial_no)


def panel_inventory(
    device: DeviceSummary,
    capability: DeviceCapability,
    names: DeviceConfigNames | None = None,
) -> PanelInventory:
    """Enumerate original one-based targets, without using names as grants."""
    if (
        not device.https_eligible
        or not capability.matches_device(device)
        or capability.rest_api is False
        or capability.has_panel is False
    ):
        raise ArmMERequestError("Inconsistent HTTPS inventory")
    for count, limit in (
        (capability.partitions, MAX_PARTITIONS),
        (capability.zones, MAX_ZONES),
        (capability.stay_arms, MAX_PROFILES),
    ):
        if type(count) is not int or not 0 <= count <= limit:
            raise ArmMERequestError("Invalid panel capacity")
    partitions = tuple(
        n for n in range(1, capability.partitions + 1) if device.has_partition_access(n)
    )
    labels = (names.button_names if names else None) or {}
    profiles = (
        tuple(
            StayProfile(n, labels.get(f"StayArm{n}", "").strip() or f"Stay {n}")
            for n in range(1, capability.stay_arms + 1)
        )
        if capability.stay_arm
        else ()
    )
    return PanelInventory(
        partitions,
        range(1, capability.zones + 1) if capability.zone_status else range(1, 1),
        profiles,
        capability.away_arm,
        capability.sleep_arm,
        capability.disarm,
    )
