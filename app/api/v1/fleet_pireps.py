"""Live Fleet PIREP endpoints (GATE-14 / docs/api-spec.md).

The flight log comes from the shared in-memory cache of GATE-12 and is never
stored or logged here.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, date, datetime
from typing import Annotated, Any, Protocol

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi import status as http_status

from app.api.v1.fleet import get_app_cache, get_server_token_provider
from app.api.v1.fleet_flights import (
    AircraftFlightsProvider,
    cached_roster,
    get_aircraft_flights_provider,
    make_page_fetcher,
)
from app.api.v1.pireps import CrewCenterPirepProvider, get_crew_center_manager
from app.config import Settings, get_settings
from app.core.cache import AsyncTTLCache
from app.core.exceptions import CrewCenterAPIError, current_iso_timestamp, get_request_id
from app.core.security import CallerContext, get_current_token, require_scope
from app.models.fleet import AircraftFlightEntry
from app.models.fleet_pirep import (
    FleetPirepFileData,
    FleetPirepFileRequest,
    FleetPirepFileResponse,
    FleetPirepFlight,
    FleetPirepFlightsData,
    FleetPirepFlightsResponse,
    FleetPirepPilot,
    FleetPirepResult,
)
from app.models.health import ResponseMeta
from app.models.oauth import IFLiveTokensModel
from app.services import fleet_pirep as rules
from app.services.aircraft_flights import (
    FLEET_FLIGHTS_PAGE_SIZE,
    clamp_flight_log_ttl,
    collect_fleet_flights,
)
from app.services.token_manager import ServerTokenProvider, TokenManager
from app.upstream.database import DatabaseManager
from app.upstream.if_v3_client import IFLiveClient

logger = logging.getLogger("oryxgate.api.fleet_pireps")

router = APIRouter(prefix="/pireps/fleet", tags=["PIREPs"])

MEMBERS_CACHE_KEY = "upstream:v3:org_members_lifts"
MIN_MEMBERS_TTL_SECONDS = 300.0


class FleetPirepStore(Protocol):
    """VA pilots, their PIREPs and the organization members."""

    async def pilots_by_if_user_ids(self, if_user_ids: list[str]) -> dict[str, dict[str, Any]]: ...

    async def pireps_since(self, pilot_ids: list[int], since: date) -> list[dict[str, Any]]: ...

    async def organization_members(self) -> list[dict[str, Any]]: ...


class _DefaultFleetPirepStore:
    def __init__(
        self,
        settings: Settings,
        db: DatabaseManager,
        server_token_provider: ServerTokenProvider | None,
        cooldowns: dict[int, float],
    ) -> None:
        self._settings = settings
        self._db = db
        self._server_token_provider = server_token_provider
        self._cooldowns = cooldowns

    async def pilots_by_if_user_ids(self, if_user_ids: list[str]) -> dict[str, dict[str, Any]]:
        if not if_user_ids:
            return {}
        marks = ", ".join(["%s"] * len(if_user_ids))
        rows = await self._db.fetch_all(
            "SELECT id, callsign, name, ifuserid FROM pilots "
            f"WHERE status = 1 AND ifuserid IN ({marks})",
            tuple(if_user_ids),
        )
        return {str(row["ifuserid"]).strip().lower(): row for row in rows}

    async def pireps_since(self, pilot_ids: list[int], since: date) -> list[dict[str, Any]]:
        if not pilot_ids:
            return []
        marks = ", ".join(["%s"] * len(pilot_ids))
        return await self._db.fetch_all(
            "SELECT pilotid, flightnum, departure, arrival, date, aircraftid, status "
            f"FROM pireps WHERE pilotid IN ({marks}) AND date >= %s",
            (*pilot_ids, since),
        )

    async def organization_members(self) -> list[dict[str, Any]]:
        token_manager = TokenManager(
            IFLiveTokensModel(self._db),
            client_id=self._settings.if_client_id,
            client_secret=(
                self._settings.if_client_secret.get_secret_value()
                if self._settings.if_client_secret is not None
                else None
            ),
            auth_base_url=self._settings.if_auth_base_url,
            cooldowns=self._cooldowns,
        )
        async with IFLiveClient(
            token_manager,
            organization_id=self._settings.if_organization_id,
            server_token_provider=self._server_token_provider,
        ) as if_client:
            return await if_client.list_organization_members()


async def get_fleet_pirep_store(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
) -> AsyncIterator[FleetPirepStore]:
    cooldowns: dict[int, float] | None = getattr(request.app.state, "if_token_cooldowns", None)
    if cooldowns is None:
        cooldowns = {}
        request.app.state.if_token_cooldowns = cooldowns
    db = DatabaseManager(settings)
    await db.connect()
    try:
        yield _DefaultFleetPirepStore(
            settings, db, get_server_token_provider(request, settings), cooldowns
        )
    finally:
        await db.close()


async def _multipliers(
    store: FleetPirepStore, cache: AsyncTTLCache, settings: Settings
) -> tuple[dict[str, str], bool]:
    """Lifted members, and whether the lookup worked (without it everyone gets 1.5x)."""
    try:
        lookup = await cache.get_or_fetch(
            MEMBERS_CACHE_KEY,
            store.organization_members,
            ttl=max(MIN_MEMBERS_TTL_SECONDS, float(settings.cache_ttl_roster)),
        )
    except Exception as exc:
        logger.warning("Lift lookup failed: %s", exc)
        return {}, False
    return rules.multipliers(lookup.value), True


async def _describe(
    flights: Sequence[tuple[str, str, AircraftFlightEntry]],
    store: FleetPirepStore,
    lifted: dict[str, str],
) -> list[FleetPirepFlight]:
    """What would be filed for each (aircraft_id, registration, completed entry)."""
    crews = [rules.participants(flight) for _, _, flight in flights]
    pilots = await store.pilots_by_if_user_ids(
        sorted({p.if_user_id for crew in crews for p in crew})
    )
    if not flights:
        return []
    since = min(rules.ended_at(flight).date() for _, _, flight in flights)  # type: ignore[union-attr]
    pireps = await store.pireps_since([int(row["id"]) for row in pilots.values()], since)

    matches: dict[str, tuple[set[str], set[str]]] = {}
    for uid, row in pilots.items():
        own = [
            (registration, flight)
            for (_, registration, flight), crew in zip(flights, crews, strict=True)
            if any(p.if_user_id == uid for p in crew)
        ]
        matches[uid] = rules.match_pireps(own, [p for p in pireps if p["pilotid"] == row["id"]])

    described = []
    for (aircraft_id, registration, flight), crew in zip(flights, crews, strict=True):
        total = rules.total_minutes(flight)
        flight_id = str(flight.flight_id)
        shares = []
        for pilot, minutes in zip(crew, rules.split_minutes(total, len(crew)), strict=False):
            linked = pilots.get(pilot.if_user_id)
            filed, similar = matches.get(pilot.if_user_id, (set(), set()))
            multiplier = lifted.get(pilot.if_user_id, rules.NO_LIFT_MULTIPLIER)
            shares.append(
                FleetPirepPilot(
                    if_user_id=pilot.if_user_id,
                    pilot_id=int(linked["id"]) if linked else None,
                    callsign=linked.get("callsign") if linked else None,
                    name=linked.get("name") if linked else None,
                    control_seconds=pilot.control_seconds,
                    flight_time=rules.hhmm(minutes),
                    multiplier=multiplier,
                    has_active_lift=multiplier == rules.LIFT_MULTIPLIER,
                    status="not_linked"
                    if linked is None
                    else "filed"
                    if flight_id in filed
                    else "ready",
                    similar_pirep=flight_id in similar,
                )
            )
        described.append(
            FleetPirepFlight(
                aircraft_id=aircraft_id,
                flight_id=flight_id,
                registration=registration,
                departure=flight.origin_icao,
                arrival=flight.destination_icao,
                date=rules.ended_at(flight).date(),  # type: ignore[union-attr]
                departed_at=flight.actual_departure_utc,
                arrived_at=flight.actual_arrival_utc,
                total_time=rules.hhmm(total),
                blocker=rules.blocker(flight),
                pilots=shares,
            )
        )
    return described


def _recent(flight: FleetPirepFlight) -> bool:
    ended = flight.arrived_at or flight.departed_at
    return ended is not None and ended >= datetime.now(UTC) - rules.WINDOW


async def _completed_flights(
    if_user_id: str,
    roster: list[dict[str, Any]],
    settings: Settings,
    cache: AsyncTTLCache,
    provider: AircraftFlightsProvider,
) -> tuple[list[tuple[str, str, AircraftFlightEntry]], bool]:
    """This user's completed flights on the given aircraft, and whether all were read."""
    fetch_page = make_page_fetcher(
        cache,
        provider,
        page_size=FLEET_FLIGHTS_PAGE_SIZE,
        ttl=clamp_flight_log_ttl(float(settings.cache_ttl_flight_log)),
    )
    collection = await collect_fleet_flights(
        roster, fetch_page, since=datetime.now(UTC) - rules.WINDOW - rules.READ_MARGIN
    )
    user = if_user_id.strip().lower()
    found = [
        (aircraft.aircraft_id, aircraft.registration, flight)
        for aircraft in collection.aircraft
        if aircraft.registration
        for flight in aircraft.flights
        if rules.is_completed(flight)
        and any(p.if_user_id == user for p in rules.participants(flight))
    ]
    return found, not collection.missing


