"""Great Circle math, route corridor excess scoring, and Null Island filter (TASK-4.3)."""

import math

EARTH_RADIUS_NM: float = 3440.065
NULL_ISLAND_EPSILON: float = 0.001

CORRIDOR_ALIGNED_RATIO: float = 0.08
CORRIDOR_REASONABLE_RATIO: float = 0.15
CORRIDOR_SEVERE_EXCESS_NM: float = 500.0
HEADING_ALIGNMENT_TOLERANCE_DEG: float = 45.0

CORRIDOR_ALIGNED_BONUS: float = 200.0
CORRIDOR_REASONABLE_BONUS: float = 100.0
CORRIDOR_SEVERE_PENALTY: float = -250.0
HEADING_ALIGNMENT_BONUS: float = 100.0


def is_null_island(lat: float, lon: float) -> bool:
    """Return True if coordinates fall within +/-0.001 deg of Null Island (0.0, 0.0)."""
    return abs(lat) < NULL_ISLAND_EPSILON and abs(lon) < NULL_ISLAND_EPSILON


def haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate the Great Circle distance in nautical miles between two coordinates.

    Raises:
        ValueError: If either coordinate pair falls within Null Island (+/-0.001 deg of 0.0, 0.0).
    """
    if is_null_island(lat1, lon1) or is_null_island(lat2, lon2):
        raise ValueError("Null Island coordinates are rejected in Great Circle distance calculations.")

    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)

    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    a = min(1.0, max(0.0, a))
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return EARTH_RADIUS_NM * c


def initial_bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate the initial Great Circle bearing in degrees [0, 360) from point 1 to point 2."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dlambda = math.radians(lon2 - lon1)

    y = math.sin(dlambda) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlambda)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def bearing_difference_deg(bearing1: float, bearing2: float) -> float:
    """Return the shortest angular difference in degrees [0, 180] between two bearings."""
    diff = abs((bearing1 - bearing2) % 360.0)
    return 360.0 - diff if diff > 180.0 else diff


def score_corridor(
    flight_lat: float,
    flight_lon: float,
    origin_lat: float,
    origin_lon: float,
    dest_lat: float,
    dest_lon: float,
    *,
    heading: float | None = None,
) -> float:
    """Score a flight's alignment with a scheduled origin -> destination route corridor.

    Rejects Null Island coordinates immediately with a 0.0 score.
    """
    if (
        is_null_island(flight_lat, flight_lon)
        or is_null_island(origin_lat, origin_lon)
        or is_null_island(dest_lat, dest_lon)
    ):
        return 0.0

    route_dist = haversine_nm(origin_lat, origin_lon, dest_lat, dest_lon)
    leg1 = haversine_nm(origin_lat, origin_lon, flight_lat, flight_lon)
    leg2 = haversine_nm(flight_lat, flight_lon, dest_lat, dest_lon)
    excess_nm = max(0.0, (leg1 + leg2) - route_dist)

    score = 0.0
    if route_dist >= 1.0:
        excess_ratio = excess_nm / route_dist
        if excess_ratio <= CORRIDOR_ALIGNED_RATIO:
            score += CORRIDOR_ALIGNED_BONUS
        elif excess_ratio <= CORRIDOR_REASONABLE_RATIO:
            score += CORRIDOR_REASONABLE_BONUS
        elif excess_nm > CORRIDOR_SEVERE_EXCESS_NM:
            score += CORRIDOR_SEVERE_PENALTY
    elif excess_nm > CORRIDOR_SEVERE_EXCESS_NM:
        score += CORRIDOR_SEVERE_PENALTY

    if heading is not None:
        dest_bearing = initial_bearing_deg(flight_lat, flight_lon, dest_lat, dest_lon)
        if bearing_difference_deg(heading, dest_bearing) <= HEADING_ALIGNMENT_TOLERANCE_DEG:
            score += HEADING_ALIGNMENT_BONUS

    return score
