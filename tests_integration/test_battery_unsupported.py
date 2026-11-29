"""A 0 mV battery reading means the board has no battery ADC.

MeshCore firmware returns 0 from getBattMilliVolts() on boards without one
(mains or USB powered gateways). The battery sensors report unknown for that,
not 0 V and 0%.
"""

import time
from types import SimpleNamespace
from typing import Final
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from meshcore.events import Event, EventType
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockEntityPlatform

from custom_components.meshcore import radio as radio_module
from custom_components.meshcore.const import DOMAIN
from custom_components.meshcore.radio import RadioSession
from custom_components.meshcore.sensor import (
    REPEATER_SENSORS,
    SENSORS,
    MeshCoreRepeaterSensor,
    MeshCoreSensor,
)
from custom_components.meshcore.utils import calculate_battery_percentage
from tests.support.fake_radio import FakeRadio

NOW: Final = 1700000000
BATTERY_KEYS: Final = ("battery_voltage", "battery_percentage")


@pytest.mark.parametrize(
    ("voltage_mv", "expected"),
    [(0, None), (-5, None), (None, None), (3000, 0), (4200, 100), (5000, 100)],
)
def test_battery_percentage_is_unknown_without_a_reading(voltage_mv, expected) -> None:
    assert calculate_battery_percentage(voltage_mv) == expected


@pytest.mark.parametrize(
    ("stats", "voltage", "percentage"),
    [({"bat": 0}, None, None), ({"bat": 4200}, 4.2, 100)],
)
def test_repeater_battery_sensors(stats, voltage, percentage) -> None:
    coordinator = MagicMock()
    coordinator.config_entry.entry_id = "entry"
    repeater = {"name": "Repeater", "pubkey_prefix": "ab" * 6}
    values = {}
    for description in REPEATER_SENSORS:
        if description.key in ("bat", "battery_percentage"):
            sensor = MeshCoreRepeaterSensor(coordinator, description, repeater)
            sensor._cached_stats = stats
            values[description.key] = sensor.native_value
    assert values == {"bat": voltage, "battery_percentage": percentage}


async def test_companion_battery_sensors(hass: HomeAssistant) -> None:
    radio = FakeRadio()
    await radio.start()
    radio.script[("send_appstart",)] = Event(EventType.SELF_INFO, {"name": "Hub"})
    radio.script[("set_time", NOW)] = Event(EventType.OK, {})

    config_entry = MockConfigEntry(domain=DOMAIN, entry_id="battery")
    config_entry.add_to_hass(hass)
    platform = MockEntityPlatform(hass, domain="sensor", platform_name=DOMAIN)
    platform.config_entry = config_entry

    with (
        patch.object(radio_module, "CONNECT_SETTLE_SECONDS", 0),
        patch.object(
            radio_module, "time", SimpleNamespace(time=lambda: NOW, monotonic=time.monotonic)
        ),
        patch.object(radio_module.MeshCore, "create_tcp", return_value=radio),
    ):
        session = RadioSession(hass, "tcp", tcp_host="fixture.invalid")
        assert await session.start()

        coordinator = MagicMock()
        coordinator.config_entry = config_entry
        coordinator.api = session
        coordinator.name = "Hub"
        coordinator.pubkey = "cc" * 32
        coordinator.last_update_success = True

        sensors = {
            d.key: MeshCoreSensor(coordinator, d) for d in SENSORS if d.key in BATTERY_KEYS
        }
        platform._async_schedule_add_entities(list(sensors.values()))
        await hass.async_block_till_done()

        for level, voltage, percentage in ((4200, 4.2, 100), (0, None, None)):
            await radio.emit(EventType.BATTERY, {"level": level})
            await hass.async_block_till_done()
            assert sensors["battery_voltage"].native_value == voltage
            assert sensors["battery_percentage"].native_value == percentage

        await session.close()
    await radio.close()