def _meta(request: Request) -> ResponseMeta:
    return ResponseMeta(timestamp=current_iso_timestamp(), request_id=get_request_id(request))


@router.get(
    "/flights",
    response_model=FleetPirepFlightsResponse,
    summary="Completed Flights to PIREP",
)
async def list_fleet_pirep_flights(
    request: Request,
    if_user_id: Annotated[str, Query(min_length=1)],
    _caller: Annotated[CallerContext, Depends(get_current_token)],
    settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    provider: Annotated[AircraftFlightsProvider, Depends(get_aircraft_flights_provider)],
    store: Annotated[FleetPirepStore, Depends(get_fleet_pirep_store)],
) -> FleetPirepFlightsResponse:
    """A pilot's completed flights of the last 72 hours, with what would be filed."""
    roster = await cached_roster(cache, provider, settings)
    found, complete = await _completed_flights(if_user_id, roster.value, settings, cache, provider)
    lifted, lift_check_ok = await _multipliers(store, cache, settings) if found else ({}, True)
    flights = [f for f in await _describe(found, store, lifted) if _recent(f)]
    flights.sort(key=lambda f: f.arrived_at or f.departed_at, reverse=True)  # type: ignore[arg-type, return-value]
    return FleetPirepFlightsResponse(
        data=FleetPirepFlightsData(complete=complete, lift_check_ok=lift_check_ok, flights=flights),
        meta=_meta(request),
    )


