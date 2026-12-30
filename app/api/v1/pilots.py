"""Pilot lookup, flight history, and identification REST endpoints (TASK-6.3)."""

import logging
from datetime import datetime
from typing import Annotated, Any, Protocol

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi import status as http_status

from app.api.v1.fleet import (
    LIVE_SNAPSHOT_CACHE_KEY,
    MIN_LIVE_FLIGHTS_TTL_SECONDS,
    FleetFetcher,
    _build_meta,
    get_app_cache,
    get_fleet_fetcher,
    get_server_token_provider,
)
from app.config import Settings, get_settings
from app.core.cache import AsyncTTLCache
from app.core.exceptions import current_iso_timestamp, get_request_id
from app.core.security import CallerContext, get_current_token, require_scope
from app.models.fleet import AircraftState, LiveFleetSnapshot
from app.models.health import ResponseMeta
from app.models.oauth import IFLiveTokensModel, normalize_utc_datetime
from app.models.pilot import (
    PilotCurrentFlight,
    PilotDetailData,
    PilotDetailResponse,
    PilotFlightHistoryItem,
    PilotFlightsData,
    PilotFlightsResponse,
    PilotIdentifyData,
    PilotIdentifyRequest,
    PilotIdentifyResponse,
    PilotLandingStat,
)
from app.services.token_manager import ServerTokenProvider, TokenManager
from app.upstream.database import DatabaseManager
from app.upstream.if_v3_client import IFLiveClient

logger = logging.getLogger("oryxgate.api.pilots")
MIN_USER_FLIGHTS_TTL_SECONDS = 30.0

router = APIRouter(prefix="/pilots", tags=["Pilots"])


def _escape_like(value: str, escape_char: str = "!") -> str:
    """Escape SQL LIKE metacharacters (%, _, and the escape character itself)."""
    return (
        value.replace(escape_char, escape_char * 2)
        .replace("%", f"{escape_char}%")
        .replace("_", f"{escape_char}_")
    )


class PilotServiceProvider(Protocol):
    """Protocol for resolving/linking VA pilots in MySQL and fetching IF user flights."""

    async def find_pilot(self, identifier: str) -> dict[str, Any] | None: ...

    async def identify_pilot(
        self,
        *,
        ifc_username: str | None,
        if_user_id: str | None,
        discord_id: str | None,
    ) -> tuple[dict[str, Any], str] | None: ...

    async def get_user_flights(self, if_user_id: str) -> list[dict[str, Any]]: ...


