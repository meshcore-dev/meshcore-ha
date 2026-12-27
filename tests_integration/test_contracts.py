"""Literal public-contract pins exercised through real HA producers and registries."""

import json
import logging
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final
from unittest.mock import patch

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from meshcore.events import Event, EventType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.meshcore import PLATFORMS, async_setup_entry
from custom_components.meshcore import events as events_module
from custom_components.meshcore.const import DOMAIN
from custom_components.meshcore.coordinator import MeshCoreDataUpdateCoordinator
from custom_components.meshcore.logbook import (
    _collect_incoming_rx_logs,
    handle_channel_message,
    handle_contact_message,
    handle_outgoing_message,
)
from custom_components.meshcore.radio import RadioSession
from custom_components.meshcore.services import async_setup_services
from custom_components.meshcore.utils import create_message_correlation_key
from tests.support.contracts import with_identity
from tests.support.fake_radio import FakeRadio

CONTRACTS: Final = Path(__file__).with_name("contracts")
NOW: Final = 1700000000


def _fixture(name: str) -> Any:
    """Read reviewed expectations; tests never rewrite contract files."""
    return json.loads((CONTRACTS / f"{name}.json").read_text())


def _assert_contract(actual: Any, expected: Any) -> None:
    """Compare recursively, distinguishing bool/int and int/float equality."""
    assert type(actual) is type(expected), (actual, expected)
    if isinstance(expected, dict):
        assert actual.keys() == expected.keys(), (actual, expected)
        for key in expected:
            _assert_contract(actual[key], expected[key])
    elif isinstance(expected, list):
        assert len(actual) == len(expected), (actual, expected)
        for value, wanted in zip(actual, expected, strict=True):
            _assert_contract(value, wanted)
    else:
        assert actual == expected


def _validator(value: Any) -> Any:
    """Render the actual voluptuous validators without unstable object addresses."""
    if isinstance(value, vol.Schema):
        fields = {}
        for marker, validator in value.schema.items():
            if isinstance(marker, vol.Marker):
                name = f"{type(marker).__name__}:{marker.schema}"
                field = {"validator": _validator(validator)}
                if marker.default is not vol.UNDEFINED:
                    field["default"] = marker.default()
                if isinstance(marker, vol.Exclusive):
                    field["group"] = marker.group_of_exclusion
            else:
                name = f"type:{marker.__name__}"
                field = {"validator": _validator(validator)}
            fields[name] = field
        return {"fields": fields, "required": value.required, "extra": value.extra}
    if isinstance(value, (vol.Any, vol.All)):
        return {type(value).__name__: [_validator(v) for v in value.validators]}
    if isinstance(value, vol.Coerce):
        return {"Coerce": value.type.__name__}
    if isinstance(value, vol.Range):
        return {"Range": [value.min, value.max, value.min_included, value.max_included]}
    if isinstance(value, vol.Length):
        return {"Length": [value.min, value.max]}
    if callable(value):
        return f"{value.__module__}.{value.__qualname__}"
    return value


def _legacy(events: list[dict], device_id: str) -> list[dict]:
    """Expect the frozen fields plus the identity of the fixture entry."""
    return with_identity(events, entry_id="contract", device_id=device_id)


def _assert_additive(fired: list[dict], name: str, device_id: str) -> None:
    """Every event of this type carries the fields added since the freeze."""
    fields = _fixture("events_additive")[name]
    assert fired, name
    for event in fired:
        assert set(fields) <= event.keys(), (name, event)
        assert event["device_id"] == device_id
        assert event["entry_id"] == "contract"


def _services(hass: HomeAssistant) -> dict:
    """Read every registered integration service, schema, and response mode."""
    return {
        name: {"schema": _validator(service.schema), "response": service.supports_response.value}
        for name, service in hass.services.async_services()[DOMAIN].items()
    }


