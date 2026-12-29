"""Exercise the optional MQTT transport without contacting a real panel."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from copy import deepcopy
from dataclasses import asdict, replace
import re
import socket
import ssl
import struct
from threading import Event
import traceback
from typing import Any
from unittest.mock import Mock, call

from paho.mqtt import client as mqtt
from paho.mqtt.enums import MQTTErrorCode
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode
import pytest

from pyfskelec import (
    ArmMEAuthError,
    ArmMERequestError,
    ComStatus,
    DeviceSummary,
    MqttConnectionRefusedError,
    MqttFailureReason,
    MqttRefusalReason,
    MqttRequestError,
    PanelSnapshot,
    ZoneStatus,
    mqtt as panel_mqtt,
)
from pyfskelec.mqtt import MqttBroker, watch_armme_panel, watch_mqtt_panel

_DEVICE = 42
_PARTIAL = b"partial"
_INVALID = b"invalid"
_OTHER_DEVICE = b"other-device"
_OTHER_PARTITION = b"other-partition"
_ACTIVE = b"active"
_POLL_LIMIT = 0.25
_TOPIC = "test/panel/state"
_OTHER = "test/panel/communicator"
_BROKER = MqttBroker(
    "broker.example.invalid", username="fixture-user", password="fixture-password"
)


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
    """Replace Paho with a broker client driven entirely by test callbacks."""
    client = Mock(spec=mqtt.Client)
    client.connect.return_value = mqtt.MQTT_ERR_SUCCESS
    client.publish.return_value.rc = mqtt.MQTT_ERR_SUCCESS
    client.subscribe.return_value = (mqtt.MQTT_ERR_SUCCESS, 7)
    monkeypatch.setattr(mqtt, "Client", Mock(return_value=client))
    return client


def _connected(client: Mock, *, rejected: bool = False) -> None:
    reason = "Not authorized" if rejected else "Success"
    client.on_connect(
        client,
        None,
        mqtt.ConnectFlags(False),
        ReasonCode(PacketTypes.CONNACK, reason),
        None,
    )


def _subscribed(
    client: Mock, *, rejected: bool = False, mid: int = 7, count: int = 1, qos: int = 1
) -> None:
    reason = "Unspecified error" if rejected else f"Granted QoS {qos}"
    client.on_subscribe(
        client, None, mid, [ReasonCode(PacketTypes.SUBACK, reason)] * count, None
    )


def _message(
    client: Mock,
    payload: bytes | bytearray,
    *,
    topic: str = _TOPIC,
    retained: bool = False,
) -> None:
    message = mqtt.MQTTMessage(topic=topic.encode())
    message.retain = retained
    message.payload = payload
    client.on_message(client, None, message)


type _MqttStep = Callable[[float], MQTTErrorCode] | MQTTErrorCode


def _step(action: Callable[[], None]) -> Callable[[float], MQTTErrorCode]:
    def step(timeout: float) -> MQTTErrorCode:
        assert 0 <= timeout <= _POLL_LIMIT
        action()
        return mqtt.MQTT_ERR_SUCCESS

    return step


def _drive(client: Mock, steps: Iterable[_MqttStep]) -> None:
    events = iter(steps)

    def advance(*, timeout: float) -> MQTTErrorCode:
        event = next(events)
        return event(timeout) if callable(event) else event

    client.loop.side_effect = advance


def test_mqtt_uses_tls_and_exact_topics_and_emits_changes(broker_client: Mock) -> None:
    """Require TLS and exact topics and yield changes rather than duplicates."""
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
    broker_client.connect.assert_called_once_with(
        _BROKER.host, _BROKER.port, keepalive=30
    )
    broker_client.username_pw_set.assert_called_once_with(
        "fixture-user", "fixture-password"
    )
    broker_client.subscribe.assert_called_once_with([(_TOPIC, 1), (_OTHER, 1)])
    broker_client.publish.assert_not_called()
    assert "fixture-password" not in repr(_BROKER)


@pytest.mark.parametrize(
    "rejection",
    [
        "connection",
        "subscription",
        "partial subscription",
        "subscribe call",
        "early loss",
    ],
)
def test_mqtt_rejections_never_yield_panel_state(
    broker_client: Mock, rejection: str
) -> None:
    """Do not publish state when the broker rejects startup."""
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
            _step(
                lambda: _subscribed(broker_client, rejected=rejection == "subscription")
            ),
        ]
    _drive(broker_client, steps)

    with pytest.raises(ArmMERequestError, match="MQTT"):
        next(watch_mqtt_panel(_BROKER, topics, _decode, device_id=_DEVICE))

    broker_client.disconnect.assert_called_once()
    broker_client.publish.assert_not_called()


@pytest.mark.parametrize("payload", [_INVALID, _OTHER_DEVICE, _OTHER_PARTITION])
def test_mqtt_rejects_invalid_or_misrouted_state(
    broker_client: Mock, payload: bytes
) -> None:
    """Reject malformed state and updates for a different target."""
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
    """Fail startup if the initial state never arrives."""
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
        next(
            watch_mqtt_panel(_BROKER, (_TOPIC,), _decode, device_id=_DEVICE, timeout=5)
        )

    broker_client.disconnect.assert_called_once()


def test_mqtt_does_not_echo_connection_errors(broker_client: Mock) -> None:
    """Hide connection details when reporting broker failures."""
    broker_client.connect.side_effect = OSError("private fixture host and password")

    with pytest.raises(ArmMERequestError, match=r"MQTT.*connect") as error:
        next(watch_mqtt_panel(_BROKER, (_TOPIC,), _decode, device_id=_DEVICE))

    assert "private fixture host and password" not in "".join(
        traceback.format_exception(error.value)
    )
    broker_client.disconnect.assert_called_once()


@pytest.mark.parametrize("close_generator", [False, True])
def test_mqtt_cancel_and_close_clean_up(
    broker_client: Mock, close_generator: bool
) -> None:
    """Release the connection on cancellation or explicit generator close."""
    _drive(
        broker_client,
        [
            _step(lambda: _connected(broker_client)),
            _step(lambda: _subscribed(broker_client)),
            _step(lambda: _message(broker_client, _ACTIVE)),
        ],
    )
    stop = Event()
    watcher = watch_mqtt_panel(
        _BROKER, (_TOPIC,), _decode, device_id=_DEVICE, stop_event=stop
    )
    assert next(watcher).available

    if close_generator:
        watcher.close()
    else:
        stop.set()
        assert list(watcher) == []

    assert broker_client.loop.call_count == 3
    broker_client.disconnect.assert_called_once()


@pytest.mark.parametrize(
    "topics", [(), ("",), ("test/#",), ("+/state",), (_TOPIC, _TOPIC)]
)
def test_mqtt_rejects_empty_duplicate_or_broad_topics(
    broker_client: Mock, topics: tuple[str, ...]
) -> None:
    """Reject missing, repeated or wildcard subscriptions before connecting."""
    with pytest.raises(ValueError, match="topics"):
        next(watch_mqtt_panel(_BROKER, topics, _decode, device_id=_DEVICE))

    broker_client.connect.assert_not_called()


def test_mqtt_rejects_tls_context_without_hostname_verification(
    broker_client: Mock,
) -> None:
    """Require a TLS context that checks broker hostnames."""
    context = ssl.create_default_context()
    context.check_hostname = False
    config = MqttBroker("broker.example.invalid", tls_context=context)
    with pytest.raises(ValueError, match="TLS"):
        next(watch_mqtt_panel(config, (_TOPIC,), _decode, device_id=_DEVICE))

    broker_client.connect.assert_not_called()


def test_mqtt_respects_early_stop(broker_client: Mock) -> None:
    """Skip the broker connection if the caller has already requested a stop."""
    stop = Event()
    stop.set()

    assert (
        list(
            watch_mqtt_panel(
                _BROKER, (_TOPIC,), _decode, device_id=_DEVICE, stop_event=stop
            )
        )
        == []
    )
    broker_client.connect.assert_not_called()


def test_mqtt_ignores_retained_state_by_default_and_does_not_repeat_idle(
    broker_client: Mock,
) -> None:
    """Ignore stale retained state and avoid duplicate idle updates."""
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
    """Pass immutable bytes to the caller's payload decoder."""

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


# ArmME 5.2.9 v1 wire examples. All identifiers and values are synthetic.
_ARM_DEVICE = DeviceSummary.from_json(
    {"DeviceId": 42, "SerialNo": "00098765", "Enabled": True, "IsRest": False}
)
_IN = "Dev/ArmMe/v1/In/98765"
_OUT = "Dev/ArmMe/v1/Out/98765"
_EMAIL = "watcher@example.invalid"
_PASSWORD = "fixture-account-password"
_PIN = "001234"
_PST = b'{"PST":[{"IND":2,"STA":257}]}'
_ZST = b'{"ZST":[{"IND":5,"STA":9}]}'


def _start(client: Mock, *, count: int = 3) -> list[_MqttStep]:
    return [
        _step(lambda: _connected(client)),
        _step(lambda: _subscribed(client, count=count, qos=0)),
    ]


def _frame(
    client: Mock, data: bytes, topic: str = "Panel", *, retained: bool = False
) -> _MqttStep:
    return _step(
        lambda: _message(client, data, topic=f"{_OUT}/{topic}", retained=retained)
    )


