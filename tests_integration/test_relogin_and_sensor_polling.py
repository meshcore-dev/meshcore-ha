"""A repeater that lost our login gets a new one, and a sensor node is polled for telemetry.

Adverts and healed routes restart a node's backoff. Neither proves that the
node still knows our login, so they must not postpone the login that follows
five unanswered polls.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from meshcore.events import Event, EventType
from meshcore.packets import BinaryReqType

from custom_components.meshcore.const import NodeType

from .test_traffic_timeline import (  # noqa: F401 - mesh is a fixture
    REPEATER_CONFIG,
    REPEATER_CONTACT,
    REPEATER_PREFIX,
    _answers,
    _binary_key,
    _sent,
    _status,
    _telemetry,
    mesh,
)

KEY = REPEATER_CONTACT["public_key"]


@pytest.fixture
def governed(mesh: SimpleNamespace) -> SimpleNamespace:  # noqa: F811
    """The scripted mesh under Governed, with a login the repeater accepts."""
    mesh.coordinator.apply_traffic_policy("governed")
    mesh.login = mesh.radio.key("_send_login_raw", REPEATER_CONTACT, "secret")
    mesh.radio.script[mesh.login] = _answers(
        mesh.radio,
        Event(EventType.LOGIN_SUCCESS, {"is_admin": True}, {"pubkey_prefix": REPEATER_PREFIX}),
    )
    return mesh


async def _poll(mesh: SimpleNamespace, times: int = 1, *, advert: bool = False) -> None:  # noqa: F811
    for _ in range(times):
        mesh.clock.value += 7200
        await mesh.coordinator._update_repeater(dict(REPEATER_CONFIG))
        if advert:
            mesh.coordinator.rearm_heard_node(KEY)


async def test_adverts_do_not_postpone_the_login(governed: SimpleNamespace) -> None:
    """An advert after every failed poll still leaves the fifth failure countable."""
    radio, coordinator = governed.radio, governed.coordinator
    radio.script[_binary_key(radio, REPEATER_CONTACT, BinaryReqType.STATUS)] = _sent()

    await _poll(governed, 5, advert=True)
    assert governed.login not in radio.calls
    assert coordinator._next_repeater_update_times[REPEATER_PREFIX] == 0

    await _poll(governed)
    assert radio.calls.count(governed.login) == 1


async def test_healed_routes_do_not_postpone_the_login(
    governed: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Path discovery answers without a login, so a healed route proves nothing."""
    radio, coordinator = governed.radio, governed.coordinator
    radio.script[_binary_key(radio, REPEATER_CONTACT, BinaryReqType.STATUS)] = _sent()
    monkeypatch.setattr(coordinator, "_reset_node_path", AsyncMock(return_value=True))
    monkeypatch.setattr(coordinator, "_heal_path", AsyncMock(return_value=True))

    await _poll(governed, 5)
    assert coordinator._repeater_consecutive_failures[REPEATER_PREFIX] < 5
    await _poll(governed)

    assert radio.calls.count(governed.login) == 1


async def test_an_answer_restarts_the_count(governed: SimpleNamespace) -> None:
    """Failures from before the last answer do not lead to a login."""
    radio = governed.radio
    key = _binary_key(radio, REPEATER_CONTACT, BinaryReqType.STATUS)
    radio.script[key] = _sent()
    await _poll(governed, 4, advert=True)
    radio.script[key] = _answers(radio, _status(REPEATER_PREFIX, 42))
    await _poll(governed)
    radio.script[key] = _sent()

    await _poll(governed, 4, advert=True)

    assert governed.login not in radio.calls


async def test_the_count_survives_a_restart(governed: SimpleNamespace) -> None:
    """The snapshot carries the count, so a restart does not start it over."""
    coordinator = governed.coordinator
    coordinator._next_repeater_update_times[REPEATER_PREFIX] = 0
    coordinator._polls_since_answer[REPEATER_PREFIX] = 4
    snapshot = coordinator._traffic_snapshot()
    coordinator._polls_since_answer.clear()
    coordinator._traffic_store = SimpleNamespace(async_load=AsyncMock(return_value=snapshot))

    await coordinator.async_load_traffic_state()

    assert coordinator._polls_since_answer[REPEATER_PREFIX] == 4

    # A file written before the count existed falls back to the status failures.
    del snapshot[REPEATER_PREFIX]["failures"]["since_answer"]
    snapshot[REPEATER_PREFIX]["failures"]["status"] = 3
    await coordinator.async_load_traffic_state()
    assert coordinator._polls_since_answer[REPEATER_PREFIX] == 3


