"""ArmME v1 status messages. No broker I/O or account credentials here."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, fields, replace
import json
from typing import Any, Literal

from .exceptions import MqttFailureReason, MqttRequestError
from .models import DeviceSummary, PartitionStatus, ZoneStatus


@dataclass(frozen=True, kw_only=True)
class MqttPartitionStatus(PartitionStatus):
    """Partition flags plus the original PST status word."""

    status: int
    # A status word explicitly carries both flags even when the bits are clear.
    ac_fail_reported: bool = field(default=True, init=False, repr=False)
    stay_armed1_reported: bool = field(default=True, init=False, repr=False)
    # These bits are required on MQTT, even though HTTP can omit them.
    arm_failed: bool = field()
    battery_failure: bool = field()


@dataclass(frozen=True, kw_only=True)
class MqttZoneStatus(ZoneStatus):
    """Zone flags plus the low-battery bit reported in ZST."""

    battery_low: bool = field()


@dataclass(frozen=True)
class MqttCommunicatorStatus:
    """Reported communicator values, not inferred panel zones or HTTPS units."""

    voltage: int | None = None
    voltage_usb: int | None = None
    voltage_battery: int | None = None
    gsm_signal_strength: int | None = None
    gsm_carrier_mode: str | None = None
    gsm_carrier: str | None = None
    panel_serial_state: str | None = None
    wifi_connected: bool | None = None
    wifi_server: bool | None = None
    active_link: int | None = None
    firmware_version: str | None = None
    inputs: dict[int, bool] = field(default_factory=dict)
    outputs: dict[int, bool] = field(default_factory=dict)
    zones: dict[int, bool] = field(default_factory=dict)
    gsm_firmware_version: str | None = None
    active_path: Literal["wifi"] | None = None
    sim_last_four: str | None = field(default=None, repr=False)


type ArmMEMqttTopic = Literal["Settings", "Wifi", "Request", "WTT"]
DIAGNOSTIC_TOPICS: tuple[ArmMEMqttTopic, ...] = ("Settings", "Wifi", "Request", "WTT")


@dataclass(frozen=True, slots=True, kw_only=True)
class MqttCommunicatorSettings:
    """Fields in one Settings message. Timers are raw, with no assumed units."""

    send_panel_account_code: bool | None
    send_power_up: bool | None
    send_rf_auto_test: bool | None
    auto_test_timer: int | None
    ac_fail_delay: int | None
    ac_restore_delay: int | None
    low_battery_delay: int | None
    serial_format: int | None
    serial_no_comms_timer: int | None
    contact_no_comms_timer: int | None
    suppress_dial_tone: bool | None
    zone_count: int | None
    input_count: int | None
    output_count: int | None


@dataclass(frozen=True, slots=True, kw_only=True)
class ArmMEMqttDiagnostic:
    """One passive report. No raw topic, names, addresses or command contents."""

    topic: ArmMEMqttTopic
    settings: MqttCommunicatorSettings | None = None
    sections: tuple[str, ...] = ()
    network_count: int | None = None


@dataclass(frozen=True)
class ArmMEMqttSnapshot:
    """Only values seen on this connection, keyed by the reported indices."""

    device_id: int = field(repr=False)
    partitions: dict[int, MqttPartitionStatus] = field(default_factory=dict)
    zones: dict[int, MqttZoneStatus] = field(default_factory=dict)
    communicator: MqttCommunicatorStatus = field(default_factory=MqttCommunicatorStatus)


type ArmMEMqttScope = Literal["assigned"] | tuple[int, ...]


@dataclass(frozen=True, slots=True)
class PanelScope:
    """Frozen account and selection boundary for one ArmME watcher."""

    partitions: frozenset[int] | None
    include_zones: bool

    @classmethod
    def resolve(
        cls,
        device: DeviceSummary,
        requested: object,
        *,
        alongside_https: bool,
    ) -> PanelScope | None:
        """Bind a caller's selection to verified grants before connecting."""
        if requested is None:
            return None
        if type(requested) is str and requested == "assigned":
            access = device.partition_access
            if not access or any(
                type(row.partition) is int and row.partition == -1 for row in access
            ):
                return cls(None, not alongside_https)
            numbers = frozenset(
                row.partition
                for row in access
                if type(row.partition) is int and 1 <= row.partition <= 65535
            )
            if not numbers:
                raise ValueError("No assigned MQTT partitions")
            return cls(numbers, False)
        if (
            type(requested) is not tuple
            or not requested
            or any(
                type(n) is not int
                or not 1 <= n <= 65535
                or not device.has_partition_access(n)
                for n in requested
            )
            or len(set(requested)) != len(requested)
        ):
            raise ValueError("Expected 'assigned' or distinct assigned MQTT partitions")
        return cls(frozenset(requested), False)

    def apply(self, snapshot: ArmMEMqttSnapshot) -> ArmMEMqttSnapshot:
        """Never infer panel zone membership from unscoped MQTT indices."""
        if self.include_zones:
            return snapshot
        rows = snapshot.partitions
        if self.partitions is not None:
            rows = {n: row for n, row in rows.items() if n in self.partitions}
        return replace(snapshot, partitions=rows, zones={})


