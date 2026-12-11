"""Removing discovered contacts leaves added contacts alone.

Added and discovered contacts share one ``<entry_id>_contact_<prefix12>``
sensor, and a contact added through Home Assistant keeps its discovered record
(with a stored ``added_to_node`` flag that removal never clears). So every
discovered-contact teardown asks the node's contact table, not the record.
"""

import logging
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.helpers import entity_registry as er
from meshcore.events import Event, EventType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.meshcore.binary_sensor import create_contact_sensor
from custom_components.meshcore.const import DOMAIN
from custom_components.meshcore.coordinator import MeshCoreDataUpdateCoordinator
from custom_components.meshcore.services import async_setup_services
from tests.support.fake_radio import FakeRadio
from tests.support.session import StubSession

ADDED = "1e" * 32
DISCOVERED = "cd" * 32
OTHER = "aa" * 32


@pytest.fixture
async def services(hass):
    """A real coordinator and registry over a scripted radio."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="services", data={
        "traffic_policy": "governed", "contact_discovery_mode": "full",
    })
    entry.add_to_hass(hass)
    radio = FakeRadio()
    await radio.start()
    # The node has answered a contact fetch; the before-read tests reset it.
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


def _entity(hass, entry, domain, unique_id):
    return er.async_get(hass).async_get_or_create(
        domain, DOMAIN, unique_id, config_entry=entry
    )


def _sensor(hass, services, key):
    services.coordinator.tracked_diagnostic_binary_contacts.add(key)
    return _entity(hass, services.entry, "binary_sensor", f"services_contact_{key[:12]}")


def _exists(hass, entity) -> bool:
    return er.async_get(hass).async_get(entity.entity_id) is not None


def _ready_for_a_refresh(services):
    """Let ``_async_update_data`` run one tick against the scripted session."""
    coordinator = services.coordinator
    coordinator._self_telemetry_enabled = False
    coordinator._manual_mode_initialized = True
    coordinator._device_info_initialized = True
    coordinator._initial_drain_done = True
    coordinator._coordinator_start_time = 1
    coordinator._last_msg_activity = time.time()
    coordinator._self_diagnostics_enabled = False
    services.api.exchange = AsyncMock(
        side_effect=lambda command, *args, **kwargs: Event(
            EventType.NO_MORE_MSGS if command == "get_msg" else EventType.BATTERY, {}
        )
    )
    coordinator._sync_contacts = AsyncMock()  # the table answer is set by the test
    return coordinator


async def _remove(hass, data):
    await hass.services.async_call(
        DOMAIN, "remove_discovered_contact", data, blocking=True
    )


@pytest.mark.parametrize("source", ["coordinator", "radio"])
async def test_removing_an_added_contacts_record_keeps_its_sensor(hass, services, source):
    """Only the stale discovered record goes; the sensor and its tracking stay."""
    contact = {"public_key": ADDED, "adv_name": "Added"}
    if source == "coordinator":
        services.coordinator._contacts[ADDED[:12]] = contact
    else:
        services.api.contacts[ADDED] = contact
    services.coordinator._discovered_contacts[ADDED] = dict(contact, added_to_node=True)
    sensor = _sensor(hass, services, ADDED)

    await _remove(hass, {"pubkey_prefix": ADDED[:12]})

    assert ADDED not in services.coordinator._discovered_contacts
    assert _exists(hass, sensor)
    assert ADDED in services.coordinator.tracked_diagnostic_binary_contacts


async def test_removing_a_discovered_contact_takes_its_telemetry_and_gps(hass, services):
    """The node's telemetry sensors and GPS tracker go with its contact sensor."""
    prefix = DISCOVERED[:12]
    services.coordinator._discovered_contacts[DISCOVERED] = {"public_key": DISCOVERED}
    sensor = _sensor(hass, services, DISCOVERED)
    telemetry = _entity(hass, services.entry, "sensor", f"services_{prefix}_1_temperature_telemetry")
    gps = _entity(hass, services.entry, "device_tracker", f"services_{prefix}_gps_tracker")

    await _remove(hass, {"pubkey_prefix": prefix})

    assert not _exists(hass, sensor)
    assert not _exists(hass, telemetry)
    assert not _exists(hass, gps)
    assert DISCOVERED not in services.coordinator.tracked_diagnostic_binary_contacts


