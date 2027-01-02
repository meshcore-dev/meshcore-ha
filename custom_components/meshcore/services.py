"""Services for the MeshCore integration."""
import ast
import asyncio
import logging
import random
import re
import shlex
import time
import uuid
from typing import Any, Final, cast

import voluptuous as vol
from homeassistant.const import MAJOR_VERSION, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Context, HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_register_admin_service

from meshcore.events import EventType

from .binary_sensor import create_contact_sensor
from .const import (
    ATTR_CHANNEL_IDX,
    ATTR_COMMAND,
    ATTR_ENTRY_ID,
    ATTR_FLOOD_FALLBACK,
    ATTR_MAX_ATTEMPTS,
    ATTR_MESSAGE,
    ATTR_NODE_ID,
    ATTR_PUBKEY_PREFIX,
    ATTR_RECORD_TO_CONSOLE,
    ATTR_SCOPE,
    ATTR_TRUNCATE,
    CONTACT_SUFFIX,
    DOMAIN,
    ENTITY_DOMAIN_BINARY_SENSOR,
    MODE_DATA_ONLY,
    SELECT_NO_ADDED,
    SELECT_NO_CONTACTS,
    SELECT_NO_DISCOVERED,
    SERVICE_ADD_SELECTED_CONTACT,
    SERVICE_CLEANUP_UNAVAILABLE_CONTACTS,
    SERVICE_CLEAR_DISCOVERED_CONTACTS,
    SERVICE_CLI_CLEAR,
    SERVICE_EXECUTE_COMMAND,
    SERVICE_EXECUTE_COMMAND_UI,
    SERVICE_GET_CHANNELS,
    SERVICE_GET_CONTACTS,
    SERVICE_GET_DISCOVERED_CONTACT,
    SERVICE_MESSAGE_SCRIPT,
    SERVICE_REMOVE_DISCOVERED_CONTACT,
    SERVICE_REMOVE_SELECTED_CONTACT,
    SERVICE_SEND_CHANNEL_MESSAGE,
    SERVICE_SEND_MESSAGE,
    SERVICE_TRACE,
    get_contact_discovery_mode,
)
from .events import fire_cli_response, fire_message_sent, fire_send_failed, sanitize_event_data
from .traffic import (
    LANE_FLOOD,
    OP_ADVERT,
    OP_CHANNEL_MESSAGE,
    OP_LOGIN,
    OP_MESSAGE,
    OP_NEIGHBOURS,
    OP_PATH_DISCOVERY,
    OP_STATUS,
    OP_TELEMETRY,
    OP_TRACE,
    classify_lane,
)
from .utils import (
    channel_text_budget,
    direct_text_budget,
    extract_pubkey_from_selection,
    truncate_to_bytes,
)

_LOGGER = logging.getLogger(__name__)


# Commands that modify values reported in SELF_INFO.
# After these succeed, send_appstart() refreshes cached self_info
# so sensors and name-change detection pick up the new values.
_SELF_INFO_COMMANDS = frozenset({
    "set_radio",
    "set_tx_power",
    "set_name",
    "set_coords",
    "set_multi_acks",
    "set_advert_loc_policy",
    "set_telemetry_mode_base",
    "set_telemetry_mode_loc",
    "set_telemetry_mode_env",
    "set_manual_add_contacts",
    "import_private_key",
})


# Commands that modify values reported in DEVICE_INFO.
# After these succeed, send_device_query() refreshes cached device_info
# so entities such as Companion Prefix pick up the new values.
_DEVICE_INFO_COMMANDS = frozenset({
    "set_path_hash_mode",
})


# Commands the integration refuses to run for anyone. Each either destroys the
# node's identity, wipes its configuration, or hands the radio raw frames that
# bypass every gate above; none of them has a legitimate caller here. The gate
# also refuses private SDK attributes, which is what a leading underscore is.
DENIED_COMMANDS: Final = frozenset({
    "request_factory_reset",
    "confirm_factory_reset",
    "import_private_key",
    "send_raw_packet",
    "send_raw_data",
})


# SDK command names that wait on a mesh round-trip rather than a local reply.
# They hold the mesh lease, and the ones that wait for a remote frame run
# outside the exchange lock so a minutes-long request cannot stall the message
# drain or any other local command.
_MESH_LEASE_COMMANDS = frozenset({
    "send_advert",
    "send_login",
    "send_path_discovery",
    "send_statusreq",
    "send_telemetry_req",
    "send_trace",
    "send_msg",
    "send_cmd",
    "send_chan_msg",
    "send_logout",
    "send_binary_req",
    "send_anon_req",
    "send_node_discover_req",
    "send_control_data",
    "share_contact",
    "req_neighbours_async",
    "req_regions_async",
    "req_owner_async",
    "req_basic_async",
})
_REMOTE_WAIT_COMMANDS = frozenset({
    "fetch_all_neighbours",
    "send_msg_with_retry",
    "req_status",
    "req_telemetry",
    "req_acl",
})
# What each metered mesh-bound command is, so the budget can pick its lane.
_COMMAND_OPS = {
    "send_advert": OP_ADVERT,
    "send_path_discovery": OP_PATH_DISCOVERY,
    "send_trace": OP_TRACE,
    "send_login": OP_LOGIN,
    "send_statusreq": OP_STATUS,
    "send_telemetry_req": OP_TELEMETRY,
    "fetch_all_neighbours": OP_NEIGHBOURS,
    "send_msg_with_retry": OP_MESSAGE,
    "send_msg": OP_MESSAGE,
    "send_cmd": OP_MESSAGE,
    "send_chan_msg": OP_CHANNEL_MESSAGE,
    "send_logout": OP_LOGIN,
    "send_login_sync": OP_LOGIN,
    "send_path_discovery_sync": OP_PATH_DISCOVERY,
    "send_binary_req": OP_STATUS,
    "send_anon_req": OP_STATUS,
    "send_node_discover_req": OP_PATH_DISCOVERY,
    "send_control_data": OP_PATH_DISCOVERY,
    "share_contact": OP_ADVERT,
    "req_status": OP_STATUS,
    "req_status_sync": OP_STATUS,
    "req_telemetry": OP_TELEMETRY,
    "req_telemetry_sync": OP_TELEMETRY,
    "req_mma_sync": OP_STATUS,
    "req_acl": OP_STATUS,
    "req_acl_sync": OP_STATUS,
    "req_neighbours_async": OP_NEIGHBOURS,
    "req_neighbours_sync": OP_NEIGHBOURS,
    "req_regions_async": OP_STATUS,
    "req_regions_sync": OP_STATUS,
    "req_owner_async": OP_STATUS,
    "req_owner_sync": OP_STATUS,
    "req_basic_async": OP_STATUS,
    "req_basic_sync": OP_STATUS,
}


def _mesh_routing(command_name: str) -> tuple[bool, bool]:
    """Return whether a command needs the mesh lease and waits on a remote reply."""
    waits_remote = command_name.endswith("_sync") or command_name in _REMOTE_WAIT_COMMANDS
    return waits_remote or command_name in _MESH_LEASE_COMMANDS, waits_remote


# Schema for send_message service with either node_id or pubkey_prefix required
SEND_MESSAGE_SCHEMA = vol.Schema(
    {
        vol.Exclusive(ATTR_NODE_ID, 'target'): cv.string,
        vol.Exclusive(ATTR_PUBKEY_PREFIX, 'target'): cv.string,
        vol.Required(ATTR_MESSAGE): cv.string,
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Optional(ATTR_MAX_ATTEMPTS, default=1): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=3)
        ),
        vol.Optional(ATTR_FLOOD_FALLBACK, default=False): cv.boolean,
    }
).extend({vol.Required: vol.Any(ATTR_NODE_ID, ATTR_PUBKEY_PREFIX)})


_MESSAGE_ROUTE_FIELDS: Final = ("out_path", "out_path_len", "out_path_hash_mode")
_MESSAGE_RETRY_DELAY: Final = (0.4, 1.0)
_NO_ROUTE_MAX_ATTEMPTS: Final = 2


class _AckCollector:
    """Watch ACK events across every attempt of one direct message."""

    def __init__(self, api: Any) -> None:
        """Subscribe before the first send so an early ACK is not lost."""
        self._result: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        self._pending: set[str] = set()
        self._early: set[str] = set()
        self._unsubscribe = api.subscribe(EventType.ACK, self._on_ack)

    def _on_ack(self, event: Any) -> None:
        """Resolve the wait when an ACK code from any attempt arrives."""
        attributes = getattr(event, "attributes", None)
        if not isinstance(attributes, dict):
            return
        code = attributes.get("code")
        if not code:
            return
        code = str(code)
        if code in self._pending:
            if not self._result.done():
                self._result.set_result(code)
        else:
            self._early.add(code)

    def expect(self, code: str | None) -> None:
        """Register one attempt's expected ACK code."""
        if not code:
            return
        code = str(code)
        if code in self._early and not self._result.done():
            self._result.set_result(code)
        else:
            self._pending.add(code)

    async def wait(self, timeout: float) -> bool:
        """Wait up to ``timeout`` seconds for any expected ACK."""
        if not self._result.done():
            await asyncio.wait({self._result}, timeout=max(0.0, timeout))
        return self._result.done()

    @property
    def acknowledged(self) -> bool:
        """Whether an ACK arrived, including outside a wait."""
        return self._result.done()

    @property
    def resolved_code(self) -> str | None:
        """The ACK code that resolved the wait, or None while it is pending."""
        return self._result.result() if self._result.done() else None

    def close(self) -> None:
        """Drop the radio subscription."""
        self._unsubscribe()


def _message_ack_details(result: Any) -> tuple[str | None, float]:
    """Return the expected ACK code and timeout from an accepted send."""
    payload = getattr(result, "payload", None)
    if not isinstance(payload, dict):
        return None, 0.0
    expected = payload.get("expected_ack")
    if not expected:
        return None, 0.0
    if isinstance(expected, (bytes, bytearray)):
        code = expected.hex()
    else:
        code = str(expected)
    timeout_ms = payload.get("suggested_timeout", 10000)
    try:
        timeout = (float(timeout_ms) / 1000) * 1.2
    except (TypeError, ValueError):
        timeout = 12.0
    return code, max(0.0, timeout)


def _has_known_route(contact: dict[str, Any]) -> bool:
    """Whether the contact has a route rather than flooding."""
    try:
        return int(contact.get("out_path_len", -1)) >= 0
    except (TypeError, ValueError):
        return False


def _path_reset_disabled_for_message(coordinator: Any, contact: dict[str, Any]) -> bool:
    """Whether the matching tracked node has path resets switched off."""
    public_key = str(contact.get("public_key") or "").lower()
    if not public_key:
        return False
    for attribute in ("_tracked_repeaters", "_tracked_clients"):
        records = getattr(coordinator, attribute, None)
        if not isinstance(records, (list, tuple)):
            continue
        for record in records:
            if not isinstance(record, dict):
                continue
            prefix = str(record.get("pubkey_prefix") or "").lower()
            if prefix and (
                public_key.startswith(prefix) or prefix.startswith(public_key)
            ):
                return bool(record.get("disable_path_reset", False))
    return False


async def _reset_message_route(api: Any, contact: dict[str, Any]) -> bool:
    """Reset the contact route on the companion so the next send floods."""
    try:
        result = await api.exchange("reset_path", contact)
    except Exception as ex:
        _LOGGER.warning("Could not reset route for message retry: %s", ex)
        return False
    if not result or getattr(result, "type", None) == EventType.ERROR:
        _LOGGER.warning(
            "Companion refused route reset for message retry: %s",
            getattr(result, "payload", None),
        )
        return False
    contact["out_path"] = ""
    contact["out_path_len"] = -1
    return True


