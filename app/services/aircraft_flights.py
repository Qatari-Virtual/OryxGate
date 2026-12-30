"""Per-aircraft and whole-fleet flight log reads over IF v3 (GATE-12 / issue #108).

Infinite Flight's usage and data rules forbid storing or accumulating flight
history: flight log responses live only in the in-memory ``AsyncTTLCache`` —
latest response per request, kept between ``FLIGHT_LOG_TTL_MIN_SECONDS`` (5
minutes) and ``FLIGHT_LOG_TTL_MAX_SECONDS`` (1 hour) — and are never written to
a database, file, or log, and never fetched by a background task.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.cache import CacheLookupResult
from app.core.exceptions import IFLiveAuthError, IFLiveRateLimitError
from app.models.fleet import (
    AircraftFlightEntry,
    FleetAircraftFlights,
    MissingAircraftInfo,
    PilotFlightTimeEntry,
)
from app.models.oauth import normalize_utc_datetime

logger = logging.getLogger("oryxgate.services.aircraft_flights")

__all__ = [
    "DEFAULT_MAX_PAGES_PER_AIRCRAFT",
    "FLEET_FLIGHTS_MAX_CONCURRENCY",
    "FLEET_FLIGHTS_PAGE_SIZE",
    "FLIGHT_LOG_TTL_MAX_SECONDS",
    "FLIGHT_LOG_TTL_MIN_SECONDS",
    "AircraftFlightLogRead",
    "FleetFlightsCollection",
    "clamp_flight_log_ttl",
    "collect_fleet_flights",
    "normalize_flight_entry",
    "normalize_flight_page",
    "normalize_flight_status",
    "read_aircraft_flights",
    "roster_flight_targets",
]

# IF data rules: a cache entry for flight log data must live at least 5 minutes
# (the minimum interval for historical endpoints) and be discarded after 1 hour.
FLIGHT_LOG_TTL_MIN_SECONDS = 300.0
# Below one hour, so an entry plus one prune interval never outlives the hour.
FLIGHT_LOG_TTL_MAX_SECONDS = 3540.0
FLIGHT_LOG_PRUNE_SECONDS = 30.0
FLIGHT_LOG_CACHE_PREFIX = "fleet:flights:log:"

# The upstream endpoint serves at most 100 flights per request.
FLEET_FLIGHTS_PAGE_SIZE = 100

# A whole-fleet sweep reads one aircraft's log newest first and stops at the
# window start; this cap bounds the walk when `since` is older than the log.
DEFAULT_MAX_PAGES_PER_AIRCRAFT = 10

# Spread flight log requests over the signed-in admin logins while keeping
# live telemetry first (mirrors the breadcrumb Semaphore(2) throttling rule).
FLEET_FLIGHTS_MAX_CONCURRENCY = 2

_FLIGHT_STATUS_MAP = {"0": "Active", "1": "Completed", "2": "Cancelled"}

FlightPageFetcher = Callable[[str, int], Awaitable[CacheLookupResult[dict[str, Any]]]]
UtcClock = Callable[[], datetime]


def clamp_flight_log_ttl(raw_ttl: float) -> float:
    """Clamp a configured flight log TTL into the IF data-rule window (5-60 min)."""
    return float(min(FLIGHT_LOG_TTL_MAX_SECONDS, max(FLIGHT_LOG_TTL_MIN_SECONDS, raw_ttl)))


def normalize_flight_status(raw: Any) -> str | None:
    """Normalize an IF v3 AircraftFlightStatus code to Active/Completed/Cancelled."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    mapped = _FLIGHT_STATUS_MAP.get(text)
    if mapped is not None:
        return mapped
    # Unknown future codes pass through verbatim instead of being dropped.
    return text


def _opt_str(record: Mapping[str, Any], *keys: str) -> str | None:
    for key in keys:
        val = record.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return None


