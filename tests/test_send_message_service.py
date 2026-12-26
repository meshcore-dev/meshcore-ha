"""Regression test for the outgoing-DM stale ``device`` fix in services.py.

A direct message sent via ``meshcore.send_message`` *with* an ``entry_id``
argument used to fire the ``meshcore_message_sent`` event with a stale
``device`` field. The deferred ACK-wait task read the loop variable
``config_entry_id`` at execution time, by which point the send-loop had
advanced past the sending coordinator to a trailing non-coordinator key, so
``device`` no longer identified the sender and the downstream handler dropped
the event. The fix binds the loop-scoped values by value at task-creation
time (default arguments on the nested coroutine).

This test drives the real ``async_send_message_service`` against a multi-key
``hass.data[DOMAIN]`` (a coordinator followed by a trailing bookkeeping key)
and runs the deferred coroutine only after the send-loop has fully advanced,
asserting the fired event carries the *sending* coordinator's entry id.
"""
import asyncio
import importlib.util
import os
import sys
from inspect import isawaitable
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from tests.support.modules import load_module
from tests.support.session import StubSession

# Load the pure-Python policy modules from source so service lane decisions use
# the real message/flood constants and classifier, regardless of test order.
load_module("const")
load_module("rate_limiter")
load_module("config")
if "homeassistant.util" not in sys.modules:
    util_stub = MagicMock()
    util_stub.slugify = lambda value: value
    sys.modules["homeassistant.util"] = util_stub
load_module("utils")
load_module("traffic")
_LOGBOOK = load_module("logbook")

# Load services.py directly (same pattern as test_services_parsing.py) so the
# relative imports resolve against the mocked sys.modules entries in conftest.
_SERVICES_PATH = os.path.join(
    os.path.dirname(os.path.dirname(__file__)),
    "custom_components", "meshcore", "services.py",
)
_spec = importlib.util.spec_from_file_location(
    "custom_components.meshcore.services", _SERVICES_PATH
)
_module = importlib.util.module_from_spec(_spec)
_module.__package__ = "custom_components.meshcore"
_spec.loader.exec_module(_module)

# Another unit-tier module re-stubs homeassistant.exceptions at import time, so
# depending on collection order this module can be loaded with a MagicMock in
# place of the exception class its error paths catch. Pin a real one.
if not isinstance(_module.HomeAssistantError, type):
    _module.HomeAssistantError = type("HomeAssistantError", (Exception,), {})

# Another unit-tier module may replace EventType with its own minimal enum that
# has no ACK member. Keep the module's existing ERROR value and add ACK.
if not hasattr(_module.EventType, "ACK"):
    _module.EventType = SimpleNamespace(
        ACK="ack",
        ERROR=_module.EventType.ERROR,
        MSG_SENT=getattr(_module.EventType, "MSG_SENT", "msg_sent"),
    )


@pytest.fixture(autouse=True)
def _fast_message_retries(monkeypatch):
    """Keep retry tests fast without changing the production delay range."""
    monkeypatch.setattr(_module, "_MESSAGE_RETRY_DELAY", (0.0, 0.0))


async def _extract_send_message_handler(hass):
    """Run async_setup_services and return the registered send_message handler."""
    await _module.async_setup_services(hass)
    for call in hass.services.async_register.call_args_list:
        # async_register(DOMAIN, SERVICE_NAME, handler, schema=...)
        handler = call.args[2]
        if getattr(handler, "__name__", "") == "async_send_message_service":
            return handler
    raise AssertionError("async_send_message_service was not registered")


def _make_coordinator(contact):
    """A coordinator that sends successfully and reports no expected_ack."""
    coordinator = MagicMock()
    result = MagicMock()
    result.type = "SUCCESS"            # != EventType.ERROR (a distinct mock)
    result.payload = {}                # no expected_ack -> ACK wait is skipped
    commands = MagicMock()
    commands.send_msg = AsyncMock(return_value=result)
    coordinator.api = StubSession(
        commands,
        connected=True,
        contact_by_prefix=MagicMock(return_value=contact),
    )
    return coordinator