def test_armme_secure_websocket_startup_and_sparse_changes(
    broker_client: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Establish secure WebSocket subscriptions and merge sparse panel updates."""
    factory = Mock(return_value=broker_client)
    monkeypatch.setattr(mqtt, "Client", factory)
    _drive(
        broker_client,
        [
            _step(lambda: _connected(broker_client)),
            _frame(broker_client, _ZST),  # Not subscribed yet.
            _step(lambda: _subscribed(broker_client, count=3, qos=0, mid=8)),
            _step(broker_client.publish.assert_not_called),
            _step(lambda: _subscribed(broker_client, count=3, qos=0)),
            _frame(broker_client, _ZST, retained=True),
            _step(
                lambda: _message(
                    broker_client, _ZST, topic="Dev/ArmMe/v1/Out/987650/Panel"
                )
            ),
            _frame(broker_client, _ZST, "Settings"),
            _frame(broker_client, b'{"CON":{"STA":true}}'),
            _frame(
                broker_client,
                b'{"I2H":true,"O1A":false,"Z3A":true,"VIN":13500}',
                "Status",
            ),
            _frame(broker_client, b'{"FWV":"1.2.3","IME":"private-sim"}', "Info"),
            _frame(broker_client, _PST),
            _frame(broker_client, _PST),
            _frame(broker_client, _ZST),
            _frame(broker_client, b'{"VIN":null,"I2H":false}', "Status"),
            _frame(
                broker_client, b'{"ZST":[{"IND":5,"STA":0}],"PST":[{"IND":1,"STA":4}]}'
            ),
            mqtt.MQTT_ERR_CONN_LOST,
        ],
    )
    updates = watch_armme_panel(
        _ARM_DEVICE, email=_EMAIL, password=_PASSWORD, panel_code=_PIN
    )
    first = next(updates).snapshot
    assert first is not None and first.device_id == _DEVICE
    assert first.zones == {} and set(first.partitions) == {2}
    assert first.partitions[2].away_armed and first.partitions[2].alarmed
    assert first.communicator.inputs == {2: True}
    assert first.communicator.outputs == {1: False}
    assert first.communicator.zones == {3: True}
    assert first.communicator.firmware_version == "1.2.3"
    assert "private-sim" not in repr(first)
    first.communicator.inputs.clear()
    first.partitions.clear()
    second = next(updates).snapshot
    assert second is not None and second.partitions[2].alarmed
    assert second.zones[5].is_active and second.zones[5].auto_bypassed
    assert second.communicator.inputs == {2: True}
    third = next(updates).snapshot
    assert third is not None and third.communicator.inputs == {2: False}
    assert third.communicator.voltage == 13500 and second.communicator.inputs == {
        2: True
    }
    fourth = next(updates).snapshot
    assert fourth is not None and not fourth.zones[5].is_active
    assert fourth.partitions[1].stay_armed1 and fourth.partitions[2].alarmed
    assert not next(updates).available
    assert list(updates) == []

    kwargs = factory.call_args.kwargs
    assert re.fullmatch(r"ua_98765_[A-Za-z0-9]{5}", kwargs["client_id"])
    assert kwargs["clean_session"] and not kwargs["reconnect_on_failure"]
    assert kwargs["protocol"] == mqtt.MQTTv311 and kwargs["transport"] == "websockets"
    broker_client.ws_set_options.assert_called_once_with(path="/mqtt")
    context = broker_client.tls_set_context.call_args.args[0]
    assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
    broker_client.username_pw_set.assert_called_once_with(_EMAIL, _PASSWORD)
    broker_client.connect.assert_called_once_with(
        "ingress.srnservices.net", 8084, keepalive=60
    )
    broker_client.subscribe.assert_called_once_with(
        [(f"{_OUT}/Status", 0), (f"{_OUT}/Info", 0), (f"{_OUT}/Panel", 0)]
    )
    assert broker_client.publish.call_args_list == [
        call(
            f"{_IN}/Panel", b'{"CON":{"ACT":true,"PIN":"001234"}}', qos=2, retain=False
        ),
        call(f"{_IN}/Panel", b'{"PST":{"REQ":true}}', qos=2, retain=False),
        call(f"{_IN}/Info", b'{"REQ":true}', qos=2, retain=False),
    ]
    broker_client.disconnect.assert_called_once()


def test_armme_communicator_only_never_opens_panel(broker_client: Mock) -> None:
    """Read communicator data without starting a panel session."""
    _drive(
        broker_client,
        [
            *_start(broker_client, count=2),
            _frame(broker_client, _PST),
            _frame(broker_client, b'{"ICC":"ignored"}', "Info"),
            _frame(broker_client, b'{"GSS":0,"WIC":false}', "Status"),
        ],
    )
    watcher = watch_armme_panel(
        _ARM_DEVICE, email=_EMAIL, password=_PASSWORD, panel_code=None
    )
    try:
        snapshot = next(watcher).snapshot
        assert snapshot is not None and not snapshot.partitions
        assert snapshot.communicator.wifi_connected is False
        assert snapshot.communicator.gsm_signal_strength == 0
    finally:
        watcher.close()
    broker_client.subscribe.assert_called_once_with(
        [(f"{_OUT}/Status", 0), (f"{_OUT}/Info", 0)]
    )
    broker_client.publish.assert_called_once_with(
        f"{_IN}/Info", b'{"REQ":true}', qos=2, retain=False
    )
    broker_client.disconnect.assert_called_once()


@pytest.mark.parametrize(
    "rejection", ["broker", "subscription", "send", "transport", "panel", "closed"]
)
def test_armme_terminal_failures_never_retry_or_echo_secrets(
    broker_client: Mock, rejection: str
) -> None:
    """Stop on terminal broker errors without retrying or exposing credentials."""
    steps = _start(broker_client)
    if rejection == "broker":
        steps = [_step(lambda: _connected(broker_client, rejected=True))]
    elif rejection == "subscription":
        steps[-1] = _step(lambda: _subscribed(broker_client, count=3, rejected=True))
    elif rejection == "send":
        broker_client.publish.return_value.rc = mqtt.MQTT_ERR_NO_CONN
    elif rejection == "transport":
        broker_client.publish.side_effect = OSError(
            f"{_EMAIL} {_PASSWORD} {_IN} {_PIN}"
        )
    elif rejection == "panel":
        steps.append(
            _frame(broker_client, b'{"CON":{"ERR":1},"PST":[{"IND":1,"STA":0}]}')
        )
    else:
        steps.append(_frame(broker_client, b'{"CON":{"STA":false}}'))
    _drive(broker_client, steps)
    watcher = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        reconnect_delay=1,
    )
    with pytest.raises(ArmMERequestError, match="MQTT") as exc:
        next(watcher)
    trace = "".join(traceback.format_exception(exc.value))
    assert not any(secret in trace for secret in (_EMAIL, _PASSWORD, _PIN, _OUT, _IN))
    broker_client.connect.assert_called_once()
    broker_client.disconnect.assert_called_once()
    if rejection in ("broker", "subscription"):
        broker_client.publish.assert_not_called()
    if rejection in ("send", "transport"):
        broker_client.publish.assert_called_once()


def test_armme_reconnect_starts_fresh_after_loss(broker_client: Mock) -> None:
    """Rebuild subscriptions and state after a lost connection."""
    _drive(
        broker_client,
        [
            *_start(broker_client),
            _frame(broker_client, _ZST),
            mqtt.MQTT_ERR_CONN_LOST,
            *_start(broker_client),
            _frame(broker_client, _PST),
        ],
    )
    stop = Event()
    watcher = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        reconnect_delay=0.001,
        stop_event=stop,
    )
    assert next(watcher).available
    assert not next(watcher).available
    broker_client.disconnect.assert_called_once()
    recovered = next(watcher).snapshot
    assert recovered is not None and not recovered.zones and recovered.partitions
    stop.set()
    assert list(watcher) == []
    assert broker_client.disconnect.call_count == 2
    assert broker_client.subscribe.call_count == 2
    assert broker_client.publish.call_count == 6


@pytest.mark.parametrize(
    "change",
    [
        {"IsRest": True},
        {"IsRest": None},
        {"IsRest": "false"},
        {"IsRest": 0},
        {"Enabled": None},
        {"Enabled": False},
        {"SerialNo": "0"},
        {"SerialNo": "123/+"},
        {"SerialNo": "\uff11\uff12\uff13"},
        {"DeviceId": 0},
    ],
)
def test_armme_requires_an_explicit_mqtt_device(
    broker_client: Mock, change: dict[str, object]
) -> None:
    """Require an explicitly identified MQTT device before connecting."""
    device = DeviceSummary.from_json(
        {"Enabled": True, "SerialNo": "123", "DeviceId": 1, "IsRest": False, **change}
    )
    with pytest.raises(ValueError, match="MQTT"):
        next(
            watch_armme_panel(device, email=_EMAIL, password=_PASSWORD, panel_code=_PIN)
        )
    broker_client.connect.assert_not_called()
    assert DeviceSummary.from_json({}).is_rest is None


def test_armme_waits_for_panel_data_even_after_connection(
    broker_client: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Wait for panel state after the broker connection succeeds."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)
    _drive(
        broker_client,
        [
            *_start(broker_client),
            _frame(broker_client, b'{"CON":{"STA":true,"ERR":0}}'),
            _frame(broker_client, b'{"GSS":25}', "Status"),
            _frame(broker_client, b'{"FWV":"1"}', "Info"),
            _step(lambda: setattr(clock, "return_value", 6.0)),
        ],
    )
    watcher = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        timeout=5,
        reconnect_delay=2,
    )
    with pytest.raises(ArmMERequestError, match="Timed out"):
        next(watcher)
    broker_client.connect.assert_called_once()
    broker_client.disconnect.assert_called_once()


@pytest.mark.parametrize("reply", [b'{"CON":{"STA":true,"ERR":2}}', _PST])
def test_armme_renews_panel_session_without_repeating_unchanged_state(
    broker_client: Mock, monkeypatch: pytest.MonkeyPatch, reply: bytes
) -> None:
    """Renew the panel session without emitting unchanged state."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)
    _drive(
        broker_client,
        [
            *_start(broker_client),
            _frame(broker_client, _PST),
            _step(lambda: setattr(clock, "return_value", 169.0)),
            _frame(broker_client, _ZST),
            _step(lambda: setattr(clock, "return_value", 170.0)),
            _frame(broker_client, reply),
            _step(lambda: setattr(clock, "return_value", 340.0)),
            _frame(broker_client, b'{"PST":[{"IND":2,"STA":0}]}'),
        ],
    )
    watcher = watch_armme_panel(
        _ARM_DEVICE, email=_EMAIL, password=_PASSWORD, panel_code=_PIN
    )
    try:
        assert next(watcher).available
        changed = next(watcher).snapshot
        assert changed is not None and changed.zones[5].is_active
        assert broker_client.publish.call_count == 3
        renewed = next(watcher).snapshot
        assert renewed is not None and not renewed.partitions[2].alarmed
        assert (
            broker_client.publish.call_args_list[3:]
            == [broker_client.publish.call_args_list[0]] * 2
        )
        broker_client.connect.assert_called_once()
    finally:
        watcher.close()


def test_armme_renewal_needs_a_panel_reply_before_reusing_code(
    broker_client: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Require a panel response before reusing the code for renewal."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)
    _drive(
        broker_client,
        [
            *_start(broker_client),
            _frame(broker_client, _PST),
            _step(lambda: setattr(clock, "return_value", 170.0)),
            _frame(broker_client, _PST, retained=True),
            _frame(broker_client, b'{"PST":[]}'),
            _frame(broker_client, b'{"GSS":1}', "Status"),
            _step(lambda: setattr(clock, "return_value", 186.0)),
        ],
    )
    watcher = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        reconnect_delay=1,
    )
    assert next(watcher).available
    assert next(watcher).available
    with pytest.raises(ArmMERequestError, match="renewing"):
        next(watcher)
    assert broker_client.publish.call_count == 4
    broker_client.connect.assert_called_once()
    broker_client.disconnect.assert_called_once()


@pytest.mark.parametrize("delay", [0, -1, float("nan"), float("inf")])
def test_armme_no_invalid_reconnect_delay(broker_client: Mock, delay: float) -> None:
    """Reject invalid reconnect delays before contacting the broker."""
    with pytest.raises(ValueError, match="reconnect delay"):
        next(
            watch_armme_panel(
                _ARM_DEVICE,
                email=_EMAIL,
                password=_PASSWORD,
                panel_code=None,
                reconnect_delay=delay,
            )
        )
    broker_client.connect.assert_not_called()


@pytest.mark.parametrize("code", ["", " 001234", "1/2", "\uff11\uff12\uff13"])
def test_armme_does_not_send_invalid_panel_codes(
    broker_client: Mock, code: str
) -> None:
    """Block malformed panel codes before any transmission."""
    with pytest.raises(ValueError, match="panel code"):
        next(
            watch_armme_panel(
                _ARM_DEVICE, email=_EMAIL, password=_PASSWORD, panel_code=code
            )
        )
    broker_client.connect.assert_not_called()


@pytest.mark.parametrize("opt_in", [False, True])
def test_armme_sim_suffix_opt_in(broker_client: Mock, opt_in: bool) -> None:
    """Project just the last four digits through a real communicator subscription."""
    assert panel_mqtt.armme_mqtt_serial(_ARM_DEVICE) == "98765"
    _drive(
        broker_client,
        [
            *_start(broker_client, count=2),
            _frame(broker_client, b'{"ICC":8900000000000001234,"FWV":"1"}', "Info"),
        ],
    )
    watcher = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=None,
        include_sim_suffix=opt_in,
    )
    try:
        snap = next(watcher).snapshot
        assert snap is not None
        assert "1234" not in repr(snap)
        assert snap.communicator.sim_last_four == ("1234" if opt_in else None)
    finally:
        watcher.close()
    broker_client.publish.assert_called_once_with(
        f"{_IN}/Info", b'{"REQ":true}', qos=2, retain=False
    )


