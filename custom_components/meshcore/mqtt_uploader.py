"""MQTT uploader for MeshCore integration events."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import shlex
import ssl
import subprocess
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

import nacl.bindings
import paho.mqtt.client as mqtt
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from meshcore.events import EventType

from .config import DEFAULT_MQTT_WS_PATH, MAX_MQTT_BROKERS, Settings
from .const import (
    CONF_NAME,
    CONF_PUBKEY,
)

# Bounds for the single publish queue. RX_LOG is the flood: on a dense mesh it
# arrives faster than a stalled broker drains, so the oldest of those is dropped
# first and every other event type is kept.
PUBLISH_QUEUE_MAX: Final = 500
PUBLISH_QUEUE_DROPPABLE: Final = "RX_LOG"

# Seconds a paho connect attempt may spend on a dead broker before setup moves on.
CONNECT_TIMEOUT: Final = 10.0

# Seconds the private-key export may take before the token probe gives up.
KEY_EXPORT_DEADLINE: Final = 15.0


def _as_bool(value: str | bool | None, default: bool = False) -> bool:
    """Convert string-ish value to bool."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _as_int(value: str | int | None, default: int) -> int:
    """Convert string-ish value to int with fallback."""
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _normalize_ws_path(value: Any) -> str:
    """Return the WebSocket path a broker serves MQTT on, always rooted."""
    path = str(value or "").strip()
    if not path:
        return DEFAULT_MQTT_WS_PATH
    return path if path.startswith("/") else f"/{path}"


@dataclass
class BrokerConfig:
    """Configuration for one MQTT broker."""

    number: int
    enabled: bool
    server: str
    port: int
    transport: str
    use_tls: bool
    tls_verify: bool
    keepalive: int
    qos: int
    username: str
    password: str
    use_auth_token: bool
    token_audience: str
    owner_public_key: str
    owner_email: str
    token_ttl_seconds: int
    payload_mode: str
    client_id_prefix: str
    topic_status: str
    topic_packets: str
    ws_path: str

    @property
    def name(self) -> str:
        return f"MQTT{self.number}"

    @property
    def is_letsmesh(self) -> bool:
        host = (self.server or "").lower()
        aud = (self.token_audience or "").lower()
        return "letsmesh.net" in host or "letsmesh.net" in aud


