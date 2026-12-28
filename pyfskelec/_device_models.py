"""Account routing, capabilities and editable metadata. No network I/O."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import re
from typing import Any

from ._values import _optional_int, _optional_panel_flag

_REALTIME_PROPERTY_KEYS = frozenset(
    {
        "AlwaysAvailableEnabled",
        "SS1",
        "SS2",
        "SerialProtocol",
        "SerialReady",
        "SerialState",
        "SigFoxEnabled",
        "VersionNumber",
        "WirelessEnabled",
    }
)


def _optional_scalar[Scalar: (bool, int, str)](
    data: dict[str, Any], name: str, expected: type[Scalar]
) -> Scalar | None:
    value = data.get(name)
    if value is None or type(value) is expected:
        return value
    raise ValueError(f"Invalid realtime property: {name}")


def _optional_signal(data: dict[str, Any], name: str) -> float | None:
    value = data.get(name)
    if value is None:
        return None
    if type(value) in (int, float):
        try:
            signal = float(value)
        except OverflowError:
            pass
        else:
            if math.isfinite(signal):
                return signal
    raise ValueError(f"Invalid realtime signal: {name}")


@dataclass(frozen=True)
class PartitionAccess:
    """Role mapping for one partition, or all partitions when the number is -1."""

    partition: int
    role: int

    @staticmethod
    def from_json(data: dict[str, Any]) -> PartitionAccess:
        """Return a PartitionAccess parsed from an API payload."""
        number = data.get("Partition", 0)
        # int() alone would turn True into 1 or a negative fraction into -1.
        if type(number) is not int and not (
            isinstance(number, str) and re.fullmatch(r"-1|[0-9]+", number)
        ):
            raise ValueError("Invalid partition access number")
        return PartitionAccess(partition=int(number), role=int(data.get("Role", 0)))


@dataclass(frozen=True)
class DeviceSummary:
    """Top-level alarm device summary returned by the API."""

    name: str
    device_id: int
    serial_no: str
    device_type_name: str
    device_type_id: int
    com_type_name: str
    com_type_id: int
    enabled: bool
    is_rest: bool | None
    partition_access: list[PartitionAccess]
    version_com: str | None
    version_panel: str | None
    version_config: str | None
    panel_type_id: int | None
    panel_type_name: str | None

    @property
    def https_eligible(self) -> bool:
        """Allow discovery of legacy devices without inferring write permission."""
        return (
            self.enabled is True
            and type(self.device_id) is int
            and self.device_id > 0
            and type(self.device_type_id) is int
            and self.device_type_id > 0
            and self.is_rest is not False
        )

    def has_partition_access(self, partition: int) -> bool:
        """Check account scope only, not device limits or authorization for an action.

        ArmME treats an empty list or an entry for -1 as panel-wide. The
        marker is never itself a valid target. Keep the original roles intact.
        """
        if type(partition) is not int or partition < 1:
            return False
        return not self.partition_access or any(
            type(row.partition) is int and row.partition in (-1, partition)
            for row in self.partition_access
        )

    @staticmethod
    def from_json(data: dict[str, Any]) -> DeviceSummary:
        """Return a DeviceSummary parsed from an API payload."""
        access = data.get("PartitionAccess")
        if access is None:
            access = []
        if not isinstance(access, list) or any(
            not isinstance(item, dict) for item in access
        ):
            raise ValueError("Invalid PartitionAccess: expected a list of objects")
        partition_access = [PartitionAccess.from_json(item) for item in access]
        return DeviceSummary(
            name=str(data.get("Name", "")),
            device_id=int(data.get("DeviceId", 0)),
            serial_no=str(data.get("SerialNo") or ""),
            device_type_name=str(data.get("DeviceTypeName", "")),
            device_type_id=int(data.get("DeviceTypeId", 0)),
            com_type_name=str(data.get("ComTypeName", "")),
            com_type_id=int(data.get("ComTypeId", 0)),
            enabled=_optional_panel_flag(data, "Enabled") is True,
            # Unknown transport metadata must not opt a device into MQTT.
            is_rest=data.get("IsRest")
            if isinstance(data.get("IsRest"), bool)
            else None,
            partition_access=partition_access,
            version_com=data.get("VersionCom"),
            version_panel=data.get("VersionPanel"),
            version_config=data.get("VersionConfig"),
            panel_type_id=(
                int(data["PanelTypeId"])
                if data.get("PanelTypeId") is not None
                else None
            ),
            panel_type_name=data.get("PanelTypeName"),
        )


@dataclass(frozen=True)
class DeviceCapability:
    """Describes the supported operations and counts of a device."""

    device_type_id: int
    device_type_name: str
    com_type_id: int
    com_type_name: str
    panel_type_id: int
    panel_type_name: str
    version_com: str | None
    version_panel: str | None
    partitions: int
    zones: int
    users: int
    stay_arms: int
    com_inputs: int
    com_outputs: int
    panel_outputs: int
    pin_required: bool
    status_delay: int
    min_com_version: str | None
    wireless: bool
    always_available_enabled: bool
    wireless_enabled: bool
    sigfox_enabled: bool
    serial_protocol: str | None
    serial_state: int | None
    serial_ready: bool | None
    is_serial: bool | None
    has_panel: bool | None
    rest_api: bool | None
    partition_status: bool
    partition_all_status: bool
    panel_status: bool
    away_arm: bool
    stay_arm: bool
    sleep_arm: bool
    disarm: bool
    reset: bool
    panic: bool
    zone_status: bool
    zone_partition_status: bool
    zone_bypass: bool
    panel_output_status: bool
    panel_output_set: bool
    com_status: bool
    com_output_set: bool
    is_premium: bool

    def matches_device(self, device: DeviceSummary) -> bool:
        """Check the type binding, not account access or permission to control."""
        return (
            type(self.device_type_id) is int
            and self.device_type_id > 0
            and self.device_type_id == device.device_type_id
        )

    def visible_partition(self, device: DeviceSummary, number: int) -> bool:
        """Limit reported rows to the device's grants and known capacity."""
        return (
            self.matches_device(device)
            and device.has_partition_access(number)
            and (not self.partitions or number <= self.partitions)
        )

    @property
    def single_partition_only(self) -> bool:
        """Use the individual route only if bulk status is not supported."""
        return self.partition_status and not self.partition_all_status

    def supports_stay(self, number: int) -> bool:
        """A Stay command requires an advertised, numbered profile."""
        return self.stay_arm and type(number) is int and 1 <= number <= self.stay_arms

    @staticmethod
    def from_json(data: dict[str, Any]) -> DeviceCapability:
        """Return a DeviceCapability parsed from an API payload."""
        get_value = data.get
        serial_state_raw = get_value("SerialState")
        return DeviceCapability(
            device_type_id=_optional_int(data, "DeviceTypeId") or 0,
            device_type_name=str(get_value("DeviceTypeName", "")),
            com_type_id=_optional_int(data, "ComTypeId") or 0,
            com_type_name=str(get_value("ComTypeName", "")),
            panel_type_id=_optional_int(data, "PanelTypeId") or 0,
            panel_type_name=str(get_value("PanelTypeName", "")),
            version_com=get_value("VersionCom"),
            version_panel=get_value("VersionPanel"),
            partitions=_optional_int(data, "Partitions") or 0,
            zones=_optional_int(data, "Zones") or 0,
            users=_optional_int(data, "Users") or 0,
            stay_arms=_optional_int(data, "StayArms") or 0,
            com_inputs=_optional_int(data, "ComInputs") or 0,
            com_outputs=_optional_int(data, "ComOutputs") or 0,
            panel_outputs=_optional_int(data, "PanelOutputs") or 0,
            pin_required=_optional_panel_flag(data, "PinRequired") is True,
            status_delay=_optional_int(data, "StatusDelay") or 0,
            min_com_version=get_value("MinComVersion"),
            wireless=_optional_panel_flag(data, "Wireless") is True,
            always_available_enabled=_optional_panel_flag(
                data, "AlwaysAvailableEnabled"
            )
            is True,
            wireless_enabled=_optional_panel_flag(data, "WirelessEnabled") is True,
            sigfox_enabled=_optional_panel_flag(data, "SigFoxEnabled") is True,
            serial_protocol=get_value("SerialProtocol"),
            serial_state=int(serial_state_raw)
            if serial_state_raw is not None
            else None,
            serial_ready=_optional_panel_flag(data, "SerialReady"),
            is_serial=_optional_panel_flag(data, "IsSerial"),
            has_panel=_optional_panel_flag(data, "HasPanel"),
            rest_api=_optional_panel_flag(data, "RestApi"),
            partition_status=_optional_panel_flag(data, "PartitionStatus") is True,
            partition_all_status=_optional_panel_flag(data, "PartitionAllStatus")
            is True,
            panel_status=_optional_panel_flag(data, "PanelStatus") is True,
            away_arm=_optional_panel_flag(data, "AwayArm") is True,
            stay_arm=_optional_panel_flag(data, "StayArm") is True,
            sleep_arm=_optional_panel_flag(data, "SleepArm") is True,
            disarm=_optional_panel_flag(data, "Disarm") is True,
            reset=_optional_panel_flag(data, "Reset") is True,
            panic=_optional_panel_flag(data, "Panic") is True,
            zone_status=_optional_panel_flag(data, "ZoneStatus") is True,
            zone_partition_status=_optional_panel_flag(data, "ZonePartitionStatus")
            is True,
            zone_bypass=_optional_panel_flag(data, "ZoneBypass") is True,
            panel_output_status=_optional_panel_flag(data, "PanelOutputStatus") is True,
            panel_output_set=_optional_panel_flag(data, "PanelOutputSet") is True,
            com_status=_optional_panel_flag(data, "ComStatus") is True,
            com_output_set=_optional_panel_flag(data, "ComOutputSet") is True,
            is_premium=_optional_panel_flag(data, "IsPremium") is True,
        )


