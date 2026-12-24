"""Regression coverage for coordinator, traffic and entity fixes."""

import asyncio
import logging
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import (
    async_import_statistics,
    async_list_statistic_ids,
)
from homeassistant.components.sensor import SensorEntityDescription
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from meshcore.events import Event, EventType
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.meshcore import async_setup_entry
from custom_components.meshcore import coordinator as coordinator_module
from custom_components.meshcore import rate_limiter as limiter_module
from custom_components.meshcore import sensor as sensor_module
from custom_components.meshcore.config import _apply_node_edit
from custom_components.meshcore.const import DOMAIN, NEIGHBOR_STALE_THRESHOLD
from custom_components.meshcore.coordinator import MeshCoreDataUpdateCoordinator
from custom_components.meshcore.device_tracker import DeviceTrackerManager, MeshCoreGPSTracker
from custom_components.meshcore.events import EVENT_DELIVERY_UPDATE, EVENT_MESSAGE
from custom_components.meshcore.logbook import handle_outgoing_message
from custom_components.meshcore.radio import RadioSession
from custom_components.meshcore.select import MeshCoreChannelSelect
from custom_components.meshcore.sensor import LastMessageDeliverySensor, MeshCoreNeighborSensor
from custom_components.meshcore.telemetry_sensor import (
    MeshCoreTelemetrySensor,
    TelemetrySensorManager,
)
from custom_components.meshcore.traffic import (
    GOVERNED_BACKOFF_CAP_SECONDS,
    LANE_FLOOD,
    MeshBudget,
    backoff_delay,
)
from tests.support.fake_radio import FakeRadio

PREFIX = "aabbccddeeff"
CONTACT = {"public_key": PREFIX + "11" * 26, "adv_name": "Advert Name", "lastmod": 10}


@pytest.fixture
async def mesh(hass) -> AsyncIterator[SimpleNamespace]:
    entry = MockConfigEntry(
        domain=DOMAIN, entry_id="fix_core",
        data={
            "connection_type": "tcp", "tcp_host": "fixture.invalid",
            "name": "Hub", "pubkey": "cc" * 32, "traffic_policy": "governed",
            "repeater_subscriptions": [
                {"name": "Repeater", "pubkey_prefix": PREFIX,
                 "update_interval": 7200, "telemetry_enabled": True}
            ],
            "tracked_clients": [
                {"name": "Client", "pubkey_prefix": "001122334455", "update_interval": 3600}
            ],
        },
    )
    entry.add_to_hass(hass)
    radio = FakeRadio()
    await radio.start()
    radio.contacts = {CONTACT["public_key"]: dict(CONTACT)}
    api = RadioSession(hass=hass, connection_type="tcp", tcp_host="fixture.invalid", entry=entry)
    api._mesh_core = radio
    api._connected = True
    coordinator = MeshCoreDataUpdateCoordinator(
        hass, logging.getLogger(__name__), DOMAIN, timedelta(seconds=5), api, entry
    )
    coordinator.data = {"contacts": [dict(CONTACT)]}
    hass.data[DOMAIN] = {entry.entry_id: coordinator}
    try:
        yield SimpleNamespace(entry=entry, radio=radio, api=api, coordinator=coordinator)
    finally:
        await coordinator.async_shutdown()
        await radio.close()


def _disable(coordinator, prefix=PREFIX):
    coordinator._auto_disabled_devices.add(prefix)
    coordinator._repeater_consecutive_failures[prefix] = 5
    coordinator._telemetry_consecutive_failures[prefix] = 4
    coordinator._next_repeater_update_times[prefix] = 9999999999
    coordinator._next_telemetry_update_times[prefix] = 9999999999


def _assert_rearmed(coordinator, prefix=PREFIX):
    assert prefix not in coordinator._auto_disabled_devices
    assert prefix not in coordinator._repeater_consecutive_failures
    assert prefix not in coordinator._telemetry_consecutive_failures
    assert coordinator._next_repeater_update_times[prefix] == 0
    assert coordinator._next_telemetry_update_times[prefix] == 0


