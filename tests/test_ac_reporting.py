"""Missing mains power readings must not clear a reported fault."""

from __future__ import annotations

import pytest

from pyfskelec import PartitionStatus
from pyfskelec._armme_mqtt import ArmMEFeed


@pytest.mark.parametrize("clear", [False, 0])
def test_ac_report_presence_changes_equality(clear: bool | int) -> None:
    """Distinguish an omitted AC fault flag from an explicit restoration."""
    payload = {"AwayArmed": False, "Alarmed": False}
    active = PartitionStatus.from_json({**payload, "AcFail": True})
    omitted = PartitionStatus.from_json(payload)
    missing = PartitionStatus.from_json({**payload, "AcFail": None})
    restored = PartitionStatus.from_json({**payload, "AcFail": clear})
    assert active.ac_fail_reported and active.ac_fail
    assert not omitted.ac_fail_reported and not omitted.ac_fail
    assert missing == omitted
    assert restored.ac_fail_reported and not restored.ac_fail
    assert restored != omitted


def test_mqtt_reports_clear_ac_bit() -> None:
    """Treat a clear MQTT AC bit as a reported false value."""
    feed = ArmMEFeed(42, "123", panel=True)
    snapshot = feed.decode("Dev/ArmMe/v1/Out/123/Panel", b'{"PST":[{"IND":1,"STA":0}]}')
    assert snapshot is not None
    assert snapshot.partitions[1].ac_fail_reported
    assert not snapshot.partitions[1].ac_fail
