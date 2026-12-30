"""Config flow for MeshCore integration."""
import asyncio
import copy
import logging
from typing import Any, Final

import homeassistant.helpers.config_validation as cv
import voluptuous as vol
from bleak import BleakScanner
from homeassistant import config_entries
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import AbortFlow, FlowResult
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from meshcore.events import EventType

from .config import (
    DEFAULT_MQTT_TOPIC_EVENTS,
    DEFAULT_MQTT_TOPIC_STATUS,
    DEFAULT_MQTT_WS_PATH,
    MAX_MQTT_BROKERS,
    PUBKEY_PREFIX_LENGTH,
    Settings,
)
from .const import (
    CONF_ADAPTIVE_POLL_WAIT,
    CONF_AUTO_CLEANUP_STALE_CONTACTS,
    CONF_AUTO_CLEANUP_STALE_NEIGHBORS,
    CONF_BAUDRATE,
    CONF_BLE_ADDRESS,
    CONF_CLI_CONSOLE_ENABLED,
    CONF_CLIENT_DISABLE_PATH_RESET,
    CONF_CLIENT_NAME,
    CONF_CLIENT_UPDATE_INTERVAL,
    CONF_CONNECTION_TYPE,
    CONF_CONSUME_INCOMING_MESSAGES,
    CONF_CONTACT_DISCOVERY_MODE,
    CONF_DEVICE_DISABLED,
    CONF_EXPOSE_SECRETS,
    CONF_FLOOD_SCOPES,
    CONF_LIMIT_DISCOVERED_CONTACTS,
    CONF_MAP_UPLOAD_ENABLED,
    CONF_MAX_DISCOVERED_CONTACTS,
    CONF_MESSAGES_INTERVAL,
    CONF_MQTT_BROKERS,
    CONF_NAME,
    CONF_PUBKEY,
    CONF_REPEATER_DISABLE_PATH_RESET,
    CONF_REPEATER_NAME,
    CONF_REPEATER_NEIGHBORS_ENABLED,
    CONF_REPEATER_PASSWORD,
    CONF_REPEATER_SUBSCRIPTIONS,
    CONF_REPEATER_TELEMETRY_ENABLED,
    CONF_REPEATER_UPDATE_INTERVAL,
    CONF_SELF_DIAGNOSTICS_ENABLED,
    CONF_SELF_DIAGNOSTICS_INTERVAL,
    CONF_SELF_TELEMETRY_ENABLED,
    CONF_SELF_TELEMETRY_INTERVAL,
    CONF_STALE_CONTACT_DAYS,
    CONF_STALE_NEIGHBOR_DAYS,
    CONF_TCP_HOST,
    CONF_TCP_PORT,
    CONF_TRACKED_CLIENTS,
    CONF_TRAFFIC_POLICY,
    CONF_USB_PATH,
    CONNECTION_TIMEOUT,
    CONNECTION_TYPE_BLE,
    CONNECTION_TYPE_TCP,
    CONNECTION_TYPE_USB,
    CONTACT_DISCOVERY_MODES,
    DEFAULT_BAUDRATE,
    DEFAULT_CLIENT_UPDATE_INTERVAL,
    DEFAULT_CONTACT_DISCOVERY_MODE,
    DEFAULT_REPEATER_UPDATE_INTERVAL,
    DEFAULT_SELF_DIAGNOSTICS_INTERVAL,
    DEFAULT_SELF_TELEMETRY_INTERVAL,
    DEFAULT_TCP_PORT,
    DOMAIN,
    NEW_ENTRY_TRAFFIC_POLICY,
    NodeType,
)
from .radio import RadioSession, RadioUnavailable
from .services import _ensure_contact_compat
from .traffic import (
    OP_FIRMWARE,
    OP_LOGIN,
    POLICY_GOVERNED,
    POLICY_LEGACY,
    TRAFFIC_POLICIES,
    classify_lane,
    min_poll_interval,
    poll_units,
    resolve_policy,
)

_LOGGER = logging.getLogger(__name__)

DEVICE_NOT_CONNECTED: Final = (
    "Device not connected. Please ensure the MeshCore device is connected."
)

class CannotConnect(HomeAssistantError):
    """Error to indicate we cannot connect."""


STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_CONNECTION_TYPE): vol.In(
            [CONNECTION_TYPE_USB, CONNECTION_TYPE_BLE, CONNECTION_TYPE_TCP]
        ),
    }
)

USB_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USB_PATH): str,
        vol.Optional(CONF_BAUDRATE, default=DEFAULT_BAUDRATE): cv.positive_int,
        vol.Optional(CONF_SELF_TELEMETRY_ENABLED, default=False): cv.boolean,
        vol.Optional(CONF_SELF_TELEMETRY_INTERVAL, default=DEFAULT_SELF_TELEMETRY_INTERVAL): vol.All(cv.positive_int, vol.Range(min=60, max=3600))
    }
)

BLE_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_BLE_ADDRESS): str,
        vol.Optional(CONF_SELF_TELEMETRY_ENABLED, default=False): cv.boolean,
        vol.Optional(CONF_SELF_TELEMETRY_INTERVAL, default=DEFAULT_SELF_TELEMETRY_INTERVAL): vol.All(cv.positive_int, vol.Range(min=60, max=3600))
    }
)

TCP_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_TCP_HOST): str,
        vol.Optional(CONF_TCP_PORT, default=DEFAULT_TCP_PORT): cv.port,
        vol.Optional(CONF_SELF_TELEMETRY_ENABLED, default=False): cv.boolean,
        vol.Optional(CONF_SELF_TELEMETRY_INTERVAL, default=DEFAULT_SELF_TELEMETRY_INTERVAL): vol.All(cv.positive_int, vol.Range(min=60, max=3600))
    }
)

def _contact_discovery_mode_selector() -> SelectSelector:
    """Build the translation-keyed select for the contact-discovery mode.

    The option labels (Entity per contact / Data only / Disabled) come from the
    selector translation key (translations/en.json -> selector.
    contact_discovery_mode.options); the stored value is the machine string
    ("full" / "data_only" / "off").
    """
    return SelectSelector(
        SelectSelectorConfig(
            options=list(CONTACT_DISCOVERY_MODES),
            mode=SelectSelectorMode.DROPDOWN,
            translation_key="contact_discovery_mode",
        )
    )


def _password_selector() -> TextSelector:
    """Masked input for a repeater password; a blank field keeps the stored one."""
    return TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _traffic_policy_selector(current: str) -> SelectSelector:
    """Build the translation-keyed select for the mesh traffic policy.

    Labels come from the selector translation key; the stored value is the
    machine string ("legacy" / "governed"). Legacy is deprecated: only an entry
    that still runs it is offered it, so leaving it is one-way.
    """
    options = list(TRAFFIC_POLICIES) if current == POLICY_LEGACY else [POLICY_GOVERNED]
    return SelectSelector(
        SelectSelectorConfig(
            options=options,
            mode=SelectSelectorMode.DROPDOWN,
            translation_key="traffic_policy",
        )
    )


async def validate_common(api: RadioSession) -> dict[str, Any]:
    """Validate the user input allows us to connect to the USB device."""
    try: 
        # Try to connect with timeout
        connect_success = await asyncio.wait_for(api.connect(), timeout=CONNECTION_TIMEOUT)
        
        # Check if connection was successful
        if not connect_success or not api.connected:
            _LOGGER.error("Failed to connect to device - connect() returned False")
            raise CannotConnect("Device connection failed")

        # Get node info to verify communication
        node_info = await api.exchange("send_appstart")
        
        # Validate we got meaningful info back
        if node_info.type == EventType.ERROR:
            _LOGGER.error("Failed to get node info - received error: %s", node_info.payload)
            raise CannotConnect("Failed to get node info")
            
        # Disconnect when done
        await api.disconnect()
        
        # Extract and log the device information
        device_name = node_info.payload.get('name', 'Unknown')
        public_key = node_info.payload.get('public_key', '')
        
        # Log the values we're extracting
        _LOGGER.info(f"Validating device - Name: {device_name}, Public Key: {public_key[:10]}")
        
        # If we get here, the connection was successful and we got valid info
        return {"title": f"MeshCore Node {device_name}", "name": device_name, "pubkey": public_key}
    except TimeoutError as ex:
        raise CannotConnect("Connection timed out") from ex
    except Exception as ex:
        _LOGGER.error("Validation error: %s", ex)
        raise CannotConnect(f"Failed to connect: {str(ex)}") from ex

