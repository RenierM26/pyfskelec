"""Watch ArmME or a separately provisioned MQTT 3.1.1 status feed."""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import closing, contextmanager, suppress
from copy import deepcopy
from dataclasses import KW_ONLY, dataclass, field, replace
import json
import secrets
import ssl
import string
import struct
from threading import TIMEOUT_MAX, Event
from time import monotonic
from typing import Literal, cast

from ._armme_mqtt import (
    DIAGNOSTIC_TOPICS,
    ArmMEFeed,
    ArmMEMqttDiagnostic,
    ArmMEMqttScope,
    ArmMEMqttSnapshot,
    ArmMEMqttStartup,
    ArmMEMqttTopic,
    ArmMEMqttUpdate,
    MqttCommunicatorSettings,
    MqttCommunicatorStatus,
    MqttPartitionStatus,
    MqttZoneStatus,
    PanelScope,
)
from .exceptions import (
    ArmMERequestError,
    MqttConnectionRefusedError,
    MqttFailureReason,
    MqttRefusalReason,
    MqttRequestError,
)
from .models import DeviceSummary, PanelSnapshot, PanelStateUpdate

try:
    from paho.mqtt import client as mqtt
    from paho.mqtt.enums import CallbackAPIVersion, ConnackCode, MQTTErrorCode
    from paho.mqtt.properties import Properties
    from paho.mqtt.reasoncodes import ReasonCode
except ModuleNotFoundError as error:
    if error.name not in {"paho", "paho.mqtt"}:
        raise
    raise ImportError("Install pyfskelec[mqtt] to use the MQTT subscriber") from None

__all__ = [
    "ArmMEMqttDiagnostic",
    "ArmMEMqttEventOptions",
    "ArmMEMqttInitialTimeout",
    "ArmMEMqttScope",
    "ArmMEMqttSnapshot",
    "ArmMEMqttStartup",
    "ArmMEMqttTopic",
    "ArmMEMqttUpdate",
    "MqttBroker",
    "MqttCommunicatorSettings",
    "MqttCommunicatorStatus",
    "MqttConnectionRefusedError",
    "MqttFailureReason",
    "MqttPartitionStatus",
    "MqttRefusalReason",
    "MqttRequestError",
    "MqttZoneStatus",
    "armme_mqtt_serial",
    "resolve_armme_mqtt_device",
    "watch_armme_events",
    "watch_armme_panel",
    "watch_mqtt_panel",
]

# Callback API v2 uses MQTT 5 reason numbers even on a 3.1.1 connection.
# Reverse Paho's public conversion, never its human-readable error text.
_CONNACK_CODES = {
    mqtt.convert_connack_rc_to_reason_code(code).value: int(code)
    for code in ConnackCode
    if code != ConnackCode.CONNACK_ACCEPTED
}

_LOOP_INTERVAL = 0.25
_PANEL_RENEW_AFTER = 170.0  # ArmME 5.2.9 checkMQTTPanelConnectionLifeCycle


class ArmMEMqttInitialTimeout(MqttRequestError):
    """No initial state before the deadline; no topic or payload in startup."""

    def __init__(self, startup: ArmMEMqttStartup) -> None:
        """Preserve the existing failure message for callers matching it."""
        super().__init__(MqttFailureReason.INITIAL_TIMEOUT)
        self.startup = startup


@dataclass(frozen=True)
class MqttBroker:
    """Broker settings supplied by the operator of a provisioned panel feed."""

    host: str
    _: KW_ONLY
    port: int = 8883
    username: str | None = field(default=None, repr=False)
    password: str | None = field(default=None, repr=False)
    client_id: str = field(default="", repr=False)
    tls_context: ssl.SSLContext | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ArmMEMqttEventOptions:
    """Optional event-only traffic reporting and communicator-scoped requests."""

    on_progress: Callable[[ArmMEMqttStartup], None] | None = field(
        default=None, repr=False
    )
    wildcard: Literal["+", "#"] | None = None
    request_settings: bool = False
    partitions: ArmMEMqttScope | None = None

    def __post_init__(self) -> None:
        if self.on_progress is not None and not callable(self.on_progress):
            raise ValueError("on_progress must be callable")
        wildcard: object = self.wildcard
        if wildcard is not None and (
            type(wildcard) is not str or wildcard not in ("+", "#")
        ):
            raise ValueError("wildcard must be +, # or None")
        if type(self.request_settings) is not bool:
            raise ValueError("request_settings must be a boolean")


