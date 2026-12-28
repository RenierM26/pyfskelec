"""Shared HTTPS control policy. No networking, credentials or retries stored here."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Literal

from ._protocol import (
    _AWAY_ARM,
    _DISARM,
    _SLEEP_ARM,
    _STAY_ARM,
    _ZONE_BYPASS,
    panel_action_payload,
    panel_status_path,
    single_partition_path,
    single_partition_row,
)
from .exceptions import (
    ArmMERequestError,
    CommandRejectedError,
    CommandUnconfirmedError,
    PartitionStateRejectedError,
)
from .models import (
    AlarmState,
    DeviceCapability,
    DeviceConfigNames,
    DeviceSummary,
    OperationResult,
    PartitionStatus,
    ZoneStatus,
)

PartitionMode = Literal["away", "stay", "sleep", "disarm"]
_ACTIONS = {
    "away": _AWAY_ARM,
    "stay": _STAY_ARM,
    "sleep": _SLEEP_ARM,
    "disarm": _DISARM,
}
# Initial read-back plus two delayed reads. An exit delay may outlast this window.
READ_DELAYS = (0, 1, 1)
# Follow the Android client's pending/exit cadence, with a local attempt cap.
_PENDING_SECONDS = 1
_EXIT_SECONDS = 5
_SINGLE_RECHECKS = 4


def valid_panel_code(code: object) -> bool:
    """Accept a nonempty string of ASCII digits, preserving any leading zeroes."""
    return isinstance(code, str) and code.isascii() and code.isdecimal()


def _device_blocked_reason(device: DeviceSummary) -> str | None:
    if device.enabled is not True:
        return "device_disabled"
    if device.is_rest is not True:
        return "https_device_not_confirmed"
    return None


def control_blocked_reason(
    device: DeviceSummary, cap: DeviceCapability, partition: int
) -> str | None:
    """Explain a static HTTPS control restriction without exposing account data.

    None does not authorize a write: the action, live state and fresh capabilities
    still have to be checked by the client.
    """
    if reason := _device_blocked_reason(device):
        return reason
    if not cap.matches_device(device):
        return "device_type_mismatch"
    if cap.rest_api is False:
        return "rest_api_disabled"
    if cap.has_panel is False:
        return "panel_not_present"
    if type(partition) is not int or not 1 <= partition <= cap.partitions:
        return "partition_not_controllable"
    return (
        None
        if device.has_partition_access(partition)
        else "partition_not_in_access_list"
    )


def _advertised(cap: DeviceCapability, mode: PartitionMode, stay_id: int) -> bool:
    match mode:
        case "away":
            return cap.away_arm
        case "stay":
            return cap.supports_stay(stay_id)
        case "sleep":
            return cap.sleep_arm
        case "disarm":
            return cap.disarm


def supported_modes(
    device: DeviceSummary, cap: DeviceCapability, partition: int
) -> frozenset[PartitionMode]:
    """Return addressable HTTPS modes, not authorization to send a command.

    Individual reads support opt-in arming only. The command path still
    requires explicit opt-in, current capabilities and verified read-back.
    """
    if control_blocked_reason(device, cap, partition) is not None:
        return frozenset()
    modes: tuple[PartitionMode, ...] = ("away", "stay", "sleep", "disarm")
    return frozenset(
        mode
        for mode in modes
        if _advertised(cap, mode, 1)
        and (
            cap.partition_all_status or (cap.single_partition_only and mode != "disarm")
        )
    )


def bypass_blocked_reason(cap: DeviceCapability) -> str | None:
    """Explain missing zone capabilities, independently of account and live state."""
    if not cap.zone_bypass:
        return "zone_bypass_not_advertised"
    if not cap.zone_status:
        return "zone_status_not_advertised"
    if cap.zones < 1:
        return "zone_count_missing"
    return None


@dataclass(frozen=True, slots=True)
class ControlTarget:
    """Fresh, transaction-local metadata for a synchronous approval decision."""

    device: DeviceSummary = field(repr=False)
    capability: DeviceCapability = field(repr=False)
    names: DeviceConfigNames = field(repr=False)


def validate_control_request(device: DeviceSummary, code: str, partition: int) -> None:
    """Check routing and input before refreshing the account's current grants."""
    if any(
        type(n) is not int or n < 1
        for n in (device.device_id, device.device_type_id, partition)
    ):
        raise ValueError(
            "Device ID, device type and partition must be positive integers"
        )
    if not valid_panel_code(code):
        raise ValueError("panel_code must be a string of digits")
    if _device_blocked_reason(device) is not None:
        raise CommandRejectedError("Controls require an enabled HTTPS device")


def validate_target(device: DeviceSummary, code: str, partition: int) -> None:
    """Refuse to infer a writable transport or a partition from missing data."""
    validate_control_request(device, code, partition)
    if not device.has_partition_access(partition):
        raise CommandRejectedError("Partition is not in the account's access list")


