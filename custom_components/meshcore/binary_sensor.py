"""Binary sensor platform for MeshCore integration."""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)

from meshcore.events import EventType

from .const import (
    CHANNEL_PREFIX,
    CONTACT_SUFFIX,
    DOMAIN,
    ENTITY_DOMAIN_BINARY_SENSOR,
    MESSAGES_SUFFIX,
    MODE_DATA_ONLY,
    MODE_OFF,
    ONLINE_SUFFIX,
    SELF_DIAG_ERR_CAD_TIMEOUT,
    SELF_DIAG_ERR_POOL_FULL,
    SELF_DIAG_ERR_RX_TIMEOUT,
    NodeType,
    get_contact_discovery_mode,
)
from .logbook import handle_channel_message as log_channel_message
from .logbook import handle_contact_message as log_contact_message
from .logbook import handle_outgoing_message
from .utils import (
    extract_channel_idx,
    format_entity_id,
    is_valid_position,
    sanitize_name,
)

_LOGGER = logging.getLogger(__name__)

def create_contact_sensor(coordinator, contact: dict):
    """Create a contact diagnostic sensor if not already tracked."""
    if not isinstance(contact, dict):
        return None

    contact_name = contact.get("adv_name", "Unknown")
    public_key = contact.get("public_key", "")
    if not public_key:
        return None

    # Suppress the per-contact entity for discovered (un-added) contacts in
    # both data_only and off: data_only tracks them as data only, and off
    # disables discovery entirely -- neither should materialize a per-
    # discovered-contact entity. Added/curated contacts still get one in every
    # mode; only full creates an entity for discovered contacts. The off case
    # matters because the setup path (async_setup_entry) has no off early-return
    # of its own -- gating only on data_only here let a reload in off mode
    # create a per-contact entity for every contact (the opposite of disabled).
    # NOTE: do NOT gate on contact.get("added_to_node") here -- that field is
    # computed only in coordinator.get_all_contacts(); raw event-payload
    # contacts reaching this function via handle_contacts_update do not carry
    # it, so it would falsely block added contacts too. Test membership in the
    # added-contact set (coordinator._contacts), the same source
    # get_all_contacts() derives added_pubkeys from. This governs both callers:
    # the event path (no added_to_node) and the setup path (has it).
    if get_contact_discovery_mode(coordinator.config_entry) in (
        MODE_DATA_ONLY,
        MODE_OFF,
    ):
        added_pubkeys = {
            c.get("public_key")
            for c in coordinator._contacts.values()
            if c.get("public_key")
        }
        if public_key not in added_pubkeys:
            return None  # discovered-only: suppressed in data_only and off

    if public_key not in coordinator.tracked_diagnostic_binary_contacts:
        coordinator.tracked_diagnostic_binary_contacts.add(public_key)
        return MeshCoreContactDiagnosticBinarySensor(
            coordinator,
            contact_name,
            public_key,
            # Multi-entry safety: scope unique_id by entry_id so two
            # entries observing the same physical mesh contact don't
            # collide at entity registration. Format mirrors other
            # entities in this file (MeshCoreMessagesBinarySensor at
            # line 363, MeshCoreMQTTBrokerConnectionBinarySensor at
            # line 430). Continuation of PR #131's multi-entry-same-
            # mesh hardening, which fixed the entity-cleanup path;
            # this closes the entity-registration path.
            f"{coordinator.config_entry.entry_id}_contact_{public_key[:12]}",
        )
    return None