async def test_a_tracking_subscription_keeps_its_telemetry(hass, services):
    """Subscription-backed telemetry follows the subscription, not the record."""
    prefix = DISCOVERED[:12]
    services.coordinator._tracked_repeaters = [{"pubkey_prefix": prefix}]
    services.coordinator._discovered_contacts[DISCOVERED] = {"public_key": DISCOVERED}
    telemetry = _entity(hass, services.entry, "sensor", f"services_{prefix}_1_temperature_telemetry")

    await _remove(hass, {"pubkey_prefix": prefix})

    assert _exists(hass, telemetry)


async def test_eviction_keeps_an_added_contacts_sensor(hass, services):
    """FIFO eviction drops the old record but not the added contact's sensor."""
    services.coordinator._contacts[ADDED[:12]] = {"public_key": ADDED}
    services.coordinator._discovered_contacts[ADDED] = {"public_key": ADDED}
    services.coordinator._discovered_contacts[DISCOVERED] = {"public_key": DISCOVERED}
    added_sensor = _sensor(hass, services, ADDED)
    discovered_sensor = _sensor(hass, services, DISCOVERED)

    await services.coordinator.async_evict_discovered_contacts(0)

    assert not services.coordinator._discovered_contacts
    assert _exists(hass, added_sensor)
    assert ADDED in services.coordinator.tracked_diagnostic_binary_contacts
    assert not _exists(hass, discovered_sensor)


async def test_stale_cleanup_keeps_an_added_contact_without_the_flag(hass, services):
    """A record stored before the contact was added carries no flag."""
    services.api.contacts_reported_at = 1.0
    services.coordinator._contacts[ADDED[:12]] = {"public_key": ADDED}
    services.coordinator._discovered_contacts[ADDED] = {"public_key": ADDED, "lastmod": 1}
    sensor = _sensor(hass, services, ADDED)

    await services.coordinator._cleanup_stale_discovered_contacts(1)

    assert ADDED in services.coordinator._discovered_contacts
    assert _exists(hass, sensor)


@pytest.mark.parametrize("radio_contacts", ["one other", "none"])
async def test_stale_cleanup_removes_a_removed_contact_whose_flag_stuck(
    hass, services, radio_contacts
):
    """Removal from the node never clears the stored flag; the table decides.

    A node that answered with an empty table has been read too.
    """
    services.api.contacts_reported_at = 1.0
    if radio_contacts == "one other":
        services.coordinator._contacts[OTHER[:12]] = {"public_key": OTHER}
    services.coordinator._discovered_contacts[ADDED] = {
        "public_key": ADDED, "lastmod": 1, "added_to_node": True,
    }
    sensor = _sensor(hass, services, ADDED)

    await services.coordinator._cleanup_stale_discovered_contacts(1)

    assert ADDED not in services.coordinator._discovered_contacts
    assert not _exists(hass, sensor)


async def test_automatic_cleanup_waits_for_the_contact_table(hass, services):
    """A first refresh whose contact sync failed must not run the daily cleanup."""
    services.api.contacts_reported_at = 0.0
    coordinator = _ready_for_a_refresh(services)
    coordinator._auto_cleanup_stale_contacts = True
    coordinator._stale_contact_days = 7
    coordinator._cleanup_stale_discovered_contacts = AsyncMock(return_value=0)

    await coordinator._async_update_data()

    coordinator._cleanup_stale_discovered_contacts.assert_not_awaited()
    assert coordinator._last_stale_cleanup == 0

    services.api.contacts_reported_at = 1.0  # the node has answered since
    await coordinator._async_update_data()

    coordinator._cleanup_stale_discovered_contacts.assert_awaited_once_with(7)


async def test_stale_cleanup_skips_the_whole_run_before_the_table_is_read(hass, services):
    """Before the first contact answer, nothing can be told apart: no removals."""
    services.api.contacts_reported_at = 0.0
    services.coordinator._discovered_contacts[ADDED] = {"public_key": ADDED, "lastmod": 1}
    sensor = _sensor(hass, services, ADDED)

    assert await services.coordinator._cleanup_stale_discovered_contacts(1) == 0

    assert ADDED in services.coordinator._discovered_contacts
    assert _exists(hass, sensor)


