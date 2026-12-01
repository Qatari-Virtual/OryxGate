"""Live fleet state fusion engine (TASK-4.4: Pass 1 Association)."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.services.callsign_normalizer import clean_callsign_tokens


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
    # When no org roster is supplied and no crew is assigned, allow callsign match
    return len(assigned_crew_ids) == 0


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
        indexed_candidates: list[_IndexedCandidate] = []
        for flight in candidate_flights:
            flight_id = _extract_id(flight, "flightId", "id", "flight_id")
            if not flight_id:
                continue
            tokens = clean_callsign_tokens(_extract_optional_str(flight, "callsign"))
            if not tokens:
                continue
            pilot_id = _extract_optional_str(flight, "userId", "pilotId", "user_id")
            indexed_candidates.append(
                _IndexedCandidate(
                    flight_id=flight_id,
                    pilot_id=pilot_id,
                    tokens=tokens,
                    raw=dict(flight),
                )
            )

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
