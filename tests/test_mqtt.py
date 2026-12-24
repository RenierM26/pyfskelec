"""Exercise the optional MQTT transport without contacting a real panel."""

from __future__ import annotations

from collections.abc import Callable, Iterable
import ssl
from threading import Event
import traceback
from unittest.mock import Mock

from paho.mqtt import client as mqtt
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode
import pytest

from pyfskelec import ArmMERequestError, ComStatus, PanelSnapshot, ZoneStatus, mqtt as panel_mqtt
from pyfskelec.mqtt import MqttBroker, watch_mqtt_panel

_DEVICE = 42
_PARTIAL = b"partial"
_INVALID = b"invalid"
_OTHER_DEVICE = b"other-device"
_OTHER_PARTITION = b"other-partition"
_ACTIVE = b"active"
_POLL_LIMIT = 0.25
_TOPIC = "test/panel/state"
_OTHER = "test/panel/communicator"
_BROKER = MqttBroker("broker.example.invalid", username="fixture-user", password="fixture-password")


def _decode(_topic: str, payload: bytes) -> PanelSnapshot | None:
    if payload == _PARTIAL:
        return None
    if payload == _INVALID:
        raise ValueError("private fixture body")
    device_id = 1 if payload == _OTHER_DEVICE else _DEVICE
    partition = 2 if payload == _OTHER_PARTITION else 1
    return PanelSnapshot(
        device_id,
        partition,
        (),
        (ZoneStatus(is_active=payload == _ACTIVE, bypassed=False),),
        ComStatus(False, [True], [], None, None),
    )


@pytest.fixture
def broker_client(monkeypatch: pytest.MonkeyPatch) -> Mock:
    client = Mock(spec=mqtt.Client)
    client.connect.return_value = mqtt.MQTT_ERR_SUCCESS
    client.subscribe.return_value = (mqtt.MQTT_ERR_SUCCESS, 7)
    monkeypatch.setattr(mqtt, "Client", Mock(return_value=client))
    return client


def _connected(client: Mock, *, rejected: bool = False) -> None:
    reason = "Not authorized" if rejected else "Success"
    client.on_connect(
        client, None, mqtt.ConnectFlags(False), ReasonCode(PacketTypes.CONNACK, reason), None
    )


def _subscribed(client: Mock, *, rejected: bool = False, mid: int = 7, count: int = 1) -> None:
    reason = "Unspecified error" if rejected else "Granted QoS 1"
    client.on_subscribe(client, None, mid, [ReasonCode(PacketTypes.SUBACK, reason)] * count, None)


def _message(
    client: Mock, payload: bytes | bytearray, *, topic: str = _TOPIC, retained: bool = False
) -> None:
    message = mqtt.MQTTMessage(topic=topic.encode())
    message.retain = retained
    message.payload = payload
    client.on_message(client, None, message)


_MqttStep = Callable[[float], mqtt.MQTTErrorCode] | mqtt.MQTTErrorCode


def _step(action: Callable[[], None]) -> Callable[[float], mqtt.MQTTErrorCode]:
    def step(timeout: float) -> mqtt.MQTTErrorCode:
        assert 0 <= timeout <= _POLL_LIMIT
        action()
        return mqtt.MQTT_ERR_SUCCESS

    return step


def _drive(client: Mock, steps: Iterable[_MqttStep]) -> None:
    events = iter(steps)

    def advance(*, timeout: float) -> mqtt.MQTTErrorCode:
        event = next(events)
        return event(timeout) if callable(event) else event

    client.loop.side_effect = advance


