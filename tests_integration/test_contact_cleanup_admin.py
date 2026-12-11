"""The contact cleanup services delete entities and data: administrators only.

Home Assistant itself lets only an administrator delete a registry entity.
These three services delete contact sensors and stored contacts, so a
signed-in user who is not an administrator is refused, while a call with no
user (an automation) still runs.
"""

import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
from homeassistant.core import Context
from homeassistant.exceptions import Unauthorized
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.meshcore.const import DOMAIN
from custom_components.meshcore.coordinator import MeshCoreDataUpdateCoordinator
from custom_components.meshcore.services import async_setup_services
from tests.support.fake_radio import FakeRadio
from tests.support.session import StubSession

KEY = "ab" * 32
CLEANUP_SERVICES = {
    "remove_discovered_contact": {"pubkey_prefix": KEY[:12]},
    "cleanup_unavailable_contacts": {},
    "clear_discovered_contacts": {},
}


@pytest.fixture
async def services(hass):
    """A real coordinator holding one discovered contact."""
    await hass.auth.async_create_user("owner", group_ids=[GROUP_ID_ADMIN])
    entry = MockConfigEntry(domain=DOMAIN, entry_id="services", data={
        "traffic_policy": "governed", "contact_discovery_mode": "full",
    })
    entry.add_to_hass(hass)
    radio = FakeRadio()
    await radio.start()
    coordinator = MeshCoreDataUpdateCoordinator(
        hass, logging.getLogger(__name__), DOMAIN, timedelta(seconds=30),
        StubSession(radio, connected=True), entry,
    )
    coordinator._save_discovered_contacts = MagicMock()
    coordinator._publish_contacts = MagicMock()
    coordinator._discovered_contacts[KEY] = {"public_key": KEY}
    hass.data[DOMAIN] = {entry.entry_id: coordinator}
    await async_setup_services(hass)
    yield SimpleNamespace(coordinator=coordinator)
    await coordinator.async_shutdown()
    await radio.close()


async def _context(hass, group: str) -> Context:
    user = await hass.auth.async_create_user(f"user in {group}", group_ids=[group])
    return Context(user_id=user.id)


@pytest.mark.parametrize("service", list(CLEANUP_SERVICES))
async def test_a_user_who_is_not_an_administrator_is_refused(hass, services, service):
    """The refusal comes before the service touches anything."""
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, service, CLEANUP_SERVICES[service], blocking=True,
            context=await _context(hass, GROUP_ID_USER),
        )

    assert KEY in services.coordinator._discovered_contacts


@pytest.mark.parametrize("service", list(CLEANUP_SERVICES))
@pytest.mark.parametrize("caller", ["administrator", "no user"])
async def test_an_administrator_or_an_automation_may_call(hass, services, service, caller):
    """An administrator's call and a call with no user both run."""
    context = await _context(hass, GROUP_ID_ADMIN) if caller == "administrator" else None

    await hass.services.async_call(
        DOMAIN, service, CLEANUP_SERVICES[service], blocking=True, context=context
    )

    if service != "cleanup_unavailable_contacts":
        assert KEY not in services.coordinator._discovered_contacts


async def test_a_script_started_by_a_non_administrator_is_refused(hass, services):
    """A script runs as the user who started it, so the refusal follows it."""
    assert await async_setup_component(hass, "script", {"script": {
        "clear_contacts": {"sequence": [{"action": f"{DOMAIN}.clear_discovered_contacts"}]},
    }})

    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            "script", "clear_contacts", {}, blocking=True,
            context=await _context(hass, GROUP_ID_USER),
        )

    assert KEY in services.coordinator._discovered_contacts
