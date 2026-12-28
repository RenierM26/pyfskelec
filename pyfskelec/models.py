"""Data models for the PyFskElec API client."""

from __future__ import annotations

from dataclasses import KW_ONLY, dataclass, field
from enum import StrEnum
import json
import math
import re
from typing import Any

from ._wifi import WifiDiagnostics, WifiReport

_NUMBERED_STAY_FLAG = re.compile(r"StayArmed([1-9][0-9]*)")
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


def _panel_flag(
    data: dict[str, Any], name: str, *, default: bool | None = None
) -> bool:
    """Read a JSON boolean, retaining explicit legacy binary integers."""
    value = data.get(name, default)
    if isinstance(value, bool):
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    raise ValueError(f"Missing or invalid panel flag: {name}")


def _optional_panel_flag(data: dict[str, Any], name: str) -> bool | None:
    """Read a panel flag only when a non-null value was reported."""
    return None if data.get(name) is None else _panel_flag(data, name)


def _optional_int(data: dict[str, Any], name: str) -> int | None:
    value = data.get(name)
    if value is None or type(value) is int:
        return value
    raise ValueError(f"Invalid integer field: {name}")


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


def _communicator_flags(data: dict[str, Any], name: str) -> list[bool]:
    value = data.get(name)
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(flag, bool) for flag in value):
        raise ValueError(f"Invalid communicator flag list: {name}")
    return list(value)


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


@dataclass
class TokenBundle:
    """OAuth token bundle returned from the /Token endpoint."""

    access_token: str = field(repr=False)
    token_type: str
    expires_in: int
    refresh_token: str | None = field(default=None, repr=False)
    client_id: str | None = None
    email: str | None = None
    first_name: str | None = None
    user_role: str | None = None
    raw: dict[str, Any] | None = field(default=None, repr=False)

    @staticmethod
    def from_json(data: dict[str, Any]) -> TokenBundle:
        """Validate the OAuth credentials before building a token bundle."""
        access_token = data.get("access_token")
        if not isinstance(access_token, str) or not re.fullmatch(
            r"[A-Za-z0-9._~+/-]+=*", access_token
        ):
            raise ValueError("Invalid bearer access token")

        token_type = data.get("token_type", "bearer")
        if not isinstance(token_type, str) or token_type.casefold() != "bearer":
            raise ValueError("Unsupported token type")

        refresh_token = data.get("refresh_token")
        if refresh_token is not None and (
            not isinstance(refresh_token, str)
            or (refresh_token and not refresh_token.strip())
        ):
            raise ValueError("Invalid refresh token")

        raw_expiry = data.get("expires_in", 3600)
        if type(raw_expiry) not in (int, str):
            raise ValueError("Invalid token lifetime")
        expires_in = int(raw_expiry)
        if expires_in <= 0:
            raise ValueError("Invalid token lifetime")

        return TokenBundle(
            access_token=access_token,
            token_type=token_type,
            expires_in=expires_in,
            refresh_token=refresh_token,
            client_id=data.get("as:client_id"),
            email=data.get("Email"),
            first_name=data.get("FirstName") or data.get("name"),
            user_role=data.get("user_role"),
            raw=data,
        )


