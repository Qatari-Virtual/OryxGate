"""Live fleet state fusion engine (TASK-4.4 - TASK-4.6)."""

import asyncio
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from app.models.fleet import (
    AircraftState,
    AircraftTelemetry,
    LiveAircraftState,
    LiveFleetSnapshot,
    MultiplayerMetadata,
    PilotMetadata,
    ScheduleMetadata,
)
from app.models.oauth import normalize_utc_datetime
from app.services.callsign_normalizer import clean_callsign_tokens
from app.services.corridor_scorer import haversine_nm, is_null_island, score_corridor

RouteFetcher = Callable[[str, str], Awaitable[Sequence[Mapping[str, Any]]]]
BREADCRUMB_CONCURRENCY_LIMIT: int = 2
# A track with a point this recent is still being flown (AP+).
STILL_FLYING_WINDOW = timedelta(minutes=5)
# At or below this ground speed an aircraft is standing still.
_STANDSTILL_KNOTS: float = 1.0
NEAREST_AIRPORT_MAX_NM: float = 25.0

_V3_PERSISTENCE_STATE_MAP: dict[str, str] = {
    "0": "Unknown",
    "UNKNOWN": "Unknown",
    "1": "OnGround",
    "ONGROUND": "OnGround",
    "ON_GROUND": "OnGround",
    "PARKED": "OnGround",
    "2": "InFlight",
    "INFLIGHT": "InFlight",
    "IN_FLIGHT": "InFlight",
    "3": "Cancelled",
    "CANCELLED": "Cancelled",
    "4": "Stopped",
    "STOPPED": "Stopped",
    "5": "Maintenance",
    "MAINTENANCE": "Maintenance",
}

# Pass 2 heuristic scoring weights (docs/fleet-fusion-engine.md Section 3)
SCORE_BASE_PILOT_MATCH: float = 20.0
SCORE_MODEL_LIVERY_MATCH: float = 150.0
SCORE_MODEL_LIVERY_MISMATCH: float = -150.0
SCORE_AIRBORNE_PHASE_MATCH: float = 100.0
SCORE_GROUND_PHASE_CONTRADICTION: float = -150.0
SCORE_SCHEDULE_IN_FLIGHT: float = 100.0
SCORE_SCHEDULE_CALLSIGN_TOKEN: float = 200.0


@dataclass(slots=True, frozen=True)
class _IndexedCandidate:
    """Pre-tokenized multiplayer flight candidate for fast association."""

    flight_id: str
    pilot_id: str | None
    tokens: set[str]
    raw: dict[str, Any]


def _extract_id(record: Mapping[str, Any], *keys: str) -> str:
    """Return the first non-empty string value for the given keys, or empty string."""
    for key in keys:
        val = record.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def _extract_optional_str(record: Mapping[str, Any], *keys: str) -> str | None:
    """Return the first non-empty string value for the given keys, or None."""
    val = _extract_id(record, *keys)
    return val or None


def _extract_float(record: Mapping[str, Any], *keys: str) -> float | None:
    """Return the first numeric value for the given keys as float, or None."""
    for key in keys:
        val = record.get(key)
        if val is not None and not isinstance(val, bool):
            try:
                return float(val)
            except (TypeError, ValueError):
                continue
    return None


def _extract_bool(record: Mapping[str, Any], *keys: str) -> bool | None:
    """Return the first explicit boolean value for the given keys, or None."""
    for key in keys:
        if key in record and record[key] is not None:
            return bool(record[key])
    return None


def _collect_crew_ids(
    aircraft: Mapping[str, Any],
    schedules: Sequence[Mapping[str, Any]],
) -> set[str]:
    """Collect assigned pilot/crew user IDs from an aircraft and its schedules."""
    crew_ids: set[str] = set()

    for key in ("pilotId", "userId", "lastPilotId", "pilot_id", "user_id", "last_pilot_id"):
        if val := _extract_optional_str(aircraft, key):
            crew_ids.add(val)

    for list_key in ("crew", "assignedCrew", "pilotIds", "assignedPilotIds"):
        raw_crew = aircraft.get(list_key)
        if isinstance(raw_crew, Iterable) and not isinstance(raw_crew, str | bytes):
            for entry in raw_crew:
                if isinstance(entry, Mapping):
                    if uid := _extract_optional_str(entry, "userId", "pilotId", "id", "user_id"):
                        crew_ids.add(uid)
                elif entry is not None and str(entry).strip():
                    crew_ids.add(str(entry).strip())

    for sched in schedules:
        for key in ("pilotId", "userId", "assignedPilotId", "pilot_id", "user_id"):
            if val := _extract_optional_str(sched, key):
                crew_ids.add(val)

    return crew_ids


def _is_pilot_eligible(
    pilot_id: str | None,
    assigned_crew_ids: set[str],
    known_org_member_ids: set[str] | frozenset[str] | None,
) -> bool:
    """Verify candidate pilot matches assigned crew or known organization members."""
    if pilot_id is None:
        return False
    if pilot_id in assigned_crew_ids:
        return True
    if known_org_member_ids is not None:
        return pilot_id in known_org_member_ids
    return False


def _is_flight_airborne(
    flight: Mapping[str, Any],
    v3_pos: Mapping[str, Any] | None = None,
) -> bool:
    """Determine if a multiplayer candidate flight is airborne."""
    on_ground = _extract_bool(flight, "isOnGround", "is_on_ground")
    if on_ground is not None:
        return not on_ground
    speed = _extract_float(flight, "speed", "groundSpeed", "ground_speed") or 0.0
    if v3_pos is not None and _extract_bool(v3_pos, "isOnGround", "is_on_ground") is True and speed < 40.0:
        return False
    altitude = _extract_float(flight, "altitude") or 0.0
    return speed >= 40.0 or altitude >= 10000.0


def _is_hangared(aircraft: Mapping[str, Any]) -> bool:
    """Return True if a v3 organization aircraft has Hangared visibility (2)."""
    vis = aircraft.get("visibility")
    if isinstance(vis, int) and not isinstance(vis, bool):
        return vis == 2
    if isinstance(vis, str):
        return vis.strip().upper() in ("2", "HANGARED")
    return False


def _is_aircraft_stopped(
    aircraft: Mapping[str, Any],
    v3_pos: Mapping[str, Any] | None = None,
) -> bool:
    """Return True if v3 persistence explicitly reports AircraftPersistenceState.Stopped (4)."""
    for source in (v3_pos, aircraft):
        if source is None:
            continue
        state = str(source.get("state") or "").strip().upper()
        if state in ("STOPPED", "4"):
            return True
    return False


def _extract_v3_state(
    aircraft: Mapping[str, Any],
    v3_pos: Mapping[str, Any] | None = None,
) -> str | None:
    """Normalize IF v3 AircraftPersistenceState from v3 position or roster record."""
    for source in (v3_pos, aircraft):
        if source is None:
            continue
        raw = source.get("state")
        if raw is None:
            continue
        text = str(raw).strip()
        if not text:
            continue
        return _V3_PERSISTENCE_STATE_MAP.get(text.upper(), text)
    return None