async def test_outgoing_dm_fires_event_with_sending_entry_id():
    """device == the sending coordinator's entry id, not a trailing key."""
    contact = {
        "public_key": "abcdef1234567890",
        "adv_name": "PeerNode",
        "name": "PeerNode",
    }
    coordinator = _make_coordinator(contact)
    sender_entry_id = "coordinator_entry_aaaa"
    # A trailing, non-coordinator key that sorts AFTER the coordinator in
    # insertion order and lacks an ``api`` attribute (the listener-unsubscribe
    # bookkeeping handle that triggered issue #20). The buggy code left
    # config_entry_id pointing here once the loop finished.
    trailing_key = "zzzz_message_sent_listener"

    def _unsub():  # a callable bookkeeping value with no .api attribute
        return None

    hass = MagicMock()
    # Configure hass.data AFTER setup so any setup-time bookkeeping cannot
    # clobber it; the handler reads hass.data only when it is called.
    handler = await _extract_send_message_handler(hass)
    hass.data = {
        _module.DOMAIN: {
            sender_entry_id: coordinator,
            trailing_key: _unsub,
        }
    }
    # Capture the deferred coroutine instead of letting a real loop run it.
    hass.async_create_background_task = MagicMock()
    hass.bus.async_fire = MagicMock()

    call = MagicMock()
    call.data = {
        _module.ATTR_MESSAGE: "hello there",
        _module.ATTR_PUBKEY_PREFIX: "abcdef123456",
        _module.ATTR_ENTRY_ID: sender_entry_id,
    }

    await handler(call)

    # The fix schedules the ACK-wait via async_create_background_task with a
    # retained (named) reference, not the old untracked asyncio.create_task.
    assert hass.async_create_background_task.called, (
        "deferred ACK-wait task was not scheduled"
    )
    bg_call = hass.async_create_background_task.call_args
    assert bg_call.kwargs.get("name"), "background task was not given a retained name"

    # Run the deferred coroutine AFTER the send-loop has fully advanced past the
    # coordinator to the trailing key -- the timing that exposed the bug.
    coro = bg_call.args[0]
    await coro

    # Two sent events per DM: one as soon as the radio takes the message, one
    # when the ACK wait ends. Both must name the sending entry.
    payloads = [call.args[1] for call in hass.bus.async_fire.call_args_list]
    assert len(payloads) == 2
    for event_payload in payloads:
        assert event_payload["device"] == sender_entry_id, (
            f"device should be the sending entry id {sender_entry_id!r}, "
            f"got {event_payload['device']!r}"
        )
        assert event_payload["device"] != trailing_key
        assert event_payload["message_type"] == "direct"
    assert payloads[0]["progressive"] is True
    assert payloads[0]["ack_received"] is False
    assert "progressive" not in payloads[1]


async def _send(hass, coordinator, entry_id="entry_a"):
    """Run the service against one coordinator and return the fired events."""
    handler = await _extract_send_message_handler(hass)
    hass.data = {_module.DOMAIN: {entry_id: coordinator}}
    hass.async_create_background_task = MagicMock()
    hass.bus.async_fire = MagicMock()
    call = MagicMock()
    call.data = {
        _module.ATTR_MESSAGE: "hello there",
        _module.ATTR_PUBKEY_PREFIX: "abcdef123456",
        _module.ATTR_ENTRY_ID: entry_id,
    }
    await handler(call)
    return [
        (fired.args[0], fired.args[1]) for fired in hass.bus.async_fire.call_args_list
    ]


async def test_unknown_contact_reports_the_failure():
    """A send with no contact to send to says so instead of going quiet."""
    coordinator = _make_coordinator(None)
    coordinator.api.contact_by_name = MagicMock(return_value=None)

    fired = await _send(MagicMock(), coordinator)

    assert len(fired) == 1
    name, payload = fired[0]
    assert name.endswith("_message_send_failed")
    assert payload["reason"] == "contact_not_found"
    assert payload["message_type"] == "direct"


async def test_a_refused_send_reports_the_failure():
    """A firmware rejection fires send_failed and no sent event."""
    contact = {"public_key": "abcdef1234567890", "adv_name": "PeerNode"}
    coordinator = _make_coordinator(contact)
    error = MagicMock()
    error.type = _module.EventType.ERROR
    error.payload = {"reason": "queue full"}
    coordinator.api.commands.send_msg = AsyncMock(return_value=error)

    fired = await _send(MagicMock(), coordinator)

    assert [name.rsplit("_", 3)[-3:] for name, _ in fired] == [
        ["message", "send", "failed"]
    ]
    assert fired[0][1]["reason"] == "rejected"
    assert fired[0][1]["detail"] == "queue full"