def test_mqtt_uses_tls_and_exact_topics_and_emits_changes(broker_client: Mock) -> None:
    _drive(
        broker_client,
        [
            _step(lambda: _connected(broker_client)),
            _step(lambda: _message(broker_client, b"inactive", retained=True)),
            _step(lambda: _subscribed(broker_client, count=2)),
            _step(lambda: _message(broker_client, b"inactive")),
            _step(lambda: _message(broker_client, _INVALID, topic="test/unrelated")),
            _step(lambda: _message(broker_client, _PARTIAL, topic=_OTHER)),
            _step(lambda: _message(broker_client, _ACTIVE)),
            mqtt.MQTT_ERR_CONN_LOST,
        ],
    )

    watcher = watch_mqtt_panel(
        _BROKER, (_TOPIC, _OTHER), _decode, device_id=_DEVICE, accept_retained=True
    )
    first = next(watcher)
    assert first.snapshot is not None
    assert not first.snapshot.zones[0].is_active
    # Caller mutations must not cause an unchanged sample to look different.
    first.snapshot.communicator.inputs.append(False)

    second = next(watcher)
    assert second.snapshot is not None
    assert second.snapshot.zones[0].is_active

    assert next(watcher).snapshot is None
    broker_client.disconnect.assert_called_once()
    assert list(watcher) == []
    assert isinstance(broker_client.tls_set_context.call_args.args[0], ssl.SSLContext)
    context = broker_client.tls_set_context.call_args.args[0]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    broker_client.tls_insecure_set.assert_not_called()
    broker_client.connect.assert_called_once_with(_BROKER.host, _BROKER.port, keepalive=30)
    broker_client.username_pw_set.assert_called_once_with("fixture-user", "fixture-password")
    broker_client.subscribe.assert_called_once_with([(_TOPIC, 1), (_OTHER, 1)])
    broker_client.publish.assert_not_called()
    assert "fixture-password" not in repr(_BROKER)


@pytest.mark.parametrize(
    "rejection",
    ["connection", "subscription", "partial subscription", "subscribe call", "early loss"],
)
def test_mqtt_rejections_never_yield_panel_state(broker_client: Mock, rejection: str) -> None:
    topics: tuple[str, ...] = (_TOPIC,)
    steps: list[_MqttStep] = [_step(lambda: _connected(broker_client))]
    if rejection == "connection":
        steps = [_step(lambda: _connected(broker_client, rejected=True))]
    elif rejection == "early loss":
        steps.append(mqtt.MQTT_ERR_CONN_LOST)
    elif rejection == "subscribe call":
        broker_client.subscribe.return_value = (mqtt.MQTT_ERR_NO_CONN, None)
    else:
        if rejection == "partial subscription":
            topics = (_TOPIC, _OTHER)
        steps += [
            _step(lambda: _message(broker_client, _ACTIVE)),
            _step(lambda: _subscribed(broker_client, rejected=rejection == "subscription")),
        ]
    _drive(broker_client, steps)

    with pytest.raises(ArmMERequestError, match="MQTT"):
        next(watch_mqtt_panel(_BROKER, topics, _decode, device_id=_DEVICE))

    broker_client.disconnect.assert_called_once()
    broker_client.publish.assert_not_called()


@pytest.mark.parametrize("payload", [_INVALID, _OTHER_DEVICE, _OTHER_PARTITION])
def test_mqtt_rejects_invalid_or_misrouted_state(broker_client: Mock, payload: bytes) -> None:
    _drive(
        broker_client,
        [
            _step(lambda: _connected(broker_client)),
            _step(lambda: _subscribed(broker_client)),
            _step(lambda: _message(broker_client, payload)),
        ],
    )

    with pytest.raises(ArmMERequestError, match=r"MQTT.*panel state") as error:
        next(watch_mqtt_panel(_BROKER, (_TOPIC,), _decode, device_id=_DEVICE))

    trace = "".join(traceback.format_exception(error.value))
    assert "private fixture body" not in trace
    assert _TOPIC not in trace
    broker_client.disconnect.assert_called_once()


def test_mqtt_times_out_without_confirmed_initial_state(
    broker_client: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Mock(side_effect=[0, 0, 0, 0, 6])
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)
    _drive(
        broker_client,
        [
            _step(lambda: _connected(broker_client)),
            _step(lambda: _subscribed(broker_client, mid=8)),
            _step(lambda: _message(broker_client, _ACTIVE)),
        ],
    )

    with pytest.raises(ArmMERequestError, match="Timed out"):
        next(watch_mqtt_panel(_BROKER, (_TOPIC,), _decode, device_id=_DEVICE, timeout=5))

    broker_client.disconnect.assert_called_once()