@dataclass(frozen=True)
class OperationResult:
    """Generic success/failure payload returned by many endpoints."""

    succeeded: bool
    message: str
    custom_error_code: int
    model_errors: dict[str, Any] | None

    @staticmethod
    def from_json(data: dict[str, Any]) -> OperationResult:
        """Return an OperationResult parsed from an API payload."""
        return OperationResult(
            succeeded=_panel_flag(data, "Succeeded"),
            message=str(data.get("Message", "")),
            custom_error_code=int(data.get("CustomErrorCode", 0)),
            model_errors=data.get("ModelErrors"),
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


@dataclass(frozen=True)
class CompanyInfo:
    """Company metadata associated with a device."""

    company_name: str
    cl: str | None
    company_id: int
    public_logo: str | None
    domain: str | None
    allowed_email_domain: str | None
    portal_subdomain: str | None
    contact_number: str | None
    contact_email: str | None
    emergency_number: str | None
    support_email: str | None
    has_created_theme: bool
    company_theme_id: int | None
    date_last_updated_utc: str | None

    @staticmethod
    def from_json(data: dict[str, Any]) -> CompanyInfo:
        """Return CompanyInfo parsed from an API payload."""
        get_value = data.get
        company_theme_raw = get_value("CompanyThemeId")
        return CompanyInfo(
            company_name=str(get_value("CompanyName", "")),
            cl=get_value("CL"),
            company_id=int(get_value("CompanyId", 0)),
            public_logo=get_value("PublicLogo"),
            domain=get_value("Domain"),
            allowed_email_domain=get_value("AllowedEmailDomain"),
            portal_subdomain=get_value("PortalSubdomain"),
            contact_number=get_value("ContactNumber"),
            contact_email=get_value("ContactEmail"),
            emergency_number=get_value("EmergencyNumber"),
            support_email=get_value("SupportEmail"),
            has_created_theme=bool(get_value("HasCreatedTheme", False)),
            company_theme_id=int(company_theme_raw)
            if company_theme_raw is not None
            else None,
            date_last_updated_utc=get_value("DateLastUpdatedUtc"),
        )


@dataclass(frozen=True)
class PingResult:
    """Result for a device ping. The app uses sim as a ping time, not a slot."""

    host: int
    sim: int
    succeeded: bool
    message: str | None
    custom_error_code: int
    model_errors: dict[str, Any] | None

    # Keep sim's legacy zero default, but distinguish that from a measured zero.
    _time_reported: bool = field(default=True, repr=False, kw_only=True)

    @property
    def ping_time(self) -> int | None:
        """Return the successful timing in provider units, never a SIM slot."""
        if not self.succeeded or not self._time_reported or self.sim < 0:
            return None
        return self.sim

    @staticmethod
    def from_json(data: dict[str, Any]) -> PingResult:
        """Return a PingResult parsed from an API payload."""
        raw = data.get("Sim")
        return PingResult(
            host=int(data.get("Host", 0)),
            sim=int(data.get("Sim", 0)),
            _time_reported=type(raw) is int
            or (isinstance(raw, str) and raw.isascii() and raw.isdecimal()),
            succeeded=_panel_flag(data, "Succeeded", default=False),
            message=data.get("Message"),
            custom_error_code=int(data.get("CustomErrorCode", 0)),
            model_errors=data.get("ModelErrors"),
        )


@dataclass(frozen=True)
class DeviceOpenInfo:
    """Payload describing connection state after opening a session."""

    ss1: float | None
    ss2: float | None
    always_available_enabled: bool | None
    wireless_enabled: bool | None
    sigfox_enabled: bool | None
    serial_state: int | None
    serial_ready: bool | None
    version_number: str | None
    has_panic: bool | None
    succeeded: bool
    message: str
    custom_error_code: int
    model_errors: dict[str, Any] | None

    @staticmethod
    def from_json(data: dict[str, Any]) -> DeviceOpenInfo:
        """Return DeviceOpenInfo parsed from an API payload."""
        get_value = data.get
        ss1_raw = get_value("SS1")
        ss2_raw = get_value("SS2")
        serial_state_raw = get_value("SerialState")
        # Keep optional telemetry out of the success/failure decision for Open.
        serial_state: int | None = None
        if type(serial_state_raw) is int:
            serial_state = serial_state_raw
        elif isinstance(serial_state_raw, str) and re.fullmatch(
            r"-?[0-9]{1,10}", serial_state_raw
        ):
            serial_state = int(serial_state_raw)
        return DeviceOpenInfo(
            ss1=float(ss1_raw) if ss1_raw is not None else None,
            ss2=float(ss2_raw) if ss2_raw is not None else None,
            always_available_enabled=get_value("AlwaysAvailableEnabled"),
            wireless_enabled=get_value("WirelessEnabled"),
            sigfox_enabled=get_value("SigFoxEnabled"),
            serial_state=serial_state,
            serial_ready=get_value("SerialReady"),
            version_number=get_value("VersionNumber"),
            has_panic=get_value("HasPanic"),
            succeeded=_panel_flag(data, "Succeeded", default=False),
            message=str(get_value("Message", "")),
            custom_error_code=int(get_value("CustomErrorCode", -1)),
            model_errors=get_value("ModelErrors"),
        )


@dataclass(frozen=True)
class ComSettingStatus:
    """Status of a COM port configuration setting."""

    setting: int
    is_available: bool
    status: bool
    setting_name: str

    @staticmethod
    def from_json(data: dict[str, Any]) -> ComSettingStatus:
        """Return a ComSettingStatus parsed from an API payload."""
        return ComSettingStatus(
            setting=int(data.get("Setting", 0)),
            is_available=_optional_panel_flag(data, "IsAvailable") is True,
            status=_optional_panel_flag(data, "Status") is True,
            setting_name=str(data.get("SettingName", "")),
        )


class AlarmState(StrEnum):
    """Transport-neutral interpretation of one partition, not an action."""

    UNKNOWN = "unknown"
    DISARMED = "disarmed"
    ARMED_AWAY = "armed_away"
    ARMED_STAY = "armed_stay"
    ARMED_SLEEP = "armed_sleep"
    ARMING = "arming"
    ARM_FAILED = "arm_failed"
    TRIGGERED = "triggered"


@dataclass(frozen=True)
class PartitionStatus:
    """Runtime status for an individual partition."""

    ac_fail: bool
    away_armed: bool
    stay_armed1: bool
    alarmed: bool
    _: KW_ONLY
    additional_stay_armed: dict[int, bool | None] = field(
        default_factory=dict, hash=False
    )
    sleep_armed: bool | None = None
    not_ready_status: bool | None = None
    panic_alarmed: bool | None = None
    silent_alarmed: bool | None = None
    burglar_alarmed: bool | None = None
    medical_alarmed: bool | None = None
    other_alarmed: bool | None = None
    battery_failure: bool | None = None
    arm_failed: bool | None = None
    reset_required: bool | None = None
    exit_delay: bool | None = None
    # Legacy booleans default to False when omitted. Preserve the distinction
    # between missing and explicitly clear, including in snapshot equality.
    ac_fail_reported: bool = field(default=False, init=False, repr=False)
    stay_armed1_reported: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.ac_fail:
            object.__setattr__(self, "ac_fail_reported", True)
        if self.stay_armed1:
            object.__setattr__(self, "stay_armed1_reported", True)

    @property
    def active_stay_profiles(self) -> frozenset[int]:
        """Return all explicitly active profile numbers, including profile 1."""
        profiles = {i for i, active in self.additional_stay_armed.items() if active}
        if self.stay_armed1:
            profiles.add(1)
        return frozenset(profiles)

    @property
    def alarm_state(self) -> AlarmState:
        """Interpret this report without assuming support for omitted flags."""
        return self.alarm_state_for()

    def alarm_state_for(self, capability: DeviceCapability | None = None) -> AlarmState:
        """Use known panel capabilities when deciding whether all modes are off."""
        if any(
            (
                self.alarmed,
                self.panic_alarmed,
                self.silent_alarmed,
                self.burglar_alarmed,
                self.medical_alarmed,
                self.other_alarmed,
            )
        ):
            return AlarmState.TRIGGERED

        modes = [AlarmState.ARMED_STAY for _ in self.active_stay_profiles]
        if self.away_armed:
            modes.append(AlarmState.ARMED_AWAY)
        if self.sleep_armed:
            modes.append(AlarmState.ARMED_SLEEP)
        if len(modes) > 1 or (self.arm_failed and (self.exit_delay or modes)):
            return AlarmState.UNKNOWN
        if self.arm_failed:
            return AlarmState.ARM_FAILED
        if self.exit_delay:
            return AlarmState.ARMING
        if modes:
            return modes[0]
        return (
            AlarmState.DISARMED
            if self._all_modes_reported(capability)
            else AlarmState.UNKNOWN
        )

    def _all_modes_reported(self, capability: DeviceCapability | None) -> bool:
        if not self.stay_armed1_reported:
            return False
        if self.sleep_armed is None and (capability is None or capability.sleep_arm):
            return False
        flags = self.additional_stay_armed
        # Bound the check by the number of reported flags, not a wire-supplied index.
        highest = max(flags, default=1)
        if capability is not None:
            highest = max(highest, capability.stay_arms)
        return highest == len(flags) + 1 and all(
            flag is not None for flag in flags.values()
        )

    @staticmethod
    def from_json(data: dict[str, Any]) -> PartitionStatus:
        """Return a PartitionStatus parsed from an API payload."""
        result = PartitionStatus(
            ac_fail=_optional_panel_flag(data, "AcFail") is True,
            away_armed=_panel_flag(data, "AwayArmed"),
            stay_armed1=_panel_flag(data, "StayArmed1", default=False),
            alarmed=_panel_flag(data, "Alarmed"),
            additional_stay_armed={
                int(match[1]): _optional_panel_flag(data, name)
                for name in data
                if name != "StayArmed1"
                and (match := _NUMBERED_STAY_FLAG.fullmatch(name))
            },
            sleep_armed=_optional_panel_flag(data, "SleepArmed"),
            not_ready_status=_optional_panel_flag(data, "NotReadyStatus"),
            panic_alarmed=_optional_panel_flag(data, "PanicAlarmed"),
            silent_alarmed=_optional_panel_flag(data, "SilentAlarmed"),
            burglar_alarmed=_optional_panel_flag(data, "BurglarAlarmed"),
            medical_alarmed=_optional_panel_flag(data, "MedicalAlarmed"),
            other_alarmed=_optional_panel_flag(data, "OtherAlarmed"),
            battery_failure=_optional_panel_flag(data, "BattFail"),
            arm_failed=_optional_panel_flag(data, "ArmFail"),
            reset_required=_optional_panel_flag(data, "ResetRequired"),
            exit_delay=_optional_panel_flag(data, "ExitDelay"),
        )
        if data.get("AcFail") is not None:
            object.__setattr__(result, "ac_fail_reported", True)
        if "StayArmed1" in data:
            object.__setattr__(result, "stay_armed1_reported", True)
        return result


@dataclass(frozen=True)
class ApiFailure:
    """Wrapper for failure payloads where `Succeeded` is false."""

    succeeded: bool
    apn_error_code: int | None
    custom_error_code: int | None
    message: str | None
    level: int | None

    @staticmethod
    def from_json(data: dict[str, Any]) -> ApiFailure:
        """Return an ApiFailure parsed from an API payload."""
        return ApiFailure(
            succeeded=_panel_flag(data, "Succeeded", default=False),
            apn_error_code=(
                int(data["ApnErrorCode"])
                if data.get("ApnErrorCode") is not None
                else None
            ),
            custom_error_code=(
                int(data["CustomErrorCode"])
                if data.get("CustomErrorCode") is not None
                else None
            ),
            message=data.get("Message"),
            level=(int(data["Level"]) if data.get("Level") is not None else None),
        )


@dataclass(frozen=True)
class ZoneStatus:
    """Runtime status for an individual zone."""

    is_active: bool
    bypassed: bool
    _: KW_ONLY
    alarmed: bool | None = None
    tamper: bool | None = None
    armed: bool | None = None
    supervision: bool | None = None
    supervision_fault: bool | None = None
    auto_bypassed: bool | None = None
    manual_bypassed: bool | None = None
    battery_low: bool | None = None
    status: int | None = None

    @staticmethod
    def from_json(data: dict[str, Any]) -> ZoneStatus:
        """Return a ZoneStatus parsed from an API payload."""
        return ZoneStatus(
            is_active=_panel_flag(data, "IsActive"),
            bypassed=_panel_flag(data, "Bypassed"),
            alarmed=_optional_panel_flag(data, "Alarmed"),
            tamper=_optional_panel_flag(data, "Tamper"),
            armed=_optional_panel_flag(data, "Armed"),
            supervision=_optional_panel_flag(data, "Supervision"),
            supervision_fault=_optional_panel_flag(data, "SupervisionFault"),
            auto_bypassed=_optional_panel_flag(data, "AutoBypassed"),
            manual_bypassed=_optional_panel_flag(data, "ManualBypassed"),
            battery_low=_optional_panel_flag(data, "BattLow"),
            status=_optional_int(data, "Status"),
        )


@dataclass(frozen=True)
class AccountProfile:
    """Basic account profile details."""

    first_name: str
    last_name: str
    email: str
    email_confirmed: bool
    phone_number: str | None
    phone_number_confirmed: bool

    @staticmethod
    def from_json(data: dict[str, Any]) -> AccountProfile:
        """Return an AccountProfile parsed from an API payload."""
        return AccountProfile(
            first_name=str(data.get("FirstName", "")),
            last_name=str(data.get("LastName", "")),
            email=str(data.get("Email", "")),
            email_confirmed=bool(data.get("EmailConfirmed", False)),
            phone_number=data.get("PhoneNumber"),
            phone_number_confirmed=bool(data.get("PhoneNumberConfirmed", False)),
        )


@dataclass(frozen=True)
class ComStatus:
    """Communication module status and metrics."""

    ac_fail: bool
    inputs: list[bool]
    outputs: list[bool]
    system_voltage: str | int | float | None
    version_number: str | None
    # Preserve legacy constructor, equality and ac_fail=False for omitted flags.
    ac_fail_reported: bool = field(default=True, kw_only=True, compare=False)

    @staticmethod
    def from_json(data: dict[str, Any]) -> ComStatus:
        """Return a ComStatus parsed from an API payload."""
        if data.get("Succeeded") is False:
            raise ValueError("Communicator status request failed")
        ac_fail = data.get("AcFail")
        if ac_fail is not None and not isinstance(ac_fail, bool):
            raise ValueError("Invalid communicator flag: AcFail")
        return ComStatus(
            ac_fail=ac_fail is True,
            ac_fail_reported=ac_fail is not None,
            inputs=_communicator_flags(data, "Inputs"),
            outputs=_communicator_flags(data, "Outputs"),
            system_voltage=data.get("SystemVoltage"),
            version_number=data.get("VersionNumber"),
        )


@dataclass(frozen=True)
class PanelHealth:
    """Optional Open and communicator readings, not capability defaults."""

    serial_ready: bool | None = None
    serial_state: int | None = None
    wireless_enabled: bool | None = None
    always_available_enabled: bool | None = None
    communicator_ac_failure: bool | None = None

    @classmethod
    def from_session(cls, info: DeviceOpenInfo, com: ComStatus | None) -> PanelHealth:
        """Separate missing flags from reported clear states."""
        return cls(
            serial_ready=info.serial_ready
            if isinstance(info.serial_ready, bool)
            else None,
            serial_state=info.serial_state,
            wireless_enabled=info.wireless_enabled
            if isinstance(info.wireless_enabled, bool)
            else None,
            always_available_enabled=info.always_available_enabled
            if isinstance(info.always_available_enabled, bool)
            else None,
            communicator_ac_failure=com.ac_fail
            if com is not None and com.ac_fail_reported
            else None,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class ZoneAssignments:
    """Membership by original zone number, independent of zone activity.

    Two empty sets represent the panel's explicit empty-partition marker.
    Otherwise a missing zone is unknown, not an implicit exclusion.
    """

    partition: int
    zone_count: int
    included: frozenset[int] = field(repr=False)
    excluded: frozenset[int] = field(repr=False)

    def contains(self, zone: int) -> bool | None:
        """Return True, False or None for an assigned, excluded or unknown zone."""
        if type(zone) is not int or not 1 <= zone <= self.zone_count:
            raise ValueError("Zone outside advertised range")
        if zone in self.included:
            return True
        if zone in self.excluded or not (self.included or self.excluded):
            return False
        return None


class _PartitionView:
    """Common accessors for the selected one-based partition of an HTTP snapshot."""

    partition: int
    partitions: tuple[PartitionStatus, ...]

    single_partition: PartitionStatus | None

    @property
    def partition_statuses(self) -> dict[int, PartitionStatus]:
        """Return only observed states keyed by their actual one-based numbers."""
        if self.single_partition is not None:
            return {self.partition: self.single_partition}
        return dict(enumerate(self.partitions, 1))

    @property
    def selected_partition(self) -> PartitionStatus | None:
        """Return None for a partial response, never a different partition."""
        if self.single_partition is not None:
            return self.single_partition
        if 1 <= self.partition <= len(self.partitions):
            return self.partitions[self.partition - 1]
        return None

    @property
    def partition_available(self) -> bool:
        """Whether the response actually contained the requested partition."""
        return self.selected_partition is not None

    @property
    def alarm_state(self) -> AlarmState:
        """A missing partition is unknown, not disarmed."""
        selected = self.selected_partition
        return selected.alarm_state if selected is not None else AlarmState.UNKNOWN


@dataclass(frozen=True)
class PanelSnapshot(_PartitionView):
    """Partition, zone, and communicator state read during one panel session."""

    device_id: int
    partition: int
    partitions: tuple[PartitionStatus, ...]
    zones: tuple[ZoneStatus, ...]
    communicator: ComStatus
    wifi: WifiDiagnostics | None = None
    sigfox_enabled: bool | None = None
    signal_sim1: float | None = None
    signal_sim2: float | None = None
    health: PanelHealth = field(default_factory=PanelHealth)
    wifi_report: WifiReport = field(default_factory=WifiReport)
    single_partition: PartitionStatus | None = None
    zone_assignments: ZoneAssignments | None = field(default=None, repr=False)


@dataclass(frozen=True)
class PanelStateUpdate:
    """A changed panel snapshot, or an explicit unavailable state."""

    snapshot: PanelSnapshot | None

    @property
    def available(self) -> bool:
        """Return whether the update contains a successful snapshot."""
        return self.snapshot is not None


@dataclass(frozen=True)
class AppVersionInfo:
    """Application version metadata."""

    live_version: str
    beta_version: str
    force_update_version: str
    terms_version: str | None
    privacy_version: str | None

    @staticmethod
    def from_json(data: dict[str, Any]) -> AppVersionInfo:
        """Return AppVersionInfo parsed from an API payload."""
        return AppVersionInfo(
            live_version=str(data.get("LiveVersion", "")),
            beta_version=str(data.get("BetaVersion", "")),
            force_update_version=str(data.get("ForceUpdateVersion", "")),
            terms_version=(
                str(data["TermsVersion"])
                if data.get("TermsVersion") is not None
                else None
            ),
            privacy_version=(
                str(data["PrivacyVersion"])
                if data.get("PrivacyVersion") is not None
                else None
            ),
        )


@dataclass(frozen=True)
class DeviceNotificationSubscriptions:
    """Push notification subscription settings for a device."""

    g1_emergency: int
    g2_other: int
    g3_power_monitoring: int
    g4_device_state: int
    g5_health_check: int
    g6_zone_bypass: int
    f1_cancel: int
    f2_panic: int
    partition_filter: Any

    @staticmethod
    def from_json(data: dict[str, Any]) -> DeviceNotificationSubscriptions:
        """Parse a DeviceNotificationSubscriptions payload."""
        return DeviceNotificationSubscriptions(
            g1_emergency=int(data.get("G1_Emergency", 0)),
            g2_other=int(data.get("G2_Other", 0)),
            g3_power_monitoring=int(data.get("G3_PowerMonitoring", 0)),
            g4_device_state=int(data.get("G4_DeviceState", 0)),
            g5_health_check=int(data.get("G5_HealthCheck", 0)),
            g6_zone_bypass=int(data.get("G6_ZoneBypass", 0)),
            f1_cancel=int(data.get("F1_Cancel", 0)),
            f2_panic=int(data.get("F2_Panic", 0)),
            partition_filter=data.get("PartitionFilter"),
        )


@dataclass(frozen=True)
class AccountSubscriptions:
    """Account-level communication preferences and acceptance records."""

    newsletter_emails: bool
    product_update_emails: bool
    terms_version: str | None
    terms_accepted_date: str | None
    privacy_version: str | None
    privacy_accepted_date: str | None
    has_cancel_code: bool
    has_duress_code: bool

    @staticmethod
    def from_json(data: dict[str, Any]) -> AccountSubscriptions:
        """Parse an AccountSubscriptions payload."""
        return AccountSubscriptions(
            newsletter_emails=bool(data.get("NewsletterEmails", False)),
            product_update_emails=bool(data.get("ProductUpdateEmails", False)),
            terms_version=data.get("TermsVersion"),
            terms_accepted_date=data.get("TermsAcceptedDate"),
            privacy_version=data.get("PrivacyVersion"),
            privacy_accepted_date=data.get("PrivacyAcceptedDate"),
            has_cancel_code=bool(data.get("HasCancelCode", False)),
            has_duress_code=bool(data.get("HasDuressCode", False)),
        )