async def test_a_budget_refusal_reports_the_failure_and_still_raises():
    """The traffic policy's refusal reaches automations as well as the caller."""
    contact = {"public_key": "abcdef1234567890", "adv_name": "PeerNode"}
    coordinator = _make_coordinator(contact)
    coordinator.require_mesh_budget = MagicMock(
        side_effect=_module.HomeAssistantError("out of budget")
    )
    hass = MagicMock()

    with pytest.raises(_module.HomeAssistantError):
        await _send(hass, coordinator)

    name, payload = hass.bus.async_fire.call_args.args
    assert name.endswith("_message_send_failed")
    assert payload["reason"] == "traffic_policy"
    assert payload["detail"] == "out of budget"


_NOW = 1700000000
_PEER_KEY = "ab" * 32
_PEER = {
    "public_key": _PEER_KEY,
    "adv_name": "PeerNode",
    "name": "PeerNode",
    "out_path": "aabb",
    "out_path_len": 2,
    "out_path_hash_mode": 0,
}


def _sent(ack: str) -> SimpleNamespace:
    """An accepted send whose ACK wait expires immediately."""
    return SimpleNamespace(
        type="MSG_SENT",
        payload={"expected_ack": bytes.fromhex(ack), "suggested_timeout": 0},
    )


def _refused() -> SimpleNamespace:
    """A command result the integration treats as a firmware refusal."""
    return SimpleNamespace(type=_module.EventType.ERROR, payload={"reason": "busy"})


def _cancelled():
    """Raise CancelledError when the scripted command runs."""

    def cancel():
        raise asyncio.CancelledError

    return cancel


class _ScriptedCommands:
    """Record message commands and mirror the SDK's contact mutation."""

    def __init__(self, *results: object) -> None:
        self.results = list(results)
        self.send_calls: list[tuple[dict, str, dict]] = []
        self.reset_calls: list[dict] = []
        self.restore_calls: list[tuple[dict, str, int | None]] = []
        self.reset_ok = True
        self.restore_ok = True

    async def send_msg(self, contact: dict, message: str, **kwargs: object) -> object:
        self.send_calls.append((dict(contact), message, dict(kwargs)))
        response = self.results.pop(0)
        if callable(response):
            response = response()
            if isawaitable(response):
                response = await response
        return response

    async def reset_path(self, contact: dict) -> SimpleNamespace:
        self.reset_calls.append(dict(contact))
        contact["out_path"] = ""
        contact["out_path_len"] = -1
        return _sent("00000000") if self.reset_ok else _refused()

    async def change_contact_path(
        self, contact: dict, path: str, path_hash_mode: int | None = None
    ) -> SimpleNamespace:
        self.restore_calls.append((dict(contact), path, path_hash_mode))
        mode = path_hash_mode or 0
        contact["out_path"] = path
        contact["out_path_hash_mode"] = mode
        contact["out_path_len"] = len(path) // (2 * (mode + 1)) if path else 0
        return _sent("00000000") if self.restore_ok else _refused()


def _retry_coordinator(contact: dict, commands: _ScriptedCommands, **kwargs: object):
    """Build a connected coordinator around scripted retrying commands."""
    api = StubSession(
        commands,
        connected=True,
        contact_by_prefix=MagicMock(return_value=contact),
        contact_by_name=MagicMock(return_value=contact),
    )
    coordinator = MagicMock()
    coordinator.api = api
    coordinator.config_entry = SimpleNamespace(entry_id="entry_a")
    coordinator.require_mesh_budget = MagicMock()
    coordinator.has_interactive_budget = MagicMock(return_value=True)
    coordinator.check_interactive_budget = MagicMock(return_value=0.0)
    coordinator._tracked_clients = kwargs.get("tracked_clients", [])
    coordinator._tracked_repeaters = kwargs.get("tracked_repeaters", [])
    return coordinator


async def _run_send(hass, coordinator, **data: object):
    """Run send_message, resolve its background task, return fired events."""
    handler = await _extract_send_message_handler(hass)
    hass.data = {_module.DOMAIN: {"entry_a": coordinator}}
    hass.async_create_background_task = MagicMock()
    hass.bus.async_fire = MagicMock()
    call = MagicMock()
    call.data = {
        _module.ATTR_MESSAGE: "hello there",
        _module.ATTR_PUBKEY_PREFIX: "abcdef123456",
        _module.ATTR_ENTRY_ID: "entry_a",
        **data,
    }
    await handler(call)
    for scheduled in hass.async_create_background_task.call_args_list:
        await scheduled.args[0]
    return [(fired.args[0], fired.args[1]) for fired in hass.bus.async_fire.call_args_list]


