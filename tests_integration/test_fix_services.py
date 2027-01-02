"""Regression coverage for CLI safety, routing, trace and contact services."""

import asyncio
import logging
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from meshcore.events import Event, EventType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.meshcore.const import DOMAIN
from custom_components.meshcore.coordinator import MeshCoreDataUpdateCoordinator
from custom_components.meshcore.events import REDACTED
from custom_components.meshcore.services import _COMMAND_OPS, async_setup_services
from tests.support.fake_radio import FakeRadio
from tests.support.session import StubSession


@pytest.fixture
async def services(hass):
    """Use a real coordinator and HA registry with scripted radio commands."""
    entry = MockConfigEntry(domain=DOMAIN, entry_id="services", data={
        "traffic_policy": "governed", "contact_discovery_mode": "full",
    })
    entry.add_to_hass(hass)
    radio = FakeRadio()
    await radio.start()
    radio.script[("set_flood_scope", None)] = Event(EventType.OK, {})
    api = StubSession(radio, connected=True)
    coordinator = MeshCoreDataUpdateCoordinator(
        hass, logging.getLogger(__name__), DOMAIN, timedelta(seconds=30), api, entry
    )
    coordinator.record_cli_console = MagicMock(wraps=coordinator.record_cli_console)
    coordinator._save_discovered_contacts = MagicMock()
    coordinator._publish_contacts = MagicMock()
    hass.data[DOMAIN] = {entry.entry_id: coordinator}
    await async_setup_services(hass)
    yield SimpleNamespace(entry=entry, radio=radio, api=api, coordinator=coordinator)
    await coordinator.async_shutdown()
    await radio.close()


async def _call(hass, service, data, response=False):
    return await hass.services.async_call(
        DOMAIN, service, data, blocking=True, return_response=response
    )


@pytest.mark.parametrize("outcome", [Event(EventType.ERROR, {}), None, TimeoutError(), OSError(), Event(EventType.BATTERY, {})])
async def test_channel_scope_failure_never_sends(hass, services, outcome):
    services.api.exchange = AsyncMock(side_effect=[outcome, Event(EventType.OK, {})])
    with pytest.raises(HomeAssistantError, match="Message not sent"):
        await _call(hass, "send_channel_message", {"channel_idx": 0, "message": "synthetic", "scope": "test-a"})
    assert [c.args for c in services.api.exchange.await_args_list] == [
        ("set_flood_scope", "test-a"), ("set_flood_scope", None),
    ]


@pytest.mark.parametrize("outcome", [Event(EventType.ERROR, {}), None, TimeoutError(), OSError()])
async def test_reset_failure_preserves_success_and_warns(hass, services, outcome):
    events, failures = [], []
    hass.bus.async_listen("meshcore_message_sent", lambda e: events.append(e.data))
    hass.bus.async_listen("meshcore_message_send_failed", lambda e: failures.append(e.data))
    services.api.exchange = AsyncMock(side_effect=[Event(EventType.OK, {}), Event(EventType.OK, {}), outcome])
    with patch("homeassistant.components.persistent_notification.async_create") as notify:
        await _call(hass, "send_channel_message", {"channel_idx": 0, "message": "synthetic", "scope": "test-a"})
    await hass.async_block_till_done()
    assert [e["message"] for e in events] == ["synthetic"]
    assert not failures
    notify.assert_called_once()
    assert "do not resend" in notify.call_args.args[1]
    assert [c.args[0] for c in services.api.exchange.await_args_list].count("send_chan_msg") == 1


async def test_failed_reset_cannot_leak_into_next_global_send(hass, services):
    ok = Event(EventType.OK, {})
    services.api.exchange = AsyncMock(side_effect=[ok, ok, None, None, ok])
    await _call(hass, "send_channel_message", {"channel_idx": 0, "message": "first", "scope": "test-a"})
    with pytest.raises(HomeAssistantError, match="Message not sent"):
        await _call(hass, "send_channel_message", {"channel_idx": 0, "message": "second"})
    assert [c.args[:2] for c in services.api.exchange.await_args_list] == [
        ("set_flood_scope", "test-a"), ("send_chan_msg", 0), ("set_flood_scope", None),
        ("set_flood_scope", None), ("set_flood_scope", None),
    ]


