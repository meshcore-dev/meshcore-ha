"""The incoming RX_LOG collector must not be a tracked Home Assistant task."""

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from tests.support.modules import load_module

for _name in ("homeassistant.util", "homeassistant.util.dt", "custom_components.meshcore.events"):
    sys.modules.setdefault(_name, MagicMock())
load_module("const")
LOGBOOK = load_module("logbook")


def _coordinator(adaptive: bool):
    hass = MagicMock()
    config_entry = MagicMock()
    # Close the coroutine like a real scheduler would run it, so the test
    # does not leave an un-awaited coroutine behind.
    config_entry.async_create_background_task.side_effect = lambda _hass, coro, _name: coro.close()
    coordinator = MagicMock()
    coordinator.hass = hass
    coordinator.config_entry = config_entry
    coordinator.settings.adaptive_poll_wait = adaptive
    coordinator.get_channel_info = AsyncMock(return_value={})
    coordinator._outgoing_correlation_keys = set()
    coordinator._pending_rx_logs = {}
    return coordinator


def _event():
    return SimpleNamespace(
        payload={"text": "Alice: hello", "channel_idx": 0, "sender_timestamp": 1234}
    )


async def test_adaptive_collector_runs_as_entry_background_task(monkeypatch):
    monkeypatch.setattr(LOGBOOK, "_INCOMING_POLL_INTERVAL", 0)
    coordinator = _coordinator(adaptive=True)

    await LOGBOOK.handle_channel_message(_event(), coordinator)

    coordinator.config_entry.async_create_background_task.assert_called_once()
    coordinator.hass.async_create_task.assert_not_called()
    args = coordinator.config_entry.async_create_background_task.call_args.args
    assert args[0] is coordinator.hass
    assert asyncio.iscoroutine(args[1])


async def test_fixed_wait_starts_no_collector(monkeypatch):
    monkeypatch.setattr(LOGBOOK, "_INCOMING_FIXED_WAIT", 0)
    coordinator = _coordinator(adaptive=False)

    await LOGBOOK.handle_channel_message(_event(), coordinator)

    coordinator.config_entry.async_create_background_task.assert_not_called()
    coordinator.hass.async_create_task.assert_not_called()
