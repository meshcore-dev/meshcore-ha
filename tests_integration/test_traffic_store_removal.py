"""A removed entry's traffic store stays removed.

The node-schedule store saves 30 seconds after a change. Unload used to leave
that save queued, so a change made just before the entry was deleted wrote
``meshcore.traffic_<entry_id>`` again after ``async_remove_entry`` had removed
it. Switching the traffic policy used to replace the Store object and orphan
its queued save the same way.
"""

import logging
from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.meshcore import async_remove_entry
from custom_components.meshcore.const import DOMAIN
from custom_components.meshcore.coordinator import (
    TRAFFIC_BUDGET_KEY,
    MeshCoreDataUpdateCoordinator,
)
from custom_components.meshcore.traffic import POLICY_GOVERNED, POLICY_LEGACY
from tests.support.fake_radio import FakeRadio
from tests.support.session import StubSession

STORE_KEY = "meshcore.traffic_traffic"


@pytest.fixture
async def coordinator(hass):
    """A governed coordinator over a scripted radio."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="traffic", data={
        "traffic_policy": "governed", "contact_discovery_mode": "full",
    })
    entry.add_to_hass(hass)
    radio = FakeRadio()
    await radio.start()
    coordinator = MeshCoreDataUpdateCoordinator(
        hass, logging.getLogger(__name__), DOMAIN, timedelta(seconds=30),
        StubSession(radio, connected=True), entry,
    )
    yield coordinator
    await radio.close()


async def _unload_and_remove(hass, coordinator) -> None:
    """What deleting the entry runs: unload's shutdown, then the store removal."""
    await coordinator.async_shutdown()
    await async_remove_entry(hass, coordinator.config_entry)


async def _after_the_save_delay(hass) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=60))
    await hass.async_block_till_done()


async def test_unload_writes_the_queued_save(hass, hass_storage, coordinator):
    """The node schedules reach the store at unload, not 30 seconds later."""
    coordinator._next_repeater_update_times["a1b2c3d4e5f6"] = 1234
    coordinator._save_traffic_state()
    assert STORE_KEY not in hass_storage

    await coordinator.async_shutdown()

    assert "a1b2c3d4e5f6" in hass_storage[STORE_KEY]["data"]


async def test_a_queued_save_does_not_recreate_a_removed_store(hass, hass_storage, coordinator):
    """The removal is the last word on the file."""
    coordinator._save_traffic_state()

    await _unload_and_remove(hass, coordinator)
    assert STORE_KEY not in hass_storage
    await _after_the_save_delay(hass)

    assert STORE_KEY not in hass_storage


async def test_a_switch_to_legacy_keeps_the_governed_budget_in_the_file(
    hass, hass_storage, coordinator
):
    """The Governed file never receives the Legacy budget, which is empty."""
    coordinator._save_traffic_state()

    coordinator.apply_traffic_policy(POLICY_LEGACY)
    await coordinator.async_shutdown()
    await _after_the_save_delay(hass)

    assert "lanes" in hass_storage[STORE_KEY]["data"][TRAFFIC_BUDGET_KEY]


async def test_unload_does_not_repeat_a_save_that_already_ran(hass, coordinator):
    """Once the queued write has run, there is nothing left to flush."""
    coordinator._save_traffic_state()
    await _after_the_save_delay(hass)

    with patch.object(
        coordinator._traffic_store, "async_save", wraps=coordinator._traffic_store.async_save
    ) as save:
        await coordinator.async_shutdown()

    save.assert_not_called()


@pytest.mark.parametrize("policies", [[POLICY_LEGACY], [POLICY_LEGACY, POLICY_GOVERNED]])
async def test_a_policy_switch_does_not_orphan_a_queued_save(
    hass, hass_storage, coordinator, policies
):
    """Switching policy keeps one Store object, so unload still reaches its save."""
    store = coordinator._traffic_store
    coordinator._save_traffic_state()
    for policy in policies:
        coordinator.apply_traffic_policy(policy)
    if policies[-1] == POLICY_GOVERNED:
        assert coordinator._traffic_store is store

    await _unload_and_remove(hass, coordinator)
    await _after_the_save_delay(hass)

    assert STORE_KEY not in hass_storage
