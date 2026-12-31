"""Live Fleet PIREP rules (GATE-14), as Oryxie applies them. See docs/api-spec.md.

Pure functions over flight log entries: nothing here reads or stores anything.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Literal

from app.models.fleet import AircraftFlightEntry

FLEET_AIRCRAFT_ID = 11
LIFT_MULTIPLIER = "200000"
NO_LIFT_MULTIPLIER = "150000"
WINDOW = timedelta(hours=72)
# The log is cut by departure time, so read further back than the window.
READ_MARGIN = timedelta(hours=24)
REJECTED = 2


@dataclass(frozen=True, slots=True)
class Participant:
    if_user_id: str
    control_seconds: float


def participants(flight: AircraftFlightEntry) -> list[Participant]:
    """The one or two pilots of a flight; Pilot 1 was in control first."""
    seconds: dict[str, float] = {}
    started: dict[str, float] = {}
    for period in flight.pilot_flight_times:
        uid = period.user_id.lower()
        seconds[uid] = seconds.get(uid, 0.0) + period.flight_time_seconds
        if period.start_seconds is not None:
            started[uid] = min(period.start_seconds, started.get(uid, period.start_seconds))
    for member in flight.crew:
        seconds.setdefault(member.user_id.lower(), 0.0)
    order = list(seconds)
    longest = sorted(order, key=lambda uid: -seconds[uid])[:2]
    longest.sort(key=lambda uid: (started.get(uid, float("inf")), order.index(uid)))
    return [Participant(uid, seconds[uid]) for uid in longest]


def total_minutes(flight: AircraftFlightEntry) -> int:
    """Whole minutes, rounded half up."""
    return (round(flight.flight_time_minutes * 60) + 30) // 60


def split_minutes(total: int, pilots: int) -> list[int]:
    """Half each for two pilots, the odd minute to Pilot 1."""
    if pilots < 2:
        return [total]
    return [total - total // 2, total // 2]


def hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def ended_at(flight: AircraftFlightEntry) -> datetime | None:
    return flight.actual_arrival_utc or flight.actual_departure_utc


def is_completed(flight: AircraftFlightEntry) -> bool:
    return bool(flight.flight_id) and flight.status == "Completed" and ended_at(flight) is not None


def blocker(flight: AircraftFlightEntry) -> Literal["no_route", "no_flight_time"] | None:
    for icao in (flight.origin_icao, flight.destination_icao):
        if len(icao or "") != 4:
            return "no_route"
    return None if total_minutes(flight) > 0 else "no_flight_time"


def multipliers(members: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """IF user ID to multiplier, for the members with an active lift."""
    lifted: dict[str, str] = {}
    for member in members:
        uid = str(member.get("userId") or "").strip().lower()
        if uid and int(member.get("activeLifts") or 0) > 0:
            lifted[uid] = LIFT_MULTIPLIER
    return lifted


def _plain(value: Any) -> str:
    return str(value or "").upper().replace("-", "").replace(" ", "")


def _same_route(pirep: Mapping[str, Any], flight: AircraftFlightEntry) -> bool:
    return (_plain(pirep.get("departure")), _plain(pirep.get("arrival"))) == (
        _plain(flight.origin_icao),
        _plain(flight.destination_icao),
    )


def _for_airframe(pirep: Mapping[str, Any], registration: str) -> bool:
    number = _plain(pirep.get("flightnum"))
    if number == _plain(registration):
        return True
    # Oryxie files listed flights as FLEET.
    return number == "FLEET" and pirep.get("aircraftid") == FLEET_AIRCRAFT_ID


def _pirep_date(pirep: Mapping[str, Any]) -> date | None:
    value = pirep.get("date")
    if isinstance(value, datetime):
        return value.date()
    return value if isinstance(value, date) else None


def match_pireps(
    flights: Sequence[tuple[str, AircraftFlightEntry]],
    pireps: Sequence[Mapping[str, Any]],
) -> tuple[set[str], set[str]]:
    """For one pilot: the flight IDs already filed, and those with a similar PIREP.

    ``flights`` are (registration, entry) pairs. Each PIREP covers one flight:
    first by exact date, then one dated a day later (OryxOps booking PIREPs
    carry the day they were filed).
    """
    live = [p for p in pireps if p.get("status") != REJECTED]
    oldest_first = sorted(flights, key=lambda item: ended_at(item[1]))  # type: ignore[arg-type, return-value]
    used: set[int] = set()
    filed: set[str] = set()
    for days_later in (0, 1):
        for registration, flight in oldest_first:
            if flight.flight_id in filed:
                continue
            day = ended_at(flight).date() + timedelta(days=days_later)  # type: ignore[union-attr]
            for index, pirep in enumerate(live):
                if (
                    index not in used
                    and _pirep_date(pirep) == day
                    and _same_route(pirep, flight)
                    and _for_airframe(pirep, registration)
                ):
                    used.add(index)
                    filed.add(str(flight.flight_id))
                    break
    similar = {
        str(flight.flight_id)
        for registration, flight in oldest_first
        if flight.flight_id not in filed
        and any(
            index not in used
            and _pirep_date(pirep) == ended_at(flight).date()  # type: ignore[union-attr]
            and _same_route(pirep, flight)
            and not _for_airframe(pirep, registration)
            for index, pirep in enumerate(live)
        )
    }
    return filed, similar