@dataclass(frozen=True, slots=True, kw_only=True)
class ArmMEMqttStartup:
    """Immutable connection milestones and counters at one point in time."""

    connack_accepted: bool = False
    suback_accepted: bool = False
    info_request_queued: bool = False
    messages_received: int = 0
    messages_retained: int = 0
    messages_before_request: int = 0
    messages_decoded: int = 0
    messages_diagnostic: int = 0
    panel_request_queued: bool = False
    settings_request_queued: bool = False
    panel_acknowledgements: int = 0
    messages_ack_only: int = 0
    panel_replies: int = 0
    panel_request_answered: bool = False

    @property
    def panel_request_pending(self) -> bool:
        """Return whether the most recent queued open still lacks a panel reply."""
        return self.panel_request_queued and not self.panel_request_answered

    @property
    def messages_ignored(self) -> int:
        """Count non-deliveries, without double counting a CON with new state."""
        return (
            self.messages_received
            - self.messages_decoded
            - self.messages_diagnostic
            - self.messages_ack_only
        )


@dataclass(frozen=True)
class ArmMEMqttUpdate:
    """One changed state, or a lost connection when snapshot is None.

    The first native state carries the original time.monotonic() deadline
    for consumers that need to filter it. This is not a wall-clock time.
    """

    snapshot: ArmMEMqttSnapshot | None
    startup: ArmMEMqttStartup | None = field(
        default=None, kw_only=True, compare=False, repr=False
    )
    initial_deadline: float | None = field(
        default=None, kw_only=True, compare=False, repr=False
    )

    @property
    def available(self) -> bool:
        """Return whether this update contains state from the current connection."""
        return self.snapshot is not None


def _partition(word: int) -> MqttPartitionStatus:
    # ArmME 5.2.9 PanelNotifier.updatePanelInfoFromMQTT. The app's sleep
    # action also tests the second partial-arm bit, depending on panel type.
    return MqttPartitionStatus(
        status=word,
        away_armed=bool(word & 0x03),
        stay_armed1=bool(word & 0x04),
        additional_stay_armed={
            2: bool(word & 0x08),
            3: bool(word & 0x10),
            4: bool(word & 0x20),
        },
        sleep_armed=bool(word & 0x48),
        arm_failed=bool(word & 0x80),
        alarmed=bool(word & 0x100),
        panic_alarmed=bool(word & 0x200),
        silent_alarmed=bool(word & 0x400),
        burglar_alarmed=bool(word & 0x800),
        medical_alarmed=bool(word & 0x1000),
        other_alarmed=bool(word & 0x6000),
        not_ready_status=bool(word & 0x8000),
        ac_fail=bool(word & 0x40000),
        battery_failure=bool(word & 0x80000),
    )


def _zone(word: int) -> MqttZoneStatus:
    # PanelNotifier.updatePanelZoneStatusFromMQTT, not the REST Status field.
    return MqttZoneStatus(
        status=word,
        is_active=bool(word & 1),
        alarmed=bool(word & 2),
        manual_bypassed=bool(word & 4),
        auto_bypassed=bool(word & 8),
        bypassed=bool(word & 12),
        battery_low=bool(word & 16),
        tamper=bool(word & 32),
        supervision_fault=bool(word & 64),
    )


def _rows[Status](rows: object, decode: Callable[[int], Status]) -> dict[int, Status]:
    if not isinstance(rows, list):
        raise ValueError
    result: dict[int, Status] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError
        index, word = row.get("IND"), row.get("STA")
        if type(index) is not int or not 1 <= index <= 65535 or index in result:
            raise ValueError
        if type(word) is not int or not 0 <= word <= 0xFFFFFFFF:
            raise ValueError
        result[index] = decode(word)
    return result