class _DefaultPilotServiceProvider:
    """Default MySQL + IFLiveClient provider for pilot endpoints."""

    def __init__(
        self,
        *,
        settings: Settings,
        server_token_provider: ServerTokenProvider | None = None,
        cooldowns: dict[int, float] | None = None,
    ) -> None:
        self._settings = settings
        self._server_token_provider = server_token_provider
        self._cooldowns = cooldowns

    async def find_pilot(self, identifier: str) -> dict[str, Any] | None:
        raw = identifier.strip()
        if not raw:
            return None
        db = DatabaseManager(self._settings)
        await db.connect()
        try:
            if raw.isdigit():
                row = await db.fetch_one(
                    "SELECT id, callsign, name, ifc, ifuserid, discordid, status "
                    "FROM pilots WHERE id = %s OR discordid = %s LIMIT 1",
                    (int(raw), raw),
                )
                if row is not None:
                    return row
            return await db.fetch_one(
                "SELECT id, callsign, name, ifc, ifuserid, discordid, status "
                "FROM pilots WHERE ifuserid = %s OR UPPER(callsign) = UPPER(%s) LIMIT 1",
                (raw, raw),
            )
        finally:
            await db.close()

    async def identify_pilot(
        self,
        *,
        ifc_username: str | None,
        if_user_id: str | None,
        discord_id: str | None,
    ) -> tuple[dict[str, Any], str] | None:
        db = DatabaseManager(self._settings)
        await db.connect()
        try:
            row: dict[str, Any] | None = None
            matched_by: str | None = None

            if if_user_id and if_user_id.strip():
                row = await db.fetch_one(
                    "SELECT id, callsign, name, ifc, ifuserid, discordid, status "
                    "FROM pilots WHERE ifuserid = %s LIMIT 1",
                    (if_user_id.strip(),),
                )
                if row is not None:
                    matched_by = "if_user_id"

            if row is None and discord_id and discord_id.strip():
                row = await db.fetch_one(
                    "SELECT id, callsign, name, ifc, ifuserid, discordid, status "
                    "FROM pilots WHERE discordid = %s LIMIT 1",
                    (discord_id.strip(),),
                )
                if row is not None:
                    matched_by = "discord_id"

            if row is None and ifc_username and ifc_username.strip():
                uname = ifc_username.strip()
                escaped_uname = _escape_like(uname)
                row = await db.fetch_one(
                    "SELECT id, callsign, name, ifc, ifuserid, discordid, status "
                    "FROM pilots WHERE LOWER(ifc) LIKE LOWER(%s) ESCAPE '!' OR LOWER(name) = LOWER(%s) LIMIT 1",
                    (f"%/u/{escaped_uname}", uname),
                )
                if row is not None:
                    matched_by = "ifc_username"

            if row is None or matched_by is None:
                return None

            # Link missing ifuserid or discordid when provided
            updates: list[str] = []
            params: list[Any] = []
            if if_user_id and if_user_id.strip() and not row.get("ifuserid"):
                updates.append("ifuserid = %s")
                params.append(if_user_id.strip())
                row["ifuserid"] = if_user_id.strip()
            if discord_id and discord_id.strip() and not row.get("discordid"):
                updates.append("discordid = %s")
                params.append(discord_id.strip())
                row["discordid"] = discord_id.strip()
            if updates:
                params.append(row["id"])
                await db.execute(
                    f"UPDATE pilots SET {', '.join(updates)} WHERE id = %s",
                    tuple(params),
                )

            return row, matched_by
        finally:
            await db.close()

    async def get_user_flights(self, if_user_id: str) -> list[dict[str, Any]]:
        db = DatabaseManager(self._settings)
        await db.connect()
        try:
            tokens_model = IFLiveTokensModel(db)
            token_manager = TokenManager(
                tokens_model,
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
                return await if_client.get_user_flights(if_user_id)
        finally:
            await db.close()


def get_pilot_provider(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
) -> PilotServiceProvider:
    """FastAPI dependency returning the pilot repository/IF provider."""
    cooldowns: dict[int, float] | None = getattr(request.app.state, "if_token_cooldowns", None)
    if cooldowns is None:
        cooldowns = {}
        request.app.state.if_token_cooldowns = cooldowns
    server_token_provider = get_server_token_provider(request, settings)
    return _DefaultPilotServiceProvider(
        settings=settings,
        server_token_provider=server_token_provider,
        cooldowns=cooldowns,
    )


def _extract_ifc_username(ifc_url_or_name: Any) -> str | None:
    if not isinstance(ifc_url_or_name, str) or not ifc_url_or_name.strip():
        return None
    text = ifc_url_or_name.strip().rstrip("/")
    if "/u/" in text:
        return text.rsplit("/u/", 1)[-1] or None
    return text


def _find_active_flight_for_pilot(
    snapshot: LiveFleetSnapshot | None,
    if_user_id: str | None,
) -> PilotCurrentFlight | None:
    if snapshot is None or not if_user_id:
        return None
    target = if_user_id.strip().lower()
    for ac in snapshot.aircraft:
        if ac.state not in (AircraftState.IN_FLIGHT, AircraftState.STOPPED):
            continue
        if ac.pilot is None or ac.pilot.user_id.strip().lower() != target:
            continue
        return PilotCurrentFlight(
            flight_id=ac.multiplayer.flight_id,
            registration=ac.registration,
            callsign=ac.multiplayer.callsign
            or (ac.active_schedule.callsign if ac.active_schedule else None),
            stopped_at_tod=ac.stopped_at_tod,
            telemetry=ac.telemetry,
        )
    return None


@router.get(
    "/{if_user_id}/flights",
    response_model=PilotFlightsResponse,
    summary="Pilot Flight History",
    description="Return recent and active Infinite Flight flights for a pilot UUID (30s cache).",
)
async def get_pilot_flights(
    if_user_id: str,
    request: Request,
    _caller: Annotated[CallerContext, Depends(get_current_token)],
    settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    provider: Annotated[PilotServiceProvider, Depends(get_pilot_provider)],
    since: Annotated[
        datetime | None,
        Query(description="ISO-8601 UTC timestamp to filter flights at or after this time"),
    ] = None,
    limit: Annotated[
        int,
        Query(ge=1, le=100, description="Maximum number of flights to return (1-100)"),
    ] = 20,
) -> PilotFlightsResponse:
    """Return cached recent and active flights for an Infinite Flight user UUID."""
    ttl = max(MIN_USER_FLIGHTS_TTL_SECONDS, float(settings.cache_ttl_positions))

    async def _fetch() -> list[dict[str, Any]]:
        return await provider.get_user_flights(if_user_id)

    lookup = await cache.get_or_fetch(
        f"upstream:v3:user_flights:{if_user_id}",
        _fetch,
        ttl=ttl,
    )

    since_utc = normalize_utc_datetime(since) if since is not None else None
    items: list[PilotFlightHistoryItem] = []
    for raw in lookup.value:
        if not isinstance(raw, dict):
            continue
        fid = str(raw.get("flightId") or raw.get("id") or "").strip()
        if not fid:
            continue
        item = PilotFlightHistoryItem(
            flight_id=fid,
            session_id=str(raw["sessionId"]) if raw.get("sessionId") else None,
            callsign=str(raw["callsign"]) if raw.get("callsign") else None,
            aircraft_id=str(raw.get("aircraftId") or raw.get("liveryId") or "") or None,
            origin_icao=str(raw.get("originAirport") or raw.get("originIcao") or "") or None,
            destination_icao=str(raw.get("destinationAirport") or raw.get("destinationIcao") or "")
            or None,
            created_at=raw.get("created") or raw.get("createdAt"),
            is_active=bool(raw.get("isActive", False)),
            has_taken_off=bool(raw.get("hasTakenOff") or raw.get("takeoffTime")),
            takeoff_at=raw.get("takeoffTime") or raw.get("takeoffAt"),
            fuel_used_kg=raw.get("fuelUsedKg")
            if isinstance(raw.get("fuelUsedKg"), int | float)
            else None,
            landing_stats=[
                PilotLandingStat.model_validate(stat)
                for stat in raw.get("landingStats") or []
                if isinstance(stat, dict)
            ],
        )
        ref_ts = item.takeoff_at or item.created_at
        if since_utc is not None and (ref_ts is None or ref_ts < since_utc):
            continue
        items.append(item)
        if len(items) >= limit:
            break

    return PilotFlightsResponse(
        success=True,
        data=PilotFlightsData(if_user_id=if_user_id, count=len(items), flights=items),
        meta=_build_meta(request, lookup),
    )


@router.post(
    "/identify",
    response_model=PilotIdentifyResponse,
    summary="Identify & Link Pilot",
    description="Identify and link a VA pilot by IFC username, IF user UUID, or Discord ID (requires write scope).",
)
async def identify_pilot(
    body: PilotIdentifyRequest,
    request: Request,
    _caller: Annotated[CallerContext, Depends(require_scope("write"))],
    provider: Annotated[PilotServiceProvider, Depends(get_pilot_provider)],
) -> PilotIdentifyResponse:
    """Identify a VA pilot record and link missing if_user_id / discord_id metadata."""
    result = await provider.identify_pilot(
        ifc_username=body.ifc_username,
        if_user_id=body.if_user_id,
        discord_id=body.discord_id,
    )
    if result is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="No matching pilot was found for the provided identifiers.",
        )
    row, matched_by = result
    return PilotIdentifyResponse(
        success=True,
        data=PilotIdentifyData(
            pilot_id=int(row["id"]),
            callsign=str(row.get("callsign") or ""),
            if_user_id=str(row["ifuserid"]) if row.get("ifuserid") else None,
            ifc_username=body.ifc_username or _extract_ifc_username(row.get("ifc")),
            matched_by=matched_by,
        ),
        meta=ResponseMeta(
            timestamp=current_iso_timestamp(),
            request_id=get_request_id(request),
        ),
    )