async def test_send_error_is_not_hidden_by_reset_error(hass, services):
    services.api.exchange = AsyncMock(side_effect=[Event(EventType.OK, {}), HomeAssistantError("original send failure"), OSError("reset")])
    with pytest.raises(HomeAssistantError, match="original send failure"):
        await _call(hass, "send_channel_message", {"channel_idx": 0, "message": "synthetic", "scope": "test-a"})
    assert services.api.exchange.await_count == 3


async def test_scope_cancellation_cleans_up_without_sending(hass, services):
    services.api.exchange = AsyncMock(side_effect=[asyncio.CancelledError(), Event(EventType.OK, {})])
    with pytest.raises(asyncio.CancelledError):
        await _call(hass, "send_channel_message", {"channel_idx": 0, "message": "synthetic", "scope": "test-a"})
    assert [c.args for c in services.api.exchange.await_args_list] == [
        ("set_flood_scope", "test-a"), ("set_flood_scope", None),
    ]


@pytest.mark.parametrize("scope", [None, "test-b", "*"])
async def test_channel_scope_is_confirmed_and_reset(hass, services, scope):
    services.api.exchange = AsyncMock(return_value=Event(EventType.OK, {}))
    data = {"channel_idx": 0, "message": "synthetic"}
    if scope is not None:
        data["scope"] = scope
    with patch("homeassistant.components.persistent_notification.async_dismiss") as dismiss:
        await _call(hass, "send_channel_message", data)
    assert [c.args[:2] for c in services.api.exchange.await_args_list] == [
        ("set_flood_scope", scope), ("send_chan_msg", 0), ("set_flood_scope", None),
    ]
    dismiss.assert_called_once_with(hass, "meshcore_scope_reset_services")


async def test_send_cancellation_still_resets_scope(hass, services):
    services.api.exchange = AsyncMock(side_effect=[Event(EventType.OK, {}), asyncio.CancelledError(), Event(EventType.OK, {})])
    with pytest.raises(asyncio.CancelledError):
        await _call(hass, "send_channel_message", {"channel_idx": 0, "message": "synthetic", "scope": "test-a"})
    assert services.api.exchange.await_args_list[-1].args == ("set_flood_scope", None)


async def test_set_error_survives_failed_cleanup(hass, services):
    services.api.exchange = AsyncMock(side_effect=[None, OSError("cleanup failed")])
    with pytest.raises(HomeAssistantError, match="Message not sent"):
        await _call(hass, "send_channel_message", {"channel_idx": 0, "message": "synthetic", "scope": "test-a"})
    assert services.api.exchange.await_count == 2


async def test_competing_channel_scopes_stay_in_their_transactions(hass, services, monkeypatch):
    from custom_components.meshcore.radio import RadioSession

    monkeypatch.setattr("custom_components.meshcore.services.time.time", lambda: 1700000000)
    api = RadioSession(hass=hass, connection_type="tcp", tcp_host="fixture.invalid")
    api._mesh_core = services.radio
    api._connected = True
    services.coordinator.api = api
    async def accepted():
        await asyncio.sleep(0)
        return Event(EventType.OK, {})
    for scope in ("test-a", "test-b"):
        services.radio.script[("set_flood_scope", scope)] = accepted
        services.radio.script[services.radio.key("send_chan_msg", 0, scope, timestamp=1700000000)] = Event(EventType.OK, {})
    await asyncio.gather(*(
        _call(hass, "send_channel_message", {"channel_idx": 0, "message": scope, "scope": scope})
        for scope in ("test-a", "test-b")
    ))
    assert [c[:2] for c in services.radio.calls] == [
        ("set_flood_scope", "test-a"), ("send_chan_msg", 0), ("set_flood_scope", None),
        ("set_flood_scope", "test-b"), ("send_chan_msg", 0), ("set_flood_scope", None),
    ]


def _helper(hass, entry, suffix, state, attributes=None, domain="select"):
    entity = er.async_get(hass).async_get_or_create(
        domain, DOMAIN, f"{entry.entry_id}_{suffix}", config_entry=entry
    )
    hass.states.async_set(entity.entity_id, state, attributes)
    return entity