async def _restore_message_route(
    api: Any, contact: dict[str, Any], old_route: dict[str, Any]
) -> None:
    """Put a previous route back after a failed flood attempt.

    A route learned during the flood attempt wins: leave it alone. If the
    restore command itself fails, keep the contact in its flooded state so the
    integration does not claim a route the companion no longer holds.
    """
    if _has_known_route(contact):
        return
    path = old_route.get("out_path")
    if not isinstance(path, str):
        path = "" if path is None else str(path)
    mode = old_route.get("out_path_hash_mode")
    if isinstance(mode, bool) or not isinstance(mode, int) or mode < 0:
        mode = 0
    old_len = old_route.get("out_path_len")
    if isinstance(old_len, bool) or not isinstance(old_len, int) or old_len < -1:
        old_len = len(path) // (2 * (mode + 1)) if path else 0
    try:
        result = await api.exchange(
            "change_contact_path", contact, path, path_hash_mode=mode
        )
    except Exception as ex:
        _LOGGER.warning("Could not restore previous message route: %s", ex)
        result = None
    if result and getattr(result, "type", None) != EventType.ERROR:
        contact["out_path"] = path
        contact["out_path_len"] = old_len
        contact["out_path_hash_mode"] = mode
    else:
        if result is not None:
            _LOGGER.warning(
                "Companion refused route restore after failed flood: %s",
                getattr(result, "payload", None),
            )
        contact["out_path"] = ""
        contact["out_path_len"] = -1
        contact["out_path_hash_mode"] = -1

# Schema for send_channel_message service
SEND_CHANNEL_MESSAGE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CHANNEL_IDX): cv.positive_int,
        vol.Required(ATTR_MESSAGE): cv.string,
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Optional(ATTR_SCOPE): vol.Any(None, cv.string),
        vol.Optional(ATTR_TRUNCATE, default=False): cv.boolean,
    }
)

# Schema for execute_command service
EXECUTE_COMMAND_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_COMMAND): cv.string,
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Optional(ATTR_RECORD_TO_CONSOLE): cv.boolean,
    }
)

# Schema for execute_command_ui (reads the text.meshcore_command helper)
EXECUTE_COMMAND_UI_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
        vol.Optional(ATTR_RECORD_TO_CONSOLE): cv.boolean,
    }
)

# Schema for UI message service (no parameters needed)
UI_MESSAGE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_ENTRY_ID): cv.string,
    }
)

_UI_HELPER_UNIQUE_ID_SUFFIXES = {
    "recipient_type": ("select", "recipient_type"),
    "channel": ("select", "channel_select"),
    "contact": ("select", "contact_select"),
    "message": ("text", "message_input"),
    "command": ("text", "command_input"),
}


def _ui_service_error(code: str, message: str, **details: Any) -> dict[str, Any]:
    """Build and log a structured UI-helper service error."""
    _LOGGER.error(message)
    return {"error": code, "message": message, **details}


def _entries(hass: HomeAssistant) -> dict[str, Any]:
    """Return the loaded coordinators by entry id, ignoring bookkeeping keys."""
    return {
        entry_id: coordinator
        for entry_id, coordinator in hass.data.get(DOMAIN, {}).items()
        if hasattr(coordinator, "api")
    }


def _connected(coordinator: Any) -> bool:
    """Whether a coordinator's radio can carry a command right now."""
    api = getattr(coordinator, "api", None)
    return bool(api and api.connected)


def resolve_target(
    hass: HomeAssistant,
    call: ServiceCall,
    *,
    prefer_connected: bool = False,
    refuse_ambiguous: bool = False,
) -> tuple[str | None, Any, dict | None]:
    """Pick the entry a service call runs against: (entry_id, coordinator, error).

    A named ``entry_id`` always wins, and a single configured radio answers
    everything. With several radios and no name, the UI helpers refuse rather
    than message the wrong mesh, while every other service keeps taking the
    first candidate it always took — but the choice is logged, because picking
    someone's radio for them is worth saying out loud.
    """
    entry_id = call.data.get(ATTR_ENTRY_ID)
    coordinators = _entries(hass)

    if entry_id:
        coordinator = coordinators.get(entry_id)
        if coordinator is None:
            return None, None, _ui_service_error(
                "config_entry_not_found",
                f"MeshCore config entry not found: {entry_id}",
                entry_id=entry_id,
            )
        return entry_id, coordinator, None

    if not coordinators:
        return None, None, _ui_service_error(
            "config_entry_not_found",
            "No MeshCore config entry is available",
        )

    if len(coordinators) == 1:
        entry_id = next(iter(coordinators))
        return entry_id, coordinators[entry_id], None

    if refuse_ambiguous:
        return None, None, _ui_service_error(
            "ambiguous_config_entry",
            "Multiple MeshCore config entries are available; entry_id is required",
            entry_ids=sorted(coordinators),
        )

    entry_id = next(
        (
            candidate
            for candidate, coordinator in coordinators.items()
            if not prefer_connected or _connected(coordinator)
        ),
        next(iter(coordinators)),
    )
    _LOGGER.info(
        "%s.%s named no entry; using %s of %s",
        call.domain, call.service, entry_id, sorted(coordinators),
    )
    return entry_id, coordinators[entry_id], None


def _resolve_ui_helper_state(
    hass: HomeAssistant,
    entry_id: str,
    helper: str,
) -> tuple[Any | None, str | None, dict | None]:
    """Resolve a UI helper through its registry identity for one config entry."""
    entity_domain, unique_id_suffix = _UI_HELPER_UNIQUE_ID_SUFFIXES[helper]
    unique_id = f"{entry_id}_{unique_id_suffix}"
    entity_id = er.async_get(hass).async_get_entity_id(entity_domain, DOMAIN, unique_id)
    if entity_id is None:
        return None, None, _ui_service_error(
            "helper_not_found",
            f"MeshCore {helper} helper is not registered for config entry {entry_id}",
            entry_id=entry_id,
            helper=helper,
            unique_id=unique_id,
        )
    state = hass.states.get(entity_id)
    if state is None:
        return None, entity_id, _ui_service_error(
            "helper_state_not_found",
            f"MeshCore {helper} helper has no state: {entity_id}",
            entry_id=entry_id,
            helper=helper,
            entity_id=entity_id,
        )
    if state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None, entity_id, _ui_service_error(
            "helper_state_unavailable",
            f"MeshCore {helper} helper is unavailable: {entity_id}",
            entry_id=entry_id,
            helper=helper,
            entity_id=entity_id,
            state=state.state,
        )
    return state, entity_id, None

def _parse_functional_command(command_str: str) -> tuple | None:
    """Parse 'cmd(arg1, kw=val)' format using ast. Returns (name, pos_args, kwargs) or None."""
    m = re.match(r"^(\w+)\s*\((.*)\)\s*$", command_str.strip(), re.DOTALL)
    if not m:
        return None
    cmd_name = m.group(1)
    body = m.group(2).strip()
    if not body:
        return cmd_name, [], {}
    try:
        node = ast.parse(f"_({body})", mode="eval")
        call_node = cast(ast.Call, node.body)
        pos_args = [ast.literal_eval(a) for a in call_node.args]
        kw_args = {kw.arg: ast.literal_eval(kw.value) for kw in call_node.keywords}
        return cmd_name, pos_args, kw_args
    except Exception:
        return None


def _ensure_contact_compat(contact: dict) -> dict:
    """Ensure contact dict has all fields required by the current meshcore SDK.

    Older stored contacts may be missing 'out_path_hash_mode' which was added
    in meshcore SDK ~2.2.20+. Default to -1 (flood) if out_path_len is -1,
    otherwise 0 (mode 0, 1-byte path hash).
    """
    if "out_path_hash_mode" not in contact:
        if contact.get("out_path_len", -1) == -1:
            contact["out_path_hash_mode"] = -1
        else:
            contact["out_path_hash_mode"] = 0
    return contact


def _resolve_contact(arg: str, command_name: str, api: Any, coordinator: Any) -> Any:
    """Look up a contact by pubkey prefix or name. Returns contact dict or None."""
    if len(arg) < 6:
        _LOGGER.error("Invalid pubkey prefix length: %s", arg)
        return None
    if not api or not api.connected:
        _LOGGER.error("Device not connected - cannot resolve contact")
        return None
    contact = api.contact_by_prefix(arg)
    if not contact:
        contact = api.contact_by_name(arg)
    if not contact and command_name == "add_contact":
        for dc in coordinator._discovered_contacts.values():
            if dc.get("public_key", "").startswith(arg) or dc.get("adv_name") == arg:
                return _ensure_contact_compat(dc)
    if not contact:
        _LOGGER.error("Contact not found with key or name: %s", arg)
    if contact:
        return _ensure_contact_compat(contact)
    return contact


def _contact_error(arg: str, command_name: str, api: Any) -> dict:
    """Build a clear, structured error for a failed contact lookup.

    Returned as the command response (instead of a silent None) so the CLI
    Console / execute_command caller sees *why* a contact-typed argument
    failed rather than a vague "(no response)".
    """
    if len(arg) < 6:
        detail = (
            f"'{arg}' is too short — use at least 6 hex characters of the "
            "contact's public key, or its exact name"
        )
        reason = "pubkey_prefix_too_short"
    elif not api or not api.connected:
        detail = "device not connected"
        reason = "not_connected"
    else:
        detail = f"no contact matches '{arg}' by key prefix or name"
        reason = "contact_not_found"
    return {
        "error": reason,
        "command": command_name,
        "argument": arg,
        "detail": detail,
    }


def _error_detail(result: Any) -> str:
    """Describe a refused send the way the firmware reported it."""
    payload = getattr(result, "payload", None)
    if isinstance(payload, dict):
        return str(
            payload.get("code_string")
            or payload.get("reason")
            or payload.get("error_code")
            or payload
        )
    return "unknown"


def _fire_send_failed(
    hass: HomeAssistant, coordinator: Any, *, reason: str, message_type: str, **details: Any
) -> None:
    """Announce a message that never left this radio.

    A failed send used to be a log line and nothing else, so an automation
    could not tell a delivered message from one that was never transmitted.
    """
    fire_send_failed(
        hass,
        getattr(coordinator, "config_entry", None),
        reason=reason,
        message_type=message_type,
        **details,
    )


def _is_contact_sensor(entity: Any) -> bool:
    """Whether a registry entry is one entry's per-contact diagnostic sensor."""
    return (
        entity.platform == DOMAIN
        and entity.domain == ENTITY_DOMAIN_BINARY_SENSOR
        and entity.config_entry_id is not None
        and entity.unique_id.startswith(f"{entity.config_entry_id}_{CONTACT_SUFFIX}_")
    )


def _node_has_tracked_subscription(coordinator, pubkey_prefix: str) -> bool:
    """True when the node has a repeater/client tracking subscription.

    Subscription-backed telemetry/GPS entities recreate dynamically, so
    demote-cleanup must not sweep them; their lifecycle follows the
    subscription. Bidirectional startswith matches the convention used
    for subscription lookups elsewhere (varying prefix lengths).
    """
    for cfg in list(coordinator._tracked_repeaters or []) + list(coordinator._tracked_clients or []):
        cp = cfg.get("pubkey_prefix", "")
        if cp and (pubkey_prefix.startswith(cp) or cp.startswith(pubkey_prefix)):
            return True
    return False