def check_acknowledgement(data: object) -> None:
    """Never turn an ambiguous HTTP 200, missing flag or diagnostic into success."""
    if isinstance(data, dict):
        try:
            result = OperationResult.from_json(data)
        except (TypeError, ValueError, OverflowError):
            pass
        else:
            if not result.succeeded:
                raise CommandRejectedError("Panel rejected command")
            return
    raise CommandUnconfirmedError("Invalid command acknowledgement")


@dataclass(frozen=True)
class PartitionCommand:
    """One explicit mode, never an inferred toggle."""

    partition: int
    mode: PartitionMode
    stay_id: int = 1
    allow_single_stay: bool = field(default=False, kw_only=True)
    allow_single_arm: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        if self.mode not in _ACTIONS:
            raise ValueError("mode must be away, stay, sleep or disarm")
        if type(self.stay_id) is not int or self.stay_id < 1:
            raise ValueError("stay_id must be a positive integer")
        if self.mode != "stay" and self.stay_id != 1:
            raise ValueError("Only stay mode accepts a stay_id")
        if type(self.allow_single_stay) is not bool or (
            self.allow_single_stay and (self.mode != "stay" or self.stay_id != 1)
        ):
            raise ValueError("allow_single_stay is a boolean for Stay profile 1 only")

        if type(self.allow_single_arm) is not bool or (
            self.allow_single_arm and (self.mode == "disarm" or self.allow_single_stay)
        ):
            raise ValueError("Use one single-status arming opt-in, never disarm")

    def uses_single(self, cap: DeviceCapability) -> bool:
        """Never fall back from a failed bulk request to a second status route."""
        return (
            self.allow_single_stay or self.allow_single_arm
        ) and cap.single_partition_only

    def supported(self, cap: DeviceCapability) -> bool:
        return _advertised(cap, self.mode, self.stay_id) and (
            cap.partition_all_status or self.uses_single(cap)
        )

    @property
    def endpoint(self) -> str:
        return _ACTIONS[self.mode]

    def fields(self) -> dict[str, object]:
        if self.mode == "stay":
            return {"StayId": self.stay_id}
        if self.mode == "sleep":
            return _zero_location()
        return {}

    def observe(
        self, data: object, cap: DeviceCapability, *, before_write: bool = False
    ) -> PartitionStatus | None:
        """Validate the addressed row; never infer disarmed from missing mode flags."""
        single = self.uses_single(cap)
        row = (
            single_partition_row(data, self.partition)
            if single
            else _row(data, self.partition, "Partition")
        )
        try:
            status = PartitionStatus.from_json(row)
        except (TypeError, ValueError, OverflowError):
            pass
        else:
            self._validate_modes(row, status, cap)
            state = status.alarm_state_for(cap)
            if single:
                self._check_single_arm(status, state, before_write=before_write)
            if self._matches(status, state):
                return status
            if before_write:
                self._check_ready(status, state)
            return None
        raise ArmMERequestError("Invalid partition status")

    def _check_single_arm(
        self, status: PartitionStatus, state: AlarmState, *, before_write: bool
    ) -> None:
        # Missing optional flags must not be mistaken for a ready partition.
        if (
            status.exit_delay is None
            or status.not_ready_status is not False
            or status.reset_required is not False
            or status.arm_failed is not False
            or state
            in (AlarmState.UNKNOWN, AlarmState.TRIGGERED, AlarmState.ARM_FAILED)
            or (status.away_armed and self.mode != "away")
            or (status.sleep_armed and self.mode != "sleep")
            or (
                status.active_stay_profiles
                and (
                    self.mode != "stay" or status.active_stay_profiles != {self.stay_id}
                )
            )
        ):
            if before_write:
                raise PartitionStateRejectedError(
                    "Cannot verify safe arm state", status
                )
            raise ArmMERequestError("Cannot confirm arm state")

    def _validate_modes(
        self, row: dict[str, object], status: PartitionStatus, cap: DeviceCapability
    ) -> None:
        # A defaulted StayArmed1 or an omitted profile cannot rule out an active mode.
        minimum = 1 if cap.stay_arm or self.mode == "disarm" else 0
        count = max(minimum, cap.stay_arms)
        if count > len(row) or any(
            row.get(f"StayArmed{i}") is None for i in range(1, count + 1)
        ):
            raise ArmMERequestError("Incomplete stay mode status")
        if any(flag is None for flag in status.additional_stay_armed.values()):
            raise ArmMERequestError("Unknown stay mode status")
        if (cap.sleep_arm or "SleepArmed" in row) and status.sleep_armed is None:
            raise ArmMERequestError("Missing sleep mode status")

    def _check_ready(self, status: PartitionStatus, state: AlarmState) -> None:
        if self.mode == "disarm":
            if state in (AlarmState.UNKNOWN, AlarmState.ARM_FAILED):
                raise PartitionStateRejectedError(
                    "Cannot confirm the current armed mode", status
                )
        elif (
            status.exit_delay
            or state == AlarmState.TRIGGERED
            or status.reset_required
            or status.away_armed
            or status.sleep_armed
            or status.active_stay_profiles
        ):
            raise PartitionStateRejectedError(
                "Partition is not ready for an arm command", status
            )

    def _matches(self, status: PartitionStatus, state: AlarmState) -> bool:
        if self.mode == "disarm":
            return state == AlarmState.DISARMED
        if status.reset_required:
            return False
        if self.mode == "stay":
            return (
                state == AlarmState.ARMED_STAY
                and self.stay_id in status.active_stay_profiles
            )
        if self.mode == "away":
            return state == AlarmState.ARMED_AWAY
        return state == AlarmState.ARMED_SLEEP