def _extract_position_updated_at(
    v3_pos: Mapping[str, Any] | None,
    aircraft: Mapping[str, Any] | None = None,
) -> datetime | None:
    """Extract and normalize UTC updatedAt timestamp from IF v3 position or aircraft."""
    for source in (v3_pos, aircraft):
        if source is None:
            continue
        raw = source.get("updatedAt") or source.get("updated_at")
        if raw is None:
            continue
        try:
            return normalize_utc_datetime(raw)
        except (TypeError, ValueError):
            continue
    return None


def _extract_optional_int(record: Mapping[str, Any], *keys: str) -> int | None:
    for key in keys:
        val = record.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
    return None


def _extract_optional_datetime(record: Mapping[str, Any], *keys: str) -> datetime | None:
    for key in keys:
        val = record.get(key)
        if val is None:
            continue
        try:
            return normalize_utc_datetime(val)
        except (TypeError, ValueError):
            continue
    return None


def _find_nearest_airport_icao(
    telemetry: AircraftTelemetry | None,
    airport_coords: Mapping[str, tuple[float, float]] | None,
    *,
    max_distance_nm: float = NEAREST_AIRPORT_MAX_NM,
) -> str | None:
    """Return nearest airport ICAO within max_distance_nm for valid ground telemetry."""
    if telemetry is None or telemetry.is_null_island or not airport_coords:
        return None
    best_icao: str | None = None
    best_dist = max_distance_nm
    for icao, coords in airport_coords.items():
        if not coords or len(coords) != 2:
            continue
        a_lat, a_lon = coords
        # One degree of latitude is 60 NM, so most airports are out without the exact distance.
        if abs(a_lat - telemetry.latitude) * 60.0 > max_distance_nm + 1.0:
            continue
        if is_null_island(a_lat, a_lon):
            continue
        try:
            dist = haversine_nm(telemetry.latitude, telemetry.longitude, a_lat, a_lon)
        except ValueError:
            continue
        if dist <= best_dist:
            best_dist = dist
            best_icao = icao.strip().upper()
    return best_icao


def _is_aircraft_airborne(
    aircraft: Mapping[str, Any],
    v3_pos: Mapping[str, Any] | None = None,
) -> bool | None:
    """Determine if a v3 organization aircraft is airborne, on ground, or unknown."""
    if _is_hangared(aircraft):
        return False
    for source in (v3_pos, aircraft):
        if source is None:
            continue
        state = str(source.get("state") or "").strip().upper()
        if state in ("IN_FLIGHT", "STOPPED", "2", "4"):
            return True
        if state in ("ON_GROUND", "PARKED", "CANCELLED", "MAINTENANCE", "1", "3", "5"):
            return False
        on_ground = _extract_bool(source, "isOnGround", "is_on_ground")
        if on_ground is not None:
            return not on_ground
    return None


def _resolve_schedule_endpoints(
    sched: Mapping[str, Any],
    airport_coords: Mapping[str, tuple[float, float]] | None,
) -> tuple[float, float, float, float] | None:
    """Extract (origin_lat, origin_lon, dest_lat, dest_lon) from schedule or airport lookup."""
    orig_lat = _extract_float(sched, "originLat", "origin_lat")
    orig_lon = _extract_float(sched, "originLon", "origin_lon")
    dest_lat = _extract_float(sched, "destinationLat", "destination_lat", "dest_lat")
    dest_lon = _extract_float(sched, "destinationLon", "destination_lon", "dest_lon")

    if (orig_lat is None or orig_lon is None) and airport_coords is not None:
        origin_icao = _extract_optional_str(sched, "originIcao", "origin_icao", "origin")
        if origin_icao and origin_icao.upper() in airport_coords:
            orig_lat, orig_lon = airport_coords[origin_icao.upper()]

    if (dest_lat is None or dest_lon is None) and airport_coords is not None:
        dest_icao = _extract_optional_str(
            sched, "destinationIcao", "destination_icao", "destination"
        )
        if dest_icao and dest_icao.upper() in airport_coords:
            dest_lat, dest_lon = airport_coords[dest_icao.upper()]

    if None in (orig_lat, orig_lon, dest_lat, dest_lon):
        return None
    assert (
        orig_lat is not None
        and orig_lon is not None
        and dest_lat is not None
        and dest_lon is not None
    )
    return orig_lat, orig_lon, dest_lat, dest_lon


