"""Connects the monitor worker to the gateway's cache, database and Infinite Flight clients."""

import asyncio
from typing import Any

from fastapi import FastAPI
from starlette.requests import Request

from app.api.v1.fleet import (
    LIVE_SNAPSHOT_CACHE_KEY,
    MIN_LIVE_FLIGHTS_TTL_SECONDS,
    _get_reorder_lock,
    build_organization_schedule_items,
    get_app_cache,
    get_app_db,
    get_fleet_claim_provider,
    get_fleet_clock,
    get_fleet_fetcher,
    get_fleet_schedules_provider,
    wrap_tracked_fetcher,
)
from app.api.v1.fleet_flights import get_aircraft_flights_provider
from app.api.v1.pilots import get_pilot_provider
from app.config import Settings
from app.models.fleet import LiveFleetSnapshot, OrganizationScheduleItem
from app.repositories.monitors import AircraftAlertsRepository, MonitorsRepository
from app.services.aircraft_flights import FLIGHT_LOG_CACHE_PREFIX, normalize_flight_page
from app.services.monitor_worker import MonitorWorker

SCHEDULES_CACHE_KEY = "upstream:v3:schedules"


class GatewayMonitorSource:
    """``MonitorSource`` over the providers the endpoints use, so both share cache and tokens."""

    def __init__(self, app: FastAPI, settings: Settings) -> None:
        # The providers take a request only to reach app.state.
        request = Request({"type": "http", "app": app})
        db = get_app_db(request, settings)
        self._request = request
        self._settings = settings
        self._cache = get_app_cache(request, get_fleet_clock())
        fetcher = get_fleet_fetcher(request, settings, self._cache, db)
        self._fetch_fleet = wrap_tracked_fetcher(request, fetcher)
        self._schedules = get_fleet_schedules_provider(request, settings, db)
        self._flights = get_aircraft_flights_provider(request, settings)
        self._claims = get_fleet_claim_provider(request, settings, self._cache, fetcher, db)
        self._pilots = get_pilot_provider(request, settings)

    async def schedules(self) -> list[OrganizationScheduleItem]:
        # Read anew, because the cached list may lack pages. The endpoints then use this one.
        raw = await self._schedules.list_schedules(strict=True)
        ttl = max(60.0, float(self._settings.cache_ttl_schedules))
        self._cache.set(SCHEDULES_CACHE_KEY, raw, ttl=ttl)
        return build_organization_schedule_items(raw, [])

    async def snapshot(self) -> LiveFleetSnapshot:
        ttl = max(MIN_LIVE_FLIGHTS_TTL_SECONDS, float(self._settings.cache_ttl_flights))
        lookup = await self._cache.get_or_fetch(
            LIVE_SNAPSHOT_CACHE_KEY, self._fetch_fleet, ttl=ttl, allow_stale_on_error=False
        )
        return lookup.value

    async def current_schedule(self, schedule_id: str) -> OrganizationScheduleItem | None:
        raw = await self._schedules.list_schedules(strict=True)
        items = build_organization_schedule_items(raw, [])
        return next((item for item in items if item.id == schedule_id), None)

    async def aircraft_flights(self, aircraft_id: str) -> list[dict[str, Any]]:
        # Its own entry, because a release needs a fresher log than the endpoints serve.
        lookup = await self._cache.get_or_fetch(
            f"{FLIGHT_LOG_CACHE_PREFIX}{aircraft_id}:monitor",
            lambda: self._flights.get_aircraft_flights(aircraft_id, page=1, page_size=100),
            ttl=60.0,
            allow_stale_on_error=False,
        )
        items: list[dict[str, Any]] = normalize_flight_page(lookup.value)["items"]
        return items

    async def pilot_flights(self, user_id: str) -> list[dict[str, Any]]:
        return await self._pilots.get_user_flights(user_id)

    async def remove_crew(self, schedule_id: str, user_id: str) -> None:
        await self._claims.remove_crew(schedule_id, user_id)

    def crew_lock(self, aircraft_id: str) -> asyncio.Lock:
        return _get_reorder_lock(self._request, aircraft_id)

    def forget_schedules(self) -> None:
        self._cache.invalidate(SCHEDULES_CACHE_KEY)
        self._cache.invalidate(LIVE_SNAPSHOT_CACHE_KEY)


def build_monitor_worker(app: FastAPI, settings: Settings) -> MonitorWorker:
    """The worker of this app. Start it once, in ``lifespan()``."""
    db = app.state.db
    return MonitorWorker(
        source=GatewayMonitorSource(app, settings),
        monitors=MonitorsRepository(db),
        alerts=AircraftAlertsRepository(db),
        settings=settings,
    )
