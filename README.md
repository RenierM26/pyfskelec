# pyfskelec

[![CI](https://github.com/RenierM26/pyfskelec/actions/workflows/ci.yml/badge.svg)](https://github.com/RenierM26/pyfskelec/actions/workflows/ci.yml)

Unofficial Python client for ArmME / MiFalcon alarm systems. It is used by the [fsk_armme Home Assistant integration](https://github.com/RenierM26/fsk_armme), which installs the version pinned in its integration manifest.

> ⚠️ This project is not affiliated with or endorsed by the ArmME / MiFalcon vendor. Use at your own risk and abide by the terms of service of the cloud API.

---

## Features

- Password and refresh-token authentication against the `/Token` endpoint
- Device discovery: list devices, fetch capabilities, properties, realtime communicator readings, and company branding
- Connection control: open/close session, ping the panel, retrieve COM status
- Alarm-system polling helpers: partitions, zones, and COM settings status
- Push registration helper
- Typed data models with dataclass parsing utilities
- CLI (`python -m pyfskelec`) to quickly inspect accounts and panels

## Documentation

- [Getting started](docs/getting-started.md): set up a client, discover devices, and read panel status.
- [Monitoring API reference](docs/api-reference.md): methods, return types, status fields, and errors.
- [Home Assistant compatibility](docs/home-assistant.md): integration pins, testing, and panel coverage.

The guides describe the library in this repository. Installed releases can lag behind it.

## Installation

Requires Python 3.10 or newer.

```bash
python -m pip install pyfskelec
```

Or install from source:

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

## Client error handling

- An explicit OAuth `invalid_grant` response raises `ArmMEAuthError`, so a caller can ask for credentials again. Other token endpoint failures raise `ArmMERequestError`. A malformed replacement token does not overwrite the installed credentials.
- Malformed panel status responses raise `ArmMERequestError`. New optional partition and zone fields distinguish unknown values from `False`. See the [status model reference](docs/api-reference.md#status-models) for the supported fields and defaults.
- Use [`panel_session()`](docs/api-reference.md#sessions-and-reads) to open a confirmed session and attempt cleanup on exit. A rejected close stops `poll_loop()` from reconnecting. If the read and cleanup both fail, the original error is preserved.

## Development

Run the checks from an activated virtual environment:

```bash
python -m pip install -e '.[test,lint]'
python -m pip check
python -m ruff check .
python -m ruff format --check .
codespell pyfskelec tests docs setup.py README.md pyproject.toml .github
python -m mypy .
python -m pyright pyfskelec
python -m pip_audit --progress-spinner off --skip-editable
python -m pytest
```

CI tests Python 3.13, 3.14, and 3.15. The lint job runs on Python 3.14 and keeps Python 3.10 as the compatibility target. The tests use synthetic API responses and do not need a cloud account, Home Assistant installation, or alarm panel.

## Contributing

Pull requests are welcome! Please:

1. Fork the repository and create a feature branch
2. Add tests or fixtures when possible
3. Run the development checks above
4. Submit a PR with a clear description

## License

GPL-3.0 — see [LICENSE](LICENSE).