class LiveFleetService:
    """Deterministic multi-pass v3/v2 fleet state fusion engine."""

    def __init__(
        self,
        *,
        last_multiplayer_refs: dict[str, tuple[str, str]] | None = None,
    ) -> None:
        self._last_multiplayer_refs: dict[str, tuple[str, str]] = (
            last_multiplayer_refs if last_multiplayer_refs is not None else {}
        )

    def run_pass_0(
        self,
        aircraft_list: Sequence[Mapping[str, Any]],
        candidate_flights: Sequence[Mapping[str, Any]],
    ) -> tuple[dict[str, dict[str, Any]], set[str]]:
        """Pass 0: Direct persistent organization Aircraft.id == FlightEntry.flightId match."""
        flights_by_id: dict[str, dict[str, Any]] = {}
        for flight in candidate_flights:
            fid = _extract_id(flight, "flightId", "id", "flight_id")
            if fid and fid not in flights_by_id:
                flights_by_id[fid] = dict(flight)

        matched: dict[str, dict[str, Any]] = {}
        claimed: set[str] = set()
        for aircraft in aircraft_list:
            if _is_hangared(aircraft):
                continue
            aircraft_id = _extract_id(aircraft, "id", "aircraft_id")
            if not aircraft_id:
                continue
            if aircraft_id in flights_by_id:
                matched[aircraft_id] = flights_by_id[aircraft_id]
                claimed.add(aircraft_id)

        return matched, claimed

    def run_pass_1(
        self,
        aircraft_list: Sequence[Mapping[str, Any]],
        candidate_flights: Sequence[Mapping[str, Any]],
        schedules_by_aircraft: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        known_org_member_ids: set[str] | frozenset[str] | None = None,
        already_matched_aircraft: Mapping[str, Mapping[str, Any]] | None = None,
        claimed_v2_flight_ids: set[str] | None = None,
    ) -> tuple[dict[str, dict[str, Any]], set[str]]:
        """Pass 1: Associate aircraft to multiplayer flights via registration or schedule callsign.

        Each multiplayer flight ID is claimed at most once in ``claimed_v2_flight_ids``.
        """
        indexed_candidates = self._index_candidates(candidate_flights, require_tokens=True)
        matched: dict[str, dict[str, Any]] = {
            k: dict(v) for k, v in (already_matched_aircraft or {}).items()
        }
        claimed: set[str] = set(claimed_v2_flight_ids or set())
        schedules_map = schedules_by_aircraft or {}
        all_aircraft_ids = {
            ac_id
            for ac in aircraft_list
            if (ac_id := _extract_id(ac, "id", "aircraft_id"))
        }

        for aircraft in aircraft_list:
            if _is_hangared(aircraft):
                continue
            aircraft_id = _extract_id(aircraft, "id", "aircraft_id")
            if not aircraft_id or aircraft_id in matched:
                continue

            ac_schedules = schedules_map.get(aircraft_id, ())
            assigned_crew_ids = _collect_crew_ids(aircraft, ac_schedules)

            reg_tokens = clean_callsign_tokens(_extract_optional_str(aircraft, "registration"))
            schedule_tokens: set[str] = set()
            for sched in ac_schedules:
                schedule_tokens.update(
                    clean_callsign_tokens(_extract_optional_str(sched, "callsign"))
                )

            reserved_other_ids = claimed | (all_aircraft_ids - {aircraft_id})
            claimed_flight = self._match_tokens(
                target_tokens=reg_tokens,
                candidates=indexed_candidates,
                claimed_ids=reserved_other_ids,
                assigned_crew_ids=assigned_crew_ids,
                known_org_member_ids=known_org_member_ids,
            )
            if claimed_flight is None and schedule_tokens:
                claimed_flight = self._match_tokens(
                    target_tokens=schedule_tokens,
                    candidates=indexed_candidates,
                    claimed_ids=reserved_other_ids,
                    assigned_crew_ids=assigned_crew_ids,
                    known_org_member_ids=known_org_member_ids,
                )

            if claimed_flight is not None:
                claimed.add(claimed_flight.flight_id)
                matched[aircraft_id] = claimed_flight.raw

        return matched, claimed

    def run_pass_2(
        self,
        aircraft_list: Sequence[Mapping[str, Any]],
        candidate_flights: Sequence[Mapping[str, Any]],
        schedules_by_aircraft: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        known_org_member_ids: set[str] | frozenset[str] | None = None,
        already_matched_aircraft: Mapping[str, Mapping[str, Any]] | None = None,
        claimed_v2_flight_ids: set[str] | None = None,
        airport_coords: Mapping[str, tuple[float, float]] | None = None,
        v3_positions_by_aircraft: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> tuple[dict[str, dict[str, Any]], set[str]]:
        """Pass 2: Heuristic scoring for unclaimed flights of known org pilots.

        Scores unclaimed flights against unclaimed airframes and assigns the highest-scoring
        pair with score > 0, updating ``claimed_v2_flight_ids``.
        """
        matched: dict[str, dict[str, Any]] = {
            k: dict(v) for k, v in (already_matched_aircraft or {}).items()
        }
        claimed: set[str] = set(claimed_v2_flight_ids or set())
        schedules_map = schedules_by_aircraft or {}
        positions_map = v3_positions_by_aircraft or {}

        unclaimed_aircraft: list[
            tuple[str, Mapping[str, Any], Mapping[str, Any] | None, Sequence[Mapping[str, Any]], set[str]]
        ] = []
        all_assigned_crew: set[str] = set()
        all_aircraft_ids: set[str] = set()
        for aircraft in aircraft_list:
            aircraft_id = _extract_id(aircraft, "id", "aircraft_id")
            if not aircraft_id:
                continue
            all_aircraft_ids.add(aircraft_id)
            if aircraft_id in matched or _is_hangared(aircraft):
                continue
            v3_pos = positions_map.get(aircraft_id)
            if _is_aircraft_stopped(aircraft, v3_pos):
                continue
            ac_schedules = schedules_map.get(aircraft_id, ())
            crew_ids = _collect_crew_ids(aircraft, ac_schedules)
            if v3_pos is not None:
                crew_ids.update(_collect_crew_ids(v3_pos, ()))
            all_assigned_crew.update(crew_ids)
            unclaimed_aircraft.append((aircraft_id, aircraft, v3_pos, ac_schedules, crew_ids))

        indexed_candidates = self._index_candidates(candidate_flights, require_tokens=False)
        scored_pairs: list[tuple[float, int, int, str, str, dict[str, Any]]] = []

        for f_idx, candidate in enumerate(indexed_candidates):
            if candidate.flight_id in claimed:
                continue
            if not _is_pilot_eligible(candidate.pilot_id, all_assigned_crew, known_org_member_ids):
                continue

            for a_idx, (aircraft_id, aircraft, v3_pos, ac_schedules, crew_ids) in enumerate(
                unclaimed_aircraft
            ):
                if candidate.flight_id in all_aircraft_ids and candidate.flight_id != aircraft_id:
                    continue
                score = self._score_candidate(
                    candidate=candidate,
                    aircraft=aircraft,
                    v3_pos=v3_pos,
                    schedules=ac_schedules,
                    assigned_crew_ids=crew_ids,
                    airport_coords=airport_coords,
                )
                if score > 0.0:
                    scored_pairs.append(
                        (score, -f_idx, -a_idx, aircraft_id, candidate.flight_id, candidate.raw)
                    )

        scored_pairs.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)

        for _score, _f_neg, _a_neg, aircraft_id, flight_id, raw_flight in scored_pairs:
            if aircraft_id in matched or flight_id in claimed:
                continue
            matched[aircraft_id] = raw_flight
            claimed.add(flight_id)

        return matched, claimed

    @staticmethod
    def _index_candidates(
        candidate_flights: Sequence[Mapping[str, Any]],
        *,
        require_tokens: bool,
    ) -> list[_IndexedCandidate]:
        indexed: list[_IndexedCandidate] = []
        for flight in candidate_flights:
            flight_id = _extract_id(flight, "flightId", "id", "flight_id")
            if not flight_id:
                continue
            tokens = clean_callsign_tokens(_extract_optional_str(flight, "callsign"))
            if require_tokens and not tokens:
                continue
            pilot_id = _extract_optional_str(flight, "userId", "pilotId", "user_id")
            indexed.append(
                _IndexedCandidate(
                    flight_id=flight_id,
                    pilot_id=pilot_id,
                    tokens=tokens,
                    raw=dict(flight),
                )
            )
        return indexed

    @staticmethod
    def _score_candidate(
        *,
        candidate: _IndexedCandidate,
        aircraft: Mapping[str, Any],
        schedules: Sequence[Mapping[str, Any]],
        assigned_crew_ids: set[str],
        airport_coords: Mapping[str, tuple[float, float]] | None,
        v3_pos: Mapping[str, Any] | None = None,
    ) -> float:
        score = 0.0
        flight = candidate.raw

        # 1. Base Pilot Match (+20)
        if candidate.pilot_id is not None and candidate.pilot_id in assigned_crew_ids:
            score += SCORE_BASE_PILOT_MATCH

        # 2. Aircraft Model / Livery Match (+150 / -150)
        # In IF v3: Aircraft.aircraftId is the aircraft/livery content UUID, matching FlightEntry.liveryId.
        flight_livery = _extract_optional_str(flight, "liveryId", "livery_content_id")
        ac_livery = _extract_optional_str(aircraft, "liveryId", "livery_content_id", "aircraftId")
        if flight_livery and ac_livery:
            score += (
                SCORE_MODEL_LIVERY_MATCH
                if flight_livery == ac_livery
                else SCORE_MODEL_LIVERY_MISMATCH
            )
        else:
            flight_model = _extract_optional_str(flight, "aircraftId", "aircraftTypeId")
            ac_model = _extract_optional_str(aircraft, "aircraftTypeId")
            if flight_model and ac_model:
                score += (
                    SCORE_MODEL_LIVERY_MATCH
                    if flight_model == ac_model
                    else SCORE_MODEL_LIVERY_MISMATCH
                )

        # 3. Airborne / Ground Phase Match (+100 / -150)
        flight_airborne = _is_flight_airborne(flight)
        ac_airborne = _is_aircraft_airborne(aircraft, v3_pos=v3_pos)
        if ac_airborne is True and flight_airborne:
            score += SCORE_AIRBORNE_PHASE_MATCH
        elif ac_airborne is False and flight_airborne:
            score += SCORE_GROUND_PHASE_CONTRADICTION

        # 4. Schedule In-Flight (+100) & Schedule Callsign Token (+200)
        if any(
            str(s.get("state") or s.get("status") or "").strip().upper()
            in ("IN_FLIGHT", "INFLIGHT", "ACTIVE", "6")
            for s in schedules
        ):
            score += SCORE_SCHEDULE_IN_FLIGHT

        if candidate.tokens:
            schedule_tokens: set[str] = set()
            for sched in schedules:
                schedule_tokens.update(
                    clean_callsign_tokens(_extract_optional_str(sched, "callsign"))
                )
            if candidate.tokens & schedule_tokens:
                score += SCORE_SCHEDULE_CALLSIGN_TOKEN

        # 5. Route Corridor & Heading Alignment (+200/+100/-250, +100)
        flight_lat = _extract_float(flight, "latitude")
        flight_lon = _extract_float(flight, "longitude")
        if flight_lat is not None and flight_lon is not None and schedules:
            heading = _extract_float(flight, "heading", "track") if flight_airborne else None
            best_corridor: float | None = None
            for sched in schedules:
                endpoints = _resolve_schedule_endpoints(sched, airport_coords)
                if endpoints is None:
                    continue
                orig_lat, orig_lon, dest_lat, dest_lon = endpoints
                corridor_score = score_corridor(
                    flight_lat,
                    flight_lon,
                    orig_lat,
                    orig_lon,
                    dest_lat,
                    dest_lon,
                    heading=heading,
                )
                if best_corridor is None or corridor_score > best_corridor:
                    best_corridor = corridor_score
            if best_corridor is not None:
                score += best_corridor

        return score

    @staticmethod
    def _match_tokens(
        *,
        target_tokens: set[str],
        candidates: Sequence[_IndexedCandidate],
        claimed_ids: set[str],
        assigned_crew_ids: set[str],
        known_org_member_ids: set[str] | frozenset[str] | None,
    ) -> _IndexedCandidate | None:
        if not target_tokens:
            return None
        for candidate in candidates:
            if candidate.flight_id in claimed_ids:
                continue
            if not (candidate.tokens & target_tokens):
                continue
            if _is_pilot_eligible(candidate.pilot_id, assigned_crew_ids, known_org_member_ids):
                return candidate
        return None

    async def detect_stopped_aircraft(
        self,
        unclaimed_aircraft: Sequence[Mapping[str, Any]],
        *,
        get_flight_route: RouteFetcher | None = None,
        route_session_id: str | None = None,
        v3_positions_by_aircraft: Mapping[str, Mapping[str, Any]] | None = None,
        schedules_by_aircraft: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        now: datetime | None = None,
    ) -> list[LiveAircraftState]:
        """Detect aircraft airborne in v3 but absent from live multiplayer.

        Those whose track is still growing are on AP+ and are returned IN_FLIGHT.

        Throttles concurrent route breadcrumb queries with ``asyncio.Semaphore(2)``
        and falls back to v3 position metadata if no valid breadcrumbs are available.
        """
        now_utc = normalize_utc_datetime(now) if now is not None else datetime.now(UTC)
        semaphore = asyncio.Semaphore(BREADCRUMB_CONCURRENCY_LIMIT)
        positions_map = v3_positions_by_aircraft or {}
        schedules_map = schedules_by_aircraft or {}

        airborne_unclaimed = [
            ac
            for ac in unclaimed_aircraft
            if (ac_id := _extract_id(ac, "id", "aircraft_id"))
            and not _is_hangared(ac)
            and (
                _is_aircraft_stopped(ac, positions_map.get(ac_id))
                or _is_aircraft_airborne(ac, v3_pos=positions_map.get(ac_id)) is True
            )
        ]

        async def _evaluate(aircraft: Mapping[str, Any]) -> LiveAircraftState:
            aircraft_id = _extract_id(aircraft, "id", "aircraft_id")
            registration = _extract_id(aircraft, "registration") or aircraft_id
            livery_id = _extract_optional_str(
                aircraft, "liveryId", "livery_content_id", "aircraftId"
            )
            ac_schedules = schedules_map.get(aircraft_id, ())
            v3_pos = positions_map.get(aircraft_id) or aircraft

            flight_id = _extract_optional_str(
                aircraft, "flightId", "lastFlightId", "flight_id", "last_flight_id"
            )
            session_id = _extract_optional_str(
                aircraft, "sessionId", "lastSessionId", "session_id", "last_session_id"
            )
            last_session_id, last_flight_id = self._last_multiplayer_refs.get(
                aircraft_id, (None, None)
            )
            # Without a last flight: a persistent aircraft flies under its own ID.
            flight_id = flight_id or last_flight_id or aircraft_id
            session_id = session_id or last_session_id or route_session_id

            breadcrumb: Mapping[str, Any] | None = None
            if get_flight_route is not None and session_id:
                try:
                    async with semaphore:
                        route_points = await get_flight_route(session_id, flight_id)
                    breadcrumb = _latest_valid_breadcrumb(route_points)
                except Exception:
                    breadcrumb = None

            pilot_meta = _build_pilot_metadata(v3_pos, ac_schedules) or _build_pilot_metadata(
                aircraft, ac_schedules
            )
            schedule_meta = _build_schedule_metadata(
                ac_schedules,
                pilot_user_id=pilot_meta.user_id if pilot_meta is not None else None,
            )

            if breadcrumb is not None:
                raw_ts = (
                    breadcrumb.get("date")
                    or breadcrumb.get("timestamp")
                    or breadcrumb.get("createdAt")
                )
                last_seen = _parse_timestamp(raw_ts)
                if last_seen is not None and now_utc - last_seen < STILL_FLYING_WINDOW:
                    return LiveAircraftState(
                        aircraft_id=aircraft_id,
                        registration=registration,
                        livery_content_id=livery_id,
                        state=AircraftState.IN_FLIGHT,
                        is_on_ground=False,
                        is_stopped=False,
                        is_actively_flying=True,
                        v3_state=_extract_v3_state(aircraft, v3_pos),
                        position_updated_at=_extract_position_updated_at(v3_pos, aircraft),
                        telemetry=_extract_telemetry(breadcrumb),
                        multiplayer=MultiplayerMetadata(is_in_multiplayer=False),
                        pilot=pilot_meta,
                        active_schedule=schedule_meta,
                    )
                telemetry = _extract_telemetry(breadcrumb, zero_motion=True)
                stopped_at_tod = True
            else:
                telemetry = _extract_telemetry(v3_pos, zero_motion=True)
                stopped_at_tod = False
                raw_ts = (
                    v3_pos.get("updatedAt")
                    or v3_pos.get("updated_at")
                    or aircraft.get("updatedAt")
                    or aircraft.get("updated_at")
                )

            stopped_since = _parse_timestamp(raw_ts) or now_utc

            duration_seconds = max(0.0, (now_utc - stopped_since).total_seconds())
            display_time = _format_stopped_duration(duration_seconds)

            return LiveAircraftState(
                aircraft_id=aircraft_id,
                registration=registration,
                livery_content_id=livery_id,
                state=AircraftState.STOPPED,
                is_on_ground=False,
                is_stopped=True,
                is_actively_flying=False,
                is_hangared=_is_hangared(aircraft),
                is_parked=False,
                v3_state=_extract_v3_state(aircraft, positions_map.get(aircraft_id)),
                position_updated_at=_extract_position_updated_at(
                    positions_map.get(aircraft_id), aircraft
                ),
                nearest_airport_icao=None,
                telemetry=telemetry,
                multiplayer=MultiplayerMetadata(is_in_multiplayer=False),
                pilot=pilot_meta,
                active_schedule=schedule_meta,
                stopped_at_tod=stopped_at_tod,
                stopped_since=stopped_since,
                stopped_duration_seconds=duration_seconds,
                stopped_display_time=display_time,
            )

        if not airborne_unclaimed:
            return []
        return list(await asyncio.gather(*(_evaluate(ac) for ac in airborne_unclaimed)))

    async def fuse_fleet(
        self,
        aircraft_list: Sequence[Mapping[str, Any]],
        candidate_flights: Sequence[Mapping[str, Any]],
        *,
        schedules_by_aircraft: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        known_org_member_ids: set[str] | frozenset[str] | None = None,
        airport_coords: Mapping[str, tuple[float, float]] | None = None,
        get_flight_route: RouteFetcher | None = None,
        get_parked_route: RouteFetcher | None = None,
        get_hangar_route: RouteFetcher | None = None,
        route_session_id: str | None = None,
        v3_positions_by_aircraft: Mapping[str, Mapping[str, Any]] | None = None,
        now: datetime | None = None,
    ) -> LiveFleetSnapshot:
        """Run Pass 1, Pass 2, and Stopped/TOD detection to build a LiveFleetSnapshot."""
        now_utc = normalize_utc_datetime(now) if now is not None else datetime.now(UTC)
        schedules_map = schedules_by_aircraft or {}
        positions_map = v3_positions_by_aircraft or {}

        matched_p0, claimed_p0 = self.run_pass_0(
            aircraft_list=aircraft_list,
            candidate_flights=candidate_flights,
        )
        matched_p1, claimed = self.run_pass_1(
            aircraft_list=aircraft_list,
            candidate_flights=candidate_flights,
            schedules_by_aircraft=schedules_map,
            known_org_member_ids=known_org_member_ids,
            already_matched_aircraft=matched_p0,
            claimed_v2_flight_ids=claimed_p0,
        )
        matched, _claimed = self.run_pass_2(
            aircraft_list=aircraft_list,
            candidate_flights=candidate_flights,
            schedules_by_aircraft=schedules_map,
            known_org_member_ids=known_org_member_ids,
            already_matched_aircraft=matched_p1,
            claimed_v2_flight_ids=claimed,
            airport_coords=airport_coords,
            v3_positions_by_aircraft=positions_map,
        )

        unclaimed_aircraft = [
            ac
            for ac in aircraft_list
            if (ac_id := _extract_id(ac, "id", "aircraft_id")) and ac_id not in matched
        ]
        stopped_states = await self.detect_stopped_aircraft(
            unclaimed_aircraft,
            get_flight_route=get_flight_route,
            route_session_id=route_session_id,
            v3_positions_by_aircraft=positions_map,
            schedules_by_aircraft=schedules_map,
            now=now_utc,
        )
        stopped_by_id = {state.aircraft_id: state for state in stopped_states}

        consolidated: list[LiveAircraftState] = []
        for aircraft in aircraft_list:
            aircraft_id = _extract_id(aircraft, "id", "aircraft_id")
            if not aircraft_id:
                continue

            if aircraft_id in matched:
                flight = matched[aircraft_id]
                active_state = _build_active_state(
                    aircraft=aircraft,
                    flight=flight,
                    v3_pos=positions_map.get(aircraft_id),
                    schedules=schedules_map.get(aircraft_id, ()),
                    airport_coords=airport_coords,
                    now=now_utc,
                )
                if active_state.multiplayer.session_id and active_state.multiplayer.flight_id:
                    self._last_multiplayer_refs[aircraft_id] = (
                        active_state.multiplayer.session_id,
                        active_state.multiplayer.flight_id,
                    )
                consolidated.append(active_state)
            elif aircraft_id in stopped_by_id:
                consolidated.append(stopped_by_id[aircraft_id])
            else:
                self._last_multiplayer_refs.pop(aircraft_id, None)
                consolidated.append(
                    _build_parked_state(
                        aircraft=aircraft,
                        v3_pos=positions_map.get(aircraft_id) or aircraft,
                        schedules=schedules_map.get(aircraft_id, ()),
                        on_ground_since=_position_update_time(positions_map.get(aircraft_id)),
                        airport_coords=airport_coords,
                    )
                )

        if get_parked_route is not None:
            consolidated = await _add_rest_times(consolidated, get_parked_route)

        hangared = {
            _extract_id(ac, "id", "aircraft_id") for ac in aircraft_list if _is_hangared(ac)
        }
        consolidated = [
            state.model_copy(
                update={
                    "is_hangared": True,
                    "next_departure_icao": _next_departure(schedules_map.get(state.aircraft_id, ())),
                }
            )
            if state.aircraft_id in hangared
            else state
            for state in consolidated
        ]
        if get_hangar_route is not None and route_session_id:
            consolidated = await _add_hangar_positions(
                consolidated, get_hangar_route, route_session_id
            )

        return LiveFleetSnapshot.from_aircraft(consolidated, generated_at=now_utc)