async def async_setup_services(hass: HomeAssistant) -> None:
    """Set up services for MeshCore integration."""
    
    async def async_send_message_service(call: ServiceCall) -> None:
        """Handle sending a message service call."""
        message = call.data[ATTR_MESSAGE]

        # Check which target identifier was provided. The schema cannot express
        # "one of these two", so a call naming neither is refused here rather
        # than raising KeyError from inside the send.
        node_id = call.data.get(ATTR_NODE_ID)
        pubkey_prefix = call.data.get(ATTR_PUBKEY_PREFIX)
        if node_id is not None:
            target_identifier = f"node_id '{node_id}'"
        elif pubkey_prefix is not None:
            target_identifier = f"public key '{pubkey_prefix}'"
        else:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="send_message_target_required",
            )

        config_entry_id, coordinator, _error = resolve_target(
            hass, call, prefer_connected=True
        )
        if coordinator is not None:
            # Get the API from coordinator
            api = coordinator.api
            if api and api.connected:
                collector: _AckCollector | None = None
                try:
                    _LOGGER.debug(
                        "Sending message to %s: %s", target_identifier, message
                    )

                    # The firmware refuses an over-long direct message rather
                    # than cutting it, and reports it as ERR_CODE_TABLE_FULL,
                    # which reads as a full contact table. Say what is wrong
                    # here instead of forwarding that.
                    size = len(message.encode())
                    limit = direct_text_budget()
                    if size > limit:
                        _fire_send_failed(
                            hass,
                            coordinator,
                            reason="too_long",
                            message_type="direct",
                            target=target_identifier,
                            detail=f"{size} bytes, limit {limit}",
                        )
                        raise ServiceValidationError(
                            translation_domain=DOMAIN,
                            translation_key="direct_message_too_long",
                            translation_placeholders={"size": str(size), "limit": str(limit)},
                        )

                    # Get the contact object
                    contact = None
                    contact_name = None
                    if node_id is not None:
                        # Find contact by name
                        contact = api.contact_by_name(node_id)
                    else:
                        # Find contact by pubkey prefix
                        contact = api.contact_by_prefix(pubkey_prefix)
                    if not contact:
                        _LOGGER.error("Contact not found: %s", target_identifier)
                        _fire_send_failed(
                            hass,
                            coordinator,
                            reason="contact_not_found",
                            message_type="direct",
                            target=target_identifier,
                        )
                        return

                    try:
                        coordinator.require_mesh_budget(
                            classify_lane(OP_MESSAGE, contact), contact
                        )
                    except HomeAssistantError as ex:
                        _fire_send_failed(
                            hass,
                            coordinator,
                            reason="traffic_policy",
                            message_type="direct",
                            target=target_identifier,
                            detail=str(ex),
                        )
                        raise

                    requested_attempts = int(call.data.get(ATTR_MAX_ATTEMPTS, 1))
                    flood_fallback = bool(call.data.get(ATTR_FLOOD_FALLBACK, False))
                    retrying = requested_attempts > 1
                    start_timestamp = int(time.time())
                    max_attempts = requested_attempts
                    use_flood_fallback = False
                    if retrying:
                        known_route = _has_known_route(contact)
                        if not known_route:
                            max_attempts = min(max_attempts, _NO_ROUTE_MAX_ATTEMPTS)
                        elif (
                            flood_fallback
                            and len(str(contact.get("public_key") or "")) >= 64
                            and not _path_reset_disabled_for_message(coordinator, contact)
                        ):
                            use_flood_fallback = True
                        collector = _AckCollector(api)

                    if retrying:
                        result = await api.exchange(
                            "send_msg",
                            contact,
                            message,
                            timestamp=start_timestamp,
                            attempt=0,
                        )
                    else:
                        result = await api.exchange("send_msg", contact, message)

                    if result.type == EventType.ERROR:
                        if collector is not None:
                            collector.close()
                            collector = None
                        _LOGGER.warning(
                            "Failed to send message to %s: %s", target_identifier, result.payload
                        )
                        _fire_send_failed(
                            hass,
                            coordinator,
                            reason="rejected",
                            message_type="direct",
                            target=target_identifier,
                            detail=_error_detail(result),
                        )
                    else:
                        # Use the actual contact name for logging when available
                        display_name = contact_name if contact_name else target_identifier
                        pubkey = contact.get("public_key", "Unknown")
                        _LOGGER.info("Successfully sent message to %s, pubkey: %s", display_name, pubkey)

                        # Fire-and-forget: wait for ACK in background so the
                        # service call returns immediately after sending.
                        send_id = uuid.uuid4().hex[:8]
                        sent = {
                            "message": message,
                            "device": config_entry_id,
                            "message_type": "direct",
                            "receiver": contact.get("adv_name") or contact.get("name"),
                            "contact_public_key": pubkey,
                            "send_id": send_id,
                        }

                        # The radio has taken the message: say so now rather
                        # than after the ACK wait, which may last ten seconds
                        # and may end in nothing. ``progressive`` marks this as
                        # the interim word; the post-ACK event below is final.
                        fire_message_sent(
                            hass,
                            coordinator.config_entry,
                            {
                                **sent,
                                "timestamp": int(time.time()),
                                "ack_received": False,
                                "progressive": True,
                            },
                        )

                        if retrying:
                            # Bind every loop-scoped value this background task
                            # reads by value at task-creation time, as in the
                            # single-attempt path below.
                            async def _wait_and_retry(
                                entry=coordinator.config_entry,
                                api=api,
                                coordinator=coordinator,
                                contact=contact,
                                message=message,
                                result=result,
                                collector=collector,
                                display_name=display_name,
                                sent=sent,
                                send_timestamp=start_timestamp,
                                max_attempts=max_attempts,
                                use_flood_fallback=use_flood_fallback,
                            ):
                                """Background: wait for ACK, retry, then fire final event."""
                                acked = False
                                attempts = 1
                                old_route = None
                                reset_done = False
                                flood_attempt = False
                                flood_acked = False
                                restored = False
                                current = result
                                try:
                                    while True:
                                        ack_code, ack_timeout = _message_ack_details(current)
                                        if not ack_code:
                                            break
                                        collector.expect(ack_code)
                                        if await collector.wait(ack_timeout):
                                            acked = True
                                            if (
                                                flood_attempt
                                                and collector.resolved_code == ack_code
                                            ):
                                                flood_acked = True
                                            _LOGGER.info(
                                                "ACK received for message to %s", display_name
                                            )
                                            break
                                        _LOGGER.info("ACK timeout for message to %s", display_name)
                                        if attempts >= max_attempts:
                                            break
                                        if collector.acknowledged:
                                            acked = True
                                            break
                                        next_attempt = attempts
                                        flood_attempt = (
                                            use_flood_fallback
                                            and next_attempt == max_attempts - 1
                                        )
                                        lane = (
                                            LANE_FLOOD
                                            if flood_attempt
                                            else classify_lane(OP_MESSAGE, contact)
                                        )
                                        if flood_attempt:
                                            if not coordinator.has_interactive_budget(
                                                lane, contact
                                            ):
                                                _LOGGER.info(
                                                    "Stopping retries for message to %s: %s lane empty",
                                                    display_name,
                                                    lane,
                                                )
                                                break
                                            old_route = {
                                                field: contact.get(field)
                                                for field in _MESSAGE_ROUTE_FIELDS
                                            }
                                            if not await _reset_message_route(api, contact):
                                                await _restore_message_route(
                                                    api, contact, old_route
                                                )
                                                old_route = None
                                                restored = True
                                                break
                                            reset_done = True
                                            if collector.acknowledged:
                                                acked = True
                                                break
                                            if coordinator.check_interactive_budget(
                                                lane, contact
                                            ):
                                                _LOGGER.info(
                                                    "Stopping retries for message to %s: %s lane empty",
                                                    display_name,
                                                    lane,
                                                )
                                                await _restore_message_route(
                                                    api, contact, old_route
                                                )
                                                restored = True
                                                break
                                        elif coordinator.check_interactive_budget(lane, contact):
                                            _LOGGER.info(
                                                "Stopping retries for message to %s: %s lane empty",
                                                display_name,
                                                lane,
                                            )
                                            break
                                        await asyncio.sleep(random.uniform(*_MESSAGE_RETRY_DELAY))
                                        if collector.acknowledged:
                                            acked = True
                                            break
                                        _LOGGER.info(
                                            "Retry %d of %d for message to %s",
                                            next_attempt + 1,
                                            max_attempts,
                                            display_name,
                                        )
                                        try:
                                            next_result = await api.exchange(
                                                "send_msg",
                                                contact,
                                                message,
                                                timestamp=send_timestamp,
                                                attempt=next_attempt,
                                            )
                                        except Exception as ex:
                                            _LOGGER.warning(
                                                "Retry for message to %s failed: %s",
                                                display_name,
                                                ex,
                                            )
                                            break
                                        if (
                                            not next_result
                                            or getattr(next_result, "type", None)
                                            == EventType.ERROR
                                        ):
                                            _LOGGER.warning(
                                                "Companion refused retry for message to %s: %s",
                                                display_name,
                                                getattr(next_result, "payload", None),
                                            )
                                            break
                                        current = next_result
                                        attempts += 1
                                except asyncio.CancelledError:
                                    if reset_done and not flood_acked:
                                        await _restore_message_route(
                                            api, contact, old_route or {}
                                        )
                                        restored = True
                                    raise
                                except Exception as ex:
                                    _LOGGER.debug(
                                        "Error retrying message to %s: %s", display_name, ex
                                    )
                                finally:
                                    collector.close()
                                    # Restore the old route unless the flood
                                    # attempt itself was acknowledged or a new
                                    # route was learned meanwhile.
                                    if (
                                        reset_done
                                        and not restored
                                        and not flood_acked
                                    ):
                                        await _restore_message_route(
                                            api, contact, old_route or {}
                                        )

                                fire_message_sent(
                                    hass,
                                    entry,
                                    {
                                        **sent,
                                        "timestamp": int(time.time()),
                                        "ack_received": acked,
                                        "attempts": attempts,
                                    },
                                )

                            # Retain the task reference (HA-native; ties it to the event
                            # loop so it cannot be GC'd before the ACK resolves).
                            hass.async_create_background_task(
                                _wait_and_retry(),
                                name=f"{DOMAIN}_ack_{send_id}",
                            )
                            collector = None
                        else:
                            # Bind every loop-scoped value this background task reads
                            # by value at task-creation time. Without this, the deferred
                            # task reads the loop variables when it *executes* (~0.5-1s
                            # later, after the ACK), by which point the
                            # ``for config_entry_id, ...`` loop may have advanced past
                            # the sending coordinator to a trailing non-coordinator key,
                            # corrupting ``device``.
                            async def _wait_for_ack_and_notify(
                                entry=coordinator.config_entry,
                                api=api,
                                result=result,
                                display_name=display_name,
                                sent=sent,
                            ):
                                """Background: wait for ACK then fire delivery event."""
                                ack_received = False
                                try:
                                    expected_ack = result.payload.get("expected_ack")
                                    suggested_timeout = result.payload.get("suggested_timeout", 10000)
                                    if expected_ack:
                                        ack_code = expected_ack.hex() if isinstance(expected_ack, bytes) else str(expected_ack)
                                        ack_timeout = (suggested_timeout / 1000) * 1.2
                                        _LOGGER.debug(
                                            "Waiting for ACK (code=%s, timeout=%.1fs) for message to %s",
                                            ack_code[:8], ack_timeout, display_name
                                        )
                                        ack_event = await api.wait_for(
                                            EventType.ACK,
                                            {"code": ack_code},
                                            ack_timeout,
                                        )
                                        ack_received = ack_event is not None
                                        if ack_received:
                                            _LOGGER.info("ACK received for message to %s", display_name)
                                        else:
                                            _LOGGER.info("ACK timeout for message to %s", display_name)
                                except Exception as ack_ex:
                                    _LOGGER.debug("Error waiting for ACK: %s", ack_ex)

                                fire_message_sent(
                                    hass,
                                    entry,
                                    {
                                        **sent,
                                        "timestamp": int(time.time()),
                                        "ack_received": ack_received,
                                    },
                                )

                            # Retain the task reference (HA-native; ties it to the event
                            # loop so it cannot be GC'd before the ACK resolves).
                            hass.async_create_background_task(
                                _wait_for_ack_and_notify(),
                                name=f"{DOMAIN}_ack_{send_id}",
                            )
                except HomeAssistantError:
                    if collector is not None:
                        collector.close()
                    raise
                except Exception as ex:
                    if collector is not None:
                        collector.close()
                    _LOGGER.error(
                        "Error sending message to %s: %s", target_identifier, ex
                    )
                    _fire_send_failed(
                        hass,
                        coordinator,
                        reason="send_failed",
                        message_type="direct",
                        target=target_identifier,
                        detail=str(ex),
                    )
            else:
                _LOGGER.error(
                    "Cannot send to %s: %s is not connected",
                    target_identifier, config_entry_id,
                )
                _fire_send_failed(
                    hass,
                    coordinator,
                    reason="not_connected",
                    message_type="direct",
                    target=target_identifier,
                )

    async def async_send_channel_message_service(call: ServiceCall) -> None:
        """Handle sending a channel message service call."""
        channel_idx = call.data[ATTR_CHANNEL_IDX]
        message = call.data[ATTR_MESSAGE]
        scope = call.data.get(ATTR_SCOPE)
        truncate = call.data.get(ATTR_TRUNCATE, False)

        config_entry_id, coordinator, _error = resolve_target(
            hass, call, prefer_connected=True
        )
        if coordinator is not None:
            # Get the API from coordinator
            api = coordinator.api
            if api and api.connected:
                try:
                    _LOGGER.debug(
                        "Sending message to channel %s: %s", channel_idx, message
                    )

                    # Cut or refuse before anything else reads the text, so the
                    # send, the outgoing event and the delivery tracking that
                    # sizes its repeat window from it all see the same bytes.
                    size = len(message.encode())
                    limit = channel_text_budget(api.node_name)
                    truncated = size > limit
                    if truncated and not truncate:
                        _fire_send_failed(
                            hass,
                            coordinator,
                            reason="too_long",
                            message_type="channel",
                            channel_idx=channel_idx,
                            detail=f"{size} bytes, limit {limit}",
                        )
                        raise ServiceValidationError(
                            translation_domain=DOMAIN,
                            translation_key="channel_message_too_long",
                            translation_placeholders={"size": str(size), "limit": str(limit)},
                        )
                    if truncated:
                        message = truncate_to_bytes(message, limit)
                        _LOGGER.info(
                            "Channel %s message cut from %s to %s bytes to fit the "
                            "firmware budget",
                            channel_idx, size, len(message.encode()),
                        )

                    try:
                        coordinator.require_mesh_budget(classify_lane(OP_CHANNEL_MESSAGE))
                    except HomeAssistantError as ex:
                        _fire_send_failed(
                            hass,
                            coordinator,
                            reason="traffic_policy",
                            message_type="channel",
                            channel_idx=channel_idx,
                            detail=str(ex),
                        )
                        raise

                    # Establish the scope even for global sends. A previous reset
                    # may have failed; never inherit uncertain device state.
                    async with api.transaction():
                        try:
                            try:
                                scope_result = await api.exchange("set_flood_scope", scope)
                                if getattr(scope_result, "type", None) != EventType.OK:
                                    raise HomeAssistantError("Flood scope was not acknowledged")
                            except Exception as ex:
                                raise HomeAssistantError(
                                    "Message not sent: could not confirm the requested flood scope"
                                ) from ex

                            fallback_timestamp = int(time.time())
                            result = await api.exchange(
                                "send_chan_msg",
                                channel_idx,
                                message,
                                timestamp=fallback_timestamp,
                            )
                        finally:
                            # Cleanup must not hide a send/set error, turn an
                            # accepted transmission into a retry, or swallow cancellation.
                            from homeassistant.components import persistent_notification

                            notification_id = f"meshcore_scope_reset_{config_entry_id}"
                            try:
                                reset_result = await api.exchange("set_flood_scope", None)
                                if getattr(reset_result, "type", None) != EventType.OK:
                                    raise HomeAssistantError("Flood scope reset was not acknowledged")
                            except Exception:
                                _LOGGER.warning(
                                    "Flood scope cleanup failed for %s; transmission is not retried",
                                    config_entry_id, exc_info=True,
                                )
                                persistent_notification.async_create(
                                    hass,
                                    "The radio did not confirm clearing its flood scope. "
                                    "A message may already have been sent: do not resend it "
                                    "just because of this warning. The next channel send will "
                                    "require explicit scope confirmation before transmitting.",
                                    title="MeshCore flood scope cleanup failed",
                                    notification_id=notification_id,
                                )
                            else:
                                persistent_notification.async_dismiss(hass, notification_id)

                    if result.type == EventType.ERROR:
                        _LOGGER.warning(
                            "Failed to send message to channel %s: %s", channel_idx, result.payload
                        )
                        _fire_send_failed(
                            hass,
                            coordinator,
                            reason="rejected",
                            message_type="channel",
                            channel_idx=channel_idx,
                            detail=_error_detail(result),
                        )
                    else:
                        _LOGGER.info(
                            "Successfully sent message to channel %s", channel_idx
                        )

                        # Use the actual timestamp from the device response if available,
                        # otherwise fall back to the server-side timestamp we passed in.
                        # This avoids clock drift between HA and the device breaking correlation.
                        send_timestamp = fallback_timestamp
                        if hasattr(result, 'payload') and isinstance(result.payload, dict):
                            device_ts = result.payload.get("timestamp")
                            if device_ts and isinstance(device_ts, (int, float)):
                                send_timestamp = int(device_ts)
                                if send_timestamp != fallback_timestamp:
                                    _LOGGER.debug(
                                        "Using device timestamp %s instead of server timestamp %s",
                                        send_timestamp, fallback_timestamp
                                    )

                        # Create outgoing message event data
                        outgoing_msg = {
                            "message": message,
                            "device": config_entry_id,
                            "message_type": "channel",
                            "receiver": f"channel_{channel_idx}",
                            "timestamp": int(time.time()),
                            "channel_idx": channel_idx,
                            "send_timestamp": send_timestamp,
                            "send_id": uuid.uuid4().hex[:8],
                            "scope": scope,
                            "truncated": truncated,
                        }
                        # Fire event for outgoing message to update message-related entities
                        fire_message_sent(hass, coordinator.config_entry, outgoing_msg)
                except HomeAssistantError:
                    raise
                except Exception as ex:
                    _LOGGER.error(
                        "Error sending message to channel %s: %s", channel_idx, ex
                    )
                    _fire_send_failed(
                        hass,
                        coordinator,
                        reason="send_failed",
                        message_type="channel",
                        channel_idx=channel_idx,
                        detail=str(ex),
                    )
            else:
                _LOGGER.error(
                    "Cannot send to channel %s: %s is not connected",
                    channel_idx, config_entry_id,
                )
                _fire_send_failed(
                    hass,
                    coordinator,
                    reason="not_connected",
                    message_type="channel",
                    channel_idx=channel_idx,
                )

    # Create combined message script service
    async def async_message_script_service(call: ServiceCall) -> dict[str, Any] | None:
        """Handle the combined messaging script service that works with UI helpers."""
        entry_id, _coordinator, error = resolve_target(hass, call, refuse_ambiguous=True)
        if error:
            return error

        recipient_type, _, error = _resolve_ui_helper_state(
            hass, entry_id, "recipient_type"
        )
        if error:
            return error
            
        # Get recipient type value
        recipient_type_value = recipient_type.state
        
        # Get message from text entity
        message_entity, message_entity_id, error = _resolve_ui_helper_state(
            hass, entry_id, "message"
        )
        if error:
            return error
            
        message = message_entity.state
        
        if not message:
            return _ui_service_error(
                "message_empty",
                f"MeshCore message helper is empty for config entry {entry_id}",
                entry_id=entry_id,
                entity_id=message_entity_id,
            )
            
        # Handle based on recipient type
        if recipient_type_value == "Channel":
            # Get channel selection
            channel_entity, _, error = _resolve_ui_helper_state(
                hass, entry_id, "channel"
            )
            if error:
                return error

            # Get the channel_idx from attributes
            channel_idx = channel_entity.attributes.get("channel_idx")
            if channel_idx is None:
                return _ui_service_error(
                    "helper_value_missing",
                    f"MeshCore channel helper has no channel index for config entry {entry_id}",
                    entry_id=entry_id,
                    helper="channel",
                )

            # Create channel message service call
            channel_call = create_service_call(
                DOMAIN, 
                SERVICE_SEND_CHANNEL_MESSAGE, 
                {"channel_idx": channel_idx, "message": message, "entry_id": entry_id},
                hass=hass,
            )
            
            # Send the channel message
            await async_send_channel_message_service(channel_call)
            
        elif recipient_type_value == "Contact":
            # Get contact selection
            contact_entity, _, error = _resolve_ui_helper_state(
                hass, entry_id, "contact"
            )
            if error:
                return error
                
            # Get the public key from attributes
            pubkey_prefix = contact_entity.attributes.get("public_key_prefix")
            if not pubkey_prefix:
                return _ui_service_error(
                    "helper_value_missing",
                    f"MeshCore contact helper has no public key for config entry {entry_id}",
                    entry_id=entry_id,
                    helper="contact",
                )
                
            # Create contact message service call
            contact_call = create_service_call(
                DOMAIN, 
                SERVICE_SEND_MESSAGE, 
                {"pubkey_prefix": pubkey_prefix, "message": message, "entry_id": entry_id},
                hass=hass,
            )
            
            # Send the direct message
            await async_send_message_service(contact_call)
        else:
            return _ui_service_error(
                "invalid_recipient_type",
                f"Unknown recipient type for config entry {entry_id}: {recipient_type_value}",
                entry_id=entry_id,
                recipient_type=recipient_type_value,
            )
            
        # Clear the message input after sending
        try:
            await hass.services.async_call(
                "text", 
                "set_value", 
                {"entity_id": message_entity_id, "value": ""},
                blocking=False
            )
        except Exception as ex:
            _LOGGER.warning(f"Could not clear message input: {ex}")
        return {"success": True}
    
    async def _async_run_command(call: ServiceCall):
        """Parse and run an execute_command call; return the normalized response.

        The command targeting / normalization core shared by execute_command and
        execute_command_ui. Recording to the CLI console (record_to_console) is
        layered on by async_execute_command_service, not here.
        """
        command_str = call.data[ATTR_COMMAND]

        # Support both functional: cmd(arg1, kw=val) and positional: cmd arg1 arg2
        functional = _parse_functional_command(command_str)
        if functional:
            command_name, pos_literals, kw_literals = functional
            arguments = None
        else:
            try:
                parts = shlex.split(command_str)
            except Exception as ex:
                _LOGGER.error("Error parsing command: %s", ex)
                return
            if not parts:
                _LOGGER.error("No command specified")
                return
            command_name = parts[0]
            arguments = parts[1:]
            pos_literals = None
            kw_literals = {}
        
        _LOGGER.debug("Executing command: %s with arguments: %s", command_name, arguments)

        if command_name in DENIED_COMMANDS or command_name.startswith("_"):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_denied",
                translation_placeholders={"command": command_name},
            )

        config_entry_id, coordinator, _error = resolve_target(
            hass, call, prefer_connected=True
        )
        if coordinator is None or not _connected(coordinator):
            _LOGGER.error("Failed to execute command on any device: %s", command_name)
            return

        api = coordinator.api
        try:
            # Resolve the command by name through the session's gate
            sig_params = api.command_parameters(command_name)

            if sig_params is None:
                _LOGGER.error("Command not found: %s", command_name)
                return
            
            # Define known command parameter types
            # Format: {command_name: [param1_type, param2_type, ...]}
            command_param_types = {
                # Device commands with no parameters
                "send_appstart": [],
                "send_device_query": [],
                "reboot": [],
                "get_bat": [],
                "get_time": [],
                "get_self_telemetry": [],
                "get_custom_vars": [],
                "export_private_key": [],
                "sign_start": [],
                "sign_finish": [],
                "get_stats_core": [],
                "get_stats_radio": [],
                "get_stats_packets": [],
                "get_allowed_repeat_freq": [],
                "get_path_hash_mode": [],

                # Contact commands
                "get_contacts": ["int"],  # lastmod parameter (optional, defaults to 0)
                "reset_path": ["contact"],
                "share_contact": ["contact"],
                "export_contact": ["contact"],
                "remove_contact": ["contact"],
                "import_contact": ["bytes"],
                "update_contact": ["contact", "str", "str"],  # contact, path, flags
                "add_contact": ["contact"],
                "change_contact_path": ["contact", "str"],  # contact, path hex[:hash_mode]
                "change_contact_flags": ["contact", "int"],
                "set_autoadd_config": ["int"],
                "get_autoadd_config": [],

                # Messaging commands
                "get_msg": ["float"],  # timeout (optional)
                "send_login": ["contact", "str"],
                "send_logout": ["contact"],
                "send_statusreq": ["contact"],
                "send_telemetry_req": ["contact"],
                "send_msg": ["contact", "str", "int"],  # contact, message, timestamp (optional)
                "send_msg_with_retry": ["contact", "str"],  # contact, message (many optional params)
                "send_chan_msg": ["int", "str", "int"],  # channel, message, timestamp
                "send_cmd": ["contact", "str", "int"],  # contact, command, timestamp (optional)
                "send_anon_req": ["contact", "int"],
                "send_binary_req": ["contact", "int"],  # contact, BinaryReqType (int enum)
                "send_path_discovery": ["contact"],
                "send_login_sync": ["contact", "str"],
                "send_path_discovery_sync": ["contact"],
                "send_trace": ["int", "int", "int", "bytes"],  # auth_code, tag, flags, path
                "set_flood_scope": ["str"],

                # Binary commands
                "req_telemetry": ["contact", "int"],  # contact, timeout
                "req_telemetry_sync": ["contact", "int"],
                "req_mma": ["contact", "int", "int"],  # contact, timeout, min_timeout
                "req_mma_sync": ["contact", "int", "int", "int"],  # contact, start, end, timeout
                "req_acl": ["contact", "int"],  # contact, timeout
                "req_acl_sync": ["contact", "int"],
                "req_status": ["contact"],
                "req_status_sync": ["contact"],
                "req_neighbours_async": ["contact"],
                "req_neighbours_sync": ["contact"],
                "fetch_all_neighbours": ["contact"],
                "req_regions_async": ["contact"],
                "req_regions_sync": ["contact"],
                "req_owner_async": ["contact"],
                "req_owner_sync": ["contact"],
                "req_basic_async": ["contact"],
                "req_basic_sync": ["contact"],

                # Control data commands
                "send_control_data": ["int", "bytes"],  # control_type, payload
                "send_node_discover_req": ["int", "bool"],  # filter, prefix_only (tag/since optional)

                # Device configuration commands
                "send_advert": ["bool"],
                "set_name": ["str"],
                "set_time": ["int"],
                "set_tx_power": ["int"],
                "set_devicepin": ["int"],
                "set_multi_acks": ["int"],
                "set_coords": ["float", "float"],
                "set_radio": ["float", "float", "int", "int"],
                "set_tuning": ["int", "int"],
                "set_telemetry_mode_base": ["int"],
                "set_telemetry_mode_loc": ["int"],
                "set_telemetry_mode_env": ["int"],
                "set_manual_add_contacts": ["bool"],
                "set_advert_loc_policy": ["int"],
                "set_other_params": ["bool", "int", "int", "int", "int"],  # 5 parameters
                "set_custom_var": ["str", "str"],  # key, value
                "set_path_hash_mode": ["int"],
                "import_private_key": ["bytes"],
                "sign_data": ["bytes"],
                "sign": ["bytes", "int"],  # data, chunk_size (timeout optional)
                "get_channel": ["int"],
                "set_channel": ["int", "str", "bytes"],
            }
            
            param_types = command_param_types.get(command_name, [])
            prepared_args = []
            prepared_kwargs = {}

            if pos_literals is not None:
                # Functional format: values are already-typed Python literals
                for i, val in enumerate(pos_literals):
                    ptype = param_types[i] if i < len(param_types) else None
                    if ptype == "contact":
                        contact = _resolve_contact(str(val), command_name, api, coordinator)
                        if contact is None:
                            return _contact_error(str(val), command_name, api)
                        prepared_args.append(contact)
                    else:
                        prepared_args.append(val)
                if kw_literals:
                    for kw_name, kw_val in kw_literals.items():
                        if kw_name not in sig_params:
                            _LOGGER.error("Unknown keyword '%s' for command '%s'", kw_name, command_name)
                            return {"error": "unknown_keyword", "command": command_name, "argument": kw_name}
                        idx = sig_params.index(kw_name)
                        ptype = param_types[idx] if idx < len(param_types) else None
                        if ptype == "contact":
                            original_kw = str(kw_val)
                            kw_val = _resolve_contact(original_kw, command_name, api, coordinator)
                            if kw_val is None:
                                return _contact_error(original_kw, command_name, api)
                        prepared_kwargs[kw_name] = kw_val
            else:
                # Space-separated format: convert string arguments by declared type
                for i, arg in enumerate(arguments or []):
                    param_type = param_types[i] if i < len(param_types) else "str"
                    if param_type == "contact":
                        contact = _resolve_contact(arg, command_name, api, coordinator)
                        if contact is None:
                            return _contact_error(arg, command_name, api)
                        prepared_args.append(contact)
                    elif param_type == "int":
                        try:
                            prepared_args.append(int(arg))
                        except ValueError:
                            _LOGGER.error("Could not convert '%s' to integer", arg)
                            return {"error": "invalid_argument", "command": command_name, "detail": f"{arg} is not a valid int"}
                    elif param_type == "float":
                        try:
                            prepared_args.append(float(arg))
                        except ValueError:
                            _LOGGER.error("Could not convert '%s' to float", arg)
                            return {"error": "invalid_argument", "command": command_name, "detail": f"{arg} is not a valid float"}
                    elif param_type == "bool":
                        if arg.lower() in ("true", "yes", "y", "1"):
                            prepared_args.append(True)
                        elif arg.lower() in ("false", "no", "n", "0"):
                            prepared_args.append(False)
                        else:
                            _LOGGER.error("Could not convert '%s' to boolean", arg)
                            return {"error": "invalid_argument", "command": command_name, "detail": f"{arg} is not a valid bool"}
                    elif param_type == "bytes":
                        try:
                            prepared_args.append(bytes.fromhex(arg))
                        except ValueError:
                            _LOGGER.error("Could not convert '%s' to bytes - invalid hex string", arg)
                            return {"error": "invalid_argument", "command": command_name, "detail": f"{arg} is not hex"}
                    else:
                        prepared_args.append(arg)

            # get_msg and raw SYNC_NEXT_MESSAGE consume the shared chat queue.
            raw_data = prepared_args[0] if prepared_args else prepared_kwargs.get("data")
            drains_messages = command_name == "get_msg" or (
                command_name == "send"
                and isinstance(raw_data, (bytes, bytearray))
                and raw_data[:1] == b"\x0a"
            )
            if drains_messages and not coordinator.consume_incoming_messages:
                return {"error": "Incoming message consumption is disabled"}

            _LOGGER.debug("Executing %s args=%s kwargs=%s", command_name, prepared_args, prepared_kwargs)
            needs_lease, waits_remote = _mesh_routing(command_name)
            run = api.invoke if waits_remote else api.exchange
            if needs_lease:
                target = next(
                    (arg for arg in [*prepared_args, *prepared_kwargs.values()] if isinstance(arg, dict)), None
                )
                coordinator.require_mesh_budget(
                    classify_lane(_COMMAND_OPS.get(command_name, OP_STATUS), target),
                    target,
                )
                async with api.mesh_lease():
                    result = await run(command_name, *prepared_args, **prepared_kwargs)
            else:
                result = await run(command_name, *prepared_args, **prepared_kwargs)

            # A status answered on request proves the node is reachable, just
            # like a scheduled poll would; malformed answers (uptime 0) do not.
            if (
                command_name == "req_status_sync"
                and isinstance(result, dict)
                and result.get("uptime", 0)
            ):
                status_target = next(
                    (arg for arg in [*prepared_args, *prepared_kwargs.values()] if isinstance(arg, dict)),
                    None,
                )
                if status_target:
                    coordinator.record_status_response(status_target.get("public_key", ""))

            # Refresh SELF_INFO after commands that modify config values
            # so HA sensors immediately reflect the new state.
            if command_name in _SELF_INFO_COMMANDS and result.type != EventType.ERROR:
                try:
                    appstart_result = await api.exchange("send_appstart")
                    api.cache_self_info_event(appstart_result)
                except Exception as ex:
                    _LOGGER.warning(
                        "Failed to refresh SELF_INFO after %s: %s",
                        command_name, ex,
                    )

            # path_hash_mode is reported in DEVICE_INFO, not SELF_INFO.
            if command_name in _DEVICE_INFO_COMMANDS and result.type != EventType.ERROR:
                try:
                    await api.exchange("send_device_query")
                except Exception as ex:
                    _LOGGER.warning(
                        "Failed to refresh DEVICE_INFO after %s: %s",
                        command_name, ex,
                    )

            # Update coordinator channel info after set_channel
            if command_name == "set_channel" and result.type != EventType.ERROR:
                channel_idx = prepared_args[0]
                # Fetch updated channel info
                channel_info_result = await api.exchange("get_channel", channel_idx)
                if channel_info_result.type != EventType.ERROR:
                    coordinator._channel_info[channel_idx] = channel_info_result.payload
                    _LOGGER.info(f"Updated channel {channel_idx} info: {channel_info_result.payload}")
                    # Trigger coordinator update to refresh select entities
                    coordinator.async_update_listeners()

            # Mark contacts as dirty after add_contact or remove_contact so next ensure_contacts() will sync
            if command_name == "add_contact" and result.type != EventType.ERROR:
                api.mark_contacts_dirty()
                # Also add to coordinator and trigger immediate update
                contact_to_add = prepared_args[0]
                if contact_to_add and isinstance(contact_to_add, dict):
                    pubkey = contact_to_add.get("public_key")
                    if pubkey:
                        # Mark as added to node
                        contact_to_add["added_to_node"] = True

                        # Add to coordinator if not already present
                        prefix = pubkey[:12]
                        if prefix not in coordinator._contacts:
                            coordinator._contacts[prefix] = contact_to_add

                        # Mark contact as dirty so binary sensors update
                        coordinator.mark_contact_dirty(prefix)

                        # Create binary sensor entity if one doesn't exist yet
                        try:
                            add_entities_cb = getattr(coordinator, "binary_sensor_async_add_entities", None)
                            if add_entities_cb:
                                sensor = create_contact_sensor(coordinator, contact_to_add)
                                if sensor:
                                    add_entities_cb([sensor])
                        except Exception as sensor_ex:
                            _LOGGER.warning("Failed to create binary sensor for contact %s: %s", prefix, sensor_ex)

                        coordinator._publish_contacts()
            elif command_name == "remove_contact" and result.type != EventType.ERROR:
                api.mark_contacts_dirty()
                # Also remove from SDK's internal contacts dict and coordinator
                contact_to_remove = prepared_args[0]
                if contact_to_remove and isinstance(contact_to_remove, dict):
                    pubkey = contact_to_remove.get("public_key")
                    if pubkey:
                        # Remove from the node's cached contact table
                        api.forget_contact(pubkey)

                        # Remove from coordinator and trigger immediate update
                        prefix = pubkey[:12]
                        if prefix in coordinator._contacts:
                            del coordinator._contacts[prefix]

                        # Mark contact as dirty so binary sensors update
                        coordinator.mark_contact_dirty(prefix)

                        # Data-only mode is exactly when a demoted
                        # contact (added -> discovered) must lose its
                        # per-contact entities: nothing else deletes
                        # them, and waiting for eviction or stale
                        # cleanup is too late. In full mode the contact
                        # stays a valid discovered entity, so this is
                        # gated off. The coordinator owns the teardown.
                        if (
                            get_contact_discovery_mode(coordinator.config_entry)
                            == MODE_DATA_ONLY
                        ):
                            _LOGGER.info(
                                "Data-only mode: removing entities for demoted contact %s",
                                prefix,
                            )
                            coordinator._remove_discovered_contact_entities(pubkey)

                        coordinator._publish_contacts()

            # Normalize the SDK return value into a JSON-safe response.
            # Possible shapes:
            #   * Event with .payload dict — send_* / set_* commands
            #   * Plain dict — req_*_sync (awaited response payload)
            #   * list / scalar / str — wrapped as {"result": <value>}
            #   * None — req_*_sync on timeout / no response
            if getattr(result, "type", None) == EventType.ERROR and not isinstance(result.payload, dict):
                return {"error": "rejected", "command": command_name}
            if hasattr(result, "payload") and isinstance(result.payload, dict):
                response = {
                    k: (v.hex() if isinstance(v, bytes) else v)
                    for k, v in result.payload.items()
                }
                _LOGGER.info(
                    "Command result: %s with payload: %s",
                    result.type, response,
                )
                if result.type == EventType.ERROR:
                    response.setdefault("error", "rejected")
                    if len(response) == 1:
                        response["command"] = command_name
                    return response
                if response:
                    return response
                event_type = getattr(result.type, "value", result.type)
                return {"event": str(event_type), "command": command_name}
            if isinstance(result, dict):
                response = {
                    k: (v.hex() if isinstance(v, bytes) else v)
                    for k, v in result.items()
                }
                _LOGGER.info("Command result: %s", response)
                return response
            if result is None:
                _LOGGER.info(
                    "Command %s returned no response", command_name,
                )
                return {"error": "no_response", "command": command_name}
            # Any other non-None shape (list / scalar / string) returned by
            # req_*_sync helpers — e.g. req_telemetry_sync (lpp list),
            # req_mma_sync / req_acl_sync, req_regions_sync (str). These are
            # primitives-only by construction, so wrap as-is for the caller.
            _LOGGER.info("Command result: %s", result)
            return {"result": result}

        except HomeAssistantError:
            raise
        except Exception as ex:
            _LOGGER.error("Error executing command %s: %s", command_name, ex)
            return {"error": "exception", "command": command_name, "detail": str(ex)}

    def _record_cli_console(call: ServiceCall, response: Any) -> None:
        """Record a command/response pair to the console and fire the event.

        Shared by execute_command / execute_command_ui when record_to_console is
        set. _async_run_command returns None on total failure (no connected
        device / unknown command) and an {"error": ...} dict for explicit
        no-response; both count as errors in the transcript.
        """
        is_error = response is None or (
            isinstance(response, dict) and "error" in response
        )
        command_str = call.data[ATTR_COMMAND]
        coordinator = _resolve_console_coordinator(call)
        expose_secrets = getattr(getattr(coordinator, "settings", None), "expose_secrets", False) is True
        response = sanitize_event_data(response, redact=not expose_secrets)
        if coordinator is not None:
            coordinator.record_cli_console(command_str, response, is_error)
        fire_cli_response(
            hass,
            getattr(coordinator, "config_entry", None),
            command=command_str,
            response=response,
            is_error=is_error,
            requested_entry_id=call.data.get(ATTR_ENTRY_ID),
        )

    async def async_execute_command_service(call: ServiceCall):
        """Handle execute command service call.

        Runs the command and returns its normalized response. When
        record_to_console is set, the command/response pair is also appended to
        the CLI Console transcript and a meshcore_cli_response event is fired so
        the output is visible in the UI.
        """
        response = await _async_run_command(call)
        if call.data.get(ATTR_RECORD_TO_CONSOLE):
            _record_cli_console(call, response)
        return response

    async def async_execute_command_ui_service(call: ServiceCall):
        """Execute command from the text helper entity.

        Reads text.meshcore_command, runs it, and clears the input. Passes
        record_to_console through so the CLI Console Run button (which sets the
        flag) captures the response in the transcript.
        """
        entry_id, _coordinator, error = resolve_target(hass, call, refuse_ambiguous=True)
        if error:
            return error
        record_to_console = call.data.get(ATTR_RECORD_TO_CONSOLE, False)

        command_entity, command_entity_id, error = _resolve_ui_helper_state(
            hass, entry_id, "command"
        )
        if error:
            return error

        command = command_entity.state

        if not command:
            return _ui_service_error(
                "command_empty",
                f"MeshCore command helper is empty for config entry {entry_id}",
                entry_id=entry_id,
                entity_id=command_entity_id,
            )

        # Create command service call
        command_call = create_service_call(
            DOMAIN,
            SERVICE_EXECUTE_COMMAND,
            {
                "command": command,
                "entry_id": entry_id,
                "record_to_console": record_to_console,
            },
            hass=hass,
            context=call.context,
        )

        # Execute the command (records to the console when the flag is set)
        response = await async_execute_command_service(command_call)

        # Clear the command input after execution
        try:
            await hass.services.async_call(
                "text",
                "set_value",
                {"entity_id": command_entity_id, "value": ""},
                blocking=False
            )
        except Exception as ex:
            _LOGGER.warning(f"Could not clear command input: {ex}")

        return response

    def _resolve_console_coordinator(call: ServiceCall) -> Any:
        """Pick the coordinator a CLI console command recorded against."""
        _entry_id, coordinator, _error = resolve_target(hass, call, prefer_connected=True)
        return coordinator

    async def async_cli_clear_service(call: ServiceCall) -> None:
        """Clear the CLI console transcript.

        Clears the resolved coordinator when an entry_id is given, otherwise
        clears every configured coordinator's console.
        """
        entry_id = call.data.get(ATTR_ENTRY_ID)
        for config_entry_id, coordinator in hass.data[DOMAIN].items():
            if not hasattr(coordinator, "clear_cli_console"):
                continue
            if entry_id and entry_id != config_entry_id:
                continue
            coordinator.clear_cli_console()

    # Register services
    hass.services.async_register(
        DOMAIN,
        SERVICE_SEND_MESSAGE,
        async_send_message_service,
        schema=SEND_MESSAGE_SCHEMA,
    )
    
    hass.services.async_register(
        DOMAIN,
        SERVICE_SEND_CHANNEL_MESSAGE,
        async_send_channel_message_service,
        schema=SEND_CHANNEL_MESSAGE_SCHEMA,
    )
    
    # Register the execute command services
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_EXECUTE_COMMAND,
        async_execute_command_service,
        schema=EXECUTE_COMMAND_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
    
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_EXECUTE_COMMAND_UI,
        async_execute_command_ui_service,
        schema=EXECUTE_COMMAND_UI_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

    # cli_console_clear empties the CLI Console transcript. The console itself is
    # populated by execute_command / execute_command_ui with record_to_console.
    hass.services.async_register(
        DOMAIN,
        SERVICE_CLI_CLEAR,
        async_cli_clear_service,
        schema=UI_MESSAGE_SCHEMA,
    )

    # Register the combined UI message service
    hass.services.async_register(
        DOMAIN,
        SERVICE_MESSAGE_SCRIPT,
        async_message_script_service,
        schema=UI_MESSAGE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )

    async def async_add_selected_contact_service(call: ServiceCall) -> None:
        """Add the contact selected in the discovered contact select entity."""
        entry_id, _coordinator, error = resolve_target(hass, call, refuse_ambiguous=True)
        if error:
            raise HomeAssistantError(error["error"])
        registry = er.async_get(hass)
        select_entity_id = registry.async_get_entity_id(
            "select", DOMAIN, f"{entry_id}_discovered_contact_select"
        )

        if not select_entity_id:
            _LOGGER.error("Discovered contact select entity not found")
            return

        select_entity = hass.states.get(select_entity_id)
        if not select_entity:
            _LOGGER.error(f"Could not get state for {select_entity_id}")
            return

        selected_option = select_entity.state
        if not selected_option or selected_option in [SELECT_NO_CONTACTS, SELECT_NO_DISCOVERED]:
            _LOGGER.error("No contact selected")
            return

        pubkey_prefix = extract_pubkey_from_selection(selected_option)
        if not pubkey_prefix:
            _LOGGER.error(f"Could not parse pubkey from selection: {selected_option}")
            return

        # Call execute_command with add_contact
        command_call = create_service_call(
            DOMAIN,
            SERVICE_EXECUTE_COMMAND,
            {"command": f"add_contact {pubkey_prefix}", "entry_id": entry_id},
            hass=hass,
            context=call.context,
        )
        await async_execute_command_service(command_call)

    async def async_remove_selected_contact_service(call: ServiceCall) -> None:
        """Remove the contact selected in the added contact select entity."""
        entry_id, _coordinator, error = resolve_target(hass, call, refuse_ambiguous=True)
        if error:
            raise HomeAssistantError(error["error"])
        registry = er.async_get(hass)
        select_entity_id = registry.async_get_entity_id(
            "select", DOMAIN, f"{entry_id}_added_contact_select"
        )

        if not select_entity_id:
            _LOGGER.error("Added contact select entity not found")
            return

        select_entity = hass.states.get(select_entity_id)
        if not select_entity:
            _LOGGER.error(f"Could not get state for {select_entity_id}")
            return

        selected_option = select_entity.state
        if not selected_option or selected_option in [SELECT_NO_CONTACTS, SELECT_NO_ADDED]:
            _LOGGER.error("No contact selected")
            return

        pubkey_prefix = extract_pubkey_from_selection(selected_option)
        if not pubkey_prefix:
            _LOGGER.error(f"Could not parse pubkey from selection: {selected_option}")
            return

        # Call execute_command with remove_contact
        command_call = create_service_call(
            DOMAIN,
            SERVICE_EXECUTE_COMMAND,
            {"command": f"remove_contact {pubkey_prefix}", "entry_id": entry_id},
            hass=hass,
            context=call.context,
        )
        await async_execute_command_service(command_call)

    async def async_remove_discovered_contact_service(call: ServiceCall) -> None:
        """Remove a discovered contact from the discovered contacts list."""
        entry_id = call.data.get(ATTR_ENTRY_ID)
        pubkey_prefix = call.data.get(ATTR_PUBKEY_PREFIX)

        entry_id, coordinator, error = resolve_target(
            hass, call, refuse_ambiguous=not pubkey_prefix
        )
        if error:
            raise HomeAssistantError(error["error"])

        # If pubkey_prefix not provided, get from discovered contact select entity
        if not pubkey_prefix:
            registry = er.async_get(hass)
            select_entity_id = registry.async_get_entity_id(
                "select", DOMAIN, f"{entry_id}_discovered_contact_select"
            )
            select_entity = hass.states.get(select_entity_id) if select_entity_id else None
            selected_option = select_entity.state if select_entity else None
            if selected_option in (SELECT_NO_CONTACTS, SELECT_NO_DISCOVERED):
                selected_option = None
            pubkey_prefix = (
                extract_pubkey_from_selection(selected_option) if selected_option else None
            )
            if not pubkey_prefix:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="discovered_contact_not_selected",
                )

        matches = [
            key for key in coordinator._discovered_contacts
            if key.startswith(pubkey_prefix)
        ]
        if not matches:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="discovered_contact_not_found",
                translation_placeholders={"prefix": pubkey_prefix},
            )
        if len(matches) > 1:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="discovered_contact_ambiguous",
                translation_placeholders={
                    "prefix": pubkey_prefix, "count": str(len(matches)),
                },
            )
        full_pubkey = matches[0]
        pubkey_prefix = full_pubkey[:12]

        # Remove from discovered contacts
        contact_name = coordinator._discovered_contacts[full_pubkey].get("adv_name", "Unknown")
        del coordinator._discovered_contacts[full_pubkey]
        _LOGGER.info(f"Removed discovered contact: {contact_name} ({pubkey_prefix})")

        coordinator._save_discovered_contacts()

        # Mark contact as dirty so binary sensors update
        coordinator.mark_contact_dirty(pubkey_prefix)

        # A contact on the node keeps its entities: it shares the contact
        # sensor's unique_id with its discovered record, so only the stale
        # record goes; before the node's contact list has been read, any
        # contact may be on the node, so the removal of its entities waits for
        # the first refresh that has the list. Otherwise the coordinator
        # removes the contact sensor and, unless a tracking subscription owns
        # them, the node's telemetry and GPS-tracker entities. In data-only/off
        # modes there is no contact sensor and that part is a no-op.
        if coordinator.may_remove_discovered_entities(full_pubkey):
            coordinator._remove_discovered_contact_entities(full_pubkey)
        else:
            coordinator.defer_discovered_teardown(full_pubkey)

        coordinator._publish_contacts()

    # Register the contact management services. Both run add_contact /
    # remove_contact on the radio, so they are admin services like the
    # execute_command they delegate to.
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_ADD_SELECTED_CONTACT,
        async_add_selected_contact_service,
        schema=UI_MESSAGE_SCHEMA,
    )

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_REMOVE_SELECTED_CONTACT,
        async_remove_selected_contact_service,
        schema=UI_MESSAGE_SCHEMA,
    )

    # The three contact cleanup services delete entities and stored contact
    # data. Home Assistant lets only administrators delete a registry entity,
    # so these are admin services too; a call with no user (an automation)
    # still runs.
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_REMOVE_DISCOVERED_CONTACT,
        async_remove_discovered_contact_service,
        schema=vol.Schema({
            vol.Optional(ATTR_ENTRY_ID): cv.string,
            vol.Optional(ATTR_PUBKEY_PREFIX): cv.string,
        }),
    )

    async def async_cleanup_unavailable_contacts_service(call: ServiceCall) -> None:
        """Remove unavailable per-contact binary sensors.

        Only the per-contact diagnostic sensors, identified by their registry
        owner and unique_id: a message entity, a fault flag or a broker sensor
        is not a contact, and an unavailable one is not rubbish to sweep up.
        Without an entry_id every entry is cleaned, as it always has been.
        """
        entry_id = call.data.get(ATTR_ENTRY_ID)

        entity_registry = er.async_get(hass)
        removed_count = 0

        for entity in list(entity_registry.entities.values()):
            if entry_id and entity.config_entry_id != entry_id:
                continue
            if not _is_contact_sensor(entity):
                continue

            # Check if entity is unavailable
            state = hass.states.get(entity.entity_id)
            if state and state.state == "unavailable":
                _LOGGER.info(f"Removing unavailable entity: {entity.entity_id}")
                entity_registry.async_remove(entity.entity_id)
                removed_count += 1
                owner = hass.data.get(DOMAIN, {}).get(entity.config_entry_id)
                if hasattr(owner, "forget_contact_sensor"):
                    owner.forget_contact_sensor(entity.unique_id.rsplit("_", 1)[-1])

        _LOGGER.info(f"Removed {removed_count} unavailable MeshCore contact sensors")

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_CLEANUP_UNAVAILABLE_CONTACTS,
        async_cleanup_unavailable_contacts_service,
        schema=UI_MESSAGE_SCHEMA,
    )

    async def async_clear_discovered_contacts_service(call: ServiceCall) -> None:
        """Remove discovered contacts, optionally filtered by age.

        When days_threshold is provided, only contacts whose lastmod is older
        than the threshold are removed and contacts with added_to_node=True
        are preserved. When omitted, all discovered contacts are removed
        (original behavior).
        """
        entry_id = call.data.get(ATTR_ENTRY_ID)

        coordinator = None
        if entry_id:
            coordinator = hass.data[DOMAIN].get(entry_id)
        else:
            for coord in hass.data[DOMAIN].values():
                if hasattr(coord, "api"):
                    coordinator = coord
                    break

        if not coordinator:
            _LOGGER.error("Could not find coordinator")
            return

        days_threshold = call.data.get("days_threshold")
        if days_threshold:
            # Threshold-based cleanup: only remove stale contacts
            await coordinator._cleanup_stale_discovered_contacts(days_threshold)
        else:
            # Original behavior: clear all discovered contacts
            entity_registry = er.async_get(hass)
            removed_count = len(coordinator._discovered_contacts)

            # Removal runs unconditionally. In data-only/off modes discovered
            # contacts have no per-contact entity, so async_get_entity_id
            # returns None and the removal is a no-op; the dict clear below is
            # the whole operation. Running it in every mode also clears any
            # entity orphaned by a prior mode switch.
            # Before the node's contact list is read, every contact may be on
            # the node: drop the records, keep the entities.
            for public_key in list(coordinator._discovered_contacts.keys()):
                if not coordinator.may_remove_discovered_entities(public_key):
                    coordinator.defer_discovered_teardown(public_key)
                    continue
                pubkey_prefix = public_key[:12]
                coordinator.tracked_diagnostic_binary_contacts.discard(public_key)

                # Post-PR-#236 contact unique_ids are scoped by entry_id; the
                # migration at __init__.py:_migrate_unique_ids_scope_contact_diagnostics
                # guarantees every existing entity uses this format.
                unique_id = f"{coordinator.config_entry.entry_id}_contact_{pubkey_prefix}"
                entity_id = entity_registry.async_get_entity_id(
                    "binary_sensor", DOMAIN, unique_id
                )
                if entity_id:
                    entity_registry.async_remove(entity_id)

            coordinator._discovered_contacts.clear()
            coordinator._save_discovered_contacts()
            coordinator._publish_contacts()

            await coordinator._cleanup_stale_discovered_contacts(365)
            _LOGGER.info(f"Cleared {removed_count} discovered contacts")

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_CLEAR_DISCOVERED_CONTACTS,
        async_clear_discovered_contacts_service,
        schema=vol.Schema({
            vol.Optional(ATTR_ENTRY_ID): cv.string,
            vol.Optional("days_threshold"): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=365)
            ),
        }),
    )

    # ── Structured query services (get_contacts, get_channels, trace) ──
    # These services return structured responses (SupportsResponse.ONLY) so
    # companion integrations don't have to string-scrape execute_command output.
    # See docs/docs/companion-integration-api.md for the published surface.

    def _resolve_coordinator(call: ServiceCall) -> Any:
        """Locate the coordinator a query service should read from."""
        _entry_id, coordinator, _error = resolve_target(hass, call)
        return coordinator

    async def async_get_contacts_service(call: ServiceCall) -> dict:
        """Return the device's known contacts as a structured list.

        Delegates to ``coordinator.get_all_contacts()`` so the result includes
        both contacts saved to the device and those only discovered via
        advertisements. ``added_to_node`` and ``pubkey_prefix`` are set by
        the coordinator; ``out_path_hash_mode`` is backfilled for older
        records via ``_ensure_contact_compat``.
        """
        coordinator = _resolve_coordinator(call)
        if coordinator is None:
            return {"contacts": [], "error": "no_coordinator"}

        try:
            raw_contacts = coordinator.get_all_contacts() or []
        except Exception as ex:
            _LOGGER.error("get_contacts: coordinator access failed: %s", ex)
            return {"contacts": [], "error": "coordinator_error"}

        contacts_out = []
        for contact in raw_contacts:
            if not isinstance(contact, dict):
                continue
            c = _ensure_contact_compat(dict(contact))
            # get_all_contacts populates pubkey_prefix; double-check for
            # older records that somehow made it through without one.
            if "pubkey_prefix" not in c:
                pk = c.get("public_key") or ""
                if pk:
                    c["pubkey_prefix"] = pk[:12]
            contacts_out.append(c)

        return {"contacts": contacts_out}

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_CONTACTS,
        async_get_contacts_service,
        schema=vol.Schema({vol.Optional(ATTR_ENTRY_ID): cv.string}),
        supports_response=SupportsResponse.ONLY,
    )

    async def async_get_discovered_contact_service(call: ServiceCall) -> dict:
        """Return the full data dict for a single discovered contact.

        In data-only mode discovered contacts have no per-contact entity, so
        this is the supported way to inspect one. ``pubkey_prefix`` matches any
        discovered contact whose full public key starts with the given value
        (the 12-char prefix shown in the discovered-contact dropdown works, as
        does a full key). The returned dict carries only data already exposed
        via ``get_contacts`` and the dropdown -- pubkeys are mesh-advertised,
        not secret -- so this opens no new data-exposure surface.
        """
        pubkey_prefix = call.data.get(ATTR_PUBKEY_PREFIX)
        # Defense-in-depth for direct / non-schema callers: an empty or 1-char
        # prefix would match an arbitrary contact (str.startswith("") is always
        # True). The vol.Schema min-length below is the primary boundary check;
        # this inline guard protects callers that bypass schema validation.
        if not pubkey_prefix or len(pubkey_prefix) < 2:
            return {"contact": None, "error": "invalid_prefix"}
        coordinator = _resolve_coordinator(call)
        if coordinator is None:
            return {"contact": None, "error": "no_coordinator"}

        match = None
        try:
            for pubkey, contact in coordinator._discovered_contacts.items():
                if pubkey.startswith(pubkey_prefix):
                    match = contact
                    break
        except Exception as ex:
            _LOGGER.error("get_discovered_contact: coordinator access failed: %s", ex)
            return {"contact": None, "error": "coordinator_error"}

        if match is None:
            return {"contact": None, "error": "not_found", "pubkey_prefix": pubkey_prefix}

        c = _ensure_contact_compat(dict(match))
        pk = c.get("public_key") or ""
        if pk and "pubkey_prefix" not in c:
            c["pubkey_prefix"] = pk[:12]
        return {"contact": c}

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_DISCOVERED_CONTACT,
        async_get_discovered_contact_service,
        schema=vol.Schema({
            # Min length 2 is the canonical input-validation boundary (security
            # rubric S-04): rejects the empty/1-char prefix that would match an
            # arbitrary discovered contact via str.startswith.
            vol.Required(ATTR_PUBKEY_PREFIX): vol.All(cv.string, vol.Length(min=2)),
            vol.Optional(ATTR_ENTRY_ID): cv.string,
        }),
        supports_response=SupportsResponse.ONLY,
    )

    async def async_get_channels_service(call: ServiceCall) -> dict:
        """Return the device's configured channels as a structured list.

        Reads cached info from ``coordinator._channel_info`` (same source the
        sidebar-panel's ``ws_get_channels`` uses) so this is a pure query
        that never issues an on-device request. Unused channel slots
        (empty name or ``(unused)``) are filtered out. The shared secret is
        never returned — only its presence via ``shared_secret_present``.
        """
        coordinator = _resolve_coordinator(call)
        if coordinator is None:
            return {"channels": [], "error": "no_coordinator"}

        try:
            max_ch = int(getattr(coordinator, "max_channels", 0) or 0)
        except Exception:
            max_ch = 0

        channel_info_map = getattr(coordinator, "_channel_info", {}) or {}

        channels_out = []
        for channel_idx in range(max_ch):
            info = channel_info_map.get(channel_idx) or {}
            if not info:
                continue
            channel_name = info.get("channel_name", "") or ""
            # Skip unused/unconfigured channel slots so companions only see
            # real channels the user could actually send to.
            if not channel_name or channel_name == "(unused)":
                continue
            entry = {
                "channel_idx": channel_idx,
                "channel_name": channel_name,
                # Don't leak the shared secret; only surface presence.
                "shared_secret_present": bool(info.get("channel_secret")),
            }
            channels_out.append(entry)

        return {"channels": channels_out}

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_CHANNELS,
        async_get_channels_service,
        schema=vol.Schema({vol.Optional(ATTR_ENTRY_ID): cv.string}),
        supports_response=SupportsResponse.ONLY,
    )

    async def async_trace_service(call: ServiceCall) -> dict:
        """Trace the route to a contact and return hop/path/round-trip info.

        Ported from the sidebar-panel's ``ws_trace`` so the service honours
        the same validated behavior:

          * Only contacts saved to the device can be traced — firmware's
            path-discovery handler rejects discovered-only contacts with
            ERR_CODE_NOT_FOUND, so fail fast with ``contact_not_on_device``.
          * Flood contacts (``out_path_len == -1``) run a path-discovery
            pass first. The PATH_RESPONSE listener is registered before the
            PATH_REQ is sent to close the race where the response could
            arrive before the subscription was live. Firmware rejection
            (ERROR) and timeout surface as distinct error strings.
          * The trace packet is built as outbound_hops + target + reverse
            (outbound_hops) with 1-byte per-hop hashes (flags=0). The
            round-trip hash list is required by the firmware TRACE
            handler (Mesh.cpp:41-66) for the sender to receive the echo,
            and 1-byte hashes are empirically the only width that
            completes reliably in production meshes.
          * Every failure mode returns a structured ``{"trace": null,
            "error": "..."}`` dict so automations never see an exception.
            The one exception is the governed traffic policy refusing the
            send, which raises like every other metered service call.
        """
        pubkey_prefix = call.data[ATTR_PUBKEY_PREFIX]
        requested_timeout_s = float(call.data.get("timeout", 15))

        coordinator = _resolve_coordinator(call)
        if coordinator is None:
            return {"trace": None, "error": "no_coordinator"}

        api = coordinator.api
        if not api or not api.connected:
            return {"trace": None, "error": "not_connected"}

        # Prefer coordinator.get_contact_by_prefix (searches added +
        # discovered), fall back to the SDK lookup used elsewhere. This
        # matches the sidebar-panel's behavior so discovered-only contacts
        # can be recognised and rejected with a clear error.
        contact = None
        get_by_prefix = getattr(coordinator, "get_contact_by_prefix", None)
        if callable(get_by_prefix):
            contact = get_by_prefix(pubkey_prefix) or None
        if not contact:
            contact = _resolve_contact(pubkey_prefix, "trace", api, coordinator)
        if not contact:
            return {"trace": None, "error": "contact_not_found"}

        # Firmware CMD_SEND_PATH_DISCOVERY_REQ memcmps the target pubkey
        # against the on-device contact table; discovered-only contacts are
        # rejected with ERR_CODE_NOT_FOUND. Fail fast with an actionable
        # error instead of paying for the firmware round-trip.
        if not contact.get("added_to_node"):
            return {"trace": None, "error": "contact_not_on_device"}

        public_key = contact.get("public_key") or ""
        if not public_key:
            return {"trace": None, "error": "contact_missing_pubkey"}

        tag = random.randint(0, 0xFFFFFFFF)

        out_path_len = contact.get("out_path_len", -1)
        coordinator.require_mesh_budget(classify_lane(OP_TRACE, contact), contact)
        out_path_hash_mode = contact.get("out_path_hash_mode", 0)
        out_path_hex = contact.get("out_path", "") or ""

        # ── Flood contact: run path discovery first ──
        if out_path_len == -1:
            try:
                # Validated here so a malformed key keeps its own error code.
                bytes.fromhex(public_key)
            except (ValueError, TypeError) as ex:
                _LOGGER.error("trace: bad pubkey hex for path discovery: %s", ex)
                return {"trace": None, "error": "contact_missing_pubkey"}

            # The session arms the PATH_RESPONSE listener before it sends and
            # filters on the resolved contact's own 12-hex prefix -- the form
            # the firmware echoes back -- so a 6-character request matches its
            # reply instead of timing out. The 15s floor is kept: two-hop flood
            # round-trips routinely run 5-12s under real LoRa conditions.
            try:
                send_result, path_event = await api.path_discovery(
                    contact,
                    min_timeout=15.0,
                    max_timeout=30.0,
                )
            except Exception as ex:
                _LOGGER.error("trace: path discovery send raised: %s", ex)
                return {"trace": None, "error": "path_discovery_failed"}

            if send_result is None:
                return {
                    "trace": None,
                    "error": "path_discovery_failed",
                    "reason": "no_firmware_ack",
                }

            if getattr(send_result, "type", None) == EventType.ERROR:
                # Firmware PacketType.ERROR carries {"error_code",
                # "code_string"} when mapped, or {"reason"} for reader
                # parse-failures. Accept either shape.
                reason = "unknown"
                if isinstance(send_result.payload, dict):
                    p = send_result.payload
                    reason = (
                        p.get("code_string")
                        or p.get("reason")
                        or (f"error_code={p['error_code']}" if "error_code" in p else "unknown")
                    )
                elif send_result.payload is not None:
                    reason = repr(send_result.payload)
                return {
                    "trace": None,
                    "error": "path_discovery_rejected",
                    "reason": reason,
                }

            if path_event is None:
                return {"trace": None, "error": "path_discovery_timeout"}

            discovered = path_event.payload or {}
            out_path_len = discovered.get("out_path_len", -1)
            if out_path_len < 0:
                return {
                    "trace": None,
                    "error": "path_discovery_failed",
                    "reason": "malformed_path_response",
                }

            out_path_hash_len = discovered.get("out_path_hash_len", 1)
            out_path_hash_mode = {1: 0, 2: 1, 3: 2, 4: 3}.get(out_path_hash_len, 0)
            out_path_hex = discovered.get("out_path", "") or ""

        # ── Build the round-trip 1-byte-hash path ──
        # Force flags=0 (1-byte hashes) regardless of the contact's cached
        # hash mode: 2-byte traces empirically fail to complete round-trip
        # in production meshes. Truncate each stored hop to its first byte
        # to match.
        flags = 0
        target_hash_hex = public_key[:2]  # first 1 byte
        if not target_hash_hex:
            return {"trace": None, "error": "contact_missing_pubkey"}

        stored_hop_width = (out_path_hash_mode + 1) * 2
        outbound_hops = []
        for i in range(out_path_len):
            start = i * stored_hop_width
            stored_hop = out_path_hex[start : start + stored_hop_width]
            if len(stored_hop) >= 2:
                outbound_hops.append(stored_hop[:2])
        return_hops = list(reversed(outbound_hops))
        full_path_hex = (
            "".join(outbound_hops) + target_hash_hex + "".join(return_hops)
        )

        try:
            trace_path_bytes = bytes.fromhex(full_path_hex)
        except ValueError as ex:
            _LOGGER.error("trace: bad hex in path construction: %s", ex)
            return {"trace": None, "error": "internal_error"}

        _LOGGER.debug(
            "trace: sending tag=%08x flags=%d path=%s (hops=%d, target=%s)",
            tag, flags, full_path_hex, len(outbound_hops), target_hash_hex,
        )

        # ── Send trace and await TRACE_DATA with our tag ──
        start_time = time.monotonic()
        try:
            send_result = await api.exchange(
                "send_trace", 0, tag, flags, trace_path_bytes
            )
        except Exception as ex:
            _LOGGER.error("trace: send_trace raised: %s", ex)
            return {"trace": None, "error": "send_failed"}

        if send_result is None or getattr(send_result, "type", None) == EventType.ERROR:
            reason = "no_response"
            if send_result is not None and isinstance(send_result.payload, dict):
                reason = send_result.payload.get("reason", "unknown")
            return {"trace": None, "error": reason}

        effective_timeout = min(max(requested_timeout_s, 5.0), 60.0)

        try:
            trace_event = await api.wait_for(
                EventType.TRACE_DATA,
                {"tag": tag},
                effective_timeout,
            )
        except Exception as ex:
            _LOGGER.error("trace: awaiting TRACE_DATA raised: %s", ex)
            return {"trace": None, "error": "await_failed"}

        rtt_ms = int((time.monotonic() - start_time) * 1000)
        if trace_event is None:
            return {"trace": None, "error": "timeout", "round_trip_ms": rtt_ms}

        payload = trace_event.payload or {}
        path_nodes = payload.get("path") or []
        # Final path entry is the local device on receiving the echo; its
        # SNR tells callers how strong the return leg was.
        final_snr = None
        if path_nodes and isinstance(path_nodes[-1], dict) and "snr" in path_nodes[-1]:
            final_snr = path_nodes[-1]["snr"]

        return {
            "trace": {
                "hops": payload.get("path_len", 0),
                "path": path_nodes,
                "round_trip_ms": rtt_ms,
                "final_snr": final_snr,
                "tag": payload.get("tag"),
            }
        }

    hass.services.async_register(
        DOMAIN,
        SERVICE_TRACE,
        async_trace_service,
        schema=vol.Schema({
            vol.Required(ATTR_PUBKEY_PREFIX): cv.string,
            vol.Optional(ATTR_ENTRY_ID): cv.string,
            vol.Optional("timeout", default=15): vol.All(
                vol.Coerce(float), vol.Range(min=1, max=120)
            ),
        }),
        supports_response=SupportsResponse.ONLY,
    )


