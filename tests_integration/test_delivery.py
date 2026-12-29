"""What a send tells its listeners, and when.

A message is announced when the radio takes it, not when the reception count
settles four seconds later, and an incoming message is published even when its
sender is a stranger. These tests pin both, plus the flush that keeps a count
from vanishing when Home Assistant shuts down mid-collection.
"""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, Final

import pytest
from homeassistant.core import HomeAssistant, callback
from meshcore.events import Event, EventType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.meshcore.binary_sensor import (
    handle_contact_message as receive_contact_message,
)
from custom_components.meshcore.const import DOMAIN
from custom_components.meshcore.coordinator import MeshCoreDataUpdateCoordinator
from custom_components.meshcore.events import EVENT_DELIVERY_UPDATE, EVENT_MESSAGE
from custom_components.meshcore.logbook import (
    handle_channel_message as receive_channel_message,
)
from custom_components.meshcore.logbook import handle_outgoing_message
from custom_components.meshcore.radio import RadioSession
from custom_components.meshcore.sensor import LastMessageDeliverySensor
from custom_components.meshcore.utils import create_message_correlation_key
from tests.support.fake_radio import FakeRadio

NOW: Final = 1700000000
CHANNEL_SEND: Final = {
    "message_type": "channel",
    "message": "Hello",
    "channel_idx": 1,
    "send_timestamp": NOW,
    "send_id": "12345678",
}