def _panel(previous: ArmMEMqttSnapshot, data: dict[str, Any]) -> ArmMEMqttSnapshot:
    if "CON" in data:
        connection = data["CON"]
        if not isinstance(connection, dict):
            raise MqttRequestError(MqttFailureReason.INVALID_RESPONSE)
        status, error = connection.get("STA"), connection.get("ERR")
        # The app accepts ERR 2 only on an already connected panel.
        if (
            (status is not None and status is not True)
            or (error is not None and type(error) is not int)
            or (error not in (None, 0, -1) and not (status is True and error == 2))
        ):
            raise MqttRequestError(MqttFailureReason.PANEL_REFUSED_OR_CLOSED)

    # Construct both changes before replacing either map. A malformed frame
    # must never leave a partly applied partition/zone update behind.
    return replace(
        previous,
        partitions=previous.partitions | _rows(data.get("PST", []), _partition),
        zones=previous.zones | _rows(data.get("ZST", []), _zone),
    )


def _value[Value: (int, str, bool)](
    data: dict[str, Any], key: str, kind: type[Value], old: Value | None
) -> Value | None:
    value = data.get(key)
    if value is None:
        return old
    if type(value) is not kind:
        raise ValueError
    return value


def _count(data: dict[str, Any], key: str) -> int | None:
    rows = data.get(key)
    if rows is None:
        return None
    if not isinstance(rows, list):
        raise ValueError
    return len(rows)


def _settings(data: dict[str, Any]) -> MqttCommunicatorSettings:
    # ArmME 5.2.9: ArmMeCommunicatorNotifier.processMessage /Settings.
    return MqttCommunicatorSettings(
        send_panel_account_code=_value(data, "SPA", bool, None),
        send_power_up=_value(data, "SPU", bool, None),
        send_rf_auto_test=_value(data, "SRA", bool, None),
        auto_test_timer=_value(data, "ATT", int, None),
        ac_fail_delay=_value(data, "AFD", int, None),
        ac_restore_delay=_value(data, "ARD", int, None),
        low_battery_delay=_value(data, "LBD", int, None),
        serial_format=_value(data, "SFM", int, None),
        serial_no_comms_timer=_value(data, "SNC", int, None),
        contact_no_comms_timer=_value(data, "CNC", int, None),
        suppress_dial_tone=_value(data, "CSD", bool, None),
        zone_count=_count(data, "ZNS"),
        input_count=_count(data, "INP"),
        output_count=_count(data, "OTS"),
    )


def _diagnostic(
    topic: ArmMEMqttTopic, data: dict[str, Any]
) -> ArmMEMqttDiagnostic | None:
    # Only return locally defined names. Request has no verified payload schema.
    if topic == "Request":
        return ArmMEMqttDiagnostic(topic=topic)
    if topic == "Settings":
        settings = _settings(data)
        if all(getattr(settings, f.name) is None for f in fields(settings)):
            return None
        return ArmMEMqttDiagnostic(topic=topic, settings=settings)
    keys = (
        ("SET", "INF", "NSD")
        if topic == "Wifi"
        else ("SET", "RED", "LEA", "DEL", "LAC", "DST", "RST", "CMD")
    )
    sections = tuple(key for key in keys if key in data)
    if not sections or any(not isinstance(data[key], dict) for key in sections):
        return None
    # Wifi SET can contain a password; INF has addresses and NSD lists SSIDs.
    count = _count(data["NSD"], "NTS") if "NSD" in sections else None
    return ArmMEMqttDiagnostic(topic=topic, sections=sections, network_count=count)


def _channels(
    data: dict[str, Any], pattern: str, count: int, old: dict[int, bool]
) -> dict[int, bool]:
    result = old.copy()
    for index in range(1, count + 1):
        value = _value(data, pattern.format(index), bool, None)
        if value is not None:
            result[index] = value
    return result


def _status(
    old: MqttCommunicatorStatus, data: dict[str, Any]
) -> MqttCommunicatorStatus:
    # Raw fields retain the last observation, including across partial updates.
    # Never use a cached ALI with a new carrier or Wi-Fi status to infer a path.
    path = old.active_path
    if any(key in data for key in ("ALI", "WIC", "WIS", "GSS", "GCM", "GNW")):
        path = (
            "wifi"
            if data.get("ALI") == 1
            and data.get("WIC") is True
            and data.get("WIS") is True
            else None
        )
    return replace(
        old,
        active_path=path,
        voltage=_value(data, "VIN", int, old.voltage),
        voltage_usb=_value(data, "VUS", int, old.voltage_usb),
        voltage_battery=_value(data, "VBA", int, old.voltage_battery),
        gsm_signal_strength=_value(data, "GSS", int, old.gsm_signal_strength),
        gsm_carrier_mode=_value(data, "GCM", str, old.gsm_carrier_mode),
        gsm_carrier=_value(data, "GNW", str, old.gsm_carrier),
        panel_serial_state=_value(data, "PAN", str, old.panel_serial_state),
        wifi_connected=_value(data, "WIC", bool, old.wifi_connected),
        wifi_server=_value(data, "WIS", bool, old.wifi_server),
        active_link=_value(data, "ALI", int, old.active_link),
        inputs=_channels(data, "I{}H", 7, old.inputs),
        outputs=_channels(data, "O{}A", 2, old.outputs),
        zones=_channels(data, "Z{}A", 3, old.zones),
    )


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError
    return data