@pytest.mark.parametrize("kind", ["repeaters", "clients"])
async def test_changed_node_edit_rearms_only_that_node(mesh, kind):
    coordinator = mesh.coordinator
    old = getattr(coordinator.settings, kind)[0]
    _disable(coordinator, old.pubkey_prefix)
    coordinator._auto_disabled_devices.add("other")
    coordinator._polls_since_answer[old.pubkey_prefix] = 4
    _apply_node_edit(coordinator, old, replace(old, update_interval=old.update_interval + 1))
    _assert_rearmed(coordinator, old.pubkey_prefix)
    assert old.pubkey_prefix not in coordinator._polls_since_answer
    assert coordinator._last_successful_request[old.pubkey_prefix] > 0
    assert "other" in coordinator._auto_disabled_devices


async def test_advert_rearms_governed_but_not_legacy(mesh, monkeypatch):
    coordinator = mesh.coordinator
    monkeypatch.setattr(coordinator, "_fetch_advert_path", AsyncMock())
    coordinator._setup_advert_path_listener()
    _disable(coordinator)
    await mesh.radio.emit(EventType.ADVERTISEMENT, {"public_key": CONTACT["public_key"]})
    await asyncio.sleep(0)
    _assert_rearmed(coordinator)
    assert PREFIX not in coordinator._last_successful_request  # an advert is not an answer
    coordinator._traffic_policy = "legacy"
    _disable(coordinator)
    await mesh.radio.emit(EventType.ADVERTISEMENT, {"public_key": CONTACT["public_key"]})
    await asyncio.sleep(0)
    assert PREFIX in coordinator._auto_disabled_devices


async def test_advert_rearms_a_node_still_backing_off(mesh, monkeypatch):
    coordinator = mesh.coordinator
    monkeypatch.setattr(coordinator, "_fetch_advert_path", AsyncMock())
    coordinator._setup_advert_path_listener()
    coordinator._repeater_consecutive_failures[PREFIX] = 3
    coordinator._telemetry_consecutive_failures[PREFIX] = 2
    coordinator._next_repeater_update_times[PREFIX] = 9999999999
    coordinator._next_telemetry_update_times[PREFIX] = 9999999999
    coordinator._last_successful_request[PREFIX] = 5
    assert PREFIX not in coordinator._auto_disabled_devices
    await mesh.radio.emit(EventType.ADVERTISEMENT, {"public_key": CONTACT["public_key"]})
    await asyncio.sleep(0)
    _assert_rearmed(coordinator)
    assert coordinator._last_successful_request[PREFIX] == 5  # an advert is not an answer

    coordinator._repeater_consecutive_failures[PREFIX] = 0
    coordinator._telemetry_consecutive_failures[PREFIX] = 0
    coordinator._next_repeater_update_times[PREFIX] = 1234
    await mesh.radio.emit(EventType.ADVERTISEMENT, {"public_key": CONTACT["public_key"]})
    await asyncio.sleep(0)
    assert coordinator._next_repeater_update_times[PREFIX] == 1234


async def test_contact_lastmod_update_rearms(mesh, monkeypatch):
    coordinator = mesh.coordinator
    coordinator._contacts = {PREFIX: dict(CONTACT)}
    mesh.radio.contacts[CONTACT["public_key"]]["lastmod"] = 11
    async def sync(**kwargs):
        mesh.api._contacts_reported_at += 1
        return True
    monkeypatch.setattr(mesh.api, "ensure_contacts", sync)
    _disable(coordinator)
    await coordinator._sync_contacts(100)
    _assert_rearmed(coordinator)


async def test_governed_loops_disable_once_and_stop_polling(mesh, monkeypatch, caplog):
    coordinator = mesh.coordinator
    coordinator._manual_mode_initialized = True
    coordinator._device_info_initialized = True
    coordinator._initial_drain_done = True
    coordinator._coordinator_start_time = 1
    coordinator._last_msg_activity = asyncio.get_running_loop().time()
    mesh.radio.script[("get_bat",)] = Event(EventType.BATTERY, {"level": 90})
    status, telemetry = AsyncMock(), AsyncMock()
    monkeypatch.setattr(coordinator, "_update_repeater", status)
    monkeypatch.setattr(coordinator, "_update_node_telemetry", telemetry)
    await coordinator._async_update_data()
    await coordinator._async_update_data()
    await asyncio.sleep(0)
    status.assert_not_called()
    telemetry.assert_not_called()
    assert caplog.text.count("Automatically disabling") == 2
    assert "Edit the node or wait for its next advert to resume." in caplog.text


