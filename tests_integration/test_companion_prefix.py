"""Regression tests for the Companion Prefix sensor's path-hash mode (#471)."""

import logging
from collections.abc import AsyncIterator
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from meshcore.events import Event, EventType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.meshcore.const import DOMAIN, SERVICE_EXECUTE_COMMAND
from custom_components.meshcore.coordinator import MeshCoreDataUpdateCoordinator
from custom_components.meshcore.radio import RadioSession
from custom_components.meshcore.services import async_setup_services
from tests.support.fake_radio import FakeRadio

PUBKEY = "c1d0fa" + "ab" * 29
ENTITY_ID = "sensor.meshcore_c1d0fa_companion_prefix"
ENTRY_DATA = {
    "connection_type": "tcp",
    "tcp_host": "fixture.invalid",
    "name": "Hub",
    "pubkey": PUBKEY,
}
DEVICE_INFO = Event(
    EventType.DEVICE_INFO, {"ver": "v1.19.0", "model": "Heltec V3", "path_hash_mode": 2}
)


@pytest.fixture
async def runtime(hass: HomeAssistant) -> AsyncIterator[SimpleNamespace]:
    """Load the sensor platform on a real coordinator over a fake radio."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="prefix", version=4, data=dict(ENTRY_DATA))
    entry.add_to_hass(hass)
    radio = FakeRadio()
    await radio.start()
    api = RadioSession(hass=hass, connection_type="tcp", tcp_host="fixture.invalid", entry=entry)
    # Same hardware-free wiring as the other integration runtime fixtures:
    # point the session at the fake SDK transport without opening a socket.
    api._mesh_core = radio
    api._connected = True
    coordinator = MeshCoreDataUpdateCoordinator(
        hass,
        logging.getLogger(__name__),
        DOMAIN,
        timedelta(seconds=5),
        api,
        entry,
    )
    coordinator.mqtt_uploader = None
    coordinator.map_uploader = None
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator
    entry.mock_state(hass, ConfigEntryState.LOADED)
    polling = patch.object(coordinator, "_async_update_data", return_value=coordinator.data)
    polling.start()

    loaded = False

    async def load() -> None:
        nonlocal loaded
        await hass.config_entries.async_forward_entry_setups(entry, [Platform.SENSOR])
        await hass.async_block_till_done()
        loaded = True

    try:
        yield SimpleNamespace(entry=entry, radio=radio, api=api, coordinator=coordinator, load=load)
    finally:
        if loaded:
            await hass.config_entries.async_unload_platforms(entry, [Platform.SENSOR])
        polling.stop()
        await coordinator.async_shutdown()
        await api.disconnect()
        await radio.close()


def _prefix_state(hass: HomeAssistant) -> str:
    """Read the companion prefix entity's state and path-hash attributes."""
    state = hass.states.get(ENTITY_ID)
    assert state is not None
    assert state.attributes["path_hash_mode"] == 2
    assert state.attributes["prefix_length"] == "3 bytes"
    return state.state


async def test_companion_prefix_reads_cached_device_info_at_setup(
    recorder_mock, enable_custom_integrations, hass: HomeAssistant, runtime: SimpleNamespace
) -> None:
    """A DEVICE_INFO seen before the entity exists seeds its prefix width."""
    runtime.radio.script[("send_device_query",)] = DEVICE_INFO
    await runtime.api.exchange("send_device_query")

    await runtime.load()

    assert _prefix_state(hass) == "C1D0FA"


async def test_companion_prefix_tracks_live_device_info(
    recorder_mock, enable_custom_integrations, hass: HomeAssistant, runtime: SimpleNamespace
) -> None:
    """A DEVICE_INFO received while the entity exists updates the prefix."""
    await runtime.load()
    state = hass.states.get(ENTITY_ID)
    assert state is not None
    assert state.state == "C1"
    assert state.attributes["path_hash_mode"] == 0
    assert state.attributes["prefix_length"] == "1 byte"

    runtime.radio.script[("send_device_query",)] = DEVICE_INFO
    await runtime.api.exchange("send_device_query")
    await hass.async_block_till_done()

    assert _prefix_state(hass) == "C1D0FA"


async def test_companion_prefix_keeps_device_info_across_a_platform_reload(
    recorder_mock, enable_custom_integrations, hass: HomeAssistant, runtime: SimpleNamespace
) -> None:
    """Reloading the platform must not lose the last reported path-hash mode."""
    await runtime.load()
    runtime.radio.script[("send_device_query",)] = DEVICE_INFO
    await runtime.api.exchange("send_device_query")
    await hass.async_block_till_done()
    assert _prefix_state(hass) == "C1D0FA"

    assert await hass.config_entries.async_unload_platforms(runtime.entry, [Platform.SENSOR])
    await hass.async_block_till_done()
    await runtime.load()

    assert _prefix_state(hass) == "C1D0FA"


async def test_execute_command_set_path_hash_mode_refreshes_device_info(
    recorder_mock, enable_custom_integrations, hass: HomeAssistant, runtime: SimpleNamespace
) -> None:
    """Setting path_hash_mode via execute_command refreshes DEVICE_INFO."""
    await runtime.load()
    assert hass.states.get(ENTITY_ID).state == "C1"

    await async_setup_services(hass)
    runtime.radio.script[("set_path_hash_mode", 2)] = Event(EventType.OK, {})
    runtime.radio.script[("send_device_query",)] = DEVICE_INFO

    response = await hass.services.async_call(
        DOMAIN,
        SERVICE_EXECUTE_COMMAND,
        {"command": "set_path_hash_mode 2"},
        blocking=True,
        return_response=True,
    )
    await hass.async_block_till_done()

    assert response == {"event": EventType.OK.value, "command": "set_path_hash_mode"}
    assert ("send_device_query",) in runtime.radio.calls
    assert ("send_appstart",) not in runtime.radio.calls
    assert _prefix_state(hass) == "C1D0FA"
