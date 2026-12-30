"""Unit tests for the packaged airport coordinates."""

import re

import pytest

from app.models.fleet import AircraftTelemetry
from app.services.airports import load_airport_coords
from app.services.fleet_fusion import _find_nearest_airport_icao


def _at(latitude: float, longitude: float) -> AircraftTelemetry:
    return AircraftTelemetry(
        latitude=latitude, longitude=longitude, altitude=0.0, ground_speed=0.0, heading=0.0
    )


def test_airports_are_loaded_once_with_valid_coordinates() -> None:
    coords = load_airport_coords()
    assert load_airport_coords() is coords
    assert len(coords) > 4000
    assert coords["OTHH"] == pytest.approx((25.2731, 51.6081), abs=0.01)
    for icao, (latitude, longitude) in coords.items():
        assert re.fullmatch(r"[A-Z]{4}", icao)
        assert -90 <= latitude <= 90
        assert -180 <= longitude <= 180


@pytest.mark.parametrize(
    ("latitude", "longitude", "expected"),
    [
        (25.2650, 51.6100, "OTHH"),
        # Doha's old airport is 3 NM away and must not be mixed up with Hamad.
        (25.2611, 51.5651, "OTBD"),
        (51.4706, -0.4619, "EGLL"),
        # The middle of the Atlantic.
        (40.0, -40.0, None),
    ],
)
def test_nearest_airport(latitude: float, longitude: float, expected: str | None) -> None:
    assert _find_nearest_airport_icao(_at(latitude, longitude), load_airport_coords()) == expected