def _rest_time(points: Sequence[Mapping[str, Any]]) -> datetime | None:
    """Return when the standstill at the end of a track began, or None if it has none."""
    since: Any = None
    for point in reversed(points):
        speed = _extract_float(point, "groundSpeed", "ground_speed", "speed")
        if speed is None or speed > _STANDSTILL_KNOTS:
            break
        since = point.get("date")
    if since is None:
        return None
    try:
        return normalize_utc_datetime(since)
    except (TypeError, ValueError):
        return None


async def _add_rest_times(
    states: list[LiveAircraftState], get_route: RouteFetcher
) -> list[LiveAircraftState]:
    """Fill ``on_ground_since`` for parked aircraft that are still in the live flights feed."""
    semaphore = asyncio.Semaphore(BREADCRUMB_CONCURRENCY_LIMIT)

    async def _add(state: LiveAircraftState) -> LiveAircraftState:
        session_id, flight_id = state.multiplayer.session_id, state.multiplayer.flight_id
        if state.state != AircraftState.ON_GROUND or not session_id or not flight_id:
            return state
        try:
            async with semaphore:
                points = await get_route(session_id, flight_id)
        except Exception:
            return state
        return state.model_copy(update={"on_ground_since": _rest_time(points)})

    return list(await asyncio.gather(*(_add(state) for state in states)))


