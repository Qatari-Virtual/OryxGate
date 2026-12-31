"""Schemas for Live Fleet PIREPs (GATE-14)."""

import datetime as dt
from typing import Literal

from pydantic import BaseModel, Field

from app.models.health import ResponseMeta


class FleetPirepPilot(BaseModel):
    """One pilot's share of a completed flight."""

    if_user_id: str
    pilot_id: int | None = None
    callsign: str | None = None
    name: str | None = None
    control_seconds: float = 0
    flight_time: str = Field(..., description="This pilot's share, HH:MM")
    multiplier: str
    has_active_lift: bool = False
    status: Literal["ready", "filed", "not_linked"]
    similar_pirep: bool = False


class FleetPirepFlight(BaseModel):
    """A completed flight with what would be filed for it."""

    aircraft_id: str = Field(..., description="Organization aircraft UUID")
    flight_id: str
    registration: str
    departure: str | None = None
    arrival: str | None = None
    date: dt.date
    departed_at: dt.datetime | None = None
    arrived_at: dt.datetime | None = None
    total_time: str
    blocker: Literal["no_route", "no_flight_time"] | None = None
    pilots: list[FleetPirepPilot]


class FleetPirepFlightsData(BaseModel):
    complete: bool = True
    lift_check_ok: bool = True
    flights: list[FleetPirepFlight]


class FleetPirepFlightsResponse(BaseModel):
    success: bool = True
    data: FleetPirepFlightsData
    meta: ResponseMeta


class FleetPirepFileRequest(BaseModel):
    if_user_id: str = Field(..., min_length=1, description="The pilot asking to file")
    aircraft_id: str = Field(..., min_length=1)
    flight_id: str = Field(..., min_length=1)


class FleetPirepResult(BaseModel):
    pilot_id: int | None = None
    callsign: str | None = None
    status: Literal["filed", "already_filed", "not_linked", "failed"]
    flight_time: str
    multiplier: str
    message: str | None = None


class FleetPirepFileData(BaseModel):
    results: list[FleetPirepResult]


class FleetPirepFileResponse(BaseModel):
    success: bool = True
    data: FleetPirepFileData
    meta: ResponseMeta
