# Monitoring and control API reference

[Project home](../README.md) · [Getting started](getting-started.md) · [Home Assistant](home-assistant.md)

Import `ArmMEClient`, data models and exceptions from `pyfskelec`. This
client is synchronous and uses a `requests.Session`. Pass a session to
`ArmMEClient(session=session)` and close it when finished. For event loops,
see [async HTTPS monitoring](#async-https-monitoring).

## Authentication and discovery

| Method | Result |
| --- | --- |
| `login_password(username, password, *, scope=None)` | `TokenBundle`, installed on the client after validation |
| `login_refresh(credential)` | Exchange a saved `RefreshCredential` for a `TokenBundle` on a new client |
| `export_refresh_credential()` | Current secret and absolute deadline, or `None`; no I/O |
| `auth_diagnostics` | Immutable `AuthDiagnostics` snapshot; no I/O or secrets |
| `refresh()` | Replaces the installed token only after a valid response and returns the new `TokenBundle` |
| `list_devices()` | `list[DeviceSummary]` for the account |
| `get_device_by_id(device_id)`, `get_device_by_serial(serial_no)` | Matching `DeviceSummary` or `None` |
| `get_device_capability(device_id)` | `DeviceCapability` |
| `get_device_properties(device_id)` | `DeviceProperties`, use `.names_for(device_id)` for labels (empty on ID mismatch) |
| `get_device_realtime_properties(device_id)` | [`DeviceRealtimeProperties`](#devicerealtimeproperties); no panel code or session required |
| `get_company_info_for_device(device_id)` | `CompanyInfo` |
| `get_account_profile()` | `AccountProfile` |
| `get_app_versions()` | `AppVersionInfo` |

An authenticated request refreshes an expiring token when a refresh token is
available. A 401 on a status GET can trigger one refresh and retry.
If that GET returns 401 again, both clients raise `ArmMEAuthError`.
The synchronous `watch_panel` stops after cleanup rather than treating
the refusal as a temporary outage and opening the panel again.
Panel commands are not retried. Capabilities and action results accept JSON
booleans and legacy integer 0/1 flags, not strings. Pass a real boolean
to `set_zone_bypass`, including on the low-level API. Keep token bundles,
including their `.raw` dictionaries, out of logs.

A valid device list can be empty. Each row must be an object, and its
`PartitionAccess` must be an array of objects, `null`, or omitted. If a
successful discovery response cannot be parsed, `list_devices()` raises an
`ArmMERequestError` without including response contents. A bad device row is
reported by its one-based position; no partial list is returned. Both lookup
methods propagate this error and return `None` only for a valid list with no
matching device.

### Resuming an HTTPS account

Use a separate client and protected storage record per account and service.
After a password login, call `client.export_refresh_credential()`. If it
returns a credential, store only its `refresh_token` and `expires_at`
together. Treat it as a password: `repr` hides the secret, serialization
does not.
Do not log it, include it in diagnostics or save the whole token response.
The SDK does not write credentials to disk or automatically retry a password.

On restart, construct a new client and restore the record from your secret
store. For example, with application-provided storage and a sync client:

```python
from pyfskelec import ArmMERefreshError, RefreshCredential


def resume(client, store):
    token, deadline = store.load()
    saved = RefreshCredential(token, deadline)
    try:
        client.login_refresh(saved)
        return client.list_devices()
    except ArmMERefreshError:
        store.remove()
        raise  # Ask for a new sign-in; do not replay a command.
    finally:
        latest = client.export_refresh_credential()
        if latest is not None and latest != saved:
            store.replace(latest.refresh_token, latest.expires_at)
```

For the async client, await network methods, not the export or diagnostics.
A refresh may rotate the secret **during any operation**, even if a later
request fails. Check for changes after each operation, including error
and cancellation paths. Async cancellation waits for a refresh exchange
already in progress to finish within its request timeout. A valid rotation
remains available for export. The cancelled operation does not continue,
apart from required panel cleanup. A lost reply cannot be recovered this
way. Serialize updates and replace both fields atomically. If the response
omits or repeats a refresh token, its previous known deadline cannot be
extended. A new token without a lifetime has an unknown deadline (`None`).
A missing export on a fresh client after a transient failure is not a
reason to erase the saved record. Recheck the expected account and device
before using a restored login. MQTT still needs separate broker credentials.

- Deadlines are UTC Unix seconds. `TokenBundle.refresh_token_expires_in`
  reports the optional server lifetime in seconds, not a restart timer.
  The SDK uses `.issued` when supplied, otherwise receipt time. It respects
  the earlier of `expires_in` and `.expires` for access; if both are absent
  it retains the one-hour default. A running client also checks elapsed
  monotonic time. No background task is created.
- An access token with at most 30 seconds left triggers renewal before a
  new transaction. A refresh token with at most 120 seconds left is not
  submitted, including on a 401 or explicit restore. If renewal is required
  but unavailable, no panel Open is sent. An already opened session still
  needs its normal Close. If renewal returns a token still inside the
  access margin, the SDK keeps any rotation but stops the request with
  `ArmMERequestError` rather than looping.
- `client.auth_diagnostics` reports the last successful `last_grant_type`
  (`password` or `refresh_token`), `access_expires_at`, `refresh_expires_at`,
  `last_refresh_at`, and counts of successful `password_logins` and
  `refreshes` on this client. Unknown timestamps are `None`. Failed attempts
  do not overwrite the last successful snapshot or increment counters.

## Sessions and reads

Use `with client.panel_session(device, panel_code) as (session_id, open_info):`
for a managed panel connection. It yields only after the panel confirms the
open. Pass the session ID to reads for that device inside the block. The helper
attempts to close the connection when leaving the block, even if a read raises.
A rejected or malformed close acknowledgement raises `ArmMERequestError` if the
block otherwise succeeded. If both the block and cleanup fail, the original
error propagates and the SDK logs a warning without the close response body.

Both HTTP clients record an open attempt **before** sending it. An explicit
refusal does not need a close. A confirmed open does, even if an optional
signal reading cannot be parsed. If the open or close is ambiguous, the
client blocks further opens for that device with `PanelSessionError`.
This guard is per client and does not block unrelated devices. Do not
create a fresh client to bypass it; first confirm the previous session
ended or expired. The async client waits for cleanup on cancellation.

For manual lifecycle control, `start_session(device, panel_code)` returns the
same tuple. Call `close_connection(device_id)` in a `finally` block after a
confirmed open. A valid close response returns `OperationResult` with the
reported boolean `succeeded`; a malformed acknowledgement raises
`ArmMERequestError`. Closing a panel connection does not close the HTTP session.

| Method | Result |
| --- | --- |
| `partition_status_all(device_type_id, device_id, panel_code, *, session_id, rep=0)` | `list[PartitionStatus]` or `ApiFailure` |
| `zone_status(device_type_id, device_id, panel_code, partition, *, session_id, rep=0)` | `list[ZoneStatus]` or `ApiFailure` |
| `get_com_status(device_type_id, device_id, panel_code, *, rep=0, session_id)` | `ComStatus`; the panel-code argument is retained for compatibility but is not sent |
| `com_settings_status(device_id, device_type_id, *, session_id, rep=0)` | `list[ComSettingStatus]`; note the argument order |
| `ping_device(device_id)` | `PingResult` |

Use `result.ping_time` for an explicitly reported nonnegative timing on a
successful ping (including a real zero). It returns `None` on failure or
when no measurement was reported. No unit is assumed.
The app uses the ping response’s `Sim` value (`PingResult.sim`) as a ping
time, with -1 on its failure path. It is **not** the active SIM slot. The
legacy parser defaults an absent value to 0; check `succeeded` and do not
infer a route or assume a unit from this field.

An empty list is a list response, not an `ApiFailure`. Use
`map_zone_status_to_names(zones, properties.names.zone_names)` with a list of
zone rows to get `(name, is_active, bypassed)` tuples; missing names fall back
to `Zone 1`, `Zone 2`, and so on. `poll_loop(device, panel_code, partition=1)`
is a logging-oriented helper, not a data-returning loop. It uses
`panel_session()` and does not reopen a connection after an unconfirmed close.

## Snapshots and watching

Both HTTPS clients accept a previously fetched `DeviceCapability` as
`capability=` on `read_snapshot`. The synchronous `watch_panel` accepts
the same keyword. Pass the matching device and capability from discovery.
A panel advertising `PartitionStatus` without `PartitionAllStatus` gets
one single-partition status request for the requested number. The client
checks assignment and known capacity before Open. It does not fetch more
metadata or try a different endpoint after an error. If the bulk flag is
set, neither flag is set, or the argument is omitted, the existing bulk
request is unchanged.

Use `snapshot.partition_statuses` for a mapping keyed by actual partition
numbers on either route. For a single response, `single_partition` holds
the row and the positional `partitions` tuple is empty: a response for 7
never appears at position 1. The response must be an object with valid
status fields. An explicit `Partition` must match the request; an omitted
number is taken from the request. No other partitions are inferred.
This read support does not grant any new command capabilities.

Both HTTP snapshot types expose `selected_partition`, `partition_available`
and `alarm_state`. The requested partition is one-based. An empty or short
list can be a valid response without a row for that partition. In that case
the three properties return `None`, `False` and `AlarmState.UNKNOWN`, respectively.
The other partition rows and the separately read zone and communicator data
are still usable. Both HTTP clients reject an explicitly failed row, or a
`Partition` or `ZoneId` that is not the one-based integer position of the row,
with `ArmMERequestError`. Rows without an ID retain the positional convention.
A sparse list with mismatched IDs fails the read rather than supplying another
zone's activity, faults or bypass state.

For AC diagnostics use `row.ac_fail if row.ac_fail_reported else None`.
The legacy `ac_fail` boolean alone cannot distinguish a clear fault from
an omitted or null `AcFail`. Report presence participates in equality, and
the ArmME MQTT status word always reports the AC bit.

`PanelStateUpdate.available` describes the poll, not the presence of a
specific partition.

- `read_snapshot(device, panel_code, *, partition=1, wifi="off", capability=None, include_zone_assignments=False)` returns a `PanelSnapshot`:
  `device_id`, the selected `partition`, an ordered tuple of `partitions`, an
  ordered tuple of `zones` for that partition, and `communicator` status.
  Like the async client, it exposes `signal_sim1` and `signal_sim2` from
  Open, even when Wi-Fi checks are off. Missing signals are `None`, not zero.
  Changes in these readings can produce a `watch_panel` update. The reads
  share one session and run sequentially, not atomically. A result is
  returned only after a confirmed close. A failed read or unconfirmed close
  does not return a partial snapshot.
- `watch_panel(device, panel_code, *, partition=1, interval=60, max_backoff=300, stop_event=None, capability=None)`
  synchronously yields `PanelStateUpdate` values. On a good sample,
  `update.available` is true and `update.snapshot` holds the snapshot. On
  a status read failure with confirmed cleanup, the first failure emits
  `available=False` with `snapshot=None`. Repeated failures are suppressed;
  the wait doubles after each failure up to `max_backoff` seconds. Recovery
  emits a snapshot even when its values match those from before the failure.
  Successful unchanged samples are suppressed.

Use positive delays with `interval <= max_backoff`. Pass a
`threading.Event` as `stop_event` to wake a waiting watcher and stop it after
any current HTTP work finishes. Authentication errors or an unconfirmed
session open or close propagate and end iteration. If both a status read
and the close fail, the close error stops the watcher rather than allowing a
retry on a possibly open panel session. No panel session is held during the
wait or while the caller processes an update.

These methods do not send alarm-control commands or connect to an MQTT
broker. A short-lived change between HTTPS samples may not be observed.

## Async HTTPS monitoring

Install `pyfskelec[async]` and import `AsyncArmMEClient`, `MonitoringSnapshot`
and `PanelSessionError` from `pyfskelec.async_client`. The base install does
not require aiohttp. See [coordinator polling](home-assistant.md#coordinator-polling)
for a Home Assistant example.

`AsyncArmMEClient(session, *, timeout=20, communicator_interval=0)` borrows
an `aiohttp.ClientSession` without changing its default headers or closing
it. Use one client per account on one event loop. The timeout applies to
each request, not the whole poll. There is no background task or timer.

- Await `login_password(username, password)` or
  [`login_refresh(credential)`](#resuming-an-https-account), then `list_devices()` or
  `get_device_by_id(device_id)`. The async client also supports
  `get_device_capability(device_id)`, `get_device_properties(device_id)`,
  `get_device_realtime_properties(device_id)`
  and `refresh()`. Authentication and panel transactions are serialized.
  Before Open and between panel operations the client checks for enough
  access lifetime to make a request and still renew or Close. It reserves
  the larger of 30 seconds and `2 * (timeout + 1)` seconds (42 seconds at
  the default timeout, allowing for deadline rounding). Account lookups
  keep the 30-second margin. A renewal failure stops the poll even on a
  secondary partition. Close never waits on an additional token grant.
  A GET rejected with HTTP 401 can be retried once after refresh. The
  client never replays a dispatched Open or Close. For these POSTs the
  connection deadline is 90% of the total timeout to distinguish waiting
  for a connection from waiting for a reply. Only a transient failure to
  connect for Close allows further socket attempts, after 1, 2, 4 and 8
  seconds, all within the original timeout. TLS validation failures,
  ambiguous timeouts and HTTP errors do not trigger these retries.
- Await `read_panel(device, panel_code, *, capability, partition, names=None, include_zone_assignments=True, partitions=None, zone_partitions=None, wifi="off")`
  to read assigned alarm states in one guarded session. Use
  `batch.primary.partition_statuses` for observed states by original number.
  By default all assigned partitions are included. Set `partitions=(7,)`
  with `partition=7` to probe only the primary during recovery. This limits
  the returned inventory, alarm rows and zone sources, not the device's
  original grants or roles. On the bulk route the server can still send
  all rows; only selected rows are retained. On the individual route only
  selected partitions are requested. As with partial grants, a narrowed
  view requires positive membership when assignment reporting is supported.
  Supply distinct, granted integers including the primary. A separate
  `zone_partitions` selection must be a subset of `partitions`.
  A failed login during a partition or zone read ends the batch without a
  retry. Zone status and membership default to all reporting partitions.
  To narrow those reads, supply a tuple of distinct, authorized integer
  partition numbers **including the primary**. Invalid selections raise
  `ArmMERequestError` before Open. For example, with primary 7, use
  `zone_partitions=(7,)` for primary zones only, or `(7, 2)` to also read
  partition 2. Reads follow the normal primary-first order, never target
  missing status rows and still respect capability flags. Omitted sources
  have no entries in `extra_zones`, `identified_zones` or `assignments`;
  this is not evidence of exclusion. `include_zone_assignments=False`
  skips membership checks only.
- The result is a `PanelView`, a subclass of `PanelBatch`. Pass verified
  `names` for custom Stay labels. `partition(n)` is `None` if absent or
  unassigned; otherwise it exposes `status`, `alarm_state`, `supported_modes`,
  `stay_profiles` (number, name, nullable active flag) and `active_stay_profiles`
  (sorted numbers, empty for known clear, `None` for incomplete and no positives).
  `supported_modes(device, capability, n)` checks grants, route and capability
  independently of observations. Individual status never advertises disarm;
  arming still requires explicit opt-in. Neither lookup authorizes a command.
- `zone(n, partition=None)` and `zone_membership(n, partition=None)` default
  to the primary. A missing assignment is unknown. With partial access and a
  membership route, only positive links expose activity. `zone_partitions(n)`
  indexes verified IDs and positive links per view, primary first. Without
  assignment support it returns an empty tuple. It rechecks visibility on
  every call. `with_previous_zone_ids(ids)`
  retains only missing IDs with continuing positive links; never reuse IDs
  from another panel or a revoked grant. It does not copy previous readings.
  `can_bypass(partition, zone)` checks target eligibility only: enforce caller
  policy and require a fresh row before invoking a verified command.
- `resolve_panel_metadata(device, properties)` returns a device and labels.
  Inconsistent IDs or serials raise `PanelIdentityError` by default. For
  legacy listings, `verify_id=False` ignores unrelated labels;
  `numeric_fallback=True` permits an unrelated ID only with a blank properties
  serial. Neither bypasses conflicting serials. `capability.matches_device(device)`
  checks the device type. These functions perform no requests.
- `wifi_scan_trace(on_scan)` from `pyfskelec.async_client` is an aiohttp
  trace config for a dedicated session. The zero-argument callback fires when
  scan POST headers are sent, even if a later operation fails. It does not
  fire for a skipped scan. Scheduling and throttling remain with the caller.
- Await `read_snapshot(device, panel_code, *, partition=1, wifi="off", capability=None, include_zone_assignments=False)` with a string
  of ASCII digits, keeping leading zeros. Each poll opens a panel session,
  reads partition status and the selected partition's zones, optionally reads
  communicator status, then confirms the close. The returned
  `MonitoringSnapshot` contains `device_id`, `partition`, `partitions`,
  `zones`, `signal_sim1` and `signal_sim2` from the open response,
  `communicator`, and `communicator_cached`. Equality ignores the cache flag.
- A positive `communicator_interval` reuses successful communicator readings
  per device for that many seconds. Zero fetches them on every poll.
  A failed or malformed communicator read returns `communicator=None` and
  drops expired data. The next poll tries again. Authentication failures,
  failed partition or zone reads and unconfirmed cleanup fail the poll.
- Cancellation waits for in-flight open and close requests. A confirmed open
  gets one logical Close, even on cancellation or a parsing error.
  If an open or close is uncertain, `PanelSessionError` (a subclass of
  `ArmMERequestError`) blocks further opens for that device on this client.
  Cancellation still propagates. If Open explicitly refuses the request
  while cancellation is pending, the original `asyncio.CancelledError` has
  a `PanelOpenRejectedError` as its `__cause__`. Catch cancellation around
  the SDK call itself, check that cause and re-raise. It applies only to
  the attempted code on that transaction, not a later call or a refused write.
  A confirmed failure to connect for Open likewise preserves a
  `PanelOpenNotSentError` cause. Never infer non-delivery from a
  cancellation or a generic network error alone.
  After awaiting the transaction (including cancellation), call
  `client.panel_session_pending(device.device_id)` to
  check for a remaining guard without network I/O. It also returns true
  during an active session. Do not retry Close. Only replace the client
  after confirming the session has ended; persist any outstanding guard
  across automatic reloads. The SDK tracks it only on the current client.

## Zone membership

Both HTTPS clients can request the selected partition's assignments with
`read_snapshot(device, panel_code, partition=7, capability=capability, include_zone_assignments=True)`.
Use current discovery data for the enabled HTTPS device and its account
scope. With `ZonePartitionStatus` advertised, the SDK checks the partition
before Open and makes at most one extra GET inside the snapshot session.
It does not open another session, request metadata, change a bypass or
retry the assignment. Nothing extra is sent by default.

`snapshot.zone_assignments` is a `ZoneAssignments` or `None`. Its
`partition` and `zone_count` describe the requested partition and the
advertised zone range. `included` and `excluded` are immutable sets of
explicit zone numbers. `contains(number)` returns:

- `True` for an explicit member, `False` for an explicit exclusion.
- `None` if a sparse reply omitted this number.
- `False` for every valid number on an explicit empty-partition marker
  (the single `Zone: -1` row, with both sets empty).

Numbers outside 1 through `zone_count` raise `ValueError`. Never compact
`snapshot.zones`: status for zone 64 remains at index 63 regardless of
membership. A zone can belong to multiple partitions.

An unrequested, unsupported or unavailable lookup leaves the field
`None`, as do bare empty lists, invalid flags, duplicates, conflicting
targets and invalid numbers. Do not treat this as an empty partition.
Normal status is still returned. Authentication rejection (HTTP 401),
cancellation and unconfirmed Close are not optional failures.

## Snapshot health

Both HTTPS clients return `snapshot.health` (`PanelHealth`) from the existing
Open and communicator responses. There is no additional session or query.
`serial_ready`, `wireless_enabled` (peripheral radio, **not Wi-Fi**), and
`always_available_enabled` reflect explicit Open flags. `serial_state` is
a raw integer code, not a decoded connection state. An omitted value is
`None`. These fields do not grant permissions or change session handling.

`communicator_ac_failure` is independent of partition AC flags. It is
`None` if the report or flag is missing. The async communicator cache
applies to this field too. On the underlying `ComStatus`, check
`ac_fail_reported` before reading the legacy boolean `ac_fail`.

## Optional Wi-Fi diagnostics

Both HTTPS clients accept `read_snapshot(device, panel_code, wifi="status")`.
The default, `"off"`, adds no requests. `"status"` checks communicator
setting 4 and, only when Wi-Fi is available and enabled, router association
and the Wi-Fi link to the service. These read-only POSTs use the current
session without a panel code, redirects, retries or a separate Open.
Status mode does not request IP addresses, network names or scans.

| `wifi` | Connection checks | LAN addresses | Configured network scan |
| --- | --- | --- | --- |
| `"off"` (default) | No | No | No |
| `"status"` | Yes | No | No |
| `"network"` | Yes | Yes | No |
| `"signal"` | Yes | No | Yes |
| `"full"` | Yes | Yes | Yes |

`snapshot.wifi` is a `WifiDiagnostics` value or `None` if unsupported by the
reply. It holds `available`, `enabled`, `router_connected`, `server_connected`
and `signal_bars`. HTTPS reports connectivity, not which radio carries
traffic. An unconfirmed link is `None`, not proof of a disconnect or cellular
fallback. SIM signal levels, the numeric Network property and
`snapshot.sigfox_enabled` do not identify the route either. The optional
Sigfox flag comes from Open.

**Migration:** `WifiDiagnostics.active_path` was removed. To check the
Wi-Fi server link, replace `wifi.active_path == "wifi"` with
`wifi.server_connected is True` after checking that `wifi` is not `None`.
For an explicit route indication, only ArmME MQTT provides
`MqttCommunicatorStatus.active_path`.

`snapshot.wifi_report` is a `WifiReport` of three independent `WifiOutcome`
values: `status` (association and server link), `network` (LAN details),
and `signal` (configured network scan). Steps that were not attempted
return `not_requested`. For example, a signal lookup can succeed even when
`status` is `server_unconfirmed`. Status `ok` requires positive router
and server confirmations. Negative replies do not prove a disconnect.
`unsupported` and `disabled` require explicit settings. Only setting 4
accepts binary 0/1 flags in addition to booleans; ambiguous rows never
authorize a scan. A malformed reply, service failure or timeout returns
`invalid_response`, `request_failed` or `timeout` for that check. A partial
address set returns `partial`. `network_not_found` requires a scan with no
matching SSID. No error messages, addresses or identifiers are included
in the report. Authentication failures and unconfirmed session closure
still raise instead of returning the snapshot.

For the communicator’s **local Wi-Fi address**, not the phone’s or the
public internet address, request `wifi="network"`. Use `await` with the async
client:

```python
sample = client.read_snapshot(device, panel_code, wifi="network")
if sample.wifi is not None:
    local_ip = sample.wifi.local_ip
    gateway_ip = sample.wifi.gateway_ip
    netmask = sample.wifi.netmask
```

Only `"network"` and `"full"` request `Wifi/GetConnectionInfo`, once after
a confirmed server link. Each field is a dotted IPv4 string or `None`.
A failed, refused or mismatched reply does not clear a confirmed link.
Addresses are excluded from object representations, but **explicit access
and serialization such as `dataclasses.asdict` can expose them**. Redact
them before sharing diagnostics. These addresses are not evidence of a
cellular route and do not imply a local control API.

Use `wifi="signal"` or `wifi="full"` sparingly: after association this also reads the
configured network and requests a scan. The first matching positive level
is capped at four bars, not converted to dBm or percent. Missing matches
give `None`. Neither network names nor scan lists are part of the snapshot.
The caller schedules these reads **per snapshot**; `communicator_interval`
only caches ComStatus. For example, request status every five minutes and
signal every fifteen, on just one partition. Leave Wi-Fi off for recovery.
Missing optional telemetry does not invalidate alarm data. Authentication
and session cleanup failures still propagate.

## Verified HTTPS controls

Both `ArmMEClient` and `AsyncArmMEClient` offer these methods. Await them on
the async client. **These can change the state of a real alarm.** Pass an
enabled REST device from discovery and an ASCII digit string for the code.
Keep leading zeros. Neither method uses MQTT.

- `set_partition_mode(device, panel_code, *, mode, partition=1, stay_id=1, allow_single_stay=False, allow_single_arm=False)`
  returns the confirmed `PartitionStatus`. Use `"away"`, `"stay"`, `"sleep"` or
  `"disarm"`. Only stay accepts a non-default profile. There is no automatic
  disarm, reset or bypass to make an arm request succeed.
- `set_zone_bypass_verified(device, panel_code, *, zone, bypass, partition=1)`
  returns the confirmed `ZoneStatus`. Use `True` to bypass one zone or
  `False` to remove its bypass. This is not a toggle.

Both **async** methods also accept `approve_target=None`. Pass a synchronous
`Callable[[ControlTarget], bool]` for a fresh account check before Open.
The SDK fetches capabilities once, resolves one matching device from the
listing and verifies its properties under the same lock as the command.
A missing, ambiguous or changed identity raises `PanelIdentityError`.
The callback sees a detached `ControlTarget` (import from `pyfskelec`) with
`device`, `capability` and `names`. Check the application's bound identity,
labels and local policy here. Do not block or re-enter the client. Only
literal `True` allows processing to continue; rejection raises
`CommandRejectedError`, and callback exceptions propagate before Open.
Approval cannot override the current grant or command checks. Neither
approval nor capabilities are cached for later commands. Omitting the
callback retains the supplied device's grants without an additional
listing or properties request.

Each call fetches current capabilities, checks the operation, status support
and one-based bounds, then opens a panel session.
`DeviceSummary.has_partition_access(partition)` checks the account's scope:
an omitted, null or empty access list imposes no partition filter, and
`Partition: -1` in the list covers all partitions. Otherwise the requested
number must be listed. The marker is **not** a command target. Always pass
a positive partition within the advertised count. The SDK preserves roles;
the panel still decides whether the account and code are authorized.

Before offering controls, consumers can import `control_blocked_reason(device,
capability, partition)` and `bypass_blocked_reason(capability)` from `pyfskelec`.
They return a non-sensitive reason string or `None`. The latter only checks
zone capabilities: check the former too. This does not replace live status
or the verified write checks. `valid_panel_code(code)` checks ASCII digit
format, **not** authorization.

Status lists are interpreted
in panel order, starting at 1. The client reads the target first and skips
the write if the requested state is already confirmed. Arming is refused
during an alarm, exit delay or required reset, or to change from a different
armed state. Partition checks require explicit status for advertised stay
profiles and sleep mode. Disarm also requires an explicit stay 1 flag.

After one command POST, a positive acknowledgement **is not proof of state**.
The default bulk and bypass routes check the target immediately and, if
still pending, up to twice more at one-second intervals. A longer exit
delay may outlast these checks.
Only a matching status and confirmed session close result in a return value.
The existing synchronous low-level actions still return acknowledgements,
not verified state. Avoid HTTP middleware that retries POST requests.

### Opt-in Stay 1 with single-partition status

For an explicit user request only, pass `mode="stay", stay_id=1,
allow_single_stay=True`. The opt-in is invalid with other modes or
profiles. It permits a single-object verification route when fresh
capabilities advertise `PartitionStatus` without `PartitionAllStatus`,
**both** `StayArm` and at least one `StayArms` profile, and the target
passes the normal device and access checks. A count alone is not
authorization. Bulk remains preferred and there is no fallback on error.

The client reads the requested partition before and after the command.
An explicit partition number must match. It requires explicit
`AwayArmed`, `Alarmed`, `StayArmed1`, all other advertised modes and
`ExitDelay`, with `NotReadyStatus`, `ArmFail` and `ResetRequired` explicitly
clear. It writes only for a known disarmed, ready state. An unambiguous
Stay 1 already in effect requires no write. It never sends a disarm or
bypass, retries a rejected status request with the code, or repeats the
command to obtain confirmation.

After one acknowledged write the client reads immediately and makes at
most four further reads, waiting five seconds after an exit-delay report
and one second otherwise. These are wait intervals, not a total network
timeout. Stay 1 during an exit delay is **not** confirmation. A missing,
inconsistent or persistently pending result is unconfirmed. The single
route is based on Android 5.2.9 behavior and synthetic tests, not a live
hardware trial.

### Command errors

- `PanelOpenNotSentError` (an `ArmMERequestError` subclass) means the
  client did not send Open. For Open itself, the synchronous client recognizes
  only Requests' `ConnectTimeout`; the async client recognizes aiohttp connector
  and connection-timeout errors. The async client also reports transport failures
  during token renewal or capability lookup **before** a snapshot or verified
  control opens a session. This does not apply to standalone metadata calls or
  failures inside an open session. A later scheduled read is safe. Do not
  automatically retry the user's command.
- `PanelOpenRejectedError` (a `CommandRejectedError` subclass, importable from
  `pyfskelec`) indicates an explicit negative Open acknowledgement during a
  snapshot or verified control. No action was sent. Check the panel code and
  access before trying again; a refusal alone does not prove the code is wrong.
- `CommandRejectedError` indicates a failed precondition or an explicit
  rejection. `CommandUnconfirmedError` means the write may have taken effect:
  check current status before deciding what to do. **Do not replay the command.**
- `PanelSessionError` means the session may still be open. This blocks further
  opens on that client for the device. These exceptions derive from
  `ArmMERequestError` and are exported from `pyfskelec`.
- Cancellation of an async command waits for a dispatched POST and session
  cleanup. It does not roll back the action. Reconcile state on the next
  safe read. Use one async client for polling and controls. Serialize any
  other access, including low-level sync calls, in the application.

Command payloads and read-back behavior have been checked against synthetic
HTTP responses, not by sending commands to a live alarm.

## MQTT status feeds

Install `pyfskelec[mqtt]` and import from `pyfskelec.mqtt`. The base package
does not depend on Paho MQTT. All three watchers are synchronous: keep consuming
updates in a worker thread, not on an event loop. Use `contextlib.closing`
on early exit or set a `threading.Event` passed as `stop_event`.

### MQTT failure categories

Catch `MqttRequestError` (a subclass of `ArmMERequestError`) for watcher
failures. Use `exc.failure_reason`, a `MqttFailureReason` string enum, rather
than comparing English messages. Both types are exported by `pyfskelec`
and `pyfskelec.mqtt`. Existing exception messages are unchanged.

- Setup and broker: `client_setup`, `connection_failed`, `connection_refused`,
  `subscription_failed`, `subscription_refused`.
- Requests and startup: `request_failed`, `early_disconnect`, `initial_timeout`.
  `ArmMEMqttInitialTimeout` still carries the startup summary.
- Responses: `invalid_packet`, `invalid_response` (panel connection),
  `invalid_state`, `unexpected_state` (provisioned feed target mismatch),
  `panel_refused_or_closed`, `renewal_timeout`.
- Callbacks: `progress_callback`, `subscription_callback`, `diagnostic_callback`.

These are not retry instructions. Invalid arguments still raise `ValueError`;
ordinary network loss after startup still yields one unavailable update.
Only an actual `MqttConnectionRefusedError` carries a broker refusal reason.

### MQTT broker refusals

All three watchers raise `MqttConnectionRefusedError` when the broker
refuses CONNECT. Catch it before `MqttRequestError`, its parent. The
message stays `MQTT broker rejected the connection` for existing callers.
Use `exc.reason` (a `MqttRefusalReason` string enum) instead of parsing text.
Both types are available from `pyfskelec` and `pyfskelec.mqtt`.

| `exc.connack_code` (MQTT 3.1.1) | `exc.reason.value` | What the broker reported |
| --- | --- | --- |
| 1 | `unsupported_protocol` | MQTT version rejected |
| 2 | `invalid_client_id` | Client identifier rejected |
| 3 | `server_unavailable` | Broker unavailable |
| 4 | `bad_credentials` | Username or password rejected |
| 5 | `not_authorized` | Connection not allowed; not necessarily a bad password |
| `None` | `unknown` | Unrecognized refusal; no broker text exposed |

Only `server_unavailable` sets `exc.is_transient`. This is a hint for
caller-managed backoff, **not** an automatic retry. A refused connection
ends the stream even with `reconnect_delay` set. It sends no subscription,
panel code or other publication. Transport errors, subscription denials
and panel refusals remain separate failures.

ArmME uses the account email and password on each new MQTT connection,
not the HTTPS access or refresh token. A broker refusal is not an
`ArmMEAuthError`. Do not clear an HTTPS session, repeat a password login,
or retry a panel code because of it.

### ArmME MQTT

`watch_armme_panel(device, *, email, password, panel_code, timeout=15, reconnect_delay=None, stop_event=None, include_sim_suffix=False, partitions=None, on_progress=None, on_diagnostic=None, diagnostic_topics=None)`
yields `ArmMEMqttUpdate` objects. Use a `DeviceSummary` from authenticated
discovery. The device must be enabled and `device.is_rest is False`. A missing,
null or non-boolean `IsRest` becomes `None`, not permission to try MQTT. The
public helper `armme_mqtt_serial(device)` returns the canonical decimal
topic serial for eligible devices and `None` otherwise. The
watcher rejects ineligible devices before connecting and never changes a
device's transport. See the [example](getting-started.md#watch-an-armme-mqtt-panel).

- **Account identity.** Use
  `resolve_armme_mqtt_device(devices, device_id, serial, *, alongside_https=False)`
  with the complete authenticated inventory and the original serial, including
  leading zeros. It returns a single eligible device or `None` for a changed
  identity, duplicate ID, missing device or ambiguous broker address. Even a
  disabled or differently routed device can share the same numeric serial.
  This is a local check, not a discovery request or permission to connect.
- **Optional partition scope.** In panel mode, pass `partitions="assigned"`
  for the device's account grants or e.g. `partitions=(2, 4)` for a narrower
  selection. Require distinct granted integers (1–65535). Invalid scopes,
  including an empty tuple or a scope without a panel code, fail before
  connecting. The default `None` preserves the raw feed **without** filtering.
  Freeze grants at watcher creation (first iteration); stop and recreate
  the watcher on account or permission changes.
- Scoped native feeds wait for visible panel state within the original
  post-connect timeout, not a new timeout per filtered message. Hidden
  changes alone never yield updates. Valid panel replies still count toward
  session progress even if no state is delivered. Panel zone indices cannot
  be assigned to partitions, so scoped feeds omit them except in native
  `"assigned"` mode with panel-wide access (empty grants or a -1 grant).
  Communicator readings are independent of panel zones.
- **Connection.** MQTT 3.1.1 over `wss://ingress.srnservices.net:8084/mqtt`
  uses certificate and hostname verification, a fresh client ID, clean
  session, 60-second keepalive, and the account email and password. Topics
  use the decimal communicator serial without leading zeros, not the HTTP
  device ID. The client subscribes at QoS 0 to the exact `Status` and `Info`
  topics under `Dev/ArmMe/v1/Out/{serial}/`, plus `Panel` in panel mode.
  The optional diagnostic callback adds only the selected exact topics
  under the same prefix; it never subscribes to a wildcard or `Command`.
- **Requests.** After all subscriptions are acknowledged, a panel code
  (string of digits, preserving leading zeros) opens a panel session
  (`CON`) and requests panel status (`PST`). Both modes request communicator
  information (`Info`). These requests use `Dev/ArmMe/v1/In/{serial}/` at
  QoS 2 without retention. In panel mode, `CON` resends the code every
  170 seconds to renew the session. With `panel_code=None`, no panel topic
  is subscribed to or published on. Neither mode sends alarm-control or
  configuration commands. Closing the watcher disconnects the MQTT client.
- **State.** `update.snapshot` is an `ArmMEMqttSnapshot` of values reported
  on this connection. Panel mode waits for at least one partition or zone
  row; a connection acknowledgement or communicator data alone is not
  sufficient. Communicator-only mode waits for a recognized communicator
  value. Retained, malformed and unchanged state messages are ignored.
  Both ArmME watchers isolate each delivered snapshot from the internal
  state, including nested dictionaries. This is a stream of changes, not
  a complete inventory or an event log.
- **Startup deadline.** The first state from `watch_armme_panel` on each
  connection includes `update.initial_deadline`: the SDK's original
  `time.monotonic()` deadline set when the transport connects, before
  CONNACK and SUBACK. The subscription and first eligible state must both
  arrive before that deadline, with or without a partition filter. A late
  SUBACK cannot start requests. If local authorization filters out a state, use
  `update.initial_deadline - time.monotonic()` as the remaining seconds
  (expire immediately if nonpositive). Do not persist this process-local
  value or restart the timer on later messages. Subsequent updates,
  disconnects and `watch_armme_events` have `initial_deadline=None`.
- **Live progress.** Pass `on_progress=callback` to `watch_armme_panel`, or
  set it in the event listener's options. Reports run on the reader thread
  and reset per connection. `panel_replies` counts valid, non-retained Panel
  frames with a positive CON or nonempty partition/zone rows, once per
  frame, even for unchanged state. `panel_request_pending` is true after
  queuing an open or renewal until such a reply; `panel_request_answered`
  describes only that most recent request. Both are false without a panel
  request. A queued renewal immediately reports pending again. A shared
  feed cannot prove that a reply was caused by this client's PIN. Treat
  failures separately; never use these flags as permission to retry.
- **Startup diagnostics.** The first update on each connection includes
  `update.startup` (an `ArmMEMqttStartup`); subsequent updates have
  `startup=None`. If the first state times out, catch
  `pyfskelec.mqtt.ArmMEMqttInitialTimeout` (an `ArmMERequestError`) and
  inspect `exc.startup` instead. No identifiers, payloads or topics are
  included. The summary covers startup only:
  - `connack_accepted` and `suback_accepted` record a successful connection
    and a matching acknowledgement granting all requested subscriptions.
  - `info_request_queued` indicates local acceptance by the MQTT client,
    not confirmation from the broker or communicator.
  - `messages_received` counts message callbacks. `messages_decoded` counts
    callbacks yielding usable snapshots; `messages_diagnostic` counts
    diagnostic reports delivered to the optional callback.
    `messages_ack_only` counts positive panel acknowledgements without
    a usable snapshot. `messages_ignored` counts the rest, including
    changes insufficient for an initial panel snapshot.
  - `messages_retained` and `messages_before_request` count frames marked
    retained and frames seen before the initial requests were queued.
    The same message may be counted in both.
- **Failures.** `timeout` applies separately to the socket connection, the
  first state and each renewal reply. Each renewal has a fresh deadline
  starting when it is queued. Replies at or after that deadline cannot
  confirm the request or authorize another renewal. A rejected connection,
  subscription or panel session, a failed request, or timeout raises
  `ArmMERequestError` and ends the stream without retries. A lost broker
  connection after startup emits `available=False` with `snapshot=None`
  and ends iteration by default. With a positive `reconnect_delay`, the
  watcher waits that many seconds and reconnects with a fresh state cache
  **only** in communicator-only mode or if the latest panel request was
  answered. Losing the connection with a renewal pending ends the stream
  after that one unavailable update, even without an `on_progress` callback.
  A failed startup on reconnect ends iteration. There is no automatic
  HTTPS fallback.

| Snapshot field | Meaning |
| --- | --- |
| `device_id` | The selected device's HTTP ID |
| `partitions` | `PST` rows keyed by reported `IND`. Each `MqttPartitionStatus` includes the raw `status` word (`STA`), arm modes, alarm flags, readiness, `arm_failed`, `ac_fail` and `battery_failure`. |
| `zones` | `ZST` rows keyed by reported `IND`, not positions within an HTTPS partition. Each `MqttZoneStatus` includes `status`, activity, alarm, bypass flags, `battery_low`, tamper and supervision fault. |
| `communicator` | `MqttCommunicatorStatus`: raw voltage and signal values, carrier, link, Wi-Fi and serial state, firmware version and indexed inputs, outputs and communicator zones. These zones are separate from panel zones. Missing values remain unknown. |

The communicator reports `gsm_carrier` (`GNW`), `gsm_carrier_mode` (`GCM`),
`gsm_signal_strength` (`GSS`), and `gsm_firmware_version` (`GFW`, separate
from the communicator’s `FWV`). By default `ICC` is discarded. With
`include_sim_suffix=True`, `sim_last_four` contains **only** the last four
digits of an 18–22 digit decimal ICCID. An explicitly invalid value clears
the suffix; an omitted field leaves it unchanged. The suffix is excluded
from repr, not explicit serialization. It is not unique or an active SIM
indicator. The raw
`active_link` (`ALI`) can be older than the latest carrier update.
`active_path` is `"wifi"` only when the latest radio report contains
`ALI=1`, `WIC=true` and `WIS=true` together. A partial or contradictory
radio report clears that indication to `None`, never to a guessed SIM.
Unrelated voltage or zone updates do not clear it. This is the last
observation, not a time-based guarantee. The default subscriptions do
not include Wi-Fi settings. The watcher never requests IP addresses.

Each delta replaces only the reported rows or fields. Do not assume the
indices are contiguous. ArmME interprets the second stay bit as sleep on
some panels, so `additional_stay_armed[2]` and `sleep_armed` can overlap.
Use the panel's supported modes to interpret the flags.

This experimental profile follows the ArmME 5.2.9 Android app (build 1524),
including its connection lifecycle and status decoding. It has been tested
with synthetic messages and a local TLS WebSocket broker, not with a live
ArmME MQTT panel. Broker access and firmware compatibility remain unverified.

### Event listener alongside HTTPS

`watch_armme_events(device, *, email, password, panel_code, on_subscribed, timeout=15, stop_event=None, on_diagnostic=None, diagnostic_topics=None, options=None)`
defaults to the same secure broker, exact topics and read-only requests as above
for a **separately authorized** connection alongside HTTPS. It accepts only
an enabled HTTPS device explicitly marked `IsRest=true`. Check
`armme_mqtt_serial(device, alongside_https=True)` or use
`resolve_armme_mqtt_device(devices, device_id, serial, alongside_https=True)`
to check eligibility **and** inventory uniqueness. Keep the original device
and HTTPS state source; do not change the advertised route.

- `on_subscribed(startup)` runs once on the reader thread after every topic
  was accepted and the initial requests were queued. It signals subscription,
  **not** state, delivery, panel access or PIN acceptance. Keep callbacks short.
- There is **no deadline for a first event** after that point. The normal
  connection and subscription deadlines still apply. A SUBACK at or after
  the startup deadline cannot trigger requests or `on_subscribed`. A silent
  connection yields nothing. Set `stop_event` to interrupt a blocked reader. Recheck
  access independently of traffic and filter events to permitted targets.
- Iteration yields `ArmMEMqttUpdate` for changes, including communicator
  reports before any panel data. A disconnect after subscription yields
  one unavailable update, even if no state arrived. There is no reconnect.
- Use `panel_code=None` for communicator events without a PIN. Supplying a
  code separately opens a panel session. Until a panel response arrives the
  initial PIN is never repeated. After confirmation, renewals still require
  a timely reply or the reader stops. A radio report or passive diagnostic
  cannot authorize a renewal.

Pass `options=ArmMEMqttEventOptions(...)` to change the event listener only:

- `on_progress=callback` receives immutable, cumulative `ArmMEMqttStartup`
  reports on the reader thread as broker acknowledgements, request queues
  and message counts change. Keep it short. The first update's `startup`
  remains a snapshot. `panel_request_queued`, `info_request_queued` and
  `settings_request_queued` mean **queued locally**, not delivered.
- `panel_acknowledgements` counts observed valid positive Panel CON replies,
  even without a state change. These reports are shared by communicator,
  not correlated with this client's PIN. They do not yield a state update.
  A frame containing both a CON and a change counts once as decoded;
  `messages_ack_only` counts acknowledgements with no new snapshot.
  `messages_ignored` excludes both kinds of acknowledgement and recognized
  diagnostic reports. It includes duplicates, retained and unselected frames.
- `partitions="assigned"` or an explicit tuple applies the same optional
  account filter as the native watcher. Scoped events always omit panel
  zones, which cannot be mapped to HTTPS partitions. They still start on
  subscription, not first state. An unfiltered listener remains the default.
- `wildcard="+"` or `wildcard="#"` requests a single one-level or multi-level
  filter under this serial's output path. This can receive more traffic,
  including Panel traffic in communicator mode. Only exact, selected names
  can reach the decoder. Other messages affect counts only. Default `None`
  requests exact topics. There is no automatic fallback after refusal.
- `request_settings=True` queues one read-only Settings request after Info
  on startup. It requires an `on_diagnostic` callback with Settings included.
  The default is passive. Neither option changes native state monitoring.

### Optional ArmME diagnostic topics

Set `on_diagnostic` to a synchronous callback to subscribe to four extra
topics or use `diagnostic_topics` with the callback to select a nonempty
tuple of unique names below (case sensitive). No other subscriptions,
requests or credentials change. A refusal of **any** requested topic
fails the whole subscription, before publishing a panel code or Info
request. Select fewer topics explicitly if the broker restricts access.

The callback receives an immutable `ArmMEMqttDiagnostic` per recognized
live diagnostic message, not a cumulative state. Its `topic` is the
short label, never the broker path. Only these fields are projected:

- `Settings`: `settings` holds a `MqttCommunicatorSettings` with optional
  booleans for the panel account-code reporting flag (not the code),
  power-up, RF auto-test and dial-tone suppression; integers for the
  auto-test timer, AC fail/restore and low-battery delays, serial format
  and serial/contact no-comms timers (units not assumed); and counts of
  zone, input and output rows. Missing values are `None`, not zero.
- `Wifi`: `sections` identifies the reported `SET`, `INF` and `NSD` objects.
  `network_count` is the length of a reported `NSD.NTS` list, if present.
  The SDK does not expose SSIDs, passwords, addresses or individual networks.
- `Request`: receipt of a JSON object only. It is not proof that a command
  succeeded or that the panel is online.
- `WTT`: `sections` identifies the reported `SET`, `RED`, `LEA`, `DEL`,
  `LAC`, `DST`, `RST` or `CMD` objects. No command contents, device IDs or
  inferred alarm events. No interpretation of unverified values.

Both ArmME 5.2.9 Android message handlers distinguish these routes.
This is static client evidence plus synthetic message replay, not proof
that a particular broker allows these subscriptions or sends messages
without an explicit request. No Wi-Fi scan is sent. Only the explicit
event option above adds a settings read.

Retained, premature and unrelated messages are filtered out. A callback
can run before the first snapshot or for repeated identical messages.
It runs on the thread iterating the watcher; keep it short. A callback
exception stops the stream with a generic `ArmMERequestError`. Diagnostics
do not count as initial state, panel replies or renewal acknowledgements.
For state monitoring the initial timeout still applies even if diagnostics arrive.

### Separately provisioned feed

- `MqttBroker(host, *, port=8883, username=None, password=None, client_id="", tls_context=None)`
  uses certificate and hostname verification. The default uses trusted
  system CAs; a verifying `ssl.SSLContext` can configure a private CA or
  a client certificate. Supply only credentials and a client ID provisioned
  for this broker. An empty client ID asks the broker to assign one.
- `watch_mqtt_panel(broker, topics, decode, *, device_id, partition=1, timeout=10, accept_retained=False, stop_event=None)`
  connects using MQTT 3.1.1 and subscribes at QoS 1 to exact topic names
  (no wildcards). It never publishes, discovers brokers, logs into ArmME,
  requests initial state from a panel, or switches transports automatically.
- `decode(topic, payload)` is supplied by the caller. It translates the
  feed to a complete `PanelSnapshot` for the specified device and partition
  or returns `None` for irrelevant or incomplete messages. Do not construct
  a snapshot from a delta until its baseline is known. An invalid or
  misrouted snapshot ends iteration with `ArmMERequestError`.

A snapshot is emitted only after the broker acknowledges all requested
topics. Unchanged states are suppressed. The timeout applies to the socket
connect and, separately, to waiting for the first complete state. Rejected
connections or subscriptions, a timeout, and disconnect before the initial
state raise `ArmMERequestError`. A later disconnect emits one unavailable
update and ends iteration. Handle retries or fall back to the HTTPS watcher
in the caller.

Retained messages are ignored by default. Only accept them if the
deployment defines how to handle stale data. A broker connection or
retained snapshot is not proof that a panel is online, and MQTT status
updates are not a guaranteed alarm event history.

## Status models

Use the snake-case attributes on the returned dataclasses. If you already
have a JSON object, use the model's `from_json()` method. Examples below use
synthetic input and do not make HTTP requests.

### DeviceRealtimeProperties

After logging in, call `get_device_realtime_properties(device_id)` for
communicator readings. Unlike partition and zone reads, this does not need
a panel code or a connection opened with `start_session()`. Use
`get_device_properties()` instead for configured names and other metadata.

- `ss1` and `ss2` are finite JSON numbers returned as floats without unit conversion.
- `serial_protocol` and `version_number` are strings. `serial_state` is the reported integer; the SDK does not interpret it.
- `serial_ready`, `always_available_enabled`, `sigfox_enabled`, and `wireless_enabled` are booleans.

Omitted or null fields are `None`, distinct from `False` and zero. A response
must contain at least one recognized field. A failed or malformed response
raises `ArmMERequestError` when read through the client.

```python
from pyfskelec import DeviceRealtimeProperties

link = DeviceRealtimeProperties.from_json(
    {"SS1": 12.5, "SerialReady": False, "VersionNumber": "example-version"}
)
assert link.ss1 == 12.5
assert link.serial_ready is False
assert link.ss2 is None
```

### PartitionStatus

`away_armed` and `alarmed` are required. The legacy `ac_fail` and
`stay_armed1` fields default to `False` when omitted. The other reported stay
modes appear in `additional_stay_armed`, keyed by integer mode numbers
starting at 2. A missing key was not returned; a reported `null` is `None`.

The optional flags are `sleep_armed`, `not_ready_status`, `panic_alarmed`,
`silent_alarmed`, `burglar_alarmed`, `medical_alarmed`, `other_alarmed`,
`battery_failure` (`BattFail`), `arm_failed` (`ArmFail`), `reset_required`
(`ResetRequired`) and `exit_delay` (`ExitDelay`, a flag, not a countdown).
For each of these, omitted or `null` means unknown (`None`), not `False`.

```python
from pyfskelec import PartitionStatus

partition = PartitionStatus.from_json(
    {"AwayArmed": False, "Alarmed": False, "StayArmed2": False, "SleepArmed": True}
)
assert partition.sleep_armed is True
assert partition.additional_stay_armed[2] is False
assert partition.additional_stay_armed.get(3) is None
```

### Alarm state

Import `AlarmState` from `pyfskelec`. On HTTPS and ArmME MQTT partitions,
`status.alarm_state` returns one of these string enum values:

- `TRIGGERED` for an active alarm, including specific alarm flags. Alarms
  take precedence over arming and mode flags.
- `ARMING` during exit delay, or `ARM_FAILED` after an unsuccessful attempt.
- `ARMED_AWAY`, `ARMED_STAY` or `ARMED_SLEEP` for one unambiguous mode.
  `active_stay_profiles` is a frozen set of reported profile numbers.
- `DISARMED` only with explicit off readings for the required modes.
- `UNKNOWN` for conflicting modes, a failure that conflicts with an active
  mode or exit delay, or insufficient evidence to confirm disarming.
  For example, the MQTT bit shared by Stay 2 and Sleep is ambiguous. The
  raw flags remain available.

Use `status.alarm_state_for(capability)` when you have the device capabilities.
This also checks for omitted advertised stay profiles and allows a missing
sleep flag when sleep is not advertised. Without capabilities the SDK cannot
infer unreported higher profiles; it requires at least explicit Stay 1 and
Sleep flags to confirm disarming and checks for gaps in reported profiles.
The legacy `stay_armed1` boolean still defaults to false. Use
`stay_armed1_reported` to distinguish an omitted value from explicit false.
That distinction affects equality so an unchanged-value filter will notice
when a previously unknown state becomes known.

```python
from pyfskelec import AlarmState, PartitionStatus

status = PartitionStatus.from_json(
    {"AwayArmed": False, "Alarmed": False, "StayArmed1": False, "StayArmed2": True}
)
assert status.alarm_state is AlarmState.ARMED_STAY
assert status.active_stay_profiles == {2}
```

### ZoneStatus

`is_active` and `bypassed` are required and keep their existing meanings.
`alarmed`, `tamper`, `armed`, `supervision`, `supervision_fault`,
`auto_bypassed`, `manual_bypassed` and `battery_low` (`BattLow`) are optional
flags. `status` is the
reported integer code, or `None` if absent or null; the SDK does not interpret
the code. As with partitions, boolean flags accept JSON booleans and the
legacy integer values `0` and `1`, not strings.

```python
from pyfskelec import ZoneStatus

zone = ZoneStatus.from_json(
    {"IsActive": False, "Bypassed": False, "SupervisionFault": False, "Status": 0}
)
assert zone.supervision_fault is False
assert zone.tamper is None
assert zone.status == 0
```

### ComStatus

`ac_fail` is a boolean; `inputs` and `outputs` are ordered lists of booleans.
Omitted or null values retain the legacy defaults of `False` or empty lists.
Strings, integer flags, and non-boolean array elements are rejected.
`system_voltage` is left in the reported representation (text, a number, or
`None`), and `version_number` is optional.

```python
from pyfskelec import ComStatus

comm = ComStatus.from_json(
    {"AcFail": False, "Inputs": [True, False], "SystemVoltage": 12.7}
)
assert comm.inputs == [True, False]
assert comm.outputs == []
assert comm.system_voltage == 12.7
```

## Errors

- Catch `ArmMERefreshError` before its parent `ArmMEAuthError`. Its `reason`
  is `missing`, `expired` (including the safety margin), or `rejected`
  (explicit `invalid_grant`). A new login is needed, not necessarily a
  different password. Transient token request failures are not refusals.
- `ArmMEAuthError` means authentication is required or the token endpoint
  explicitly rejected credentials (`invalid_grant`). Ask for credentials again
  when they were rejected, not on every API error.
- `ArmMERequestError` covers failed authentication requests that do not indicate
  credential rejection, unconfirmed session opens, and malformed panel status
  responses. The panel status error messages omit response contents and
  full request paths.
- `ApiFailure` is a returned model, not an exception. Check for it before using
  partition or zone rows as state; it can expose a vendor error code.
- Direct model parsing can raise `ValueError` on an invalid field. Some
  lower-level or non-panel client calls can also propagate
  `requests.RequestException`.

HTTP debug logging is separate from SDK error handling and can still expose
request paths and account or panel data. Do not enable it when sharing logs
from a real account.
