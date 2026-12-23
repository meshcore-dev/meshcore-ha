"""A removed contact sensor stops being tracked, so a returning node gets one.

Sensor creation skips a public key that is still tracked. A cleanup that
removes the sensor's registry entry but keeps the key leaves the node without
a sensor until the entry reloads.
"""

import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.meshcore.binary_sensor import create_contact_sensor
from custom_components.meshcore.const import DOMAIN
from custom_components.meshcore.coordinator import MeshCoreDataUpdateCoordinator
from custom_components.meshcore.services import async_setup_services
from tests.support.fake_radio import FakeRadio
from tests.support.session import StubSession

DISCOVERED = "cd" * 32


@pytest.fixture
async def services(hass):
    """A real coordinator and registry over a scripted radio."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="services", data={
        "traffic_policy": "governed", "contact_discovery_mode": "full",
    })
    entry.add_to_hass(hass)
    radio = FakeRadio()
    await radio.start()
    api = StubSession(radio, connected=True, contacts_reported_at=1.0)
    coordinator = MeshCoreDataUpdateCoordinator(
        hass, logging.getLogger(__name__), DOMAIN, timedelta(seconds=30), api, entry
    )
    coordinator._save_discovered_contacts = MagicMock()
    coordinator._publish_contacts = MagicMock()
    hass.data[DOMAIN] = {entry.entry_id: coordinator}
    await async_setup_services(hass)
    yield SimpleNamespace(entry=entry, api=api, coordinator=coordinator)
    await coordinator.async_shutdown()
    await radio.close()


def _sensor(hass, services, key):
    services.coordinator.tracked_diagnostic_binary_contacts.add(key)
    return er.async_get(hass).async_get_or_create(
        "binary_sensor", DOMAIN, f"services_contact_{key[:12]}",
        config_entry=services.entry,
    )


def _exists(hass, entity) -> bool:
    return er.async_get(hass).async_get(entity.entity_id) is not None


async def test_the_orphan_sweep_lets_a_node_heard_again_get_a_sensor(hass, services):
    """A swept sensor must not stay tracked, or creation skips the node."""
    sensor = _sensor(hass, services, DISCOVERED)

    await services.coordinator._cleanup_stale_discovered_contacts(1)

    assert not _exists(hass, sensor)
    assert create_contact_sensor(services.coordinator, {"public_key": DISCOVERED}) is not None


async def test_the_unavailable_cleanup_lets_a_node_heard_again_get_a_sensor(hass, services):
    """The same holds for a sensor removed because it was unavailable."""
    sensor = _sensor(hass, services, DISCOVERED)
    hass.states.async_set(sensor.entity_id, "unavailable")

    await hass.services.async_call(
        DOMAIN, "cleanup_unavailable_contacts", {}, blocking=True
    )

    assert not _exists(hass, sensor)
    assert create_contact_sensor(services.coordinator, {"public_key": DISCOVERED}) is not None
