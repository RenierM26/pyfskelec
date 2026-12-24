"""Read panel state from an explicitly provisioned MQTT 3.1.1 feed."""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import suppress
from copy import deepcopy
from dataclasses import KW_ONLY, dataclass, field
import ssl
from threading import TIMEOUT_MAX, Event
from time import monotonic

from .exceptions import ArmMERequestError
from .models import PanelSnapshot, PanelStateUpdate

try:
    from paho.mqtt import client as mqtt
    from paho.mqtt.enums import CallbackAPIVersion
    from paho.mqtt.properties import Properties
    from paho.mqtt.reasoncodes import ReasonCode
except ModuleNotFoundError as error:
    if error.name not in {"paho", "paho.mqtt"}:
        raise
    raise ImportError("Install pyfskelec[mqtt] to use the MQTT subscriber") from None

_LOOP_INTERVAL = 0.25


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


@dataclass
class _Subscription:
    topics: tuple[str, ...]
    decode: Callable[[str, bytes], PanelSnapshot | None]
    device_id: int
    partition: int
    accept_retained: bool
    mid: int | None = None
    ready: bool = False
    error: str | None = None
    latest: PanelSnapshot | None = None

    def connected(
        self,
        client: mqtt.Client,
        _userdata: object,
        _flags: mqtt.ConnectFlags,
        reason: ReasonCode,
        _properties: Properties | None,
    ) -> None:
        if reason.is_failure:
            self.error = "MQTT broker rejected the connection"
            return
        rc, self.mid = client.subscribe([(topic, 1) for topic in self.topics])
        if rc != mqtt.MQTT_ERR_SUCCESS or self.mid is None:
            self.error = "MQTT subscription could not be requested"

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
        if len(reasons) != len(self.topics) or any(reason.is_failure for reason in reasons):
            self.error = "MQTT broker did not accept all requested topics"
            return
        self.ready = True

    def message(self, _client: mqtt.Client, _userdata: object, message: mqtt.MQTTMessage) -> None:
        if (
            self.mid is None
            or self.error is not None
            or (message.retain and not self.accept_retained)
        ):
            return
        try:
            topic = message.topic
            if topic not in self.topics:
                return
            snapshot = self.decode(topic, bytes(message.payload))
        except (KeyError, TypeError, ValueError):
            self.error = "Invalid MQTT panel state"
            return
        if snapshot is None:
            return
        if not isinstance(snapshot, PanelSnapshot) or (snapshot.device_id, snapshot.partition) != (
            self.device_id,
            self.partition,
        ):
            self.error = "Unexpected MQTT panel state"
            return
        # A broker may send a retained message before SUBACK. Buffer the latest
        # state but never expose it until the requested subscription is confirmed.
        self.latest = snapshot


def _configure(broker: MqttBroker, timeout: float) -> mqtt.Client:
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

    context = broker.tls_context if broker.tls_context is not None else ssl.create_default_context()
    if not context.check_hostname or context.verify_mode != ssl.CERT_REQUIRED:
        raise ValueError("MQTT TLS requires certificate and hostname verification")
    try:
        client = mqtt.Client(
            CallbackAPIVersion.VERSION2,
            client_id=broker.client_id,
            clean_session=True,
            protocol=mqtt.MQTTv311,
            reconnect_on_failure=False,
        )
        client.tls_set_context(context)
        client.connect_timeout = timeout
        if broker.username is not None:
            client.username_pw_set(broker.username, broker.password)
    except (OSError, ValueError):
        raise ArmMERequestError("Could not configure the MQTT client") from None
    return client


def _connect(client: mqtt.Client, broker: MqttBroker) -> None:
    try:
        rc = client.connect(broker.host, broker.port, keepalive=30)
    except (OSError, ValueError):
        raise ArmMERequestError("MQTT broker connection failed") from None
    if rc != mqtt.MQTT_ERR_SUCCESS:
        raise ArmMERequestError("MQTT broker connection failed")


def _poll(client: mqtt.Client, timeout: float) -> bool:
    try:
        return client.loop(timeout=timeout) == mqtt.MQTT_ERR_SUCCESS
    except OSError:
        return False


def _updates(
    client: mqtt.Client, subscription: _Subscription, stop: Event, timeout: float
) -> Generator[PanelStateUpdate, None, bool]:
    deadline = monotonic() + timeout
    previous: PanelSnapshot | None = None
    while not stop.is_set():
        wait = _LOOP_INTERVAL
        if previous is None:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise ArmMERequestError("Timed out waiting for the initial MQTT panel state")
            wait = min(wait, remaining)

        connected = _poll(client, wait)
        if stop.is_set():
            break
        if subscription.error is not None:
            raise ArmMERequestError(subscription.error)
        if not connected:
            if previous is None:
                raise ArmMERequestError("MQTT disconnected before the initial panel state")
            return True

        if not subscription.ready:
            continue
        snapshot, subscription.latest = subscription.latest, None
        if snapshot is not None and snapshot != previous:
            previous = deepcopy(snapshot)
            yield PanelStateUpdate(snapshot)
    return False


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
) -> Generator[PanelStateUpdate, None, None]:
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
        raise ValueError("MQTT topics must be unique, nonempty exact names without wildcards")
    if type(device_id) is not int or device_id < 1 or type(partition) is not int or partition < 1:
        raise ValueError("MQTT device ID and partition must be positive integers")
    if not 0 < timeout <= TIMEOUT_MAX:
        raise ValueError(f"Require 0 < MQTT timeout <= {TIMEOUT_MAX} seconds")

    stop = stop_event if stop_event is not None else Event()
    if stop.is_set():
        return
    client = _configure(broker, timeout)
    subscription = _Subscription(topics, decode, device_id, partition, accept_retained)
    client.on_connect = subscription.connected
    client.on_subscribe = subscription.subscribed
    client.on_message = subscription.message
    try:
        _connect(client, broker)
        disconnected = yield from _updates(client, subscription, stop, timeout)
    finally:
        with suppress(OSError):
            client.disconnect()
    if disconnected and not stop.is_set():
        yield PanelStateUpdate(None)