@callback
def handle_contacts_update(event, coordinator, async_add_entities):
    """Process contacts update from the radio session."""
    if not event or not hasattr(event, "payload") or not event.payload:
        return

    # Skip contact discovery entirely when discovery is disabled (mode off).
    if get_contact_discovery_mode(coordinator.config_entry) == MODE_OFF:
        return

    # Initialize tracking sets if needed
    if not hasattr(coordinator, "tracked_contacts"):
        coordinator.tracked_contacts = set()
    if not hasattr(coordinator, "tracked_diagnostic_binary_contacts"):
        coordinator.tracked_diagnostic_binary_contacts = set()

    contact_entities = []

    # Handle both CONTACTS (dict) and NEW_CONTACT (single contact) events
    if event.type == EventType.NEW_CONTACT:
        # NEW_CONTACT: payload is a single contact dict
        contacts_to_process = [event.payload]
    else:
        # CONTACTS: payload is a dict of contacts
        contacts_to_process = list(event.payload.values())

    # Process each contact
    for contact in contacts_to_process:
        try:
            sensor = create_contact_sensor(coordinator, contact)
            if sensor:
                contact_entities.append(sensor)
        except Exception as ex:
            _LOGGER.error(f"Error setting up contact diagnostic binary sensor: {ex}")

    # Add new entities
    if contact_entities:
        async_add_entities(contact_entities)

@callback
def handle_contact_message(event, coordinator, async_add_entities):
    """Create message entity on first message received from a contact."""
    if not event or not hasattr(event, "payload") or not event.payload:
        return
        
    _LOGGER.debug(f"Received contact message event: {event}")
    
    # Skip if we don't have a live link
    if not coordinator.api.connected:
        return
    
    # Extract pubkey_prefix from the event payload
    payload = event.payload
    pubkey_prefix = payload.get("pubkey_prefix")
    
    # Add contact to logbook
    if pubkey_prefix not in coordinator.tracked_contacts:
        # Get contact information from MeshCore
        contact = coordinator.api.contact_by_prefix(pubkey_prefix)
        if contact:
            contact_name = contact.get("adv_name", "Unknown")

            # Create message entity for this contact
            message_entity = MeshCoreMessageEntity(
                coordinator, pubkey_prefix, f"{contact_name} Messages",
                public_key=pubkey_prefix
            )

            # Track this contact
            coordinator.tracked_contacts.add(pubkey_prefix)

            # Add the entity
            _LOGGER.info(f"Adding message entity for {contact_name} after receiving message")
            async_add_entities([message_entity])
        else:
            # A sender this node has no contact for gets no conversation entity,
            # but the message is still published: dropping it silently loses the
            # only record that someone reached us.
            _LOGGER.info(
                "Message from unknown sender %s: event only, no entity",
                (pubkey_prefix or "")[:6],
            )

    # Log message to the logbook
    log_contact_message(event, coordinator)

@callback
async def handle_channel_message(event, coordinator, async_add_entities):
    """Create channel message entity on first message in a channel."""
    if not event or not hasattr(event, "payload") or not event.payload:
        return

    _LOGGER.debug(f"Received channel message event: {event}")

    # Skip if we don't have a live link
    if not coordinator.api.connected:
        return

    # Extract channel_idx from the event payload
    payload = event.payload
    channel_idx = payload.get("channel_idx")

    # Skip if no channel_idx or if channels are already added
    if channel_idx is None or hasattr(coordinator, "channels_added") and coordinator.channels_added:
        return
    
    # Initialize channels list if needed
    if not hasattr(coordinator, "tracked_channels"):
        coordinator.tracked_channels = set()
    
        
    # Add channel if it doesnt exist
    if channel_idx not in coordinator.tracked_channels:
        # Get actual channel name from stored channel info
        channel_info = await coordinator.get_channel_info(channel_idx)
        channel_name = channel_info.get("channel_name", f"Channel {channel_idx}")
        
        safe_channel = f"{CHANNEL_PREFIX}{channel_idx}"
        channel_entity = MeshCoreMessageEntity(
            coordinator, safe_channel, f"{channel_name} Messages"
        )
        coordinator.tracked_channels.add(channel_idx)
        _LOGGER.info(f"Adding message entity for channel {channel_idx} ({channel_name}) after receiving message")
        async_add_entities([channel_entity])
    
     # Log message to the logbook
    await log_channel_message(event, coordinator)