def _sent_payloads(fired: list[tuple[str, dict]]) -> list[dict]:
    """Return only the outgoing message_sent payloads, in order."""
    return [payload for name, payload in fired if name.endswith("_message_sent")]


async def test_default_send_does_not_retry_or_change_the_event(monkeypatch):
    """Without the new options, one send goes out and the final event is unchanged."""
    monkeypatch.setattr(_module, "time", SimpleNamespace(time=lambda: _NOW))
    contact = dict(_PEER)
    commands = _ScriptedCommands(_sent("01020304"))
    coordinator = _retry_coordinator(contact, commands)
    hass = MagicMock()

    fired = await _run_send(hass, coordinator)
    payloads = _sent_payloads(fired)

    assert len(commands.send_calls) == 1
    assert commands.send_calls[0] == (contact, "hello there", {})
    assert not commands.reset_calls
    assert not commands.restore_calls
    assert not coordinator.check_interactive_budget.called
    assert coordinator.require_mesh_budget.call_count == 1
    assert len(payloads) == 2
    assert payloads[0]["progressive"] is True
    assert payloads[1]["ack_received"] is False
    assert "attempts" not in payloads[1]
    assert payloads[0]["send_id"] == payloads[1]["send_id"]
    assert not coordinator.api._subscriptions


async def test_single_attempt_ignores_flood_fallback(monkeypatch):
    """Flood fallback does nothing unless max_attempts asks for retries."""
    monkeypatch.setattr(_module, "time", SimpleNamespace(time=lambda: _NOW))
    contact = dict(_PEER)
    commands = _ScriptedCommands(_sent("01020304"))
    coordinator = _retry_coordinator(contact, commands)
    hass = MagicMock()

    fired = await _run_send(
        hass,
        coordinator,
        **{_module.ATTR_MAX_ATTEMPTS: 1, _module.ATTR_FLOOD_FALLBACK: True},
    )
    payloads = _sent_payloads(fired)

    assert len(commands.send_calls) == 1
    assert not commands.reset_calls
    assert not commands.restore_calls
    assert not coordinator.check_interactive_budget.called
    assert not coordinator.has_interactive_budget.called
    assert "attempts" not in payloads[1]
    assert not coordinator.api._subscriptions


async def test_retries_route_then_floods_and_restores_the_old_route(monkeypatch):
    """Three attempts share a timestamp; failed flood fallback restores the route."""
    monkeypatch.setattr(_module, "time", SimpleNamespace(time=lambda: _NOW))
    contact = dict(_PEER)
    commands = _ScriptedCommands(
        _sent("01020304"), _sent("05060708"), _sent("090a0b0c")
    )
    coordinator = _retry_coordinator(contact, commands)
    hass = MagicMock()

    fired = await _run_send(
        hass,
        coordinator,
        **{_module.ATTR_MAX_ATTEMPTS: 3, _module.ATTR_FLOOD_FALLBACK: True},
    )
    payloads = _sent_payloads(fired)

    assert [call[2]["attempt"] for call in commands.send_calls] == [0, 1, 2]
    assert {call[2]["timestamp"] for call in commands.send_calls} == {_NOW}
    assert [call[0]["out_path_len"] for call in commands.send_calls] == [2, 2, -1]
    assert len(commands.reset_calls) == 1
    assert len(commands.restore_calls) == 1
    assert commands.restore_calls[0][1] == "aabb"
    assert commands.restore_calls[0][2] == 0
    assert contact["out_path"] == "aabb"
    assert contact["out_path_len"] == 2
    assert contact["out_path_hash_mode"] == 0
    lanes = [
        call.args[0] for call in coordinator.check_interactive_budget.call_args_list
    ]
    assert lanes == ["messages", "flood"]
    assert len(payloads) == 2
    assert payloads[0]["progressive"] is True
    assert "attempts" not in payloads[0]
    assert "progressive" not in payloads[1]
    assert payloads[1]["ack_received"] is False
    assert payloads[1]["attempts"] == 3
    assert payloads[0]["send_id"] == payloads[1]["send_id"]
    assert not coordinator.api._subscriptions