@pytest.mark.parametrize("ui", [False, True])
@pytest.mark.parametrize("expose", [False, True])
@pytest.mark.parametrize("command,payload", [
    ("export_private_key", {"private_key": b"secret"}),
    ("get_channel 0", {"channel_secret": b"secret"}),
    ("get_channel 1", {"channels": [{"secret": "channelvalue"}]}),
])
async def test_console_secrets(hass, services, ui, expose, command, payload):
    hass.config_entries.async_update_entry(services.entry, options={"expose_secrets": expose})
    services.coordinator.update_telemetry_settings(services.entry)
    name, *args = command.split()
    services.radio.script[(name, *(int(arg) for arg in args))] = Event(EventType.OK, payload)
    events = []
    hass.bus.async_listen("meshcore_cli_response", lambda event: events.append(event.data))
    data = {"record_to_console": True}
    if ui:
        _helper(hass, services.entry, "command_input", command, domain="text")
    else:
        data["command"] = command
    response = await _call(hass, "execute_command_ui" if ui else "execute_command", data, True)
    await hass.async_block_till_done()
    recorded = services.coordinator.record_cli_console.call_args.args[1]
    assert events[-1]["response"] == recorded
    assert services.coordinator.cli_console_history[-1]["response"] == recorded
    real = "736563726574" if command != "get_channel 1" else "channelvalue"
    assert real in str(response)
    assert (real in str(recorded)) is expose
    assert (REDACTED in str(recorded)) is not expose


@pytest.mark.parametrize("payload", [None, {}, {"error_code": 2, "code_string": "bad"}, {"reason": "bad"}])
async def test_firmware_error_is_error(hass, services, payload):
    services.radio.script[("get_time",)] = Event(EventType.ERROR, payload)
    events = []
    hass.bus.async_listen("meshcore_cli_response", lambda event: events.append(event.data))
    result = await _call(hass, "execute_command", {
        "command": "get_time", "record_to_console": True,
    }, True)
    await hass.async_block_till_done()
    assert result["error"] == "rejected"
    assert all(result[key] == value for key, value in (payload or {}).items())
    assert events[-1]["is_error"] is True
    assert services.coordinator.record_cli_console.call_args.args[2] is True


@pytest.mark.parametrize("command", sorted(_COMMAND_OPS))
@pytest.mark.parametrize("routed", [False, True])
async def test_mesh_commands_metered(hass, services, command, routed):
    contact = {"public_key": "ab" * 32, "out_path_len": 0 if routed else -1,
               "out_path_hash_mode": 0 if routed else -1}
    services.coordinator.require_mesh_budget = MagicMock()
    services.api.contacts[contact["public_key"]] = contact
    non_contact = {"send_advert", "send_chan_msg", "send_trace", "send_control_data", "send_node_discover_req"}
    argument = contact if command in non_contact else contact["public_key"]
    # Resolve targets through the same contact lookup as production.
    services.radio.script[services.radio.key(command, contact)] = Event(EventType.OK, {})
    result = await _call(hass, "execute_command", {"command": f"{command}({argument!r})"}, True)
    assert result == {"event": EventType.OK.value, "command": command}
    assert services.radio.calls[-1] == services.radio.key(command, contact)
    messages = {"send_msg", "send_cmd", "send_msg_with_retry", "send_trace"}
    floods = {"send_advert", "share_contact", "send_chan_msg", "send_path_discovery",
              "send_path_discovery_sync", "send_node_discover_req", "send_control_data"}
    lane = (
        "flood"
        if command in floods or not routed
        else "messages"
        if command in messages
        else "direct"
    )
    services.coordinator.require_mesh_budget.assert_called_once_with(lane, contact)


async def test_legacy_and_local_commands_unmetered(hass, services):
    services.coordinator.apply_traffic_policy("legacy")
    budget = services.coordinator._rate_limiter
    budget.try_consume = MagicMock()
    services.radio.script[("send_chan_msg", 0, "hello")] = Event(EventType.OK, {})
    await _call(hass, "execute_command", {"command": "send_chan_msg 0 hello"}, True)
    budget.try_consume.assert_not_called()
    services.coordinator.require_mesh_budget = MagicMock()
    services.radio.script[("get_time",)] = Event(EventType.OK, {"time": 1})
    await _call(hass, "execute_command", {"command": "get_time"}, True)
    services.coordinator.require_mesh_budget.assert_not_called()