@dataclass(frozen=True)
class DeviceConfigNames:
    """Human-friendly configuration names tied to a device."""

    device_name: str | None
    zone_names: dict[str, str]
    user_names: dict[str, str]
    input_names: dict[str, str] | None
    output_names: dict[str, str] | None
    button_names: dict[str, str] | None
    partition_names: dict[str, str] | None
    panel_output_names: dict[str, str] | None

    # Preserve the original value semantics of empty labels. A caller confirming
    # a target must also distinguish absent names from an unreadable response.
    invalid_fields: frozenset[str] = field(
        default_factory=frozenset, kw_only=True, compare=False
    )

    @staticmethod
    def from_json_string(raw: str | None) -> DeviceConfigNames:
        """Keep valid maps independent and flag malformed metadata without leaking labels."""
        invalid: set[str] = set()
        try:
            payload = json.loads(raw) if raw not in (None, "") else {}
        except (TypeError, ValueError, RecursionError):
            payload = None
        if not isinstance(payload, dict):
            invalid.add("DeviceConfig")
            payload = {}

        def names(key: str) -> dict[str, str] | None:
            value = payload.get(key)
            if value is None:
                return None
            if isinstance(value, dict) and all(
                isinstance(k, str) and isinstance(v, str) for k, v in value.items()
            ):
                return value
            invalid.add(key)
            return None

        device_name = payload.get("DeviceName")
        if device_name is not None and not isinstance(device_name, str):
            invalid.add("DeviceName")
            device_name = None
        return DeviceConfigNames(
            device_name=device_name,
            zone_names=names("ZoneNames") or {},
            user_names=names("UserNames") or {},
            input_names=names("InputNames"),
            output_names=names("OutputNames"),
            button_names=names("ButtonNames"),
            partition_names=names("PartitionNames"),
            panel_output_names=names("PanelOutputNames"),
            invalid_fields=frozenset(invalid),
        )


