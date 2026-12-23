"""A discovered-contact removal that cannot happen raises a translated error.

Before, no match, several matches or no selection logged an error and
returned, so an automation or script calling the action could not tell that
nothing was removed.
"""

import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.meshcore.const import DOMAIN, SELECT_NO_DISCOVERED
from custom_components.meshcore.coordinator import MeshCoreDataUpdateCoordinator
from custom_components.meshcore.services import async_setup_services
from tests.support.fake_radio import FakeRadio
from tests.support.session import StubSession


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


async def _remove(hass, data):
    await hass.services.async_call(
        DOMAIN, "remove_discovered_contact", data, blocking=True
    )


@pytest.mark.parametrize(
    ("data", "key"),
    [
        ({"pubkey_prefix": "ffff"}, "discovered_contact_not_found"),
        ({"pubkey_prefix": "ab"}, "discovered_contact_ambiguous"),
        ({}, "discovered_contact_not_selected"),
    ],
)
async def test_a_removal_that_cannot_happen_is_refused(hass, services, data, key):
    """No match, several matches or no selection is an error, not a silent return."""
    services.coordinator._discovered_contacts.update(
        {k: {"public_key": k} for k in ("ab" * 32, "abcd" * 16)}
    )

    with pytest.raises(ServiceValidationError) as refusal:
        await _remove(hass, data)

    assert refusal.value.translation_key == key
    assert len(services.coordinator._discovered_contacts) == 2


async def test_an_empty_selection_is_refused(hass, services):
    """The select's placeholder option is not a contact."""
    select = er.async_get(hass).async_get_or_create(
        "select", DOMAIN, "services_discovered_contact_select", config_entry=services.entry
    )
    hass.states.async_set(select.entity_id, SELECT_NO_DISCOVERED)

    with pytest.raises(ServiceValidationError) as refusal:
        await _remove(hass, {})

    assert refusal.value.translation_key == "discovered_contact_not_selected"