class MeshCoreMqttUploader:
    """Publish MeshCore raw events and status to MQTT brokers."""

    def __init__(
        self,
        hass: HomeAssistant,
        logger,
        entry: ConfigEntry,
        api=None,
        integration_version: str = "unknown",
    ) -> None:
        self.hass = hass
        self.logger = logger
        self.entry = entry
        self.api = api
        self.integration_version = (integration_version or "unknown").strip() or "unknown"
        entry_settings = Settings.from_entry(entry)
        self.settings = entry_settings.broker_records
        configured_name = str(entry.data.get(CONF_NAME, "meshcore") or "meshcore").strip()
        self.node_name = self._resolve_initial_node_name(configured_name)
        self.public_key = (entry.data.get(CONF_PUBKEY, "") or "").upper()
        self.global_iata = str(entry_settings.mqtt_iata or "XYZ").strip().upper()
        self.decoder_cmd = str(entry_settings.mqtt_decoder_cmd or "meshcore-decoder").strip()
        self.default_token_ttl_seconds = _as_int(
            entry_settings.mqtt_token_ttl_seconds,
            3600,
        )
        # Auth token signing key is sourced from connected radio only.
        self.private_key = ""
        self.client_agent = self._build_client_agent()
        self._brokers = self._load_brokers()
        self._clients: list[dict[str, Any]] = []
        self._tokens: dict[int, dict[str, Any]] = {}
        self._auth_refresh_tasks: dict[int, asyncio.Task[None]] = {}
        self._connection_state_callbacks: set[Callable[[int, bool], None]] = set()
        self._recent_packet_signatures: dict[str, float] = {}
        self._packet_dedupe_ttl_seconds = 1.0
        self._status_refresh_interval_seconds = 300
        self._status_refresh_task: asyncio.Task[None] | None = None
        self._stopped = False
        # One queue and one consumer for the whole entry: every radio event
        # used to get its own task and executor hop, whether or not a broker
        # was reachable.
        self._publish_queue: deque[tuple[str, Any]] = deque()
        self._publish_wakeup = asyncio.Event()
        self._publish_task: asyncio.Task[None] | None = None
        self._dropped_events = 0
        self._startup_timestamp = time.time()
        self._device_stats: dict[str, Any] = {}
        self._status_meta: dict[str, str] = {
            "radio": "unknown",
            "model": "unknown",
            "firmware_version": "unknown",
        }

    def _build_client_agent(self) -> str:
        """Build fixed LetsMesh client agent label."""
        return f"meshcore-dev/meshcore-ha:{self.integration_version}"

    def _resolve_initial_node_name(self, fallback_name: str) -> str:
        """Prefer runtime SELF_INFO name captured at connect-time over config-entry name."""
        runtime_name = ""
        if self.api is not None:
            try:
                runtime_name = str(getattr(self.api, "node_name", "") or "").strip()
            except Exception:
                runtime_name = ""
        if runtime_name:
            if runtime_name != fallback_name:
                self.logger.info(
                    "Using runtime node name for MQTT origin at startup: %s",
                    runtime_name,
                )
            return runtime_name
        return fallback_name

    @property
    def enabled(self) -> bool:
        return len(self._brokers) > 0

    def get_brokers(self) -> list[BrokerConfig]:
        """Return configured broker definitions."""
        return list(self._brokers)

    def is_broker_connected(self, broker_num: int) -> bool:
        """Return current connected state for one broker."""
        for info in self._clients:
            broker: BrokerConfig = info["broker"]
            if broker.number == broker_num:
                return bool(info.get("connected"))
        return False

    def register_connection_state_callback(
        self, callback: Callable[[int, bool], None]
    ) -> Callable[[], None]:
        """Register callback for broker connection state changes."""
        self._connection_state_callbacks.add(callback)

        def _unsub() -> None:
            self._connection_state_callbacks.discard(callback)

        return _unsub

    def _notify_connection_state(self, broker_num: int, connected: bool) -> None:
        """Notify subscribers about broker connection state changes."""
        if not isinstance(broker_num, int):
            return

        callbacks = tuple(self._connection_state_callbacks)

        def _dispatch() -> None:
            for callback in callbacks:
                try:
                    callback(broker_num, connected)
                except Exception as ex:
                    self.logger.debug("MQTT state callback failed for broker %s: %s", broker_num, ex)

        self.hass.loop.call_soon_threadsafe(_dispatch)

    def _load_brokers(self) -> list[BrokerConfig]:
        """Load broker configs from config entry data."""
        placeholder_iata_values = {"", "XYZ"}
        brokers: list[BrokerConfig] = []
        for idx in range(1, MAX_MQTT_BROKERS + 1):
            broker_settings = self.settings.get(str(idx), {}) if isinstance(self.settings, dict) else {}
            broker_name = f"MQTT{idx}"
            enabled = _as_bool(
                broker_settings.get("enabled"),
                False,
            )
            server = str(broker_settings.get("server", "") or "").strip()
            if not enabled:
                self.logger.info("[%s] Disabled, skipping", broker_name)
                continue
            if not server:
                self.logger.warning("[%s] Enabled but no server configured, skipping", broker_name)
                continue

            iata = (
                str(broker_settings.get("iata", "") or "")
                .strip()
                .upper()
                or self.global_iata
            )
            if iata == "XYZ" and self.global_iata != "XYZ":
                iata = self.global_iata

            owner_public_key = str(
                broker_settings.get("owner_public_key", "") or ""
            ).strip().replace(" ", "").replace("-", "").upper()
            if owner_public_key and (
                len(owner_public_key) != 64
                or not all(c in "0123456789ABCDEF" for c in owner_public_key)
            ):
                self.logger.warning(
                    "[%s] Ignoring invalid owner public key (expected 64 hex characters)",
                    broker_name,
                )
                owner_public_key = ""

            owner_email = str(
                broker_settings.get("owner_email", "") or ""
            ).strip().lower()
            if owner_email:
                email_pattern = r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$"
                if not re.match(email_pattern, owner_email):
                    self.logger.warning("[%s] Ignoring invalid owner email format", broker_name)
                    owner_email = ""

            broker = BrokerConfig(
                number=idx,
                enabled=True,
                server=server,
                port=_as_int(broker_settings.get("port"), 1883),
                transport=str(
                    broker_settings.get("transport", "tcp") or "tcp"
                ).strip().lower(),
                use_tls=_as_bool(broker_settings.get("use_tls"), False),
                tls_verify=_as_bool(
                    broker_settings.get("tls_verify"),
                    True,
                ),
                keepalive=_as_int(broker_settings.get("keepalive"), 60),
                qos=0,
                username=str(
                    broker_settings.get("username", "") or ""
                ).strip(),
                password=str(
                    broker_settings.get("password", "") or ""
                ).strip(),
                use_auth_token=_as_bool(
                    broker_settings.get("use_auth_token"),
                    False,
                ),
                token_audience=str(
                    broker_settings.get("token_audience", "") or ""
                ).strip(),
                owner_public_key=owner_public_key,
                owner_email=owner_email,
                token_ttl_seconds=_as_int(
                    broker_settings.get("token_ttl_seconds"),
                    self.default_token_ttl_seconds,
                ),
                payload_mode=str(
                    broker_settings.get("payload_mode", "packet") or "packet"
                ).strip().lower(),
                client_id_prefix=str(
                    broker_settings.get("client_id_prefix", "meshcore_") or "meshcore_"
                ).strip(),
                topic_status=self._resolve_topic(
                    str(
                        broker_settings.get(
                            "topic_status",
                            "meshcore/{IATA}/{PUBLIC_KEY}/status",
                        )
                    ),
                    iata,
                ),
                topic_packets=self._resolve_topic(
                    str(
                        broker_settings.get(
                            "topic_events",
                            "meshcore/{IATA}/{PUBLIC_KEY}/packets",
                        )
                    ),
                    iata,
                ),
                ws_path=_normalize_ws_path(broker_settings.get("ws_path")),
            )

            if broker.is_letsmesh and iata in placeholder_iata_values:
                self.logger.warning(
                    "[%s] Disabled: Let's Mesh broker requires a non-default IATA code",
                    broker.name,
                )
                continue
            if broker.payload_mode not in {"packet", "raw"}:
                broker.payload_mode = "packet"
            if broker.is_letsmesh and broker.topic_packets.endswith("/events"):
                broker.topic_packets = f"{broker.topic_packets[:-7]}/packets"
                self.logger.info(
                    "[%s] Adjusted packets topic to LetsMesh-compatible path: %s",
                    broker.name,
                    broker.topic_packets,
                )

            brokers.append(broker)
        return brokers

    def _resolve_topic(self, template: str | None, iata: str) -> str:
        raw = (template or "").strip()
        if not raw:
            return ""
        return (
            raw.replace("{IATA}", iata.upper())
            .replace("{IATA_lower}", iata.lower())
            .replace("{PUBLIC_KEY}", self.public_key or "DEVICE")
        )

    @staticmethod
    def _sanitize_client_id(raw: str, prefix: str) -> str:
        """Build MQTT client id with same style as other uploaders."""
        client_id = f"{prefix}{raw.replace(' ', '_')}"
        client_id = re.sub(r"[^a-zA-Z0-9_-]", "", client_id)
        return client_id[:23]

    async def async_start(self) -> None:
        """Initialize configured MQTT clients and publish online status."""
        if not self._brokers:
            return

        await self._async_prime_status_metadata()

        for broker in self._brokers:
            client = await self._async_create_client(broker)
            if client is None:
                self.logger.warning("[%s] Client initialization failed; broker disabled for this run", broker.name)
                continue
            self._clients.append({"broker": broker, "client": client, "connected": False})

        if not self._clients:
            self.logger.warning("MQTT uploader enabled but no brokers could be initialized")
            return

        for info in self._clients:
            broker: BrokerConfig = info["broker"]
            client = info["client"]
            try:
                # paho's own socket deadline, plus a deadline on the await, so
                # an unreachable broker cannot hold this up indefinitely.
                client.connect_timeout = CONNECT_TIMEOUT
                await asyncio.wait_for(
                    self.hass.async_add_executor_job(
                        client.connect, broker.server, broker.port, broker.keepalive
                    ),
                    CONNECT_TIMEOUT,
                )
                client.loop_start()
            except TimeoutError:
                self.logger.error(
                    "[%s] Connection timed out after %.0fs; paho keeps retrying",
                    broker.name,
                    CONNECT_TIMEOUT,
                )
                client.loop_start()
            except Exception as ex:
                # paho's loop retries a failed first connect with backoff, the
                # same as after a timeout; without it the broker stays dead
                # until the entry reloads.
                self.logger.error(
                    "[%s] Connection error: %s; paho keeps retrying", broker.name, ex
                )
                client.loop_start()
        # An unload can stop the uploader while a connect above is pending;
        # the clients made since then and the loops below must not outlive it.
        if self._stopped:
            await self.async_stop()
            return
        if self._status_refresh_task is None or self._status_refresh_task.done():
            self._status_refresh_task = asyncio.create_task(
                self._async_status_refresh_loop(),
                name="meshcore_mqtt_status_refresh",
            )
        if self._publish_task is None or self._publish_task.done():
            self._publish_task = asyncio.create_task(
                self._async_publish_loop(),
                name="meshcore_mqtt_publish",
            )

    async def _async_create_client(self, broker: BrokerConfig):
        """Create an MQTT client for one broker."""
        client_id = self._sanitize_client_id(self.public_key or self.node_name or self.entry.entry_id, broker.client_id_prefix)
        if broker.number > 1:
            client_id = f"{client_id[:20]}_{broker.number}"[:23]
        self.logger.info(
            "[%s] Initializing client_id=%s server=%s:%s transport=%s",
            broker.name,
            client_id,
            broker.server,
            broker.port,
            broker.transport,
        )
        try:
            client = mqtt.Client(
                mqtt.CallbackAPIVersion.VERSION2,
                client_id=client_id,
                clean_session=True,
                transport=broker.transport,
            )
        except Exception as ex:
            self.logger.error("[%s] Failed to create client: %s", broker.name, ex)
            return None

        client.user_data_set({"broker_num": broker.number})
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect

        if broker.use_auth_token:
            password = await self._async_get_token(broker)
            if not password:
                self.logger.error("[%s] Auth token requested but token generation failed", broker.name)
                return None
            client.username_pw_set(f"v1_{self.public_key}", password)
        elif broker.username:
            client.username_pw_set(broker.username, broker.password)

        await self.hass.async_add_executor_job(self._configure_tls, client, broker)

        # Keep status retained so LetsMesh can resolve current connectivity state
        # even when subscribers come online after this client connects.
        if broker.topic_status:
            lwt_payload = json.dumps(self._build_status_payload("offline"))
            client.will_set(
                broker.topic_status,
                lwt_payload,
                qos=broker.qos,
                retain=True,
            )
        else:
            self.logger.warning("[%s] Empty status topic; skipping MQTT will", broker.name)

        if broker.transport == "websockets":
            client.ws_set_options(path=broker.ws_path, headers=None)

        self.logger.info(
            "[%s] Ready (status_topic=%s packets_topic=%s auth_token=%s)",
            broker.name,
            broker.topic_status,
            broker.topic_packets,
            broker.use_auth_token,
        )
        return client

    def _on_connect(self, client, userdata, flags, reason_code, properties=None):
        """MQTT connect callback."""
        broker_num = userdata.get("broker_num")
        rc = self._reason_code_to_int(reason_code)
        for info in self._clients:
            broker: BrokerConfig = info["broker"]
            if broker.number == broker_num:
                if rc == 0:
                    info["connected"] = True
                    self._notify_connection_state(broker_num, True)
                    self.logger.info("[%s] Connected", broker.name)
                    self._publish_status_for_client(client, broker, "online")
                else:
                    info["connected"] = False
                    self._notify_connection_state(broker_num, False)
                    self.logger.error("[%s] Connect failed: %s", broker.name, reason_code)
                    if broker.use_auth_token and self._is_auth_error(reason_code, rc):
                        self._schedule_auth_token_refresh(broker_num)
                return

    def _on_disconnect(self, client, userdata, flags, reason_code, properties=None):
        """MQTT disconnect callback."""
        broker_num = userdata.get("broker_num")
        rc = self._reason_code_to_int(reason_code)
        for info in self._clients:
            broker: BrokerConfig = info["broker"]
            if broker.number == broker_num:
                info["connected"] = False
                self._notify_connection_state(broker_num, False)
                if rc != 0:
                    self.logger.warning("[%s] Disconnected: %s", broker.name, reason_code)
                    if broker.use_auth_token and self._is_auth_error(reason_code, rc):
                        self._schedule_auth_token_refresh(broker_num)
                return

    @staticmethod
    def _is_auth_error(reason_code, rc: int) -> bool:
        """Detect broker authorization failures across MQTT v3/v5 reason formats."""
        if rc in {4, 5, 134, 135}:
            return True
        reason_text = str(reason_code or "").strip().lower()
        return "not authorized" in reason_text or "bad user name or password" in reason_text

    def _schedule_auth_token_refresh(self, broker_num: int) -> None:
        """Schedule async auth token refresh and reconnect from paho callback thread."""
        if not isinstance(broker_num, int):
            return

        def _create_task() -> None:
            existing = self._auth_refresh_tasks.get(broker_num)
            if existing and not existing.done():
                return
            task = self.hass.async_create_task(self._async_refresh_auth_and_reconnect(broker_num))
            self._auth_refresh_tasks[broker_num] = task

        self.hass.loop.call_soon_threadsafe(_create_task)

    def _get_client_info(self, broker_num: int) -> dict[str, Any] | None:
        """Find broker/client info for a broker number."""
        for info in self._clients:
            broker: BrokerConfig = info["broker"]
            if broker.number == broker_num:
                return info
        return None

    async def _async_refresh_auth_and_reconnect(self, broker_num: int) -> None:
        """Refresh auth token credentials and reconnect broker client."""
        try:
            info = self._get_client_info(broker_num)
            if info is None:
                return
            broker: BrokerConfig = info["broker"]
            client = info["client"]
            if not broker.use_auth_token:
                return

            token = await self._async_get_token(broker, force_refresh=True)
            if not token:
                self.logger.error("[%s] Failed to refresh auth token after authorization error", broker.name)
                return

            client.username_pw_set(f"v1_{self.public_key}", token)
            self.logger.info("[%s] Refreshed auth token; attempting reconnect", broker.name)
            try:
                await self.hass.async_add_executor_job(client.reconnect)
            except Exception as ex:
                self.logger.warning("[%s] Reconnect after token refresh failed: %s", broker.name, ex)
        finally:
            self._auth_refresh_tasks.pop(broker_num, None)

    @staticmethod
    def _reason_code_to_int(reason_code) -> int:
        """Normalize paho reason code types to int."""
        try:
            return int(reason_code)
        except Exception:
            pass
        value = getattr(reason_code, "value", None)
        if value is not None:
            try:
                return int(value)
            except Exception:
                pass
        return -1

    def _configure_tls(self, client, broker: BrokerConfig) -> None:
        """Configure client TLS options (runs in executor)."""
        if not broker.use_tls:
            return
        if broker.tls_verify:
            client.tls_set()
            client.tls_insecure_set(False)
        else:
            client.tls_set(cert_reqs=ssl.CERT_NONE)
            client.tls_insecure_set(True)
            self.logger.warning("[%s] TLS verification disabled", broker.name)

    async def _async_get_token(self, broker: BrokerConfig, *, force_refresh: bool = False) -> str | None:
        """Create or reuse cached JWT token for one broker."""
        if not self.public_key:
            self.logger.error("[%s] Missing device public key; cannot generate auth token", broker.name)
            return None
        if not self.private_key:
            fetched_private_key = await self._async_fetch_private_key_from_device(broker)
            if fetched_private_key:
                self.private_key = fetched_private_key
            else:
                self.logger.error(
                    "[%s] Missing private key from device (export_private_key failed/disabled); auth-token upload disabled",
                    broker.name,
                )
                return None

        if force_refresh:
            self._tokens.pop(broker.number, None)

        cached = self._tokens.get(broker.number)
        now = time.time()
        if not force_refresh and cached and (now < (cached["expires_at"] - 60)):
            return cached["token"]

        ttl_seconds = max(60, _as_int(broker.token_ttl_seconds, self.default_token_ttl_seconds))
        claims = {}
        if broker.token_audience:
            claims["aud"] = broker.token_audience
        include_identity_claims = broker.use_tls and broker.tls_verify
        owner_claim = broker.owner_public_key if include_identity_claims else ""
        email_claim = broker.owner_email if include_identity_claims else ""
        if owner_claim:
            claims["owner"] = owner_claim
        if email_claim:
            claims["email"] = email_claim
        if (broker.owner_public_key or broker.owner_email) and not include_identity_claims:
            self.logger.debug(
                "[%s] Skipping owner/email JWT claims because both TLS and TLS verification are required",
                broker.name,
            )
        if self.client_agent:
            claims["client"] = self.client_agent

        args = shlex.split(self.decoder_cmd)
        args.extend(
            [
                "auth-token",
                self.public_key,
                self.private_key,
                "--exp",
                str(ttl_seconds),
            ]
        )
        if claims:
            args.extend(["--claims", json.dumps(claims)])

        token = await self.hass.async_add_executor_job(self._run_decoder_command, args)
        if not token:
            token = await self.hass.async_add_executor_job(
                self._create_auth_token_python,
                broker.token_audience,
                ttl_seconds,
                owner_claim,
                email_claim,
            )
            if token:
                self.logger.info("[%s] Created auth token using Python fallback signer", broker.name)
        if not token:
            return None

        self._tokens[broker.number] = {
            "token": token,
            "expires_at": now + ttl_seconds,
        }
        return token

    async def _async_fetch_private_key_from_device(self, broker: BrokerConfig) -> str | None:
        """Try to fetch private key from connected MeshCore device."""
        if not self.api:
            self.logger.debug("[%s] No API instance available for private key export", broker.name)
            return None

        try:
            self.logger.info("[%s] Attempting to fetch private key from device (export_private_key)", broker.name)
            result = await self.api.exchange(
                "export_private_key", deadline=KEY_EXPORT_DEADLINE
            )
        except Exception as ex:
            self.logger.warning("[%s] Private key export command failed: %s", broker.name, ex)
            return None

        if not result:
            self.logger.warning("[%s] Private key export returned no result", broker.name)
            return None

        if getattr(result, "type", None) == EventType.PRIVATE_KEY:
            payload = getattr(result, "payload", {}) or {}
            private_key = payload.get("private_key")
            if isinstance(private_key, (bytes, bytearray)):
                private_key = private_key.hex()
            private_key = str(private_key or "").strip()
            if len(private_key) == 128 and all(c in "0123456789abcdefABCDEF" for c in private_key):
                self.logger.info("[%s] Private key fetched from device", broker.name)
                return private_key
            self.logger.warning("[%s] Device returned invalid private key format", broker.name)
            return None

        if getattr(result, "type", None) == EventType.DISABLED:
            self.logger.warning(
                "[%s] Private key export disabled on firmware (needs ENABLE_PRIVATE_KEY_EXPORT=1)",
                broker.name,
            )
            return None

        if getattr(result, "type", None) == EventType.ERROR:
            self.logger.warning("[%s] Device refused private key export: %s", broker.name, getattr(result, "payload", ""))
            return None

        self.logger.warning("[%s] Unexpected response for private key export: %s", broker.name, getattr(result, "type", None))
        return None

    def _run_decoder_command(self, args: list[str]) -> str | None:
        """Run meshcore-decoder CLI command to generate an auth token."""
        try:
            result = subprocess.run(
                args,
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
        except FileNotFoundError:
            self.logger.warning(
                "meshcore-decoder not found in runtime PATH, will try Python fallback signer"
            )
            return None
        except Exception as ex:
            self.logger.error("Failed to execute decoder command: %s", ex)
            return None

        if result.returncode != 0:
            stderr = (result.stderr or "").strip()
            self.logger.error("meshcore-decoder auth-token failed: %s", stderr)
            return None

        token = (result.stdout or "").strip()
        if not token:
            self.logger.error("meshcore-decoder returned empty token")
            return None
        return token

    @staticmethod
    def _base64url_encode(data: bytes) -> str:
        """Base64url encode without padding."""
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    @staticmethod
    def _int_to_bytes_le(value: int, length: int) -> bytes:
        """Convert int to little-endian bytes."""
        return value.to_bytes(length, byteorder="little")

    @staticmethod
    def _bytes_to_int_le(data: bytes) -> int:
        """Convert little-endian bytes to int."""
        return int.from_bytes(data, byteorder="little")

    def _ed25519_sign_with_expanded_key(
        self, message: bytes, scalar: bytes, prefix: bytes
    ) -> bytes:
        """Sign message using MeshCore/orlp expanded Ed25519 private key format."""
        # Ed25519 group order
        group_order = 2**252 + 27742317777372353535851937790883648493

        # r = H(prefix || message) mod L
        h_r = hashlib.sha512(prefix + message).digest()
        r = self._bytes_to_int_le(h_r) % group_order
        r_bytes = self._int_to_bytes_le(r, 32)
        r_point = nacl.bindings.crypto_scalarmult_ed25519_base_noclamp(r_bytes)

        # k = H(R || public_key || message) mod L
        public_key_bytes = bytes.fromhex(self.public_key)
        h_k = hashlib.sha512(r_point + public_key_bytes + message).digest()
        k = self._bytes_to_int_le(h_k) % group_order

        # s = (r + k * scalar) mod L
        scalar_int = self._bytes_to_int_le(scalar)
        s = (r + k * scalar_int) % group_order
        s_bytes = self._int_to_bytes_le(s, 32)

        return r_point + s_bytes

    def _create_auth_token_python(
        self,
        audience: str | None = None,
        ttl_seconds: int = 3600,
        owner_public_key: str | None = None,
        owner_email: str | None = None,
    ) -> str | None:
        """Create MeshCore JWT token in-process (no external decoder binary)."""
        try:
            private_key_hex = (self.private_key or "").strip()
            if len(private_key_hex) != 128:
                self.logger.error("Python token signing failed: invalid private key length")
                return None
            if len(self.public_key or "") != 64:
                self.logger.error("Python token signing failed: invalid public key length")
                return None

            now = int(time.time())
            header = {"alg": "Ed25519", "typ": "JWT"}
            payload = {
                "publicKey": self.public_key.upper(),
                "iat": now,
                "exp": now + max(60, ttl_seconds),
            }
            if audience:
                payload["aud"] = audience
            if owner_public_key:
                payload["owner"] = owner_public_key
            if owner_email:
                payload["email"] = owner_email
            if self.client_agent:
                payload["client"] = self.client_agent

            header_json = json.dumps(header, separators=(",", ":")).encode("utf-8")
            payload_json = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            header_encoded = self._base64url_encode(header_json)
            payload_encoded = self._base64url_encode(payload_json)
            signing_input = f"{header_encoded}.{payload_encoded}".encode()

            private_bytes = bytes.fromhex(private_key_hex)
            scalar = private_bytes[:32]
            prefix = private_bytes[32:64]
            signature = self._ed25519_sign_with_expanded_key(signing_input, scalar, prefix).hex()
            return f"{header_encoded}.{payload_encoded}.{signature}"
        except Exception as ex:
            self.logger.error("Python token signing failed: %s", ex)
            return None

    def _publish_status_for_client(self, client, broker: BrokerConfig, state: str) -> None:
        """Publish status for one broker/client pair."""
        if not broker.topic_status:
            return
        payload = self._build_status_payload(state)
        try:
            result = client.publish(
                broker.topic_status,
                json.dumps(payload),
                qos=broker.qos,
                retain=True,
            )
            if result.rc != mqtt.MQTT_ERR_SUCCESS:
                self.logger.error("[%s] Status publish failed: rc=%s", broker.name, result.rc)
            else:
                self.logger.debug("[%s] Status published state=%s topic=%s", broker.name, state, broker.topic_status)
        except Exception as ex:
            self.logger.error("[%s] Status publish error: %s", broker.name, ex)

    def _build_status_payload(self, state: str) -> dict[str, Any]:
        """Build status payload compatible with other uploaders."""
        payload: dict[str, Any] = {
            "status": state,
            "timestamp": datetime.now(UTC).isoformat(),
            "origin": self.node_name,
            "origin_id": self.public_key or "DEVICE",
            "source": "meshcore-ha",
            "client_version": self.client_agent or "meshcore-dev/meshcore-ha:unknown",
        }
        payload.update(self._status_meta)
        if self._device_stats:
            payload["stats"] = dict(self._device_stats)
        return payload

    def _update_status_cache_from_event(self, event_type: str, payload: Any) -> None:
        """Cache identity/metrics fields from live events for status payload parity."""
        if not isinstance(payload, dict):
            return
        et = (event_type or "").upper()

        if "DEVICE_INFO" in et:
            model = str(payload.get("model", "") or "").strip()
            firmware = str(payload.get("ver", "") or payload.get("fw_build", "") or "").strip()
            if model:
                self._status_meta["model"] = model
            if firmware:
                self._status_meta["firmware_version"] = firmware

        if "SELF_INFO" in et:
            freq = payload.get("radio_freq")
            bw = payload.get("radio_bw")
            sf = payload.get("radio_sf")
            cr = payload.get("radio_cr")
            if all(v is not None for v in (freq, bw, sf, cr)):
                # Keep radio format aligned with meshcore-packet-capture for LetsMesh parsing.
                self._status_meta["radio"] = f"{freq},{bw},{sf},{cr}"

        if "BATTERY" in et:
            level = payload.get("level")
            try:
                battery_mv = int(level)
                if 1000 <= battery_mv <= 6000:
                    self._device_stats["battery_mv"] = battery_mv
            except (TypeError, ValueError):
                pass

    @staticmethod
    def _parse_stats_payload(payload: Any) -> dict[str, Any]:
        """Normalize stats command payloads to dict."""
        if isinstance(payload, dict):
            return payload
        if isinstance(payload, (bytes, bytearray)):
            payload = payload.decode("utf-8", errors="ignore").strip()
        if isinstance(payload, str):
            text = payload.strip()
            if not text:
                return {}
            if "-> " in text:
                text = text.split("-> ", 1)[1].strip()
            text = text.splitlines()[0].strip()
            try:
                parsed = json.loads(text)
                return parsed if isinstance(parsed, dict) else {}
            except Exception:
                return {}
        return {}

    async def _async_call_command_variants(self, method_names: list[str]) -> dict[str, Any]:
        """Try method-name variants and return first dict payload."""
        if self.api is None:
            return {}
        for name in method_names:
            if self.api.command_parameters(name) is None:
                continue
            try:
                result = await self.api.exchange(name)
                payload = getattr(result, "payload", result)
                parsed = self._parse_stats_payload(payload)
                if parsed:
                    return parsed
            except TypeError:
                continue
            except Exception as ex:
                self.logger.debug("Stats command %s failed: %s", name, ex)
        return {}

    async def _async_prime_status_metadata(self) -> None:
        """Prime model/firmware/radio metadata before first retained online status publish."""
        if self.api is None:
            return

        # Seed from connect-time SELF_INFO cached in API.
        cached_self_info = {}
        try:
            cached_self_info = getattr(self.api, "self_info", {}) or {}
        except Exception:
            cached_self_info = {}
        if isinstance(cached_self_info, dict) and cached_self_info:
            self._update_status_cache_from_event("self_info", cached_self_info)

        # Query device info immediately so model/firmware are available on first status publish.
        for method_name in ["send_device_query", "device_query", "get_device_info"]:
            if self.api.command_parameters(method_name) is None:
                continue
            try:
                result = await self.api.exchange(method_name, deadline=5)
                payload = getattr(result, "payload", result)
                if isinstance(payload, dict) and payload:
                    self._update_status_cache_from_event("device_info", payload)
                    return
            except Exception as ex:
                self.logger.debug("Device-info prime command %s failed: %s", method_name, ex)

    async def _async_refresh_device_stats(self) -> None:
        """Refresh repeater/observer stats for LetsMesh metrics compatibility."""
        stats: dict[str, Any] = {
            "uptime_secs": int(max(0, time.time() - self._startup_timestamp))
        }
        if self._device_stats.get("battery_mv") is not None:
            stats["battery_mv"] = self._device_stats["battery_mv"]

        if self.api is None:
            self._device_stats.update(stats)
            return

        core = await self._async_call_command_variants(
            ["stats_core", "get_stats_core", "send_stats_core", "statscore"],
        )
        radio = await self._async_call_command_variants(
            ["stats_radio", "get_stats_radio", "send_stats_radio", "statsradio"],
        )
        packets = await self._async_call_command_variants(
            ["stats_packets", "get_stats_packets", "send_stats_packets", "statspackets"],
        )

        if "battery_mv" in core:
            stats["battery_mv"] = core["battery_mv"]
        if "uptime_secs" in core:
            stats["uptime_secs"] = core["uptime_secs"]
        if "errors" in core:
            stats["debug_flags"] = core["errors"]
        if "debug_flags" in core:
            stats["debug_flags"] = core["debug_flags"]
        if "queue_len" in core:
            stats["queue_len"] = core["queue_len"]

        if "noise_floor" in radio:
            stats["noise_floor"] = radio["noise_floor"]
        if "tx_air_secs" in radio:
            stats["tx_air_secs"] = radio["tx_air_secs"]
        if "rx_air_secs" in radio:
            stats["rx_air_secs"] = radio["rx_air_secs"]

        if "recv_errors" in packets:
            stats["recv_errors"] = packets["recv_errors"]

        self._device_stats = stats

    async def _async_status_refresh_loop(self) -> None:
        """Periodic status refresh so metrics stay current for observer dashboards."""
        while self._clients:
            try:
                if any(info.get("connected") for info in self._clients):
                    await self._async_refresh_device_stats()
                    await self._async_publish_online_status_update()
                await asyncio.sleep(self._status_refresh_interval_seconds)
            except asyncio.CancelledError:
                raise
            except Exception as ex:
                self.logger.debug("Status refresh loop error: %s", ex)
                await asyncio.sleep(30)

    def _build_raw_event_payload(self, event_type: str, payload: Any) -> dict[str, Any]:
        """Build raw event payload for non-normalized broker mode."""
        return {
            "timestamp": datetime.now(UTC).isoformat(),
            "origin": self.node_name,
            "origin_id": self.public_key or "DEVICE",
            "source": "meshcore-ha",
            "event_type": (event_type or "").upper(),
            "payload": payload,
        }

    async def _maybe_update_node_name(self, event_type: str, payload: Any) -> None:
        """Refresh origin node name from live SELF_INFO events and sync status payload."""
        if not isinstance(payload, dict):
            return
        if "SELF_INFO" not in (event_type or "").upper():
            return
        name = str(payload.get("name", "") or "").strip()
        if not name or name == self.node_name:
            return
        self.node_name = name
        self.logger.info("Updated MQTT origin name from SELF_INFO: %s", self.node_name)
        await self._async_publish_online_status_update()

    async def _async_publish_online_status_update(self) -> None:
        """Republish retained online status so broker/UI picks up latest origin name."""
        if not self._clients:
            return
        for info in self._clients:
            if not info.get("connected"):
                continue
            broker: BrokerConfig = info["broker"]
            client = info["client"]
            await self.hass.async_add_executor_job(
                self._publish_status_for_client, client, broker, "online"
            )

    def queue_raw_event(self, event_type: str, payload: Any) -> bool:
        """Accept one event for publication; False when nothing would publish.

        A no-op when no broker is up, so the event forwarder can skip the task
        and the executor hop entirely instead of scheduling work that ends in
        an early return.
        """
        if not any(info.get("connected") for info in self._clients):
            return False
        if len(self._publish_queue) >= PUBLISH_QUEUE_MAX:
            if not self._drop_oldest_droppable():
                self.logger.debug("MQTT publish queue full; dropping %s", event_type)
                return False
        self._publish_queue.append((event_type, payload))
        self._publish_wakeup.set()
        return True

    def _drop_oldest_droppable(self) -> bool:
        """Drop the oldest packet-log entry; True when one was found.

        Everything else in the queue is a message, an advert or a status
        change a listener is waiting for, so a full queue sheds the flood
        rather than the meaning.
        """
        for index, (event_type, _payload) in enumerate(self._publish_queue):
            if PUBLISH_QUEUE_DROPPABLE in (event_type or "").upper():
                del self._publish_queue[index]
                self._dropped_events += 1
                if self._dropped_events % 100 == 1:
                    self.logger.warning(
                        "MQTT publish queue saturated; dropped %d packet-log events",
                        self._dropped_events,
                    )
                return True
        return False

    async def _async_publish_loop(self) -> None:
        """Drain the publish queue on one task, one executor hop per event."""
        while True:
            if not self._publish_queue:
                self._publish_wakeup.clear()
                await self._publish_wakeup.wait()
                continue
            event_type, payload = self._publish_queue.popleft()
            try:
                await self.async_publish_raw_event(event_type, payload)
            except asyncio.CancelledError:
                raise
            except Exception as ex:
                self.logger.error("Error publishing %s to MQTT: %s", event_type, ex)

    async def async_publish_raw_event(self, event_type: str, payload: Any) -> None:
        """Publish one event without blocking the HA event loop callback path."""
        self._update_status_cache_from_event(event_type, payload)
        await self._maybe_update_node_name(event_type, payload)
        await self.hass.async_add_executor_job(self.publish_raw_event, event_type, payload)

    def publish_raw_event(self, event_type: str, payload: Any) -> None:
        """Publish one event to all connected brokers with per-broker payload mode."""
        if not self._clients:
            return

        packet_checked = False
        packet_skip = False
        packet_payload: str | None = None
        raw_payload: str | None = None

        for info in self._clients:
            if not info.get("connected"):
                continue
            broker: BrokerConfig = info["broker"]
            client = info["client"]
            if not broker.topic_packets:
                continue

            payload_to_publish: str | None = None
            mode = broker.payload_mode if broker.payload_mode in {"packet", "raw"} else "packet"
            if mode == "raw":
                if raw_payload is None:
                    raw_payload = json.dumps(self._build_raw_event_payload(event_type, payload))
                payload_to_publish = raw_payload
            else:
                if not packet_checked:
                    packet_checked = True
                    normalized_packet = self._normalize_packet_event(event_type, payload)
                    if normalized_packet is None or self._is_duplicate_packet(normalized_packet):
                        packet_skip = True
                    else:
                        packet_payload = json.dumps(normalized_packet)
                if packet_skip or packet_payload is None:
                    continue
                payload_to_publish = packet_payload

            try:
                result = client.publish(
                    broker.topic_packets,
                    payload_to_publish,
                    qos=broker.qos,
                    retain=False,
                )
                if result.rc != mqtt.MQTT_ERR_SUCCESS:
                    self.logger.error("[%s] Event publish failed: rc=%s", broker.name, result.rc)
                else:
                    self.logger.debug(
                        "[%s] Event published mode=%s topic=%s event=%s",
                        broker.name,
                        mode,
                        broker.topic_packets,
                        event_type,
                    )
            except Exception as ex:
                self.logger.error("[%s] Event publish error: %s", broker.name, ex)

    def _is_duplicate_packet(self, packet: dict[str, Any]) -> bool:
        """Avoid duplicate publishes from callback double-fires."""
        now = time.time()
        cutoff = now - self._packet_dedupe_ttl_seconds
        stale_keys = [key for key, ts in self._recent_packet_signatures.items() if ts < cutoff]
        for key in stale_keys:
            self._recent_packet_signatures.pop(key, None)

        signature = "|".join(
            [
                str(packet.get("hash", "")),
                str(packet.get("raw", "")),
                str(packet.get("route", "")),
                str(packet.get("packet_type", "")),
                str(packet.get("SNR", "")),
                str(packet.get("RSSI", "")),
            ]
        )
        if signature in self._recent_packet_signatures:
            self.logger.debug("Skipping duplicate packet publish signature=%s", signature[:32])
            return True
        self._recent_packet_signatures[signature] = now
        return False

    def _normalize_packet_event(self, event_type: str, payload: Any) -> dict[str, Any] | None:
        """Normalize RX/RF log events to legacy packet schema used by uploader tools."""
        if not isinstance(payload, dict):
            return None

        et = (event_type or "").upper().removeprefix("EVENTTYPE.")
        if et not in {"RX_LOG_DATA", "RF_LOG", "RF_LOG_DATA", "RAW_LOG", "RAW_LOG_DATA"}:
            return None

        now = datetime.now(UTC)
        payload_hex = str(payload.get("payload") or "").strip()
        raw_hex_fallback = str(payload.get("raw_hex") or "").strip()
        # Match packet-capture behavior: prefer payload, fallback to raw_hex without first 2 bytes.
        raw_hex = payload_hex or (raw_hex_fallback[4:] if len(raw_hex_fallback) > 4 else raw_hex_fallback)
        if not raw_hex:
            return None
        parsed = payload.get("parsed") if isinstance(payload.get("parsed"), dict) else {}
        decrypted = payload.get("decrypted") if isinstance(payload.get("decrypted"), dict) else {}

        payload_len_total = len(raw_hex) // 2 if raw_hex else _as_int(payload.get("payload_length"), 0)

        path_len = _as_int(parsed.get("path_len"), 0) if parsed else 0
        payload_len = payload_len_total
        if payload_len_total > 0:
            # Legacy packet schema reports payload_len without header/path bytes.
            payload_len = max(0, payload_len_total - (2 + max(0, path_len)))

        packet_type = ""
        route = "U"
        route_type = None
        hash_value = str(payload.get("hash") or "").strip().upper()
        if raw_hex:
            try:
                packet_bytes = bytes.fromhex(raw_hex)
                header = packet_bytes[0]
                payload_type_value = (header >> 2) & 0x0F
                route_type = header & 0x03
                packet_type = str(payload_type_value)

                route_map = {
                    0x00: "F",  # TRANSPORT_FLOOD
                    0x01: "F",  # FLOOD
                    0x02: "D",  # DIRECT
                    0x03: "D",  # TRANSPORT_DIRECT
                }
                route = route_map.get(route_type, "U")

                # Match meshcore-packet-capture hash logic from packet.cpp.
                if not hash_value:
                    has_transport = route_type in (0x00, 0x03)
                    offset = 1 + (4 if has_transport else 0)
                    raw_path_byte = packet_bytes[offset] if len(packet_bytes) > offset else 0
                    path_hash_size = ((raw_path_byte & 0xC0) >> 6) + 1
                    hop_count = raw_path_byte & 0x3F

                    payload_start = offset + 1 + (hop_count * path_hash_size)
                    payload_data = packet_bytes[payload_start:] if len(packet_bytes) > payload_start else b""

                    hash_obj = hashlib.sha256()
                    hash_obj.update(bytes([payload_type_value]))
                    if payload_type_value == 9:  # TRACE
                        hash_obj.update(hop_count.to_bytes(2, byteorder="little"))
                    hash_obj.update(payload_data)
                    hash_value = hash_obj.hexdigest()[:16].upper()
            except Exception:
                if not hash_value:
                    hash_value = "0000000000000000"

        if not packet_type and decrypted:
            packet_type = str(decrypted.get("payload_type", ""))
        if not packet_type and parsed:
            packet_type = str(parsed.get("payload_type", ""))
        if route == "U":
            route = str(payload.get("route") or "").strip().upper() or "F"

        packet = {
            "timestamp": now.isoformat(),
            "origin": self.node_name,
            "origin_id": self.public_key or "DEVICE",
            "type": "PACKET",
            "direction": "rx",
            "time": now.strftime("%H:%M:%S"),
            "date": f"{now.day}/{now.month}/{now.year}",
            "len": str(payload_len_total),
            "packet_type": packet_type,
            "route": route,
            "payload_len": str(payload_len),
            "raw": raw_hex,
            "SNR": str(payload.get("snr", "")),
            "RSSI": str(payload.get("rssi", "")),
            "hash": hash_value,
        }
        # A companion's RX log has neither field. Leave them out rather than
        # publish a made-up value, which analyzers read as a perfect reception.
        for field in ("score", "duration"):
            if payload.get(field) is not None:
                packet[field] = str(payload[field])

        path = str(parsed.get("path", "")).strip().upper() if parsed else ""
        if path and route == "D":
            packet["path"] = path

        return packet

    async def async_stop(self) -> None:
        """Stop all MQTT clients after publishing offline status."""
        self._stopped = True
        for attribute in ("_status_refresh_task", "_publish_task"):
            task = getattr(self, attribute)
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            setattr(self, attribute, None)
        self._publish_queue.clear()
        if not self._clients:
            return
        for info in self._clients:
            broker: BrokerConfig = info["broker"]
            client = info["client"]
            was_connected = bool(info.get("connected"))
            info["connected"] = False
            self._notify_connection_state(broker.number, False)
            if was_connected:
                self._publish_status_for_client(client, broker, "offline")
            try:
                client.loop_stop()
            except Exception:
                pass
            try:
                client.disconnect()
            except Exception:
                pass
        self._clients = []
