"""GPS trackers ignore telemetry positions outside the valid range.

Cayenne LPP carries each coordinate as a signed 24-bit integer in units of
0.0001 degrees, so a frame can decode to anything up to +/-838.8607.
"""

from unittest.mock import MagicMock

import pytest
from cayennelpp import LppFrame
from homeassistant.core import HomeAssistant
from meshcore.lpp_json_encoder import lpp_format_val
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockEntityPlatform,
)

from custom_components.meshcore.const import DOMAIN
from custom_components.meshcore.device_tracker import DeviceTrackerManager

NODE_PREFIX = "a1b2c3d4e5f6"


def _manager(hass: HomeAssistant) -> DeviceTrackerManager:
    """A tracker manager wired to a real entity platform."""
    config_entry = MockConfigEntry(domain=DOMAIN)
    config_entry.add_to_hass(hass)
    platform = MockEntityPlatform(hass, domain="device_tracker", platform_name=DOMAIN)
    platform.config_entry = config_entry
    coordinator = MagicMock()
    coordinator.hass = hass
    coordinator.config_entry = config_entry
    coordinator.pubkey = "cc" * 32
    coordinator.name = "Hub"
    coordinator.data = {"contacts": []}
    coordinator.get_device_update_interval.return_value = 60
    coordinator.settings.repeater_records = []
    coordinator.settings.client_records = [{"name": "Walker", "pubkey_prefix": NODE_PREFIX}]
    return DeviceTrackerManager(coordinator, platform._async_schedule_add_entities)


async def _emit(hass: HomeAssistant, manager: DeviceTrackerManager, lat: bytes, lon: bytes) -> None:
    """Feed one GPS reading through the real LPP decoder."""
    frame = LppFrame().from_bytes(bytes([1, 136]) + lat + lon + bytes(3))
    event = MagicMock()
    event.payload = {
        "lpp": [
            {"channel": d.channel, "type": "gps", "value": lpp_format_val(d.type, d.value)}
            for d in frame.data
        ]
    }
    event.attributes = {"pubkey_prefix": NODE_PREFIX}
    result = manager._handle_gps_telemetry_event(event)
    if result is not None:
        await result
    await hass.async_block_till_done()


def _raw(degrees: float) -> bytes:
    return round(degrees * 10000).to_bytes(3, "big", signed=True)


VALID = (_raw(52.0), _raw(-0.2))


@pytest.mark.parametrize(
    ("lat", "lon"),
    [
        (b"\x7f\xff\xff", _raw(-0.2)),
        (b"\x80\x00\x00", _raw(-0.2)),
        (_raw(52.0), b"\x7f\xff\xff"),
        (_raw(90.0001), _raw(0)),
    ],
)
async def test_out_of_range_position_is_ignored(hass: HomeAssistant, lat: bytes, lon: bytes) -> None:
    manager = _manager(hass)

    await _emit(hass, manager, lat, lon)
    assert not manager.discovered_trackers

    # A bad reading does not replace the last good one either
    await _emit(hass, manager, *VALID)
    await _emit(hass, manager, lat, lon)
    (tracker,) = manager.discovered_trackers.values()
    assert (tracker.latitude, tracker.longitude) == (52.0, -0.2)


async def test_valid_position_creates_a_tracker(hass: HomeAssistant) -> None:
    manager = _manager(hass)

    await _emit(hass, manager, *VALID)

    (tracker,) = manager.discovered_trackers.values()
    state = hass.states.get(tracker.entity_id)
    assert state is not None
    assert state.attributes["latitude"] == 52.0
    assert state.attributes["longitude"] == -0.2