@pytest.fixture
async def runtime(hass: HomeAssistant) -> AsyncIterator[SimpleNamespace]:
    """Build a coordinator over a hardware-free radio with one known contact."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="delivery",
        data={
            "connection_type": "tcp",
            "tcp_host": "fixture.invalid",
            "name": "Hub",
            "pubkey": "cc" * 32,
        },
    )
    entry.add_to_hass(hass)
    radio = FakeRadio()
    await radio.start()
    radio.contacts = {
        "b" * 64: {"adv_name": "Client", "public_key": "b" * 64, "type": 1},
        "c" * 64: {"adv_name": "Town Square", "public_key": "c" * 64, "type": 3},
    }
    api = RadioSession(
        hass=hass, connection_type="tcp", tcp_host="fixture.invalid", entry=entry
    )
    api._mesh_core = radio
    api._connected = True
    coordinator = MeshCoreDataUpdateCoordinator(
        hass, logging.getLogger(__name__), DOMAIN, timedelta(seconds=5), api, entry
    )
    coordinator._channel_info = {1: {"channel_idx": 1, "channel_name": "Private"}}
    coordinator.tracked_contacts = set()
    hass.data[DOMAIN] = {entry.entry_id: coordinator}
    try:
        yield SimpleNamespace(entry=entry, radio=radio, api=api, coordinator=coordinator)
    finally:
        await coordinator.async_shutdown()
        await api.disconnect()
        await radio.close()


@pytest.fixture
def captured(hass: HomeAssistant) -> dict[str, list[dict]]:
    """Record the message and delivery events fired during a test."""
    events: dict[str, list[dict]] = {EVENT_MESSAGE: [], EVENT_DELIVERY_UPDATE: []}

    @callback
    def receive(event: Any) -> None:
        """Snapshot one event as its listeners see it."""
        events[event.event_type].append(dict(event.data))

    for name in events:
        hass.bus.async_listen(name, receive)
    return events


async def test_a_channel_send_is_logged_before_its_count(
    hass: HomeAssistant, runtime: SimpleNamespace, captured: dict
) -> None:
    """The logbook entry exists immediately; the count follows as updates."""
    key = create_message_correlation_key(1, NOW)
    runtime.coordinator._pending_rx_logs[key] = [{"snr": 3.5, "rssi": -90}]
    task = hass.async_create_task(handle_outgoing_message(CHANNEL_SEND, runtime.coordinator))
    await asyncio.sleep(0)

    assert len(captured[EVENT_MESSAGE]) == 1
    announced = captured[EVENT_MESSAGE][0]
    assert announced["repeater_count"] == 0
    assert announced["collecting"] is True
    assert announced["progressive"] is False
    assert captured[EVENT_DELIVERY_UPDATE] == []

    await task
    counts = [event["repeater_count"] for event in captured[EVENT_DELIVERY_UPDATE]]
    assert counts == [1, 1, 1, 1]
    assert [e["progressive"] for e in captured[EVENT_DELIVERY_UPDATE]] == [
        True,
        True,
        True,
        False,
    ]


async def test_a_cancelled_collection_publishes_what_it_has(
    hass: HomeAssistant, runtime: SimpleNamespace, captured: dict
) -> None:
    """An unload mid-collection flushes the count instead of losing it."""
    key = create_message_correlation_key(1, NOW)
    task = hass.async_create_task(handle_outgoing_message(CHANNEL_SEND, runtime.coordinator))
    await asyncio.sleep(0)
    runtime.coordinator._pending_rx_logs[key] = [{"snr": 3.5, "rssi": -90}]
    await asyncio.sleep(1.1)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task

    terminal = captured[EVENT_DELIVERY_UPDATE][-1]
    assert terminal["progressive"] is False
    assert terminal["repeater_count"] == 1
    assert key not in runtime.coordinator._outgoing_correlation_keys


async def test_a_direct_send_ends_with_a_delivery_update(
    hass: HomeAssistant, runtime: SimpleNamespace, captured: dict
) -> None:
    """The ACK outcome reaches delivery listeners, not just the logbook."""
    await handle_outgoing_message(
        {
            "message_type": "direct",
            "message": "Hello",
            "receiver": "Client",
            "contact_public_key": "b" * 64,
            "send_id": "12345678",
            "ack_received": True,
        },
        runtime.coordinator,
    )
    await hass.async_block_till_done()

    terminal = captured[EVENT_DELIVERY_UPDATE][-1]
    assert terminal["progressive"] is False
    assert terminal["ack_received"] is True
    assert terminal["send_id"] == "12345678"


async def test_an_unknown_sender_is_published_without_an_entity(
    hass: HomeAssistant, runtime: SimpleNamespace, captured: dict
) -> None:
    """A message from a stranger is never dropped, and names no one."""
    added: list = []
    receive_contact_message(
        Event(
            EventType.CONTACT_MSG_RECV,
            {"pubkey_prefix": "eeeeeeeeeeee", "text": "Hello", "path_len": 255},
        ),
        runtime.coordinator,
        added.append,
    )
    await hass.async_block_till_done()

    assert added == []
    assert runtime.coordinator.tracked_contacts == set()
    message = captured[EVENT_MESSAGE][0]
    assert message["sender_name"] is None
    assert message["pubkey_prefix"] == "eeeeeeeeeeee"
    assert message["message"] == "Hello"


async def test_a_known_sender_keeps_its_name(
    hass: HomeAssistant, runtime: SimpleNamespace, captured: dict
) -> None:
    """The stranger path does not change what a known contact looks like."""
    receive_contact_message(
        Event(
            EventType.CONTACT_MSG_RECV,
            {"pubkey_prefix": "b" * 12, "text": "Hello", "path_len": 255},
        ),
        runtime.coordinator,
        lambda entities: None,
    )
    await hass.async_block_till_done()

    assert captured[EVENT_MESSAGE][0]["sender_name"] == "Client"


async def test_an_unnamed_channel_is_shown_by_its_index(
    hass: HomeAssistant, runtime: SimpleNamespace, captured: dict
) -> None:
    """A blank channel name must not make a channel message look like a DM."""
    runtime.coordinator._channel_info[2] = {"channel_idx": 2, "channel_name": ""}
    await receive_channel_message(
        Event(EventType.CHANNEL_MSG_RECV, {"channel_idx": 2, "text": "Hello"}),
        runtime.coordinator,
    )
    await hass.async_block_till_done()

    message = captured[EVENT_MESSAGE][0]
    assert message["channel"] == "2"
    assert message["message_type"] == "channel"


async def test_a_channel_sender_is_read_from_the_prefix(
    hass: HomeAssistant, runtime: SimpleNamespace, captured: dict
) -> None:
    """The firmware writes "<name>: <text>"; a stranger keeps its name (#370)."""
    for text in ("ETA 14:30", "Client: Hello", "Stranger: Hi: there"):
        await receive_channel_message(
            Event(EventType.CHANNEL_MSG_RECV, {"channel_idx": 1, "text": text}),
            runtime.coordinator,
        )
    await hass.async_block_till_done()

    unprefixed, known, stranger = captured[EVENT_MESSAGE]
    assert (unprefixed["sender_name"], unprefixed["message"]) == ("Unknown", "ETA 14:30")
    assert (known["sender_name"], known["message"]) == ("Client", "Hello")
    assert known["pubkey_prefix"] == "b" * 12
    assert (stranger["sender_name"], stranger["message"]) == ("Stranger", "Hi: there")
    assert not stranger.get("pubkey_prefix")


async def test_a_send_says_whether_its_repeats_can_be_heard(
    hass: HomeAssistant, runtime: SimpleNamespace, captured: dict
) -> None:
    """Long messages are relayed but never reported back by the companion."""
    await handle_outgoing_message(CHANNEL_SEND, runtime.coordinator)
    await handle_outgoing_message(
        {**CHANNEL_SEND, "message": "x" * 156, "send_timestamp": NOW + 1},
        runtime.coordinator,
    )

    short, long = (
        [e for e in captured[EVENT_MESSAGE] if e["message"] == text][0]
        for text in ("Hello", "x" * 156)
    )
    assert short["repeats_observable"] is True
    assert long["repeats_observable"] is False


@pytest.mark.parametrize(
    ("observable", "state"), [(True, "0 Repeaters"), (False, "Unconfirmed")]
)
async def test_an_unheard_long_message_is_unconfirmed_not_failed(
    hass: HomeAssistant, runtime: SimpleNamespace, observable: bool, state: str
) -> None:
    sensor = LastMessageDeliverySensor(runtime.coordinator)
    sensor.async_write_ha_state = lambda: None

    sensor.update_from_event(
        {
            "message_type": "channel",
            "message": "x",
            "rx_log_data": [],
            "progressive": False,
            "repeats_observable": observable,
        }
    )

    assert sensor.native_value == state


@pytest.mark.parametrize(
    ("data", "description"),
    [
        ({"message": "hi", "sender_name": "Client"}, "Client: hi"),
        ({"message": "hi", "sender_name": None, "pubkey_prefix": "abc123def012"}, "Unknown (abc123): hi"),
        ({"message": "hi", "sender_name": None}, "Unknown: hi"),
    ],
)
def test_the_logbook_names_an_unknown_sender(hass: HomeAssistant, data: dict, description: str) -> None:
    from custom_components.meshcore.logbook import async_describe_events

    described = {}
    async_describe_events(
        hass, lambda domain, event_type, fn: described.setdefault(event_type, fn)
    )

    entry = described[EVENT_MESSAGE](SimpleNamespace(data=data))
    assert entry["message"] == description


@pytest.mark.parametrize(
    ("signature", "expected_author", "expected_description"),
    [
        ("b" * 8, "Client", "Client: Hello room"),
        ("deadbeef", None, "Unknown (deadbe): Hello room"),
    ],
)
async def test_a_room_server_message_identifies_its_author(
    hass: HomeAssistant,
    runtime: SimpleNamespace,
    captured: dict,
    signature: str,
    expected_author: str | None,
    expected_description: str,
) -> None:
    """Room server messages resolve the author from signature or fall back to its prefix."""
    from custom_components.meshcore.logbook import async_describe_events

    receive_contact_message(
        Event(
            EventType.CONTACT_MSG_RECV,
            {
                "pubkey_prefix": "c" * 12,
                "signature": signature,
                "text": "Hello room",
                "path_len": 255,
            },
        ),
        runtime.coordinator,
        lambda entities: None,
    )
    await hass.async_block_till_done()

    message = captured[EVENT_MESSAGE][0]
    assert message["sender_name"] == "Town Square"
    assert message["signature"] == signature
    assert message.get("author") == expected_author
    assert message["entity_id"].endswith("cccccc_messages")

    described: dict = {}
    async_describe_events(hass, lambda _d, _e, cb: described.setdefault("cb", cb))
    assert described["cb"](SimpleNamespace(data=message))["message"] == expected_description


async def test_a_channel_message_and_its_copies_share_a_correlation_key(
    hass: HomeAssistant, runtime: SimpleNamespace, captured: dict
) -> None:
    """A card can join a message to its RX_LOG copies without parsing text (#292)."""
    key = create_message_correlation_key(1, NOW)
    runtime.coordinator._pending_rx_logs[key] = [
        {"correlation_key": key, "snr": 3.5, "rssi": -90}
    ]
    await receive_channel_message(
        Event(
            EventType.CHANNEL_MSG_RECV,
            {
                "channel_idx": 1,
                "text": "Client: Hello",
                "sender_timestamp": NOW,
            },
        ),
        runtime.coordinator,
    )
    await hass.async_block_till_done()

    message = captured[EVENT_MESSAGE][0]
    assert message["correlation_key"] == key
    assert [entry["correlation_key"] for entry in message["rx_log_data"]] == [key]


async def test_a_channel_send_carries_its_key_on_every_update(
    hass: HomeAssistant, runtime: SimpleNamespace, captured: dict
) -> None:
    """The send and each later delivery update name the same correlation key."""
    key = create_message_correlation_key(1, NOW)
    runtime.coordinator._pending_rx_logs[key] = [
        {"correlation_key": key, "snr": 3.5, "rssi": -90}
    ]
    await handle_outgoing_message(CHANNEL_SEND, runtime.coordinator)

    assert captured[EVENT_MESSAGE][0]["correlation_key"] == key
    assert captured[EVENT_DELIVERY_UPDATE]
    assert {event["correlation_key"] for event in captured[EVENT_DELIVERY_UPDATE]} == {key}
    assert {
        entry["correlation_key"]
        for event in captured[EVENT_DELIVERY_UPDATE]
        for entry in event["rx_log_data"]
    } == {key}