def test_partial_refill_remaining_time_and_legacy_spacing(monkeypatch):
    clock = SimpleNamespace(value=1000.0)
    monkeypatch.setattr(limiter_module, "time", SimpleNamespace(monotonic=lambda: clock.value))
    governed, legacy = MeshBudget("governed"), MeshBudget("legacy")
    while governed.try_consume(LANE_FLOOD):
        pass
    while legacy.try_consume():
        pass
    clock.value += 45
    assert governed.next_eligible(LANE_FLOOD) == 75
    assert legacy.next_eligible() == 120
    clock.value += 75
    assert governed.next_eligible(LANE_FLOOD) == 0


def test_flood_backoff_cap_applies_after_jitter(monkeypatch):
    monkeypatch.setattr("custom_components.meshcore.traffic.random.uniform", lambda *_: 0.1)
    assert backoff_delay("governed", 20, 7200) == GOVERNED_BACKOFF_CAP_SECONDS


async def test_delivery_listeners_ignore_other_entries(hass, mesh, monkeypatch):
    entities = []
    await sensor_module.async_setup_entry(hass, mesh.entry, entities.extend)
    delivery = next(entity for entity in entities if isinstance(entity, LastMessageDeliverySensor))
    waiting, update = MagicMock(), MagicMock()
    monkeypatch.setattr(delivery, "set_waiting", waiting)
    monkeypatch.setattr(delivery, "update_from_event", update)
    for entry_id in ("another", mesh.entry.entry_id):
        data = {"entry_id": entry_id, "outgoing": True, "message_type": "channel"}
        for event_type in (f"{DOMAIN}_message_sent", EVENT_DELIVERY_UPDATE, EVENT_MESSAGE):
            hass.bus.async_fire(event_type, data)
        await hass.async_block_till_done()
        assert waiting.call_count == (entry_id == mesh.entry.entry_id)
        assert update.call_count == 2 * (entry_id == mesh.entry.entry_id)


async def test_companion_ids_include_pubkey_and_keep_unique_ids(mesh):
    sensors, trackers = [], []
    for key in ("aa" * 32, "bb" * 32):
        node = {"type": "root", "name": "Hub", "pubkey_prefix": key}
        sensor = MeshCoreTelemetrySensor(
            mesh.coordinator, SensorEntityDescription(key="temperature", name="Temperature"),
            key[:12], 1, 103, node,
        )
        tracker = MeshCoreGPSTracker(mesh.coordinator, key[:12], node)
        assert sensor.entity_id == f"sensor.meshcore_{key[:6]}_temperature_ch1_hub"
        assert tracker.entity_id == f"device_tracker.meshcore_{key[:6]}_gps_hub"
        assert sensor.unique_id == f"{mesh.entry.entry_id}_{key[:12]}_1_103_telemetry"
        assert tracker.unique_id == f"{mesh.entry.entry_id}_{key[:12]}_gps_tracker"
        sensors.append(sensor.entity_id)
        trackers.append(tracker.entity_id)
    assert len(set(sensors)) == len(set(trackers)) == 2


@pytest.mark.parametrize("manager_type", [TelemetrySensorManager, DeviceTrackerManager])
async def test_untracked_contact_uses_advert_name(mesh, manager_type):
    coordinator = mesh.coordinator
    coordinator._tracked_repeaters = []
    coordinator.settings = replace(coordinator.settings, repeaters=())
    manager = manager_type(coordinator, lambda _: None)
    assert manager._get_node_info(PREFIX)["name"] == "Advert Name"
    coordinator.data["contacts"][0]["adv_name"] = ""
    assert manager._get_node_info(PREFIX)["name"] == f"Node {PREFIX[:6]}"
    assert manager._get_node_info("abcdef")["name"] == "Unknown Node abcdef"