@dataclass(frozen=True)
class DeviceProperties:
    """Detailed properties for an alarm device."""

    device_id: int
    serial_no: str
    company_id: int
    cl: str | None
    device_type_name: str
    com_type_name: str
    device_type_id: int
    com_type_id: int
    panel_type_id: int
    panel_type_name: str
    enabled: bool
    names: DeviceConfigNames
    partition_access: list[dict[str, int]]
    network: int | None
    ss1: float | None
    ss2: float | None
    serial_protocol: str | None
    serial_state: int | None
    serial_ready: bool | None
    rest_api: bool | None
    always_available_enabled: bool | None
    wireless_enabled: bool | None
    sigfox_enabled: bool | None

    def names_for(
        self, device_id: int, *, serial_no: str | None = None
    ) -> DeviceConfigNames:
        """Return no labels when the response does not identify the requested panel."""
        if (
            type(device_id) is not int
            or device_id < 1
            or self.device_id != device_id
            or (serial_no and self.serial_no and self.serial_no != serial_no)
        ):
            return DeviceConfigNames.from_json_string(None)
        return self.names

    @staticmethod
    def from_json(data: dict[str, Any]) -> DeviceProperties:
        """Return DeviceProperties parsed from an API payload."""
        network_raw = data.get("Network")
        ss1_raw = data.get("SS1")
        ss2_raw = data.get("SS2")
        serial_state_raw = data.get("SerialState")
        return DeviceProperties(
            device_id=int(data.get("DeviceId", 0)),
            serial_no=str(data.get("SerialNo") or ""),
            company_id=int(data.get("CompanyId", 0)),
            cl=data.get("CL"),
            device_type_name=str(data.get("DeviceTypeName", "")),
            com_type_name=str(data.get("ComTypeName", "")),
            device_type_id=int(data.get("DeviceTypeId", 0)),
            com_type_id=int(data.get("ComTypeId", 0)),
            panel_type_id=int(data.get("PanelTypeId", 0)),
            panel_type_name=str(data.get("PanelTypeName", "")),
            enabled=_optional_panel_flag(data, "Enabled") is True,
            names=DeviceConfigNames.from_json_string(data.get("DeviceConfig")),
            partition_access=data.get("PartitionAccess") or [],
            network=int(network_raw) if network_raw is not None else None,
            ss1=float(ss1_raw) if ss1_raw is not None else None,
            ss2=float(ss2_raw) if ss2_raw is not None else None,
            serial_protocol=data.get("SerialProtocol"),
            serial_state=int(serial_state_raw)
            if serial_state_raw is not None
            else None,
            serial_ready=data.get("SerialReady"),
            rest_api=data.get("RestApi"),
            always_available_enabled=data.get("AlwaysAvailableEnabled"),
            wireless_enabled=data.get("WirelessEnabled"),
            sigfox_enabled=data.get("SigFoxEnabled"),
        )


