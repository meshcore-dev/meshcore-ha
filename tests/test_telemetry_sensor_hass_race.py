"""Telemetry bursts must not write state before Home Assistant adds the entity.

A newly discovered telemetry sensor is registered with ``async_add_entities``
while the manager already holds it in ``discovered_sensors``. A second
telemetry event can arrive before the platform has attached ``hass`` to the
entity. Updating that entity with ``update_state=True`` then called
``async_write_ha_state()`` on an unadded entity, raising ``RuntimeError``
(``Attribute hass is None``) and leaving the sensor broken until a reload.

The race is reproduced with the real ``TelemetrySensorManager`` and sensors:
the callback defers adding the entity, a burst updates the sensor, and only
then is ``hass`` attached.
"""

import importlib.util
import os
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

_MESHCORE_DIR = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), "custom_components", "meshcore"
)


def _stub_module(name):
    module = sys.modules.get(name)
    if not isinstance(module, ModuleType):
        module = ModuleType(name)
        sys.modules[name] = module
    return module


# conftest stubs some of these as MagicMocks; install the minimal real shapes
# telemetry_sensor.py subclasses and constructs before loading it.
_lpp = _stub_module("meshcore.lpp_json_encoder")
_lpp.my_lpp_types = {
    103: ("temperature", []),
    116: ("voltage", []),
}
_stub_module("homeassistant.helpers.entity_platform").AddEntitiesCallback = object


class _Entity:
    """Minimal Entity double with Home Assistant's pre-add write guard."""

    hass = None

    def __init__(self, coordinator=None):
        self.coordinator = coordinator
        self.write_calls = 0
        self._remove_callbacks = []

    def async_on_remove(self, callback):
        self._remove_callbacks.append(callback)

    @property
    def name(self):
        return self._attr_name

    def async_write_ha_state(self):
        if self.hass is None:
            raise RuntimeError(f"Attribute hass is None for {self}")
        self.write_calls += 1


class _CoordinatorEntity(_Entity):
    pass


class _SensorEntity(_Entity):
    pass


class _SensorEntityDescription:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


_ha_sensor = _stub_module("homeassistant.components.sensor")
_ha_sensor.SensorEntity = _SensorEntity
_ha_sensor.SensorEntityDescription = _SensorEntityDescription
_ha_sensor.SensorDeviceClass = MagicMock()
_ha_sensor.SensorStateClass = MagicMock()
sys.modules["homeassistant.helpers.update_coordinator"].CoordinatorEntity = _CoordinatorEntity

_utils = sys.modules["custom_components.meshcore.utils"]
_utils.build_device_id = lambda entry_id, pubkey, node_type: f"{node_type}:{pubkey[:12]}"
_utils.build_device_name = lambda name, pubkey, node_type: name
_utils.calculate_battery_percentage = lambda mv: 50
_utils.extract_pubkey_hex = lambda contact: contact.get("public_key", "")
_utils.format_entity_id = lambda domain, device, key, suffix="": (
    f"{domain}.{device}_{key}_{suffix}".strip("_")
)
_utils.get_device_model = lambda node_type: node_type
_utils.sanitize_name = lambda name: str(name).lower().replace(" ", "_")
_utils.telemetry_pubkey_prefix = lambda event: event.payload.get("pubkey_prefix")
_utils.via_companion = lambda hass, entry_id: {}

_const = sys.modules["custom_components.meshcore.const"]
_const.DOMAIN = "meshcore"
_const.SENSOR_AVAILABILITY_TIMEOUT_MULTIPLIER = 3

_spec = importlib.util.spec_from_file_location(
    "custom_components.meshcore.telemetry_sensor",
    os.path.join(_MESHCORE_DIR, "telemetry_sensor.py"),
)
_module = importlib.util.module_from_spec(_spec)
_module.__package__ = "custom_components.meshcore"
_spec.loader.exec_module(_module)

PREFIX = "a1b2c3d4e5f6"


def _coordinator(node_type):
    coordinator = MagicMock()
    coordinator.config_entry.entry_id = "entry"
    coordinator.hass = MagicMock()
    coordinator.pubkey = ""
    coordinator.name = "Hub"
    coordinator.data = {"contacts": []}
    if node_type == "client":
        coordinator.settings.repeater_records = []
        coordinator.settings.client_records = [{"pubkey_prefix": PREFIX, "name": "Field Node"}]
    else:
        coordinator.settings.repeater_records = []
        coordinator.settings.client_records = []
    coordinator.get_device_update_interval.return_value = 60
    return coordinator


def _event(lpp):
    return SimpleNamespace(payload={"pubkey_prefix": PREFIX, "lpp": lpp})


async def test_burst_before_platform_add_does_not_write_state():
    added = []
    manager = _module.TelemetrySensorManager(_coordinator("repeater"), added.extend)

    await manager._handle_telemetry_event(_event([{"channel": 1, "type": 103, "value": 21.5}]))
    assert len(added) == 1
    sensor = added[0]
    assert sensor.hass is None

    # Second frame arrives before Home Assistant has attached hass.
    await manager._handle_telemetry_event(_event([{"channel": 1, "type": 103, "value": 22.0}]))
    assert sensor.native_value == 22.0
    assert sensor.write_calls == 0

    # Once added, later frames write state normally.
    sensor.hass = MagicMock()
    await manager._handle_telemetry_event(_event([{"channel": 1, "type": 103, "value": 22.5}]))
    assert sensor.native_value == 22.5
    assert sensor.write_calls == 1


async def test_battery_percentage_sensor_has_the_same_guard():
    added = []
    manager = _module.TelemetrySensorManager(_coordinator("client"), added.extend)

    await manager._handle_telemetry_event(_event([{"channel": 1, "type": "voltage", "value": 3.9}]))
    battery = next(
        sensor for sensor in added if isinstance(sensor, _module.MeshCoreBatteryPercentageSensor)
    )
    assert battery.hass is None

    await manager._handle_telemetry_event(_event([{"channel": 1, "type": "voltage", "value": 3.8}]))
    assert battery.write_calls == 0

    battery.hass = MagicMock()
    await manager._handle_telemetry_event(_event([{"channel": 1, "type": "voltage", "value": 3.7}]))
    assert battery.write_calls == 1
