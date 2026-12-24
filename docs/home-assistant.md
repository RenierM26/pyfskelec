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

    async def async_update_data():
        return await client.read_snapshot(device, panel_code, partition=1)

    return properties, async_update_data
```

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
- Map rejected credentials (`ArmMEAuthError`) to `ConfigEntryAuthFailed`.
  Catch `PanelSessionError` **before** `ArmMERequestError`: suspend panel
  access until the previous session is confirmed closed or expired. Do
  not recreate clients on each retry. For ordinary read failures, raise
  `UpdateFailed` and apply backoff in the coordinator's retry policy. Never retry a rejected panel code in a tight loop.
- The async API monitors only. Serialize any separate control path with
  polling using a common integration lock. Never reuse a closed session ID.
  On unload, await cancellation and cleanup before discarding the client.

See the [async API reference](api-reference.md#async-https-monitoring) for
timeouts, token refresh and recovery.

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

`PanelOutputStatus` and `ZonePartitionStatus` were not advertised by the
tested panel and are not exposed by the library. Before adding those reads,
verify support and response shapes using redacted fixtures from panels that
advertise them. Remove account details, session IDs, device identifiers,
and panel codes before sharing a fixture.