def _opt_datetime(record: Mapping[str, Any], *keys: str) -> datetime | None:
    for key in keys:
        val = record.get(key)
        if val is None or (isinstance(val, str) and not val.strip()):
            continue
        try:
            return normalize_utc_datetime(val)
        except (ValueError, TypeError):
            continue
    return None


def _opt_float(record: Mapping[str, Any], *keys: str) -> float:
    for key in keys:
        val = record.get(key)
        if isinstance(val, bool):
            continue
        if isinstance(val, int | float):
            return float(val)
        if isinstance(val, str) and val.strip():
            try:
                return float(val)
            except ValueError:
                continue
    return 0.0


def _opt_float_or_none(record: Mapping[str, Any], *keys: str) -> float | None:
    for key in keys:
        val = record.get(key)
        if val is None:
            continue
        if isinstance(val, bool):
            continue
        if isinstance(val, int | float):
            return float(val)
        if isinstance(val, str) and val.strip():
            try:
                return float(val)
            except ValueError:
                continue
    return None


def normalize_flight_page(raw: Any) -> dict[str, Any]:
    """Normalize an IF v3 Page envelope for a flight log request.

    Accepts the extracted ``result`` dict of
    ``GET /live/aircraft/{aircraftId}/flights`` and returns
    ``{items, page, page_size, total_count, total_pages}`` with safe defaults.
    """
    page_dict = raw if isinstance(raw, Mapping) else {}

    def _nonneg_int(key: str) -> int:
        val = page_dict.get(key)
        if isinstance(val, bool) or not isinstance(val, int | float) or val < 0:
            return 0
        return int(val)

    raw_items = page_dict.get("items")
    items = (
        [item for item in raw_items if isinstance(item, Mapping)]
        if isinstance(raw_items, list)
        else []
    )
    return {
        "items": items,
        "page": _nonneg_int("page") or 1,
        "page_size": _nonneg_int("pageSize") or FLEET_FLIGHTS_PAGE_SIZE,
        "total_count": _nonneg_int("totalCount"),
        "total_pages": _nonneg_int("totalPages") or 1,
    }


def _crew_members(raw: Any) -> list[Any]:
    return [m for m in raw if isinstance(m, Mapping)] if isinstance(raw, list) else []


def normalize_flight_entry(
    raw: Mapping[str, Any],
    *,
    registration: str | None,
) -> AircraftFlightEntry:
    """Map a raw IF v3 ``AircraftFlight`` dict to the gateway flight log contract."""
    crew = []
    for member in _crew_members(raw.get("crew")):
        user_id = _opt_str(member, "userId", "user_id")
        if user_id:
            crew.append(
                {
                    "user_id": user_id,
                    "username": _opt_str(member, "username"),
                }
            )

    pilot_flight_times: list[PilotFlightTimeEntry] = []
    for period in _crew_members(raw.get("pilotFlightTimes")):
        user_id = _opt_str(period, "userId", "user_id")
        if user_id:
            pilot_flight_times.append(
                PilotFlightTimeEntry(
                    user_id=user_id,
                    username=_opt_str(period, "username"),
                    flight_time_seconds=_opt_float(
                        period, "flightTimeSeconds", "flight_time_seconds"
                    ),
                    start_seconds=_opt_float_or_none(period, "startSeconds", "start_seconds"),
                    end_seconds=_opt_float_or_none(period, "endSeconds", "end_seconds"),
                )
            )

    return AircraftFlightEntry(
        flight_id=_opt_str(raw, "id", "flightId", "flight_id"),
        registration=registration,
        callsign=_opt_str(raw, "callsign"),
        origin_icao=_opt_str(raw, "originIcao", "origin_icao"),
        destination_icao=_opt_str(raw, "destinationIcao", "destination_icao"),
        actual_departure_utc=_opt_datetime(raw, "actualDepartureUtc", "actual_departure_utc"),
        actual_arrival_utc=_opt_datetime(raw, "actualArrivalUtc", "actual_arrival_utc"),
        status=normalize_flight_status(raw.get("status")),
        flight_time_minutes=_opt_float(raw, "flightTimeMinutes", "flight_time_minutes"),
        crew=crew,  # type: ignore[arg-type]
        pilot_flight_times=pilot_flight_times,
    )


