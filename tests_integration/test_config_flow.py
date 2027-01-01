"""Config-flow tests exercising the real flow code under Home Assistant.

The unit tier cannot test this (it stubs Home Assistant), so the ~20 flow steps
in config_flow.py had no coverage before this tier. These drive the real flow
handler end to end and assert on the resulting entry.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from meshcore.events import EventType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.meshcore import async_update_options
from custom_components.meshcore.config import Settings
from custom_components.meshcore.const import (
    CONF_BAUDRATE,
    CONF_BLE_ADDRESS,
    CONF_CONNECTION_TYPE,
    CONF_NAME,
    CONF_TCP_HOST,
    CONF_TCP_PORT,
    CONF_USB_PATH,
    CONNECTION_TYPE_BLE,
    CONNECTION_TYPE_TCP,
    CONNECTION_TYPE_USB,
    DOMAIN,
)

PUBKEY = "ab" * 32


async def test_user_flow_tcp_creates_entry(
    recorder_mock, enable_custom_integrations, hass: HomeAssistant
) -> None:
    """User picks TCP, supplies host/port, and an entry is created.

    recorder_mock is required because the integration depends on logbook, which
    in turn depends on recorder; it must be ordered before hass.
    """
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CONNECTION_TYPE: CONNECTION_TYPE_TCP}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "tcp"

    # validate_tcp_input does real device I/O; stub it. async_setup_entry is
    # stubbed so creating the entry doesn't try to connect to a real node.
    with patch(
        "custom_components.meshcore.config_flow.validate_tcp_input",
        return_value={"title": "MeshCore TCP", "name": "MeshCore TCP", "pubkey": "deadbeef0123"},
    ), patch(
        "custom_components.meshcore.async_setup_entry", return_value=True
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_TCP_HOST: "10.0.0.5", CONF_TCP_PORT: 5000},
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_CONNECTION_TYPE] == CONNECTION_TYPE_TCP
    assert result["data"][CONF_TCP_HOST] == "10.0.0.5"
    assert result["data"][CONF_TCP_PORT] == 5000
    # New installs run governed; entries without the setting stay on legacy.
    assert result["options"]["traffic_policy"] == "governed"


async def test_user_flow_cannot_connect(
    recorder_mock, enable_custom_integrations, hass: HomeAssistant
) -> None:
    """A failed TCP validation surfaces a cannot_connect error, not an entry."""
    from custom_components.meshcore.config_flow import CannotConnect

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_CONNECTION_TYPE: CONNECTION_TYPE_TCP}
    )

    with patch(
        "custom_components.meshcore.config_flow.validate_tcp_input",
        side_effect=CannotConnect,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_TCP_HOST: "10.0.0.5", CONF_TCP_PORT: 5000},
        )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


async def test_add_repeater_preserves_selection_on_failed_login(
    recorder_mock, enable_custom_integrations, hass: HomeAssistant
) -> None:
    """A failed repeater login re-renders the form with the chosen repeater selected."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.meshcore.const import CONF_REPEATER_NAME, NodeType

    contacts = [
        {"public_key": "aa" * 32, "adv_name": "Alpha", "type": NodeType.REPEATER.value},
        {"public_key": "bb" * 32, "adv_name": "Bravo", "type": NodeType.REPEATER.value},
    ]
    session = SimpleNamespace(
        connected=True,
        contact_by_prefix=lambda prefix: next(
            (c for c in contacts if c["public_key"].startswith(prefix)), None
        ),
        login=AsyncMock(return_value=None),
    )
    coordinator = SimpleNamespace(
        api=session,
        get_all_contacts=lambda: contacts,
        check_interactive_budget=lambda *_args, **_kwargs: 0.0,
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="flow_repeater",
        data={CONF_CONNECTION_TYPE: CONNECTION_TYPE_TCP, "pubkey": "cc" * 32},
        options={"traffic_policy": "governed"},
    )
    entry.add_to_hass(hass)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coordinator

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"action": "add_repeater"}
    )
    chosen = f"Bravo ({'bb' * 6})"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_REPEATER_NAME: chosen, "password": "wrong"}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"]["base"].startswith("Failed to log in")
    defaults = {
        marker.schema: marker.default()
        for marker in result["data_schema"].schema
        if hasattr(marker, "default")
    }
    assert defaults[CONF_REPEATER_NAME] == chosen


def _identity_event(name: str):
    """Return a SELF_INFO reply for the configured radio."""
    return SimpleNamespace(
        type=EventType.SELF_INFO,
        payload={"public_key": PUBKEY, "name": name},
    )


def _flow_entry(connection_type: str, link_data: dict, name: str) -> MockConfigEntry:
    """Build a version 4 entry for a reconfigure flow."""
    return MockConfigEntry(
        domain=DOMAIN,
        entry_id="flow_reconfigure",
        version=4,
        unique_id=PUBKEY,
        data={
            CONF_CONNECTION_TYPE: connection_type,
            **link_data,
            CONF_NAME: name,
            "pubkey": PUBKEY,
        },
    )