@pytest.mark.parametrize("service", ["add_selected_contact", "remove_selected_contact", "remove_discovered_contact"])
async def test_contact_helpers_refuse_ambiguous_entry(hass, services, service):
    hass.data[DOMAIN]["other"] = SimpleNamespace(api=StubSession(connected=True))
    with pytest.raises(HomeAssistantError, match="ambiguous_config_entry"):
        await _call(hass, service, {})
    assert not services.radio.calls


@pytest.mark.parametrize("prefix_len", [2, 6, 12, 20, 64])
async def test_remove_discovered_resolves_entity_and_tracking(hass, services, prefix_len):
    key = "ab" * 32
    services.api.contacts_reported_at = 1.0  # the node's contact list was read
    services.coordinator._discovered_contacts[key] = {"public_key": key}
    services.coordinator.tracked_diagnostic_binary_contacts.add(key)
    entity = _helper(hass, services.entry, f"contact_{key[:12]}", "off", domain="binary_sensor")
    await _call(hass, "remove_discovered_contact", {"pubkey_prefix": key[:prefix_len]})
    assert key not in services.coordinator._discovered_contacts
    assert key not in services.coordinator.tracked_diagnostic_binary_contacts
    assert er.async_get(hass).async_get(entity.entity_id) is None


@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize("threshold", [None, 30])
async def test_clear_preserves_added_and_sweeps_orphans(hass, services, empty, threshold):
    added, discovered, orphan = (pair * 32 for pair in ("aa", "bb", "cc"))
    contact = {"public_key": added, "added_to_node": True}
    services.coordinator._contacts[added[:12]] = contact
    services.api.contacts_reported_at = 1.0  # the node's contact list was read
    if not empty:
        services.coordinator._discovered_contacts.update({added: contact, discovered: {"public_key": discovered}})
    services.coordinator.tracked_diagnostic_binary_contacts.update({added, discovered})
    entities = {key: _helper(hass, services.entry, f"contact_{key[:12]}", "off", domain="binary_sensor")
                for key in (added, orphan, *(() if empty else (discovered,)))}
    data = {} if threshold is None else {"days_threshold": threshold}
    await _call(hass, "clear_discovered_contacts", data)
    registry = er.async_get(hass)
    assert registry.async_get(entities[added].entity_id)
    assert added in services.coordinator.tracked_diagnostic_binary_contacts
    assert registry.async_get(entities[orphan].entity_id) is None
    if not empty:
        assert registry.async_get(entities[discovered].entity_id) is None
        assert discovered not in services.coordinator.tracked_diagnostic_binary_contacts


@pytest.mark.parametrize("width", [1, 2, 3, 4])
@pytest.mark.parametrize("discover", [False, True])
async def test_trace_hash_widths(hass, services, width, discover):
    key = "ab" * 32
    path = "11" + "00" * (width - 1) + "22" + "00" * (width - 1)
    contact = {"public_key": key, "added_to_node": True, "out_path_len": -1 if discover else 2,
               "out_path_hash_mode": width - 1, "out_path": path}
    services.api.contacts[key] = contact
    services.api.path_discovery = AsyncMock(return_value=(Event(EventType.OK, {}), Event(
        EventType.PATH_RESPONSE, {"out_path_len": 2, "out_path_hash_len": width, "out_path": path})))
    services.api.exchange = AsyncMock(return_value=Event(EventType.OK, {}))
    services.api.wait_for = AsyncMock(return_value=None)
    await _call(hass, "trace", {"pubkey_prefix": key[:6]}, True)
    assert services.api.exchange.call_args.args[-1] == bytes.fromhex("1122ab2211")


@pytest.mark.parametrize("requested,expected", [(1, 5), (10, 10), (120, 60)])
async def test_trace_wait_bounds(hass, services, requested, expected):
    key = "ab" * 32
    services.api.contacts[key] = {"public_key": key, "added_to_node": True, "out_path_len": 0}
    services.api.self_info = {"suggested_timeout": 59000}
    services.api.exchange = AsyncMock(return_value=Event(EventType.OK, {}))
    services.api.wait_for = AsyncMock(return_value=None)
    await _call(hass, "trace", {"pubkey_prefix": key[:6], "timeout": requested}, True)
    assert services.api.wait_for.call_args.args[-1] == expected