async def test_neighbor_restart_does_not_double_count_and_absence_ages(mesh, monkeypatch):
    coordinator = mesh.coordinator
    clock = SimpleNamespace(value=200000.0)
    monkeypatch.setattr(coordinator_module, "time", SimpleNamespace(time=lambda: clock.value))
    stored = {PREFIX: {"11223344": {"secs_ago": 100, "last_updated": 199000, "snr": 5}}}
    monkeypatch.setattr(coordinator._neighbor_store, "async_load", AsyncMock(return_value=stored))
    await coordinator.async_load_neighbor_data()
    data = coordinator._repeater_neighbors[PREFIX]["11223344"]
    assert data["secs_ago"] == 100
    assert coordinator.neighbor_age(data) == 1100
    monkeypatch.setattr(mesh.api, "fetch_neighbours", AsyncMock(return_value={
        "neighbours": [], "neighbours_count": 0, "results_count": 0,
    }))
    await coordinator._fetch_repeater_neighbors(CONTACT, "Repeater", PREFIX)
    sensor = MeshCoreNeighborSensor(coordinator, PREFIX, "Repeater", "11223344")
    assert sensor.available
    clock.value = 199000 + NEIGHBOR_STALE_THRESHOLD
    assert not sensor.available
    assert coordinator.neighbor_age(data) == NEIGHBOR_STALE_THRESHOLD + 100
    assert "secs_ago" not in sensor.extra_state_attributes
    # 86400 seconds since last heard is retained, rather than adding downtime twice.
    clock.value = 199000 + 86300
    assert await coordinator._cleanup_stale_neighbors(1) == 0
    clock.value += 1
    assert await coordinator._cleanup_stale_neighbors(1) == 1


@pytest.mark.parametrize("auto_remove,stored", [
    (True, ["at_limit", "recent"]),
    (False, ["at_limit", "past_limit", "recent"]),
])
async def test_poll_skips_a_neighbor_past_the_removal_threshold(mesh, monkeypatch, auto_remove, stored):
    coordinator = mesh.coordinator
    coordinator._auto_cleanup_stale_neighbors = auto_remove
    coordinator._stale_neighbor_days = 7
    monkeypatch.setattr(mesh.api, "fetch_neighbours", AsyncMock(return_value={"neighbours": [
        {"pubkey": "past_limit", "snr": 5, "secs_ago": 7 * 86400 + 1},
        {"pubkey": "at_limit", "snr": 6, "secs_ago": 7 * 86400},
        {"pubkey": "recent", "snr": 7, "secs_ago": 60},
    ]}))
    await coordinator._fetch_repeater_neighbors(CONTACT, "Repeater", PREFIX)
    assert sorted(coordinator._repeater_neighbors[PREFIX]) == stored


async def test_removed_stale_neighbor_stays_out_while_the_repeater_reports_it(mesh, monkeypatch):
    coordinator = mesh.coordinator
    coordinator._auto_cleanup_stale_neighbors = True
    coordinator._stale_neighbor_days = 7
    clock = SimpleNamespace(value=5000000.0)
    monkeypatch.setattr(coordinator_module, "time", SimpleNamespace(time=lambda: clock.value))
    # Stored before the option was on: last heard 30 days before the last poll.
    stored_at = clock.value - 3600
    coordinator._repeater_neighbors[PREFIX] = {
        "old": {"pubkey": "old", "snr": 5, "secs_ago": 30 * 86400, "last_updated": stored_at,
                "seen_timestamps": []},
    }
    fetch = AsyncMock(return_value={"neighbours": [
        {"pubkey": "old", "snr": 5, "secs_ago": 30 * 86400 + 3600},
        {"pubkey": "recent", "snr": 7, "secs_ago": 60},
    ]})
    monkeypatch.setattr(mesh.api, "fetch_neighbours", fetch)

    await coordinator._fetch_repeater_neighbors(CONTACT, "Repeater", PREFIX)
    # The stored entry is kept as it was, for the daily cleanup to remove.
    assert coordinator._repeater_neighbors[PREFIX]["old"]["last_updated"] == stored_at
    assert await coordinator._cleanup_stale_neighbors(7) == 1
    assert sorted(coordinator._repeater_neighbors[PREFIX]) == ["recent"]

    await coordinator._fetch_repeater_neighbors(CONTACT, "Repeater", PREFIX)
    assert fetch.await_count == 2
    assert sorted(coordinator._repeater_neighbors[PREFIX]) == ["recent"]