def _sim_suffix(value: object) -> str | None:
    """Only project the suffix of a complete, decimal ICCID-shaped value."""
    if type(value) is int and 10**17 <= value < 10**22:
        value = str(value)
    if (
        isinstance(value, str)
        and 18 <= len(value) <= 22
        and value.isascii()
        and value.isdecimal()
    ):
        return value[-4:]
    return None


class ArmMEFeed:
    """Merge one serial's live deltas. Create a fresh cache for each connection."""

    def __init__(
        self,
        device_id: int,
        serial: str,
        *,
        panel: bool,
        wait_for_panel: bool = True,
        include_sim_suffix: bool = False,
        diagnostic_topics: tuple[ArmMEMqttTopic, ...] = (),
        scope: PanelScope | None = None,
    ) -> None:
        self._scope = scope
        self._include_sim_suffix = include_sim_suffix is True
        self._snapshot = ArmMEMqttSnapshot(device_id)
        self.panel_replies = 0
        self.panel_acknowledgements = 0
        self._wait_for_panel = panel and wait_for_panel
        self.request_topic = f"Dev/ArmMe/v1/In/{serial}"
        self.output_topic = root = f"Dev/ArmMe/v1/Out/{serial}"
        self.topics: tuple[str, ...] = (f"{root}/Status", f"{root}/Info")
        if panel:
            self.topics += (f"{root}/Panel",)
        self.diagnostic_topics: dict[str, ArmMEMqttTopic] = {
            f"{root}/{name}": name for name in diagnostic_topics
        }
        self.topics += tuple(self.diagnostic_topics)

    def diagnostic(self, topic: str, payload: bytes) -> ArmMEMqttDiagnostic | None:
        """Parse only selected passive topics, never merge them into state."""
        name = self.diagnostic_topics.get(topic)
        if name is None:
            return None
        try:
            data = json.loads(payload.decode("utf-8"), object_pairs_hook=_object)
            if isinstance(data, dict):
                return _diagnostic(name, data)
        except (ValueError, RecursionError):
            return None
        return None

    def decode(self, topic: str, payload: bytes) -> ArmMEMqttSnapshot | None:
        """Ignore unrelated, malformed and duplicate messages without losing state."""
        if topic not in self.topics or topic in self.diagnostic_topics:
            return None
        old = self._snapshot
        try:
            data = json.loads(payload.decode("utf-8"), object_pairs_hook=_object)
            if not isinstance(data, dict):
                return None
            if topic.endswith("/Panel"):
                new = _panel(old, data)
                # A renewal can be acknowledged without a change of state.
                acknowledged = data.get("CON", {}).get("STA") is True
                if acknowledged:
                    self.panel_acknowledgements += 1
                if data.get("PST") or data.get("ZST") or acknowledged:
                    self.panel_replies += 1
                # Count even a duplicate or out-of-scope reply for the session,
                # but only cache and compare what the watcher may deliver.
                if self._scope is not None:
                    new = self._scope.apply(new)
            elif topic.endswith("/Status"):
                new = replace(old, communicator=_status(old.communicator, data))
            else:
                # No full SIM, IMEI, MAC or other identifiers in the cache.
                suffix = old.communicator.sim_last_four
                if self._include_sim_suffix and "ICC" in data:
                    suffix = _sim_suffix(data["ICC"])
                firmware = _value(data, "FWV", str, old.communicator.firmware_version)
                modem = data.get("GFW")
                new = replace(
                    old,
                    communicator=replace(
                        old.communicator,
                        firmware_version=firmware,
                        sim_last_four=suffix,
                        gsm_firmware_version=modem
                        if isinstance(modem, str) and modem.strip()
                        else old.communicator.gsm_firmware_version,
                    ),
                )
        except (ValueError, RecursionError):
            return None
        if new == old:
            return None
        self._snapshot = new
        if self._wait_for_panel and not (new.partitions or new.zones):
            return None
        return new