async def validate_usb_input(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
    """Validate the user input allows us to connect to the USB device."""
    api = RadioSession(
        hass=hass,
        connection_type=CONNECTION_TYPE_USB,
        usb_path=data[CONF_USB_PATH],
        baudrate=data[CONF_BAUDRATE],
    )
    return await validate_common(api)


async def validate_ble_input(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
    """Validate the user input allows us to connect to the BLE device."""
    api = RadioSession(
        hass=hass,
        connection_type=CONNECTION_TYPE_BLE,
        ble_address=data[CONF_BLE_ADDRESS],
    ) 
    return await validate_common(api)


async def validate_tcp_input(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
    """Validate the user input allows us to connect to the TCP device."""
    api = RadioSession(
        hass=hass,
        connection_type=CONNECTION_TYPE_TCP,
        tcp_host=data[CONF_TCP_HOST],
        tcp_port=data[CONF_TCP_PORT],
    )
    return await validate_common(api)


class MeshCoreConfigFlow(config_entries.ConfigFlow, domain=DOMAIN): # type: ignore
    """Handle a config flow for MeshCore."""

    VERSION = 4

    def __init__(self) -> None:
        """Initialize flow."""
        self.connection_type: str | None = None
        self.discovery_info: dict[str, Any] | None = None
        
    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Get the options flow for this handler."""
        return OptionsFlowHandler()

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Handle reconfiguration of the connection type/params."""
        if user_input is not None:
            self.connection_type = user_input[CONF_CONNECTION_TYPE]

            if self.connection_type == CONNECTION_TYPE_USB:
                return await self.async_step_reconfigure_usb()
            if self.connection_type == CONNECTION_TYPE_BLE:
                return await self.async_step_reconfigure_ble()
            if self.connection_type == CONNECTION_TYPE_TCP:
                return await self.async_step_reconfigure_tcp()

        current_type = self._get_reconfigure_entry().data.get(CONF_CONNECTION_TYPE, "unknown")
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=STEP_USER_DATA_SCHEMA,
            description_placeholders={"current_connection": current_type},
        )

    async def _reconfigure_save(self, connection_data: dict[str, Any], info: dict[str, Any]) -> FlowResult:
        """Merge new connection params into existing config entry, preserving all other settings."""
        entry = self._get_reconfigure_entry()
        new_data = dict(entry.data)
        # Remove old connection-specific keys
        for key in (CONF_USB_PATH, CONF_BAUDRATE, CONF_BLE_ADDRESS, CONF_TCP_HOST, CONF_TCP_PORT):
            new_data.pop(key, None)
        new_data.update(connection_data)
        new_data[CONF_NAME] = info.get("name", new_data.get(CONF_NAME))
        # Don't update CONF_PUBKEY here — if the device changed, __init__.py
        # will detect the mismatch on reload and run entity migration.
        #
        # The entry update listener reloads a changed connection, so this
        # commits and aborts rather than asking for a second reload of its
        # own; an unchanged reconfigure still gets the one reload it always
        # did.
        changed = self.hass.config_entries.async_update_entry(
            entry, data=new_data, title=info["title"]
        )
        if not changed:
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_abort(reason="reconfigure_successful")

    async def async_step_reconfigure_usb(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Handle USB reconfiguration."""
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()

        if user_input is not None:
            try:
                info = await validate_usb_input(self.hass, user_input)
                return await self._reconfigure_save({
                    CONF_CONNECTION_TYPE: CONNECTION_TYPE_USB,
                    CONF_USB_PATH: user_input[CONF_USB_PATH],
                    CONF_BAUDRATE: user_input[CONF_BAUDRATE],
                }, info)
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected exception during USB reconfigure")
                errors["base"] = "unknown"

        current_path = entry.data.get(CONF_USB_PATH, "")
        current_baud = entry.data.get(CONF_BAUDRATE, DEFAULT_BAUDRATE)
        return self.async_show_form(
            step_id="reconfigure_usb",
            data_schema=vol.Schema({
                vol.Required(CONF_USB_PATH, default=current_path): str,
                vol.Optional(CONF_BAUDRATE, default=current_baud): cv.positive_int,
            }),
            errors=errors,
        )

    async def async_step_reconfigure_ble(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Handle BLE reconfiguration."""
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()

        if user_input is not None:
            try:
                info = await validate_ble_input(self.hass, user_input)
                return await self._reconfigure_save({
                    CONF_CONNECTION_TYPE: CONNECTION_TYPE_BLE,
                    CONF_BLE_ADDRESS: user_input[CONF_BLE_ADDRESS],
                }, info)
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected exception during BLE reconfigure")
                errors["base"] = "unknown"

        current_addr = entry.data.get(CONF_BLE_ADDRESS, "")
        devices = {}
        try:
            scanner = BleakScanner()
            discovered_devices = await scanner.discover(timeout=5.0)
            for device in discovered_devices:
                if device.name and "MeshCore" in device.name:
                    devices[device.address] = f"{device.name} ({device.address})"
        except Exception as ex:
            _LOGGER.warning("Failed to scan for BLE devices: %s", ex)

        if devices:
            schema = vol.Schema({vol.Required(CONF_BLE_ADDRESS): vol.In(devices)})
        else:
            schema = vol.Schema({vol.Required(CONF_BLE_ADDRESS, default=current_addr): str})

        return self.async_show_form(
            step_id="reconfigure_ble", data_schema=schema, errors=errors,
        )

    async def async_step_reconfigure_tcp(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Handle TCP reconfiguration."""
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()

        if user_input is not None:
            try:
                info = await validate_tcp_input(self.hass, user_input)
                return await self._reconfigure_save({
                    CONF_CONNECTION_TYPE: CONNECTION_TYPE_TCP,
                    CONF_TCP_HOST: user_input[CONF_TCP_HOST],
                    CONF_TCP_PORT: user_input[CONF_TCP_PORT],
                }, info)
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected exception during TCP reconfigure")
                errors["base"] = "unknown"

        current_host = entry.data.get(CONF_TCP_HOST, "")
        current_port = entry.data.get(CONF_TCP_PORT, DEFAULT_TCP_PORT)
        return self.async_show_form(
            step_id="reconfigure_tcp",
            data_schema=vol.Schema({
                vol.Required(CONF_TCP_HOST, default=current_host): str,
                vol.Optional(CONF_TCP_PORT, default=current_port): cv.port,
            }),
            errors=errors,
        )

    async def _async_create_node_entry(
        self, connection: dict[str, Any], user_input: dict[str, Any], info: dict[str, Any]
    ) -> FlowResult:
        """Create the entry: identity in data, user settings in options.

        The radio's public key is the entry's unique_id, so the same node
        cannot be configured twice.
        """
        pubkey = str(info.get("pubkey") or "")
        if pubkey:
            await self.async_set_unique_id(pubkey.lower())
            self._abort_if_unique_id_configured()

        return self.async_create_entry(
            title=info["title"],
            data={
                **connection,
                CONF_NAME: info.get("name"),
                CONF_PUBKEY: pubkey,
            },
            options={
                CONF_SELF_TELEMETRY_ENABLED: user_input.get(CONF_SELF_TELEMETRY_ENABLED, False),
                CONF_SELF_TELEMETRY_INTERVAL: user_input.get(
                    CONF_SELF_TELEMETRY_INTERVAL, DEFAULT_SELF_TELEMETRY_INTERVAL
                ),
                CONF_SELF_DIAGNOSTICS_ENABLED: user_input.get(
                    CONF_SELF_DIAGNOSTICS_ENABLED, False
                ),
                CONF_SELF_DIAGNOSTICS_INTERVAL: user_input.get(
                    CONF_SELF_DIAGNOSTICS_INTERVAL, DEFAULT_SELF_DIAGNOSTICS_INTERVAL
                ),
                CONF_CONTACT_DISCOVERY_MODE: user_input.get(
                    CONF_CONTACT_DISCOVERY_MODE, DEFAULT_CONTACT_DISCOVERY_MODE
                ),
                CONF_REPEATER_SUBSCRIPTIONS: [],
                CONF_TRACKED_CLIENTS: [],
                CONF_MAP_UPLOAD_ENABLED: False,
                CONF_TRAFFIC_POLICY: NEW_ENTRY_TRAFFIC_POLICY,
            },
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self.connection_type = user_input[CONF_CONNECTION_TYPE]
            
            if self.connection_type == CONNECTION_TYPE_USB:
                return await self.async_step_usb()
            if self.connection_type == CONNECTION_TYPE_BLE:
                return await self.async_step_ble()
            if self.connection_type == CONNECTION_TYPE_TCP:
                return await self.async_step_tcp()

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_DATA_SCHEMA, errors=errors
        )

    async def async_step_usb(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Handle USB configuration."""
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                info = await validate_usb_input(self.hass, user_input)
                return await self._async_create_node_entry(
                    {
                        CONF_CONNECTION_TYPE: CONNECTION_TYPE_USB,
                        CONF_USB_PATH: user_input[CONF_USB_PATH],
                        CONF_BAUDRATE: user_input[CONF_BAUDRATE],
                    },
                    user_input,
                    info,
                )
            except AbortFlow:
                # The radio is already configured; let the abort reach the user.
                raise
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"

        # Always allow manual entry for USB path
        # Skip trying to detect ports completely
        return self.async_show_form(
            step_id="usb",
            data_schema=vol.Schema({
                vol.Required(CONF_USB_PATH): str,
                vol.Optional(CONF_BAUDRATE, default=DEFAULT_BAUDRATE): cv.positive_int,
                vol.Optional(CONF_SELF_TELEMETRY_ENABLED, default=False): cv.boolean,
                vol.Optional(CONF_SELF_TELEMETRY_INTERVAL, default=DEFAULT_SELF_TELEMETRY_INTERVAL): vol.All(cv.positive_int, vol.Range(min=60, max=3600)),
                vol.Optional(CONF_SELF_DIAGNOSTICS_ENABLED, default=False): cv.boolean,
                vol.Optional(CONF_SELF_DIAGNOSTICS_INTERVAL, default=DEFAULT_SELF_DIAGNOSTICS_INTERVAL): vol.All(cv.positive_int, vol.Range(min=60, max=3600)),
                vol.Optional(CONF_CONTACT_DISCOVERY_MODE, default=DEFAULT_CONTACT_DISCOVERY_MODE): _contact_discovery_mode_selector(),
            }),
            errors=errors
        )

    async def async_step_ble(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Handle BLE configuration."""
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                info = await validate_ble_input(self.hass, user_input)
                return await self._async_create_node_entry(
                    {
                        CONF_CONNECTION_TYPE: CONNECTION_TYPE_BLE,
                        CONF_BLE_ADDRESS: user_input[CONF_BLE_ADDRESS],
                    },
                    user_input,
                    info,
                )
            except AbortFlow:
                # The radio is already configured; let the abort reach the user.
                raise
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"

        # Scan for BLE devices
        devices = {}
        try:
            scanner = BleakScanner()
            discovered_devices = await scanner.discover(timeout=5.0)
            for device in discovered_devices:
                if device.name and "MeshCore" in device.name:
                    devices[device.address] = f"{device.name} ({device.address})"
        except Exception as ex:
            _LOGGER.warning("Failed to scan for BLE devices: %s", ex)

        # If we have discovered devices, show them in a dropdown
        if devices:
            schema = vol.Schema(
                {
                    vol.Required(CONF_BLE_ADDRESS): vol.In(devices),
                    vol.Optional(CONF_SELF_TELEMETRY_ENABLED, default=False): cv.boolean,
                    vol.Optional(CONF_SELF_TELEMETRY_INTERVAL, default=DEFAULT_SELF_TELEMETRY_INTERVAL): vol.All(cv.positive_int, vol.Range(min=60, max=3600)),
                    vol.Optional(CONF_SELF_DIAGNOSTICS_ENABLED, default=False): cv.boolean,
                    vol.Optional(CONF_SELF_DIAGNOSTICS_INTERVAL, default=DEFAULT_SELF_DIAGNOSTICS_INTERVAL): vol.All(cv.positive_int, vol.Range(min=60, max=3600)),
                    vol.Optional(CONF_CONTACT_DISCOVERY_MODE, default=DEFAULT_CONTACT_DISCOVERY_MODE): _contact_discovery_mode_selector(),
                }
            )
        else:
            # Otherwise, allow manual entry, but with simplified schema
            schema = vol.Schema({
                vol.Required(CONF_BLE_ADDRESS): str,
                vol.Optional(CONF_SELF_TELEMETRY_ENABLED, default=False): cv.boolean,
                vol.Optional(CONF_SELF_TELEMETRY_INTERVAL, default=DEFAULT_SELF_TELEMETRY_INTERVAL): vol.All(cv.positive_int, vol.Range(min=60, max=3600)),
                vol.Optional(CONF_SELF_DIAGNOSTICS_ENABLED, default=False): cv.boolean,
                vol.Optional(CONF_SELF_DIAGNOSTICS_INTERVAL, default=DEFAULT_SELF_DIAGNOSTICS_INTERVAL): vol.All(cv.positive_int, vol.Range(min=60, max=3600)),
                vol.Optional(CONF_CONTACT_DISCOVERY_MODE, default=DEFAULT_CONTACT_DISCOVERY_MODE): _contact_discovery_mode_selector(),
            })

        return self.async_show_form(
            step_id="ble", data_schema=schema, errors=errors
        )

    async def async_step_tcp(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Handle TCP configuration."""
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                info = await validate_tcp_input(self.hass, user_input)
                return await self._async_create_node_entry(
                    {
                        CONF_CONNECTION_TYPE: CONNECTION_TYPE_TCP,
                        CONF_TCP_HOST: user_input[CONF_TCP_HOST],
                        CONF_TCP_PORT: user_input[CONF_TCP_PORT],
                    },
                    user_input,
                    info,
                )
            except AbortFlow:
                # The radio is already configured; let the abort reach the user.
                raise
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except Exception:
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"

        return self.async_show_form(
            step_id="tcp",
            data_schema=vol.Schema({
                vol.Required(CONF_TCP_HOST): str,
                vol.Optional(CONF_TCP_PORT, default=DEFAULT_TCP_PORT): cv.port,
                vol.Optional(CONF_SELF_TELEMETRY_ENABLED, default=False): cv.boolean,
                vol.Optional(CONF_SELF_TELEMETRY_INTERVAL, default=DEFAULT_SELF_TELEMETRY_INTERVAL): vol.All(cv.positive_int, vol.Range(min=60, max=3600)),
                vol.Optional(CONF_SELF_DIAGNOSTICS_ENABLED, default=False): cv.boolean,
                vol.Optional(CONF_SELF_DIAGNOSTICS_INTERVAL, default=DEFAULT_SELF_DIAGNOSTICS_INTERVAL): vol.All(cv.positive_int, vol.Range(min=60, max=3600)),
                vol.Optional(CONF_CONTACT_DISCOVERY_MODE, default=DEFAULT_CONTACT_DISCOVERY_MODE): _contact_discovery_mode_selector(),
            }),
            errors=errors
        )


class OptionsFlowHandler(config_entries.OptionsFlow):
    """Handle options for MeshCore."""

    def __init__(self) -> None:
        """Initialize options flow."""
        self._options_initialized = False

    def _commit(self, changes: dict[str, Any]) -> None:
        """Write user settings to entry options; connection identity stays in data.

        The values are copied in: a record list the flow keeps editing must
        never be the one stored on the entry, or the next edit would mutate
        the entry in place and look unchanged.
        """
        options = dict(self.config_entry.options)
        options.update(copy.deepcopy(changes))
        self.hass.config_entries.async_update_entry(  # type: ignore[union-attr]
            self.config_entry, options=options
        )

    def _rearm_node(self, node: dict[str, Any]) -> None:
        """Resume an auto-disabled node when the user saves it, changed or not."""
        coordinator = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
        if coordinator is not None and resolve_policy(self.config_entry) == POLICY_GOVERNED:
            coordinator.seed_tracked_node(node.get("pubkey_prefix", ""))

    def _ensure_options_loaded(self) -> None:
        """Load repeater_subscriptions and tracked_clients from config_entry (provided by parent)."""
        if not self._options_initialized:
            settings = Settings.from_entry(self.config_entry)
            self.repeater_subscriptions = settings.repeater_records
            self.tracked_clients = settings.client_records
            self._options_initialized = True

    async def async_step_init(self, user_input=None):
        """Handle options flow main menu."""
        self._ensure_options_loaded()
        if user_input is not None:
            action = user_input.get("action")
            
            if action == "add_repeater":
                return await self.async_step_add_repeater()
            elif action == "add_client":
                return await self.async_step_add_client()
            elif action == "manage_devices":
                return await self.async_step_manage_devices()
            elif action == "global_settings":
                return await self.async_step_global_settings()
            elif action == "mqtt_brokers":
                return await self.async_step_mqtt_brokers()
            else:
                # Finish with the options already saved by each sub-step;
                # writing {} here would erase every setting.
                return self.async_create_entry(
                    title="", data=dict(self.config_entry.options)
                )

        # Get device counts for display
        repeater_count = len(self.repeater_subscriptions)
        client_count = len(self.tracked_clients)
        
        # Build device status display
        device_status_lines = []
        connection_type = self.config_entry.data.get(CONF_CONNECTION_TYPE, "unknown")
        primary_node_name = self.config_entry.data.get(CONF_NAME, "Unknown")
        device_status_lines.append(f"Primary Node: {primary_node_name} ({connection_type})")
        device_status_lines.append(f"Monitored Devices: {repeater_count + client_count} active")
        
        # Add device list if any exist
        if repeater_count > 0:
            device_status_lines.append(f"Repeaters: {repeater_count} configured")
        if client_count > 0:
            device_status_lines.append(f"Tracked Clients: {client_count} configured")
            
        device_status = "\n".join(device_status_lines)
        
        schema = vol.Schema({
            vol.Required("action"): vol.In({
                "add_repeater": "Add Repeater Station",
                "add_client": "Add Tracked Client", 
                "manage_devices": "Manage Monitored Devices",
                "global_settings": "Global Settings",
                "mqtt_brokers": "Manage MQTT Brokers",
                "done": "Done",
            })
        })

        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            description_placeholders={
                "device_status": device_status
            },
        )
        
        
    def _get_repeater_contacts(self):
        """Get repeater contacts from coordinator's cached data."""
        repeater_contacts = []
        for contact in self._iter_known_contacts():
            contact_type = self._normalize_contact_type(contact)
            contact_name = self._contact_name(contact)
            public_key = contact.get("public_key", "")
            pubkey_prefix = public_key[:PUBKEY_PREFIX_LENGTH] if public_key else ""

            is_repeater_like = contact_type in {NodeType.REPEATER, NodeType.ROOM_SERVER, NodeType.SENSOR}
            if not is_repeater_like and isinstance(contact_name, str):
                name_lower = contact_name.lower()
                is_repeater_like = any(tag in name_lower for tag in ("repeater", "roomserver", "room server", "sensor"))

            if is_repeater_like and pubkey_prefix and contact_name:
                repeater_contacts.append((pubkey_prefix, contact_name))

        return repeater_contacts
        
    def _show_add_repeater_form(self, repeater_dict, errors=None, user_input=None):
        """Helper to show repeater form with current values preserved."""
        if errors is None:
            errors = {}
            
        # Get values from user_input or use defaults
        min_interval = self._min_update_interval(extra_units=1)
        default_name = None
        default_password = ""
        default_interval = max(DEFAULT_REPEATER_UPDATE_INTERVAL, min_interval)
        default_telemetry = False
        default_disable_path_reset = False
        default_neighbors_enabled = False

        if user_input:
            candidate_name = user_input.get(CONF_REPEATER_NAME)
            if candidate_name in repeater_dict:
                default_name = candidate_name
            default_password = user_input.get(CONF_REPEATER_PASSWORD, "")
            default_interval = max(
                user_input.get(CONF_REPEATER_UPDATE_INTERVAL, DEFAULT_REPEATER_UPDATE_INTERVAL),
                min_interval,
            )
            default_telemetry = user_input.get(CONF_REPEATER_TELEMETRY_ENABLED, False)
            default_disable_path_reset = user_input.get(CONF_REPEATER_DISABLE_PATH_RESET, False)
            default_neighbors_enabled = user_input.get(CONF_REPEATER_NEIGHBORS_ENABLED, False)

        name_field = (
            vol.Required(CONF_REPEATER_NAME, default=default_name)
            if default_name is not None
            else vol.Required(CONF_REPEATER_NAME)
        )
        return self.async_show_form(
            step_id="add_repeater",
            data_schema=vol.Schema({
                name_field: vol.In(repeater_dict.keys()),
                vol.Optional(CONF_REPEATER_PASSWORD, default=default_password): _password_selector(),
                vol.Optional(CONF_REPEATER_TELEMETRY_ENABLED, default=default_telemetry): bool,
                vol.Optional(CONF_REPEATER_NEIGHBORS_ENABLED, default=default_neighbors_enabled): bool,
                vol.Optional(CONF_REPEATER_UPDATE_INTERVAL, default=default_interval): vol.All(cv.positive_int, vol.Range(min=min_interval)),
                vol.Optional(CONF_REPEATER_DISABLE_PATH_RESET, default=default_disable_path_reset): bool,
            }),
            errors=errors,
        )

    def _min_update_interval(self, extra_units: int = 0) -> int:
        """Return the policy's minimum poll interval for the entry's tracked nodes."""
        units = poll_units(self.repeater_subscriptions, self.tracked_clients) + extra_units
        return min_poll_interval(resolve_policy(self.config_entry), units)
        
    async def _ensure_contact_on_companion(
        self, coordinator: Any, pubkey_prefix: str
    ) -> tuple[dict[str, Any] | None, str]:
        """Return the companion's record of a listed contact, adding it if absent.

        The list includes contacts the companion has only heard, and it can log
        in only to one it holds. The companion is asked first because a write
        replaces the whole record: a contact it holds but Home Assistant has not
        read yet would lose its route and flags.
        """
        listed = next(
            (
                contact
                for contact in self._iter_known_contacts()
                if contact.get("public_key", "").startswith(pubkey_prefix)
            ),
            None,
        )
        if listed is None:
            return None, "Contact not found"

        session = coordinator.api
        async with session.transaction():
            held = await session.exchange(
                "get_contact_by_key", bytes.fromhex(listed["public_key"])
            )
            if held.type is not EventType.ERROR:
                contact = dict(held.payload)
            elif held.payload.get("code_string") != "ERR_CODE_NOT_FOUND":
                return None, "Could not read the contact from the companion. Try again."
            else:
                contact = _ensure_contact_compat({
                    key: value for key, value in listed.items()
                    if key not in ("added_to_node", "pubkey_prefix")  # set by the merge
                })
                added = await session.exchange("add_contact", contact)
                if added.type is EventType.ERROR:
                    if added.payload.get("code_string") == "ERR_CODE_TABLE_FULL":
                        return None, "The companion's contact list is full. Remove a contact and try again."
                    return None, "Could not add the contact to the companion. Try again."
                _LOGGER.info("Added %s to the companion's contacts", pubkey_prefix)

        # The login, the version query and the first poll all look the contact
        # up, so record it now: the next contact sync may be backed off.
        session.remember_contact(contact)
        session.mark_contacts_dirty()
        coordinator._contacts[pubkey_prefix] = dict(contact)
        coordinator.mark_contact_dirty(pubkey_prefix)
        coordinator._publish_contacts()
        return contact, ""

    async def async_step_add_repeater(self, user_input=None):
        """Handle adding a new repeater subscription."""
        errors = {}
        
        # Get repeater contacts
        repeater_contacts = self._get_repeater_contacts()
        
        # Show the form with repeater selection
        if not repeater_contacts:
            # No repeaters found
            return self.async_show_form(
                step_id="add_repeater",
                data_schema=vol.Schema({
                    vol.Required("no_repeaters", default="No repeaters found in contacts. Please ensure your device has repeaters in its contacts list."): str,
                }),
                errors=errors,
            )

        # Create a dictionary with name as key and (prefix, name) tuple as value
        # Sort contacts alphabetically by name
        sorted_contacts = sorted(repeater_contacts, key=lambda x: x[1].lower())  # Sort by name (case-insensitive)
        repeater_dict = {}
        for prefix, name in sorted_contacts:
            display_name = f"{name} ({prefix})"
            repeater_dict[display_name] = (prefix, name)
            
        if user_input is None:
            # First time showing form
            return self._show_add_repeater_form(repeater_dict)
            
        selected_repeater = user_input.get(CONF_REPEATER_NAME)
        password = user_input.get(CONF_REPEATER_PASSWORD, "")
        update_interval = user_input.get(CONF_REPEATER_UPDATE_INTERVAL, DEFAULT_REPEATER_UPDATE_INTERVAL)
        telemetry_enabled = user_input.get(CONF_REPEATER_TELEMETRY_ENABLED, True)
        disable_path_reset = user_input.get(CONF_REPEATER_DISABLE_PATH_RESET, False)
        neighbors_enabled = user_input.get(CONF_REPEATER_NEIGHBORS_ENABLED, False)

        # The selected_repeater has format: "Name (prefix)"
        selected_str = selected_repeater
        # Extract the pubkey from between parentheses
        start = selected_str.rfind("(") + 1
        end = selected_str.rfind(")")
        pubkey_prefix = selected_str[start:end]
        # Extract name (everything before the open parenthesis)
        repeater_name = selected_str[:start-1].strip()

        # Check if this repeater is already in the subscriptions by prefix
        existing_prefixes = [r.get("pubkey_prefix") for r in self.repeater_subscriptions]
        if pubkey_prefix in existing_prefixes:
            errors["base"] = "Repeater is already configured"
            return self._show_add_repeater_form(repeater_dict, errors, user_input)

        coordinator = self.hass.data[DOMAIN].get(self.config_entry.entry_id) # type: ignore
        session = coordinator.api # type: ignore
        if not session or not session.connected:
            errors["base"] = DEVICE_NOT_CONNECTED
            return self._show_add_repeater_form(repeater_dict, errors, user_input)

        # validate the repeater can be logged into
        contact = session.contact_by_prefix(pubkey_prefix)
        if not contact:
            try:
                contact, error = await self._ensure_contact_on_companion(
                    coordinator, pubkey_prefix
                )
            except RadioUnavailable:
                contact, error = None, DEVICE_NOT_CONNECTED
            if not contact:
                _LOGGER.error("Cannot add repeater %s: %s", pubkey_prefix, error)
                errors["base"] = error
                return self._show_add_repeater_form(repeater_dict, errors, user_input)

        lane = classify_lane(OP_LOGIN, contact)
        wait = coordinator.check_interactive_budget(lane, contact)
        if wait:
            errors["base"] = (
                f"Mesh traffic {lane} lane is empty. Try again in {int(wait)} seconds."
            )
            return self._show_add_repeater_form(repeater_dict, errors, user_input)

        try:
            result = await session.login(contact, password)
        except RadioUnavailable:
            errors["base"] = DEVICE_NOT_CONNECTED
            return self._show_add_repeater_form(repeater_dict, errors, user_input)
        if not result:
            _LOGGER.error("Login to repeater failed or timed out")
            errors["base"] = "Failed to log in to repeater. Check password and try again."
            return self._show_add_repeater_form(repeater_dict, errors, user_input)
            
            
        # Login succeeded; the version query is best effort, pays for its own
        # send, and its answer is an observation kept on the coordinator
        # rather than in the entry.
        if not coordinator.check_interactive_budget(
            classify_lane(OP_FIRMWARE, contact), contact
        ):
            ver = await self._query_repeater_firmware(pubkey_prefix, authenticate=False)
            if ver != "Unknown":
                coordinator.set_repeater_firmware(pubkey_prefix, ver)

        # Add the new repeater subscription with pubkey_prefix
        self.repeater_subscriptions.append({
            "name": repeater_name,
            "pubkey_prefix": pubkey_prefix,
            CONF_REPEATER_PASSWORD: password,
            CONF_REPEATER_TELEMETRY_ENABLED: telemetry_enabled,
            CONF_REPEATER_NEIGHBORS_ENABLED: neighbors_enabled,
            CONF_REPEATER_UPDATE_INTERVAL: update_interval,
            CONF_REPEATER_DISABLE_PATH_RESET: disable_path_reset,
        })

        self._commit({CONF_REPEATER_SUBSCRIPTIONS: self.repeater_subscriptions})

        # Return to the init step
        return await self.async_step_init() # type: ignore

    async def async_step_add_client(self, user_input=None):
        """Handle adding a tracked client."""
        errors = {}
        
        # Get client contacts
        client_contacts = self._get_client_contacts()
        
        if not client_contacts:
            return self.async_show_form(
                step_id="add_client",
                data_schema=vol.Schema({
                    vol.Required("no_clients", default="No client devices found in contacts. Please ensure your device has client devices in its contacts list."): str,
                }),
                errors=errors,
            )

        # Create a dictionary with name as key and (prefix, name) tuple as value
        # Sort contacts alphabetically by name
        sorted_contacts = sorted(client_contacts, key=lambda x: x[1].lower())  # Sort by name (case-insensitive)
        client_dict = {}
        for prefix, name in sorted_contacts:
            display_name = f"{name} ({prefix})"
            client_dict[display_name] = (prefix, name)
            
        min_interval = self._min_update_interval(extra_units=1)
        default_client_interval = max(DEFAULT_CLIENT_UPDATE_INTERVAL, min_interval)
        if user_input is None:
            return self.async_show_form(
                step_id="add_client",
                data_schema=vol.Schema({
                    vol.Required(CONF_CLIENT_NAME): vol.In(client_dict.keys()),
                    vol.Optional(CONF_CLIENT_UPDATE_INTERVAL, default=default_client_interval): vol.All(cv.positive_int, vol.Range(min=min_interval)),
                    vol.Optional(CONF_CLIENT_DISABLE_PATH_RESET, default=False): bool,
                }),
                errors=errors,
            )
            
        selected_client = user_input.get(CONF_CLIENT_NAME)
        update_interval = user_input.get(CONF_CLIENT_UPDATE_INTERVAL, default_client_interval)
        disable_path_reset = user_input.get(CONF_CLIENT_DISABLE_PATH_RESET, False)

        # Extract pubkey prefix and name from selection
        start = selected_client.rfind("(") + 1
        end = selected_client.rfind(")")
        pubkey_prefix = selected_client[start:end]
        client_name = selected_client[:start-1].strip()

        # Check if this client is already tracked
        existing_prefixes = [c.get("pubkey_prefix") for c in self.tracked_clients]
        if pubkey_prefix in existing_prefixes:
            errors["base"] = "Client is already being tracked"
            return self.async_show_form(
                step_id="add_client",
                data_schema=vol.Schema({
                    vol.Required(CONF_CLIENT_NAME, default=selected_client): vol.In(client_dict.keys()),
                    vol.Optional(CONF_CLIENT_UPDATE_INTERVAL, default=max(update_interval, min_interval)): vol.All(cv.positive_int, vol.Range(min=min_interval)),
                    vol.Optional(CONF_CLIENT_DISABLE_PATH_RESET, default=disable_path_reset): bool,
                }),
                errors=errors,
            )

        # Add the new client tracking
        self.tracked_clients.append({
            "name": client_name,
            "pubkey_prefix": pubkey_prefix,
            "update_interval": update_interval,
            "disable_path_reset": disable_path_reset,
        })

        self._commit({CONF_TRACKED_CLIENTS: self.tracked_clients})

        # Return to the init step
        return await self.async_step_init() # type: ignore

    async def async_step_manage_devices(self, user_input=None):
        """Handle device management."""
        if user_input is not None:
            action = user_input.get("device_action")
            device_id = user_input.get("selected_device")
            
            if action == "edit" and device_id:
                # Store device info for edit form
                self._edit_device_id = device_id
                if device_id.startswith("repeater_"):
                    return await self.async_step_edit_repeater()
                elif device_id.startswith("client_"):
                    return await self.async_step_edit_client()
            
            elif action == "remove" and device_id:
                # Remove the selected device
                if device_id.startswith("repeater_"):
                    prefix = device_id[9:]  # Remove "repeater_" prefix
                    self.repeater_subscriptions = [
                        r for r in self.repeater_subscriptions
                        if r.get("pubkey_prefix") != prefix
                    ]
                elif device_id.startswith("client_"):
                    prefix = device_id[7:]  # Remove "client_" prefix
                    self.tracked_clients = [
                        c for c in self.tracked_clients
                        if c.get("pubkey_prefix") != prefix
                    ]
                
                self._commit({
                    CONF_REPEATER_SUBSCRIPTIONS: self.repeater_subscriptions,
                    CONF_TRACKED_CLIENTS: self.tracked_clients,
                })

                return await self.async_step_manage_devices()
            
            else:
                return await self.async_step_init()
        
        # Build device list for management
        device_options = {}
        device_list = []
        
        for r in self.repeater_subscriptions:
            name = r.get("name", "")
            prefix = r.get("pubkey_prefix", "")
            telemetry = r.get("telemetry_enabled", False)
            telem_status = "📊 Telemetry ON" if telemetry else "📊 Telemetry OFF"
            display = f"📡 {name} ({telem_status})"
            device_options[f"repeater_{prefix}"] = display
            device_list.append(display)
            
        for c in self.tracked_clients:
            name = c.get("name", "")
            prefix = c.get("pubkey_prefix", "")
            display = f"📱 {name} (Tracking)"
            device_options[f"client_{prefix}"] = display
            device_list.append(display)
        
        if not device_options:
            return self.async_show_form(
                step_id="manage_devices",
                data_schema=vol.Schema({
                    vol.Required("no_devices", default="No devices configured yet."): str,
                }),
            )
        
        device_status = "\n".join([f"• {item}" for item in device_list])
        
        return self.async_show_form(
            step_id="manage_devices",
            data_schema=vol.Schema({
                vol.Required("selected_device"): vol.In(device_options),
                vol.Required("device_action"): vol.In({
                    "edit": "Edit Device Settings",
                    "remove": "Remove Device",
                }),
            }),
            description_placeholders={
                "device_list": device_status
            },
        )
        
    async def async_step_global_settings(self, user_input=None):
        """Handle global settings."""
        if user_input is not None:
            changes = {
                key: user_input[key]
                for key in (
                    CONF_CONTACT_DISCOVERY_MODE,
                    CONF_LIMIT_DISCOVERED_CONTACTS,
                    CONF_MAX_DISCOVERED_CONTACTS,
                    CONF_MESSAGES_INTERVAL,
                    CONF_SELF_TELEMETRY_ENABLED,
                    CONF_SELF_TELEMETRY_INTERVAL,
                    CONF_SELF_DIAGNOSTICS_ENABLED,
                    CONF_SELF_DIAGNOSTICS_INTERVAL,
                    CONF_CLI_CONSOLE_ENABLED,
                    CONF_MAP_UPLOAD_ENABLED,
                    CONF_AUTO_CLEANUP_STALE_CONTACTS,
                    CONF_STALE_CONTACT_DAYS,
                    CONF_ADAPTIVE_POLL_WAIT,
                    CONF_EXPOSE_SECRETS,
                    CONF_AUTO_CLEANUP_STALE_NEIGHBORS,
                    CONF_STALE_NEIGHBOR_DAYS,
                    CONF_TRAFFIC_POLICY,
                )
                if key in user_input
            }
            changes[CONF_CONSUME_INCOMING_MESSAGES] = user_input.get(
                CONF_CONSUME_INCOMING_MESSAGES, True
            )
            changes[CONF_FLOOD_SCOPES] = user_input.get(CONF_FLOOD_SCOPES, "")
            self._commit(changes)

            return await self.async_step_init()

        settings = Settings.from_entry(self.config_entry)
        current_traffic_policy = resolve_policy(self.config_entry)

        return self.async_show_form(
            step_id="global_settings",
            data_schema=vol.Schema({
                vol.Optional(CONF_MESSAGES_INTERVAL, default=settings.messages_interval): vol.All(cv.positive_int, vol.Range(min=1, max=300)),
                vol.Optional(CONF_CONTACT_DISCOVERY_MODE, default=settings.contact_discovery_mode): _contact_discovery_mode_selector(),
                vol.Optional(CONF_LIMIT_DISCOVERED_CONTACTS, default=settings.limit_discovered_contacts): cv.boolean,
                vol.Optional(CONF_MAX_DISCOVERED_CONTACTS, default=settings.max_discovered_contacts): vol.All(cv.positive_int, vol.Range(min=1, max=10000)),
                vol.Optional(CONF_SELF_TELEMETRY_ENABLED, default=settings.self_telemetry_enabled): cv.boolean,
                vol.Optional(CONF_SELF_TELEMETRY_INTERVAL, default=settings.self_telemetry_interval): vol.All(cv.positive_int, vol.Range(min=60, max=3600)),
                vol.Optional(CONF_SELF_DIAGNOSTICS_ENABLED, default=settings.self_diagnostics_enabled): cv.boolean,
                vol.Optional(CONF_SELF_DIAGNOSTICS_INTERVAL, default=settings.self_diagnostics_interval): vol.All(cv.positive_int, vol.Range(min=60, max=3600)),
                vol.Optional(CONF_CLI_CONSOLE_ENABLED, default=settings.cli_console_enabled): cv.boolean,
                vol.Optional(CONF_MAP_UPLOAD_ENABLED, default=settings.map_upload_enabled): cv.boolean,
                vol.Optional(CONF_AUTO_CLEANUP_STALE_CONTACTS, default=settings.auto_cleanup_stale_contacts): cv.boolean,
                vol.Optional(CONF_STALE_CONTACT_DAYS, default=settings.stale_contact_days): vol.All(cv.positive_int, vol.Range(min=1, max=365)),
                vol.Optional(CONF_CONSUME_INCOMING_MESSAGES, default=settings.consume_incoming_messages): cv.boolean,
                vol.Optional(CONF_ADAPTIVE_POLL_WAIT, default=settings.adaptive_poll_wait): cv.boolean,
                vol.Optional(CONF_FLOOD_SCOPES, default=settings.flood_scopes): str,
                vol.Optional(CONF_EXPOSE_SECRETS, default=settings.expose_secrets): cv.boolean,
                vol.Optional(CONF_AUTO_CLEANUP_STALE_NEIGHBORS, default=settings.auto_cleanup_stale_neighbors): cv.boolean,
                vol.Optional(CONF_STALE_NEIGHBOR_DAYS, default=settings.stale_neighbor_days): vol.All(cv.positive_int, vol.Range(min=1, max=365)),
                vol.Optional(CONF_TRAFFIC_POLICY, default=current_traffic_policy): _traffic_policy_selector(
                    current_traffic_policy
                ),
            }),
        )

    def _get_mqtt_brokers_data(self) -> dict[str, dict[str, Any]]:
        """Get MQTT broker settings from config entry data."""
        return Settings.from_entry(self.config_entry).broker_records

    @staticmethod
    def _sorted_mqtt_broker_keys(brokers: dict[str, dict[str, Any]]) -> list[str]:
        """Return broker keys sorted numerically when possible."""
        def key_sorter(value: str) -> tuple[int, str]:
            return (0, f"{int(value):04d}") if value.isdigit() else (1, value)

        return sorted(brokers.keys(), key=key_sorter)

    @staticmethod
    def _format_mqtt_broker_label(broker_key: str, broker: dict[str, Any]) -> str:
        """Build display label for a configured broker."""
        enabled = bool(broker.get("enabled", False))
        server = str(broker.get("server", "") or "").strip() or "(no server)"
        status = "Enabled" if enabled else "Disabled"
        return f"Broker {broker_key}: {server} ({status})"

    @staticmethod
    def _next_mqtt_broker_key(brokers: dict[str, dict[str, Any]]) -> str | None:
        """Find next available broker key within max supported brokers."""
        used = set(brokers.keys())
        for idx in range(1, MAX_MQTT_BROKERS + 1):
            key = str(idx)
            if key not in used:
                return key
        return None

    async def async_step_mqtt_brokers(self, user_input=None):
        """Manage MQTT brokers with add/edit/remove actions."""
        brokers = self._get_mqtt_brokers_data()

        if user_input is not None:
            action = user_input.get("broker_action")
            selected = str(user_input.get("selected_broker", "") or "").strip()

            if action == "add":
                next_key = self._next_mqtt_broker_key(brokers)
                if next_key is not None:
                    self._editing_mqtt_broker = int(next_key)
                    return await self.async_step_mqtt_broker()
            elif action == "edit" and selected in brokers:
                self._editing_mqtt_broker = int(selected)
                return await self.async_step_mqtt_broker()
            elif action == "remove" and selected in brokers:
                brokers.pop(selected, None)
                self._commit({CONF_MQTT_BROKERS: brokers})
            elif action == "back":
                return await self.async_step_init()

        broker_options = {
            key: self._format_mqtt_broker_label(key, brokers[key])
            for key in self._sorted_mqtt_broker_keys(brokers)
        }
        broker_list = "\n".join([f"• {label}" for label in broker_options.values()]) or "No MQTT brokers configured."

        if broker_options:
            action_options: dict[str, str] = {
                "edit": "Edit Broker",
                "remove": "Remove Broker",
                "back": "Back",
            }
            if len(brokers) < MAX_MQTT_BROKERS:
                action_options["add"] = "Add Broker"
            first_key = next(iter(broker_options))
            schema = vol.Schema({
                vol.Optional("selected_broker", default=first_key): vol.In(broker_options),
                vol.Required("broker_action"): vol.In(action_options),
            })
        else:
            action_options = {"back": "Back"}
            if len(brokers) < MAX_MQTT_BROKERS:
                action_options["add"] = "Add Broker"
            schema = vol.Schema({
                vol.Required("broker_action"): vol.In(action_options),
            })

        return self.async_show_form(
            step_id="mqtt_brokers",
            data_schema=schema,
            description_placeholders={"broker_list": broker_list},
        )

    async def async_step_mqtt_broker(self, user_input=None):
        """Edit one MQTT broker settings."""
        broker_num = getattr(self, "_editing_mqtt_broker", 1)
        broker_key = str(broker_num)
        brokers = self._get_mqtt_brokers_data()
        broker = brokers.get(broker_key, {})
        entry_settings = Settings.from_entry(self.config_entry)
        legacy_global_iata = str(entry_settings.mqtt_iata or "XYZ").upper()
        legacy_global_ttl = entry_settings.mqtt_token_ttl_seconds or 3600

        if user_input is not None:
            brokers[broker_key] = {
                "enabled": user_input.get("enabled", False),
                "server": user_input.get("server", ""),
                "port": user_input.get("port", 1883),
                "transport": user_input.get("transport", "tcp"),
                "ws_path": user_input.get("ws_path", DEFAULT_MQTT_WS_PATH),
                "use_tls": user_input.get("use_tls", False),
                "tls_verify": user_input.get("tls_verify", True),
                "keepalive": user_input.get("keepalive", 60),
                "username": user_input.get("username", ""),
                "password": user_input.get("password", ""),
                "use_auth_token": user_input.get("use_auth_token", False),
                "token_audience": user_input.get("token_audience", ""),
                "owner_public_key": user_input.get("owner_public_key", ""),
                "owner_email": user_input.get("owner_email", ""),
                "topic_status": user_input.get("topic_status", DEFAULT_MQTT_TOPIC_STATUS),
                "topic_events": user_input.get("topic_events", DEFAULT_MQTT_TOPIC_EVENTS),
                "iata": user_input.get("iata", legacy_global_iata),
                "token_ttl_seconds": user_input.get("token_ttl_seconds", legacy_global_ttl),
                "payload_mode": user_input.get("payload_mode", "packet"),
            }
            self._commit({CONF_MQTT_BROKERS: brokers})
            return await self.async_step_mqtt_brokers()

        schema = vol.Schema({
            vol.Optional("enabled", default=broker.get("enabled", False)): cv.boolean,
            vol.Optional("server", default=broker.get("server", "")): str,
            vol.Optional("port", default=broker.get("port", 1883)): cv.port,
            vol.Optional("transport", default=broker.get("transport", "tcp")): vol.In(["tcp", "websockets"]),
            vol.Optional("ws_path", default=broker.get("ws_path", DEFAULT_MQTT_WS_PATH)): str,
            vol.Optional("use_tls", default=broker.get("use_tls", False)): cv.boolean,
            vol.Optional("tls_verify", default=broker.get("tls_verify", True)): cv.boolean,
            vol.Optional("keepalive", default=broker.get("keepalive", 60)): vol.All(cv.positive_int, vol.Range(min=15, max=300)),
            vol.Optional("username", default=broker.get("username", "")): str,
            vol.Optional("password", default=broker.get("password", "")): str,
            vol.Optional("use_auth_token", default=broker.get("use_auth_token", False)): cv.boolean,
            vol.Optional("token_audience", default=broker.get("token_audience", "")): str,
            vol.Optional("owner_public_key", default=broker.get("owner_public_key", "")): str,
            vol.Optional("owner_email", default=broker.get("owner_email", "")): str,
            vol.Optional("payload_mode", default=broker.get("payload_mode", "packet")): vol.In(
                {
                    "packet": "Packet (LetsMesh-compatible)",
                    "raw": "Raw Event",
                }
            ),
            vol.Optional(
                "token_ttl_seconds",
                default=broker.get("token_ttl_seconds", legacy_global_ttl),
            ): vol.All(cv.positive_int, vol.Range(min=60, max=86400)),
            vol.Optional("topic_status", default=broker.get("topic_status", DEFAULT_MQTT_TOPIC_STATUS)): str,
            vol.Optional("topic_events", default=broker.get("topic_events", DEFAULT_MQTT_TOPIC_EVENTS)): str,
            vol.Optional("iata", default=broker.get("iata", legacy_global_iata)): str,
        })

        return self.async_show_form(
            step_id="mqtt_broker",
            data_schema=schema,
            description_placeholders={"broker_number": str(broker_num)},
        )
        
    def _get_client_contacts(self):
        """Get client contacts from coordinator's cached data."""
        client_contacts = []
        for contact in self._iter_known_contacts():
            contact_type = self._normalize_contact_type(contact)
            if contact_type != NodeType.CLIENT:
                continue

            contact_name = self._contact_name(contact)
            public_key = contact.get("public_key", "")
            pubkey_prefix = public_key[:PUBKEY_PREFIX_LENGTH] if public_key else ""

            if pubkey_prefix and contact_name:
                client_contacts.append((pubkey_prefix, contact_name))

        return client_contacts

    def _iter_known_contacts(self) -> list[dict[str, Any]]:
        """Return merged contacts from coordinator (added + discovered)."""
        if not self.hass or DOMAIN not in self.hass.data:
            return []
        coordinator = self.hass.data[DOMAIN].get(self.config_entry.entry_id) # type: ignore
        if not coordinator:
            return []
        if hasattr(coordinator, "get_all_contacts"):
            try:
                contacts = coordinator.get_all_contacts()
                if isinstance(contacts, list):
                    return [c for c in contacts if isinstance(c, dict)]
            except Exception:
                pass
        if hasattr(coordinator, "_contacts"):
            return [c for c in coordinator._contacts.values() if isinstance(c, dict)] # type: ignore
        return []

    @staticmethod
    def _contact_name(contact: dict[str, Any]) -> str:
        """Get best available contact display name."""
        return (
            contact.get("adv_name")
            or contact.get("name")
            or contact.get("display_name")
            or ""
        )

    @staticmethod
    def _normalize_contact_type(contact: dict[str, Any]):
        """Normalize contact type from various formats to NodeType/int when possible."""
        raw = contact.get("type", contact.get("node_type"))
        if isinstance(raw, NodeType):
            return raw
        if isinstance(raw, int):
            return raw
        if isinstance(raw, str):
            value = raw.strip().lower()
            if value.isdigit():
                return int(value)
            mapping = {
                "client": NodeType.CLIENT,
                "repeater": NodeType.REPEATER,
                "room_server": NodeType.ROOM_SERVER,
                "roomserver": NodeType.ROOM_SERVER,
                "sensor": NodeType.SENSOR,
            }
            return mapping.get(value, raw)
        return raw
        
    async def _query_repeater_firmware(
        self, pubkey_prefix: str, *, authenticate: bool = True
    ) -> str:
        """Query a repeater's firmware version via the 'ver' command."""
        from .repeater_firmware import (
            RepeaterFirmwareRefreshError,
            async_query_repeater_firmware,
        )

        coordinator = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
        if not coordinator or not coordinator.api.connected:
            return "Unknown"

        try:
            repeater = next(
                (
                    item
                    for item in self.repeater_subscriptions
                    if item.get("pubkey_prefix") == pubkey_prefix
                ),
                {},
            )
            return await async_query_repeater_firmware(
                coordinator.api,
                pubkey_prefix,
                password=(
                    repeater.get(CONF_REPEATER_PASSWORD, "")
                    if authenticate
                    else None
                ),
            )
        except RepeaterFirmwareRefreshError as ex:
            _LOGGER.debug("Error querying repeater firmware: %s", ex)

        return "Unknown"

    async def _async_record_repeater_firmware(self, pubkey_prefix: str) -> None:
        """Query an edited repeater's version, inside the mesh budget.

        Best effort: a denial, a timeout or a missing device leaves the last
        known version alone and never fails the edit.
        """
        from .repeater_firmware import (
            RepeaterFirmwareRefreshError,
            async_save_repeater_firmware_version,
        )

        coordinator = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
        if coordinator is None or not coordinator.api.connected:
            return

        contact = coordinator.api.contact_by_prefix(pubkey_prefix)
        wait = coordinator.check_interactive_budget(
            classify_lane(OP_FIRMWARE, contact), contact
        )
        if wait:
            _LOGGER.info(
                "Skipped firmware query for %s: mesh budget is short for %d seconds",
                pubkey_prefix, int(wait),
            )
            return

        version = await self._query_repeater_firmware(pubkey_prefix)
        if version == "Unknown":
            return
        try:
            async_save_repeater_firmware_version(
                self.hass, self.config_entry, pubkey_prefix, version
            )
        except RepeaterFirmwareRefreshError as ex:
            _LOGGER.debug("Could not record firmware for %s: %s", pubkey_prefix, ex)

    async def async_step_edit_repeater(self, user_input=None):
        """Handle editing a repeater."""
        prefix = self._edit_device_id[9:]  # Remove "repeater_" prefix

        # Find the repeater to edit
        repeater = None
        for r in self.repeater_subscriptions:
            if r.get("pubkey_prefix") == prefix:
                repeater = r
                break

        if not repeater:
            _LOGGER.error("Repeater not found for editing: %s", prefix)
            return await self.async_step_manage_devices()

        _LOGGER.debug("User_input for editing repeater: %s", user_input)
        if user_input is not None:
            # Capture old state for change detection
            old_neighbors_enabled = repeater.get(CONF_REPEATER_NEIGHBORS_ENABLED, False)

            # Update repeater settings
            new_password = user_input.get(CONF_REPEATER_PASSWORD, "")
            if new_password:
                repeater[CONF_REPEATER_PASSWORD] = new_password
            repeater[CONF_REPEATER_TELEMETRY_ENABLED] = user_input[CONF_REPEATER_TELEMETRY_ENABLED]
            repeater[CONF_REPEATER_NEIGHBORS_ENABLED] = user_input[CONF_REPEATER_NEIGHBORS_ENABLED]
            repeater[CONF_REPEATER_UPDATE_INTERVAL] = user_input[CONF_REPEATER_UPDATE_INTERVAL]
            repeater[CONF_REPEATER_DISABLE_PATH_RESET] = user_input[CONF_REPEATER_DISABLE_PATH_RESET]
            repeater[CONF_DEVICE_DISABLED] = user_input[CONF_DEVICE_DISABLED]

            self._commit({CONF_REPEATER_SUBSCRIPTIONS: self.repeater_subscriptions})
            self._rearm_node(repeater)

            # If neighbors was just disabled, clean up existing entities
            now_neighbors_enabled = user_input.get(CONF_REPEATER_NEIGHBORS_ENABLED, False)
            if old_neighbors_enabled and not now_neighbors_enabled:
                coordinator = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
                if coordinator and hasattr(coordinator, "cleanup_neighbor_entities"):
                    removed = coordinator.cleanup_neighbor_entities(prefix)
                    _LOGGER.info(
                        "Disabled neighbors for %s: removed %d entities",
                        repeater.get("name"), removed,
                    )

            # The edit is saved before any mesh traffic: a silent or rate
            # limited repeater can no longer lose it. A disabled repeater is
            # not queried at all.
            if not user_input[CONF_DEVICE_DISABLED]:
                await self._async_record_repeater_firmware(prefix)

            return await self.async_step_init()

        # Show current settings
        min_interval = self._min_update_interval()
        current_interval = repeater.get(
            CONF_REPEATER_UPDATE_INTERVAL, DEFAULT_REPEATER_UPDATE_INTERVAL
        )
        return self.async_show_form(
            step_id="edit_repeater",
            data_schema=vol.Schema({
                vol.Optional(CONF_REPEATER_PASSWORD): _password_selector(),
                vol.Optional(CONF_REPEATER_TELEMETRY_ENABLED, default=repeater.get(CONF_REPEATER_TELEMETRY_ENABLED, False)): bool,
                vol.Optional(CONF_REPEATER_NEIGHBORS_ENABLED, default=repeater.get(CONF_REPEATER_NEIGHBORS_ENABLED, False)): bool,
                vol.Optional(CONF_REPEATER_UPDATE_INTERVAL, default=max(current_interval, min_interval)): vol.All(cv.positive_int, vol.Range(min=min_interval)),
                vol.Optional(CONF_REPEATER_DISABLE_PATH_RESET, default=repeater.get(CONF_REPEATER_DISABLE_PATH_RESET, False)): bool,
                vol.Optional(CONF_DEVICE_DISABLED, default=repeater.get(CONF_DEVICE_DISABLED, False)): bool,
            }),
            description_placeholders={
                "device_name": repeater.get("name", "Unknown")
            },
        )
        
    async def async_step_edit_client(self, user_input=None):
        """Handle editing a tracked client."""
        prefix = self._edit_device_id[7:]  # Remove "client_" prefix
        
        # Find the client to edit
        client = None
        for c in self.tracked_clients:
            if c.get("pubkey_prefix") == prefix:
                client = c
                break
        
        if not client:
            return await self.async_step_manage_devices()
        
        if user_input is not None:
            # Update client settings
            client[CONF_CLIENT_UPDATE_INTERVAL] = user_input[CONF_CLIENT_UPDATE_INTERVAL]
            client[CONF_CLIENT_DISABLE_PATH_RESET] = user_input[CONF_CLIENT_DISABLE_PATH_RESET]
            client[CONF_DEVICE_DISABLED] = user_input[CONF_DEVICE_DISABLED]

            self._commit({CONF_TRACKED_CLIENTS: self.tracked_clients})
            self._rearm_node(client)

            return await self.async_step_init()

        # Show current settings
        min_interval = self._min_update_interval()
        current_interval = client.get(
            CONF_CLIENT_UPDATE_INTERVAL, DEFAULT_CLIENT_UPDATE_INTERVAL
        )
        return self.async_show_form(
            step_id="edit_client",
            data_schema=vol.Schema({
                vol.Optional(CONF_CLIENT_UPDATE_INTERVAL, default=max(current_interval, min_interval)): vol.All(cv.positive_int, vol.Range(min=min_interval)),
                vol.Optional(CONF_CLIENT_DISABLE_PATH_RESET, default=client.get(CONF_CLIENT_DISABLE_PATH_RESET, False)): bool,
                vol.Optional(CONF_DEVICE_DISABLED, default=client.get(CONF_DEVICE_DISABLED, False)): bool,
            }),
            description_placeholders={
                "device_name": client.get("name", "Unknown")
            },
        )
        