@pytest.mark.parametrize("data", [{"days_threshold": 30}, {}])
async def test_the_clear_action_keeps_added_sensors_before_the_table_is_read(
    hass, services, data
):
    """The clear service's cleanup run must not sweep a sensor it cannot place.

    A contact added outside Home Assistant has a sensor but no discovered
    record; before the node's list is read it is in no list at all.
    """
    services.api.contacts_reported_at = 0.0
    sensor = _sensor(hass, services, ADDED)

    await hass.services.async_call(
        DOMAIN, "clear_discovered_contacts", data, blocking=True
    )

    assert _exists(hass, sensor)


@pytest.mark.parametrize("path", ["remove", "evict", "clear_all"])
async def test_before_the_table_is_read_removals_keep_the_entities(hass, services, path):
    """Any discovered record may belong to an added contact until the list is read.

    The record goes; the sensor, its tracking and the telemetry stay until
    the node has answered.
    """
    services.api.contacts_reported_at = 0.0
    prefix = ADDED[:12]
    services.coordinator._discovered_contacts[ADDED] = {"public_key": ADDED}
    sensor = _sensor(hass, services, ADDED)
    telemetry = _entity(hass, services.entry, "sensor", f"services_{prefix}_1_temperature_telemetry")

    if path == "remove":
        await _remove(hass, {"pubkey_prefix": prefix})
    elif path == "evict":
        await services.coordinator.async_evict_discovered_contacts(0)
    else:
        await hass.services.async_call(
            DOMAIN, "clear_discovered_contacts", {}, blocking=True
        )

    assert ADDED not in services.coordinator._discovered_contacts
    assert _exists(hass, sensor)
    assert _exists(hass, telemetry)
    assert ADDED in services.coordinator.tracked_diagnostic_binary_contacts


async def _remove_before_the_read(hass, services, path, key):
    services.api.contacts_reported_at = 0.0
    services.coordinator._discovered_contacts[key] = {"public_key": key}
    if path == "remove":
        await _remove(hass, {"pubkey_prefix": key[:12]})
    elif path == "evict":
        await services.coordinator.async_evict_discovered_contacts(0)
    else:
        await hass.services.async_call(
            DOMAIN, "clear_discovered_contacts", {}, blocking=True
        )


@pytest.mark.parametrize("path", ["remove", "evict", "clear_all"])
async def test_entities_kept_before_the_read_go_once_it_is_read(hass, services, path):
    """The first refresh that has the table finishes the removal, cleanup off.

    Telemetry and GPS go too, which the contact-sensor orphan sweep never
    matches, and the node gets a sensor again when it is heard again.
    """
    prefix = DISCOVERED[:12]
    sensor = _sensor(hass, services, DISCOVERED)
    telemetry = _entity(hass, services.entry, "sensor", f"services_{prefix}_1_temperature_telemetry")
    gps = _entity(hass, services.entry, "device_tracker", f"services_{prefix}_gps_tracker")
    await _remove_before_the_read(hass, services, path, DISCOVERED)
    coordinator = _ready_for_a_refresh(services)
    coordinator._auto_cleanup_stale_contacts = False

    await coordinator._async_update_data()  # still no answer: kept
    assert _exists(hass, telemetry)

    services.api.contacts_reported_at = 1.0
    await coordinator._async_update_data()

    assert not _exists(hass, sensor)
    assert not _exists(hass, telemetry)
    assert not _exists(hass, gps)
    assert create_contact_sensor(coordinator, {"public_key": DISCOVERED}) is not None


@pytest.mark.parametrize("why", ["added", "heard_again"])
async def test_entities_kept_before_the_read_stay_when_still_owned(hass, services, why):
    """An added contact, or a node heard again, keeps what it owns."""
    prefix = DISCOVERED[:12]
    sensor = _sensor(hass, services, DISCOVERED)
    telemetry = _entity(hass, services.entry, "sensor", f"services_{prefix}_1_temperature_telemetry")
    await _remove_before_the_read(hass, services, "remove", DISCOVERED)
    if why == "added":
        services.api.contacts[DISCOVERED] = {"public_key": DISCOVERED}
    else:
        services.coordinator._discovered_contacts[DISCOVERED] = {"public_key": DISCOVERED}

    services.api.contacts_reported_at = 1.0
    services.coordinator.async_finish_deferred_teardowns()

    assert _exists(hass, sensor)
    assert _exists(hass, telemetry)
    assert DISCOVERED in services.coordinator.tracked_diagnostic_binary_contacts
