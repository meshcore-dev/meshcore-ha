"""A tracked sensor node gets no sensors that only a status or neighbor reply can fill."""

import pytest
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.meshcore import async_update_options
from custom_components.meshcore.const import DOMAIN, NodeType
from custom_components.meshcore.coordinator import MeshCoreDataUpdateCoordinator
from custom_components.meshcore.sensor import REPEATER_SENSORS

from .test_config_apply import (  # noqa: F401 - contract_runtime is a fixture
    REPEATER_PREFIX,
    TRACKED_REPEATER,
    _device,
    _edit,
    _record_reloads,
    _registered,
    contract_runtime,
)

DEVICE = f"contract_repeater_{REPEATER_PREFIX}"
STATUS_IDS = {f"{DEVICE}_{d.key}_{REPEATER_PREFIX[:6]}" for d in REPEATER_SENSORS}
NEIGHBOR_COUNT_ID = f"{DEVICE}_neighbor_count"
KEPT_KEYS = ("out_path", "out_path_len", "request_successes", "request_failures")
NODE = {**TRACKED_REPEATER, "neighbors_enabled": True}


@pytest.fixture
def contact_type(monkeypatch: pytest.MonkeyPatch):
    """Set the type the tracked node adverts; None makes its contact unknown."""
    original = MeshCoreDataUpdateCoordinator.get_contact_by_prefix

    def use(node_type: NodeType | None) -> None:
        def lookup(self, prefix: str) -> dict:
            if prefix != REPEATER_PREFIX:
                return original(self, prefix)
            if node_type is None:
                return {}
            return {**original(self, prefix), "type": node_type}

        monkeypatch.setattr(MeshCoreDataUpdateCoordinator, "get_contact_by_prefix", lookup)

    return use


def _unique_ids(hass) -> set[str]:
    return set(_registered(hass, f"{DEVICE}_").values())


def _assert_sensor_node(unique_ids: set[str]) -> None:
    assert not unique_ids & (STATUS_IDS | {NEIGHBOR_COUNT_ID})
    assert {f"{DEVICE}_{key}_{REPEATER_PREFIX[:6]}" for key in KEPT_KEYS} <= unique_ids
    assert any(unique_id.endswith("refresh_firmware") for unique_id in unique_ids)


async def test_setup_skips_them_for_a_sensor_node(contract_runtime, contact_type, hass) -> None:  # noqa: F811
    """Route, reliability and the button stay; the dead sensors are not made."""
    contact_type(NodeType.SENSOR)
    await contract_runtime([NODE])
    _assert_sensor_node(_unique_ids(hass))


@pytest.mark.parametrize("node_type", [NodeType.REPEATER, NodeType.ROOM_SERVER, None])
async def test_other_nodes_keep_them(contract_runtime, contact_type, hass, node_type) -> None:  # noqa: F811
    """A node of another type, or one not heard yet, is treated as a repeater."""
    contact_type(node_type)
    await contract_runtime([NODE])
    assert STATUS_IDS | {NEIGHBOR_COUNT_ID} <= _unique_ids(hass)


async def test_setup_removes_the_ones_an_older_version_made(
    contract_runtime, contact_type, hass  # noqa: F811
) -> None:
    """Only the sensor node's own dead sensors go, disabled ones included."""
    other = {"name": "Other", "pubkey_prefix": "dddddddddddd"}
    registry = er.async_get(hass)
    contact_type(NodeType.SENSOR)

    owner = MockConfigEntry(domain=DOMAIN, entry_id="older")
    owner.add_to_hass(hass)
    for unique_id in STATUS_IDS | {NEIGHBOR_COUNT_ID}:
        registry.async_get_or_create(
            "sensor", DOMAIN, unique_id, config_entry=owner,
            disabled_by=er.RegistryEntryDisabler.USER if unique_id.endswith("count") else None,
        )

    await contract_runtime([NODE, other])

    assert not [e for e in registry.entities.values() if e.unique_id in STATUS_IDS]
    assert not registry.async_get_entity_id("sensor", DOMAIN, NEIGHBOR_COUNT_ID)
    others = _registered(hass, "contract_repeater_dddddddddddd_").values()
    assert len([u for u in others if u.endswith("_dddddd")]) == len(REPEATER_SENSORS) + len(KEPT_KEYS)


async def test_setup_drops_stored_neighbors(
    contract_runtime, contact_type, hass, monkeypatch  # noqa: F811
) -> None:
    """A repeater reflashed as a sensor node does not get its old neighbors back."""
    original = MeshCoreDataUpdateCoordinator.__init__

    def with_neighbors(self, *args, **kwargs) -> None:
        original(self, *args, **kwargs)
        self._repeater_neighbors = {REPEATER_PREFIX: {"ee" * 6: {"snr": 5.0, "secs_ago": 1}}}

    monkeypatch.setattr(MeshCoreDataUpdateCoordinator, "__init__", with_neighbors)
    contact_type(NodeType.SENSOR)

    runtime = await contract_runtime([NODE])

    assert not [u for u in _unique_ids(hass) if "_neighbor_" in u]
    assert REPEATER_PREFIX not in runtime.coordinator._repeater_neighbors


async def test_live_add_and_neighbor_toggle(contract_runtime, contact_type, hass) -> None:  # noqa: F811
    """Tracking a sensor node, or turning its neighbors on, adds none either."""
    contact_type(NodeType.SENSOR)
    runtime = await contract_runtime([])
    runtime.coordinator.set_repeater_firmware(REPEATER_PREFIX, "v1.11.0")
    reloads = _record_reloads(hass)

    for record in (TRACKED_REPEATER, NODE):
        _edit(hass, runtime.entry, repeater_subscriptions=[record])
        await async_update_options(hass, runtime.entry)
        await hass.async_block_till_done()
        assert reloads == []
        _assert_sensor_node(_unique_ids(hass))
        assert _device(hass, DEVICE).sw_version == "v1.11.0"