async def test_ack_for_the_flood_attempt_keeps_the_new_route(monkeypatch):
    """An early ACK on the flood attempt counts and the learned route stays."""
    monkeypatch.setattr(_module, "time", SimpleNamespace(time=lambda: _NOW))
    contact = dict(_PEER)
    commands = _ScriptedCommands(_sent("01020304"), _sent("05060708"), None)
    coordinator = _retry_coordinator(contact, commands)
    api = coordinator.api
    result = _sent("090a0b0c")

    async def flood_and_ack():
        await api.emit(
            _module.EventType.ACK,
            {"code": "090a0b0c"},
            {"code": "090a0b0c"},
        )
        contact["out_path"] = "ccdd"
        contact["out_path_len"] = 2
        contact["out_path_hash_mode"] = 0
        return result

    commands.results[2] = flood_and_ack
    hass = MagicMock()

    fired = await _run_send(
        hass,
        coordinator,
        **{_module.ATTR_MAX_ATTEMPTS: 3, _module.ATTR_FLOOD_FALLBACK: True},
    )
    payloads = _sent_payloads(fired)

    assert payloads[1]["ack_received"] is True
    assert payloads[1]["attempts"] == 3
    assert not commands.restore_calls
    assert contact["out_path"] == "ccdd"
    assert contact["out_path_len"] == 2
    assert not coordinator.api._subscriptions


async def test_ack_for_an_earlier_attempt_stops_later_retries(monkeypatch):
    """A late ACK for attempt one ends the loop before a third send."""
    monkeypatch.setattr(_module, "time", SimpleNamespace(time=lambda: _NOW))
    contact = dict(_PEER)
    commands = _ScriptedCommands(_sent("01020304"), _sent("05060708"), _sent("090a0b0c"))
    coordinator = _retry_coordinator(contact, commands)
    api = coordinator.api
    second = _sent("05060708")

    async def retry_and_late_ack():
        await api.emit(
            _module.EventType.ACK,
            {"code": "01020304"},
            {"code": "01020304"},
        )
        return second

    commands.results[1] = retry_and_late_ack
    hass = MagicMock()

    fired = await _run_send(
        hass,
        coordinator,
        **{_module.ATTR_MAX_ATTEMPTS: 3, _module.ATTR_FLOOD_FALLBACK: True},
    )
    payloads = _sent_payloads(fired)

    assert len(commands.send_calls) == 2
    assert payloads[1]["ack_received"] is True
    assert payloads[1]["attempts"] == 2
    assert not commands.reset_calls


async def test_ack_for_earlier_attempt_after_flood_restores_the_route(monkeypatch):
    """An ACK from an earlier routed attempt is not a flood ACK for route keeping."""
    monkeypatch.setattr(_module, "time", SimpleNamespace(time=lambda: _NOW))
    contact = dict(_PEER)
    commands = _ScriptedCommands(_sent("01020304"), None)
    coordinator = _retry_coordinator(contact, commands)
    api = coordinator.api
    flood_result = _sent("05060708")

    async def flood_and_ack_earlier():
        await api.emit(
            _module.EventType.ACK,
            {"code": "01020304"},
            {"code": "01020304"},
        )
        return flood_result

    commands.results[1] = flood_and_ack_earlier
    hass = MagicMock()

    fired = await _run_send(
        hass,
        coordinator,
        **{_module.ATTR_MAX_ATTEMPTS: 2, _module.ATTR_FLOOD_FALLBACK: True},
    )
    payloads = _sent_payloads(fired)

    assert len(commands.send_calls) == 2
    assert len(commands.reset_calls) == 1
    assert len(commands.restore_calls) == 1
    assert contact["out_path"] == "aabb"
    assert contact["out_path_len"] == 2
    assert payloads[1]["ack_received"] is True
    assert payloads[1]["attempts"] == 2


async def test_new_route_learned_during_a_failed_flood_is_not_overwritten(monkeypatch):
    """A route learned while the flood times out wins over the old route."""
    monkeypatch.setattr(_module, "time", SimpleNamespace(time=lambda: _NOW))
    contact = dict(_PEER)
    commands = _ScriptedCommands(_sent("01020304"), None)
    coordinator = _retry_coordinator(contact, commands)
    second = _sent("05060708")

    async def flood_learns_route():
        contact["out_path"] = "ccdd"
        contact["out_path_len"] = 2
        contact["out_path_hash_mode"] = 0
        return second

    commands.results[1] = flood_learns_route
    hass = MagicMock()

    fired = await _run_send(
        hass,
        coordinator,
        **{_module.ATTR_MAX_ATTEMPTS: 2, _module.ATTR_FLOOD_FALLBACK: True},
    )
    payloads = _sent_payloads(fired)

    assert payloads[1]["ack_received"] is False
    assert payloads[1]["attempts"] == 2
    assert not commands.restore_calls
    assert contact["out_path"] == "ccdd"
    assert contact["out_path_len"] == 2