async def test_a_failure_right_after_the_login_counts_from_zero(
    governed: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One dropped packet after a login must not reset the route that carried it."""
    radio, coordinator = governed.radio, governed.coordinator
    radio.script[_binary_key(radio, REPEATER_CONTACT, BinaryReqType.STATUS)] = _sent()
    reset = AsyncMock(return_value=True)
    monkeypatch.setattr(coordinator, "_reset_node_path", reset)
    coordinator._repeater_consecutive_failures[REPEATER_PREFIX] = 2
    coordinator._polls_since_answer[REPEATER_PREFIX] = 5

    await _poll(governed)

    assert radio.calls.count(governed.login) == 1
    assert coordinator._repeater_consecutive_failures[REPEATER_PREFIX] == 1
    assert coordinator._polls_since_answer[REPEATER_PREFIX] == 1
    reset.assert_not_awaited()


async def test_a_manual_status_answer_restarts_the_count(governed: SimpleNamespace) -> None:
    """A status answered outside a poll proves the login works just as well."""
    radio, coordinator = governed.radio, governed.coordinator
    radio.script[_binary_key(radio, REPEATER_CONTACT, BinaryReqType.STATUS)] = _sent()
    coordinator._repeater_consecutive_failures[REPEATER_PREFIX] = 5
    coordinator._polls_since_answer[REPEATER_PREFIX] = 5
    coordinator._next_repeater_update_times[REPEATER_PREFIX] = governed.clock.value + 86400
    coordinator._auto_disabled_devices.add(REPEATER_PREFIX)

    coordinator.record_status_response(KEY)
    assert coordinator._next_repeater_update_times[REPEATER_PREFIX] == governed.clock.value + 7200
    assert REPEATER_PREFIX not in coordinator._auto_disabled_devices
    await _poll(governed)

    assert governed.login not in radio.calls
    assert coordinator._polls_since_answer[REPEATER_PREFIX] == 1


def _ready_to_tick(mesh: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> tuple:  # noqa: F811
    """Let ``_async_update_data`` reach the node loops; return the poll mocks."""
    coordinator = mesh.coordinator
    coordinator._manual_mode_initialized = True
    coordinator._device_info_initialized = True
    coordinator._initial_drain_done = True
    coordinator._coordinator_start_time = mesh.clock.value
    coordinator._last_msg_activity = 10**12
    coordinator._tracked_clients = []
    mesh.radio.script[("get_bat",)] = Event(EventType.BATTERY, {"level": 90})
    status, telemetry = AsyncMock(), AsyncMock()
    monkeypatch.setattr(coordinator, "_update_repeater", status)
    monkeypatch.setattr(coordinator, "_update_node_telemetry", telemetry)
    monkeypatch.setattr(coordinator, "_sync_contacts", AsyncMock())
    return status, telemetry


async def test_a_node_that_only_adverts_is_auto_disabled(
    governed: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An advert resumes polling, but never counts as an answer."""
    coordinator, clock = governed.coordinator, governed.clock
    _ready_to_tick(governed, monkeypatch)
    answered = coordinator._last_successful_request[REPEATER_PREFIX] = clock.value

    clock.value += 119 * 3600
    coordinator._repeater_consecutive_failures[REPEATER_PREFIX] = 1
    coordinator.rearm_heard_node(KEY)
    clock.value += 3600
    await coordinator._async_update_data()
    assert REPEATER_PREFIX in coordinator._auto_disabled_devices

    coordinator.rearm_heard_node(KEY)
    await coordinator._async_update_data()
    assert REPEATER_PREFIX not in coordinator._auto_disabled_devices
    assert coordinator._last_successful_request[REPEATER_PREFIX] == answered

    clock.value += 120 * 3600
    await coordinator._async_update_data()
    assert REPEATER_PREFIX in coordinator._auto_disabled_devices


@pytest.fixture
def sensor_node(governed: SimpleNamespace) -> SimpleNamespace:
    """The tracked node, advertising itself as a sensor."""
    governed.radio.contacts[KEY]["type"] = NodeType.SENSOR
    governed.contact = governed.radio.contacts[KEY]
    return governed


async def test_a_sensor_node_is_polled_for_telemetry(
    sensor_node: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sensor firmware has no status or neighbor reply, so telemetry is the answer."""
    radio, coordinator = sensor_node.radio, sensor_node.coordinator
    neighbors = AsyncMock()
    monkeypatch.setattr(coordinator, "_fetch_repeater_neighbors", neighbors)
    telemetry = _binary_key(radio, sensor_node.contact, BinaryReqType.TELEMETRY)
    status = _binary_key(radio, sensor_node.contact, BinaryReqType.STATUS)
    radio.script[telemetry] = _answers(radio, _telemetry(REPEATER_PREFIX))

    await coordinator._update_repeater({**REPEATER_CONFIG, "neighbors_enabled": True})

    neighbors.assert_not_awaited()
    assert telemetry in radio.calls
    assert status not in radio.calls
    assert coordinator._repeater_consecutive_failures[REPEATER_PREFIX] == 0
    assert coordinator._reliability_stats == {f"{REPEATER_PREFIX}_request_successes": 1}


async def test_a_silent_sensor_node_is_logged_in_to_again(sensor_node: SimpleNamespace) -> None:
    """A sensor node that lost our login recovers the way a repeater does."""
    radio = sensor_node.radio
    radio.script[_binary_key(radio, sensor_node.contact, BinaryReqType.TELEMETRY)] = _sent()
    login = radio.key("_send_login_raw", sensor_node.contact, "secret")
    radio.script[login] = radio.script[sensor_node.login]

    await _poll(sensor_node, 6, advert=True)

    assert radio.calls.count(login) == 1


@pytest.mark.parametrize(("node_type", "polls"), [(NodeType.SENSOR, 0), (NodeType.REPEATER, 1)])
async def test_the_telemetry_loop_leaves_sensor_nodes_to_the_status_loop(
    governed: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, node_type: NodeType, polls: int
) -> None:
    """With telemetry on, a sensor node must not be asked twice per interval."""
    governed.radio.contacts[KEY]["type"] = node_type
    status, telemetry = _ready_to_tick(governed, monkeypatch)

    await governed.coordinator._async_update_data()

    assert status.call_count == 1
    assert telemetry.call_count == polls