@dataclass(frozen=True, slots=True, kw_only=True)
class _ArmMEOptions:
    scope: PanelScope | None = None
    on_diagnostic: Callable[[ArmMEMqttDiagnostic], None] | None = None
    on_subscribed: Callable[[ArmMEMqttStartup], None] | None = None
    events: ArmMEMqttEventOptions = field(default_factory=ArmMEMqttEventOptions)


@dataclass
class _Subscription[State: (PanelSnapshot, ArmMEMqttSnapshot)]:
    topics: tuple[str, ...] = field(repr=False)
    decode: Callable[[str, bytes], State | None]
    accept_retained: bool = False
    qos: int = 1
    session: _ArmMESession | None = field(default=None, repr=False)
    mid: int | None = None
    ready: bool = False
    error: ArmMERequestError | None = None
    latest: State | None = None
    startup: ArmMEMqttStartup | None = None
    initial_deadline: float | None = None
    listening: bool = False

    @property
    def filters(self) -> tuple[str, ...]:
        """Broaden only the SUBSCRIBE packet, never the decoder's allowlist."""
        if self.session and (wildcard := self.session.options.events.wildcard):
            return (f"{self.session.feed.output_topic}/{wildcard}",)
        return self.topics

    def check_deadline(self, startup_deadline: float | None = None) -> float:
        """Bound a broker poll or fail at the active startup or renewal deadline."""
        deadline = startup_deadline
        if deadline is None and self.session is not None:
            deadline = self.session.renewal_deadline
        if deadline is None:
            return _LOOP_INTERVAL
        remaining = deadline - monotonic()
        if remaining > 0:
            return min(_LOOP_INTERVAL, remaining)
        if startup_deadline is None:
            raise MqttRequestError(MqttFailureReason.RENEWAL_TIMEOUT)
        if self.startup is not None:
            raise ArmMEMqttInitialTimeout(self.startup)
        raise MqttRequestError(MqttFailureReason.INITIAL_TIMEOUT)

    def _progress(self) -> None:
        if self.startup is None or self.session is None:
            return
        if (notify := self.session.options.events.on_progress) is not None:
            try:
                notify(self.startup)
            except Exception:
                self.error = self.error or MqttRequestError(
                    MqttFailureReason.PROGRESS_CALLBACK
                )

    def service(self, client: mqtt.Client, timeout: float, *, has_state: bool) -> None:
        """Run ArmME startup and renewals only after the entire SUBACK."""
        session = self.session
        if session is None:
            return
        if session.started:
            if (
                session.renew(client, timeout, has_state=has_state)
                and self.startup is not None
            ):
                # Publish the new pending state even on an otherwise silent feed.
                self.startup = replace(self.startup, panel_request_answered=False)
                self._progress()
                if self.error:
                    raise self.error
            return
        try:
            session.start(client)
        finally:
            # Include successful queues even if a later publication fails.
            if self.startup is not None:
                self.startup = replace(
                    self.startup,
                    panel_request_queued=session.request is not None,
                    info_request_queued=session.info_queued,
                    settings_request_queued=session.settings_queued,
                )
                self._progress()
        if self.error:
            raise self.error
        # SUBACK and queueing are not a synthetic snapshot or a PIN receipt.
        notify = session.options.on_subscribed
        if self.startup is not None and notify is not None:
            try:
                notify(self.startup)
            except Exception:
                raise MqttRequestError(
                    MqttFailureReason.SUBSCRIPTION_CALLBACK
                ) from None
            self.listening = True

    def connected(
        self,
        client: mqtt.Client,
        _userdata: object,
        _flags: mqtt.ConnectFlags,
        reason: ReasonCode,
        _properties: Properties | None,
    ) -> None:
        if reason.is_failure:
            value = getattr(reason, "value", None)
            code = _CONNACK_CODES.get(value) if type(value) is int else None
            self.error = MqttConnectionRefusedError(code)
            return
        if self.startup is not None:
            self.startup = replace(self.startup, connack_accepted=True)
            self._progress()
            if self.error:
                return
        try:
            rc, self.mid = client.subscribe(
                [(topic, self.qos) for topic in self.filters]
            )
        except (OSError, ValueError, struct.error):
            self.error = MqttRequestError(MqttFailureReason.SUBSCRIPTION_FAILED)
            return
        if rc != mqtt.MQTT_ERR_SUCCESS or self.mid is None:
            self.error = MqttRequestError(MqttFailureReason.SUBSCRIPTION_FAILED)

    def subscribed(
        self,
        _client: mqtt.Client,
        _userdata: object,
        mid: int,
        reasons: list[ReasonCode],
        _properties: Properties | None,
    ) -> None:
        if mid != self.mid:
            return
        if len(reasons) != len(self.filters) or any(
            reason.is_failure for reason in reasons
        ):
            self.error = MqttRequestError(MqttFailureReason.SUBSCRIPTION_REFUSED)
            return
        self.ready = True
        if self.startup is not None:
            self.startup = replace(self.startup, suback_accepted=True)
            self._progress()

    def message(
        self, _client: mqtt.Client, _userdata: object, message: mqtt.MQTTMessage
    ) -> None:
        before_request = self.session is not None and not self.session.started
        if (report := self.startup) is not None:
            self.startup = replace(
                report,
                messages_received=report.messages_received + 1,
                messages_retained=report.messages_retained + int(bool(message.retain)),
                messages_before_request=report.messages_before_request
                + int(before_request),
            )
        try:
            diagnostic = self._decode_message(message, before_request)
        except MqttRequestError as err:
            # Raise from the reader, not through Paho's callback logger.
            self.error = err
            return
        finally:
            # Count even ignored frames and a terminal negative panel reply.
            self._progress()
        if diagnostic is not None and self.error is None and self.session is not None:
            self._observe(self.session, diagnostic)

    def _decode_message(
        self, message: mqtt.MQTTMessage, before_request: bool
    ) -> ArmMEMqttDiagnostic | None:
        if (
            self.mid is None
            or before_request
            or self.error is not None
            or (message.retain and not self.accept_retained)
        ):
            return None
        # Paho dispatches the message inside the poll. Reject an expired
        # renewal before decoding can count a reply and clear its deadline.
        if self.session is not None:
            self.check_deadline()
        try:
            topic = message.topic
            if topic not in self.topics:
                return None
            payload = bytes(message.payload)
            if (
                self.session is not None
                and topic in self.session.feed.diagnostic_topics
            ):
                diagnostic = self.session.feed.diagnostic(topic, payload)
                if diagnostic is not None and (report := self.startup) is not None:
                    self.startup = replace(
                        report, messages_diagnostic=report.messages_diagnostic + 1
                    )
                return diagnostic
            snapshot = self.decode(topic, payload)
        except (KeyError, TypeError, ValueError):
            self.error = MqttRequestError(MqttFailureReason.INVALID_STATE)
            return None
        if self.session is not None and (report := self.startup) is not None:
            acknowledgements = self.session.feed.panel_acknowledgements
            self.startup = replace(
                report,
                messages_decoded=report.messages_decoded + int(snapshot is not None),
                panel_acknowledgements=acknowledgements,
                panel_replies=self.session.feed.panel_replies,
                panel_request_answered=self.session.panel_answered,
                messages_ack_only=report.messages_ack_only
                + int(
                    snapshot is None
                    and acknowledgements > report.panel_acknowledgements
                ),
            )
        # A broker may send a retained message before SUBACK. Buffer the latest
        # state but never expose it until the requested subscription is confirmed.
        if snapshot is not None:
            self.latest = snapshot
        return None

    def _observe(self, session: _ArmMESession, diagnostic: ArmMEMqttDiagnostic) -> None:
        if session.options.on_diagnostic is None:
            return
        try:
            session.options.on_diagnostic(diagnostic)
        except Exception:
            # Do not let a callback exception escape through Paho's logger.
            self.error = MqttRequestError(MqttFailureReason.DIAGNOSTIC_CALLBACK)


