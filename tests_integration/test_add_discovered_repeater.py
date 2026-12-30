"""Adding a repeater that the companion has heard but not saved (#194).

The form lists added and discovered contacts. The companion can only log in to
a contact it holds, so a discovered repeater must be added there first.
"""

import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.data_entry_flow import FlowResultType
from meshcore.events import Event, EventType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.meshcore.const import (
    CONF_REPEATER_NAME,
    CONF_REPEATER_SUBSCRIPTIONS,
    DOMAIN,
    NodeType,
)
from custom_components.meshcore.coordinator import MeshCoreDataUpdateCoordinator
from custom_components.meshcore.radio import RadioUnavailable
from tests.support.fake_radio import FakeRadio
from tests.support.session import StubSession

KEY = "cd" * 32
PREFIX = KEY[:12]
CHOICE = f"Hilltop ({PREFIX})"
NOT_FOUND = Event(EventType.ERROR, {"error_code": 2, "code_string": "ERR_CODE_NOT_FOUND"})


def _contact(**changes) -> dict:
    return {
        "public_key": KEY, "adv_name": "Hilltop", "type": NodeType.REPEATER.value,
        "flags": 0, "out_path": "", "out_path_len": -1, "out_path_hash_mode": -1,
        "last_advert": 1, "adv_lat": 0.0, "adv_lon": 0.0, "lastmod": 1,
    } | changes


@pytest.fixture
async def flow(recorder_mock, enable_custom_integrations, hass):
    """The real options flow and coordinator over a scripted radio."""
    entry = MockConfigEntry(
        domain=DOMAIN, entry_id="add_repeater",
        data={"connection_type": "tcp", "pubkey": "ab" * 32, "name": "Hub"},
        options={"traffic_policy": "governed"},
    )
    entry.add_to_hass(hass)
    radio = FakeRadio()
    await radio.start()
    api = StubSession(radio, connected=True, contacts_reported_at=1.0)
    api.login = AsyncMock(return_value=Event(EventType.LOGIN_SUCCESS, {}))
    api.mark_contacts_dirty = MagicMock()
    api.remember_contact = lambda contact: api.contacts.update({contact["public_key"]: contact})
    coordinator = MeshCoreDataUpdateCoordinator(
        hass, logging.getLogger(__name__), DOMAIN, timedelta(seconds=30), api, entry
    )
    coordinator._save_discovered_contacts = MagicMock()
    coordinator._discovered_contacts = {KEY: _contact()}
    coordinator.invalidate_contacts()
    hass.data[DOMAIN] = {entry.entry_id: coordinator}

    async def submit(password: str = "secret") -> dict:
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"action": "add_repeater"}
        )
        return await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_REPEATER_NAME: CHOICE, "password": password}
        )

    yield SimpleNamespace(
        entry=entry, radio=radio, api=api, coordinator=coordinator, submit=submit,
        called=lambda name: [c for c in radio.calls if c[0] == name],
    )
    await coordinator.async_shutdown()
    await radio.close()


def _script_lookup(flow, reply: Event) -> None:
    flow.radio.script[flow.radio.key("get_contact_by_key", bytes.fromhex(KEY))] = reply


def _script_add(flow, reply: Event) -> None:
    async def add_contact(contact: dict) -> Event:
        flow.radio.calls.append(("add_contact", dict(contact)))
        return reply

    flow.radio.add_contact = add_contact


async def test_a_discovered_repeater_is_added_to_the_companion_then_tracked(flow) -> None:
    _script_lookup(flow, NOT_FOUND)
    _script_add(flow, Event(EventType.OK, {}))

    result = await flow.submit()

    assert result["step_id"] == "init"
    (added,) = flow.called("add_contact")
    assert added[1] == _contact()
    assert flow.api.login.await_args.args[0]["public_key"] == KEY
    (tracked,) = flow.entry.options[CONF_REPEATER_SUBSCRIPTIONS]
    assert tracked["pubkey_prefix"] == PREFIX
    assert flow.api.contact_by_prefix(PREFIX) is not None
    assert flow.coordinator._contacts[PREFIX]["public_key"] == KEY
    flow.api.mark_contacts_dirty.assert_called_once_with()


async def test_a_contact_the_companion_already_holds_is_not_overwritten(flow) -> None:
    """Home Assistant can miss a saved contact; a write would drop its route."""
    held = _contact(out_path="f5", out_path_len=1, out_path_hash_mode=0, flags=1)
    _script_lookup(flow, Event(EventType.NEXT_CONTACT, held))
    _script_add(flow, Event(EventType.OK, {}))

    result = await flow.submit()

    assert result["step_id"] == "init"
    assert flow.called("add_contact") == []
    assert flow.api.login.await_args.args[0]["out_path"] == "f5"
    assert flow.api.contact_by_prefix(PREFIX)["out_path"] == "f5"


async def test_a_known_contact_is_used_without_asking_the_companion(flow) -> None:
    flow.api.contacts[KEY] = _contact()

    result = await flow.submit()

    assert result["step_id"] == "init"
    assert flow.called("get_contact_by_key") == []


@pytest.mark.parametrize(
    ("lookup", "add", "message"),
    [
        (Event(EventType.ERROR, {"reason": "no_event_received"}), None, "Could not read"),
        (Event(EventType.ERROR, {"error_code": 4, "code_string": "ERR_CODE_BAD_STATE"}), None,
         "Could not read"),
        (NOT_FOUND, Event(EventType.ERROR, {"error_code": 3, "code_string": "ERR_CODE_TABLE_FULL"}),
         "contact list is full"),
        (NOT_FOUND, Event(EventType.ERROR, {"reason": "no_event_received"}), "Could not add"),
    ],
)
async def test_a_failed_add_names_the_reason_and_sends_no_login(
    flow, lookup: Event, add: Event | None, message: str
) -> None:
    _script_lookup(flow, lookup)
    if add is not None:
        _script_add(flow, add)

    result = await flow.submit()

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "add_repeater"
    assert message in result["errors"]["base"]
    flow.api.login.assert_not_awaited()
    assert not flow.entry.options.get(CONF_REPEATER_SUBSCRIPTIONS)


@pytest.mark.parametrize("fails_at", ["lookup", "login"])
async def test_a_lost_link_keeps_the_form(flow, fails_at: str) -> None:
    lost = RadioUnavailable("link down")
    if fails_at == "lookup":
        _script_lookup(flow, lost)
    else:
        flow.api.contacts[KEY] = _contact()
        flow.api.login.side_effect = lost

    result = await flow.submit()

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "add_repeater"
    assert result["errors"]["base"].startswith("Device not connected")
    defaults = {m.schema: m.default() for m in result["data_schema"].schema if callable(m.default)}
    assert defaults[CONF_REPEATER_NAME] == CHOICE