def _window_anchor(raw: Mapping[str, Any]) -> datetime | None:
    """Return the time that orders a leg in the log: departure, else arrival."""
    departure = _opt_datetime(raw, "actualDepartureUtc", "actual_departure_utc")
    if departure is not None:
        return departure
    return _opt_datetime(raw, "actualArrivalUtc", "actual_arrival_utc")


@dataclass(slots=True)
class AircraftFlightLogRead:
    """Result of reading one aircraft's flight log inside a window."""

    flights: list[AircraftFlightEntry] = field(default_factory=list)
    fetched_at: datetime | None = None
    stopped_at_since: bool = False
    page_limit_reached: bool = False
    pages_read: int = 0


@dataclass(slots=True)
class FleetFlightsCollection:
    """Result of sweeping the whole roster's flight logs inside a window."""

    aircraft: list[FleetAircraftFlights] = field(default_factory=list)
    missing: list[MissingAircraftInfo] = field(default_factory=list)
    oldest_fetched_at: datetime | None = None


async def read_aircraft_flights(
    fetch_page: FlightPageFetcher,
    *,
    aircraft_id: str,
    registration: str | None,
    since: datetime,
    max_pages: int = DEFAULT_MAX_PAGES_PER_AIRCRAFT,
    now: UtcClock | None = None,
) -> AircraftFlightLogRead:
    """Read one aircraft's flight log newest first, stopping at ``since``.

    Each (aircraft, page) response comes from the shared in-memory cache via
    ``fetch_page`` (single-flighted across concurrent callers). The walk breaks
    at the first leg older than the window, at the end of the log, or at the
    per-aircraft page cap.
    """
    now_fn: UtcClock = now or (lambda: datetime.now(UTC))
    read = AircraftFlightLogRead()
    oldest_age_seconds: float | None = None
    page = 1
    effective_max_pages = max(1, max_pages)

    while True:
        if page > effective_max_pages:
            read.page_limit_reached = True
            break

        lookup = await fetch_page(aircraft_id, page)
        read.pages_read += 1
        if oldest_age_seconds is None or lookup.age_seconds > oldest_age_seconds:
            oldest_age_seconds = lookup.age_seconds

        page_data = normalize_flight_page(lookup.value)
        for raw_item in page_data["items"]:
            anchor = _window_anchor(raw_item)
            if anchor is not None and anchor < since:
                read.stopped_at_since = True
                break
            read.flights.append(normalize_flight_entry(raw_item, registration=registration))

        if read.stopped_at_since or page >= page_data["total_pages"]:
            break
        page += 1

    if oldest_age_seconds is not None:
        read.fetched_at = now_fn() - timedelta(seconds=oldest_age_seconds)
    return read


def roster_flight_targets(roster: list[dict[str, Any]]) -> list[tuple[str, str | None]]:
    """Deterministic (aircraft_id, registration) pairs for the roster, in order."""
    targets: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for ac in roster:
        if not isinstance(ac, Mapping):
            continue
        ac_id = _opt_str(ac, "id", "aircraft_id")
        if not ac_id or ac_id in seen:
            continue
        seen.add(ac_id)
        targets.append((ac_id, _opt_str(ac, "registration")))
    return targets