def _configure(broker: MqttBroker, timeout: float, *, websockets: bool) -> mqtt.Client:
    if (
        not broker.host
        or any(char in broker.host for char in "/?#@\0")
        or any(char.isspace() for char in broker.host)
    ):
        raise ValueError("MQTT host must be a hostname or IP address, not a URL")
    if type(broker.port) is not int or not 0 < broker.port <= 65535:
        raise ValueError("MQTT port must be in 1..65535")
    if broker.password is not None and broker.username is None:
        raise ValueError("MQTT username is required when a password is supplied")

    context = (
        broker.tls_context
        if broker.tls_context is not None
        else ssl.create_default_context()
    )
    if not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
        raise ValueError("MQTT TLS requires certificate and hostname verification")
    try:
        client = mqtt.Client(
            CallbackAPIVersion.VERSION2,
            client_id=broker.client_id,
            clean_session=True,
            protocol=mqtt.MQTTv311,
            reconnect_on_failure=False,
            transport="websockets" if websockets else "tcp",
        )
        if websockets:
            client.ws_set_options(path="/mqtt")
        client.tls_set_context(context)
        client.connect_timeout = timeout
        if broker.username is not None:
            client.username_pw_set(broker.username, broker.password)
    except (OSError, ValueError, struct.error):
        raise MqttRequestError(MqttFailureReason.CLIENT_SETUP) from None
    return client