def test_armme_validates_suffix_consent(broker_client: Mock) -> None:
    """A truthy string must not enable identifier collection."""
    watcher = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=None,
        include_sim_suffix="false",  # type: ignore[arg-type]
    )
    with pytest.raises(ValueError, match="boolean"):
        next(watcher)
    broker_client.connect.assert_not_called()


@pytest.mark.parametrize("phase", ["loop", "disconnect"])
def test_armme_stop_does_not_hide_network_loss(broker_client: Mock, phase: str) -> None:
    """A loss detected before or during shutdown must reach the subscriber."""
    stop = Event()

    def lose_connection(_: float) -> MQTTErrorCode:
        if phase == "loop":
            stop.set()
        return mqtt.MQTT_ERR_CONN_LOST

    if phase == "disconnect":
        broker_client.disconnect.side_effect = stop.set
    _drive(
        broker_client,
        [*_start(broker_client), _frame(broker_client, _PST), lose_connection],
    )
    watcher = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        reconnect_delay=0.001,
        stop_event=stop,
    )
    assert next(watcher).available
    assert [update.snapshot for update in watcher] == [None]
    assert stop.is_set()
    broker_client.disconnect.assert_called_once()
    broker_client.connect.assert_called_once()
    assert broker_client.publish.call_count == 3


def test_armme_stop_during_refusal(broker_client: Mock) -> None:
    """A refusal in the final broker read is not a healthy shutdown."""
    stop = Event()

    def refuse() -> None:
        stop.set()
        _message(broker_client, b'{"CON":{"STA":false,"ERR":5}}', topic=f"{_OUT}/Panel")

    _drive(
        broker_client,
        [*_start(broker_client), _frame(broker_client, _PST), _step(refuse)],
    )
    watcher = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        stop_event=stop,
    )
    assert next(watcher).available
    with pytest.raises(ArmMERequestError):
        next(watcher)
    assert stop.is_set()
    broker_client.disconnect.assert_called_once()
    assert broker_client.publish.call_count == 3


@pytest.mark.parametrize(
    ("scenario", "ack", "sub", "received", "retained", "early", "decoded"),
    [
        ("no_connack", False, False, 0, 0, 0, 0),
        ("wrong_mid", True, False, 0, 0, 0, 0),
        ("silent", True, True, 0, 0, 0, 0),
        ("retained", True, True, 1, 1, 0, 0),
        ("unrecognized", True, True, 1, 0, 0, 0),
        ("before_request", True, True, 1, 0, 1, 0),
        ("success", True, True, 2, 1, 0, 1),
    ],
)
def test_armme_startup_diagnostics(
    broker_client: Mock,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    ack: bool,
    sub: bool,
    received: int,
    retained: int,
    early: int,
    decoded: int,
) -> None:
    """Only report observed callback milestones, never secrets or topic names."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)
    steps: list[_MqttStep] = []
    if ack:
        steps.append(_step(lambda: _connected(broker_client)))
        if early:
            steps.append(_frame(broker_client, b'{"GSS":42}', "Status"))
        steps.append(
            _step(lambda: _subscribed(broker_client, count=2, mid=7 if sub else 99))
        )
    if retained:
        steps.append(_frame(broker_client, b'{"GSS":42}', "Status", retained=True))
    if scenario == "unrecognized":
        steps.append(_frame(broker_client, b'{"unknown":"private-value"}', "Info"))
    if decoded:
        steps.append(_frame(broker_client, b'{"FWV":"private-value"}', "Info"))
        steps.append(_frame(broker_client, b'{"GSS":36}', "Status"))
    steps.append(_step(lambda: setattr(clock, "return_value", 16)))
    _drive(broker_client, steps)
    stream = watch_armme_panel(
        _ARM_DEVICE, email=_EMAIL, password=_PASSWORD, panel_code=None
    )
    if decoded:
        report = next(stream).startup
        assert next(stream).startup is None
        stream.close()
    else:
        with pytest.raises(ArmMERequestError, match="Timed out") as exc:
            next(stream)
        assert isinstance(exc.value, panel_mqtt.ArmMEMqttInitialTimeout)
        report = exc.value.startup
    assert report == panel_mqtt.ArmMEMqttStartup(
        connack_accepted=ack,
        suback_accepted=sub,
        info_request_queued=sub,
        messages_received=received,
        messages_retained=retained,
        messages_before_request=early,
        messages_decoded=decoded,
    )
    assert report.messages_ignored == received - decoded
    assert broker_client.publish.call_count == int(sub)
    assert broker_client.subscribe.call_count == int(ack)
    broker_client.disconnect.assert_called_once()
    for secret in (_EMAIL, _PASSWORD, _PIN, "98765", "private-value", "Dev/ArmMe"):
        assert secret not in repr(report)


def test_armme_startup_waiting_for_panel(
    broker_client: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Communicator readings cannot establish a panel state or retry a PIN."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)
    _drive(
        broker_client,
        [
            *_start(broker_client),
            _frame(broker_client, b'{"PAN":"ready"}', "Status"),
            _step(lambda: setattr(clock, "return_value", 16)),
        ],
    )
    stream = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        reconnect_delay=1,
    )
    with pytest.raises(ArmMERequestError, match="Timed out") as exc:
        next(stream)
    assert isinstance(exc.value, panel_mqtt.ArmMEMqttInitialTimeout)
    assert exc.value.startup.messages_ignored == 1
    assert exc.value.startup.messages_decoded == 0
    assert _PIN not in repr(exc.value.startup)
    assert broker_client.publish.call_count == 3
    broker_client.connect.assert_called_once()
    broker_client.disconnect.assert_called_once()


def test_armme_diagnostic_topics_are_passive(broker_client: Mock) -> None:
    """Project typed settings, safe sections and repeated requests, not state."""
    reports: list[panel_mqtt.ArmMEMqttDiagnostic] = []
    _drive(
        broker_client,
        [
            *_start(broker_client, count=6),
            _frame(
                broker_client,
                b'{"SPA":true,"SPU":false,"SRA":true,"CSD":false,'
                b'"ATT":0,"AFD":1,"ARD":2,"LBD":3,"SFM":4,"SNC":5,"CNC":6,'
                b'"ZNS":[],"INP":[{"name":"private"}],"OTS":[1,2]}',
                "Settings",
            ),
            _frame(
                broker_client,
                b'{"SET":{"SSI":"private","PWD":"private"},'
                b'"INF":{"LIP":"private"},"NSD":{"NTS":[{"SSI":"private","RSI":-77}]}}',
                "Wifi",
            ),
            _frame(broker_client, b'{"FWV":"private","PIN":"private"}', "Request"),
            _frame(broker_client, b'{"FWV":"private","PIN":"private"}', "Request"),
            _frame(
                broker_client,
                b'{"DST":{"IND":77,"TMP":true},"SET":{"serial":"private"},'
                b'"CMD":{"OUT":"private"},"private":{}}',
                "WTT",
            ),
            _frame(broker_client, b'{"GSS":40}', "Status"),
            _frame(broker_client, b'{"NSD":{"NTS":[]}}', "Wifi"),
            _frame(broker_client, b'{"SPU":true}', "Settings"),
            _frame(broker_client, b'{"GSS":45}', "Status"),
        ],
    )
    stream = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=None,
        on_diagnostic=reports.append,
    )
    first = next(stream)
    assert (
        first.snapshot is not None
        and first.snapshot.communicator.gsm_signal_strength == 40
    )
    assert first.snapshot.communicator.firmware_version is None
    assert first.startup is not None and first.startup.messages_received == 6
    assert (
        first.startup.messages_diagnostic == 5 and first.startup.messages_decoded == 1
    )
    assert first.startup.messages_ignored == 0
    assert [r.topic for r in reports] == [
        "Settings",
        "Wifi",
        "Request",
        "Request",
        "WTT",
    ]
    assert reports[0].settings == panel_mqtt.MqttCommunicatorSettings(
        send_panel_account_code=True,
        send_power_up=False,
        send_rf_auto_test=True,
        auto_test_timer=0,
        ac_fail_delay=1,
        ac_restore_delay=2,
        low_battery_delay=3,
        serial_format=4,
        serial_no_comms_timer=5,
        contact_no_comms_timer=6,
        suppress_dial_tone=False,
        zone_count=0,
        input_count=1,
        output_count=2,
    )
    assert (
        reports[1].sections == ("SET", "INF", "NSD") and reports[1].network_count == 1
    )
    assert reports[2] == reports[3] == panel_mqtt.ArmMEMqttDiagnostic(topic="Request")
    assert reports[4].sections == ("SET", "DST", "CMD")
    second = next(stream)
    assert second.startup is None and second.snapshot is not None
    assert second.snapshot.communicator.gsm_signal_strength == 45
    assert reports[5].network_count == 0
    partial = reports[6].settings
    assert partial and partial.send_power_up and partial.input_count is None
    stream.close()
    broker_client.subscribe.assert_called_once_with(
        [
            (f"{_OUT}/{topic}", 0)
            for topic in ("Status", "Info", "Settings", "Wifi", "Request", "WTT")
        ]
    )
    broker_client.publish.assert_called_once_with(
        f"{_IN}/Info", b'{"REQ":true}', qos=2, retain=False
    )
    for private in ("private", "98765", "-77", "Dev/ArmMe"):
        assert private not in str([asdict(report) for report in reports])


def test_armme_diagnostic_filters(broker_client: Mock) -> None:
    """Drop early, retained, other-device and malformed reports before dispatch."""
    reports: list[panel_mqtt.ArmMEMqttDiagnostic] = []
    _drive(
        broker_client,
        [
            _step(lambda: _connected(broker_client)),
            _frame(broker_client, b'{"ATT":1}', "Settings"),
            _step(lambda: _subscribed(broker_client, count=4, qos=0)),
            _frame(broker_client, b'{"ATT":2}', "Settings", retained=True),
            _step(
                lambda: _message(
                    broker_client, b'{"ATT":3}', topic="Dev/ArmMe/v1/Out/1/Settings"
                )
            ),
            _frame(broker_client, b'{"ATT":1,"ATT":2}', "Settings"),
            _frame(broker_client, b'{"ATT":true}', "Settings"),
            _frame(broker_client, b'{"ATT":2,"SPU":0}', "Settings"),
            _frame(broker_client, b'{"INP":{}}', "Settings"),
            _frame(broker_client, b'{"unknown":"private"}', "Settings"),
            _frame(broker_client, b'{"NSD":{"NTS":"private"}}', "Wifi"),
            _frame(broker_client, b'{"SET":[]}', "Wifi"),
            _frame(broker_client, b'{"INF":{"LIP":"x","LIP":"y"}}', "Wifi"),
            _frame(broker_client, b'{"SET":{},"INF":null}', "Wifi"),
            _frame(broker_client, b'{"SET":{}}', "WTT"),
            _frame(broker_client, b"{}", "Request"),
            _frame(broker_client, b'{"SET":{}}', "Wifi"),
            _frame(broker_client, b'{"GSS":0}', "Status"),
        ],
    )
    stream = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=None,
        on_diagnostic=reports.append,
        diagnostic_topics=("Wifi", "Settings"),
    )
    update = next(stream)
    stream.close()
    assert update.startup is not None and update.startup.messages_diagnostic == 1
    assert (
        update.startup.messages_retained == update.startup.messages_before_request == 1
    )
    assert reports == [panel_mqtt.ArmMEMqttDiagnostic(topic="Wifi", sections=("SET",))]
    broker_client.subscribe.assert_called_once_with(
        [(f"{_OUT}/{name}", 0) for name in ("Status", "Info", "Wifi", "Settings")]
    )


@pytest.mark.parametrize("panel_code", [None, _PIN])
def test_armme_diagnostics_do_not_satisfy_startup(
    broker_client: Mock, monkeypatch: pytest.MonkeyPatch, panel_code: str | None
) -> None:
    """Emit diagnostics even without usable state, without opening extra sessions."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)
    reports: list[panel_mqtt.ArmMEMqttDiagnostic] = []
    _drive(
        broker_client,
        [
            *_start(broker_client, count=6 if panel_code else 5),
            _frame(
                broker_client,
                b'{"FWV":"private","PST":[{"IND":1,"STA":512}]}',
                "Request",
            ),
            _frame(
                broker_client, b'{"RED":{},"LEA":{},"DEL":{},"LAC":{},"RST":{}}', "WTT"
            ),
            _frame(broker_client, b'{"SFM":4}', "Settings"),
            _step(lambda: setattr(clock, "return_value", 16)),
        ],
    )
    stream = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=panel_code,
        on_diagnostic=reports.append,
        diagnostic_topics=("Request", "WTT", "Settings"),
    )
    with pytest.raises(panel_mqtt.ArmMEMqttInitialTimeout) as exc:
        next(stream)
    assert exc.value.startup.messages_diagnostic == len(reports) == 3
    assert exc.value.startup.messages_decoded == exc.value.startup.messages_ignored == 0
    assert reports[1].sections == ("RED", "LEA", "DEL", "LAC", "RST")
    assert broker_client.publish.call_count == (3 if panel_code else 1)
    broker_client.disconnect.assert_called_once()