def build_node_online_sensors(
    coordinator, node_config: dict, node_type: str
) -> list[BinarySensorEntity]:
    """Build one tracked node's online sensor, for setup and for a live add.

    A record without a pubkey prefix names no node, so it gets no entity.
    """
    if not node_config.get("pubkey_prefix"):
        return []
    return [MeshCoreDeviceOnlineBinarySensor(coordinator, node_config, node_type)]


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up MeshCore message entities from config entry."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    
    # Initialize tracking sets
    coordinator.tracked_contacts = set()
    coordinator.tracked_channels = set()
    coordinator.tracked_diagnostic_binary_contacts = set()

    # Store callback so services (e.g. add_contact) can create binary sensors dynamically
    coordinator.binary_sensor_async_add_entities = async_add_entities

    # Create event handlers
    @callback
    def contacts_event_handler(event):
        handle_contacts_update(event, coordinator, async_add_entities)
    
    @callback
    def contact_message_handler(event):
        handle_contact_message(event, coordinator, async_add_entities)
        
    @callback
    async def channel_message_handler(event):
        await handle_channel_message(event, coordinator, async_add_entities)
    
    # Subscribe through the session so the handlers survive a reconnect
    session = coordinator.api
    for event_type, handler in (
        (EventType.CONTACTS, contacts_event_handler),
        (EventType.NEW_CONTACT, contacts_event_handler),
        (EventType.CONTACT_MSG_RECV, contact_message_handler),
        (EventType.CHANNEL_MSG_RECV, channel_message_handler),
    ):
        entry.async_on_unload(session.subscribe(event_type, handler))

    # Create sensors for any existing contacts (including discovered ones loaded from storage)
    existing_contacts = coordinator.get_all_contacts()
    if existing_contacts:
        contact_entities = []
        for contact in existing_contacts:
            try:
                sensor = create_contact_sensor(coordinator, contact)
                if sensor:
                    contact_entities.append(sensor)
            except Exception as ex:
                _LOGGER.error(f"Error creating sensor for existing contact: {ex}")

        if contact_entities:
            async_add_entities(contact_entities)

    mqtt_broker_numbers: set[int] = set()

    @callback
    def add_mqtt_sensors() -> None:
        uploader = getattr(coordinator, "mqtt_uploader", None)
        if uploader is None:
            return
        entities = []
        for broker in uploader.get_brokers():
            if broker.number not in mqtt_broker_numbers:
                mqtt_broker_numbers.add(broker.number)
                entities.append(
                    MeshCoreMqttBrokerConnectionBinarySensor(coordinator, broker.number, broker.server)
                )
        if entities:
            async_add_entities(entities)

    entry.async_on_unload(async_dispatcher_connect(
        hass, f"meshcore_mqtt_uploaders_changed_{entry.entry_id}", add_mqtt_sensors
    ))
    add_mqtt_sensors()

    # Create online status binary sensors for managed devices
    online_entities = []
    for repeater_config in coordinator._tracked_repeaters:
        online_entities.extend(
            build_node_online_sensors(coordinator, repeater_config, "repeater")
        )
    for client_config in coordinator._tracked_clients:
        online_entities.extend(
            build_node_online_sensors(coordinator, client_config, "client")
        )
    if online_entities:
        async_add_entities(online_entities)

    # Self-diagnostic fault flags (companion main device) — created only when
    # opted in (default off). The STATS_CORE `errors` field is a latching
    # bitmask of radio dispatcher faults; each bit is decoded into its own
    # `problem` binary sensor.
    if coordinator.settings.self_diagnostics_enabled:
        async_add_entities([
            MeshCoreSelfDiagnosticBinarySensor(coordinator, "err_pool_full", SELF_DIAG_ERR_POOL_FULL),
            MeshCoreSelfDiagnosticBinarySensor(coordinator, "err_cad_timeout", SELF_DIAG_ERR_CAD_TIMEOUT),
            MeshCoreSelfDiagnosticBinarySensor(coordinator, "err_rx_timeout", SELF_DIAG_ERR_RX_TIMEOUT),
        ])

    # Subscribe to our internal message sent event for outgoing messages
    @callback
    async def message_sent_handler(event):
        """Handle outgoing message events.

        Multi-entry safety: only the originating coordinator should
        process its own send. The event is fired on the global bus
        and all entries' listeners receive it; without this filter,
        every registered listener fires on every send, causing
        handle_outgoing_message to fan-fire meshcore_message events
        with each coordinator's pubkey prefix - the message gets
        stored as outgoing on entries that didn't actually send it.
        The meshcore.send_* services tag the event with
        ``device: <originating-entry-id>`` (services.py:259, :336),
        so the filter has authoritative source data.
        """
        if event.data.get("device") != entry.entry_id:
            _LOGGER.debug(
                "Ignoring message_sent for device %s (not %s)",
                event.data.get("device"),
                entry.entry_id,
            )
            return
        if event.data.get("message_type") == "direct":
            # Handle outgoing direct message
            _LOGGER.debug(f"Handling outgoing direct message: {event.data}")
            if "contact_public_key" in event.data:
                # Create message entity if needed
                pubkey_prefix = event.data["contact_public_key"][:12]
                if pubkey_prefix not in coordinator.tracked_contacts:
                    contact_name = event.data.get("receiver") or "Unknown"
                    message_entity = MeshCoreMessageEntity(
                        coordinator, pubkey_prefix, f"{contact_name} Messages", 
                        public_key=pubkey_prefix
                    )
                    coordinator.tracked_contacts.add(pubkey_prefix)
                    _LOGGER.info(f"Adding message entity for {contact_name} after sending message")
                    async_add_entities([message_entity])
        
        elif event.data.get("message_type") == "channel":
            # Handle outgoing channel message
            _LOGGER.debug(f"Handling outgoing channel message: {event.data}")
            if "channel_idx" in event.data:
                channel_idx = event.data["channel_idx"]
                if not hasattr(coordinator, "tracked_channels"):
                    coordinator.tracked_channels = set()
                if channel_idx not in coordinator.tracked_channels:
                    # Get actual channel name from stored channel info
                    channel_info = await coordinator.get_channel_info(channel_idx)
                    channel_name = channel_info.get("channel_name", f"Channel {channel_idx}")
                    
                    # Create channel entity
                    safe_channel = f"{CHANNEL_PREFIX}{channel_idx}"
                    channel_entity = MeshCoreMessageEntity(
                        coordinator, safe_channel, f"{channel_name} Messages"
                    )
                    coordinator.tracked_channels.add(channel_idx)
                    _LOGGER.info(f"Adding message entity for channel {channel_idx} after sending message")
                    async_add_entities([channel_entity])

        # A progressive send has only been handed to the radio: its conversation
        # entity is created above so the UI reacts at once, but the logbook
        # entry waits for the event that knows how the send ended.
        if event.data.get("progressive"):
            return

        # Log the message to the logbook using our dedicated handler
        await handle_outgoing_message(event.data, coordinator)
    
    # Register for the message_sent event - use a global check to prevent duplicates
    event_key = f"{DOMAIN}_message_sent_listener_{entry.entry_id}"
    if not hasattr(hass.data[DOMAIN], event_key):
        _LOGGER.debug("Registering message_sent event listener")
        unsubscribe_func = hass.bus.async_listen(f"{DOMAIN}_message_sent", message_sent_handler)
        hass.data[DOMAIN][event_key] = unsubscribe_func
    else:
        _LOGGER.debug("Message_sent event listener already registered, skipping")
    