@router.get(
    "/{identifier}",
    response_model=PilotDetailResponse,
    summary="Pilot Lookup",
    description="Resolve a VA pilot by pilot_id, discord_id, if_user_id, or callsign with live flight status.",
)
async def get_pilot_detail(
    identifier: str,
    request: Request,
    _caller: Annotated[CallerContext, Depends(get_current_token)],
    settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    provider: Annotated[PilotServiceProvider, Depends(get_pilot_provider)],
    fleet_fetcher: Annotated[FleetFetcher, Depends(get_fleet_fetcher)],
) -> PilotDetailResponse:
    """Resolve a VA pilot and attach current live flight state if flying."""
    row = await provider.find_pilot(identifier)
    if row is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"Pilot '{identifier}' was not found.",
        )

    snapshot: LiveFleetSnapshot | None = None
    try:
        ttl = max(MIN_LIVE_FLIGHTS_TTL_SECONDS, float(settings.cache_ttl_flights))
        lookup = await cache.get_or_fetch(LIVE_SNAPSHOT_CACHE_KEY, fleet_fetcher, ttl=ttl)
        snapshot = lookup.value
    except Exception as exc:
        logger.debug("Live fleet snapshot unavailable during pilot lookup: %s", exc)

    if_uid = str(row["ifuserid"]) if row.get("ifuserid") else None
    current_flight = _find_active_flight_for_pilot(snapshot, if_uid)

    return PilotDetailResponse(
        success=True,
        data=PilotDetailData(
            pilot_id=int(row["id"]),
            callsign=str(row.get("callsign") or ""),
            name=str(row["name"]) if row.get("name") else None,
            if_user_id=if_uid,
            discord_id=str(row["discordid"]) if row.get("discordid") else None,
            is_flying=current_flight is not None,
            current_flight=current_flight,
        ),
        meta=ResponseMeta(
            timestamp=current_iso_timestamp(),
            request_id=get_request_id(request),
        ),
    )