@pytest.mark.parametrize(
    "bad",
    [
        (),
        ("Panel",),
        ("Command",),
        ("Settings", "Settings"),
        ("#",),
        ("+",),
        ("Wifi/+",),
        ("Status",),
        ("wifi",),
        "Settings",
        ["Wifi"],
        (1,),
    ],
)
def test_armme_diagnostics_reject_invalid_channels(
    broker_client: Mock, bad: Any
) -> None:
    """Only accept exact safe topic names before making any connection."""
    stream = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=None,
        on_diagnostic=lambda _: None,
        diagnostic_topics=bad,
    )
    with pytest.raises(ValueError, match="diagnostic topics"):
        next(stream)
    broker_client.connect.assert_not_called()


def test_armme_diagnostics_require_callback(broker_client: Mock) -> None:
    """A list alone must not subscribe to potentially sensitive topics."""
    stream = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=None,
        diagnostic_topics=("Wifi",),
    )
    with pytest.raises(ValueError, match="requires on_diagnostic"):
        next(stream)
    broker_client.connect.assert_not_called()


def test_armme_diagnostic_callback_error_is_terminal(
    broker_client: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    """User callbacks cannot cause a retry or spill details through Paho."""

    def fail(_report: panel_mqtt.ArmMEMqttDiagnostic) -> None:
        raise OSError("callback-private-details")

    _drive(
        broker_client,
        [*_start(broker_client, count=4), _frame(broker_client, b"{}", "Request")],
    )
    stream = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        diagnostic_topics=("Request",),
        on_diagnostic=fail,
        reconnect_delay=0.01,
    )
    with pytest.raises(ArmMERequestError, match="diagnostic callback failed") as exc:
        next(stream)
    assert "callback-private-details" not in "".join(
        traceback.format_exception(exc.value)
    )
    assert "callback-private-details" not in caplog.text
    broker_client.connect.assert_called_once()
    broker_client.disconnect.assert_called_once()
    assert broker_client.publish.call_count == 3


def test_armme_diagnostics_do_not_acknowledge_renewal(
    broker_client: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A passive frame is not a panel reply and must not let a PIN be replayed."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)
    reports: list[panel_mqtt.ArmMEMqttDiagnostic] = []
    _drive(
        broker_client,
        [
            *_start(broker_client, count=4),
            _frame(broker_client, _PST),
            _step(lambda: setattr(clock, "return_value", 171)),
            _frame(
                broker_client,
                b'{"CON":{"STA":true},"PST":[{"IND":2,"STA":512}]}',
                "Request",
            ),
            _step(lambda: setattr(clock, "return_value", 350)),
        ],
    )
    stream = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        on_diagnostic=reports.append,
        diagnostic_topics=("Request",),
    )
    assert next(stream).available
    with pytest.raises(ArmMERequestError, match="renewing"):
        next(stream)
    assert [x.topic for x in reports] == ["Request"]
    assert broker_client.publish.call_count == 4
    broker_client.disconnect.assert_called_once()


def test_armme_diagnostics_reconnect(broker_client: Mock) -> None:
    """Each connection has fresh counters and the same selected topic set."""
    reports: list[panel_mqtt.ArmMEMqttDiagnostic] = []
    _drive(
        broker_client,
        [
            *_start(broker_client, count=3),
            _frame(broker_client, b'{"SET":{"PWD":"private"}}', "Wifi"),
            _frame(broker_client, b'{"GSS":0}', "Status"),
            mqtt.MQTT_ERR_CONN_LOST,
            *_start(broker_client, count=3),
            _frame(broker_client, b'{"GSS":0}', "Status"),
        ],
    )
    stream = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=None,
        on_diagnostic=reports.append,
        diagnostic_topics=("Wifi",),
        reconnect_delay=0.001,
    )
    a = next(stream)
    assert a.startup is not None and a.startup.messages_diagnostic == 1
    lost = next(stream)
    assert not lost.available and lost.startup is None
    b = next(stream)
    assert b.startup is not None and b.startup.messages_diagnostic == 0
    assert len(reports) == 1
    assert broker_client.subscribe.call_count == 2
    assert (
        broker_client.subscribe.call_args_list[0]
        == broker_client.subscribe.call_args_list[1]
    )
    stream.close()


def test_armme_diagnostic_denial_before_pin(broker_client: Mock) -> None:
    """One denied topic prevents all startup publications, including the PIN."""

    def acknowledge() -> None:
        accepted = ReasonCode(PacketTypes.SUBACK, "Granted QoS 0")
        refused = ReasonCode(PacketTypes.SUBACK, "Unspecified error")
        broker_client.on_subscribe(
            broker_client, None, 7, [accepted] * 6 + [refused], None
        )

    reports: list[panel_mqtt.ArmMEMqttDiagnostic] = []
    _drive(
        broker_client, [_step(lambda: _connected(broker_client)), _step(acknowledge)]
    )
    stream = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        on_diagnostic=reports.append,
        reconnect_delay=0.01,
    )
    with pytest.raises(ArmMERequestError, match="did not accept all requested topics"):
        next(stream)
    broker_client.publish.assert_not_called()
    broker_client.connect.assert_called_once()
    broker_client.disconnect.assert_called_once()
    assert not reports


def test_armme_diagnostics_malformed_then_valid(broker_client: Mock) -> None:
    """Unrecognized and malformed WTT or Request frames cannot leak or break the stream."""
    reports: list[panel_mqtt.ArmMEMqttDiagnostic] = []
    _drive(
        broker_client,
        [
            *_start(broker_client, count=4),
            _frame(broker_client, b'{"unverified":"private"}', "WTT"),
            _frame(broker_client, b'{"SET":{},"CMD":42}', "WTT"),
            _frame(broker_client, b"not json", "Request"),
            _frame(broker_client, b"[]", "Request"),
            _frame(broker_client, b"\xff", "Request"),
            _frame(broker_client, b'{"SET":{},"SET":{}}', "WTT"),
            _frame(broker_client, b"{}", "Request"),
            _frame(broker_client, b'{"CMD":{"OUT":"private"}}', "WTT"),
            _frame(broker_client, b'{"GSS":42}', "Status"),
        ],
    )
    stream = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=None,
        on_diagnostic=reports.append,
        diagnostic_topics=("WTT", "Request"),
    )
    update = next(stream)
    stream.close()
    assert update.startup is not None and update.startup.messages_ignored == 6
    assert update.startup.messages_diagnostic == 2
    assert [r.topic for r in reports] == ["Request", "WTT"]
    assert reports[1].sections == ("CMD",)
    assert "private" not in repr(reports)


_HTTPS_DEVICE = DeviceSummary.from_json(
    {
        "DeviceId": 42,
        "DeviceTypeId": 7,
        "SerialNo": "00098765",
        "Enabled": True,
        "IsRest": True,
    }
)


@pytest.mark.parametrize("events", [False, True])
def test_armme_copy_only_at_public_boundary(
    broker_client: Mock, monkeypatch: pytest.MonkeyPatch, *, events: bool
) -> None:
    """Isolate nested mutable fields once per changed state, never for duplicates."""
    copies = Mock(wraps=deepcopy)
    monkeypatch.setattr(panel_mqtt, "deepcopy", copies)
    _drive(
        broker_client,
        [
            *_start(broker_client),
            _frame(broker_client, _PST),
            _frame(broker_client, _PST),
            _frame(broker_client, _ZST),
        ],
    )
    if events:
        stream = panel_mqtt.watch_armme_events(
            _HTTPS_DEVICE,
            email=_EMAIL,
            password=_PASSWORD,
            panel_code=_PIN,
            on_subscribed=lambda _: None,
        )
    else:
        stream = watch_armme_panel(
            _ARM_DEVICE, email=_EMAIL, password=_PASSWORD, panel_code=_PIN
        )
    try:
        initial = next(stream).snapshot
        assert initial is not None
        initial.partitions[2].additional_stay_armed.clear()
        initial.communicator.inputs[1] = True
        initial.partitions.clear()
        changed = next(stream).snapshot
        assert changed is not None
        assert changed.zones[5].is_active
        assert changed.partitions[2].additional_stay_armed[2] is False
        assert changed.communicator.inputs == {}
        assert copies.call_count == 2
    finally:
        stream.close()


