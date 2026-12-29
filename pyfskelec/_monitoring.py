"""Async state reads within an already-open HTTPS panel session."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from ._async_transport import _TransportError
from ._protocol import (
    _PARTITION_STATUS,
    _ZONE_STATUS,
    _parse_panel_status,
    _parse_single_partition,
    panel_status_path,
    single_partition_path,
)
from .exceptions import ArmMERequestError
from .models import (
    ApiFailure,
    DeviceCapability,
    DeviceSummary,
    PartitionStatus,
    ZoneAssignments,
    ZoneStatus,
)
from .panel import MonitoringSnapshot, PanelBatch


@dataclass(frozen=True, slots=True)
class PanelReader:
    """Read only the targeted observations; the caller owns the transaction."""

    device: DeviceSummary
    pin: str = field(repr=False)
    sid: str = field(repr=False)
    client_id: str
    primary: int
    get: Callable[[str], Awaitable[object]] = field(repr=False)
    assignments: Callable[
        [DeviceSummary, str, int, str, int | None], Awaitable[ZoneAssignments | None]
    ] = field(repr=False)

    def path(self, zone_partition: int | None = None) -> str:
        """Use the same session for all explicitly scoped reads."""
        return panel_status_path(
            self.device.device_type_id,
            self.device.device_id,
            self.pin,
            self.client_id,
            self.sid,
            partition=zone_partition,
        )

    async def _batch_status(
        self,
        capability: DeviceCapability,
        numbers: tuple[int, ...],
        ensure_access: Callable[[], Awaitable[None]],
    ) -> dict[int, PartitionStatus]:
        if capability.partition_all_status:
            await ensure_access()
            rows = _parse_panel_status(
                await self.get(self.path()),
                PartitionStatus.from_json,
                _PARTITION_STATUS,
                self.pin,
            )
            if isinstance(rows, ApiFailure):
                raise ArmMERequestError("Partition status unavailable")
            return {n: rows[n - 1] for n in numbers if n <= len(rows)}
        result = {}
        for n in numbers:
            path = single_partition_path(
                self.device, self.pin, n, self.client_id, self.sid
            )
            # Renewal errors affect the account, not just an optional row.
            await ensure_access()
            try:
                result[n] = _parse_single_partition(await self.get(path), n, self.pin)
            except ArmMERequestError as err:
                if n == self.primary or isinstance(err, _TransportError):
                    raise
        return result

    async def _batch_zones(
        self, capability: DeviceCapability, n: int
    ) -> tuple[tuple[ZoneStatus, ...], frozenset[int]]:
        data = await self.get(self.path(n))
        rows = _parse_panel_status(data, ZoneStatus.from_json, _ZONE_STATUS, self.pin)
        if isinstance(rows, ApiFailure) or len(rows) > capability.zones:
            raise ArmMERequestError("Invalid zone report")
        # The parser already verified every explicit ID against its position.
        ids = (
            frozenset(k for k, item in enumerate(data, 1) if "ZoneId" in item)
            if isinstance(data, list)
            else frozenset()
        )
        return tuple(rows), ids

    async def batch(
        self,
        capability: DeviceCapability,
        numbers: tuple[int, ...],
        limit: int | None,
        zone_partitions: tuple[int, ...] | None,
        *,
        ensure_access: Callable[[], Awaitable[None]],
    ) -> PanelBatch:
        """Read allowed partitions and only their requested zone feeds."""
        statuses = await self._batch_status(capability, numbers, ensure_access)
        links: dict[int, ZoneAssignments | None] = {}
        zones: dict[int, tuple[ZoneStatus, ...]] = {}
        identified: dict[int, frozenset[int]] = {}
        if capability.zone_status and capability.zones:
            for n in statuses:
                if zone_partitions is not None and n not in zone_partitions:
                    continue
                await ensure_access()
                try:
                    zones[n], identified[n] = await self._batch_zones(capability, n)
                except ArmMERequestError as err:
                    if n == self.primary or isinstance(err, _TransportError):
                        raise
                    continue
                if limit is not None:
                    links[n] = await self.assignments(
                        self.device, self.pin, n, self.sid, limit
                    )
        primary = MonitoringSnapshot(
            self.device.device_id,
            self.primary,
            (),
            zones.pop(self.primary, ()),
            None,
            None,
            None,
            False,
            single_partition=None
            if capability.partition_all_status
            else statuses[self.primary],
            scoped=statuses,
        )
        return PanelBatch(primary, zones, links, identified)

    async def snapshot(self, single: bool) -> PanelBatch:
        """Retain unscoped snapshot numbering and GET retry behavior."""
        device, panel_code, partition, sid = (
            self.device,
            self.pin,
            self.primary,
            self.sid,
        )
        args = (
            device.device_type_id,
            device.device_id,
            panel_code,
            self.client_id,
            sid,
        )
        selected = None
        if single:
            path = single_partition_path(
                device, panel_code, partition, self.client_id, sid
            )
            selected = _parse_single_partition(
                await self.get(path), partition, panel_code
            )
            parts: list[PartitionStatus] = []
        else:
            rows = _parse_panel_status(
                await self.get(panel_status_path(*args)),
                PartitionStatus.from_json,
                _PARTITION_STATUS,
                panel_code,
            )
            if isinstance(rows, ApiFailure):
                raise ArmMERequestError("Partition status unavailable")
            parts = rows
        zones = _parse_panel_status(
            await self.get(panel_status_path(*args, partition=partition)),
            ZoneStatus.from_json,
            _ZONE_STATUS,
            panel_code,
        )
        if isinstance(zones, ApiFailure):
            raise ArmMERequestError("Zone status unavailable")
        snapshot = MonitoringSnapshot(
            device.device_id,
            partition,
            tuple(parts),
            tuple(zones),
            None,
            None,
            None,
            False,
            single_partition=selected,
        )
        return PanelBatch(snapshot, {}, {}, {})