async def _add_hangar_positions(
    states: list[LiveAircraftState], get_route: RouteFetcher, session_id: str
) -> list[LiveAircraftState]:
    """Place hangared aircraft where their own track came to a standstill."""
    semaphore = asyncio.Semaphore(BREADCRUMB_CONCURRENCY_LIMIT)

    async def _add(state: LiveAircraftState) -> LiveAircraftState:
        if not state.is_hangared or state.telemetry is not None:
            return state
        try:
            async with semaphore:
                point = _latest_valid_breadcrumb(await get_route(session_id, state.aircraft_id))
        except Exception:
            return state
        if point is None:
            return state
        speed = _extract_float(point, "groundSpeed", "ground_speed", "speed")
        if speed is None or speed > _STANDSTILL_KNOTS:
            return state
        return state.model_copy(update={"telemetry": _extract_telemetry(point, zero_motion=True)})

    return list(await asyncio.gather(*(_add(state) for state in states)))


def _parse_timestamp(value: Any) -> datetime | None:
    if value is None:
        return None
    try:
        return normalize_utc_datetime(value)
    except (TypeError, ValueError):
        return None


def _latest_valid_breadcrumb(
    route_points: Sequence[Mapping[str, Any]],
) -> Mapping[str, Any] | None:
    """Return the final breadcrumb point with valid non-Null-Island coordinates."""
    for point in reversed(route_points):
        lat = _extract_float(point, "latitude")
        lon = _extract_float(point, "longitude")
        if lat is None or lon is None:
            continue
        if is_null_island(lat, lon):
            continue
        if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
            return dict(point)
    return None