async def test_flood_fallback_off_keeps_all_attempts_on_the_route(monkeypatch):
    """Without flood_fallback, every attempt stays routed and no reset runs."""
    monkeypatch.setattr(_module, "time", SimpleNamespace(time=lambda: _NOW))
    contact = dict(_PEER)
    commands = _ScriptedCommands(
        _sent("01020304"), _sent("05060708"), _sent("090a0b0c")
    )
    coordinator = _retry_coordinator(contact, commands)
    hass = MagicMock()

    fired = await _run_send(
        hass, coordinator, **{_module.ATTR_MAX_ATTEMPTS: 3}
    )
    payloads = _sent_payloads(fired)

    assert len(commands.send_calls) == 3
    assert [call[0]["out_path_len"] for call in commands.send_calls] == [2, 2, 2]
    assert not commands.reset_calls
    assert not commands.restore_calls
    lanes = [
        call.args[0] for call in coordinator.check_interactive_budget.call_args_list
    ]
    assert lanes == ["messages", "messages"]
    assert payloads[1]["ack_received"] is False
    assert payloads[1]["attempts"] == 3


@pytest.mark.parametrize("tracked_attr", ["tracked_clients", "tracked_repeaters"])
async def test_disable_path_reset_blocks_flood_fallback(monkeypatch, tracked_attr):
    """Disable Path Reset on a tracked node prevents a route reset."""
    monkeypatch.setattr(_module, "time", SimpleNamespace(time=lambda: _NOW))
    contact = dict(_PEER)
    commands = _ScriptedCommands(_sent("01020304"), _sent("05060708"))
    coordinator = _retry_coordinator(
        contact,
        commands,
        **{tracked_attr: [{"pubkey_prefix": _PEER_KEY[:12], "disable_path_reset": True}]},
    )
    hass = MagicMock()

    fired = await _run_send(
        hass,
        coordinator,
        **{_module.ATTR_MAX_ATTEMPTS: 2, _module.ATTR_FLOOD_FALLBACK: True},
    )
    payloads = _sent_payloads(fired)

    assert len(commands.send_calls) == 2
    assert [call[0]["out_path_len"] for call in commands.send_calls] == [2, 2]
    assert not commands.reset_calls
    assert payloads[1]["attempts"] == 2


async def test_no_known_route_floods_at_most_twice(monkeypatch):
    """A contact without a route floods from the start and never exceeds two."""
    monkeypatch.setattr(_module, "time", SimpleNamespace(time=lambda: _NOW))
    contact = dict(_PEER, out_path="", out_path_len=-1, out_path_hash_mode=-1)
    commands = _ScriptedCommands(_sent("01020304"), _sent("05060708"))
    coordinator = _retry_coordinator(contact, commands)
    hass = MagicMock()

    fired = await _run_send(
        hass,
        coordinator,
        **{_module.ATTR_MAX_ATTEMPTS: 3, _module.ATTR_FLOOD_FALLBACK: True},
    )
    payloads = _sent_payloads(fired)

    assert len(commands.send_calls) == 2
    assert [call[0]["out_path_len"] for call in commands.send_calls] == [-1, -1]
    assert not commands.reset_calls
    assert not commands.restore_calls
    assert coordinator.require_mesh_budget.call_args.args[0] == "flood"
    assert coordinator.check_interactive_budget.call_args.args[0] == "flood"
    assert payloads[1]["attempts"] == 2


async def test_empty_lane_stops_retries_without_resetting_the_route(monkeypatch):
    """An empty next lane ends retries before a flood redirect can happen."""
    monkeypatch.setattr(_module, "time", SimpleNamespace(time=lambda: _NOW))
    contact = dict(_PEER)
    commands = _ScriptedCommands(_sent("01020304"))
    coordinator = _retry_coordinator(contact, commands)
    coordinator.has_interactive_budget = MagicMock(return_value=False)
    hass = MagicMock()

    fired = await _run_send(
        hass,
        coordinator,
        **{_module.ATTR_MAX_ATTEMPTS: 2, _module.ATTR_FLOOD_FALLBACK: True},
    )
    payloads = _sent_payloads(fired)

    assert len(commands.send_calls) == 1
    assert not commands.reset_calls
    assert not commands.restore_calls
    assert coordinator.has_interactive_budget.call_args.args[0] == "flood"
    assert not coordinator.check_interactive_budget.called
    assert payloads[1]["ack_received"] is False
    assert payloads[1]["attempts"] == 1