def _flight_lock(request: Request, flight_id: str) -> asyncio.Lock:
    locks: dict[str, asyncio.Lock] | None = getattr(request.app.state, "fleet_pirep_locks", None)
    if locks is None:
        locks = {}
        request.app.state.fleet_pirep_locks = locks
    return locks.setdefault(flight_id, asyncio.Lock())


async def _submit(
    cc_manager: CrewCenterPirepProvider, flight: FleetPirepFlight, pilot: FleetPirepPilot
) -> FleetPirepResult:
    result = FleetPirepResult(
        pilot_id=pilot.pilot_id,
        callsign=pilot.callsign,
        status="not_linked" if pilot.status == "not_linked" else "already_filed",
        flight_time=pilot.flight_time,
        multiplier=pilot.multiplier,
    )
    if pilot.status != "ready" or pilot.pilot_id is None:
        return result
    try:
        response = await cc_manager.submit_pirep(
            pilot_id=pilot.pilot_id,
            flight_num=flight.registration,
            departure=str(flight.departure).upper(),
            arrival=str(flight.arrival).upper(),
            flight_time=pilot.flight_time,
            date=flight.date.isoformat(),
            aircraft_id=rules.FLEET_AIRCRAFT_ID,
            fuel_used=0,
            multiplier=pilot.multiplier,
        )
    except CrewCenterAPIError as exc:
        return result.model_copy(update={"status": "failed", "message": str(exc)})
    except Exception:
        logger.exception("PIREP submission failed for pilot %s", pilot.pilot_id)
        return result.model_copy(
            update={"status": "failed", "message": "Crew Center could not be reached."}
        )
    ok = int(response.get("status", 0)) == 0
    return result.model_copy(
        update={"status": "filed" if ok else "failed", "message": response.get("message")}
    )