async def collect_fleet_flights(
    roster: list[dict[str, Any]],
    fetch_page: FlightPageFetcher,
    *,
    since: datetime,
    max_pages: int = DEFAULT_MAX_PAGES_PER_AIRCRAFT,
    concurrency: int = FLEET_FLIGHTS_MAX_CONCURRENCY,
    now: UtcClock | None = None,
) -> FleetFlightsCollection:
    """Read every roster aircraft's flight log inside the window, on demand.

    Aircraft-level failures never fail the sweep: they land in ``missing``
    with a reason so the caller can ask again (already-read aircraft then come
    from the shared cache). A rate-limited admin pool stops the fan-out so
    live telemetry keeps its budget; ``IFLiveAuthError`` (no signed-in admin at
    all) propagates for an actionable 503.
    """
    entries = roster_flight_targets(roster)
    semaphore = asyncio.Semaphore(max(1, concurrency))
    abort = asyncio.Event()

    async def _read_one(
        aircraft_id: str,
        registration: str | None,
    ) -> (
            FleetAircraftFlights
            | MissingAircraftInfo
            | tuple[FleetAircraftFlights, MissingAircraftInfo]
        ):
        if abort.is_set():
            return MissingAircraftInfo(
                aircraft_id=aircraft_id, registration=registration, reason="rate_limited"
            )
        async with semaphore:
            if abort.is_set():
                return MissingAircraftInfo(
                    aircraft_id=aircraft_id, registration=registration, reason="rate_limited"
                )
            try:
                read = await read_aircraft_flights(
                    fetch_page,
                    aircraft_id=aircraft_id,
                    registration=registration,
                    since=since,
                    max_pages=max_pages,
                    now=now,
                )
            except IFLiveRateLimitError as exc:
                logger.warning(
                    "Flight log sweep rate-limited on %s; stopping the fan-out: %s",
                    registration or aircraft_id,
                    exc,
                )
                abort.set()
                return MissingAircraftInfo(
                    aircraft_id=aircraft_id, registration=registration, reason="rate_limited"
                )
            except IFLiveAuthError:
                raise
            except Exception as exc:
                logger.warning(
                    "Flight log read failed for %s: %s", registration or aircraft_id, exc
                )
                return MissingAircraftInfo(
                    aircraft_id=aircraft_id, registration=registration, reason="upstream_error"
                )

            entry = FleetAircraftFlights(
                aircraft_id=aircraft_id,
                registration=registration,
                count=len(read.flights),
                fetched_at=read.fetched_at,
                flights=read.flights,
            )
            if read.page_limit_reached:
                # Keep what was read; the aircraft is also reported as incomplete.
                return entry, MissingAircraftInfo(
                    aircraft_id=aircraft_id, registration=registration, reason="page_limit"
                )
            return entry

    outcomes = await asyncio.gather(
        *(_read_one(aircraft_id, registration) for aircraft_id, registration in entries),
        return_exceptions=True,
    )

    auth_error: IFLiveAuthError | None = None
    aircraft: list[FleetAircraftFlights] = []
    missing: list[MissingAircraftInfo] = []
    for index, outcome in enumerate(outcomes):
        aircraft_id, registration = entries[index]
        if isinstance(outcome, IFLiveAuthError):
            if auth_error is None:
                auth_error = outcome
            continue
        if isinstance(outcome, BaseException):
            logger.warning(
                "Unexpected error reading flight log of %s: %s",
                registration or aircraft_id,
                outcome,
            )
            missing.append(
                MissingAircraftInfo(
                    aircraft_id=aircraft_id, registration=registration, reason="upstream_error"
                )
            )
            continue
        if isinstance(outcome, tuple):
            aircraft.append(outcome[0])
            missing.append(outcome[1])
        elif isinstance(outcome, MissingAircraftInfo):
            missing.append(outcome)
        else:
            aircraft.append(outcome)

    if auth_error is not None:
        raise auth_error

    oldest_fetched_at: datetime | None = None
    for item in aircraft:
        if item.fetched_at is not None and (
            oldest_fetched_at is None or item.fetched_at < oldest_fetched_at
        ):
            oldest_fetched_at = item.fetched_at

    return FleetFlightsCollection(
        aircraft=aircraft,
        missing=missing,
        oldest_fetched_at=oldest_fetched_at,
    )