def _register_neighbor_sensors(hass, entry, neighbor: str) -> list[str]:
    """Register a neighbour's SNR and Seen sensors under the platform's unique ids."""
    registry = er.async_get(hass)
    base = f"{entry.entry_id}_repeater_{PREFIX}_neighbor_{neighbor[:12]}"
    return [
        registry.async_get_or_create(
            "sensor", DOMAIN, f"{base}_{suffix}", config_entry=entry,
            suggested_object_id=f"neighbor_{neighbor[:6]}_{suffix}",
        ).entity_id
        for suffix in ("snr", "seen")
    ]


async def _statistic_ids(hass, entity_ids: list[str]) -> list[str]:
    found = await async_list_statistic_ids(hass, set(entity_ids))
    return sorted(item["statistic_id"] for item in found)


async def test_removing_a_stale_neighbor_clears_its_statistics(recorder_mock, hass, mesh, monkeypatch):
    """Home Assistant keeps a removed entity's statistics unless they are cleared."""
    coordinator = mesh.coordinator
    clock = SimpleNamespace(value=5000000.0)
    monkeypatch.setattr(coordinator_module, "time", SimpleNamespace(time=lambda: clock.value))
    old, recent = "a1" * 16, "b2" * 16
    coordinator._repeater_neighbors[PREFIX] = {
        old: {"pubkey": old, "snr": 5, "secs_ago": 30 * 86400, "last_updated": clock.value,
              "seen_timestamps": []},
        recent: {"pubkey": recent, "snr": 7, "secs_ago": 60, "last_updated": clock.value,
                 "seen_timestamps": []},
    }
    old_ids = _register_neighbor_sensors(hass, mesh.entry, old)
    recent_ids = _register_neighbor_sensors(hass, mesh.entry, recent)
    hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    for entity_id in old_ids + recent_ids:
        async_import_statistics(
            hass,
            {"mean_type": StatisticMeanType.ARITHMETIC, "has_sum": False, "name": None,
             "source": "recorder", "statistic_id": entity_id,
             "unit_class": None, "unit_of_measurement": None},
            [{"start": hour, "mean": 5.0}],
        )
    await async_wait_recording_done(hass)
    assert await _statistic_ids(hass, old_ids + recent_ids) == sorted(old_ids + recent_ids)

    assert await coordinator._cleanup_stale_neighbors(7) == 1
    await async_wait_recording_done(hass)

    registry = er.async_get(hass)
    assert [registry.async_get(entity_id) for entity_id in old_ids] == [None, None]
    # The neighbour that stays keeps its sensors and its statistics.
    assert await _statistic_ids(hass, old_ids + recent_ids) == sorted(recent_ids)


async def test_removing_neighbor_sensors_works_without_the_recorder(hass, mesh):
    coordinator = mesh.coordinator
    entity_ids = _register_neighbor_sensors(hass, mesh.entry, "a1" * 16)
    assert "recorder" not in hass.config.components

    assert coordinator.cleanup_neighbor_entities(PREFIX) == 2

    registry = er.async_get(hass)
    assert [registry.async_get(entity_id) for entity_id in entity_ids] == [None, None]


@pytest.mark.parametrize("slot,label", [(0, "public"), (2, "2")])
async def test_outgoing_empty_channel_uses_fallback(hass, mesh, slot, label):
    coordinator = mesh.coordinator
    coordinator._channel_info[slot] = {"channel_name": ""}
    received = []
    hass.bus.async_listen(EVENT_MESSAGE, lambda event: received.append(event.data))
    await handle_outgoing_message(
        {"message_type": "channel", "message": "hello", "channel_idx": slot,
         "send_timestamp": 1700000000}, coordinator,
    )
    await hass.async_block_till_done()
    assert received[0]["channel"] == label


