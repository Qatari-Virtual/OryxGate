"""Flight route breadcrumb and flight plan proxy endpoints (TASK-5.4)."""

import logging
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Protocol

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from app.api.v1.fleet import get_app_cache, get_server_token_provider
from app.config import Settings, get_settings
from app.core.cache import AsyncTTLCache, CacheLookupResult
from app.core.exceptions import current_iso_timestamp, get_request_id
from app.core.security import CallerContext, get_current_token
from app.models.health import ResponseMeta
from app.models.oauth import IFLiveTokensModel
from app.services.corridor_scorer import is_null_island
from app.services.token_manager import ServerTokenProvider, TokenManager
from app.upstream.database import DatabaseManager
from app.upstream.if_v3_client import IFLiveClient

MIN_ROUTE_TTL_SECONDS = 60.0
MIN_FLIGHTS_TTL_SECONDS = 20.0
logger = logging.getLogger("oryxgate.api.flights")


class RouteBreadcrumbPoint(BaseModel):
    """Single chronological position report along a flight's flown route."""

    latitude: float = Field(..., ge=-90.0, le=90.0)
    longitude: float = Field(..., ge=-180.0, le=180.0)
    altitude: float = 0.0
    track: float = 0.0
    ground_speed: float = 0.0
    date: str | None = None


class FlightRouteData(BaseModel):
    """Data payload for GET /api/v1/flights/{flight_id}/route."""

    flight_id: str
    session_id: str
    count: int
    points: list[RouteBreadcrumbPoint] = Field(default_factory=list)


class FlightRouteResponse(BaseModel):
    """Standard response envelope for GET /api/v1/flights/{flight_id}/route."""

    success: bool = True
    data: FlightRouteData
    meta: ResponseMeta


class FlightPlanItemNode(BaseModel):
    """Cleaned flight plan waypoint or procedure node."""

    name: str
    type: int = 0
    identifier: str | None = None
    altitude: int = -1
    latitude: float | None = Field(default=None, ge=-90.0, le=90.0)
    longitude: float | None = Field(default=None, ge=-180.0, le=180.0)
    children: list["FlightPlanItemNode"] = Field(default_factory=list)


class FlightPlanData(BaseModel):
    """Data payload for GET /api/v1/flights/{flight_id}/flightplan."""

    flight_id: str
    session_id: str
    flight_plan_id: str | None = None
    flight_plan_type: int | None = None
    last_update: str | None = None
    waypoints: list[str] = Field(default_factory=list)
    items: list[FlightPlanItemNode] = Field(default_factory=list)


class FlightPlanResponse(BaseModel):
    """Standard response envelope for GET /api/v1/flights/{flight_id}/flightplan."""

    success: bool = True
    data: FlightPlanData
    meta: ResponseMeta


class FlightUpstreamProvider(Protocol):
    """Upstream provider interface for resolving sessions, routes, and flight plans."""

    async def resolve_session_id(self, flight_id: str) -> str | None: ...

    async def get_route(self, session_id: str, flight_id: str) -> list[dict[str, Any]]: ...

    async def get_flight_plan(self, session_id: str, flight_id: str) -> dict[str, Any]: ...