def _connect(client: mqtt.Client, broker: MqttBroker, keepalive: int) -> None:
    try:
        rc = client.connect(broker.host, broker.port, keepalive=keepalive)
    except (OSError, ValueError, struct.error):
        raise MqttRequestError(MqttFailureReason.CONNECTION_FAILED) from None
    if rc != mqtt.MQTT_ERR_SUCCESS:
        raise MqttRequestError(MqttFailureReason.CONNECTION_FAILED)


def _poll(client: mqtt.Client, timeout: float) -> bool:
    try:
        return client.loop(timeout=timeout) == mqtt.MQTT_ERR_SUCCESS
    except OSError:
        return False
    except struct.error:
        # Paho 2.1 can raise while parsing a malformed packet. This is
        # neither a broker refusal nor a signal to replay credentials.
        pass
    raise MqttRequestError(MqttFailureReason.INVALID_PACKET)


def _updates[State: (PanelSnapshot, ArmMEMqttSnapshot)](
    client: mqtt.Client, subscription: _Subscription[State], stop: Event, timeout: float
) -> Generator[State, None, bool]:
    deadline = monotonic() + timeout
    if subscription.session and subscription.session.options.on_subscribed is None:
        subscription.initial_deadline = deadline
    previous: State | None = None
    while not stop.is_set():
        # Event listeners finish startup at SUBACK, not at the first event.
        startup = deadline if previous is None and not subscription.listening else None
        connected = _poll(client, subscription.check_deadline(startup))
        # A stop requested during the blocking read must not erase its outcome.
        if subscription.error is not None:
            raise subscription.error
        if not connected:
            if startup is not None:
                raise MqttRequestError(MqttFailureReason.EARLY_DISCONNECT)
            return True

        if stop.is_set():
            break
        if not subscription.ready:
            continue
        # A blocking poll or callback can overrun its budget. Check again
        # before sending a PIN, announcing SUBACK or yielding initial state.
        subscription.check_deadline(startup)
        subscription.service(client, timeout, has_state=previous is not None)
        snapshot, subscription.latest = subscription.latest, None
        if snapshot is not None and snapshot != previous:
            # ArmMEFeed replaces its internal state on each delta; _watch_armme
            # copies it at the public boundary. A provisioned decoder can reuse
            # or expose mutable data, so still isolate its comparison state.
            previous = (
                snapshot if subscription.session is not None else deepcopy(snapshot)
            )
            yield snapshot
    return False


@contextmanager
def _observe_connack[State: (PanelSnapshot, ArmMEMqttSnapshot)](
    client: mqtt.Client, subscription: _Subscription[State]
) -> Iterator[None]:
    """Catch two refusals Paho 2.x consumes without calling on_connect."""
    # With reconnect_on_failure=False, Paho suppresses code 1 (downgrade)
    # and code 2 for an empty client ID (regeneration). Neither fallback is
    # safe to enable. Observe only this client's handler before Paho clears
    # the packet. If internals change, never infer a refusal from a generic
    # protocol error. The public callback handles all other refusals.
    name = "_handle_connack"
    handler = getattr(client, name, None)
    attributes = getattr(client, "__dict__", None)
    if (
        not callable(handler)
        or not isinstance(getattr(client, "_in_packet", None), dict)
        or not isinstance(attributes, dict)
        or name in attributes
    ):
        yield
        return

    def observe() -> MQTTErrorCode:
        result = cast(MQTTErrorCode, handler())
        if (
            result == mqtt.MQTT_ERR_PROTOCOL
            and subscription.mid is None
            and subscription.error is None
        ):
            frame = getattr(client, "_in_packet", None)
            if (
                isinstance(frame, dict)
                and frame.get("command") == mqtt.CONNACK
                and frame.get("remaining_length") == 2
            ):
                body = frame.get("packet")
                if body in (b"\x00\x01", b"\x00\x02"):
                    subscription.error = MqttConnectionRefusedError(body[1])
        return result

    setattr(client, name, observe)
    try:
        yield
    finally:
        delattr(client, name)


