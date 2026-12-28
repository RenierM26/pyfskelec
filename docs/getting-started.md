# Getting started

[Project home](../README.md) · [API reference](api-reference.md) · [Home Assistant](home-assistant.md)

`pyfskelec` provides synchronous and optional async Python clients for the
ArmME / MiFalcon cloud service. Version `0.3.0` requires Python 3.13 or newer
and an account that already has access to the device. It does not connect
to panels over the local network.

## Install

```bash
python -m pip install pyfskelec
```

For the [async client](api-reference.md#async-https-monitoring), install
`pyfskelec[async]`. For [MQTT monitoring](api-reference.md#mqtt-status-feeds),
install `pyfskelec[mqtt]`. Neither extra is required for synchronous HTTPS.

The PyPI release may be older than this repository. If you need to test the
exact code these guides describe, [install the source checkout](../README.md#installation)
in a separate virtual environment.

## Discover your devices

Start with the [README quick start](../README.md#library-usage). Use
`list_devices()` to find the device, or `get_device_by_serial()` if you
already know its serial number. Discovery does not require a panel code. A
valid device list can be empty; a malformed discovery response raises
`ArmMERequestError` rather than looking like a missing device. See the
[discovery reference](api-reference.md#authentication-and-discovery).

For current signal and connection details, pass `device.device_id` to
[`get_device_realtime_properties()`](api-reference.md#devicerealtimeproperties)
after logging in. That read does not open a panel session.
Do not include device IDs or serial numbers when sharing output.

## Read one panel snapshot

This example reads all partitions, the zones for partition 1, and communicator
status in one HTTPS panel session. It closes the session before returning a
snapshot and does not change alarm settings.

```python
from getpass import getpass

import requests

from pyfskelec import ArmMEClient

with requests.Session() as session:
    client = ArmMEClient(session=session)
    client.login_password(input("Account email: "), getpass("Account password: "))
    device = client.get_device_by_serial(input("Panel serial: "))
    if device is None:
        raise SystemExit("No authorized device matches that serial.")

    panel_code = getpass("Panel code: ")
    snapshot = client.read_snapshot(device, panel_code, partition=1)
    for number, status in enumerate(snapshot.partitions, start=1):
        print(f"Partition {number}: away armed={status.away_armed}")
    print(f"Received {len(snapshot.zones)} zone status rows.")
    print(f"Communicator voltage: {snapshot.communicator.system_voltage}")
```

A failed read raises an SDK error instead of returning partial state. See the
[status models](api-reference.md#status-models) and [error reference](api-reference.md#errors).

## Watch for state changes

Inside that HTTP session, use the same authenticated client and selected panel:

```python
for update in client.watch_panel(device, panel_code, partition=1):
    snapshot = update.snapshot
    if snapshot is None:
        print("Panel unavailable.")
        continue
    active = sum(zone.is_active for zone in snapshot.zones)
    print(f"Panel available: {active} active zones in partition {snapshot.partition}.")
```

The watcher polls every 60 seconds by default. It emits the first state,
changes, unavailability, and recovery. Each sample opens and closes its own
panel session. Avoid running multiple pollers against the same panel. In a
worker thread, pass a threading event as the stop signal.

This is **HTTPS polling, not vendor MQTT or an alarm event log**. Short-lived
transitions between samples can be missed. See the
[watcher reference](api-reference.md#snapshots-and-watching) for retry behavior.

## Watch an ArmME MQTT panel

Use this experimental watcher **only** for an enabled device that discovery
explicitly reports as `IsRest: false`. Use [HTTPS polling](#watch-for-state-changes)
for REST devices. Installing the extra does not enable MQTT on a panel.
To listen for optional events **alongside** HTTPS instead of using MQTT as
the source of state, see the [event listener](api-reference.md#event-listener-alongside-https).

From the source checkout:

```bash
python -m pip install '.[mqtt]'
```

The SDK handles the ArmME broker, topics and message decoding. It uses the
account email and password for MQTT, **not** the HTTPS access token. The
panel code is sent over the verified connection to open the panel session
and renew it every 170 seconds. Pass `panel_code=None` instead to watch only
the communicator without sending a panel code.

The first update of each connection and `ArmMEMqttInitialTimeout` (an
`ArmMERequestError`) expose `.startup`. The three flags report a successful
CONNACK, a matching SUBACK accepting every topic, and the Info request
being queued by Paho, **not** delivered. `messages_received` counts message
callbacks; `messages_decoded` counts those producing a usable snapshot.
`messages_diagnostic` counts delivered diagnostic callbacks.
`messages_ignored` counts the rest, including incomplete, unrecognized or
unchanged reports. Retained and pre-request counts can overlap. No topics,
identifiers, message bodies or credentials are included. Later updates
have `startup=None`. This changes no timeouts, subscriptions or retries.

```python
from contextlib import closing
from getpass import getpass

import requests

from pyfskelec import ArmMEClient
from pyfskelec.mqtt import watch_armme_panel

email = input("Account email: ")
password = getpass("Account password: ")
with requests.Session() as session:
    client = ArmMEClient(session=session)
    client.login_password(email, password)
    device = client.get_device_by_serial(input("Panel serial: "))

if device is None or not device.enabled or device.is_rest is not False:
    raise SystemExit("No eligible ArmME MQTT device found.")

with closing(
    watch_armme_panel(
        device, email=email, password=password, panel_code=getpass("Panel code: ")
    )
) as updates:
    for update in updates:
        state = update.snapshot
        if state is None:
            print("MQTT disconnected.")
            break
        print(
            f"Reported so far: {len(state.partitions)} partitions, {len(state.zones)} zones."
        )
```

Unlike an HTTPS snapshot, an MQTT update can contain **only some** of the
partitions or zones. A missing entry is unknown, not disarmed or inactive.
Keep reading promptly to service the connection, and do not log login data,
panel codes, topics or payloads. See the [ArmME MQTT reference](api-reference.md#armme-mqtt)
for retry and error behavior and what has been tested.

To observe extra messages without opening a panel session, add a short
synchronous callback. This example subscribes to only two additional topics:

```python
from pyfskelec.mqtt import ArmMEMqttDiagnostic, ArmMEMqttInitialTimeout


def report(message: ArmMEMqttDiagnostic) -> None:
    print(message.topic, message.sections, message.network_count)


with closing(
    watch_armme_panel(
        device,
        email=email,
        password=password,
        panel_code=None,
        on_diagnostic=report,
        diagnostic_topics=("Wifi", "WTT"),
    )
) as updates:
    try:
        for update in updates:
            if update.startup:
                print(update.startup)
    except ArmMEMqttInitialTimeout as exc:
        print(exc.startup)
```

Omit `diagnostic_topics` with the callback to include all four:
`Settings`, `Wifi`, `Request` and `WTT`. Without the callback the default
subscriptions are unchanged. These are passive reports, not alarm events.
They can arrive even if the first state later times out. See
[diagnostic fields and limits](api-reference.md#optional-armme-diagnostic-topics).

## Watch a provisioned MQTT feed

If you have a separate MQTT 3.1.1 status feed, use the same optional
`mqtt` extra with `watch_mqtt_panel()`. Supply that broker's address, TLS
trust, subscription access to exact topics, and a decoder for its payload.
Do not use ArmME account credentials with a third-party broker.

```python
from contextlib import closing

from pyfskelec.mqtt import MqttBroker, watch_mqtt_panel

from my_panel_adapter import decode_panel_state  # Your feed's adapter.

broker = MqttBroker("broker.example.com")
with closing(
    watch_mqtt_panel(
        broker, ("example/site/panel/state",), decode_panel_state, device_id=42
    )
) as updates:
    for update in updates:
        print("Got a panel state." if update.available else "MQTT feed disconnected.")
```

The broker and topic above are examples, not FSK endpoints. See the
[MQTT reference](api-reference.md#mqtt-status-feeds) for TLS and retry behavior.

## Command-line helper

```bash
python -m pyfskelec --help
pyfskelec --help
```

Both forms run the same helper. It prompts for the account password if
`--password` is omitted. The CLI takes the panel code as an argument, which can
be visible in shell history or process listings; use the Python example's
prompt for a real panel code. Avoid verbose HTTP logs with real credentials.