def test_mqtt_does_not_echo_connection_errors(broker_client: Mock) -> None:
    broker_client.connect.side_effect = OSError("private fixture host and password")

    with pytest.raises(ArmMERequestError, match=r"MQTT.*connect") as error:
        next(watch_mqtt_panel(_BROKER, (_TOPIC,), _decode, device_id=_DEVICE))

    assert "private fixture host and password" not in "".join(
        traceback.format_exception(error.value)
    )
    broker_client.disconnect.assert_called_once()


@pytest.mark.parametrize("close_generator", [False, True])
def test_mqtt_cancel_and_close_clean_up(broker_client: Mock, close_generator: bool) -> None:
    _drive(
        broker_client,
        [
            _step(lambda: _connected(broker_client)),
            _step(lambda: _subscribed(broker_client)),
            _step(lambda: _message(broker_client, _ACTIVE)),
        ],
    )
    stop = Event()
    watcher = watch_mqtt_panel(_BROKER, (_TOPIC,), _decode, device_id=_DEVICE, stop_event=stop)
    assert next(watcher).available

    if close_generator:
        watcher.close()
    else:
        stop.set()
        assert list(watcher) == []

    assert broker_client.loop.call_count == 3
    broker_client.disconnect.assert_called_once()


@pytest.mark.parametrize("topics", [(), ("",), ("test/#",), ("+/state",), (_TOPIC, _TOPIC)])
def test_mqtt_rejects_empty_duplicate_or_broad_topics(
    broker_client: Mock, topics: tuple[str, ...]
) -> None:
    with pytest.raises(ValueError, match="topics"):
        next(watch_mqtt_panel(_BROKER, topics, _decode, device_id=_DEVICE))

    broker_client.connect.assert_not_called()


def test_mqtt_rejects_tls_context_without_hostname_verification(broker_client: Mock) -> None:
    context = ssl.create_default_context()
    context.check_hostname = False
    config = MqttBroker("broker.example.invalid", tls_context=context)
    with pytest.raises(ValueError, match="TLS"):
        next(watch_mqtt_panel(config, (_TOPIC,), _decode, device_id=_DEVICE))

    broker_client.connect.assert_not_called()


def test_mqtt_respects_early_stop(broker_client: Mock) -> None:
    stop = Event()
    stop.set()

    assert (
        list(watch_mqtt_panel(_BROKER, (_TOPIC,), _decode, device_id=_DEVICE, stop_event=stop))
        == []
    )
    broker_client.connect.assert_not_called()


def test_mqtt_ignores_retained_state_by_default_and_does_not_repeat_idle(
    broker_client: Mock,
) -> None:
    _drive(
        broker_client,
        [
            _step(lambda: _connected(broker_client)),
            _step(lambda: _subscribed(broker_client)),
            _step(lambda: _message(broker_client, b"inactive", retained=True)),
            _step(lambda: _message(broker_client, _ACTIVE)),
            mqtt.MQTT_ERR_SUCCESS,
            mqtt.MQTT_ERR_CONN_LOST,
        ],
    )
    watcher = watch_mqtt_panel(_BROKER, (_TOPIC,), _decode, device_id=_DEVICE)
    first = next(watcher)
    assert first.snapshot is not None and first.snapshot.zones[0].is_active
    first.snapshot.communicator.inputs.append(False)

    assert next(watcher).snapshot is None
    assert list(watcher) == []


def test_mqtt_decoder_receives_immutable_payload_bytes(broker_client: Mock) -> None:
    def decode(topic: str, payload: bytes) -> PanelSnapshot | None:
        assert isinstance(payload, bytes)
        return _decode(topic, payload)

    _drive(
        broker_client,
        [
            _step(lambda: _connected(broker_client)),
            _step(lambda: _subscribed(broker_client)),
            _step(lambda: _message(broker_client, bytearray(_ACTIVE))),
        ],
    )
    watcher = watch_mqtt_panel(_BROKER, (_TOPIC,), decode, device_id=_DEVICE)
    try:
        assert next(watcher).available
    finally:
        watcher.close()