async def test_empty_routed_lane_stops_without_resetting_the_route(monkeypatch):
    """A routed retry stops when the messages lane is empty."""
    monkeypatch.setattr(_module, "time", SimpleNamespace(time=lambda: _NOW))
    contact = dict(_PEER)
    commands = _ScriptedCommands(_sent("01020304"))
    coordinator = _retry_coordinator(contact, commands)
    coordinator.check_interactive_budget = MagicMock(return_value=20.0)
    hass = MagicMock()

    fired = await _run_send(hass, coordinator, **{_module.ATTR_MAX_ATTEMPTS: 2})
    payloads = _sent_payloads(fired)

    assert len(commands.send_calls) == 1
    assert not commands.reset_calls
    assert not coordinator.has_interactive_budget.called
    assert coordinator.check_interactive_budget.call_args.args[0] == "messages"
    assert payloads[1]["ack_received"] is False
    assert payloads[1]["attempts"] == 1


async def test_flood_lane_drained_after_reset_restores_route(monkeypatch):
    """If the flood lane empties while resetting, the route is put back and no flood is sent."""
    monkeypatch.setattr(_module, "time", SimpleNamespace(time=lambda: _NOW))
    contact = dict(_PEER)
    commands = _ScriptedCommands(_sent("01020304"))
    coordinator = _retry_coordinator(contact, commands)
    coordinator.check_interactive_budget = MagicMock(return_value=30.0)
    hass = MagicMock()

    fired = await _run_send(
        hass,
        coordinator,
        **{_module.ATTR_MAX_ATTEMPTS: 2, _module.ATTR_FLOOD_FALLBACK: True},
    )
    payloads = _sent_payloads(fired)

    assert len(commands.send_calls) == 1
    assert len(commands.reset_calls) == 1
    assert len(commands.restore_calls) == 1
    assert contact["out_path"] == "aabb"
    assert contact["out_path_len"] == 2
    assert coordinator.check_interactive_budget.call_args.args[0] == "flood"
    assert payloads[1]["ack_received"] is False
    assert payloads[1]["attempts"] == 1


async def test_refused_route_reset_restores_the_route_and_stops(monkeypatch):
    """When the companion refuses reset_path, no flood is sent and the route returns."""
    monkeypatch.setattr(_module, "time", SimpleNamespace(time=lambda: _NOW))
    contact = dict(_PEER)
    commands = _ScriptedCommands(_sent("01020304"))
    commands.reset_ok = False
    coordinator = _retry_coordinator(contact, commands)
    hass = MagicMock()

    fired = await _run_send(
        hass,
        coordinator,
        **{_module.ATTR_MAX_ATTEMPTS: 2, _module.ATTR_FLOOD_FALLBACK: True},
    )
    payloads = _sent_payloads(fired)

    assert len(commands.send_calls) == 1
    assert len(commands.reset_calls) == 1
    assert len(commands.restore_calls) == 1
    assert contact["out_path"] == "aabb"
    assert contact["out_path_len"] == 2
    assert coordinator.has_interactive_budget.call_args.args[0] == "flood"
    assert not coordinator.check_interactive_budget.called
    assert payloads[1]["ack_received"] is False
    assert payloads[1]["attempts"] == 1


async def test_refused_retry_does_not_count_as_an_attempt(monkeypatch):
    """A retry the companion refuses is not counted and the route is restored."""
    monkeypatch.setattr(_module, "time", SimpleNamespace(time=lambda: _NOW))
    contact = dict(_PEER)
    commands = _ScriptedCommands(_sent("01020304"), _refused())
    coordinator = _retry_coordinator(contact, commands)
    hass = MagicMock()

    fired = await _run_send(
        hass,
        coordinator,
        **{_module.ATTR_MAX_ATTEMPTS: 2, _module.ATTR_FLOOD_FALLBACK: True},
    )
    payloads = _sent_payloads(fired)

    assert len(commands.send_calls) == 2
    assert len(commands.reset_calls) == 1
    assert len(commands.restore_calls) == 1
    assert contact["out_path"] == "aabb"
    assert contact["out_path_len"] == 2
    assert payloads[1]["ack_received"] is False
    assert payloads[1]["attempts"] == 1


