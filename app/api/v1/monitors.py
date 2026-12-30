"""Takeoff timers, stopped flights and route alerts (docs/api-spec.md section 3.8)."""

import logging
from datetime import datetime
from typing import Annotated, Self

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi import status as http_status
from pydantic import BaseModel, Field, model_validator

from app.api.v1.fleet import (
    LIVE_SNAPSHOT_CACHE_KEY,
    FleetClaimProvider,
    _get_reorder_lock,
    build_organization_schedule_items,
    get_app_cache,
    get_app_db,
    get_fleet_claim_provider,
    get_monitors_repository,
    swap_stopped_crew,
)
from app.config import Settings, get_settings
from app.core.cache import AsyncTTLCache
from app.core.exceptions import MonitorStoreError, current_iso_timestamp, get_request_id
from app.core.security import CallerContext, get_current_token, require_scope
from app.models.health import ResponseMeta
from app.models.monitors import (
    OPEN,
    AircraftAlert,
    MonitorLifecycle,
    MonitorType,
    ScheduleMonitor,
)
from app.repositories.monitors import AircraftAlertsRepository, MonitorsRepository
from app.services.monitor_worker import has_departed
from app.upstream.database import DatabaseManager

logger = logging.getLogger("oryxgate.api.monitors")

monitors_router = APIRouter(prefix="/monitors", tags=["Monitors"])
alerts_router = APIRouter(prefix="/alerts", tags=["Monitors"])


class MonitorResponse(BaseModel):
    """Envelope with one monitor."""

    success: bool = True
    data: ScheduleMonitor
    meta: ResponseMeta


class MonitorsData(BaseModel):
    count: int
    monitors: list[ScheduleMonitor]


class MonitorsResponse(BaseModel):
    """Envelope with a list of monitors."""

    success: bool = True
    data: MonitorsData
    meta: ResponseMeta


class AlertResponse(BaseModel):
    """Envelope with one aircraft alert."""

    success: bool = True
    data: AircraftAlert
    meta: ResponseMeta


class AlertsData(BaseModel):
    count: int
    alerts: list[AircraftAlert]


class AlertsResponse(BaseModel):
    """Envelope with a list of aircraft alerts."""

    success: bool = True
    data: AlertsData
    meta: ResponseMeta


class AcknowledgeMonitorRequest(BaseModel):
    """What was sent to Discord. Fields that are left out do not change."""

    warning_sent_at: datetime | None = Field(default=None, description="When a reminder was sent")
    warning_attempts: int | None = Field(default=None, ge=0, description="Reminders tried")
    alert_channel_id: str | None = Field(default=None, max_length=32)
    alert_message_id: str | None = Field(default=None, max_length=32)

    @model_validator(mode="after")
    def not_empty(self) -> Self:
        if not self.model_dump(exclude_none=True):
            raise ValueError("At least one field is required.")
        return self


class ClaimMonitorRequest(BaseModel):
    pilot_if_user_id: str = Field(..., min_length=1, description="Infinite Flight user UUID")


class ReleaseMonitorRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=200, description="Only logged")


def get_alerts_repository(
    db: Annotated[DatabaseManager, Depends(get_app_db)],
) -> AircraftAlertsRepository:
    """FastAPI dependency returning the aircraft alert store."""
    return AircraftAlertsRepository(db)


ReadScope = Annotated[CallerContext, Depends(get_current_token)]
WriteScope = Annotated[CallerContext, Depends(require_scope("write"))]
Monitors = Annotated[MonitorsRepository, Depends(get_monitors_repository)]
Alerts = Annotated[AircraftAlertsRepository, Depends(get_alerts_repository)]
AppSettings = Annotated[Settings, Depends(get_settings)]
Cache = Annotated[AsyncTTLCache, Depends(get_app_cache)]
Claims = Annotated[FleetClaimProvider, Depends(get_fleet_claim_provider)]


def _meta(request: Request) -> ResponseMeta:
    return ResponseMeta(timestamp=current_iso_timestamp(), request_id=get_request_id(request))


def _conflict(detail: str) -> HTTPException:
    return HTTPException(status_code=http_status.HTTP_409_CONFLICT, detail=detail)


async def _get_monitor(monitors: MonitorsRepository, schedule_id: str) -> ScheduleMonitor:
    monitor = await monitors.get(schedule_id)
    if monitor is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"No monitor was found for schedule '{schedule_id}'.",
        )
    return monitor