@pytest.fixture
async def runtime(hass: HomeAssistant) -> AsyncIterator[SimpleNamespace]:
    """Build a real coordinator around a fixture entry and a hardware-free radio."""
    fixture = _fixture("entry")
    entry = MockConfigEntry(domain=DOMAIN, entry_id="contract", data=fixture["data"])
    entry.add_to_hass(hass)
    radio = FakeRadio()
    await radio.start()
    radio.contacts = {c["public_key"]: c for c in fixture["contacts"]}
    api = RadioSession(
        hass=hass, connection_type="tcp", tcp_host="fixture.invalid", entry=entry
    )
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
    coordinator._contacts = {key[:12]: c for key, c in radio.contacts.items()}
    coordinator._discovered_contacts = {c["public_key"]: c for c in fixture["discovered_contacts"]}
    coordinator._channel_info = {c["channel_idx"]: c for c in fixture["channels"]}
    coordinator._max_channels = 2
    coordinator.data = {"contacts": coordinator.get_all_contacts()}
    hass.data[DOMAIN] = {entry.entry_id: coordinator}
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, entry.entry_id)}
    )
    try:
        yield SimpleNamespace(
            entry=entry,
            radio=radio,
            api=api,
            coordinator=coordinator,
            device_id=device.id,
        )
    finally:
        await coordinator.async_shutdown()
        await api.disconnect()
        await radio.close()
        radio.assert_no_leaked_tasks()


@pytest.fixture
def events(hass: HomeAssistant) -> dict[str, list[dict]]:
    """Capture the real HA bus, with deterministic producer clocks and send IDs."""
    captured = {name: [] for name in {**_fixture("events"), **_fixture("events_additive")}}

    @callback
    def receive(event: Any) -> None:
        """Snapshot event data before a later producer could mutate it."""
        captured[event.event_type].append(dict(event.data))

    for name in captured:
        hass.bus.async_listen(name, receive)
    return captured


@pytest.fixture(autouse=True)
def producer_clock() -> Iterator[None]:
    """Freeze only integration clocks, leaving HA and asyncio scheduling real."""
    with (
        patch("custom_components.meshcore.services.time", SimpleNamespace(time=lambda: NOW)),
        patch(
            "custom_components.meshcore.services.uuid.uuid4",
            return_value=SimpleNamespace(hex="12345678"),
        ),
        patch(
            "custom_components.meshcore.logbook.dt_util",
            SimpleNamespace(utcnow=lambda: datetime.fromtimestamp(NOW, UTC)),
        ),
        patch("custom_components.meshcore.events.time", SimpleNamespace(time=lambda: float(NOW))),
    ):
        yield


async def test_service_contracts(hass: HomeAssistant) -> None:
    """Pin all 15 registrations, including the unusual send_message schema."""
    await async_setup_services(hass)
    _assert_contract(_services(hass), _fixture("services"))


async def test_service_rename_has_teeth(hass: HomeAssistant) -> None:
    """A producer-side service rename must fail the same contract assertion."""
    with patch("custom_components.meshcore.services.SERVICE_SEND_MESSAGE", "send_message_renamed"):
        await async_setup_services(hass)
    with pytest.raises(AssertionError):
        _assert_contract(_services(hass), _fixture("services"))


@pytest.mark.parametrize("actual,expected", [(True, 1), (1, 1.0), ({"extra": 1}, {})])
def test_contract_comparison_rejects_type_and_shape_changes(actual: Any, expected: Any) -> None:
    """Numeric equality and added fields cannot silently weaken the contract pins."""
    with pytest.raises(AssertionError):
        _assert_contract(actual, expected)