def _extract_telemetry(
    source: Mapping[str, Any],
    *,
    zero_motion: bool = False,
) -> AircraftTelemetry | None:
    """Build AircraftTelemetry from a flight, breadcrumb, or v3 position mapping."""
    lat = _extract_float(source, "latitude")
    lon = _extract_float(source, "longitude")
    if lat is None or lon is None or is_null_island(lat, lon):
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None

    alt = _extract_float(source, "altitude") or 0.0
    heading = _extract_float(source, "heading", "track") or 0.0
    heading = max(0.0, min(360.0, heading))
    if zero_motion:
        speed = 0.0
        vs = 0.0
    else:
        speed = max(0.0, _extract_float(source, "speed", "groundSpeed", "ground_speed") or 0.0)
        vs = _extract_float(source, "verticalSpeed", "vertical_speed") or 0.0

    return AircraftTelemetry(
        latitude=lat,
        longitude=lon,
        altitude=alt,
        ground_speed=speed,
        heading=heading,
        vertical_speed=vs,
    )


def _build_pilot_metadata(
    source: Mapping[str, Any],
    schedules: Sequence[Mapping[str, Any]] = (),
) -> PilotMetadata | None:
    """Extract PilotMetadata from flight, aircraft, position, or schedule records."""
    user_id = _extract_optional_str(source, "userId", "pilotId", "lastPilotId", "user_id")
    username = _extract_optional_str(
        source, "username", "lastPilotUsername", "pilotUsername", "pilot_username"
    )
    if user_id is None:
        for sched in schedules:
            if uid := _extract_optional_str(sched, "pilotId", "userId", "assignedPilotId"):
                user_id = uid
                if username is None:
                    username = _extract_optional_str(sched, "pilotUsername", "username")
                break
            raw_crew = sched.get("crew")
            if isinstance(raw_crew, Iterable) and not isinstance(raw_crew, str | bytes):
                for member in raw_crew:
                    if isinstance(member, Mapping) and (
                        uid := _extract_optional_str(member, "userId", "pilotId")
                    ):
                        user_id = uid
                        if username is None:
                            username = _extract_optional_str(member, "username", "pilotUsername")
                        break
            if user_id is not None:
                break
    if user_id is None:
        return None
    return PilotMetadata(user_id=user_id, username=username)


_INACTIVE_SCHEDULE_STATUSES = frozenset({"9", "11", "CANCELLED", "ARRIVED", "COMPLETED"})
_ACTIVE_SCHEDULE_STATUSES = frozenset(
    {
        "2",
        "3",
        "4",
        "5",
        "6",
        "7",
        "8",
        "10",
        "BOARDING",
        "BOARDED",
        "TAXIINGTORUNWAY",
        "TAKEOFF",
        "IN_FLIGHT",
        "INFLIGHT",
        "ACTIVE",
        "DIVERTED",
        "DELAYED",
        "TAXIINGTOPARKING",
    }
)
_SCHEDULE_STATUS_MAP: dict[str, str] = {
    "0": "Unknown",
    "1": "Scheduled",
    "2": "Boarding",
    "3": "Boarded",
    "4": "TaxiingToRunway",
    "5": "Takeoff",
    "6": "InFlight",
    "7": "Diverted",
    "8": "Delayed",
    "9": "Cancelled",
    "10": "TaxiingToParking",
    "11": "Arrived",
}


def normalize_schedule_status(sched: Mapping[str, Any]) -> str | None:
    """Normalize an IF v3 schedule status code or string to a human-readable string."""
    raw_val = sched.get("status") if sched.get("status") is not None else sched.get("state")
    if raw_val is None:
        return None
    text = str(raw_val).strip()
    if not text:
        return None
    return _SCHEDULE_STATUS_MAP.get(text, text)


def is_inactive_schedule_status(status: str | None) -> bool:
    """Return True if the normalized schedule status represents a terminal/inactive state."""
    if status is None:
        return False
    return status.strip().upper() in _INACTIVE_SCHEDULE_STATUSES


def extract_schedule_crew(sched: Mapping[str, Any]) -> list[PilotMetadata]:
    """Extract ordered, deduplicated PilotMetadata crew members from a schedule record."""
    crew: list[PilotMetadata] = []
    seen_ids: set[str] = set()

    raw_crew = sched.get("crew")
    if isinstance(raw_crew, Iterable) and not isinstance(raw_crew, str | bytes):
        for member in raw_crew:
            if not isinstance(member, Mapping):
                continue
            uid = _extract_optional_str(member, "userId", "pilotId", "user_id", "pilot_id")
            if uid and uid not in seen_ids:
                seen_ids.add(uid)
                crew.append(
                    PilotMetadata(
                        user_id=uid,
                        username=_extract_optional_str(
                            member, "username", "pilotUsername", "pilot_username"
                        ),
                    )
                )

    if (
        uid := _extract_optional_str(sched, "pilotId", "userId", "assignedPilotId")
    ) and uid not in seen_ids:
        seen_ids.add(uid)
        crew.append(
            PilotMetadata(
                user_id=uid,
                username=_extract_optional_str(sched, "pilotUsername", "username"),
            )
        )

    return crew


def _extract_schedule_crew_ids(sched: Mapping[str, Any]) -> set[str]:
    """Return all assigned pilot/crew user IDs on a schedule record."""
    return {member.user_id for member in extract_schedule_crew(sched)}


