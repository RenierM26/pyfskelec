"""Offline signal timing and opt-in MQTT privacy checks."""

from dataclasses import asdict
import json

import pytest

from pyfskelec import PingResult
from pyfskelec._armme_mqtt import ArmMEFeed


@pytest.mark.parametrize(
    ("payload", "legacy", "timing"),
    [
        ({"Succeeded": True}, 0, None),
        ({"Succeeded": True, "Sim": -1}, -1, None),
        ({"Succeeded": False, "Sim": 7}, 7, None),
        ({"Sim": 1}, 1, None),
        ({"Succeeded": True, "Sim": 0}, 0, 0),
        ({"Succeeded": True, "Sim": 2}, 2, 2),
        ({"Succeeded": True, "Sim": "137"}, 137, 137),
        ({"Succeeded": True, "Sim": True}, 1, None),
        ({"Succeeded": True, "Sim": 1.5}, 1, None),
    ],
)
def test_reported_ping(
    payload: dict[str, object], legacy: int, timing: int | None
) -> None:
    """Do not mistake a missing timing for a real zero; preserve the old field."""
    result = PingResult.from_json(payload)
    assert result.sim == legacy
    assert result.ping_time == timing


@pytest.mark.parametrize(
    "bad",
    [None, True, -1, 1234, "1234", "1" * 17, "2" * 23, "\uff10" * 19, "x" * 19, {}],
)
def test_invalid_identifier_clears_suffix(bad: object) -> None:
    """Only project complete decimal identifiers and distinguish absence from null."""
    feed = ArmMEFeed(7, "42", panel=False, include_sim_suffix=True)
    topic = feed.topics[1]
    assert feed.decode(topic, b'{"ICC":"89000000000000000042"}') is not None
    update = feed.decode(topic, b'{"GFW":"v1"}')
    assert update is not None
    assert update.communicator.sim_last_four == "0042"
    assert "0042" not in repr(update)
    assert "89000000000000000042" not in str(asdict(update))
    update = feed.decode(topic, json.dumps({"ICC": bad}).encode())
    assert update is not None and update.communicator.sim_last_four is None
    assert update.communicator.gsm_firmware_version == "v1"