async def test_message_and_delivery_contracts(
    hass: HomeAssistant,
    runtime: SimpleNamespace,
    events: dict,
) -> None:
    """Pin incoming direct/channel and outgoing direct/channel/progressive events."""
    coordinator = runtime.coordinator
    handle_contact_message(
        Event(
            EventType.CONTACT_MSG_RECV,
            {
                "pubkey_prefix": "bbbbbbbbbbbb",
                "text": "Hello",
                "path_len": 255,
                "SNR": 7.5,
            },
        ),
        coordinator,
    )
    await handle_channel_message(
        Event(
            EventType.CHANNEL_MSG_RECV,
            {
                "channel_idx": 1,
                "text": "Client: Hello",
                "path_len": 2,
                "SNR": 4.5,
            },
        ),
        coordinator,
    )
    await handle_outgoing_message(
        {
            "message_type": "direct",
            "message": "Hello",
            "receiver": "Client",
            "contact_public_key": "bbbbbbbbbbbb",
            "send_id": "12345678",
            "ack_received": True,
        },
        coordinator,
    )
    key = create_message_correlation_key(1, NOW)
    coordinator._pending_rx_logs[key] = [{"snr": 3.5, "rssi": -90, "path": "aa"}]
    await handle_outgoing_message(
        {
            "message_type": "channel",
            "message": "Hello",
            "channel_idx": 1,
            "send_timestamp": NOW,
            "send_id": "12345678",
        },
        coordinator,
    )
    await hass.async_block_till_done()
    base = events["meshcore_message"][1]
    coordinator._pending_rx_logs[key] = [{"snr": 3.5, "rssi": -90, "path": "aa"}]
    await _collect_incoming_rx_logs(hass, coordinator, key, base)
    await hass.async_block_till_done()
    expected = _fixture("events")
    device_id = runtime.device_id
    incoming_dm, incoming_channel, outgoing_dm, outgoing_channel = expected[
        "meshcore_message"
    ]
    progressive, *_, incoming_update = expected["meshcore_delivery_update"]
    _assert_contract(
        events["meshcore_message"],
        _legacy(
            [
                incoming_dm,
                incoming_channel,
                outgoing_dm,
                # The send is logged the moment the radio takes it, so its
                # reception fields start empty and arrive as delivery updates.
                {
                    **outgoing_channel,
                    "rx_log_data": [],
                    "repeater_count": 0,
                    "collecting": True,
                },
            ],
            device_id,
        ),
    )
    _assert_contract(
        events["meshcore_delivery_update"],
        _legacy(
            [
                # The DM's ACK wait ended.
                {**outgoing_dm, "progressive": False},
                # Three collection passes, then the terminal count.
                progressive,
                progressive,
                progressive,
                {**progressive, "progressive": False},
                incoming_update,
            ],
            device_id,
        ),
    )
    _assert_additive(events["meshcore_message"], "meshcore_message", device_id)
    _assert_additive(
        events["meshcore_delivery_update"], "meshcore_delivery_update", device_id
    )


async def test_dropped_legacy_field_has_teeth(
    hass: HomeAssistant,
    runtime: SimpleNamespace,
    events: dict,
) -> None:
    """A producer that stops sending a frozen field fails the same assertion."""
    real = events_module.fire_message

    def without_hop_count(hass: HomeAssistant, entry: Any, payload: dict) -> None:
        """Emit the direct-message event one legacy field short."""
        real(hass, entry, {k: v for k, v in payload.items() if k != "hop_count"})

    with patch("custom_components.meshcore.logbook.fire_message", without_hop_count):
        handle_contact_message(
            Event(
                EventType.CONTACT_MSG_RECV,
                {
                    "pubkey_prefix": "bbbbbbbbbbbb",
                    "text": "Hello",
                    "path_len": 255,
                    "SNR": 7.5,
                },
            ),
            runtime.coordinator,
        )
    await hass.async_block_till_done()
    expected = _legacy(_fixture("events")["meshcore_message"][:1], runtime.device_id)
    with pytest.raises(AssertionError):
        _assert_contract(events["meshcore_message"], expected)


async def test_service_event_contracts(
    hass: HomeAssistant,
    runtime: SimpleNamespace,
    events: dict,
) -> None:
    """Call actual HA service handlers to capture sent-message and CLI envelopes."""
    radio = runtime.radio
    contact = radio.get_contact_by_key_prefix("bbbbbbbbbbbb")
    radio.script[("send_msg", tuple(sorted(contact.items())), "Hello")] = Event(
        EventType.MSG_SENT, {}
    )
    radio.script[("send_chan_msg", 1, "Hello", (("timestamp", NOW),))] = Event(EventType.OK, {})
    radio.script[("get_bat",)] = Event(EventType.BATTERY, {"level": 50})
    await async_setup_services(hass)
    for service, data in [
        ("send_message", {"pubkey_prefix": "bbbbbbbbbbbb", "message": "Hello"}),
        ("send_channel_message", {"channel_idx": 1, "message": "Hello"}),
        ("execute_command", {"command": "get_bat", "record_to_console": True}),
    ]:
        await hass.services.async_call(
            DOMAIN, service, {"entry_id": "contract", **data}, blocking=True
        )
        await hass.async_block_till_done()
    expected = _fixture("events")
    device_id = runtime.device_id
    sent_dm, sent_channel = expected["meshcore_message_sent"]
    _assert_contract(
        events["meshcore_message_sent"],
        _legacy(
            # The DM is announced when the radio takes it and again when the
            # ACK wait ends; the channel send is announced once.
            [{**sent_dm, "progressive": True}, sent_dm, sent_channel],
            device_id,
        ),
    )
    _assert_contract(
        events["meshcore_cli_response"],
        [
            {**event, "resolved_entry_id": "contract"}
            for event in _legacy(expected["meshcore_cli_response"], device_id)
        ],
    )
    _assert_additive(events["meshcore_message_sent"], "meshcore_message_sent", device_id)
    _assert_additive(events["meshcore_cli_response"], "meshcore_cli_response", device_id)


