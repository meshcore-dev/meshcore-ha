"""Config-flow tests exercising the real flow code under Home Assistant.

The unit tier cannot test this (it stubs Home Assistant), so the ~20 flow steps
in config_flow.py had no coverage before this tier. These drive the real flow
handler end to end and assert on the resulting entry.
"""
from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.meshcore.const import (
    CONF_CONNECTION_TYPE,
    CONF_TCP_HOST,
    CONF_TCP_PORT,
    CONNECTION_TYPE_TCP,
    DOMAIN,
)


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
