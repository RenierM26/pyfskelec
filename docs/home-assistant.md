# Home Assistant compatibility

[Project home](../README.md) · [Getting started](getting-started.md) · [API reference](api-reference.md)

[FSK ArmME](https://github.com/RenierM26/fsk_armme) is the Home Assistant
integration that uses `pyfskelec`. Home Assistant installs the version
specified in the integration's `manifest.json`. Merging an SDK pull request
does not update Home Assistant: the SDK must first be released, then the
integration must update its requirement and ship an integration release.

## Coordinator polling

For a REST panel, use the optional `pyfskelec[async]` extra. In a source
checkout, install it with `python -m pip install -e '.[async]'`. The following
shows the SDK calls inside integration setup and a coordinator update, not
a change to the installed integration:

```python
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pyfskelec.async_client import AsyncArmMEClient


async def async_prepare_poll(home_assistant, username, password, device_id, panel_code):
    # Run once during setup, not on each update.
    client = AsyncArmMEClient(
        async_get_clientsession(home_assistant), timeout=10, communicator_interval=300
    )
    await client.login_password(username, password)
    device = await client.get_device_by_id(device_id)
    if device is None or not device.enabled:
        raise ValueError("Configured panel is missing or disabled")
    properties = await client.get_device_properties(device.device_id)
    capability = await client.get_device_capability(device.device_id)

    async def async_update_data():
        return await client.read_snapshot(
            device, panel_code, partition=1, capability=capability
        )

    return properties, async_update_data
```

- Discover partition entities from `snapshot.partition_statuses.items()` so
  single-partition responses keep their actual number. Poll only the
  configured, authorized partitions, not the full advertised capacity.
- Keep one client per account. Home Assistant owns the HTTP session; do
  not close it. Cache discovery and configured names separately from the
  status poll. Do not run `watch_panel()` alongside a `DataUpdateCoordinator`.
- Set `always_update=False` on the coordinator and return the snapshot
  directly. A new session ID or a change in cache provenance won't trigger
  entity writes. This setting does **not** reduce network traffic.
- Choose the communicator interval according to how quickly inputs,
  outputs, voltage and AC changes must be seen. At 30-second polls with a
  300-second interval, ten successful polls starting with an empty cache
  take 41 panel requests instead of 50, excluding authentication and
  discovery. Leave the interval at zero if those signals must be fresh on
  every poll. Partition and zone reads are never cached.
- If `snapshot.communicator is None`, mark only the affected entities
  unavailable. Keep the current partition, zone and SIM readings. Never
  convert missing data to a healthy or disarmed state.
- Catch `PanelOpenNotSentError` before `ArmMERequestError` to distinguish
  failed preparation or connection from an ambiguous Open. Mark data unavailable and
  recheck device identity and capabilities on the next scheduled read. Do
  not queue a command. A cancelled call can carry this same exception as
  its cause. No custom HTTP traces or retry middleware are needed.
- Catch `PanelOpenRejectedError` before `CommandRejectedError` for a refused
  Open during a snapshot or verified control. If the saved code was used,
  suspend automatic attempts and ask the user to check the code and permissions.
  A different one-off code or a refused action is not evidence against the saved code.
  In `except asyncio.CancelledError as exc`, also check
  `isinstance(exc.__cause__, PanelOpenRejectedError)` before re-raising.
  Compare the code used for the attempt to the **current** stored code, since
  reconfiguration can complete while Open is in flight. Preserve an uncertain
  session regardless of any credential change.
- For [optional credential reuse](api-reference.md#resuming-an-https-account),
  an integration can await `client.login_refresh(credential)` on a new client.
  Keep the credential in protected account storage, not in diagnostics or
  entity state. Capture rotations after setup, polls and commands, even on
  failure. Do not replace a client that may still have an open panel session.
  Only `client.auth_diagnostics` is intended for diagnostic output.
- Catch `ArmMERefreshError` before `ArmMEAuthError` if distinguishing a
  required sign-in from a rejected password. Map rejected credentials to
  `ConfigEntryAuthFailed`. Never retry a password on a transport error.
  Catch `PanelSessionError` **before** `ArmMERequestError`: suspend panel
  access until the previous session is confirmed closed or expired. Do
  not recreate clients on each retry. For ordinary read failures, raise
  `UpdateFailed` and apply backoff in the coordinator's retry policy. Never retry a rejected panel code in a tight loop.
- Use the same client for [verified controls](api-reference.md#verified-https-controls)
  and polling. Its lock prevents a poll from opening a session during a
  command. On unload, await cleanup before discarding the client. Never
  retry an uncertain command automatically or reuse a closed session ID.
- Check `snapshot.partition_available` before using `snapshot.selected_partition`.
  If the row is missing, mark only that partition unavailable. With cached
  capabilities, use `snapshot.selected_partition.alarm_state_for(capability)`;
  otherwise use `snapshot.alarm_state`. Map [alarm states](api-reference.md#alarm-state)
  explicitly. Keep `UNKNOWN` unknown and surface `ARM_FAILED` separately,
  never as disarmed. `active_stay_profiles` includes secondary stay modes.
  `exit_delay` is a boolean; it does not supply remaining seconds.

See the [async API reference](api-reference.md#async-https-monitoring) for
timeouts, token refresh and recovery.

## Command handling

Expose only supported operations from `await client.get_device_capability(device.device_id)`.
Handle service calls separately from coordinator updates. For example, after
an explicit user request to arm a supported stay profile:

```python
from pyfskelec import CommandUnconfirmedError


async def async_arm_stay(client, device, panel_code, partition, profile, coordinator):
    try:
        status = await client.set_partition_mode(
            device, panel_code, mode="stay", partition=partition, stay_id=profile
        )
    except CommandUnconfirmedError:
        # The command may have worked. Read state; do not send it again.
        await coordinator.async_request_refresh()
        raise
    await coordinator.async_request_refresh()
    return status
```

A `PanelSessionError` takes precedence over a command result: suspend access
as described above. These examples describe SDK usage; they do not change
the installed integration.

The single-status Stay 1 route is **off by default**. Only pass
`allow_single_stay=True` for an explicit user action when your integration
policy permits Stay 1; enforce read-only and any action restrictions at
the service boundary, not just in the UI. Check the
[required flags and confirmation rules](api-reference.md#opt-in-stay-1-with-single-partition-status).
Use the actual partition number, not an index in the empty bulk tuple.
Treat an unconfirmed result as unknown; never resend a command to check it.

## Existing synchronous integrations

- `ArmMEClient` uses synchronous HTTP. Run its calls off Home Assistant's
  event loop, for example with `async_add_executor_job`.
- Existing state fields such as `PartitionStatus.away_armed`,
  `PartitionStatus.stay_armed1`, `ZoneStatus.is_active`, and `ComStatus.ac_fail`
  remain available. Use an explicit `is None` check for newer optional fields
  before exposing them as known state.
- Treat a returned `ApiFailure` or a failed status read as unavailable, not as
  an all-clear. Malformed status responses raise `ArmMERequestError`; an
  explicit credential rejection raises `ArmMEAuthError`. See the
  [error reference](api-reference.md#errors).
- Test an installed SDK wheel in a separate environment with fixture responses.
  Useful cases include a missing optional flag, an explicit false flag, a
  malformed response, and a rejected connection open. Do not replace the
  installed SDK on a running Home Assistant instance to run these checks.

## Panel and firmware coverage

The status models are based on fields read by the ArmME Android app and tested
with synthetic responses. The realtime-properties shape was also verified
against one panel without opening a panel session. Neither check establishes
support on all panels or firmware versions.

The tested panel did not advertise `PanelOutputStatus` (not exposed)
or `ZonePartitionStatus`. For panels advertising the latter, request
[zone assignments](api-reference.md#zone-membership) during setup or
access refresh, not every poll. Recheck after device or access changes.
Preserve the original zone numbers and any shared memberships. Do not
infer links from matching activity or drop zones on an unknown result.
This optional route is based on the ArmME Android 5.2.9 client and
synthetic replies; device-specific behavior still needs confirmation.
Remove account details, session IDs, device identifiers and panel codes
before sharing a fixture.