@dataclass(frozen=True)
class DeviceRealtimeProperties:
    """Communicator readings returned without opening a panel session."""

    always_available_enabled: bool | None = None
    ss1: float | None = None
    ss2: float | None = None
    serial_protocol: str | None = None
    serial_ready: bool | None = None
    serial_state: int | None = None
    sigfox_enabled: bool | None = None
    version_number: str | None = None
    wireless_enabled: bool | None = None

    @staticmethod
    def from_json(data: dict[str, Any]) -> DeviceRealtimeProperties:
        """Parse a realtime response, keeping omitted and null values unknown."""
        if "Succeeded" in data and data["Succeeded"] is not True:
            raise ValueError("Realtime properties request failed")
        if _REALTIME_PROPERTY_KEYS.isdisjoint(data):
            raise ValueError("No recognized realtime properties")
        return DeviceRealtimeProperties(
            always_available_enabled=_optional_scalar(
                data, "AlwaysAvailableEnabled", bool
            ),
            ss1=_optional_signal(data, "SS1"),
            ss2=_optional_signal(data, "SS2"),
            serial_protocol=_optional_scalar(data, "SerialProtocol", str),
            serial_ready=_optional_scalar(data, "SerialReady", bool),
            serial_state=_optional_scalar(data, "SerialState", int),
            sigfox_enabled=_optional_scalar(data, "SigFoxEnabled", bool),
            version_number=_optional_scalar(data, "VersionNumber", str),
            wireless_enabled=_optional_scalar(data, "WirelessEnabled", bool),
        )
