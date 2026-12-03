"""Live fleet state fusion engine (TASK-4.4 & TASK-4.5: Pass 1 & Pass 2 Association)."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.services.callsign_normalizer import clean_callsign_tokens
from app.services.corridor_scorer import score_corridor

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


def _is_flight_airborne(flight: Mapping[str, Any]) -> bool:
    """Determine if a multiplayer candidate flight is airborne."""
    on_ground = _extract_bool(flight, "isOnGround", "is_on_ground")
    if on_ground is not None:
        return not on_ground
    speed = _extract_float(flight, "speed", "groundSpeed", "ground_speed") or 0.0
    altitude = _extract_float(flight, "altitude") or 0.0
    return speed >= 40.0 or altitude >= 500.0


def _is_aircraft_airborne(aircraft: Mapping[str, Any]) -> bool | None:
    """Determine if a v3 organization aircraft is airborne, on ground, or unknown."""
    on_ground = _extract_bool(aircraft, "isOnGround", "is_on_ground")
    if on_ground is not None:
        return not on_ground
    state = str(aircraft.get("state") or "").strip().upper()
    if state in ("IN_FLIGHT", "2"):
        return True
    if state in ("ON_GROUND", "PARKED", "0", "1"):
        return False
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

    def run_pass_1(
        self,
        aircraft_list: Sequence[Mapping[str, Any]],
        candidate_flights: Sequence[Mapping[str, Any]],
        schedules_by_aircraft: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        known_org_member_ids: set[str] | frozenset[str] | None = None,
    ) -> tuple[dict[str, dict[str, Any]], set[str]]:
        """Pass 1: Associate aircraft to multiplayer flights via registration or schedule callsign.

        Each multiplayer flight ID is claimed at most once in ``claimed_v2_flight_ids``.
        """
        indexed_candidates = self._index_candidates(candidate_flights, require_tokens=True)
        matched: dict[str, dict[str, Any]] = {}
        claimed_v2_flight_ids: set[str] = set()
        schedules_map = schedules_by_aircraft or {}

        for aircraft in aircraft_list:
            aircraft_id = _extract_id(aircraft, "id", "aircraft_id")
            if not aircraft_id:
                continue

            ac_schedules = schedules_map.get(aircraft_id, ())
            assigned_crew_ids = _collect_crew_ids(aircraft, ac_schedules)

            reg_tokens = clean_callsign_tokens(_extract_optional_str(aircraft, "registration"))
            schedule_tokens: set[str] = set()
            for sched in ac_schedules:
                schedule_tokens.update(
                    clean_callsign_tokens(_extract_optional_str(sched, "callsign"))
                )

            claimed_flight = self._match_tokens(
                target_tokens=reg_tokens,
                candidates=indexed_candidates,
                claimed_ids=claimed_v2_flight_ids,
                assigned_crew_ids=assigned_crew_ids,
                known_org_member_ids=known_org_member_ids,
            )
            if claimed_flight is None and schedule_tokens:
                claimed_flight = self._match_tokens(
                    target_tokens=schedule_tokens,
                    candidates=indexed_candidates,
                    claimed_ids=claimed_v2_flight_ids,
                    assigned_crew_ids=assigned_crew_ids,
                    known_org_member_ids=known_org_member_ids,
                )

            if claimed_flight is not None:
                claimed_v2_flight_ids.add(claimed_flight.flight_id)
                matched[aircraft_id] = claimed_flight.raw

        return matched, claimed_v2_flight_ids

    def run_pass_2(
        self,
        aircraft_list: Sequence[Mapping[str, Any]],
        candidate_flights: Sequence[Mapping[str, Any]],
        schedules_by_aircraft: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
        known_org_member_ids: set[str] | frozenset[str] | None = None,
        already_matched_aircraft: Mapping[str, Mapping[str, Any]] | None = None,
        claimed_v2_flight_ids: set[str] | None = None,
        airport_coords: Mapping[str, tuple[float, float]] | None = None,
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

        unclaimed_aircraft: list[tuple[str, Mapping[str, Any], Sequence[Mapping[str, Any]], set[str]]] = []
        all_assigned_crew: set[str] = set()
        for aircraft in aircraft_list:
            aircraft_id = _extract_id(aircraft, "id", "aircraft_id")
            if not aircraft_id or aircraft_id in matched:
                continue
            ac_schedules = schedules_map.get(aircraft_id, ())
            crew_ids = _collect_crew_ids(aircraft, ac_schedules)
            all_assigned_crew.update(crew_ids)
            unclaimed_aircraft.append((aircraft_id, aircraft, ac_schedules, crew_ids))

        indexed_candidates = self._index_candidates(candidate_flights, require_tokens=False)
        scored_pairs: list[tuple[float, int, int, str, str, dict[str, Any]]] = []

        for f_idx, candidate in enumerate(indexed_candidates):
            if candidate.flight_id in claimed:
                continue
            if not _is_pilot_eligible(candidate.pilot_id, all_assigned_crew, known_org_member_ids):
                continue

            for a_idx, (aircraft_id, aircraft, ac_schedules, crew_ids) in enumerate(
                unclaimed_aircraft
            ):
                score = self._score_candidate(
                    candidate=candidate,
                    aircraft=aircraft,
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
    ) -> float:
        score = 0.0
        flight = candidate.raw

        # 1. Base Pilot Match (+20)
        if candidate.pilot_id is not None and candidate.pilot_id in assigned_crew_ids:
            score += SCORE_BASE_PILOT_MATCH

        # 2. Aircraft Model / Livery Match (+150 / -150)
        flight_livery = _extract_optional_str(flight, "liveryId", "livery_content_id")
        ac_livery = _extract_optional_str(aircraft, "liveryId", "livery_content_id")
        if flight_livery and ac_livery:
            score += (
                SCORE_MODEL_LIVERY_MATCH
                if flight_livery == ac_livery
                else SCORE_MODEL_LIVERY_MISMATCH
            )
        else:
            flight_model = _extract_optional_str(flight, "aircraftId", "aircraftTypeId")
            ac_model = _extract_optional_str(aircraft, "aircraftId", "aircraftTypeId")
            if flight_model and ac_model:
                score += (
                    SCORE_MODEL_LIVERY_MATCH
                    if flight_model == ac_model
                    else SCORE_MODEL_LIVERY_MISMATCH
                )

        # 3. Airborne / Ground Phase Match (+100 / -150)
        flight_airborne = _is_flight_airborne(flight)
        ac_airborne = _is_aircraft_airborne(aircraft)
        if ac_airborne is True and flight_airborne:
            score += SCORE_AIRBORNE_PHASE_MATCH
        elif ac_airborne is False and flight_airborne:
            score += SCORE_GROUND_PHASE_CONTRADICTION

        # 4. Schedule In-Flight (+100) & Schedule Callsign Token (+200)
        if any(
            str(s.get("state") or s.get("status") or "").strip().upper()
            in ("IN_FLIGHT", "INFLIGHT", "ACTIVE", "2")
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
