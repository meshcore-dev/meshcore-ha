"""The repeater's ``full_evts`` stat is an error-flag bitmask, not a counter.

Since MeshCore firmware 1.6.1 the field holds latching dispatcher error flags (1 = no free
packet buffer, 2 = CAD timeout, 4 = start-RX timeout), cleared only by a reboot. Declared
``total_increasing``, every clear is recorded as a meter reset in long-term statistics.
"""

import json
from pathlib import Path
from typing import Final

from custom_components.meshcore.sensor import REPEATER_SENSORS

TRANSLATIONS: Final = Path(__file__).parent.parent / "custom_components/meshcore/translations"


def _description():
    (description,) = [d for d in REPEATER_SENSORS if d.key == "full_evts"]
    return description


def test_error_flags_are_not_a_cumulative_counter() -> None:
    assert _description().state_class is None


def test_error_flags_are_not_named_as_a_count() -> None:
    en = json.loads((TRANSLATIONS / "en.json").read_text(encoding="utf-8"))
    assert en["entity"]["sensor"]["full_evts"]["name"] == "Error Flags"