async def test_channel_select_empty_name_is_unused(mesh):
    mesh.coordinator._channel_info[2] = {"channel_name": ""}
    assert MeshCoreChannelSelect(mesh.coordinator).options[2] == "(unused) (2)"


@pytest.mark.parametrize("connection,address", [
    ("usb", "/dev/ttyUSB0"), ("ble", "AA:BB:CC:DD:EE:FF"), ("tcp", "fixture.invalid:5001"),
])
async def test_connection_failure_reports_transport_address(hass, monkeypatch, connection, address):
    entry = MockConfigEntry(domain=DOMAIN, data={
        "connection_type": connection, "usb_path": "/dev/ttyUSB0",
        "ble_address": "AA:BB:CC:DD:EE:FF", "tcp_host": "fixture.invalid", "tcp_port": 5001,
    })
    api = MagicMock()
    api.connect = AsyncMock(return_value=False)
    monkeypatch.setattr("custom_components.meshcore.RadioSession", lambda **_: api)
    # Replace this module's asyncio reference so HA's own scheduling is unaffected.
    monkeypatch.setattr("custom_components.meshcore.asyncio", SimpleNamespace(sleep=AsyncMock()))
    with pytest.raises(ConfigEntryNotReady, match=address):
        await async_setup_entry(hass, entry)
    assert api.connect.await_count == 3


async def test_new_contact_rearms_even_when_discovery_is_off(hass, mesh, monkeypatch):
    coordinator = mesh.coordinator
    hass.data[DOMAIN].pop(mesh.entry.entry_id)
    hass.data["meshcore_static_path_registered"] = True
    hass.config_entries.async_update_entry(mesh.entry, options={"contact_discovery_mode": "off"})
    monkeypatch.setattr("custom_components.meshcore.RadioSession", lambda **_: mesh.api)
    monkeypatch.setattr("custom_components.meshcore.MeshCoreDataUpdateCoordinator", lambda *a, **k: coordinator)
    monkeypatch.setattr(mesh.api, "connect", AsyncMock(return_value=True))
    monkeypatch.setattr(mesh.api, "ensure_contacts", AsyncMock(return_value=False))
    monkeypatch.setattr(coordinator, "fetch_all_channel_info", AsyncMock())
    monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", AsyncMock())
    monkeypatch.setattr("custom_components.meshcore.MeshCoreMqttUploader", MagicMock(side_effect=RuntimeError("disabled")))
    monkeypatch.setattr("custom_components.meshcore.MeshCoreMapUploader", MagicMock(side_effect=RuntimeError("disabled")))
    assert await async_setup_entry(hass, mesh.entry)
    _disable(coordinator)
    await mesh.radio.emit(EventType.NEW_CONTACT, CONTACT)
    _assert_rearmed(coordinator)
    assert not coordinator._discovered_contacts


async def test_unchanged_edit_save_rearms(recorder_mock, enable_custom_integrations, hass, mesh):
    """Saving Edit Device without changes still resumes an auto-disabled node."""
    coordinator = mesh.coordinator
    _disable(coordinator, "001122334455")

    result = await hass.config_entries.options.async_init(mesh.entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"action": "manage_devices"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"selected_device": "client_001122334455", "device_action": "edit"},
    )
    assert result["step_id"] == "edit_client"
    defaults = {
        marker.schema: marker.default()
        for marker in result["data_schema"].schema
        if hasattr(marker, "default")
    }
    await hass.config_entries.options.async_configure(result["flow_id"], defaults)

    _assert_rearmed(coordinator, "001122334455")


async def test_missing_client_contact_waits_its_interval_and_warns_once(mesh, caplog):
    """A tracked client absent from the contact table is not retried every tick (#369)."""
    from meshcore.events import Event, EventType

    async def exchange(command, *args, **kwargs):
        if command == "get_msg":
            return Event(EventType.NO_MORE_MSGS, {})
        return Event(EventType.OK, {})

    mesh.api.exchange = exchange
    coordinator = mesh.coordinator
    for _ in range(3):
        try:
            await asyncio.wait_for(coordinator._async_update_data(), 5)
        except TimeoutError:
            raise
        except Exception:  # noqa: BLE001 - other steps may fail on the fake radio
            pass

    message = "Could not find contact for client telemetry request: 001122334455"
    assert caplog.text.count(message) == 1
    due = coordinator._next_telemetry_update_times["001122334455"]
    assert due > coordinator._current_time() + 3000


