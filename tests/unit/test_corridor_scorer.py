"""Unit tests for Great Circle & Corridor Scorer with Null Island filter (TASK-4.3)."""

import pytest

from app.services.corridor_scorer import (
    bearing_difference_deg,
    haversine_nm,
    initial_bearing_deg,
    is_null_island,
    score_corridor,
)

# Real-world reference airports
OTHH = (25.2731, 51.6081)  # Doha Hamad Intl
EGLL = (51.4700, -0.4543)  # London Heathrow


class TestNullIslandFilter:
    """Tests for is_null_island()."""

    @pytest.mark.parametrize(
        ("lat", "lon", "expected"),
        [
            (0.0, 0.0, True),
            (0.0009, -0.0009, True),
            (-0.0005, 0.0005, True),
            (0.001, 0.0, False),
            (0.0, -0.001, False),
            (25.2731, 51.6081, False),
        ],
    )
    def test_is_null_island(self, lat: float, lon: float, expected: bool) -> None:
        assert is_null_island(lat, lon) is expected


class TestHaversineAndBearing:
    """Tests for Haversine NM distance and bearing calculations."""

    def test_haversine_zero_distance(self) -> None:
        assert haversine_nm(25.2731, 51.6081, 25.2731, 51.6081) == 0.0

    def test_haversine_othh_to_egll_accuracy(self) -> None:
        # OTHH -> EGLL great-circle distance is ~2825-2835 NM
        dist = haversine_nm(OTHH[0], OTHH[1], EGLL[0], EGLL[1])
        assert 2815.0 <= dist <= 2845.0

    @pytest.mark.parametrize(
        ("lat1", "lon1", "lat2", "lon2"),
        [
            (0.0, 0.0, EGLL[0], EGLL[1]),
            (OTHH[0], OTHH[1], 0.0, 0.0),
            (0.0005, -0.0005, EGLL[0], EGLL[1]),
            (OTHH[0], OTHH[1], -0.0009, 0.0009),
        ],
    )
    def test_haversine_rejects_null_island(
        self, lat1: float, lon1: float, lat2: float, lon2: float
    ) -> None:
        with pytest.raises(ValueError, match="Null Island"):
            haversine_nm(lat1, lon1, lat2, lon2)

    def test_initial_bearing_cardinal_directions(self) -> None:
        # Due North
        assert initial_bearing_deg(0.0, 0.0, 10.0, 0.0) == pytest.approx(0.0, abs=0.01)
        # Due East along equator
        assert initial_bearing_deg(0.0, 0.0, 0.0, 10.0) == pytest.approx(90.0, abs=0.01)
        # Due South
        assert initial_bearing_deg(10.0, 0.0, 0.0, 0.0) == pytest.approx(180.0, abs=0.01)
        # Due West along equator
        assert initial_bearing_deg(0.0, 10.0, 0.0, 0.0) == pytest.approx(270.0, abs=0.01)

    @pytest.mark.parametrize(
        ("b1", "b2", "expected"),
        [
            (0.0, 0.0, 0.0),
            (350.0, 10.0, 20.0),
            (10.0, 350.0, 20.0),
            (90.0, 270.0, 180.0),
            (135.0, 180.0, 45.0),
        ],
    )
    def test_bearing_difference_wraparound(self, b1: float, b2: float, expected: float) -> None:
        assert bearing_difference_deg(b1, b2) == pytest.approx(expected, abs=1e-6)


class TestScoreCorridor:
    """Tests for route corridor excess scoring and Null Island rejection."""

    def test_null_island_flight_returns_zero(self) -> None:
        assert score_corridor(0.0, 0.0, OTHH[0], OTHH[1], EGLL[0], EGLL[1], heading=315.0) == 0.0

    def test_null_island_origin_or_dest_returns_zero(self) -> None:
        assert score_corridor(40.0, 25.0, 0.0002, -0.0002, EGLL[0], EGLL[1]) == 0.0
        assert score_corridor(40.0, 25.0, OTHH[0], OTHH[1], 0.0, 0.0) == 0.0

    def test_aligned_flight_receives_200_bonus(self) -> None:
        # Midpoint along OTHH -> EGLL (~41.0N, 29.0E near Istanbul)
        score = score_corridor(41.0, 29.0, OTHH[0], OTHH[1], EGLL[0], EGLL[1])
        assert score == 200.0

    def test_aligned_flight_with_aligned_heading_receives_300(self) -> None:
        dest_bearing = initial_bearing_deg(41.0, 29.0, EGLL[0], EGLL[1])
        score = score_corridor(
            41.0,
            29.0,
            OTHH[0],
            OTHH[1],
            EGLL[0],
            EGLL[1],
            heading=dest_bearing,
        )
        assert score == 300.0

    def test_aligned_flight_with_misaligned_heading_receives_200(self) -> None:
        dest_bearing = initial_bearing_deg(41.0, 29.0, EGLL[0], EGLL[1])
        opposite_heading = (dest_bearing + 180.0) % 360.0
        score = score_corridor(
            41.0,
            29.0,
            OTHH[0],
            OTHH[1],
            EGLL[0],
            EGLL[1],
            heading=opposite_heading,
        )
        assert score == 200.0

    def test_reasonable_corridor_receives_100_bonus(self) -> None:
        # Equator route: (0, 1) -> (0, 20) is ~1140 NM.
        # Detour to (4.8, 10.5) gives ~12% excess (>8%, <=15%).
        score = score_corridor(4.8, 10.5, 0.0, 1.0, 0.0, 20.0)
        assert score == 100.0

    def test_severe_off_corridor_receives_minus_250_penalty(self) -> None:
        # OTHH -> EGLL, but aircraft is in Sydney (-33.9, 151.2) -> well over 500 NM off
        score = score_corridor(-33.9, 151.2, OTHH[0], OTHH[1], EGLL[0], EGLL[1])
        assert score == -250.0