@pytest.mark.parametrize(("message_id", "acked"), [("0007", True), (0, False)])
async def test_direct_message_id(
    hass: HomeAssistant,
    runtime: SimpleNamespace,
    events: dict,
    message_id: str | int,
    acked: bool,
) -> None:
    """Both sent events echo the caller's ID while the radio gets only the text."""
    await async_setup_services(hass)
    prefix = "bbbbbbbbbbbb"
    contact = runtime.radio.get_contact_by_key_prefix(prefix)
    key = runtime.radio.key("send_msg", contact, "Hello")
    runtime.radio.script[key] = Event(EventType.MSG_SENT, {"expected_ack": "1234"})
    ack = Event(EventType.ACK, {"code": "1234"}) if acked else None
    with patch.object(runtime.api, "wait_for", return_value=ack):
        await hass.services.async_call(
            DOMAIN,
            "send_message",
            {"pubkey_prefix": prefix, "message": "Hello", "message_id": message_id},
            blocking=True,
        )
        await hass.async_block_till_done()

    assert runtime.radio.calls.count(key) == 1
    initial, final = events["meshcore_message_sent"]
    assert initial["progressive"] is True
    assert final["ack_received"] is acked
    for payload in (initial, final):
        _assert_contract(payload["message_id"], message_id)
        assert payload["send_id"] == "12345678"


@pytest.mark.parametrize("message_id", ["", "x" * 129, True, 1.5, None])
async def test_invalid_direct_message_id(hass: HomeAssistant, message_id: Any) -> None:
    """Reject invalid IDs before sending."""
    await async_setup_services(hass)
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN,
            "send_message",
            {"pubkey_prefix": "bbbbbbbbbbbb", "message": "Hello", "message_id": message_id},
            blocking=True,
        )


async def test_message_optional_fields_and_fallbacks(
    hass: HomeAssistant,
    runtime: SimpleNamespace,
    events: dict,
) -> None:
    """Freeze omitted optional fields and both outgoing correlation fallbacks."""
    coordinator = runtime.coordinator
    handle_contact_message(
        Event(
            EventType.CONTACT_MSG_RECV,
            {
                "pubkey_prefix": "eeeeeeeeeeee",
                "text": "Hello",
                "path_len": -1,
            },
        ),
        coordinator,
    )
    await handle_channel_message(
        Event(
            EventType.CHANNEL_MSG_RECV,
            {
                "channel_idx": 0,
                "text": "Hello",
                "path_len": 255,
            },
        ),
        coordinator,
    )
    await handle_outgoing_message(
        {
            "message_type": "direct",
            "message": "Hello",
            "receiver": "Client",
            "contact_public_key": "bbbbbbbbbbbb",
        },
        coordinator,
    )
    await handle_outgoing_message(
        {
            "message_type": "channel",
            "message": "Hello",
            "channel_idx": 0,
        },
        coordinator,
    )
    with patch(
        "custom_components.meshcore.logbook.create_message_correlation_key",
        side_effect=ValueError("fixture error"),
    ):
        await handle_outgoing_message(
            {
                "message_type": "channel",
                "message": "Hello",
                "channel_idx": 0,
                "send_timestamp": NOW,
            },
            coordinator,
        )
    await hass.async_block_till_done()
    _assert_contract(
        events["meshcore_message"], _legacy(_fixture("message_fallbacks"), runtime.device_id)
    )