async def test_ui_message_returns_success(hass, services, monkeypatch):
    monkeypatch.setattr("custom_components.meshcore.services.time.time", lambda: 1700000000)
    _helper(hass, services.entry, "recipient_type", "Channel")
    _helper(hass, services.entry, "channel_select", "Public", {"channel_idx": 0})
    _helper(hass, services.entry, "message_input", "hello", domain="text")
    services.radio.script[services.radio.key("send_chan_msg", 0, "hello", timestamp=1700000000)] = Event(EventType.MSG_SENT, {})
    assert await _call(hass, "send_ui_message", {}, True) == {"success": True}
    assert services.radio.calls == [
        ("set_flood_scope", None),
        services.radio.key("send_chan_msg", 0, "hello", timestamp=1700000000),
        ("set_flood_scope", None),
    ]


@pytest.mark.parametrize("service,helper,command", [
    ("add_selected_contact", "discovered_contact_select", "add_contact"),
    ("remove_selected_contact", "added_contact_select", "remove_contact"),
    ("remove_discovered_contact", "discovered_contact_select", None),
])
@pytest.mark.parametrize("multiple", [False, True])
async def test_contact_helper_uses_resolved_entry(hass, services, service, helper, command, multiple):
    key = "ab" * 32
    contact = {"public_key": key}
    services.coordinator._discovered_contacts[key] = contact
    services.api.contacts[key] = contact
    _helper(hass, services.entry, helper, f"Node ({key[:12]})")
    if multiple:
        other = MockConfigEntry(domain=DOMAIN, entry_id="other")
        other.add_to_hass(hass)
        _helper(hass, other, helper, "Other (cccccccccccc)")
        # Put the other entry first so implicit radio selection would be wrong.
        hass.data[DOMAIN] = {"other": SimpleNamespace(api=StubSession(connected=True)),
                             services.entry.entry_id: services.coordinator}
    if command:
        services.radio.script[services.radio.key(command, contact)] = Event(EventType.ERROR, {})
    data = {"entry_id": services.entry.entry_id} if multiple else {}
    await _call(hass, service, data)
    if command:
        assert services.radio.calls[-1] == services.radio.key(command, contact)
    else:
        assert not services.coordinator._discovered_contacts


async def test_discovered_ambiguous_prefix_does_not_remove(hass, services):
    keys = ["ab" * 32, "ab" + "cd" * 31]
    services.coordinator._discovered_contacts.update({key: {"public_key": key} for key in keys})
    with pytest.raises(ServiceValidationError):
        await _call(hass, "remove_discovered_contact", {"pubkey_prefix": "ab"})
    assert set(services.coordinator._discovered_contacts) == set(keys)


@pytest.mark.parametrize("expose", [False, True])
async def test_structured_get_channels_already_hides_secrets(hass, services, expose):
    hass.config_entries.async_update_entry(services.entry, options={"expose_secrets": expose})
    services.coordinator.update_telemetry_settings(services.entry)
    services.coordinator._max_channels = 1
    services.coordinator._channel_info = {0: {"channel_name": "Public", "channel_secret": "secretvalue"}}
    result = await _call(hass, "get_channels", {}, True)
    assert "secretvalue" not in str(result)
    assert result["channels"][0]["shared_secret_present"] is True


async def test_channel_message_over_the_firmware_limit_is_refused(hass, services):
    services.api.self_info = {"name": "Gorsag"}
    failed = []
    hass.bus.async_listen("meshcore_message_send_failed", lambda event: failed.append(event.data))
    sent = lambda: [call[2] for call in services.radio.calls if call[0] == "send_chan_msg"]  # noqa: E731

    await _call(hass, "send_channel_message", {"channel_idx": 1, "message": "ł" * 76})
    assert sent() == ["ł" * 76]

    with pytest.raises(ServiceValidationError):
        await _call(hass, "send_channel_message", {"channel_idx": 1, "message": "ł" * 76 + "x"})
    await hass.async_block_till_done()
    assert sent() == ["ł" * 76]
    assert [e["detail"] for e in failed if e["reason"] == "too_long"] == ["153 bytes, limit 152"]