def _stream[State: (PanelSnapshot, ArmMEMqttSnapshot)](
    broker: MqttBroker,
    subscription: _Subscription[State],
    stop: Event,
    timeout: float,
    *,
    websockets: bool = False,
) -> Generator[State | None]:
    if not 0 < timeout <= TIMEOUT_MAX:
        raise ValueError(f"Require 0 < MQTT timeout <= {TIMEOUT_MAX} seconds")
    if stop.is_set():
        return
    client = _configure(broker, timeout, websockets=websockets)
    client.on_connect = subscription.connected
    client.on_subscribe = subscription.subscribed
    client.on_message = subscription.message
    try:
        _connect(client, broker, keepalive=60 if websockets else 30)
        with _observe_connack(client, subscription):
            disconnected = yield from _updates(client, subscription, stop, timeout)
    finally:
        with suppress(OSError):
            client.disconnect()
    # Cleanup can race a stop request. Report the loss once; the caller
    # still checks the stop event before attempting any reconnection.
    if disconnected:
        yield None


def watch_mqtt_panel(
    broker: MqttBroker,
    topics: tuple[str, ...],
    decode: Callable[[str, bytes], PanelSnapshot | None],
    *,
    device_id: int,
    partition: int = 1,
    timeout: float = 10.0,
    accept_retained: bool = False,
    stop_event: Event | None = None,
) -> Generator[PanelStateUpdate]:
    """Subscribe to known topics and yield distinct snapshots for the selected panel.

    The decoder returns a complete snapshot or None to ignore a message.
    This subscriber never publishes or requests panel state. Retained
    messages are ignored unless explicitly accepted.
    Startup failures raise; a broker disconnect after a snapshot emits one
    unavailable update and ends the stream. The caller owns retry/fallback.
    """
    if (
        not topics
        or len(set(topics)) != len(topics)
        or any(not topic or any(char in topic for char in "#+\0") for topic in topics)
    ):
        raise ValueError(
            "MQTT topics must be unique, nonempty exact names without wildcards"
        )
    if (
        type(device_id) is not int
        or device_id < 1
        or type(partition) is not int
        or partition < 1
    ):
        raise ValueError("MQTT device ID and partition must be positive integers")

    def checked(topic: str, payload: bytes) -> PanelSnapshot | None:
        snapshot = decode(topic, payload)
        if snapshot is not None and (
            not isinstance(snapshot, PanelSnapshot)
            or (snapshot.device_id, snapshot.partition) != (device_id, partition)
        ):
            raise MqttRequestError(MqttFailureReason.UNEXPECTED_STATE)
        return snapshot

    stop = stop_event if stop_event is not None else Event()
    subscription = _Subscription(topics, checked, accept_retained)
    with closing(_stream(broker, subscription, stop, timeout)) as stream:
        for snapshot in stream:
            yield PanelStateUpdate(snapshot)


def armme_mqtt_serial(
    device: DeviceSummary, *, alongside_https: bool = False
) -> str | None:
    """Check the advertised route and serial for state or separate HTTPS events."""
    if (
        type(alongside_https) is not bool
        or device.is_rest is not alongside_https
        or (alongside_https and not device.https_eligible)
        or device.enabled is not True
        or type(device.device_id) is not int
        or device.device_id < 1
    ):
        return None
    return _broker_serial(device.serial_no)


def _broker_serial(serial: str) -> str | None:
    if not isinstance(serial, str) or not serial.isascii() or not serial.isdecimal():
        return None
    key = serial.lstrip("0")
    return key if key and len(key) <= 19 else None


