"""Integration-tier tests for the position attributes of the contact sensor.

One entity with an out-of-range ``latitude`` or ``longitude`` makes the Home
Assistant map card raise "Invalid LngLat latitude value" and draw nothing, so
the contact sensor must not expose such a position.
"""
from unittest.mock import MagicMock

import pytest
from homeassistant.core import HomeAssistant

from custom_components.meshcore.binary_sensor import (
    MeshCoreContactDiagnosticBinarySensor,
)

FULL_PK = "a1" * 32


def _attributes(**position) -> dict:
    contact = {"adv_name": "peer", "public_key": FULL_PK, "last_advert": 1754600000, **position}
    coordinator = MagicMock()
    coordinator.get_contact_by_prefix.return_value = contact
    coordinator.get_advert_path_data.return_value = {}
    return MeshCoreContactDiagnosticBinarySensor(coordinator, "peer", FULL_PK, "uid").extra_state_attributes


@pytest.mark.parametrize(
    ("lat", "lon"),
    [(52.04, -0.14), (90, 180), (-90, -180)],
)
async def test_valid_position_is_exposed(hass: HomeAssistant, lat, lon):
    attributes = _attributes(adv_lat=lat, adv_lon=lon)
    assert attributes["latitude"] == lat
    assert attributes["longitude"] == lon


@pytest.mark.parametrize(
    ("lat", "lon"),
    [
        (2147.483647, 0.578559),  # int32 max, as advertised by a real repeater
        (-90.000001, 0.5),
        (52.04, 180.000001),
        (52.04, -2147.483648),
        (float("nan"), 0.5),
        ("bad", 0.5),
    ],
)
async def test_invalid_position_is_not_exposed(hass: HomeAssistant, lat, lon):
    attributes = _attributes(adv_lat=lat, adv_lon=lon)
    assert "latitude" not in attributes
    assert "longitude" not in attributes
    # The advertised values stay available for diagnosis
    assert attributes["adv_lat"] is lat
    assert attributes["adv_lon"] is lon


async def test_zero_and_missing_coordinates_are_not_exposed(hass: HomeAssistant):
    for attributes in (_attributes(adv_lat=0.0, adv_lon=0.0), _attributes()):
        assert "latitude" not in attributes
        assert "longitude" not in attributes
