# Getting started

[Project home](../README.md) · [API reference](api-reference.md) · [Home Assistant](home-assistant.md)

`pyfskelec` is a synchronous Python client for the ArmME / MiFalcon cloud
service. Version `0.2.0` requires Python 3.13 or newer and an account that
already has access to the device. It does not connect to panels over the
local network.

## Install

```bash
python -m pip install pyfskelec
```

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

## Watch a provisioned MQTT feed

Install `pyfskelec[mqtt]` if you already have an authorized MQTT 3.1.1
status feed. You need the broker address, TLS trust, subscription access
to exact topics, and a decoder for the feed's documented payload. This
does not enable MQTT on a communicator or discover the ArmME app's broker.
Use the HTTPS watcher when those details are unavailable.

```python
from contextlib import closing

from pyfskelec.mqtt import MqttBroker, watch_mqtt_panel

from my_panel_adapter import decode_panel_state  # Your feed's adapter.

broker = MqttBroker("broker.example.com")
with closing(
    watch_mqtt_panel(broker, ("example/site/panel/state",), decode_panel_state, device_id=42)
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