class MeshCoreMessageEntity(CoordinatorEntity, BinarySensorEntity):
    """Binary sensor entity that tracks mesh network messages using event subscription."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    
    @property
    def state(self) -> str:
        """Return the state of the entity."""
        return "Active" if self.is_on else "Inactive"
    
    def __init__(
        self, 
        coordinator: DataUpdateCoordinator, 
        entity_key: str,
        name: str,
        public_key: str = ""
    ) -> None:
        """Initialize the message entity."""
        super().__init__(coordinator)
        
        # Store entity type and public key if applicable
        self.entity_key = entity_key
        self.public_key = public_key
        
        # Get device name for unique ID and entity_id
        device_key = coordinator.pubkey
        
        # Set unique ID with device key included - ensure consistent format with no empty parts
        parts = [part for part in [coordinator.config_entry.entry_id, device_key[:6], entity_key[:6], MESSAGES_SUFFIX] if part]
        self._attr_unique_id = "_".join(parts)
        
        # Manually set entity_id to match logbook entity_id format
        self.entity_id = format_entity_id(
            ENTITY_DOMAIN_BINARY_SENSOR, 
            device_key[:6], 
            entity_key[:6], 
            MESSAGES_SUFFIX
        )
        
        # Debug: Log the entity ID for troubleshooting
        _LOGGER.debug(f"Created entity with ID: {self.entity_id}")
        
        self._attr_name = name
        
        # Set icon based on entity type
        if self.entity_key.startswith(CHANNEL_PREFIX):
            self._attr_icon = "mdi:message-bulleted"
        else:
            self._attr_icon = "mdi:message-text-outline"
             
    
    @property
    def device_info(self):
        return DeviceInfo(**self.coordinator.device_info)
        
    @property
    def is_on(self) -> bool:
        """Return true if there are recent messages in the activity window."""
        return True
    
    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return message details as attributes."""
        attributes = {}
        
        # Add appropriate attributes based on entity type
        if self.entity_key.startswith(CHANNEL_PREFIX):
            # For channel-specific message entities
            try:
                channel_idx = extract_channel_idx(self.entity_key)
                attributes["channel_index"] = f"{channel_idx}"
            except (ValueError, TypeError):
                _LOGGER.warning(f"Could not get channel index from {self.entity_key}")
        elif self.public_key:
            # For contact-specific message entities
            attributes["public_key"] = self.public_key
            
        return attributes


class MeshCoreMqttBrokerConnectionBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Binary sensor for one MQTT broker connection state."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, coordinator: DataUpdateCoordinator, broker_num: int, server: str) -> None:
        """Initialize the MQTT broker connection binary sensor."""
        super().__init__(coordinator)
        self._broker_num = broker_num
        self._server = server
        self._connected = False
        self._unsubscribe_callback: Callable[[], None] | None = None

        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_mqtt_broker_{broker_num}_connection"
        self._attr_name = f"MQTT Broker {broker_num} Connection"
        device_key = (coordinator.pubkey or "")[:6]
        self.entity_id = format_entity_id(
            ENTITY_DOMAIN_BINARY_SENSOR,
            device_key,
            f"mqtt_broker_{broker_num}",
            "connection",
        )

    async def async_added_to_hass(self) -> None:
        """Register for uploader connection-state callbacks."""
        await super().async_added_to_hass()
        self.async_on_remove(async_dispatcher_connect(
            self.hass,
            f"meshcore_mqtt_uploaders_changed_{self.coordinator.config_entry.entry_id}",
            self._sync_uploader,
        ))
        self._sync_uploader()

    @callback
    def _sync_uploader(self) -> None:
        """Follow the current uploader and broker definition after an options edit."""
        if self._unsubscribe_callback:
            self._unsubscribe_callback()
            self._unsubscribe_callback = None
        uploader = getattr(self.coordinator, "mqtt_uploader", None)
        self._connected = False
        if uploader is not None:
            for broker in uploader.get_brokers():
                if broker.number == self._broker_num:
                    self._server = broker.server
                    self._connected = uploader.is_broker_connected(self._broker_num)
                    break

            @callback
            def connection_update(broker_num: int, connected: bool) -> None:
                # Already queued callbacks can outlive their old subscription.
                if uploader is getattr(self.coordinator, "mqtt_uploader", None):
                    self._handle_connection_update(broker_num, connected)

            self._unsubscribe_callback = uploader.register_connection_state_callback(
                connection_update
            )
        self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        """Remove uploader callback registration."""
        if self._unsubscribe_callback:
            self._unsubscribe_callback()
            self._unsubscribe_callback = None
        await super().async_will_remove_from_hass()

    @callback
    def _handle_connection_update(self, broker_num: int, connected: bool) -> None:
        """Update sensor state when uploader emits a broker connection change."""
        if broker_num != self._broker_num:
            return
        if self._connected == connected:
            return
        self._connected = connected
        self.async_write_ha_state()

    @property
    def device_info(self):
        """Attach sensor to main MeshCore device."""
        return DeviceInfo(**self.coordinator.device_info)

    @property
    def available(self) -> bool:
        """Return true when this broker is configured on the current uploader."""
        uploader = getattr(self.coordinator, "mqtt_uploader", None)
        return uploader is not None and any(
            broker.number == self._broker_num for broker in uploader.get_brokers()
        )

    @property
    def is_on(self) -> bool:
        """Return broker connection state."""
        return self._connected

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return broker context attributes."""
        return {
            "broker_number": self._broker_num,
            "server": self._server,
        }


class MeshCoreContactDiagnosticBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """A diagnostic binary sensor for a single MeshCore contact."""

    def __init__(
        self,
        coordinator: DataUpdateCoordinator,
        contact_name: str,
        public_key: str,
        contact_id: str,
    ) -> None:
        """Initialize the contact diagnostic binary sensor."""
        super().__init__(coordinator)
        
        self.contact_name = contact_name
        self.public_key = public_key
        self.pubkey_prefix = public_key[:12] if public_key else ""
        self._contact_data = {}
        self._remove_contacts_listener = None
        self._last_sync_time = time.time()  # Track last update for periodic sync
        
        # Set unique ID
        self._attr_unique_id = contact_id
        
        self.entity_id = format_entity_id(
            ENTITY_DOMAIN_BINARY_SENSOR,
            sanitize_name(contact_name),
            self.pubkey_prefix,
            CONTACT_SUFFIX
        )

        # Initial name
        self._attr_name = contact_name
        
        # Set entity category to diagnostic
        self._attr_entity_category = EntityCategory.DIAGNOSTIC
        
        # Set device class to connectivity
        self._attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
        
        # Icon will be set dynamically
        self._attr_icon = "mdi:radio-tower"
        
        # Get initial data from coordinator
        initial_data = self._get_contact_data()
        if initial_data:
            self._update_from_contact_data(initial_data)

    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        current_time = time.time()
        time_since_last_sync = current_time - self._last_sync_time
        force_sync = time_since_last_sync >= 3600  # Force sync every hour (3600 seconds)

        # Only update if this contact is marked as dirty or if an hour has passed
        if not force_sync and not self.coordinator.is_contact_dirty(self.public_key):
            return

        contact_data = self._get_contact_data()
        if contact_data:
            self._update_from_contact_data(contact_data)
            self._last_sync_time = current_time
        else:
            # Contact no longer exists, clear data
            self._contact_data = {}

        # Clear dirty flag after updating
        self.coordinator.clear_contact_dirty(self.public_key)
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Return True if contact data exists."""
        return bool(self._contact_data)

    @property
    def device_info(self):
        return DeviceInfo(**self.coordinator.device_info)
        
    def _get_contact_data(self) -> dict[str, Any]:
        """Get the data for this contact from the coordinator."""
        # Use O(1) lookup by prefix if we have it
        if self.pubkey_prefix:
            contact = self.coordinator.get_contact_by_prefix(self.pubkey_prefix)
            if contact:
                return contact

        # Fallback: search by name if no prefix match (shouldn't normally happen)
        if self.contact_name:
            contacts = self.coordinator.get_all_contacts()
            for contact in contacts:
                if isinstance(contact, dict) and contact.get("adv_name") == self.contact_name:
                    return contact

        return {}
    
    def _update_from_contact_data(self, contact: dict[str, Any]):
        """Update entity state based on contact data."""
        if not contact:
            return
        
        # Store the contact data
        self._contact_data = dict(contact)
        
        # Get the node type and set icon accordingly
        node_type = contact.get("type")
        is_fresh = self.is_on
        
        # Set different icons and names based on node type and state
        if node_type == NodeType.CLIENT:  # Client
            self._attr_icon = "mdi:account" if is_fresh else "mdi:account-off"
            self._attr_name = f"{self.contact_name} (Client)"
        elif node_type == NodeType.REPEATER:  # Repeater
            self._attr_icon = "mdi:radio-tower" if is_fresh else "mdi:radio-tower-off"
            self._attr_name = f"{self.contact_name} (Repeater)"
        elif node_type == NodeType.ROOM_SERVER:  # Room Server
            self._attr_icon = "mdi:forum" if is_fresh else "mdi:forum-outline"
            self._attr_name = f"{self.contact_name} (Room Server)"
        elif node_type == NodeType.SENSOR:  # Sensor
            self._attr_icon = "mdi:smoke-detector-variant" if is_fresh else "mdi:smoke-detector-variant-off"
            self._attr_name = f"{self.contact_name} (Sensor)"
        else:
            # Default icon if type is unknown
            self._attr_icon = "mdi:help-network"
            self._attr_name = f"{self.contact_name} (Unknown)"

    @property
    def is_on(self) -> bool:
        """Return True if the contact is fresh/active."""
        if not self._contact_data:
            return False
            
        # Check last advertisement time for contact status
        last_advert = self._contact_data.get("last_advert", 0)
        if last_advert > 0:
            # Calculate time since last advert
            time_since = time.time() - last_advert
            # If less than 12 hour, consider fresh/active
            if time_since < 3600*12:
                return True
        
        return False
        
    @property
    def state(self) -> str:
        """Return the state of the binary sensor as "discovered", "fresh" or "stale"."""
        if self._contact_data and not self._contact_data.get("added_to_node", True):
            return "discovered"
        return "fresh" if self.is_on else "stale"
        
    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the contact data as attributes."""
        if not self._contact_data:
            return {"status": "unknown"}
            
        attributes = {}
        
        # One out-of-range position makes the Home Assistant map card fail for
        # every entity on it. The raw adv_lat/adv_lon are still exposed below.
        adv_lat = self._contact_data.get("adv_lat") or 0
        adv_lon = self._contact_data.get("adv_lon") or 0
        if is_valid_position(adv_lat, adv_lon):
            if adv_lat != 0:
                attributes["latitude"] = adv_lat
            if adv_lon != 0:
                attributes["longitude"] = adv_lon
        
        # Add all contact properties as attributes
        for key, value in self._contact_data.items():
            attributes[key] = value

        # Route the last advert took (adv_path/adv_path_len/adv_path_time),
        # tracked by the coordinator from ADVERTISEMENT pushes.
        attributes.update(self.coordinator.get_advert_path_data(self.public_key))

        attributes["pubkey_short"] = self.public_key[:2] if self.public_key else ""
        
        # Get node type string
        node_type = self._contact_data.get("type")
        if node_type == NodeType.CLIENT:
            attributes["node_type_str"] = "Client"
            icon_file = "client-green.svg" if self.is_on else "client.svg"
        elif node_type == NodeType.REPEATER:
            attributes["node_type_str"] = "Repeater"
            icon_file = "repeater-green.svg" if self.is_on else "repeater.svg"
        elif node_type == NodeType.ROOM_SERVER:
            attributes["node_type_str"] = "Room Server"
            icon_file = "room_server-green.svg" if self.is_on else "room_server.svg"
        elif node_type == NodeType.SENSOR:
            attributes["node_type_str"] = "Sensor"
            icon_file = "sensor-green.svg" if self.is_on else "sensor.svg"
        else:
            attributes["node_type_str"] = "Unknown"
            icon_file = None
            
        # Add entity picture if we have an icon
        if icon_file:
            attributes["entity_picture"] = f"/api/meshcore/static/{icon_file}"
        
        # Format last advertisement time if available
        last_advert = self._contact_data.get("last_advert", 0)
        if last_advert > 0:
            last_advert_time = datetime.fromtimestamp(last_advert)
            attributes["last_advert_formatted"] = last_advert_time.isoformat()

        return attributes


class MeshCoreDeviceOnlineBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Binary sensor indicating whether a managed device (repeater/client) is online.

    Derives status from coordinator._last_successful_request timing rather than
    the global companion BLE/serial connected flag.
    """

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(
        self,
        coordinator: DataUpdateCoordinator,
        node_config: dict,
        node_type: str,
    ) -> None:
        """Initialize the device online binary sensor."""
        super().__init__(coordinator)

        self._node_type = node_type
        self._node_name = node_config.get("name", "Unknown")
        self.pubkey_prefix = node_config.get("pubkey_prefix", "")

        entry_id = coordinator.config_entry.entry_id
        device_id = f"{entry_id}_{node_type}_{self.pubkey_prefix}"
        pubkey_short = self.pubkey_prefix[:10]
        safe_name = sanitize_name(self._node_name)

        self._attr_unique_id = f"{device_id}_{ONLINE_SUFFIX}_{pubkey_short}_{safe_name}"
        self._attr_name = "Online"

        self.entity_id = format_entity_id(
            ENTITY_DOMAIN_BINARY_SENSOR,
            pubkey_short,
            ONLINE_SUFFIX,
            safe_name,
        )

    @property
    def device_info(self):
        """Attach to the existing managed device."""
        entry_id = self.coordinator.config_entry.entry_id
        return DeviceInfo(
            identifiers={(DOMAIN, f"{entry_id}_{self._node_type}_{self.pubkey_prefix}")},
        )

    @property
    def is_on(self) -> bool | None:
        """Return True if device is online, False if offline, None if unknown."""
        if not self.coordinator.api.connected:
            return False
        last_success = self.coordinator._last_successful_request.get(self.pubkey_prefix)
        if last_success is None:
            return None  # renders as "unknown" in HA
        update_interval = self.coordinator.get_device_update_interval(self.pubkey_prefix)
        staleness_window = max(update_interval, 300) * 2.5
        return (time.time() - last_success) < staleness_window

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return timing context for the online status."""
        attrs: dict[str, Any] = {}
        last_success = self.coordinator._last_successful_request.get(self.pubkey_prefix)
        if last_success is not None:
            attrs["last_successful_request"] = datetime.fromtimestamp(last_success).isoformat()
        update_interval = self.coordinator.get_device_update_interval(self.pubkey_prefix)
        attrs["update_interval"] = update_interval
        attrs["staleness_window"] = max(update_interval, 300) * 2.5
        return attrs


class MeshCoreSelfDiagnosticBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """A single decoded radio fault flag from the companion's STATS_CORE
    ``errors`` bitmask.

    The firmware OR-accumulates each fault bit and clears it only on a radio
    reboot (or an internal stats reset the integration never triggers), so
    ``on`` means "this fault has occurred at least once since the radio last
    booted" rather than "is occurring right now". Created only when Self
    Diagnostics is enabled (default off).
    """

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: DataUpdateCoordinator,
        key: str,
        bit_mask: int,
    ) -> None:
        """Initialize the fault-flag binary sensor."""
        super().__init__(coordinator)
        self.coordinator = coordinator
        self._bit_mask = bit_mask
        self._attr_translation_key = key
        self._attr_is_on = None  # unknown until the first STATS_CORE event

        raw_device_name = coordinator.name or "Unknown"
        public_key_short = coordinator.pubkey[:6] if coordinator.pubkey else ""

        parts = [p for p in [coordinator.config_entry.entry_id, key, public_key_short] if p]
        self._attr_unique_id = "_".join(parts)
        self.entity_id = format_entity_id(
            ENTITY_DOMAIN_BINARY_SENSOR,
            public_key_short,
            key,
            sanitize_name(raw_device_name),
        )

    @property
    def device_info(self):
        """Attach to the companion main device."""
        return DeviceInfo(**self.coordinator.device_info)

    async def async_added_to_hass(self) -> None:
        """Subscribe to STATS_CORE and decode this sensor's fault bit."""
        await super().async_added_to_hass()

        def update_flag(event) -> None:
            if self.hass is None:
                return
            errors = event.payload.get("errors")
            if isinstance(errors, int):
                self._attr_is_on = bool(errors & self._bit_mask)
                self.async_write_ha_state()

        self.async_on_remove(
            self.coordinator.api.subscribe(EventType.STATS_CORE, update_flag)
        )