def resolve_armme_mqtt_device(
    devices: Iterable[DeviceSummary],
    device_id: int,
    serial: str,
    *,
    alongside_https: bool = False,
) -> DeviceSummary | None:
    """Resolve one exact device against the complete authenticated inventory.

    Require an unchanged raw serial and unique ID. All routes share the
    same broker namespace, including disabled and otherwise ineligible rows.
    """
    key = _broker_serial(serial)
    if type(device_id) is not int or device_id < 1 or key is None:
        return None
    match = None
    for device in devices:
        if device.device_id != device_id and _broker_serial(device.serial_no) != key:
            continue
        if (
            match is not None
            or device.device_id != device_id
            or device.serial_no != serial
            or armme_mqtt_serial(device, alongside_https=alongside_https) != key
        ):
            return None
        match = device
    return match


def _armme_broker(
    device: DeviceSummary, email: str, password: str, *, alongside_https: bool
) -> tuple[str, MqttBroker]:
    serial = armme_mqtt_serial(device, alongside_https=alongside_https)
    if serial is None:
        if alongside_https:
            raise ValueError(
                "ArmME events require an enabled HTTPS device with a valid decimal serial"
            )
        raise ValueError(
            "ArmME MQTT requires an enabled device with IsRest=false, a positive "
            "device ID and a valid decimal communicator serial"
        )
    if not email or not password or "\0" in email or "\0" in password:
        raise ValueError("ArmME MQTT requires account email and password")
    # Use a fresh five-character suffix, not the phone's session ID:
    # a duplicate client ID would evict the mobile client.
    suffix = "".join(
        secrets.choice(string.ascii_letters + string.digits) for _ in range(5)
    )
    return serial, MqttBroker(
        "ingress.srnservices.net",
        port=8084,
        username=email,
        password=password,
        client_id=f"ua_{serial}_{suffix}",
    )


def _request(client: mqtt.Client, topic: str, data: dict[str, object]) -> None:
    payload = json.dumps(data, separators=(",", ":")).encode("ascii")
    try:
        info = client.publish(topic, payload, qos=2, retain=False)
    except (OSError, ValueError, struct.error):
        raise MqttRequestError(MqttFailureReason.REQUEST_FAILED) from None
    if info.rc != mqtt.MQTT_ERR_SUCCESS:
        raise MqttRequestError(MqttFailureReason.REQUEST_FAILED)


@dataclass(frozen=True, slots=True)
class _PanelRequest:
    """One queued open or renewal. Never keep its PIN in the tracking record."""

    queued_at: float
    replies_at_open: int
    reply_deadline: float | None


@dataclass
class _ArmMESession:
    """ArmME's panel session has its own lifetime, separate from MQTT keepalive."""

    feed: ArmMEFeed
    panel_code: str | None = field(repr=False)
    options: _ArmMEOptions = field(repr=False)
    request: _PanelRequest | None = None
    info_queued: bool = False
    settings_queued: bool = False
    started: bool = False

    @property
    def panel_answered(self) -> bool:
        """A valid panel frame since the latest open counts even without a change."""
        return (
            self.request is not None
            and self.feed.panel_replies > self.request.replies_at_open
        )

    @property
    def panel_pending(self) -> bool:
        """Keep unanswered requests independent of optional progress reporting."""
        return self.request is not None and not self.panel_answered

    @property
    def renewal_deadline(self) -> float | None:
        """Initial opens follow startup policy; only renewals have a reply timer."""
        if self.request is None or self.panel_answered:
            return None
        return self.request.reply_deadline

    def _open(
        self, client: mqtt.Client, *, renewal_timeout: float | None = None
    ) -> None:
        topic = f"{self.feed.request_topic}/Panel"
        _request(client, topic, {"CON": {"ACT": True, "PIN": self.panel_code}})
        now = monotonic()
        self.request = _PanelRequest(
            now,
            self.feed.panel_replies,
            None if renewal_timeout is None else now + renewal_timeout,
        )

    def start(self, client: mqtt.Client) -> None:
        """Queue initial reads once, only after the full SUBACK."""
        root = self.feed.request_topic
        if self.panel_code is not None:
            self._open(client)
            _request(client, f"{root}/Panel", {"PST": {"REQ": True}})
        _request(client, f"{root}/Info", {"REQ": True})
        self.info_queued = True
        if self.options.events.request_settings:
            _request(client, f"{root}/Settings", {"REQ": True})
            self.settings_queued = True
        self.started = True

    def renew(self, client: mqtt.Client, timeout: float, *, has_state: bool) -> bool:
        """Return true only when a fresh panel request was queued."""
        if self.request is None or not self.panel_answered:
            return False
        # Native feeds need visible state. A quiet event listener can
        # renew after a positive panel reply, never on radio traffic alone.
        if self.options.on_subscribed is None and not has_state:
            return False
        if monotonic() - self.request.queued_at < _PANEL_RENEW_AFTER:
            return False
        self._open(client, renewal_timeout=timeout)
        return True


