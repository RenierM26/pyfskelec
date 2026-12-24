# Getting started

[Project home](../README.md) · [API reference](api-reference.md) · [Home Assistant](home-assistant.md)

`pyfskelec` is a synchronous Python client for the ArmME / MiFalcon cloud
service. It requires Python 3.10 or newer and an account that already has
access to the device. It does not connect to panels over the local network.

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
already know its serial number. Discovery does not require a panel code.
For current signal and connection details, pass `device.device_id` to
[`get_device_realtime_properties()`](api-reference.md#devicerealtimeproperties)
after logging in. That read does not open a panel session.
Do not include device IDs or serial numbers when sharing output.

## Read one panel snapshot

This example uses an existing authorized panel, reads partition 1, and requests
connection cleanup even if a read fails. It does not change alarm settings.

```python
from getpass import getpass
import logging

import requests

from pyfskelec import ApiFailure, ArmMEClient, ArmMEError

logger = logging.getLogger(__name__)

with requests.Session() as session:
    client = ArmMEClient(session=session)
    client.login_password(input("Account email: "), getpass("Account password: "))
    device = client.get_device_by_serial(input("Panel serial: "))
    if device is None:
        raise SystemExit("No authorized device matches that serial.")

    panel_code = getpass("Panel code: ")
    session_id, _ = client.start_session(device, panel_code)
    try:
        partitions = client.partition_status_all(
            device.device_type_id, device.device_id, panel_code, session_id=session_id
        )
        if isinstance(partitions, ApiFailure):
            logger.warning("Partition status is unavailable.")
        else:
            for number, status in enumerate(partitions, start=1):
                print(f"Partition {number}: away armed={status.away_armed}")

        zones = client.zone_status(
            device.device_type_id, device.device_id, panel_code, partition=1, session_id=session_id
        )
        if isinstance(zones, ApiFailure):
            logger.warning("Zone status is unavailable.")
        else:
            print(f"Received {len(zones)} zone status rows.")

        comm = client.get_com_status(
            device.device_type_id, device.device_id, panel_code, session_id=session_id
        )
        print(f"Communicator voltage: {comm.system_voltage}")
    finally:
        try:
            result = client.close_connection(device.device_id)
        except (ArmMEError, requests.RequestException):
            logger.warning("Could not close the panel connection.")
        else:
            if not result.succeeded:
                logger.warning("The panel did not confirm connection cleanup.")
```

See the [status model reference](api-reference.md#status-models) for optional
fields and what missing data means. Use the [error reference](api-reference.md#errors)
to distinguish credential rejection, an unavailable reading, and an invalid response.

## Command-line helper

```bash
python -m pyfskelec --help
pyfskelec --help
```

Both forms run the same helper. It prompts for the account password if
`--password` is omitted. The CLI takes the panel code as an argument, which can
be visible in shell history or process listings; use the Python example's
prompt for a real panel code. Avoid verbose HTTP logs with real credentials.