async def test_connection_event_contracts(
    hass: HomeAssistant,
    runtime: SimpleNamespace,
    events: dict,
) -> None:
    """Use the actual API connect, link-loss callback, and disconnect producers."""
    radio = runtime.radio
    radio.script[("send_appstart",)] = Event(EventType.SELF_INFO, {"name": "Hub"})
    with (
        patch("custom_components.meshcore.radio.MeshCore.create_tcp", return_value=radio),
        patch("custom_components.meshcore.radio.time", SimpleNamespace(time=lambda: NOW)),
    ):
        radio.script[("set_time", NOW)] = Event(EventType.OK, {})
        assert await runtime.api.connect()
        await radio.drop_link()
        await runtime.api.disconnect()
    await hass.async_block_till_done()
    expected = _fixture("events")
    device_id = runtime.device_id
    _assert_contract(
        events["meshcore_connected"], _legacy(expected["meshcore_connected"], device_id)
    )
    _assert_contract(
        events["meshcore_disconnected"], _legacy(expected["meshcore_disconnected"], device_id)
    )
    _assert_additive(events["meshcore_connected"], "meshcore_connected", device_id)
    _assert_additive(events["meshcore_disconnected"], "meshcore_disconnected", device_id)


async def test_raw_event_contracts(
    hass: HomeAssistant,
    runtime: SimpleNamespace,
    events: dict,
) -> None:
    """Install the real setup closure and dispatch through it, including fallback."""
    hass.data[DOMAIN].pop("contract")
    hass.data["meshcore_static_path_registered"] = True
    coordinator = runtime.coordinator
    with (
        patch("custom_components.meshcore.RadioSession", return_value=runtime.api),
        patch.object(runtime.api, "connect", return_value=True),
        patch("custom_components.meshcore.MeshCoreDataUpdateCoordinator", return_value=coordinator),
        patch.object(coordinator._store, "async_load", return_value={}),
        patch.object(coordinator, "fetch_all_channel_info", return_value=None),
        patch.object(coordinator, "async_load_neighbor_data", return_value=None),
        patch.object(coordinator, "async_reconcile_discovered_for_mode", return_value=None),
        patch(
            "custom_components.meshcore.MeshCoreMqttUploader", side_effect=RuntimeError("disabled")
        ),
        patch(
            "custom_components.meshcore.MeshCoreMapUploader", side_effect=RuntimeError("disabled")
        ),
        patch.object(hass.config_entries, "async_forward_entry_setups", return_value=None),
    ):
        assert await async_setup_entry(hass, runtime.entry)
    await runtime.radio.emit(EventType.BATTERY, {"level": 50, "raw": b"\x01\x02"})
    with patch(
        "custom_components.meshcore.sanitize_event_data", side_effect=ValueError("fixture error")
    ):
        await runtime.radio.emit(EventType.BATTERY, {"level": 50})
    await hass.async_block_till_done()
    _assert_contract(
        events["meshcore_raw_event"],
        _legacy(_fixture("events")["meshcore_raw_event"], runtime.device_id),
    )
    _assert_additive(events["meshcore_raw_event"], "meshcore_raw_event", runtime.device_id)


async def test_entity_contracts(
    recorder_mock: Any,
    enable_custom_integrations: Any,
    hass: HomeAssistant,
    runtime: SimpleNamespace,
) -> None:
    """Register every entity from the fixture via the real HA platform lifecycle."""
    runtime.entry.mock_state(hass, ConfigEntryState.LOADED)
    with patch.object(
        runtime.coordinator, "_async_update_data", return_value=runtime.coordinator.data
    ):
        await hass.config_entries.async_forward_entry_setups(runtime.entry, PLATFORMS)
        await hass.async_block_till_done()
        for idx in (0, 1):
            await runtime.radio.emit(
                EventType.CHANNEL_MSG_RECV,
                {
                    "channel_idx": idx,
                    "text": "Client: Hello",
                    "path_len": 0,
                },
            )
        await hass.async_block_till_done()
        actual = {
            entity.entity_id: entity.unique_id
            for entity in er.async_entries_for_config_entry(er.async_get(hass), "contract")
        }
        _assert_contract(actual, _fixture("entities"))
        await hass.config_entries.async_unload_platforms(runtime.entry, PLATFORMS)