def _next_departure(schedules: Sequence[Mapping[str, Any]]) -> str | None:
    """Departure airport of the first schedule still to be flown."""
    upcoming = [
        sched
        for sched in schedules
        if not is_inactive_schedule_status(normalize_schedule_status(sched))
    ]
    for sched in sorted(upcoming, key=lambda item: _extract_float(item, "sequence") or 0.0):
        if icao := _extract_optional_str(sched, "originIcao", "origin_icao", "origin"):
            return icao
    return None


def _build_schedule_metadata(
    schedules: Sequence[Mapping[str, Any]],
    *,
    pilot_user_id: str | None = None,
) -> ScheduleMetadata | None:
    """Extract primary ScheduleMetadata, preferring active, pilot-matched, crewed, then lowest sequence."""
    best_rank: tuple[bool, bool, bool, float] | None = None
    best_meta: ScheduleMetadata | None = None

    for sched in schedules:
        callsign = _extract_optional_str(sched, "callsign")
        if not callsign:
            continue
        normalized_status = normalize_schedule_status(sched)
        if is_inactive_schedule_status(normalized_status):
            continue
        raw_status = (normalized_status or "").strip().upper()

        crew = extract_schedule_crew(sched)
        crew_ids = {member.user_id for member in crew}
        sequence = _extract_optional_int(sched, "sequence")
        seq_rank = float(-sequence) if sequence is not None else float("-inf")
        rank = (
            raw_status in _ACTIVE_SCHEDULE_STATUSES,
            pilot_user_id is not None and pilot_user_id in crew_ids,
            bool(crew_ids),
            seq_rank,
        )
        if best_rank is None or rank > best_rank:
            best_rank = rank
            best_meta = ScheduleMetadata(
                id=_extract_optional_str(sched, "id", "scheduleId"),
                callsign=callsign,
                origin_icao=_extract_optional_str(sched, "originIcao", "origin_icao", "origin"),
                destination_icao=_extract_optional_str(
                    sched, "destinationIcao", "destination_icao", "destination"
                ),
                status=normalized_status,
                is_assigned=bool(crew),
                crew=crew,
                sequence=sequence,
                is_timeless=_extract_bool(sched, "isTimeless", "is_timeless"),
                scheduled_departure_utc=_extract_optional_datetime(
                    sched, "scheduledDepartureUtc", "scheduled_departure_utc"
                ),
                actual_departure_utc=_extract_optional_datetime(
                    sched, "actualDepartureUtc", "actual_departure_utc"
                ),
                actual_arrival_utc=_extract_optional_datetime(
                    sched, "actualArrivalUtc", "actual_arrival_utc"
                ),
                updated_at=_extract_optional_datetime(sched, "updatedAt", "updated_at"),
            )

    return best_meta


def _build_active_state(
    *,
    aircraft: Mapping[str, Any],
    flight: Mapping[str, Any],
    schedules: Sequence[Mapping[str, Any]],
    v3_pos: Mapping[str, Any] | None = None,
    airport_coords: Mapping[str, tuple[float, float]] | None = None,
    now: datetime | None = None,
) -> LiveAircraftState:
    aircraft_id = _extract_id(aircraft, "id", "aircraft_id")
    registration = _extract_id(aircraft, "registration") or aircraft_id
    is_airborne = _is_flight_airborne(flight, v3_pos=v3_pos)
    is_hangared = _is_hangared(aircraft)
    v3_state = _extract_v3_state(aircraft, v3_pos)
    pos_updated_at = _extract_position_updated_at(v3_pos, aircraft)
    telemetry = _extract_telemetry(flight, zero_motion=False)
    is_v3_stopped = _is_aircraft_stopped(aircraft, v3_pos)
    pilot_meta = (
        _build_pilot_metadata(flight, schedules)
        or (_build_pilot_metadata(v3_pos, schedules) if v3_pos is not None else None)
        or _build_pilot_metadata(aircraft)
    )

    if not is_airborne and is_v3_stopped:
        now_utc = normalize_utc_datetime(now) if now is not None else datetime.now(UTC)
        stopped_since = pos_updated_at or now_utc
        duration_seconds = max(0.0, (now_utc - stopped_since).total_seconds())
        return LiveAircraftState(
            aircraft_id=aircraft_id,
            registration=registration,
            livery_content_id=_extract_optional_str(
                aircraft, "liveryId", "livery_content_id", "aircraftId"
            ),
            state=AircraftState.STOPPED,
            is_on_ground=False,
            is_stopped=True,
            is_actively_flying=False,
            is_hangared=is_hangared,
            is_parked=False,
            v3_state=v3_state,
            position_updated_at=pos_updated_at,
            nearest_airport_icao=None,
            telemetry=_extract_telemetry(flight, zero_motion=True),
            multiplayer=MultiplayerMetadata(
                is_in_multiplayer=True,
                flight_id=_extract_optional_str(flight, "flightId", "id", "flight_id"),
                session_id=_extract_optional_str(flight, "sessionId", "session_id"),
                session_name=_extract_optional_str(flight, "sessionName", "session_name"),
                callsign=_extract_optional_str(flight, "callsign"),
            ),
            pilot=pilot_meta,
            active_schedule=_build_schedule_metadata(
                schedules,
                pilot_user_id=pilot_meta.user_id if pilot_meta is not None else None,
            ),
            stopped_at_tod=False,
            stopped_since=stopped_since,
            stopped_duration_seconds=duration_seconds,
            stopped_display_time=_format_stopped_duration(duration_seconds),
        )

    state = AircraftState.IN_FLIGHT if is_airborne else AircraftState.ON_GROUND
    is_parked = (
        state == AircraftState.ON_GROUND
        and not is_hangared
        and v3_state not in ("Maintenance", "Stopped")
    )
    nearest_airport_icao = (
        _find_nearest_airport_icao(telemetry, airport_coords)
        if state == AircraftState.ON_GROUND
        else None
    )
    return LiveAircraftState(
        aircraft_id=aircraft_id,
        registration=registration,
        livery_content_id=_extract_optional_str(
            aircraft, "liveryId", "livery_content_id", "aircraftId"
        ),
        state=state,
        is_on_ground=not is_airborne,
        is_stopped=False,
        is_actively_flying=is_airborne,
        is_hangared=is_hangared,
        is_parked=is_parked,
        v3_state=v3_state,
        position_updated_at=pos_updated_at,
        nearest_airport_icao=nearest_airport_icao,
        telemetry=telemetry,
        multiplayer=MultiplayerMetadata(
            is_in_multiplayer=True,
            flight_id=_extract_optional_str(flight, "flightId", "id", "flight_id"),
            session_id=_extract_optional_str(flight, "sessionId", "session_id"),
            session_name=_extract_optional_str(flight, "sessionName", "session_name"),
            callsign=_extract_optional_str(flight, "callsign"),
        ),
        pilot=pilot_meta,
        active_schedule=_build_schedule_metadata(
            schedules,
            pilot_user_id=pilot_meta.user_id if pilot_meta is not None else None,
        ),
    )


def _position_update_time(v3_pos: Mapping[str, Any] | None) -> datetime | None:
    """Return when the persisted position last changed, or None if it is unknown."""
    if v3_pos is None:
        return None
    raw_ts = v3_pos.get("updatedAt") or v3_pos.get("updated_at")
    if raw_ts is None:
        return None
    try:
        return normalize_utc_datetime(raw_ts)
    except (TypeError, ValueError):
        return None