async def test_missing_expected_ack_ends_without_retry(monkeypatch):
    """An accepted send with no ACK code cannot be retried."""
    monkeypatch.setattr(_module, "time", SimpleNamespace(time=lambda: _NOW))
    contact = dict(_PEER)
    commands = _ScriptedCommands(SimpleNamespace(type="MSG_SENT", payload={}))
    coordinator = _retry_coordinator(contact, commands)
    hass = MagicMock()

    fired = await _run_send(
        hass,
        coordinator,
        **{_module.ATTR_MAX_ATTEMPTS: 3, _module.ATTR_FLOOD_FALLBACK: True},
    )
    payloads = _sent_payloads(fired)

    assert len(commands.send_calls) == 1
    assert not commands.reset_calls
    assert not commands.restore_calls
    assert not coordinator.check_interactive_budget.called
    assert payloads[1]["ack_received"] is False
    assert payloads[1]["attempts"] == 1
    assert not coordinator.api._subscriptions


async def test_failed_route_restore_keeps_contact_flooded(monkeypatch):
    """When put-back fails too, the contact stays flooded rather than claim a route."""
    monkeypatch.setattr(_module, "time", SimpleNamespace(time=lambda: _NOW))
    contact = dict(_PEER)
    commands = _ScriptedCommands(_sent("01020304"), _sent("05060708"))
    commands.restore_ok = False
    coordinator = _retry_coordinator(contact, commands)
    hass = MagicMock()

    fired = await _run_send(
        hass,
        coordinator,
        **{_module.ATTR_MAX_ATTEMPTS: 2, _module.ATTR_FLOOD_FALLBACK: True},
    )
    payloads = _sent_payloads(fired)

    assert len(commands.restore_calls) == 1
    assert contact["out_path"] == ""
    assert contact["out_path_len"] == -1
    assert contact["out_path_hash_mode"] == -1
    assert payloads[1]["ack_received"] is False
    assert payloads[1]["attempts"] == 2


async def test_cancelled_retry_restores_the_route(monkeypatch):
    """Cancellation after a route reset puts the route back before propagating."""
    monkeypatch.setattr(_module, "time", SimpleNamespace(time=lambda: _NOW))
    contact = dict(_PEER)
    commands = _ScriptedCommands(_sent("01020304"), _cancelled())
    coordinator = _retry_coordinator(contact, commands)
    hass = MagicMock()

    with pytest.raises(asyncio.CancelledError):
        await _run_send(
            hass,
            coordinator,
            **{_module.ATTR_MAX_ATTEMPTS: 2, _module.ATTR_FLOOD_FALLBACK: True},
        )

    assert len(commands.reset_calls) == 1
    assert len(commands.restore_calls) == 1
    assert contact["out_path"] == "aabb"
    assert contact["out_path_len"] == 2
    assert not coordinator.api._subscriptions


@pytest.mark.parametrize("prefix", [_PEER_KEY[:12].upper(), _PEER_KEY.upper()])
def test_path_reset_disabled_matches_case_insensitive_prefix(prefix):
    """Tracked path-reset flags match the contact key regardless of case or length."""
    coordinator = SimpleNamespace(
        _tracked_clients=[{"pubkey_prefix": prefix, "disable_path_reset": True}],
        _tracked_repeaters=[],
    )
    assert _module._path_reset_disabled_for_message(coordinator, dict(_PEER)) is True


async def test_attempts_reach_message_and_delivery_update():
    """The final attempt count reaches both follow-up message events."""
    hass = MagicMock()
    coordinator = SimpleNamespace(
        hass=hass,
        config_entry=SimpleNamespace(entry_id="entry_a"),
        pubkey="cc" * 32,
        name="Hub",
    )
    await _LOGBOOK.handle_outgoing_message(
        {
            "message": "hello there",
            "message_type": "direct",
            "receiver": "PeerNode",
            "contact_public_key": _PEER_KEY,
            "send_id": "12345678",
            "ack_received": False,
            "attempts": 2,
        },
        coordinator,
    )

    fired = list(hass.bus.async_fire.call_args_list)
    message = [call.args[1] for call in fired if call.args[0].endswith("_message")]
    updates = [
        call.args[1] for call in fired if call.args[0].endswith("_delivery_update")
    ]
    assert len(message) == 1
    assert len(updates) == 1
    assert message[0]["attempts"] == 2
    assert updates[0]["attempts"] == 2