def _validate_diagnostic_topics(topics: object) -> None:
    # Untyped callers must not be able to smuggle in a wildcard or Panel.
    if (
        type(topics) is not tuple
        or not topics
        or any(
            type(name) is not str or name not in DIAGNOSTIC_TOPICS for name in topics
        )
        or len(set(topics)) != len(topics)
    ):
        raise ValueError(
            "Choose unique diagnostic topics from Settings, Wifi, Request and WTT"
        )


# Keep existing public keyword arguments when adding optional progress reports.
def watch_armme_panel(  # noqa: PLR0913
    device: DeviceSummary,
    *,
    email: str,
    password: str,
    panel_code: str | None,
    timeout: float = 15.0,
    reconnect_delay: float | None = None,
    stop_event: Event | None = None,
    include_sim_suffix: bool = False,
    partitions: ArmMEMqttScope | None = None,
    on_progress: Callable[[ArmMEMqttStartup], None] | None = None,
    on_diagnostic: Callable[[ArmMEMqttDiagnostic], None] | None = None,
    diagnostic_topics: tuple[ArmMEMqttTopic, ...] | None = None,
) -> Generator[ArmMEMqttUpdate]:
    """Watch ArmME v1 over verified WSS for an explicitly non-REST device.

    Pass a panel code for live partition and zone status, or None to request
    only communicator information. In panel mode the code also renews the
    panel connection every 170 seconds. Never sends alarm or settings commands.
    Only include_sim_suffix=True retains the last four digits of a reported
    ICCID. These do not establish the active SIM slot.
    The first update per connection and ArmMEMqttInitialTimeout expose a
    redacted startup summary. The first update also carries initial_deadline,
    the monotonic deadline set just after connect, for local state filtering.
    Pass partitions="assigned" or a tuple of granted partitions to scope
    state and the first-state deadline. None preserves the raw feed.
    Pass on_progress for live reports, including pending renewals and
    valid panel replies without new state. Counts reset on reconnect.
    Pass on_diagnostic to passively observe Settings,
    Wifi, Request and WTT or a nonempty tuple of these in diagnostic_topics.
    The synchronous callback runs on the consuming thread; keep it short.
    Diagnostics neither trigger publications nor establish panel readiness.
    A network loss after startup yields one unavailable update even if a
    stop is requested during cleanup. A healthy stop ends silently. Opt in
    to reconnect after a delay. Never reconnect after failed startup,
    refusal or a disconnect with a panel request still unanswered.
    """
    yield from _watch_armme(
        device.device_id,
        _armme_broker(device, email, password, alongside_https=False),
        panel_code=panel_code,
        timeout=timeout,
        reconnect_delay=reconnect_delay,
        stop_event=stop_event,
        include_sim_suffix=include_sim_suffix,
        diagnostic_topics=diagnostic_topics,
        options=_ArmMEOptions(
            on_diagnostic=on_diagnostic,
            events=ArmMEMqttEventOptions(on_progress=on_progress),
            scope=PanelScope.resolve(device, partitions, alongside_https=False),
        ),
    )