def _build_parked_state(
    *,
    aircraft: Mapping[str, Any],
    v3_pos: Mapping[str, Any],
    schedules: Sequence[Mapping[str, Any]],
    on_ground_since: datetime | None = None,
    airport_coords: Mapping[str, tuple[float, float]] | None = None,
) -> LiveAircraftState:
    aircraft_id = _extract_id(aircraft, "id", "aircraft_id")
    registration = _extract_id(aircraft, "registration") or aircraft_id
    is_hangared = _is_hangared(aircraft)
    v3_state = _extract_v3_state(aircraft, v3_pos)
    pos_updated_at = _extract_position_updated_at(v3_pos, aircraft)
    telemetry = _extract_telemetry(v3_pos, zero_motion=True)
    is_parked = not is_hangared and v3_state not in ("Maintenance", "Stopped")
    nearest_airport_icao = _find_nearest_airport_icao(telemetry, airport_coords)
    pilot_meta = _build_pilot_metadata(v3_pos, schedules) or _build_pilot_metadata(
        aircraft, schedules
    )
    return LiveAircraftState(
        aircraft_id=aircraft_id,
        registration=registration,
        livery_content_id=_extract_optional_str(
            aircraft, "liveryId", "livery_content_id", "aircraftId"
        ),
        state=AircraftState.ON_GROUND,
        is_on_ground=True,
        is_stopped=False,
        is_actively_flying=False,
        on_ground_since=on_ground_since,
        is_hangared=is_hangared,
        is_parked=is_parked,
        v3_state=v3_state,
        position_updated_at=pos_updated_at,
        nearest_airport_icao=nearest_airport_icao,
        telemetry=telemetry,
        multiplayer=MultiplayerMetadata(is_in_multiplayer=False),
        pilot=pilot_meta,
        active_schedule=_build_schedule_metadata(
            schedules,
            pilot_user_id=pilot_meta.user_id if pilot_meta is not None else None,
        ),
    )


def _format_stopped_duration(seconds: float) -> str:
    """Format elapsed stopped duration as a concise human-readable string."""
    if seconds < 60.0:
        return f"{int(seconds)}s ago"
    if seconds < 3600.0:
        return f"{int(seconds // 60.0)}m ago"
    return f"{seconds / 3600.0:.1f}h ago"


class FleetEventType(StrEnum):
    """State-transition event types emitted across fleet polling cycles."""

    TAKEOFF = "TAKEOFF"
    LANDING = "LANDING"
    STOPPED = "STOPPED"
    STOPPED_TOD = "STOPPED_TOD"
    RESUMED = "RESUMED"


class FleetEventTelemetry(BaseModel):
    """Compact telemetry snapshot attached to a fleet state-transition event."""

    latitude: float
    longitude: float
    altitude: float = 0.0
    ground_speed: float = 0.0


class FleetEvent(BaseModel):
    """State-transition event recorded between consecutive fleet snapshots."""

    event_id: str = Field(..., description="Unique event identifier")
    event_type: FleetEventType = Field(..., description="Transition type")
    occurred_at: datetime = Field(..., description="UTC timestamp when transition was observed")
    aircraft_id: str = Field(..., description="Organization aircraft UUID")
    registration: str = Field(..., description="Airframe registration")
    flight_id: str | None = Field(default=None, description="Multiplayer flight UUID if active")
    callsign: str | None = Field(default=None, description="Callsign if known")
    pilot: PilotMetadata | None = Field(default=None, description="Pilot metadata if known")
    telemetry: FleetEventTelemetry | None = Field(
        default=None, description="Position/speed telemetry at event time"
    )


def _classify_transition(
    prev: AircraftState,
    curr: AircraftState,
    *,
    stopped_at_tod: bool = False,
) -> FleetEventType | None:
    if prev == curr:
        return None
    if curr == AircraftState.STOPPED:
        return FleetEventType.STOPPED_TOD if stopped_at_tod else FleetEventType.STOPPED
    if prev == AircraftState.ON_GROUND and curr == AircraftState.IN_FLIGHT:
        return FleetEventType.TAKEOFF
    if curr == AircraftState.ON_GROUND and prev in (AircraftState.IN_FLIGHT, AircraftState.STOPPED):
        return FleetEventType.LANDING
    if prev == AircraftState.STOPPED and curr == AircraftState.IN_FLIGHT:
        return FleetEventType.RESUMED
    return None


class FleetEventTracker:
    """In-memory ring buffer tracking aircraft state transitions across snapshots."""

    def __init__(self, max_events: int = 1000) -> None:
        self._last_states: dict[str, AircraftState] = {}
        self._events: deque[FleetEvent] = deque(maxlen=max_events)
        self._initialized = False

    def record_snapshot(self, snapshot: LiveFleetSnapshot) -> list[FleetEvent]:
        """Compare snapshot against prior states and record any new transitions."""
        emitted: list[FleetEvent] = []
        if not self._initialized:
            for ac in snapshot.aircraft:
                self._last_states[ac.aircraft_id] = ac.state
            self._initialized = True
            return emitted

        occurred_at = normalize_utc_datetime(snapshot.generated_at)
        for ac in snapshot.aircraft:
            prev = self._last_states.get(ac.aircraft_id)
            if prev is not None:
                event_type = _classify_transition(
                    prev, ac.state, stopped_at_tod=ac.stopped_at_tod
                )
                if event_type is not None:
                    telemetry = (
                        FleetEventTelemetry(
                            latitude=ac.telemetry.latitude,
                            longitude=ac.telemetry.longitude,
                            altitude=ac.telemetry.altitude,
                            ground_speed=ac.telemetry.ground_speed,
                        )
                        if ac.telemetry is not None
                        else None
                    )
                    callsign = (
                        ac.multiplayer.callsign
                        or (ac.active_schedule.callsign if ac.active_schedule is not None else None)
                    )
                    ev = FleetEvent(
                        event_id=f"evt_{uuid.uuid4().hex[:12]}",
                        event_type=event_type,
                        occurred_at=occurred_at,
                        aircraft_id=ac.aircraft_id,
                        registration=ac.registration,
                        flight_id=ac.multiplayer.flight_id,
                        callsign=callsign,
                        pilot=ac.pilot,
                        telemetry=telemetry,
                    )
                    self._events.append(ev)
                    emitted.append(ev)
            self._last_states[ac.aircraft_id] = ac.state
        return emitted

    def query(
        self,
        *,
        since: datetime | None = None,
        event_type: FleetEventType | None = None,
        limit: int = 100,
    ) -> list[FleetEvent]:
        """Return matching events ordered newest-first up to limit."""
        since_utc = normalize_utc_datetime(since) if since is not None else None
        results: list[FleetEvent] = []
        for ev in reversed(self._events):
            if since_utc is not None and ev.occurred_at <= since_utc:
                continue
            if event_type is not None and ev.event_type != event_type:
                continue
            results.append(ev)
        results.sort(key=lambda item: item.occurred_at, reverse=True)
        return results[:limit]
