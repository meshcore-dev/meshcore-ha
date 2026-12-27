"""An entry whose companion was replaced takes over the name and key of the new one."""

from collections import defaultdict

import pytest
from homeassistant.helpers import entity_registry as er
from meshcore.events import Event, EventType
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_capture_events

from custom_components.meshcore import radio as radio_module
from custom_components.meshcore.const import DOMAIN
from custom_components.meshcore.logbook import handle_outgoing_message
from tests.support.fake_radio import FakeRadio

OLD_KEY, NEW_KEY = "aa" * 32, "bb" * 32


@pytest.fixture
async def swap(recorder_mock, enable_custom_integrations, hass, monkeypatch):
    """Set up an entry stored for the old companion with another one connected."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="swap",
        version=4,
        unique_id=OLD_KEY,
        data={
            "connection_type": "tcp",
            "tcp_host": "fixture.invalid",
            "name": "Old Radio",
            "pubkey": OLD_KEY,
        },
        options={"cli_console_enabled": True},
    )
    entry.add_to_hass(hass)
    script = defaultdict(lambda: Event(EventType.ERROR, {"reason": "unscripted"}))

    async def create(_session) -> FakeRadio:
        radio = FakeRadio()
        radio.script = script
        await radio.start()
        return radio

    monkeypatch.setattr(radio_module, "CONNECT_SETTLE_SECONDS", 0)
    monkeypatch.setattr(radio_module.RadioSession, "_create", create)

    async def setup(reported_name: str, key: str = NEW_KEY) -> MockConfigEntry:
        script[("send_appstart",)] = Event(
            EventType.SELF_INFO, {"public_key": key, "name": reported_name}
        )
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.data["pubkey"] == key
        return entry

    yield setup
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("reported", "expected"),
    [("New Radio", "New Radio"), ("", "Old Radio")],
    ids=["named", "unnamed"],
)
async def test_the_new_name_reaches_outgoing_messages(swap, hass, reported, expected) -> None:
    """The entry and sender_name follow the radio; without a reported name the old one stays."""
    events = async_capture_events(hass, "meshcore_message")
    entry = await swap(reported)
    assert entry.data["name"] == expected

    await handle_outgoing_message(
        {"message_type": "channel", "message": "Hi", "channel_idx": 0},
        hass.data[DOMAIN][entry.entry_id],
    )
    await hass.async_block_till_done()
    assert [event.data["sender_name"] for event in events] == [expected]


async def test_the_old_name_is_still_removed_from_unique_ids(swap, hass) -> None:
    """A unique_id from before the name was dropped loses the old name and gets the new key."""
    registry = er.async_get(hass)
    row = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"swap_legacy_{OLD_KEY[:6]}_Old Radio",
        config_entry=hass.config_entries.async_get_entry("swap"),
    )
    await swap("New Radio")
    assert registry.entities.get_entry(row.id).unique_id == f"swap_legacy_{NEW_KEY[:6]}"


async def test_every_entity_id_moves_to_the_new_key(swap, hass) -> None:
    """Entities whose unique_id does not contain the key, like the CLI ones, move too."""
    registry = er.async_get(hass)
    entry = await swap("Old Radio", OLD_KEY)
    before = {row.id: row.entity_id for row in er.async_entries_for_config_entry(registry, "swap")}
    assert {
        "sensor.meshcore_aaaaaa_cli_console",
        "button.meshcore_aaaaaa_cli_run",
        "button.meshcore_aaaaaa_cli_clear",
        "sensor.meshcore_aaaaaa_discovered_summary_old_radio",
        "update.meshcore_aaaaaa_firmware",
    } <= set(before.values())
    assert await hass.config_entries.async_unload(entry.entry_id)

    await swap("New Radio")
    after = {row.id: row.entity_id for row in er.async_entries_for_config_entry(registry, "swap")}
    assert after == {
        row_id: entity_id.replace("_aaaaaa_", "_bbbbbb_") for row_id, entity_id in before.items()
    }