@monitors_router.get("", response_model=MonitorsResponse, summary="List Monitors")
async def list_monitors(
    request: Request,
    _caller: ReadScope,
    monitors: Monitors,
    settings: AppSettings,
    monitor_type: Annotated[MonitorType | None, Query()] = None,
    lifecycle: Annotated[MonitorLifecycle | None, Query()] = None,
    registration_or_id: Annotated[str | None, Query(min_length=1)] = None,
    needs_notification: Annotated[
        bool | None, Query(description="Whether Discord still has to be told")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> MonitorsResponse:
    """Takeoff timers and stopped flights, last changed first."""
    found = await monitors.find(
        monitor_type=monitor_type,
        lifecycle=lifecycle,
        registration_or_id=registration_or_id,
        needs_notification=needs_notification,
        warning_hours=settings.monitor_warning_hours,
        limit=limit,
    )
    return MonitorsResponse(
        data=MonitorsData(count=len(found), monitors=found), meta=_meta(request)
    )


@monitors_router.get("/{schedule_id}", response_model=MonitorResponse, summary="Get Monitor")
async def get_monitor(
    schedule_id: str, request: Request, _caller: ReadScope, monitors: Monitors
) -> MonitorResponse:
    """The monitor of one schedule, open or closed."""
    return MonitorResponse(data=await _get_monitor(monitors, schedule_id), meta=_meta(request))


@monitors_router.post(
    "/{schedule_id}/ack", response_model=MonitorResponse, summary="Record A Discord Message"
)
async def acknowledge_monitor(
    schedule_id: str,
    body: AcknowledgeMonitorRequest,
    request: Request,
    _caller: WriteScope,
    monitors: Monitors,
    settings: AppSettings,
) -> MonitorResponse:
    """Record the reminder or alert that was sent."""
    await _get_monitor(monitors, schedule_id)
    await monitors.acknowledge(
        schedule_id,
        body.model_dump(exclude_none=True),
        warning_hours=settings.monitor_warning_hours,
    )
    return MonitorResponse(data=await _get_monitor(monitors, schedule_id), meta=_meta(request))


@monitors_router.post(
    "/{schedule_id}/claim", response_model=MonitorResponse, summary="Claim A Stopped Flight"
)
async def claim_monitor(
    schedule_id: str,
    body: ClaimMonitorRequest,
    request: Request,
    _caller: WriteScope,
    monitors: Monitors,
    cache: Cache,
    provider: Claims,
) -> MonitorResponse:
    """Give a stopped flight to a pilot, in the database first so only one can win."""
    before = await _get_monitor(monitors, schedule_id)
    if before.monitor_type is not MonitorType.STOPPED:
        raise _conflict(f"Schedule '{schedule_id}' is not a stopped flight.")
    pilot = body.pilot_if_user_id
    if not await monitors.claim_stopped(schedule_id, pilot):
        raise _conflict(f"The flight on '{before.registration}' is already claimed or over.")
    try:
        await swap_stopped_crew(
            request, provider, cache, before.aircraft_id, pilot, expected_schedule_id=schedule_id
        )
    except Exception:
        await monitors.undo_claim(before, pilot)
        raise
    return MonitorResponse(data=await _get_monitor(monitors, schedule_id), meta=_meta(request))


@monitors_router.post(
    "/{schedule_id}/release", response_model=MonitorResponse, summary="Release A Monitored Flight"
)
async def release_monitor(
    schedule_id: str,
    body: ReleaseMonitorRequest,
    request: Request,
    _caller: WriteScope,
    monitors: Monitors,
    cache: Cache,
    provider: Claims,
) -> MonitorResponse:
    """Take all crew off the schedule and mark its monitor as unassigned."""
    monitor = await _get_monitor(monitors, schedule_id)
    if monitor.lifecycle not in OPEN:
        raise _conflict(f"The monitor of schedule '{schedule_id}' is already closed.")
    # Serialize with claims and schedule changes on this aircraft.
    async with _get_reorder_lock(request, monitor.aircraft_id):
        # Read from Infinite Flight, not the cache.
        schedules = build_organization_schedule_items(await provider.list_schedules(), [])
        schedule = next((item for item in schedules if item.id == schedule_id), None)
        if schedule is None:
            raise _conflict(f"Schedule '{schedule_id}' is no longer open.")
        # A stopped flight has departed by definition and may still be released.
        if monitor.monitor_type is MonitorType.TAKEOFF and has_departed(schedule):
            raise _conflict(f"The flight of schedule '{schedule_id}' has departed.")
        try:
            for member in schedule.crew:
                await provider.remove_crew(schedule_id, member.user_id)
        finally:
            cache.invalidate("upstream:v3:schedules")
            cache.invalidate(LIVE_SNAPSHOT_CACHE_KEY)
    logger.info(
        "Released %s (schedule %s): %s", monitor.registration, schedule_id, body.reason or "-"
    )
    # The crew is already gone, so a failing store must not report the release as failed.
    released = monitor.model_copy(update={"lifecycle": MonitorLifecycle.UNASSIGNED})
    try:
        await monitors.move(schedule_id, MonitorLifecycle.UNASSIGNED, allowed=OPEN)
        released = await _get_monitor(monitors, schedule_id)
    except MonitorStoreError as exc:
        logger.warning("Could not store the release of schedule %s: %s", schedule_id, exc)
    return MonitorResponse(data=released, meta=_meta(request))


@alerts_router.get("", response_model=AlertsResponse, summary="List Aircraft Alerts")
async def list_alerts(
    request: Request,
    _caller: ReadScope,
    alerts: Alerts,
    needs_route_alert: Annotated[
        bool | None, Query(description="Whether running out of routes was not announced yet")
    ] = None,
) -> AlertsResponse:
    """Status and route availability per aircraft."""
    found = await alerts.find(needs_route_alert=needs_route_alert)
    return AlertsResponse(data=AlertsData(count=len(found), alerts=found), meta=_meta(request))


@alerts_router.post(
    "/{aircraft_id}/ack", response_model=AlertResponse, summary="Record A Route Alert"
)
async def acknowledge_alert(
    aircraft_id: str, request: Request, _caller: WriteScope, alerts: Alerts
) -> AlertResponse:
    """Record that the route alert of an aircraft was sent."""
    await alerts.acknowledge(aircraft_id)
    alert = await alerts.get(aircraft_id)
    if alert is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"No alert was found for aircraft '{aircraft_id}'.",
        )
    return AlertResponse(data=alert, meta=_meta(request))