@pytest.mark.parametrize(
    ("connection_type", "link_data"),
    [
        pytest.param(
            CONNECTION_TYPE_USB,
            {CONF_USB_PATH: "/dev/ttyUSB0", CONF_BAUDRATE: 115200},
            id="usb",
        ),
        pytest.param(
            CONNECTION_TYPE_BLE,
            {CONF_BLE_ADDRESS: "AA:BB:CC:DD:EE:FF"},
            id="ble",
        ),
        pytest.param(
            CONNECTION_TYPE_TCP,
            {CONF_TCP_HOST: "10.0.0.5", CONF_TCP_PORT: 5000},
            id="tcp",
        ),
    ],
)
async def test_reconfigure_same_link_uses_running_session(
    recorder_mock,
    enable_custom_integrations,
    hass: HomeAssistant,
    connection_type: str,
    link_data: dict,
) -> None:
    """Saving identical link settings reads the live session instead of opening it twice."""
    entry = _flow_entry(connection_type, link_data, "Old Radio")
    entry.add_to_hass(hass)
    live = SimpleNamespace(
        connected=True,
        connection_type=connection_type,
        **link_data,
        exchange=AsyncMock(return_value=_identity_event("New Radio")),
        connect=AsyncMock(),
        disconnect=AsyncMock(),
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = SimpleNamespace(api=live)

    with patch("custom_components.meshcore.config_flow.BleakScanner") as scanner:
        scanner.return_value.discover = AsyncMock(return_value=[])
        result = await entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_CONNECTION_TYPE: connection_type}
        )
        with patch(
            "custom_components.meshcore.config_flow.RadioSession",
            side_effect=AssertionError("a second session must not be opened"),
        ):
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], link_data
            )
            await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_NAME] == "New Radio"
    assert entry.title == "MeshCore Node New Radio"
    live.exchange.assert_awaited_once_with("send_appstart")
    live.connect.assert_not_awaited()
    live.disconnect.assert_not_awaited()


async def test_reconfigure_new_name_reloads_running_entry(
    recorder_mock,
    enable_custom_integrations,
    hass: HomeAssistant,
) -> None:
    """A renamed companion from the live link is picked up by the running entry."""
    entry = _flow_entry(
        CONNECTION_TYPE_TCP,
        {CONF_TCP_HOST: "10.0.0.5", CONF_TCP_PORT: 5000},
        "Old Radio",
    )
    entry.add_to_hass(hass)
    entry.add_update_listener(async_update_options)
    live = SimpleNamespace(
        connected=True,
        connection_type=CONNECTION_TYPE_TCP,
        tcp_host="10.0.0.5",
        tcp_port=5000,
        exchange=AsyncMock(return_value=_identity_event("New Radio")),
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = SimpleNamespace(
        api=live, settings=Settings.from_entry(entry)
    )

    with patch.object(
        hass.config_entries, "async_reload", new=AsyncMock()
    ) as async_reload:
        result = await entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_CONNECTION_TYPE: CONNECTION_TYPE_TCP}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_TCP_HOST: "10.0.0.5", CONF_TCP_PORT: 5000},
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert entry.data[CONF_NAME] == "New Radio"
    async_reload.assert_awaited_once_with(entry.entry_id)


async def test_reconfigure_changed_link_opens_new_session(
    recorder_mock,
    enable_custom_integrations,
    hass: HomeAssistant,
) -> None:
    """A different endpoint must establish its own link before saving it."""
    entry = _flow_entry(
        CONNECTION_TYPE_TCP,
        {CONF_TCP_HOST: "10.0.0.5", CONF_TCP_PORT: 5000},
        "Radio",
    )
    entry.add_to_hass(hass)
    live = SimpleNamespace(
        connected=True,
        connection_type=CONNECTION_TYPE_TCP,
        tcp_host="10.0.0.5",
        tcp_port=5000,
        exchange=AsyncMock(),
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = SimpleNamespace(api=live)
    new_session = SimpleNamespace(
        connected=True,
        connect=AsyncMock(return_value=True),
        exchange=AsyncMock(return_value=_identity_event("Radio")),
        disconnect=AsyncMock(),
    )

    with patch(
        "custom_components.meshcore.config_flow.RadioSession",
        return_value=new_session,
    ) as radio_session:
        result = await entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_CONNECTION_TYPE: CONNECTION_TYPE_TCP}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_TCP_HOST: "10.0.0.6", CONF_TCP_PORT: 5000},
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert entry.data[CONF_TCP_HOST] == "10.0.0.6"
    radio_session.assert_called_once_with(
        hass=hass,
        connection_type=CONNECTION_TYPE_TCP,
        tcp_host="10.0.0.6",
        tcp_port=5000,
    )
    new_session.connect.assert_awaited_once_with()
    new_session.exchange.assert_awaited_once_with("send_appstart")
    new_session.disconnect.assert_awaited_once_with()
    live.exchange.assert_not_awaited()