@router.post("", response_model=FleetPirepFileResponse, summary="File a Live Fleet PIREP")
async def file_fleet_pirep(
    body: FleetPirepFileRequest,
    request: Request,
    _caller: Annotated[CallerContext, Depends(require_scope("write"))],
    settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    provider: Annotated[AircraftFlightsProvider, Depends(get_aircraft_flights_provider)],
    store: Annotated[FleetPirepStore, Depends(get_fleet_pirep_store)],
    cc_manager: Annotated[CrewCenterPirepProvider, Depends(get_crew_center_manager)],
) -> FleetPirepFileResponse:
    """Submit one PIREP per pilot of a completed flight who has none yet."""
    roster = await cached_roster(cache, provider, settings)
    aircraft = [a for a in roster.value if str(a.get("id")) == body.aircraft_id]
    if not aircraft:
        raise HTTPException(http_status.HTTP_404_NOT_FOUND, "Unknown aircraft.")

    async with _flight_lock(request, body.flight_id):
        # Every pilot's flights on this aircraft, so each PIREP matches one flight.
        fetch_page = make_page_fetcher(
            cache,
            provider,
            page_size=FLEET_FLIGHTS_PAGE_SIZE,
            ttl=clamp_flight_log_ttl(float(settings.cache_ttl_flight_log)),
        )
        collection = await collect_fleet_flights(
            aircraft, fetch_page, since=datetime.now(UTC) - rules.WINDOW - rules.READ_MARGIN
        )
        if not collection.aircraft:
            raise HTTPException(
                http_status.HTTP_503_SERVICE_UNAVAILABLE,
                "The flight log could not be read. Try again in a minute.",
            )
        log = collection.aircraft[0]
        entries = [
            (log.aircraft_id, str(log.registration), flight)
            for flight in log.flights
            if rules.is_completed(flight)
        ]
        target = next((f for _, _, f in entries if f.flight_id == body.flight_id), None)
        if target is None or rules.ended_at(target) < datetime.now(UTC) - rules.WINDOW:  # type: ignore[operator]
            raise HTTPException(
                http_status.HTTP_404_NOT_FOUND,
                "No such completed flight in the last 72 hours.",
            )
        user = body.if_user_id.strip().lower()
        if all(p.if_user_id != user for p in rules.participants(target)):
            raise HTTPException(
                http_status.HTTP_403_FORBIDDEN, "Only a pilot of the flight can file it."
            )
        if rules.blocker(target):
            raise HTTPException(
                http_status.HTTP_422_UNPROCESSABLE_CONTENT,
                "The flight log has no route or flight time for this flight.",
            )
        lifted, _ = await _multipliers(store, cache, settings)
        described = await _describe(entries, store, lifted)
        flight = next(f for f in described if f.flight_id == body.flight_id)
        results = [await _submit(cc_manager, flight, pilot) for pilot in flight.pilots]

    return FleetPirepFileResponse(data=FleetPirepFileData(results=results), meta=_meta(request))
