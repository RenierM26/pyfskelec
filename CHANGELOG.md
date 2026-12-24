# Changelog

For earlier versions, see [GitHub Releases](https://github.com/RenierM26/pyfskelec/releases).

## Unreleased

## 0.2.0

<!-- Set the release date when 0.2.0 is published. -->

**Upgrading from 0.1.4:** Callers should handle `ArmMERequestError` for
malformed discovery and status data. Do not treat that error as an empty
device list or a known alarm state. The Python 3.10 install minimum and
runtime requirements are unchanged.

### Added

- `get_device_realtime_properties()` reads typed communicator signal, firmware,
  and serial connection fields without a panel code or open panel session.
- `panel_session()` manages a confirmed panel connection and attempts cleanup
  even when the caller's read fails.
- Partition and zone results expose more optional status fields without
  treating missing values as false.
- Added getting-started, API, and Home Assistant guides. CI tests Python
  3.13, 3.14, and 3.15; the install minimum remains Python 3.10.

### Changed

- The PyPI listing now identifies the supported alarm systems and links to
  documentation, the changelog, and the Home Assistant integration.
- Token requests distinguish an explicit credential rejection
  (`ArmMEAuthError`) from other token failures (`ArmMERequestError`). A
  malformed refresh response does not replace the installed token.
- Malformed discovery, panel status, and communicator responses raise
  `ArmMERequestError`. Valid empty device lists and no-match lookups are
  unchanged. Discovery parse errors do not include the response contents.

### Fixed

- Malformed `DeviceConfig` JSON or a non-object JSON value no longer crashes
  name parsing; callers can fall back to default zone names.
- SDK error diagnostics for requests that send a panel code keep the code
  out of the message. HTTP debug logging can still show request URLs.
- Polling stops if session cleanup is unconfirmed, rather than opening a
  second session. A cleanup failure does not hide the original polling error.

## [0.1.4](https://github.com/RenierM26/pyfskelec/releases/tag/0.1.4) — 2025-10-12

- Added alarm controls, subscription management, and output control.