@pytest.mark.parametrize("pin", [None, _PIN])
def test_quiet_event_subscription(
    broker_client: Mock, monkeypatch: pytest.MonkeyPatch, pin: str | None
) -> None:
    """Wait for arbitrarily late diagnostics and radio events without resending the PIN."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)
    ready: list[panel_mqtt.ArmMEMqttStartup] = []
    reports: list[panel_mqtt.ArmMEMqttDiagnostic] = []
    _drive(
        broker_client,
        [
            *_start(broker_client, count=3 + int(pin is not None)),
            _step(lambda: setattr(clock, "return_value", 3600.0)),
            _frame(broker_client, b"{}", "Request"),
            _frame(broker_client, b'{"GSS":18}', "Status"),
            _step(lambda: setattr(clock, "return_value", 7200.0)),
            _frame(broker_client, b'{"FWV":"1.2"}', "Info"),
            mqtt.MQTT_ERR_CONN_LOST,
        ],
    )
    stream = panel_mqtt.watch_armme_events(
        _HTTPS_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=pin,
        on_subscribed=ready.append,
        on_diagnostic=reports.append,
        diagnostic_topics=("Request",),
    )
    first, second, lost = list(stream)
    (ack,) = ready
    assert ack.connack_accepted and ack.suback_accepted and ack.info_request_queued
    assert ack.messages_received == 0
    assert first.snapshot and first.snapshot.communicator.gsm_signal_strength == 18
    assert first.startup and first.startup.messages_diagnostic == len(reports) == 1
    assert second.snapshot and second.snapshot.communicator.firmware_version == "1.2"
    assert not lost.available and lost.startup is None
    assert broker_client.publish.call_count == (3 if pin else 1)
    assert broker_client.connect_timeout == 15
    broker_client.disconnect.assert_called_once()


def test_late_alarm_event(broker_client: Mock, monkeypatch: pytest.MonkeyPatch) -> None:
    """An alarm can be the very first message, after the old state deadline."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)
    ready = Mock()
    _drive(
        broker_client,
        [
            *_start(broker_client),
            _step(lambda: setattr(clock, "return_value", 90.0)),
            _frame(broker_client, _PST),
        ],
    )
    stream = panel_mqtt.watch_armme_events(
        _HTTPS_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        on_subscribed=ready,
    )
    update = next(stream)
    assert update.snapshot and update.snapshot.partitions[2].alarmed
    assert broker_client.publish.call_count == 3
    ready.assert_called_once()
    stream.close()
    broker_client.disconnect.assert_called_once()