class _DefaultFlightUpstreamProvider:
    """Default IFLiveClient-backed provider with shared AsyncTTLCache session lookup."""

    def __init__(
        self,
        settings: Settings,
        cache: AsyncTTLCache,
        *,
        cooldowns: dict[int, float] | None = None,
        server_token_provider: ServerTokenProvider | None = None,
    ) -> None:
        self._settings = settings
        self._cache = cache
        self._cooldowns = cooldowns
        self._server_token_provider = server_token_provider

    async def _run_with_client(
        self,
        fn: Callable[[IFLiveClient], Awaitable[Any]],
    ) -> Any:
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
                return await fn(if_client)
        finally:
            await db.close()

    async def resolve_session_id(self, flight_id: str) -> str | None:
        async def _lookup(if_client: IFLiveClient) -> str | None:
            sessions_res = await self._cache.get_or_fetch(
                "upstream:v2:sessions",
                if_client.get_sessions,
                ttl=max(600.0, float(self._settings.cache_ttl_sessions)),
            )
            for session in sessions_res.value:
                sid = str(session.get("id") or session.get("sessionId") or "")
                if not sid:
                    continue

                async def _fetch_flights(session_id: str = sid) -> list[dict[str, Any]]:
                    return await if_client.get_flights(session_id)

                try:
                    flights_res = await self._cache.get_or_fetch(
                        f"upstream:v2:flights:{sid}",
                        _fetch_flights,
                        ttl=max(
                            MIN_FLIGHTS_TTL_SECONDS, float(self._settings.cache_ttl_flights)
                        ),
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to fetch flights for session %s during flight lookup: %s",
                        sid,
                        exc,
                    )
                    continue
                target_fid = flight_id.strip().lower()
                for flight in flights_res.value:
                    fid = str(
                        flight.get("flightId") or flight.get("id") or flight.get("flight_id") or ""
                    ).strip().lower()
                    if fid == target_fid:
                        return sid
            return None

        result: str | None = await self._run_with_client(_lookup)
        return result

    async def get_route(self, session_id: str, flight_id: str) -> list[dict[str, Any]]:
        async def _fetch(if_client: IFLiveClient) -> list[dict[str, Any]]:
            return await if_client.get_flight_route(session_id, flight_id)

        result: list[dict[str, Any]] = await self._run_with_client(_fetch)
        return result

    async def get_flight_plan(self, session_id: str, flight_id: str) -> dict[str, Any]:
        async def _fetch(if_client: IFLiveClient) -> dict[str, Any]:
            return await if_client.get_flight_plan(session_id, flight_id)

        result: dict[str, Any] = await self._run_with_client(_fetch)
        return result


def get_flight_upstream_provider(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
) -> FlightUpstreamProvider:
    """FastAPI dependency returning the upstream flight data provider."""
    cooldowns: dict[int, float] | None = getattr(request.app.state, "if_token_cooldowns", None)
    if cooldowns is None:
        cooldowns = {}
        request.app.state.if_token_cooldowns = cooldowns
    return _DefaultFlightUpstreamProvider(
        settings=settings,
        cache=cache,
        cooldowns=cooldowns,
        server_token_provider=get_server_token_provider(request, settings),
    )


def _valid_coords(lat_raw: Any, lon_raw: Any) -> tuple[float, float] | None:
    """Validate and filter Null Island / out-of-bounds coordinates."""
    if lat_raw is None or lon_raw is None:
        return None
    if isinstance(lat_raw, bool) or isinstance(lon_raw, bool):
        return None
    try:
        lat = float(lat_raw)
        lon = float(lon_raw)
    except (TypeError, ValueError):
        return None
    if is_null_island(lat, lon):
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return lat, lon


def _filter_route_points(raw_points: list[dict[str, Any]]) -> list[RouteBreadcrumbPoint]:
    """Convert raw IF v3 PositionReports into validated, Null-Island-filtered points."""
    cleaned: list[RouteBreadcrumbPoint] = []
    for pt in raw_points:
        coords = _valid_coords(pt.get("latitude"), pt.get("longitude"))
        if coords is None:
            continue
        lat, lon = coords
        cleaned.append(
            RouteBreadcrumbPoint(
                latitude=lat,
                longitude=lon,
                altitude=float(pt.get("altitude") or 0.0),
                track=float(pt.get("track") or pt.get("heading") or 0.0),
                ground_speed=max(
                    0.0,
                    float(pt.get("groundSpeed") or pt.get("ground_speed") or pt.get("speed") or 0.0),
                ),
                date=str(pt["date"]) if pt.get("date") is not None else None,
            )
        )
    return cleaned


def _filter_flight_plan_items(raw_items: Any) -> list[FlightPlanItemNode]:
    """Recursively convert FlightPlanItems while filtering Null Island coordinate artifacts."""
    if not isinstance(raw_items, list):
        return []
    cleaned: list[FlightPlanItemNode] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        children = _filter_flight_plan_items(item.get("children"))
        raw_loc = item.get("location")
        loc: dict[str, Any] = raw_loc if isinstance(raw_loc, dict) else item
        coords = _valid_coords(loc.get("latitude"), loc.get("longitude"))
        if coords is None and not children:
            continue
        cleaned.append(
            FlightPlanItemNode(
                name=str(item.get("name") or item.get("identifier") or ""),
                type=int(item.get("type") or 0),
                identifier=str(item["identifier"]) if item.get("identifier") is not None else None,
                altitude=int(item["altitude"]) if item.get("altitude") is not None else -1,
                latitude=coords[0] if coords is not None else None,
                longitude=coords[1] if coords is not None else None,
                children=children,
            )
        )
    return cleaned


