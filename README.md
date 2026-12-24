# pyfskelec

[![PyPI](https://img.shields.io/pypi/v/pyfskelec)](https://pypi.org/project/pyfskelec/)
[![CI](https://github.com/RenierM26/pyfskelec/actions/workflows/ci.yml/badge.svg)](https://github.com/RenierM26/pyfskelec/actions/workflows/ci.yml)

`pyfskelec` is an unofficial Python client for ArmME and MiFalcon alarm
panels. It connects to the ArmME cloud service to discover devices, read
panel status, and use supported controls.

**Using Home Assistant?** Use the
[FSK ArmME integration for Home Assistant](https://github.com/RenierM26/fsk_armme).
It installs the SDK for you; you don't need to install `pyfskelec` separately.
See the [Home Assistant guide](https://github.com/RenierM26/pyfskelec/blob/main/docs/home-assistant.md)
for compatibility and panel coverage.

> ⚠️ This project is not affiliated with or endorsed by the ArmME / MiFalcon vendor. Use at your own risk and abide by the terms of service of the cloud API.

## Installation

Starting with `0.2.0`, `pyfskelec` requires Python 3.13 or newer. CI tests
Python 3.13, 3.14, and 3.15. Version `0.1.4` remains installable on Python
3.10–3.12 if you cannot upgrade Python yet.

```bash
python -m pip install pyfskelec
```

This installs the [PyPI release](https://pypi.org/project/pyfskelec/). The
guides follow `main` and may describe features that are not on PyPI yet. See
the [changelog](https://github.com/RenierM26/pyfskelec/blob/main/CHANGELOG.md)
for changes by version.

To try unreleased code, install the source checkout in a separate virtual
environment:

```bash
git clone https://github.com/RenierM26/pyfskelec.git
cd pyfskelec
python -m pip install -e .
```

## Quick Start

### Library usage

```python
from getpass import getpass

import requests

from pyfskelec import ArmMEClient

with requests.Session() as session:
    client = ArmMEClient(session=session)
    client.login_password("email@example.com", getpass())
    for device in client.list_devices():
        print(device.name, device.serial_no)
```

### Command-line helper

```bash
python -m pyfskelec --help
# Or use the installed command:
pyfskelec --help
```

Omit the optional `--password` flag to use the password prompt instead of putting your account password on the command line.

For operations that send a panel code, the client reports HTTP errors by endpoint and status without dumping the full URL or response body. Avoid HTTP debug logging with real panel credentials: the underlying HTTP library can log the request URL separately.

## Documentation

- [Getting started](https://github.com/RenierM26/pyfskelec/blob/main/docs/getting-started.md): discover devices and read a panel snapshot.
- [ArmME MQTT monitoring](https://github.com/RenierM26/pyfskelec/blob/main/docs/getting-started.md#watch-an-armme-mqtt-panel): optional live status for eligible non-REST devices.
- [API reference](https://github.com/RenierM26/pyfskelec/blob/main/docs/api-reference.md): typed models, session management, and status reads.
- [Verified HTTPS controls](https://github.com/RenierM26/pyfskelec/blob/main/docs/api-reference.md#verified-https-controls): confirm away, stay, sleep, disarm and zone bypass with fresh status on either client.
- [Changelog](https://github.com/RenierM26/pyfskelec/blob/main/CHANGELOG.md): released and unreleased changes.

The SDK also provides account and device metadata, push registration, and
panel control helpers. Availability depends on the panel and firmware.

## Client error handling

See the [error reference](https://github.com/RenierM26/pyfskelec/blob/main/docs/api-reference.md#errors)
to distinguish rejected credentials, unavailable state, and malformed
responses. The [session guide](https://github.com/RenierM26/pyfskelec/blob/main/docs/api-reference.md#sessions-and-reads)
explains how to manage a panel connection and handle cleanup errors.

## Contributing

See the [contributor guide](https://github.com/RenierM26/pyfskelec/blob/main/CONTRIBUTING.md)
for setup, offline tests, and lint checks. Use the
[bug-report form](https://github.com/RenierM26/pyfskelec/issues/new?template=bug_report.yml)
for SDK bugs, and redact private data before sharing output. Report
vulnerabilities privately using the
[security policy](https://github.com/RenierM26/pyfskelec/security/policy).

## License

GPL-3.0 — see [LICENSE](https://github.com/RenierM26/pyfskelec/blob/main/LICENSE).