def test_quiet_panel_renewal(
    broker_client: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A positive panel reply allows renewal, but a missed renewal is still terminal."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)
    _drive(
        broker_client,
        [
            *_start(broker_client),
            _frame(broker_client, b'{"CON":{"STA":true}}'),
            _step(lambda: setattr(clock, "return_value", 171.0)),
            _step(lambda: setattr(clock, "return_value", 187.0)),
        ],
    )
    stream = panel_mqtt.watch_armme_events(
        _HTTPS_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        on_subscribed=Mock(),
    )
    with pytest.raises(ArmMERequestError, match="renewing"):
        next(stream)
    assert broker_client.publish.call_count == 4
    broker_client.disconnect.assert_called_once()


@pytest.mark.parametrize("connect", [False, True])
def test_events_require_broker_acceptance(
    broker_client: Mock, monkeypatch: pytest.MonkeyPatch, connect: bool
) -> None:
    """Missing connection or subscription acknowledgement cannot start an idle listener."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)
    ready = Mock()
    steps = _start(broker_client)[: int(connect)]
    _drive(broker_client, [*steps, _step(lambda: setattr(clock, "return_value", 16.0))])
    stream = panel_mqtt.watch_armme_events(
        _HTTPS_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        on_subscribed=ready,
    )
    with pytest.raises(panel_mqtt.ArmMEMqttInitialTimeout) as exc:
        next(stream)
    assert exc.value.startup.connack_accepted is connect
    assert not exc.value.startup.suback_accepted
    ready.assert_not_called()
    broker_client.publish.assert_not_called()
    broker_client.disconnect.assert_called_once()


def test_events_lost_before_data(broker_client: Mock) -> None:
    """An accepted quiet stream reports a disconnect even before a first snapshot."""
    ready = Mock()
    _drive(broker_client, [*_start(broker_client), mqtt.MQTT_ERR_CONN_LOST])
    stream = panel_mqtt.watch_armme_events(
        _HTTPS_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        on_subscribed=ready,
    )
    (lost,) = list(stream)
    assert not lost.available
    ready.assert_called_once()
    broker_client.connect.assert_called_once()
    broker_client.disconnect.assert_called_once()


def test_events_clean_stop_before_data(broker_client: Mock) -> None:
    """Cancellation does not invent status or connection loss."""
    stop = Event()
    _drive(broker_client, [*_start(broker_client), _step(stop.set)])
    stream = panel_mqtt.watch_armme_events(
        _HTTPS_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        on_subscribed=Mock(),
        stop_event=stop,
    )
    assert list(stream) == []
    broker_client.disconnect.assert_called_once()


@pytest.mark.parametrize("rest", [False, None, "true", 1])
def test_events_require_explicit_https(broker_client: Mock, rest: object) -> None:
    """Never implicitly change an unrecognized or native account route."""
    device = DeviceSummary.from_json(
        {
            "DeviceId": 42,
            "DeviceTypeId": 7,
            "IsRest": rest,
            "Enabled": True,
            "SerialNo": "98765",
        }
    )
    assert panel_mqtt.armme_mqtt_serial(device, alongside_https=True) is None
    assert panel_mqtt.armme_mqtt_serial(_HTTPS_DEVICE) is None
    assert panel_mqtt.armme_mqtt_serial(_HTTPS_DEVICE, alongside_https=True) == "98765"
    stream = panel_mqtt.watch_armme_events(
        device,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=None,
        on_subscribed=Mock(),
    )
    with pytest.raises(ValueError, match="HTTPS"):
        next(stream)
    broker_client.connect.assert_not_called()


def test_event_callback_error(broker_client: Mock) -> None:
    """Do not leak exceptions from readiness callbacks or continue after an error."""
    _drive(broker_client, _start(broker_client))
    stream = panel_mqtt.watch_armme_events(
        _HTTPS_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        on_subscribed=Mock(side_effect=ValueError(_PASSWORD)),
    )
    with pytest.raises(
        ArmMERequestError, match="subscription callback failed"
    ) as error:
        next(stream)
    assert _PASSWORD not in "".join(traceback.format_exception(error.value))
    broker_client.disconnect.assert_called_once()


_ACK = b'{"CON":{"STA":true,"ERR":0}}'


def test_event_progress_before_and_after_first_state(broker_client: Mock) -> None:
    """Observe CON without manufacturing state, then keep counting after startup."""
    seen: list[panel_mqtt.ArmMEMqttStartup] = []
    ready: list[panel_mqtt.ArmMEMqttStartup] = []
    _drive(
        broker_client,
        [
            _step(lambda: _connected(broker_client)),
            _frame(broker_client, _ACK),
            _step(lambda: _subscribed(broker_client, count=3, qos=0)),
            _frame(broker_client, _ACK, retained=True),
            _frame(broker_client, b'{"CON":{"ERR":0}}'),
            _frame(broker_client, b'{"CON":{"STA":true},"PST":[{}]}'),
            _frame(broker_client, _ACK),
            _frame(broker_client, _PST),
            _frame(broker_client, _PST),
            _frame(
                broker_client, b'{"CON":{"STA":true,"ERR":2},"PST":[{"IND":2,"STA":0}]}'
            ),
            _frame(broker_client, b"secret", "Unknown"),
            _frame(broker_client, _ACK),
            mqtt.MQTT_ERR_CONN_LOST,
        ],
    )
    stream = panel_mqtt.watch_armme_events(
        _HTTPS_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        on_subscribed=ready.append,
        options=panel_mqtt.ArmMEMqttEventOptions(on_progress=seen.append),
    )
    first, second, lost = list(stream)
    assert seen[0].connack_accepted and not seen[0].suback_accepted
    assert ready[0].suback_accepted and ready[0].panel_request_queued
    assert not ready[0].settings_request_queued
    assert ready[0].messages_before_request == ready[0].messages_received == 1
    assert first.startup and first.startup.messages_received == 6
    assert first.startup.panel_acknowledgements == 1
    assert first.startup.messages_retained == 1
    assert first.startup.messages_ignored == 4
    assert first.snapshot and first.snapshot.partitions[2].alarmed
    assert second.snapshot and not second.snapshot.partitions[2].alarmed
    assert second.startup is lost.startup is None
    assert lost.snapshot is None
    final = seen[-1]
    assert final.messages_received == 10
    assert final.messages_decoded == 2
    assert final.panel_acknowledgements == 3
    assert final.messages_ack_only == 2
    assert final.messages_ignored == 6
    for private in (_EMAIL, _PASSWORD, _PIN, "98765", "secret", "Dev/ArmMe"):
        assert private not in repr(seen)


@pytest.mark.parametrize("wildcard", ["+", "#", None])
@pytest.mark.parametrize("pin", [None, _PIN])
def test_event_options(broker_client: Mock, wildcard: Any, pin: str | None) -> None:
    """A different SUBSCRIBE does not grant access to any additional messages."""
    seen: list[panel_mqtt.ArmMEMqttStartup] = []
    reports: list[panel_mqtt.ArmMEMqttDiagnostic] = []
    topics = ["Status", "Info"] + (["Panel"] if pin else []) + ["Settings"]
    filters = [wildcard] if wildcard else topics
    _drive(
        broker_client,
        [
            *_start(broker_client, count=len(filters)),
            _frame(broker_client, _ACK),
            _frame(broker_client, b'{"CMD":"private"}', "Request"),
            _frame(broker_client, _PST, "Other/Panel"),
            _frame(broker_client, b'{"ATT":9}', "Settings"),
            _frame(broker_client, _PST),
            _frame(broker_client, b'{"GSS":31}', "Status"),
            mqtt.MQTT_ERR_CONN_LOST,
        ],
    )
    updates = list(
        panel_mqtt.watch_armme_events(
            _HTTPS_DEVICE,
            email=_EMAIL,
            password=_PASSWORD,
            panel_code=pin,
            on_subscribed=Mock(),
            on_diagnostic=reports.append,
            diagnostic_topics=("Settings",),
            options=panel_mqtt.ArmMEMqttEventOptions(
                wildcard=wildcard, request_settings=True, on_progress=seen.append
            ),
        )
    )
    broker_client.subscribe.assert_called_once_with(
        [(f"{_OUT}/{t}", 0) for t in filters]
    )
    assert broker_client.publish.call_args_list[-2:] == [
        call(f"{_IN}/{name}", b'{"REQ":true}', qos=2, retain=False)
        for name in ("Info", "Settings")
    ]
    assert broker_client.publish.call_count == (4 if pin else 2)
    assert len(updates) == (3 if pin else 2)
    assert updates[-2].snapshot and bool(updates[-2].snapshot.partitions) is bool(pin)
    assert len(reports) == 1 and reports[0].settings
    assert reports[0].settings.auto_test_timer == 9
    final = seen[-1]
    assert final.settings_request_queued and final.panel_request_queued is bool(pin)
    assert final.messages_diagnostic == 1 and final.messages_received == 6
    assert final.panel_acknowledgements == int(bool(pin))
    assert final.messages_ignored == (2 if pin else 4)


@pytest.mark.parametrize(
    "options",
    [
        {"wildcard": "other/#"},
        {"wildcard": True},
        {"wildcard": ""},
        {"on_progress": "yes"},
        {"request_settings": 1},
        {"request_settings": "false"},
    ],
)
def test_event_options_reject_invalid_values(
    broker_client: Mock, options: dict[str, Any]
) -> None:
    """Accept only exact opt-ins from callers without static typing."""
    with pytest.raises(ValueError, match=r"wildcard|on_progress|request_settings"):
        panel_mqtt.ArmMEMqttEventOptions(**options)
    broker_client.connect.assert_not_called()


def test_event_settings_read_requires_selected_report(broker_client: Mock) -> None:
    """A passive Wifi subscription is not permission to request settings."""
    stream = panel_mqtt.watch_armme_events(
        _HTTPS_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=None,
        on_subscribed=Mock(),
        on_diagnostic=Mock(),
        diagnostic_topics=("Wifi",),
        options=panel_mqtt.ArmMEMqttEventOptions(request_settings=True),
    )
    with pytest.raises(ValueError, match="Settings diagnostic"):
        next(stream)
    broker_client.connect.assert_not_called()


@pytest.mark.parametrize("failure", ["refusal", "partial", "callback", "request"])
def test_event_progress_on_failed_setup(broker_client: Mock, failure: str) -> None:
    """No fallback, PIN replay or ready signal on a partial or failed startup."""
    seen: list[panel_mqtt.ArmMEMqttStartup] = []
    ready = Mock()

    def record(report: panel_mqtt.ArmMEMqttStartup) -> None:
        seen.append(report)
        if failure == "callback" and report.suback_accepted:
            raise ValueError(_PASSWORD)

    if failure == "request":
        broker_client.publish.side_effect = [Mock(rc=0)] * 3 + [Mock(rc=1)]
    _drive(
        broker_client,
        [
            _step(lambda: _connected(broker_client)),
            _step(
                lambda: _subscribed(
                    broker_client,
                    rejected=failure == "refusal",
                    count=2 if failure == "partial" else 1,
                    qos=0,
                )
            ),
        ],
    )
    stream = panel_mqtt.watch_armme_events(
        _HTTPS_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        on_subscribed=ready,
        on_diagnostic=Mock(),
        diagnostic_topics=("Settings",),
        options=panel_mqtt.ArmMEMqttEventOptions(
            wildcard="#", on_progress=record, request_settings=True
        ),
    )
    with pytest.raises(
        ArmMERequestError, match=r"accept all|progress callback|send MQTT"
    ) as exc:
        next(stream)
    assert _PASSWORD not in "".join(traceback.format_exception(exc.value))
    ready.assert_not_called()
    broker_client.subscribe.assert_called_once_with([(f"{_OUT}/#", 0)])
    assert broker_client.publish.call_count == (4 if failure == "request" else 0)
    assert seen[-1].connack_accepted
    assert seen[-1].info_request_queued is (failure == "request")
    assert not seen[-1].settings_request_queued
    assert seen[-1].suback_accepted is (failure in ("callback", "request"))
    broker_client.disconnect.assert_called_once()


@pytest.mark.parametrize("watcher", ["panel", "events", "provisioned"])
@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (1, MqttRefusalReason.UNSUPPORTED_PROTOCOL),
        (2, MqttRefusalReason.INVALID_CLIENT_ID),
        (3, MqttRefusalReason.SERVER_UNAVAILABLE),
        (4, MqttRefusalReason.BAD_CREDENTIALS),
        (5, MqttRefusalReason.NOT_AUTHORIZED),
        (127, MqttRefusalReason.UNKNOWN),
    ],
)
def test_mqtt_connack_refusals(
    monkeypatch: pytest.MonkeyPatch, watcher: str, code: int, reason: MqttRefusalReason
) -> None:
    """Use real Paho packet parsing, including cases that never call on_connect."""
    subscribed = Mock()
    updates: Iterator[object]
    if watcher == "events":
        updates = panel_mqtt.watch_armme_events(
            _HTTPS_DEVICE,
            email=_EMAIL,
            password=_PASSWORD,
            panel_code=_PIN,
            on_subscribed=subscribed,
            timeout=1,
        )
    elif watcher == "panel":
        updates = watch_armme_panel(
            _ARM_DEVICE,
            email=_EMAIL,
            password=_PASSWORD,
            panel_code=_PIN,
            reconnect_delay=0.001,
            timeout=1,
        )
    else:
        # An empty client ID exercises Paho's second suppressed CONNACK.
        updates = watch_mqtt_panel(
            _BROKER, (_TOPIC,), _decode, device_id=_DEVICE, timeout=1
        )

    local, broker = socket.socketpair()
    with local, broker:
        # Substitute only the socket below Paho's MQTT layer. No external I/O.
        create = Mock(return_value=local)
        monkeypatch.setattr(mqtt.Client, "_create_socket", create)
        broker.settimeout(1)
        broker.sendall(bytes([0x20, 2, 0, code]))
        with pytest.raises(MqttConnectionRefusedError) as caught:
            next(updates)
        create.assert_called_once()
        subscribed.assert_not_called()
        # One small CONNECT, no subsequent SUBSCRIBE, PIN, or retry.
        assert local.fileno() == -1
        with broker.makefile("rb") as reader:
            sent = reader.read()
        assert sent[0] == 0x10 and len(sent) == 2 + sent[1]

    err = caught.value
    assert isinstance(err, ArmMERequestError)
    assert not isinstance(err, ArmMEAuthError)
    assert err.reason is reason
    assert err.connack_code == (None if code == 127 else code)
    assert err.is_transient is (code == 3)
    assert str(err) == "MQTT broker rejected the connection"
    details = repr((err, vars(err))) + "".join(traceback.format_exception(err))
    for private in (_EMAIL, _PASSWORD, _PIN, "ua_98765_", _TOPIC, _BROKER.host):
        assert private not in details


@pytest.mark.parametrize("packet", [b"\x20\x01\x01", b"\x20\x02\x01\x01", b"\x30\x00"])
def test_mqtt_protocol_error_is_not_a_refusal(
    monkeypatch: pytest.MonkeyPatch, packet: bytes
) -> None:
    """Never infer a broker rejection from a generic protocol error or invalid flags."""
    local, broker = socket.socketpair()
    with local, broker:
        monkeypatch.setattr(mqtt.Client, "_create_socket", Mock(return_value=local))
        broker.sendall(packet)
        stream = watch_mqtt_panel(
            _BROKER, (_TOPIC,), _decode, device_id=_DEVICE, timeout=1
        )
        with pytest.raises(ArmMERequestError) as caught:
            next(stream)
        assert not isinstance(caught.value, MqttConnectionRefusedError)


@pytest.mark.parametrize("stage", ["subscribe", "panel"])
def test_mqtt_later_denial_is_not_a_login_failure(
    broker_client: Mock, stage: str
) -> None:
    """Distinguish a topic or panel refusal after a successful broker login."""
    if stage == "subscribe":
        _drive(
            broker_client,
            [
                _step(lambda: _connected(broker_client)),
                _step(lambda: _subscribed(broker_client, count=3, rejected=True)),
            ],
        )
    else:
        _drive(
            broker_client,
            [
                *_start(broker_client),
                _frame(broker_client, b'{"CON":{"STA":false,"ERR":5}}'),
            ],
        )
    stream = watch_armme_panel(
        _ARM_DEVICE, email=_EMAIL, password=_PASSWORD, panel_code=_PIN
    )
    with pytest.raises(ArmMERequestError) as caught:
        next(stream)
    assert not isinstance(caught.value, MqttConnectionRefusedError)
    assert broker_client.publish.call_count == (0 if stage == "subscribe" else 3)
    broker_client.connect.assert_called_once()


def test_mqtt_refusal_never_forwards_arbitrary_callback_text(
    broker_client: Mock,
) -> None:
    """Unknown callbacks expose neither broker-supplied text nor arbitrary identifiers."""
    failure = Mock(is_failure=True, value=_PASSWORD)
    _drive(
        broker_client,
        [
            _step(
                lambda: broker_client.on_connect(
                    broker_client, None, None, failure, None
                )
            )
        ],
    )
    stream = watch_mqtt_panel(_BROKER, (_TOPIC,), _decode, device_id=_DEVICE)
    with pytest.raises(MqttConnectionRefusedError) as caught:
        next(stream)
    err = caught.value
    assert err.reason is MqttRefusalReason.UNKNOWN
    assert err.connack_code is None and not err.is_transient
    assert _PASSWORD not in repr((err, vars(err)))
    broker_client.subscribe.assert_not_called()
    broker_client.publish.assert_not_called()


def test_armme_initial_deadline_per_connection(
    broker_client: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Carry the post-connect deadline, not a fresh budget after the first row."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)
    first_connect, reconnect, timeout = 7.0, 40.0, 15.0
    connected_at = iter((first_connect, reconnect))

    def connect(*_args: object, **_kwargs: object) -> MQTTErrorCode:
        clock.return_value = next(connected_at)
        return mqtt.MQTT_ERR_SUCCESS

    broker_client.connect.side_effect = connect
    _drive(
        broker_client,
        [
            _step(lambda: setattr(clock, "return_value", 9.0)),
            *_start(broker_client),
            _step(lambda: setattr(clock, "return_value", 16.0)),
            _frame(broker_client, _PST),
            _frame(broker_client, _ZST),
            mqtt.MQTT_ERR_CONN_LOST,
            *_start(broker_client),
            _frame(broker_client, _PST),
        ],
    )
    stream = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        timeout=timeout,
        reconnect_delay=0.001,
    )
    try:
        first = next(stream)
        assert first.initial_deadline == first_connect + timeout
        assert first == panel_mqtt.ArmMEMqttUpdate(first.snapshot)
        assert "initial_deadline" not in repr(first)
        assert next(stream).initial_deadline is None
        lost = next(stream)
        assert not lost.available and lost.initial_deadline is None
        assert next(stream).initial_deadline == reconnect + timeout
    finally:
        stream.close()


def test_armme_event_listener_has_no_initial_state_deadline(
    broker_client: Mock,
) -> None:
    """The optional event feed already started at subscription, not first state."""
    _drive(broker_client, [*_start(broker_client), _frame(broker_client, _PST)])
    stream = panel_mqtt.watch_armme_events(
        _HTTPS_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        on_subscribed=lambda _: None,
    )
    try:
        assert next(stream).initial_deadline is None
    finally:
        stream.close()


@pytest.mark.parametrize("reason", list(MqttFailureReason))
def test_mqtt_failure_codes(reason: MqttFailureReason) -> None:
    """Keep fixed, non-sensitive categories available at both public imports."""
    assert panel_mqtt.MqttFailureReason is MqttFailureReason
    assert panel_mqtt.MqttRequestError is MqttRequestError
    error = MqttRequestError(reason)
    assert isinstance(error, ArmMERequestError)
    assert error.failure_reason is reason
    assert str(error) and _PASSWORD not in repr(error)


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("configure", MqttFailureReason.CLIENT_SETUP),
        ("connect", MqttFailureReason.CONNECTION_FAILED),
        ("broker", MqttFailureReason.CONNECTION_REFUSED),
        ("subscribe", MqttFailureReason.SUBSCRIPTION_FAILED),
        ("denied", MqttFailureReason.SUBSCRIPTION_REFUSED),
        ("request", MqttFailureReason.REQUEST_FAILED),
        ("lost", MqttFailureReason.EARLY_DISCONNECT),
        ("packet", MqttFailureReason.INVALID_PACKET),
        ("response", MqttFailureReason.INVALID_RESPONSE),
        ("refused", MqttFailureReason.PANEL_REFUSED_OR_CLOSED),
        ("callback", MqttFailureReason.PROGRESS_CALLBACK),
    ],
)
def test_mqtt_typed_failures(
    broker_client: Mock, failure: str, reason: MqttFailureReason
) -> None:
    """Separate setup, transport, callback, CONNACK and panel failures."""
    steps = _start(broker_client)
    if failure == "broker":
        steps = [_step(lambda: _connected(broker_client, rejected=True))]
    if failure == "denied":
        steps[-1] = _step(lambda: _subscribed(broker_client, count=3, rejected=True))
    steps.extend(
        [
            _frame(
                broker_client,
                b'{"CON":null}' if failure == "response" else b'{"CON":{"STA":false}}',
            )
            if failure in ("response", "refused")
            else mqtt.MQTT_ERR_CONN_LOST
        ]
    )
    _drive(broker_client, steps)
    failing: dict[str, Mock] = {
        "configure": broker_client.tls_set_context,
        "connect": broker_client.connect,
        "subscribe": broker_client.subscribe,
        "request": broker_client.publish,
        "packet": broker_client.loop,
        "callback": Mock(),
    }
    if failure in failing:
        failing[failure].side_effect = struct.error(_PASSWORD)
    watcher = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        reconnect_delay=1,
        on_progress=failing["callback"],
    )
    with pytest.raises(MqttRequestError) as caught:
        next(watcher)
    assert caught.value.failure_reason is reason
    assert isinstance(caught.value, MqttConnectionRefusedError) == (failure == "broker")
    assert _PASSWORD not in "".join(traceback.format_exception(caught.value))
    assert broker_client.connect.call_count <= 1


@pytest.mark.parametrize("events", [True, False])
@pytest.mark.parametrize(
    "reply", [_PST, _ZST, _ACK, b'{"CON":{"STA":true},"PST":[{"IND":2,"STA":257}]}']
)
def test_live_panel_request_progress(
    broker_client: Mock, monkeypatch: pytest.MonkeyPatch, events: bool, reply: bytes
) -> None:
    """Report each renewal immediately, then count even duplicate state as a reply."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)
    reports: list[panel_mqtt.ArmMEMqttStartup] = []
    _drive(
        broker_client,
        [
            *_start(broker_client),
            _frame(broker_client, _PST),
            _step(lambda: setattr(clock, "return_value", 170.0)),
            _frame(broker_client, _PST, retained=True),
            _frame(broker_client, b'{"CON":{"STA":true},"ZST":[{}]}'),
            _frame(broker_client, b'{"FWV":"test"}', "Info"),
            _frame(broker_client, reply),
            _step(lambda: setattr(clock, "return_value", 340.0)),
            _step(lambda: setattr(clock, "return_value", 356.0)),
        ],
    )
    if events:
        watcher = panel_mqtt.watch_armme_events(
            _HTTPS_DEVICE,
            email=_EMAIL,
            password=_PASSWORD,
            panel_code=_PIN,
            on_subscribed=Mock(),
            options=panel_mqtt.ArmMEMqttEventOptions(on_progress=reports.append),
        )
    else:
        watcher = watch_armme_panel(
            _ARM_DEVICE,
            email=_EMAIL,
            password=_PASSWORD,
            panel_code=_PIN,
            on_progress=reports.append,
        )
    first = next(watcher)
    assert first.startup and first.startup.panel_request_answered
    assert not first.startup.panel_request_pending
    assert first.startup.panel_replies == 1
    with pytest.raises(MqttRequestError, match="renewing") as caught:
        list(watcher)
    assert caught.value.failure_reason is MqttFailureReason.RENEWAL_TIMEOUT
    assert (
        not reports[0].panel_request_pending and not reports[0].panel_request_answered
    )
    assert reports[2].panel_request_pending and reports[2].panel_replies == 0
    assert reports[4].messages_received == 1
    assert all(r.panel_request_pending and r.panel_replies == 1 for r in reports[4:8])
    assert reports[8].panel_replies == 2 and reports[8].panel_request_answered
    assert reports[-1].panel_request_pending and not reports[-1].panel_request_answered
    assert reports[-1].panel_replies == 2
    assert first.startup.panel_replies == 1
    assert broker_client.publish.call_count == 5


@pytest.mark.parametrize("pin", [None, _PIN])
def test_native_progress_timeout(
    broker_client: Mock, monkeypatch: pytest.MonkeyPatch, pin: str | None
) -> None:
    """Keep a silent request pending and do not invent one in PIN-free mode."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)
    reports: list[panel_mqtt.ArmMEMqttStartup] = []
    _drive(
        broker_client,
        [
            *_start(broker_client, count=3 if pin else 2),
            _step(lambda: setattr(clock, "return_value", 16.0)),
        ],
    )
    watcher = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=pin,
        on_progress=reports.append,
    )
    with pytest.raises(panel_mqtt.ArmMEMqttInitialTimeout) as caught:
        next(watcher)
    assert caught.value.failure_reason is MqttFailureReason.INITIAL_TIMEOUT
    assert caught.value.startup == reports[-1]
    assert reports[-1].panel_request_pending is bool(pin)
    assert not reports[-1].panel_request_answered and reports[-1].panel_replies == 0


def _assigned(device: DeviceSummary, *numbers: int) -> DeviceSummary:
    grants = DeviceSummary.from_json(
        {"PartitionAccess": [{"Partition": n} for n in numbers]}
    )
    return replace(device, partition_access=grants.partition_access)


@pytest.mark.parametrize("alongside", [True, False])
def test_resolve_armme_device(alongside: bool) -> None:
    """Match both original identifiers and route against one complete inventory."""
    device = _HTTPS_DEVICE if alongside else _ARM_DEVICE
    other = replace(device, device_id=99, serial_no="000111")
    resolve = panel_mqtt.resolve_armme_mqtt_device
    assert (
        resolve(
            iter([other, device]), _DEVICE, device.serial_no, alongside_https=alongside
        )
        is device
    )
    assert resolve([device], _DEVICE, "98765", alongside_https=alongside) is None
    assert (
        resolve([device], _DEVICE, device.serial_no, alongside_https=not alongside)
        is None
    )
    assert resolve([device], 0, device.serial_no, alongside_https=alongside) is None
    assert resolve([device], _DEVICE, "", alongside_https=alongside) is None
    assert (
        resolve([other], _DEVICE, device.serial_no, alongside_https=alongside) is None
    )
    for conflict in (
        device,
        replace(other, device_id=_DEVICE),
        replace(other, serial_no="98765", is_rest=not alongside),
        replace(other, serial_no="098765", enabled=False),
    ):
        for rows in ([device, conflict], [conflict, device]):
            assert (
                resolve(rows, _DEVICE, device.serial_no, alongside_https=alongside)
                is None
            )


@pytest.mark.parametrize("selection", [(2,), "assigned"])
def test_scoped_mqtt_waits_for_granted_data(
    broker_client: Mock,
    monkeypatch: pytest.MonkeyPatch,
    selection: panel_mqtt.ArmMEMqttScope,
) -> None:
    """Keep one deadline across hidden replies, and compare only projected state."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)

    def connect(*_args: object, **_kwargs: object) -> MQTTErrorCode:
        clock.return_value = 7.0
        return mqtt.MQTT_ERR_SUCCESS

    broker_client.connect.side_effect = connect
    _drive(
        broker_client,
        [
            *_start(broker_client),
            _frame(broker_client, b'{"PST":[{"IND":1,"STA":1}]}'),
            _frame(broker_client, _ZST),
            _frame(broker_client, b'{"FWV":"test"}', "Info"),
            _step(lambda: setattr(clock, "return_value", 16.0)),
            _frame(broker_client, _PST),
            _frame(broker_client, b'{"PST":[{"IND":1,"STA":0}]}'),
            _frame(broker_client, _ZST),
            _frame(broker_client, b'{"GSS":4}', "Status"),
            mqtt.MQTT_ERR_CONN_LOST,
        ],
    )
    reports: list[panel_mqtt.ArmMEMqttStartup] = []
    watcher = watch_armme_panel(
        _assigned(_ARM_DEVICE, 2),
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        partitions=selection,
        on_progress=reports.append,
    )
    first = next(watcher)
    assert first.initial_deadline == 7.0 + 15.0
    assert first.startup and first.startup.messages_decoded == 1
    assert first.startup.panel_replies == 3 and first.startup.panel_request_answered
    assert reports[3].panel_request_answered and reports[3].messages_decoded == 0
    assert first.snapshot and set(first.snapshot.partitions) == {2}
    assert (
        not first.snapshot.zones
        and first.snapshot.communicator.firmware_version == "test"
    )
    first.snapshot.partitions.clear()
    second = next(watcher)
    assert second.snapshot and second.snapshot.communicator.gsm_signal_strength == 4
    assert set(second.snapshot.partitions) == {2} and not second.snapshot.zones
    assert not next(watcher).available
    watcher.close()
    assert broker_client.publish.call_count == 3


@pytest.mark.parametrize("late", [True, False])
def test_scoped_mqtt_deadline(
    broker_client: Mock, monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    """Neither denied rows nor a poll finishing at the deadline can revive startup."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)

    def cross_deadline() -> None:
        clock.return_value = 15.0
        if late:
            _message(broker_client, _PST, topic=f"{_OUT}/Panel")

    _drive(
        broker_client,
        [
            *_start(broker_client),
            _frame(broker_client, _ZST),
            _step(lambda: setattr(clock, "return_value", 14.0)),
            _frame(broker_client, b'{"PST":[{"IND":1,"STA":1}]}'),
            _step(cross_deadline),
        ],
    )
    watcher = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        partitions=(2,),
        reconnect_delay=0.001,
    )
    with pytest.raises(panel_mqtt.ArmMEMqttInitialTimeout) as caught:
        next(watcher)
    assert caught.value.startup.panel_request_answered
    assert caught.value.startup.panel_replies == 2 + int(late)
    assert broker_client.publish.call_count == 3
    broker_client.connect.assert_called_once()
    broker_client.disconnect.assert_called_once()


@pytest.mark.parametrize("access", [(), (-1,), (1, 2)])
@pytest.mark.parametrize("select", [None, "assigned", (2,)])
def test_scoped_mqtt_zone_visibility(
    broker_client: Mock,
    access: tuple[int, ...],
    select: panel_mqtt.ArmMEMqttScope | None,
) -> None:
    """Keep legacy feeds unchanged; only unrestricted assigned mode keeps zones."""
    _drive(
        broker_client,
        [
            *_start(broker_client),
            _frame(
                broker_client,
                b'{"PST":[{"IND":1,"STA":1},{"IND":2,"STA":0}],"ZST":[{"IND":5,"STA":1}]}',
            ),
        ],
    )
    watcher = watch_armme_panel(
        _assigned(_ARM_DEVICE, *access),
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        partitions=select,
    )
    try:
        state = next(watcher).snapshot
        assert state is not None
        assert set(state.partitions) == ({2} if select == (2,) else {1, 2})
        keep_zones = select is None or (
            select == "assigned" and (not access or -1 in access)
        )
        assert bool(state.zones) is keep_zones
    finally:
        watcher.close()


@pytest.mark.parametrize(
    "selection", [(), (1,), (True,), (2, 2), (2.0,), (0,), (65536,), [2], "all", False]
)
def test_invalid_mqtt_scope_before_connection(
    broker_client: Mock, selection: Any
) -> None:
    """Reject malformed and out-of-grant selections without contacting the broker."""
    watcher = watch_armme_panel(
        _assigned(_ARM_DEVICE, 2),
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        partitions=selection,
    )
    with pytest.raises(ValueError, match="partitions"):
        next(watcher)
    broker_client.connect.assert_not_called()
    broker_client.publish.assert_not_called()


@pytest.mark.parametrize("pin", [_PIN, None])
def test_mqtt_scope_requires_a_panel_grant(
    broker_client: Mock, pin: str | None
) -> None:
    """Neither an empty effective grant nor PIN-free mode permits a panel scope."""
    watcher = watch_armme_panel(
        _assigned(_ARM_DEVICE, 0) if pin else _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=pin,
        partitions="assigned",
    )
    with pytest.raises(ValueError, match="partition"):
        next(watcher)
    broker_client.connect.assert_not_called()


@pytest.mark.parametrize("selection", ["assigned", (2,)])
def test_event_scope_does_not_await_visible_state(
    broker_client: Mock,
    monkeypatch: pytest.MonkeyPatch,
    selection: panel_mqtt.ArmMEMqttScope,
) -> None:
    """Start at SUBACK, even if filtering hides all panel replies for minutes."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)
    reports: list[panel_mqtt.ArmMEMqttStartup] = []
    ready = Mock()
    _drive(
        broker_client,
        [
            *_start(broker_client),
            _frame(broker_client, _ZST),
            _step(lambda: setattr(clock, "return_value", 100.0)),
            _frame(broker_client, b'{"FWV":"radio"}', "Info"),
            _frame(broker_client, _PST),
            mqtt.MQTT_ERR_CONN_LOST,
        ],
    )
    first, second, lost = panel_mqtt.watch_armme_events(
        _HTTPS_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        on_subscribed=ready,
        options=panel_mqtt.ArmMEMqttEventOptions(
            partitions=selection,
            on_progress=reports.append,
        ),
    )
    ready.assert_called_once()
    assert reports[3].panel_request_answered and reports[3].messages_decoded == 0
    assert first.snapshot and not first.snapshot.zones and not first.snapshot.partitions
    assert first.snapshot.communicator.firmware_version == "radio"
    assert second.snapshot and set(second.snapshot.partitions) == {2}
    assert not second.snapshot.zones and not lost.available
    assert first.initial_deadline is None


@pytest.mark.parametrize("progress", [False, True])
@pytest.mark.parametrize("reply", [None, _ACK, _PST])
def test_reconnect_requires_answered_renewal(
    broker_client: Mock,
    monkeypatch: pytest.MonkeyPatch,
    progress: bool,
    reply: bytes | None,
) -> None:
    """Never discard a pending renewal on loss, even without a live observer."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)
    reports: list[panel_mqtt.ArmMEMqttStartup] = []
    steps = [
        *_start(broker_client),
        _frame(broker_client, _PST),
        _step(lambda: setattr(clock, "return_value", 170.0)),
        _frame(broker_client, _ACK, retained=True),
        _frame(broker_client, b'{"GSS":1}', "Status"),
    ]
    if reply is not None:
        steps.append(_frame(broker_client, reply))
    _drive(
        broker_client,
        [
            *steps,
            mqtt.MQTT_ERR_CONN_LOST,
            *_start(broker_client),
            _frame(broker_client, _PST),
        ],
    )
    stream = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        reconnect_delay=0.001,
        on_progress=reports.append if progress else None,
    )
    try:
        assert next(stream).available
        assert next(stream).available
        assert not next(stream).available
        if progress:
            assert reports[-1].panel_request_pending is (reply is None)
            assert reports[-1].panel_request_answered is (reply is not None)
        resumed = next(stream, None)
        assert (resumed is not None) is (reply is not None)
        assert broker_client.connect.call_count == 1 + int(reply is not None)
        initial = broker_client.publish.call_args_list[0]
        assert broker_client.publish.call_args_list.count(initial) == 2 + int(
            reply is not None
        )
    finally:
        stream.close()


def test_pin_free_reconnect_after_loss(broker_client: Mock) -> None:
    """An unanswered panel request cannot exist in communicator-only mode."""
    _drive(
        broker_client,
        [
            *_start(broker_client, count=2),
            _frame(broker_client, b'{"GSS":1}', "Status"),
            mqtt.MQTT_ERR_CONN_LOST,
            *_start(broker_client, count=2),
            _frame(broker_client, b'{"GSS":2}', "Status"),
        ],
    )
    stream = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=None,
        reconnect_delay=0.001,
    )
    try:
        assert next(stream).available
        assert not next(stream).available
        assert next(stream).available
        assert broker_client.connect.call_count == 2
        assert all(
            c.args[0].endswith("/Info") for c in broker_client.publish.call_args_list
        )
    finally:
        stream.close()


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("events", [False, True])
@pytest.mark.parametrize("at", [15.0, 15.05])
def test_suback_crossing_deadline_never_sends_pin(
    broker_client: Mock,
    monkeypatch: pytest.MonkeyPatch,
    scoped: bool,
    events: bool,
    at: float,
) -> None:
    """A SUBACK arriving as a poll crosses startup expiry must not start requests."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)
    selection = (2,) if scoped else None
    ready = Mock()

    def late_suback() -> None:
        clock.return_value = at
        _subscribed(broker_client, count=3, qos=0)

    _drive(
        broker_client,
        [
            _step(lambda: _connected(broker_client)),
            _step(lambda: setattr(clock, "return_value", 14.9)),
            _step(late_suback),
            mqtt.MQTT_ERR_CONN_LOST,
        ],
    )
    if events:
        stream = panel_mqtt.watch_armme_events(
            _HTTPS_DEVICE,
            email=_EMAIL,
            password=_PASSWORD,
            panel_code=_PIN,
            on_subscribed=ready,
            options=panel_mqtt.ArmMEMqttEventOptions(partitions=selection),
        )
    else:
        stream = watch_armme_panel(
            _ARM_DEVICE,
            email=_EMAIL,
            password=_PASSWORD,
            panel_code=_PIN,
            partitions=selection,
        )
    with pytest.raises(panel_mqtt.ArmMEMqttInitialTimeout) as caught:
        next(stream)
    assert caught.value.startup.suback_accepted
    assert not caught.value.startup.panel_request_queued
    ready.assert_not_called()
    broker_client.publish.assert_not_called()
    broker_client.disconnect.assert_called_once()


@pytest.mark.parametrize("at", [14.95, 15.0, 15.05])
@pytest.mark.parametrize("scoped", [False, True])
def test_native_first_state_cutoff(
    broker_client: Mock, monkeypatch: pytest.MonkeyPatch, at: float, scoped: bool
) -> None:
    """Apply the same strict first-state deadline with or without a row filter."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)

    def first() -> None:
        clock.return_value = at
        _message(broker_client, _PST, topic=f"{_OUT}/Panel")

    _drive(
        broker_client,
        [
            *_start(broker_client),
            _step(lambda: setattr(clock, "return_value", 14.9)),
            _step(first),
        ],
    )
    stream = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        partitions=(2,) if scoped else None,
    )
    timeout = 15.0
    try:
        if at < timeout:
            assert next(stream).available
        else:
            with pytest.raises(panel_mqtt.ArmMEMqttInitialTimeout):
                next(stream)
    finally:
        stream.close()
    assert broker_client.publish.call_count == 3


@pytest.mark.parametrize("events", [False, True])
@pytest.mark.parametrize("reply", [_ACK, _PST])
@pytest.mark.parametrize("at", [184.95, 185.0, 185.05])
def test_renewal_reply_cutoff(
    broker_client: Mock,
    monkeypatch: pytest.MonkeyPatch,
    events: bool,
    reply: bytes,
    at: float,
) -> None:
    """Late ACKs or duplicate rows cannot clear a pending request or enable another."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)
    reports: list[panel_mqtt.ArmMEMqttStartup] = []
    waits: list[float] = []

    def answer(timeout: float) -> MQTTErrorCode:
        clock.return_value = at
        _message(broker_client, reply, topic=f"{_OUT}/Panel")
        # Even late replies must return normally to the broker library.
        waits.append(timeout)
        return mqtt.MQTT_ERR_SUCCESS

    _drive(
        broker_client,
        [
            *_start(broker_client),
            _frame(broker_client, _PST),
            _step(lambda: setattr(clock, "return_value", 170.0)),
            _step(lambda: setattr(clock, "return_value", 184.9)),
            answer,
            _step(lambda: setattr(clock, "return_value", 340.0)),
            mqtt.MQTT_ERR_CONN_LOST,
        ],
    )
    if events:
        stream = panel_mqtt.watch_armme_events(
            _HTTPS_DEVICE,
            email=_EMAIL,
            password=_PASSWORD,
            panel_code=_PIN,
            on_subscribed=Mock(),
            options=panel_mqtt.ArmMEMqttEventOptions(on_progress=reports.append),
        )
    else:
        stream = watch_armme_panel(
            _ARM_DEVICE,
            email=_EMAIL,
            password=_PASSWORD,
            panel_code=_PIN,
            on_progress=reports.append,
        )
    assert next(stream).available
    deadline = 185.0
    if at < deadline:
        assert [update.snapshot for update in stream] == [None]
        assert reports[-2].panel_request_answered
        assert broker_client.publish.call_count == 5
    else:
        with pytest.raises(MqttRequestError) as caught:
            next(stream)
        assert caught.value.failure_reason is MqttFailureReason.RENEWAL_TIMEOUT
        assert reports[-1].panel_request_pending
        assert not any(report.panel_request_answered for report in reports[4:])
        assert broker_client.publish.call_count == 4
    assert waits == [pytest.approx(0.1)]
    broker_client.disconnect.assert_called_once()


def test_expired_renewal_when_reader_resumes(
    broker_client: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A consumer paused on a radio change cannot extend a pending renewal."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)
    _drive(
        broker_client,
        [
            *_start(broker_client),
            _frame(broker_client, _PST),
            _step(lambda: setattr(clock, "return_value", 170.0)),
            _frame(broker_client, b'{"GSS":1}', "Status"),
            _frame(broker_client, _ACK),
        ],
    )
    stream = watch_armme_panel(
        _ARM_DEVICE,
        email=_EMAIL,
        password=_PASSWORD,
        panel_code=_PIN,
        reconnect_delay=0.001,
    )
    assert next(stream).available
    assert next(stream).available
    polls = broker_client.loop.call_count
    clock.return_value = 185.0
    with pytest.raises(MqttRequestError) as caught:
        next(stream)
    assert caught.value.failure_reason is MqttFailureReason.RENEWAL_TIMEOUT
    assert broker_client.loop.call_count == polls
    assert broker_client.publish.call_count == 4
    broker_client.disconnect.assert_called_once()


def test_provisioned_first_state_crossing_deadline(
    broker_client: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A late complete provisioned state fails with the non-ArmME timeout."""
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(panel_mqtt, "monotonic", clock)

    def late_state() -> None:
        clock.return_value = 10.0
        _message(broker_client, _ACTIVE)

    _drive(
        broker_client,
        [
            _step(lambda: _connected(broker_client)),
            _step(lambda: _subscribed(broker_client)),
            _step(lambda: setattr(clock, "return_value", 9.9)),
            _step(late_state),
        ],
    )
    stream = watch_mqtt_panel(_BROKER, (_TOPIC,), _decode, device_id=_DEVICE)
    with pytest.raises(MqttRequestError) as caught:
        next(stream)
    assert caught.value.failure_reason is MqttFailureReason.INITIAL_TIMEOUT
    assert not isinstance(caught.value, panel_mqtt.ArmMEMqttInitialTimeout)
    broker_client.publish.assert_not_called()
    broker_client.disconnect.assert_called_once()
