"""Interpret HTTPS panel observations without I/O or application-specific policy."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace

from . import _wifi
from ._controls import (
    PartitionMode,
    bypass_blocked_reason,
    control_blocked_reason,
    supported_modes,
)
from .inventory import PanelInventory, StayProfile
from .models import (
    AlarmState,
    ComStatus,
    DeviceCapability,
    DeviceSummary,
    PanelHealth,
    PartitionStatus,
    ZoneAssignments,
    ZoneStatus,
    _PartitionView,
)


@dataclass(frozen=True)
class MonitoringSnapshot(_PartitionView):
    """Compare reported values, not session IDs or the time of each poll."""

    device_id: int = field(repr=False)
    partition: int
    partitions: tuple[PartitionStatus, ...]
    zones: tuple[ZoneStatus, ...]
    signal_sim1: float | None
    signal_sim2: float | None
    communicator: ComStatus | None
    communicator_cached: bool = field(compare=False)
    wifi: _wifi.WifiDiagnostics | None = None
    sigfox_enabled: bool | None = None
    health: PanelHealth = field(default_factory=PanelHealth)
    wifi_report: _wifi.WifiReport = field(default_factory=_wifi.WifiReport)
    single_partition: PartitionStatus | None = None
    zone_assignments: ZoneAssignments | None = field(default=None, repr=False)
    # A scoped batch never exposes unauthorized bulk rows through the raw tuple.
    scoped: dict[int, PartitionStatus] | None = field(default=None, repr=False)

    @property
    def partition_statuses(self) -> dict[int, PartitionStatus]:
        """Return observed, authorized rows keyed by original partition ID."""
        return (
            self.scoped.copy()
            if self.scoped is not None
            else super().partition_statuses
        )

    def partition_status(
        self, number: int, extras: Mapping[int, PartitionStatus] | None = None
    ) -> PartitionStatus | None:
        """Resolve the original one-based row, never fill a gap from another feed."""
        if type(number) is not int or number < 1:
            return None
        if self.scoped is not None:
            return self.scoped.get(number)
        if self.single_partition is not None:
            if number == self.partition:
                return self.single_partition
            return extras.get(number) if extras is not None else None
        return self.partitions[number - 1] if number <= len(self.partitions) else None

    @property
    def selected_partition(self) -> PartitionStatus | None:
        """Keep gaps in a scoped bulk response."""
        return self.partition_status(self.partition)

    def with_partition(
        self, number: int, status: PartitionStatus
    ) -> MonitoringSnapshot:
        """Replace an observed row after verification without populating a gap."""
        if self.partition_status(number) is None:
            raise ValueError("Unobserved partition")
        if self.scoped is not None:
            single = self.single_partition
            if single is not None and number == self.partition:
                single = status
            return replace(
                self, scoped={**self.scoped, number: status}, single_partition=single
            )
        if self.single_partition is not None:
            return replace(self, single_partition=status)
        return replace(
            self,
            partitions=(
                *self.partitions[: number - 1],
                status,
                *self.partitions[number:],
            ),
        )


@dataclass(frozen=True, slots=True)
class PanelBatch:
    """Single-session HTTPS observations; no guessed zone associations."""

    primary: MonitoringSnapshot
    extra_zones: dict[int, tuple[ZoneStatus, ...]] = field(repr=False)
    assignments: dict[int, ZoneAssignments | None] = field(repr=False)
    identified_zones: dict[int, frozenset[int]] = field(repr=False)


@dataclass(frozen=True, slots=True)
class StayProfileState:
    """A stable profile number with an editable label and a tri-state flag."""

    number: int
    name: str = field(repr=False)
    active: bool | None


@dataclass(frozen=True, slots=True)
class PartitionView:
    """An observed partition; capability support alone never authorizes a write."""

    number: int
    status: PartitionStatus
    capability: DeviceCapability = field(repr=False)
    supported_modes: frozenset[PartitionMode]
    profiles: tuple[StayProfile, ...] = field(repr=False)

    @property
    def alarm_state(self) -> AlarmState:
        """Report unknown instead of guessing from incomplete mode flags."""
        return self.status.alarm_state_for(self.capability)

    @property
    def stay_profiles(self) -> tuple[StayProfileState, ...]:
        """Label advertised profiles without treating an omitted flag as off."""
        return tuple(
            StayProfileState(p.number, p.name, p.active(self.status))
            for p in self.profiles
        )

    @property
    def active_stay_profiles(self) -> tuple[int, ...] | None:
        """Only report an empty set when all advertised flags are known clear."""
        active = self.status.active_stay_profiles
        if active:
            return tuple(sorted(active))
        if self.profiles and all(p.active(self.status) is False for p in self.profiles):
            return ()
        return None


@dataclass(frozen=True, slots=True, repr=False)
class _ZoneIndex:
    """Link evidence only. Grants and live activity are never cached here."""

    assignments: dict[int, ZoneAssignments | None]
    identified: dict[int, frozenset[int]]
    by_zone: dict[int, tuple[int, ...]]


@dataclass(frozen=True, slots=True, kw_only=True)
class PanelView(PanelBatch):
    """A scoped batch with metadata, also usable with individual legacy reads.

    Pass inventory for automatic discovery. Without inventory, preserve
    independent zone feeds and allow unknown membership for manual targets.
    """

    device: DeviceSummary = field(repr=False)
    capability: DeviceCapability = field(repr=False)
    inventory: PanelInventory | None = field(default=None, repr=False)
    extra_statuses: Mapping[int, PartitionStatus] = field(
        default_factory=dict, repr=False
    )

    _zone_index: _ZoneIndex | None = field(
        default=None, init=False, compare=False, repr=False
    )

    def _confirmed_links(self, inventory: PanelInventory) -> _ZoneIndex:
        # Both maps are public for compatibility. Their values are immutable;
        # a shallow snapshot also detects a replaced or removed row in place.
        index = self._zone_index
        if (
            index is not None
            and index.assignments == self.assignments
            and index.identified == self.identified_zones
        ):
            return index
        primary = self.primary.partition
        members: dict[int, list[int]] = {}
        for n in (primary, *(n for n in inventory.partitions if n != primary)):
            links = self.assignments.get(n)
            if links is None or links.partition != n:
                continue
            for zone in self.identified_zones.get(n, frozenset()) & links.included:
                if 1 <= zone <= links.zone_count:
                    members.setdefault(zone, []).append(n)
        index = _ZoneIndex(
            self.assignments.copy(),
            self.identified_zones.copy(),
            {zone: tuple(targets) for zone, targets in members.items()},
        )
        object.__setattr__(self, "_zone_index", index)
        return index

    def visible_partition(self, number: int) -> bool:
        """A bulk response cannot expand the current account's scope."""
        return (
            self.primary.device_id == self.device.device_id
            and self.capability.visible_partition(self.device, number)
            and (self.inventory is None or number in self.inventory.partitions)
        )

    @property
    def partition_statuses(self) -> dict[int, PartitionStatus]:
        """Return only observed, granted partitions, preserving their original IDs."""
        rows = self.primary.partition_statuses
        if self.primary.scoped is None and self.primary.single_partition is not None:
            rows = {**self.extra_statuses, **rows}
        return {n: row for n, row in rows.items() if self.visible_partition(n)}

    def partition(self, number: int) -> PartitionView | None:
        """Return None for a missing or unassigned partition."""
        if not self.visible_partition(number):
            return None
        row = self.primary.partition_status(number, self.extra_statuses)
        if row is None:
            return None
        return PartitionView(
            number,
            row,
            self.capability,
            supported_modes(self.device, self.capability, number),
            self.inventory.profiles if self.inventory else (),
        )

    def zone_membership(self, number: int, partition: int | None = None) -> bool | None:
        """An absent assignment or a mismatched response is not an exclusion."""
        target = self.primary.partition if partition is None else partition
        links = self.assignments.get(target)
        if (
            links is None
            or links.partition != target
            or not self.visible_partition(target)
            or type(number) is not int
            or not 1 <= number <= links.zone_count
        ):
            return None
        return links.contains(number)

    def zone_partitions(self, number: int) -> tuple[int, ...]:
        """Require both explicit identity and positive membership, primary first."""
        if (
            self.inventory is None
            or not self.capability.zone_partition_status
            or not self.assignments
            or not self.identified_zones
            or type(number) is not int
        ):
            return ()
        candidates = self._confirmed_links(self.inventory).by_zone.get(number, ())
        return tuple(n for n in candidates if self.visible_partition(n))

    def _rows(self, target: int) -> tuple[ZoneStatus, ...]:
        if target == self.primary.partition:
            return self.primary.zones
        return self.extra_zones.get(target, ())

    def zone(self, number: int, partition: int | None = None) -> ZoneStatus | None:
        """Resolve one activity reading, never substitute a sibling's row."""
        target = self.primary.partition if partition is None else partition
        if (
            type(number) is not int
            or number < 1
            or not self.visible_partition(target)
            or self.primary.partition_status(target, self.extra_statuses) is None
        ):
            return None
        member = self.zone_membership(number, target)
        if member is False or (
            self.inventory is not None
            and self.capability.zone_partition_status
            and len(self.inventory.partitions) < self.capability.partitions
            and member is not True
        ):
            return None
        rows = self._rows(target)
        return rows[number - 1] if number <= len(rows) else None

    def can_bypass(self, partition: int, zone: int) -> bool:
        """Check target eligibility, not authorization or current availability.

        A control still requires a live row, caller permission and a verified
        command. A missing reading should not erase a known control.
        """
        cap = self.capability
        if (
            not self.visible_partition(partition)
            or self.primary.partition_status(partition, self.extra_statuses) is None
            or (
                partition != self.primary.partition
                and partition not in self.extra_zones
            )
            or control_blocked_reason(self.device, cap, partition) is not None
            or bypass_blocked_reason(cap) is not None
            or cap.single_partition_only
            or type(zone) is not int
            or not 1 <= zone <= cap.zones
        ):
            return False
        member = self.zone_membership(zone, partition)
        if self.inventory is not None and cap.zone_partition_status:
            return member is True
        return member is not False

    def with_previous_zone_ids(
        self, previous: Mapping[int, frozenset[int]]
    ) -> PanelView:
        """Bridge short reports only where a current grant and link remain.

        Never copy activity, or impute an identity to a present anonymous row.
        Supply only IDs from this device's preceding, continuously granted scope.
        """
        if not previous or not self.assignments:
            return self
        identified = self.identified_zones.copy()
        for target, ids in previous.items():
            size = len(self._rows(target))
            unseen = frozenset(
                n for n in ids if n > size and self.zone_membership(n, target) is True
            )
            if unseen:
                identified[target] = identified.get(target, frozenset()) | unseen
        return replace(self, identified_zones=identified)