def _build_meta(request: Request, lookup: CacheLookupResult[Any]) -> ResponseMeta:
    return ResponseMeta(
        cached=lookup.status in ("hit", "stale"),
        cache_age_seconds=round(lookup.age_seconds, 3),
        timestamp=current_iso_timestamp(),
        request_id=get_request_id(request),
    )


async def _resolve_session(
    provider: FlightUpstreamProvider,
    flight_id: str,
    session_id: str | None,
) -> str:
    if session_id and session_id.strip():
        return session_id.strip()
    resolved = await provider.resolve_session_id(flight_id)
    if not resolved:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Active flight '{flight_id}' not found in any multiplayer session",
        )
    return resolved


router = APIRouter(prefix="/flights", tags=["Flights"])


@router.get(
    "/{flight_id}/route",
    response_model=FlightRouteResponse,
    summary="Flight Route Breadcrumbs",
    description="Fetch chronological route breadcrumb points for an active flight (cached >= 60s, Null Island filtered).",
)
async def get_flight_route(
    request: Request,
    flight_id: str,
    _caller: Annotated[CallerContext, Depends(get_current_token)],
    settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    provider: Annotated[FlightUpstreamProvider, Depends(get_flight_upstream_provider)],
    session_id: Annotated[
        str | None,
        Query(description="Optional multiplayer session UUID (resolved automatically if omitted)"),
    ] = None,
) -> FlightRouteResponse:
    """Fetch and cache flight route breadcrumbs with Null Island filtering."""
    resolved_session = await _resolve_session(provider, flight_id, session_id)
    ttl = max(MIN_ROUTE_TTL_SECONDS, float(settings.cache_ttl_route))

    async def _fetch() -> FlightRouteData:
        raw_points = await provider.get_route(resolved_session, flight_id)
        points = _filter_route_points(raw_points)
        return FlightRouteData(
            flight_id=flight_id,
            session_id=resolved_session,
            count=len(points),
            points=points,
        )

    lookup = await cache.get_or_fetch(
        f"flights:route:{resolved_session}:{flight_id}",
        _fetch,
        ttl=ttl,
    )
    return FlightRouteResponse(
        success=True,
        data=lookup.value,
        meta=_build_meta(request, lookup),
    )


@router.get(
    "/{flight_id}/flightplan",
    response_model=FlightPlanResponse,
    summary="Flight Plan & Waypoints",
    description="Fetch filed flight plan and waypoints for an active flight (cached >= 60s, Null Island filtered).",
)
async def get_flight_plan(
    request: Request,
    flight_id: str,
    _caller: Annotated[CallerContext, Depends(get_current_token)],
    settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    provider: Annotated[FlightUpstreamProvider, Depends(get_flight_upstream_provider)],
    session_id: Annotated[
        str | None,
        Query(description="Optional multiplayer session UUID (resolved automatically if omitted)"),
    ] = None,
) -> FlightPlanResponse:
    """Fetch and cache filed flight plan waypoints with Null Island filtering."""
    resolved_session = await _resolve_session(provider, flight_id, session_id)
    ttl = max(MIN_ROUTE_TTL_SECONDS, float(settings.cache_ttl_route))

    async def _fetch() -> FlightPlanData:
        raw_plan = await provider.get_flight_plan(resolved_session, flight_id)
        raw_waypoints = raw_plan.get("waypoints")
        waypoints = (
            [str(wp) for wp in raw_waypoints if wp is not None]
            if isinstance(raw_waypoints, list)
            else []
        )
        items = _filter_flight_plan_items(raw_plan.get("flightPlanItems"))
        return FlightPlanData(
            flight_id=flight_id,
            session_id=resolved_session,
            flight_plan_id=(
                str(raw_plan["flightPlanId"]) if raw_plan.get("flightPlanId") is not None else None
            ),
            flight_plan_type=(
                int(raw_plan["flightPlanType"])
                if raw_plan.get("flightPlanType") is not None
                else None
            ),
            last_update=(
                str(raw_plan["lastUpdate"]) if raw_plan.get("lastUpdate") is not None else None
            ),
            waypoints=waypoints,
            items=items,
        )

    lookup = await cache.get_or_fetch(
        f"flights:flightplan:{resolved_session}:{flight_id}",
        _fetch,
        ttl=ttl,
    )
    return FlightPlanResponse(
        success=True,
        data=lookup.value,
        meta=_build_meta(request, lookup),
    )
