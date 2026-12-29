# Changelog

For earlier versions, see [GitHub Releases](https://github.com/RenierM26/pyfskelec/releases).

## Unreleased

## [0.5.0](https://github.com/RenierM26/pyfskelec/releases/tag/0.5.0) — 2026-12-29

- Accept `partitions` in async `read_panel()` for a narrower alarm and zone
  read, including primary-only recovery, without changing account grants.
- Classify MQTT watcher failures without parsing messages. Expose live
  per-connection panel reply counts and pending/answered status for the
  latest open or renewal on native and event subscriptions.
- Resolve ArmME MQTT devices against a complete account inventory and
  optionally restrict snapshots to assigned or selected partitions.
  Filter before deduplication and native first-state readiness.
- Stop automatic MQTT reconnects when a panel renewal is unanswered, so
  losing the broker connection cannot replay the PIN. Enforce startup
  and renewal deadlines even when the broker read finishes late.

## [0.4.0](https://github.com/RenierM26/pyfskelec/releases/tag/0.4.0) — 2026-12-29

- **Breaking:** Remove `WifiDiagnostics.active_path` from both HTTPS clients.
  Use `wifi.server_connected is True` to check the Wi-Fi server link. It does
  not identify the active route. MQTT's `MqttCommunicatorStatus.active_path`
  is unchanged.

## [0.3.13](https://github.com/RenierM26/pyfskelec/releases/tag/0.3.13) — 2026-12-29

- Expose the original post-connect startup deadline on the first native
  ArmME MQTT state per connection. Consumers filtering that state can
  wait for an authorized reading without shortening or restarting the timeout.

## [0.3.12](https://github.com/RenierM26/pyfskelec/releases/tag/0.3.12) — 2026-12-29

- Preserve rotated HTTPS credentials when an async refresh is cancelled.
  Check access lifetime before Open and between async panel operations
  to leave time for cleanup. A status GET still refused after one refresh
  now stops the synchronous watcher instead of reopening the panel.
- Avoid a redundant deep copy of each changed ArmME MQTT snapshot without
  sharing mutable state with callers or changing provisioned MQTT feeds.

- Distinguish all five MQTT 3.1.1 broker refusals with a redacted
  `MqttConnectionRefusedError`. Preserve the existing `ArmMERequestError`
  catch and message, without adding retries or changing HTTPS authentication.

- Track access and refresh expiry on both HTTPS clients. Resume an account
  with a caller-stored refresh credential, pick up rotations, and inspect
  secret-free grant diagnostics. Distinguish failed renewal from password
  rejection, fail before Open when renewal is unavailable, and limit 401
  retries to safe reads.

- Distinguish observed panel connection replies from broker subscription and
  state changes. The optional HTTPS event listener can report live counters,
  use serial-scoped wildcard filters and request communicator settings once.
  All three are opt-in. Unknown and unselected topics are never decoded.

- Add `watch_armme_events` for a separate, opt-in MQTT listener on an HTTPS
  device. It can receive late events without a first-state deadline after
  subscription. Normal MQTT state monitoring still requires initial state.

## [0.3.11](https://github.com/RenierM26/pyfskelec/releases/tag/0.3.11) — 2026-12-28

- Let async verified controls refresh target metadata and apply a caller's
  policy under the command lock with one capability lookup. Keep default
  behavior for callers that do not supply an approval callback.
- Share the async poll lifecycle and index confirmed zone links per view.
  Separate HTTP transports, scoped reads and device models internally while
  preserving existing import paths.

- Return a compatible PanelView from read_panel. Resolve scoped status,
  named Stay flags, supported modes, zone membership and bypass eligibility
  locally. Share HTTPS identity checks and expose a Wi-Fi scan dispatch trace.

- Limit zone reads in `AsyncArmMEClient.read_panel` with the optional
  `zone_partitions` tuple. Alarm monitoring still covers all assigned
  partitions. Omitting the argument preserves the existing behavior.

## [0.3.10](https://github.com/RenierM26/pyfskelec/releases/tag/0.3.10) — 2026-12-28

- Discover assigned HTTPS partitions and named Stay profiles from metadata.
  Read all assigned states in one optional async panel session. Explicitly
  opt in to verified individual Away, Sleep or numbered Stay arming.

## [0.3.9](https://github.com/RenierM26/pyfskelec/releases/tag/0.3.9) — 2026-12-28

- Read optional HTTPS zone assignments in an existing snapshot session.
  Keep explicit membership separate from activity and preserve one-based
  zone numbers, unknown links and confirmed empty partitions.

- Optionally observe Settings, Wifi, Request and WTT over ArmME MQTT.
  Receive only selected, redacted diagnostics through a callback. This
  does not send setting, scan or control requests or change startup rules.

- Report MQTT startup progress on the first ArmME update and on initial
  timeout. Check acknowledgement flags and message counts without exposing
  topics, payloads or credentials. Existing request error handlers still work.

- Opt in to verified Stay profile 1 where the panel advertises Stay and
  single-partition status without bulk status. Require a ready observation,
  send at most one command and distinguish exit delay from confirmed Stay.

## [0.3.8](https://github.com/RenierM26/pyfskelec/releases/tag/0.3.8) — 2026-12-28

- Support HTTPS snapshots and watching for devices advertising
  `PartitionStatus` but not `PartitionAllStatus`. Supply `capability=`
  from discovery and use `partition_statuses` for numbered observations.

- Add optional panel link flags, the raw serial state and a separately
  reported communicator mains fault to HTTPS snapshots. Preserve the
  existing AC boolean and distinguish missing readings.
- Report Wi-Fi status, address and signal outcomes independently without
  returning sensitive error details. Accept unambiguous binary settings
  while keeping strict router and server confirmation checks.

- Report an MQTT disconnect even if shutdown starts during the last broker
  read or cleanup. A normal stop remains silent and prevents reconnection.

## [0.3.7](https://github.com/RenierM26/pyfskelec/releases/tag/0.3.7) — 2026-12-26

- Add `PingResult.ping_time` without changing the legacy `sim` value.
  Failed and missing measurements return `None`; units are unconfirmed.
- Add `armme_mqtt_serial(device)` for transport eligibility and opt-in
  `watch_armme_panel(..., include_sim_suffix=True)` for the last four SIM
  card digits. Never retain the full ICCID or infer a SIM slot.

- Add opt-in [Wi-Fi diagnostics](docs/api-reference.md#optional-wi-fi-diagnostics)
  to synchronous and async HTTPS snapshots. Read router and server connectivity
  separately. Use `wifi="network"` for the local IPv4 address, gateway and
  netmask without a scan, `"signal"` for signal bars, or `"full"` for both.
  Addresses are omitted from object representations. Defaults add no requests
  and do not change command or recovery behavior.
- Expose the optional Sigfox enabled flag from Open and include both SIM
  signals in synchronous snapshots, matching async. Signal changes can
  produce watcher updates; they do not identify the SIM in use.
- Report modem firmware separately on ArmME MQTT. Indicate an active Wi-Fi
  path only for consistent same-message radio data, not a cached link number
  combined with a new carrier update. No new MQTT subscriptions.

## [0.3.6](https://github.com/RenierM26/pyfskelec/releases/tag/0.3.6) — 2026-12-25

- Ship inline type information with a `py.typed` marker. CI now checks the
  SDK, scripts and tests with strict mypy and the integration's Ruff
  conventions while retaining Python 3.13 support.
- Validate all optional label maps independently. Malformed fields are listed
  in `DeviceConfigNames.invalid_fields`; missing labels still support numeric
  fallback. Pass `serial_no=` to `names_for` to discard conflicting labels.
- A state-based refusal before an arm/disarm write now raises
  `PartitionStateRejectedError`, a `CommandRejectedError` with the observed
  partition in `.status`. No command or status is added to the error message.

## [0.3.5](https://github.com/RenierM26/pyfskelec/releases/tag/0.3.5) — 2026-12-25

- Report async transport failures during token renewal or capability lookup
  before a panel transaction as `PanelOpenNotSentError`. Errors after Open
  retain their normal handling; no command is retried.

## [0.3.4](https://github.com/RenierM26/pyfskelec/releases/tag/0.3.4) — 2026-12-25

- Distinguish an Open that never connected (`PanelOpenNotSentError`) from a
  refused code and a missing reply. Allow the next scheduled read, including
  after a cancelled attempt, without clearing uncertain sessions.
- In the async client, retry only connection acquisition for Close, within the
  original timeout. Never replay an alarm action or an ambiguous POST.
- Share `valid_panel_code`, `control_blocked_reason`, `bypass_blocked_reason`
  and `DeviceProperties.names_for(device_id)` with integrations.

## [0.3.3](https://github.com/RenierM26/pyfskelec/releases/tag/0.3.3) — 2026-12-24

- Preserve an explicit Open refusal that settles during async cancellation
  as the `PanelOpenRejectedError` cause of the original `CancelledError`.
  Consumers can avoid retrying refused credentials without losing cancellation.

## [0.3.2](https://github.com/RenierM26/pyfskelec/releases/tag/0.3.2) — 2026-12-24

- Expose `PanelOpenRejectedError`, a `CommandRejectedError` subclass, for an
  explicitly refused Open during snapshots and verified controls. Both HTTP
  clients distinguish this from a rejected action or an uncertain session.

- Honor ArmME's panel-wide `Partition: -1` access marker for verified
  HTTPS zone bypass and partition controls on both clients. Use
  `DeviceSummary.has_partition_access()` to check the same scope before
  offering controls. Reject malformed partition numbers rather than
  coercing them into valid assignments.

## [0.3.1](https://github.com/RenierM26/pyfskelec/releases/tag/0.3.1) — 2026-12-24

- Reject inconsistent `ZoneId` positions and unconfirmed zone rows on
  both HTTPS clients rather than attaching activity, faults or bypass
  readings to another zone.
- Distinguish omitted or null `AcFail` from an explicit clear with
  `PartitionStatus.ac_fail_reported`; keep the legacy `ac_fail` boolean.
- Expose `AsyncArmMEClient.panel_session_pending(device_id)` so consumers
  can preserve a failed cleanup across reloads, including after cancellation.

## [0.3.0](https://github.com/RenierM26/pyfskelec/releases/tag/0.3.0) — 2026-12-24

**Upgrading from 0.2.0:** Python 3.13 or newer is still required. The base
install keeps its existing dependencies. Install `pyfskelec[async]` for
native aiohttp support or `pyfskelec[mqtt]` for optional MQTT monitoring.
Use a boolean for zone bypass. If a command is unconfirmed, check the
panel state rather than resending it.

### Added

- `AlarmState`, `PartitionStatus.alarm_state_for()` and `active_stay_profiles`
  interpret HTTPS and ArmME MQTT modes, including arming, failure and
  conflicting reports. Track whether Stay 1 was explicitly reported.
- Both HTTP snapshots expose `selected_partition`, `partition_available`
  and `alarm_state`. A missing row yields unknown, not another partition.
- Verified HTTPS controls for away, stay profiles, sleep, disarm and
  single-zone bypass on both clients. The async client also exposes
  `get_device_capability()`. Verified controls check support, skip redundant
  writes, and require a fresh matching status and confirmed cleanup.
- Optional HTTPS partition battery failure, arming failure, exit delay and
  reset-required flags, plus per-zone low battery.
- The optional `async` extra adds `AsyncArmMEClient` for coordinator-driven
  HTTPS polling with a borrowed aiohttp session. Snapshots include SIM
  signals and optional, separately timed communicator data. Unconfirmed
  panel sessions block further opens for that device on the client.
- `read_snapshot()` returns typed partition, zone, and communicator state
  after one managed HTTPS panel session.
- `watch_panel()` polls for state and availability changes and backs off on
  failed reads after confirmed session cleanup. It does not use vendor MQTT
  or provide an alarm event history.
- The optional `mqtt` extra adds an experimental `watch_armme_panel()` for
  enabled devices reporting `IsRest: false`. It connects over secure WebSockets,
  requests and merges live status, renews the panel session, and optionally
  reconnects after a lost stream. Pass `panel_code=None` for communicator
  data only. No alarm-control or settings commands are sent.
- `watch_mqtt_panel()` remains a subscribe-only option for a separate MQTT
  3.1.1 feed over TLS with caller-supplied topics and decoder.

### Changed

- Share HTTP protocol helpers and panel-session rules across clients.
  Synchronous polling now closes confirmed opens on malformed metadata and
  blocks reopening a device after an uncertain open or close, like async
  polling. Reject failed or misnumbered partition rows.
- Validate capability and acknowledgement flags instead of using Python
  truthiness. Malformed values such as `"false"` no longer indicate support
  or success. The low-level bypass API requires a boolean, not a truthy
  string. PIN-bearing panel requests reject redirects and panel writes
  are not replayed on HTTP 401.
- `DeviceSummary.is_rest` is now `None` when `IsRest` is absent, null or not
  a boolean. Only explicit `False` qualifies for ArmME MQTT. Discovery treats
  missing or null `Enabled` as disabled and validates other values as booleans
  or legacy 0/1 flags.

## [0.2.0](https://github.com/RenierM26/pyfskelec/releases/tag/0.2.0) — 2026-12-24

**Upgrading from 0.1.4:** `0.2.0` requires Python 3.13 or newer. If you
cannot upgrade from Python 3.10–3.12, stay on `0.1.4`. Runtime dependencies
are unchanged. Callers should handle `ArmMERequestError` for malformed
discovery and status data rather than treating that error as an empty
device list or a known alarm state.

### Added

- `get_device_realtime_properties()` reads typed communicator signal, firmware,
  and serial connection fields without a panel code or open panel session.
- `panel_session()` manages a confirmed panel connection and attempts cleanup
  even when the caller's read fails.
- Partition and zone results expose more optional status fields without
  treating missing values as false.
- Added getting-started, API, and Home Assistant guides. CI tests Python
  3.13, 3.14, and 3.15.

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
