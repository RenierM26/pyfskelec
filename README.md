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

Both HTTPS clients can [resume an account without resending the password](https://github.com/RenierM26/pyfskelec/blob/main/docs/api-reference.md#resuming-an-https-account).
Your application owns secure storage. Use `client.auth_diagnostics` for
expiry times and renewal counts, never the credentials themselves.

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
- [ArmME MQTT monitoring](https://github.com/RenierM26/pyfskelec/blob/main/docs/getting-started.md#watch-an-armme-mqtt-panel): optional live status for eligible non-REST devices and a separate [event listener alongside HTTPS](https://github.com/RenierM26/pyfskelec/blob/main/docs/api-reference.md#event-listener-alongside-https).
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

## Discover an HTTPS panel

Use metadata for the **same verified device**. No panel code is needed to list
assigned partitions, zone slots or named profiles:

```python
from pyfskelec import panel_inventory, resolve_panel_metadata

device, names = resolve_panel_metadata(device, properties)
catalog = panel_inventory(device, capability, names)
for profile in catalog.profiles:
    print(profile.number, profile.name)
```

Counts describe capacity, not state. The helper rejects inconsistent HTTPS
metadata and unbounded counts (over 64 partitions, 4096 zones or 64 Stay
profiles). It does not fetch labels, infer access from names or create modes
from the presence of a status flag. Treat names and grants as private.

For native async monitoring, opt in to a single guarded Open/Close pair:

```python
batch = await client.read_panel(
    device,
    panel_code,
    capability=capability,
    partition=primary,
    include_zone_assignments=True,
    names=names,
)
partition = batch.partition(primary)
if partition is not None:
    state = partition.alarm_state
    modes = partition.supported_modes
    for profile in partition.stay_profiles:
        active = profile.active  # True, False or None if not reported
zone = batch.zone(12)
members = batch.zone_partitions(12)
eligible = batch.can_bypass(primary, 12)
```

These lookups are local. A missing or unauthorized partition returns
`None`. The active profile numbers are `None` if no active profile is
reported and the flags are incomplete; an empty tuple means all are clear.
Supported modes and bypass eligibility are **not** permission to write.
Check caller policy, fresh identity, access, and observed state before
using the SDK's verified commands.

Refresh account scope and capabilities periodically. The primary must be in
scope. The batch reads bulk status once if advertised, otherwise individual
status by assigned number, primary first. It does not probe another route.
The batch snapshot deliberately leaves the positional `partitions` tuple
empty; use `partition_statuses` (original numbers) and `selected_partition`.
Missing secondary reads do not reuse a previous observation. Zone status
remains scoped: `primary.zones`, `extra_zones`, optional `assignments` and
`identified_zones` (explicit ZoneId values only). Never substitute selector
1 or deduplicate by equal readings. Skip membership between discovery
checks if caching it for an unchanged scope. Do not retry a refused Open
or unconfirmed Close. Existing `read_snapshot` behavior is unchanged.

If only the primary zone list is needed, pass `zone_partitions=(primary,)`
to `read_panel`. This reduces eight zone requests to one on an eight-partition
panel without dropping alarm states. Omit the argument to read zones for
every reporting partition. See [the async API](docs/api-reference.md#async-https-monitoring)
for selecting additional sources.

When a consumer must recheck account grants and panel identity before
each command, the async client accepts a synchronous `approve_target`
callback. It receives fresh metadata under the command lock, not a code
or token. This avoids a second capability request. The SDK still checks
the grant and command, reads before writing and verifies the result.
See [verified controls](docs/api-reference.md#verified-https-controls).

Both verified clients accept `allow_single_arm=True` on
`set_partition_mode` to allow advertised Away, Sleep and numbered Stay
on individual-status panels. Preflight and read-back must explicitly
confirm readiness and the requested mode for the addressed partition.
Disarm and bypass are not enabled by this opt-in. The narrower
`allow_single_stay=True` remains Stay 1 only. Both default off.
Hardware support for batched reads and these additional single-status
commands must be confirmed for each panel; tests are loopback only.