def watch_armme_events(
    device: DeviceSummary,
    *,
    email: str,
    password: str,
    panel_code: str | None,
    on_subscribed: Callable[[ArmMEMqttStartup], None],
    timeout: float = 15.0,
    stop_event: Event | None = None,
    on_diagnostic: Callable[[ArmMEMqttDiagnostic], None] | None = None,
    diagnostic_topics: tuple[ArmMEMqttTopic, ...] | None = None,
    options: ArmMEMqttEventOptions | None = None,
) -> Generator[ArmMEMqttUpdate]:
    """Opt into a separate event subscription for a verified HTTPS device.

    After SUBACK and request queuing, on_subscribed runs once on the reader
    thread. This signals broker acceptance, NOT usable state or PIN success.
    No initial state is required; timeout still bounds connection setup and
    panel renewal replies. Pass None for panel_code to avoid panel requests.
    A silent initial PIN is never repeated. There is no automatic reconnect.

    options.on_progress receives cumulative, redacted counts on the reader
    thread, including ignored messages and observed positive CON replies.
    options.partitions scopes panel rows, never the SUBACK readiness signal.
    A serial-scoped wildcard never enables decoding extra topics. A single
    settings read requires an opted-in Settings diagnostic callback.
    """
    if options is not None and type(options) is not ArmMEMqttEventOptions:
        raise ValueError("Expected ArmMEMqttEventOptions")
    options = options or ArmMEMqttEventOptions()
    if not callable(on_subscribed):
        raise ValueError("ArmME events require an on_subscribed callback")
    yield from _watch_armme(
        device.device_id,
        _armme_broker(device, email, password, alongside_https=True),
        panel_code=panel_code,
        timeout=timeout,
        reconnect_delay=None,
        stop_event=stop_event,
        include_sim_suffix=False,
        diagnostic_topics=diagnostic_topics,
        options=_ArmMEOptions(
            on_diagnostic=on_diagnostic,
            on_subscribed=on_subscribed,
            events=options,
            scope=PanelScope.resolve(device, options.partitions, alongside_https=True),
        ),
    )


def _watch_armme(
    device_id: int,
    connection: tuple[str, MqttBroker],
    *,
    panel_code: str | None,
    timeout: float,
    reconnect_delay: float | None,
    stop_event: Event | None,
    include_sim_suffix: bool,
    diagnostic_topics: tuple[ArmMEMqttTopic, ...] | None,
    options: _ArmMEOptions,
) -> Generator[ArmMEMqttUpdate]:
    on_diagnostic = options.on_diagnostic
    if options.scope is not None and panel_code is None:
        raise ValueError("A partition scope requires panel monitoring")
    if type(include_sim_suffix) is not bool:
        raise ValueError("include_sim_suffix must be a boolean")
    if on_diagnostic is None and diagnostic_topics is not None:
        raise ValueError("diagnostic_topics requires on_diagnostic")
    selected: tuple[ArmMEMqttTopic, ...] = ()
    if on_diagnostic is not None:
        if not callable(on_diagnostic):
            raise ValueError("on_diagnostic must be callable")
        selected = DIAGNOSTIC_TOPICS if diagnostic_topics is None else diagnostic_topics
        _validate_diagnostic_topics(selected)
    if options.events.request_settings and "Settings" not in selected:
        raise ValueError("request_settings requires a Settings diagnostic subscription")
    serial, broker = connection
    if panel_code is not None and not (
        isinstance(panel_code, str) and panel_code.isascii() and panel_code.isdecimal()
    ):
        raise ValueError("An ArmME panel code must be a string of digits")
    if reconnect_delay is not None and not 0 < reconnect_delay <= TIMEOUT_MAX:
        raise ValueError("Invalid MQTT reconnect delay")

    stop = stop_event if stop_event is not None else Event()
    while not stop.is_set():
        feed = ArmMEFeed(
            device_id,
            serial,
            panel=panel_code is not None,
            wait_for_panel=options.on_subscribed is None,
            include_sim_suffix=include_sim_suffix,
            diagnostic_topics=selected,
            scope=options.scope,
        )
        session = _ArmMESession(feed, panel_code, options)
        subscription = _Subscription(
            feed.topics, feed.decode, qos=0, session=session, startup=ArmMEMqttStartup()
        )
        with closing(
            _stream(broker, subscription, stop, timeout, websockets=True)
        ) as stream:
            first = True
            for snapshot in stream:
                # Keep startup frozen at the first update, even with live reports.
                startup = subscription.startup if first else None
                deadline = subscription.initial_deadline if first else None
                first = False
                if options.events.on_progress is None:
                    subscription.startup = None
                yield ArmMEMqttUpdate(
                    deepcopy(snapshot), startup=startup, initial_deadline=deadline
                )
        # A fresh feed would lose the outstanding request and resend its
        # PIN. Preserve the single loss update above but never replay it.
        if (
            session.panel_pending
            or reconnect_delay is None
            or stop.wait(reconnect_delay)
        ):
            return