@dataclass(frozen=True)
class ZoneCommand:
    """An explicit bypass state for one zone of one partition."""

    partition: int
    zone: int
    bypass: bool
    endpoint = _ZONE_BYPASS

    def __post_init__(self) -> None:
        if type(self.zone) is not int or self.zone < 1 or type(self.bypass) is not bool:
            raise ValueError("Use a positive zone number and a boolean bypass state")

    def supported(self, cap: DeviceCapability) -> bool:
        return bypass_blocked_reason(cap) is None and self.zone <= cap.zones

    def fields(self) -> dict[str, object]:
        return {"ZoneId": self.zone, "State": self.bypass, **_zero_location()}

    def observe(
        self, data: object, cap: DeviceCapability, *, before_write: bool = False
    ) -> ZoneStatus | None:
        row = _row(data, self.zone, "ZoneId")
        try:
            status = ZoneStatus.from_json(row)
        except (TypeError, ValueError, OverflowError):
            pass
        else:
            return status if status.bypassed is self.bypass else None
        raise ArmMERequestError("Invalid zone status")


def _row(data: object, index: int, identifier: str) -> dict[str, object]:
    if isinstance(data, list) and 1 <= index <= len(data):
        row = data[index - 1]
        if isinstance(row, dict) and row.get("Succeeded", True) is True:
            target = row.get(identifier, index)
            if type(target) is int and target == index:
                return row
    raise ArmMERequestError("No status for requested target")


def _zero_location() -> dict[str, object]:
    # ArmME 5.2.9 has fixed zeros here; do not collect a caller's location.
    return {"Longitude": 0.0, "Latitude": 0.0, "Accuracy": 0.0}


def check_capability(
    command: PartitionCommand | ZoneCommand,
    device: DeviceSummary,
    cap: DeviceCapability,
) -> None:
    if control_blocked_reason(
        device, cap, command.partition
    ) is not None or not command.supported(cap):
        raise CommandRejectedError(
            "Device does not advertise this operation and its status read"
        )


def command_payload(
    command: PartitionCommand | ZoneCommand,
    device: DeviceSummary,
    code: str,
    client_id: str,
    sid: str,
) -> dict[str, object]:
    payload = panel_action_payload(
        device.device_type_id, device.device_id, code, command.partition, client_id, sid
    )
    payload.update(command.fields())
    return payload


@dataclass(slots=True)
class Verification:
    """Use one route and a bounded sequence of observations for one command."""

    command: PartitionCommand | ZoneCommand
    capability: DeviceCapability
    _exiting: bool = field(default=False, init=False)

    @property
    def single(self) -> bool:
        """Whether this is the opt-in single-partition arm check."""
        return isinstance(self.command, PartitionCommand) and self.command.uses_single(
            self.capability
        )

    def observe(
        self, data: object, *, before_write: bool = False
    ) -> PartitionStatus | ZoneStatus | None:
        """Only an accepted, pending single status can affect the next wait."""
        state = self.command.observe(data, self.capability, before_write=before_write)
        if self.single and isinstance(data, dict):
            self._exiting = bool(data["ExitDelay"])
        return state

    def delays(self, standard: tuple[float, ...]) -> Iterator[float]:
        """Keep the ordinary bulk and zone read-back schedules unchanged."""
        if not self.single:
            yield from standard
            return
        yield 0
        for _ in range(_SINGLE_RECHECKS):
            yield _EXIT_SECONDS if self._exiting else _PENDING_SECONDS


def status_path(
    command: PartitionCommand | ZoneCommand,
    device: DeviceSummary,
    code: str,
    client_id: str,
    sid: str,
    *,
    capability: DeviceCapability | None = None,
) -> str:
    """Use the advertised route for both preflight and confirmation."""
    if (
        capability is not None
        and isinstance(command, PartitionCommand)
        and command.uses_single(capability)
    ):
        return single_partition_path(device, code, command.partition, client_id, sid)
    return panel_status_path(
        device.device_type_id,
        device.device_id,
        code,
        client_id,
        sid,
        partition=command.partition if isinstance(command, ZoneCommand) else None,
    )