async def test_device_query_updates_the_registered_companion_device(hass, mesh):
    """A device registered before the query answered gets its firmware (#306)."""
    coordinator = mesh.coordinator
    registry = dr.async_get(hass)
    device = registry.async_get_or_create(
        config_entry_id=coordinator.config_entry.entry_id, **coordinator.device_info
    )
    assert (device.sw_version, device.model) == ("Unknown", "Mesh Radio")

    coordinator.device_info.update(sw_version="v1.17.1", model="Heltec V4")
    coordinator._publish_device_info()

    device = registry.async_get(device.id)
    assert (device.sw_version, device.model) == ("v1.17.1", "Heltec V4")


def test_device_helpers_use_the_entry_scoped_registry_api(monkeypatch):
    """Newer Home Assistant gets the entry-scoped lookup and via_device_id."""
    from custom_components.meshcore import utils

    registry = MagicMock()
    registry.async_get_device_by_identifier.return_value = SimpleNamespace(id="hub-id")
    monkeypatch.setattr(utils.dr, "async_get", lambda hass: registry)
    monkeypatch.setattr(
        utils.dr, "DeviceInfo", SimpleNamespace(__annotations__={"via_device_id": str})
    )

    assert utils.via_companion(None, "entry") == {"via_device_id": "hub-id"}
    registry.async_get_device_by_identifier.assert_called_once_with(("meshcore", "entry"), "entry")
    registry.async_get_device.assert_not_called()


def test_device_helpers_fall_back_on_older_home_assistant(monkeypatch):
    from custom_components.meshcore import utils

    registry = MagicMock(spec=["async_get_device"])
    monkeypatch.setattr(utils.dr, "async_get", lambda hass: registry)
    monkeypatch.setattr(utils.dr, "DeviceInfo", SimpleNamespace(__annotations__={}))

    assert utils.via_companion(None, "entry") == {"via_device": ("meshcore", "entry")}
    utils.find_device(None, "entry", "entry_repeater_aa")
    registry.async_get_device.assert_called_once_with(
        identifiers={("meshcore", "entry_repeater_aa")}
    )


async def test_missing_repeater_contact_waits_its_interval_and_warns_once(mesh, monkeypatch, caplog):
    """A tracked repeater absent from the contact table is not retried every tick."""
    monkeypatch.setattr(coordinator_module, "MAX_RANDOM_DELAY", 0)
    monkeypatch.setattr(mesh.api, "contact_by_prefix", lambda prefix: None)
    coordinator = mesh.coordinator
    record = coordinator.settings.repeater_records[0]
    for _ in range(2):
        await coordinator._update_repeater(record)

    message = f"Could not find repeater contact with pubkey_prefix: {PREFIX}"
    assert caplog.text.count(message) == 1
    due = coordinator._next_repeater_update_times[PREFIX]
    assert due >= coordinator._current_time() + 7200 - 5


async def test_neighbor_attributes_do_not_change_with_the_clock(mesh, monkeypatch):
    from datetime import datetime

    """An age in the attributes made every coordinator tick a recorder row (#407)."""
    coordinator = mesh.coordinator
    clock = SimpleNamespace(value=200000.0)
    monkeypatch.setattr(coordinator_module, "time", SimpleNamespace(time=lambda: clock.value))
    coordinator._repeater_neighbors[PREFIX] = {
        "11223344": {"secs_ago": 10, "last_updated": 199990, "snr": 5, "seen_timestamps": [199990]}
    }
    sensor = MeshCoreNeighborSensor(coordinator, PREFIX, "Repeater", "11223344")
    first = dict(sensor.extra_state_attributes)
    clock.value += 300
    assert sensor.extra_state_attributes == first
    assert "secs_ago" not in first and "last_seen" not in first
    assert first["last_updated"] == datetime.fromtimestamp(199990).isoformat()
