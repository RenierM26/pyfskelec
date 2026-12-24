# Home Assistant compatibility

[Project home](../README.md) · [Getting started](getting-started.md) · [API reference](api-reference.md)

[FSK ArmME](https://github.com/RenierM26/fsk_armme) is the Home Assistant
integration that uses `pyfskelec`. Home Assistant installs the version
specified in the integration's `manifest.json`. Merging an SDK pull request
does not update Home Assistant: the SDK must first be released, then the
integration must update its requirement and ship an integration release.

## For integration maintainers

- The client uses synchronous HTTP. Run its calls off Home Assistant's event
  loop, for example with its `async_add_executor_job` method.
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