async def async_unload_services(hass: HomeAssistant) -> None:
    """Unload MeshCore services."""
    if hass.services.has_service(DOMAIN, SERVICE_SEND_MESSAGE):
        hass.services.async_remove(DOMAIN, SERVICE_SEND_MESSAGE)

    if hass.services.has_service(DOMAIN, SERVICE_SEND_CHANNEL_MESSAGE):
        hass.services.async_remove(DOMAIN, SERVICE_SEND_CHANNEL_MESSAGE)

    if hass.services.has_service(DOMAIN, SERVICE_CLI_CLEAR):
        hass.services.async_remove(DOMAIN, SERVICE_CLI_CLEAR)

    if hass.services.has_service(DOMAIN, SERVICE_MESSAGE_SCRIPT):
        hass.services.async_remove(DOMAIN, SERVICE_MESSAGE_SCRIPT)

    if hass.services.has_service(DOMAIN, SERVICE_EXECUTE_COMMAND):
        hass.services.async_remove(DOMAIN, SERVICE_EXECUTE_COMMAND)

    if hass.services.has_service(DOMAIN, SERVICE_EXECUTE_COMMAND_UI):
        hass.services.async_remove(DOMAIN, SERVICE_EXECUTE_COMMAND_UI)

    if hass.services.has_service(DOMAIN, SERVICE_ADD_SELECTED_CONTACT):
        hass.services.async_remove(DOMAIN, SERVICE_ADD_SELECTED_CONTACT)

    if hass.services.has_service(DOMAIN, SERVICE_REMOVE_SELECTED_CONTACT):
        hass.services.async_remove(DOMAIN, SERVICE_REMOVE_SELECTED_CONTACT)

    if hass.services.has_service(DOMAIN, SERVICE_REMOVE_DISCOVERED_CONTACT):
        hass.services.async_remove(DOMAIN, SERVICE_REMOVE_DISCOVERED_CONTACT)

    if hass.services.has_service(DOMAIN, SERVICE_CLEANUP_UNAVAILABLE_CONTACTS):
        hass.services.async_remove(DOMAIN, SERVICE_CLEANUP_UNAVAILABLE_CONTACTS)

    if hass.services.has_service(DOMAIN, SERVICE_CLEAR_DISCOVERED_CONTACTS):
        hass.services.async_remove(DOMAIN, SERVICE_CLEAR_DISCOVERED_CONTACTS)

    if hass.services.has_service(DOMAIN, SERVICE_GET_CONTACTS):
        hass.services.async_remove(DOMAIN, SERVICE_GET_CONTACTS)

    if hass.services.has_service(DOMAIN, SERVICE_GET_DISCOVERED_CONTACT):
        hass.services.async_remove(DOMAIN, SERVICE_GET_DISCOVERED_CONTACT)

    if hass.services.has_service(DOMAIN, SERVICE_GET_CHANNELS):
        hass.services.async_remove(DOMAIN, SERVICE_GET_CHANNELS)

    if hass.services.has_service(DOMAIN, SERVICE_TRACE):
        hass.services.async_remove(DOMAIN, SERVICE_TRACE)


