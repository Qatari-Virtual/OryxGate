"""PIREP submission REST endpoint (TASK-6.1)."""

from collections.abc import AsyncIterator
from typing import Annotated, Any, Protocol

from fastapi import APIRouter, Depends, Request

from app.config import Settings, get_settings
from app.core.exceptions import current_iso_timestamp, get_request_id
from app.core.security import CallerContext, require_scope
from app.models.health import ResponseMeta
from app.models.pirep import PirepSubmitData, PirepSubmitRequest, PirepSubmitResponse
from app.upstream.crew_center import CrewCenterAPIManager

router = APIRouter(prefix="/pireps", tags=["PIREPs"])


class CrewCenterPirepProvider(Protocol):
    """Protocol for submitting PIREPs to Crew Center."""

    async def submit_pirep(
        self,
        *,
        pilot_id: int,
        flight_num: str,
        departure: str,
        arrival: str,
        flight_time: str,
        date: str,
        aircraft_id: int,
        fuel_used: float,
        multiplier: str | None = None,
        if_aircraft_id: str | None = None,
        if_flight_id: str | None = None,
    ) -> dict[str, Any]: ...


async def get_crew_center_manager(
    settings: Annotated[Settings, Depends(get_settings)],
) -> AsyncIterator[CrewCenterPirepProvider]:
    """FastAPI dependency yielding a lifecycle-managed CrewCenterAPIManager."""
    async with CrewCenterAPIManager(
        base_url=settings.cc_api_base_url,
        api_key=settings.cc_api_key,
    ) as manager:
        yield manager


@router.post(
    "",
    response_model=PirepSubmitResponse,
    summary="Submit PIREP",
    description="Validate and submit a PIREP to the Crew Center PHP API (requires write scope).",
)
async def submit_pirep(
    body: PirepSubmitRequest,
    request: Request,
    _caller: Annotated[CallerContext, Depends(require_scope("write"))],
    cc_manager: Annotated[CrewCenterPirepProvider, Depends(get_crew_center_manager)],
) -> PirepSubmitResponse:
    """Submit a validated PIREP to Crew Center and return the created PIREP ID."""
    result = await cc_manager.submit_pirep(
        pilot_id=body.pilot_id,
        flight_num=body.flight_num,
        departure=body.departure,
        arrival=body.arrival,
        flight_time=body.flight_time,
        date=body.date,
        aircraft_id=body.aircraft_id,
        fuel_used=body.fuel_used,
        multiplier=body.multiplier,
        if_aircraft_id=body.if_aircraft_id,
        if_flight_id=body.if_flight_id,
    )
    return PirepSubmitResponse(
        success=True,
        data=PirepSubmitData(
            status=int(result.get("status", 0)),
            pirep_id=result.get("pirep_id"),
            message=str(result.get("message") or "PIREP submitted successfully."),
        ),
        meta=ResponseMeta(
            timestamp=current_iso_timestamp(),
            request_id=get_request_id(request),
        ),
    )