def _chan_sent(services):
    return [call[2] for call in services.radio.calls if call[0] == "send_chan_msg"]


def _script_channel_send(services, channel_idx, text, timestamp):
    """Answer the one send this text will make, so the sent event can fire."""
    services.radio.script[
        services.radio.key("send_chan_msg", channel_idx, text, timestamp=timestamp)
    ] = Event(EventType.OK, {})


async def test_channel_truncate_sends_the_text_cut_to_the_budget(hass, services, freezer):
    services.api.self_info = {"name": "Gorsag"}
    freezer.move_to("2026-10-27 12:00:00+00:00")
    # "Gorsag: " costs 8 bytes of the firmware's 160, leaving 152 for the text.
    _script_channel_send(services, 1, "x" * 152, int(time.time()))
    sent_events = []
    hass.bus.async_listen("meshcore_message_sent", lambda event: sent_events.append(event.data))

    await _call(
        hass,
        "send_channel_message",
        {"channel_idx": 1, "message": "x" * 200, "truncate": True},
    )
    await hass.async_block_till_done()

    assert _chan_sent(services) == ["x" * 152]
    assert [(e["message"], e["truncated"]) for e in sent_events] == [("x" * 152, True)]


async def test_channel_truncate_never_splits_a_character(hass, services):
    services.api.self_info = {"name": "Gorsag"}

    # 152 bytes of budget does not divide by the 2 bytes of "l stroke", so the
    # cut lands inside a character. The result is one byte short of the budget
    # rather than invalid UTF-8 the firmware would reject.
    await _call(
        hass,
        "send_channel_message",
        {"channel_idx": 1, "message": "\u0142" * 100, "truncate": True},
    )
    await hass.async_block_till_done()

    assert _chan_sent(services) == ["\u0142" * 76]
    assert len(("\u0142" * 76).encode()) == 152


async def test_channel_truncate_leaves_a_fitting_message_alone(hass, services, freezer):
    services.api.self_info = {"name": "Gorsag"}
    freezer.move_to("2026-10-27 12:00:00+00:00")
    _script_channel_send(services, 1, "short", int(time.time()))
    sent_events = []
    hass.bus.async_listen("meshcore_message_sent", lambda event: sent_events.append(event.data))

    await _call(
        hass,
        "send_channel_message",
        {"channel_idx": 1, "message": "short", "truncate": True},
    )
    await hass.async_block_till_done()

    assert _chan_sent(services) == ["short"]
    assert [e["truncated"] for e in sent_events] == [False]


async def test_direct_message_over_the_firmware_limit_is_refused(hass, services):
    contact = {"public_key": "ab" * 32, "adv_name": "PeerNode",
               "out_path_len": 0, "out_path_hash_mode": 0}
    services.api.contacts[contact["public_key"]] = contact
    # An empty payload carries no expected_ack, so no ACK wait is scheduled.
    services.radio.script[services.radio.key("send_msg", contact, "x" * 160)] = Event(
        EventType.OK, {}
    )
    failed = []
    hass.bus.async_listen("meshcore_message_send_failed", lambda event: failed.append(event.data))
    sent = lambda: [call[2] for call in services.radio.calls if call[0] == "send_msg"]  # noqa: E731

    # A direct message carries no name prefix, so the whole 160 bytes are text.
    await _call(hass, "send_message", {"pubkey_prefix": contact["public_key"][:12],
                                       "message": "x" * 160})
    await hass.async_block_till_done()
    assert sent() == ["x" * 160]

    # One byte more is refused here rather than by the radio, which would
    # report it as a full contact table.
    with pytest.raises(ServiceValidationError):
        await _call(hass, "send_message", {"pubkey_prefix": contact["public_key"][:12],
                                           "message": "x" * 161})
    await hass.async_block_till_done()

    assert sent() == ["x" * 160]
    assert [(e["message_type"], e["detail"]) for e in failed if e["reason"] == "too_long"] == [
        ("direct", "161 bytes, limit 160")
    ]