def create_service_call(
    domain: str,
    service: str,
    data: dict[str, Any] | None = None,
    hass: HomeAssistant | None = None,
    context: Context | None = None,
) -> ServiceCall:
    """Returns a ServiceCall instance compatible with the current Home Assistant version.
    
    In Home Assistant 2025.x.x and newer, ServiceCall requires a 'hass' parameter
    as the first argument, which was a breaking change from 2024.x.x. This factory
    function creates the appropriate instance based on the detected version.
    
    Args:
        domain: Service domain name
        service: Service name to call
        data: Dictionary containing service call parameters
        hass: HomeAssistant instance, required for 2025.x.x+ but ignored in 2024.x.x
        context: Context from the calling service, when creating a delegated call
        
    Returns:
        ServiceCall: Properly configured service call instance for the current HA version
    
    Example:
        # Create a service call that works across HA versions
        service_call = create_service_call(
            domain="light",
            service="turn_on",
            data={"entity_id": "light.living_room", "brightness": 255},
            hass=hass  # Always pass this, will be used only when needed
        )
    """
    # Create the service call instance based on the detected HA version
    if MAJOR_VERSION >= 2025:
        _LOGGER.debug("Creating ServiceCall with hass parameter (2025.x.x+ format)")
        return ServiceCall(
            hass=hass,
            domain=domain,
            service=service,
            data=data or {},
            context=context,
        )
    else:
        _LOGGER.debug("Creating ServiceCall without hass parameter (2024.x.x format)")
        return ServiceCall(
            domain=domain,
            service=service,
            data=data or {},
            context=context,
        )
