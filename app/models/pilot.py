"""Pydantic schemas for Pilot Lookup, Flight History & Identification (TASK-6.3)."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

from app.models.fleet import AircraftTelemetry
from app.models.health import ResponseMeta
from app.models.oauth import normalize_utc_datetime


class PilotCurrentFlight(BaseModel):
    """Active live flight summary attached to GET /api/v1/pilots/{identifier}."""

    flight_id: str | None = Field(default=None, description="Multiplayer flight UUID")
    registration: str = Field(..., description="Organization aircraft registration")
    callsign: str | None = Field(default=None, description="Active multiplayer or schedule callsign")
    stopped_at_tod: bool = Field(default=False, description="Whether aircraft is stopped at TOD")
    telemetry: AircraftTelemetry | None = Field(default=None, description="Live or last-known telemetry")


class PilotDetailData(BaseModel):
    """Response data for GET /api/v1/pilots/{identifier}."""

    pilot_id: int = Field(..., description="Internal VA pilot database ID")
    callsign: str = Field(..., description="VA callsign (e.g. QRV101)")
    name: str | None = Field(default=None, description="Pilot display name")
    if_user_id: str | None = Field(default=None, description="Infinite Flight user UUID")
    discord_id: str | None = Field(default=None, description="Discord snowflake ID")
    is_flying: bool = Field(default=False, description="Whether pilot is currently flying")
    current_flight: PilotCurrentFlight | None = Field(
        default=None, description="Current live flight details if active"
    )


class PilotDetailResponse(BaseModel):
    """Standard response envelope for GET /api/v1/pilots/{identifier}."""

    success: bool = Field(default=True, description="Request execution success flag")
    data: PilotDetailData = Field(..., description="Resolved pilot record")
    meta: ResponseMeta = Field(..., description="Response metadata")


class PilotFlightHistoryItem(BaseModel):
    """Single recent or active flight entry returned by GET /api/v1/pilots/{if_user_id}/flights."""

    flight_id: str = Field(..., description="Infinite Flight flight UUID")
    session_id: str | None = Field(default=None, description="Multiplayer session UUID")
    callsign: str | None = Field(default=None, description="Flight callsign")
    aircraft_id: str | None = Field(default=None, description="Infinite Flight aircraft/livery UUID")
    origin_icao: str | None = Field(default=None, description="Departure airport ICAO")
    destination_icao: str | None = Field(default=None, description="Arrival airport ICAO")
    created_at: datetime | None = Field(default=None, description="Flight creation UTC timestamp")
    is_active: bool = Field(default=False, description="Whether flight is currently active")
    has_taken_off: bool = Field(default=False, description="Whether takeoff has occurred")
    takeoff_at: datetime | None = Field(default=None, description="Takeoff UTC timestamp if known")

    @field_validator("created_at", "takeoff_at", mode="before")
    @classmethod
    def _coerce_utc(cls, v: Any) -> datetime | None:
        if v is None or v == "":
            return None
        return normalize_utc_datetime(v)


class PilotFlightsData(BaseModel):
    """Payload data for GET /api/v1/pilots/{if_user_id}/flights."""

    if_user_id: str = Field(..., description="Infinite Flight user UUID")
    count: int = Field(..., ge=0, description="Number of returned flights")
    flights: list[PilotFlightHistoryItem] = Field(
        default_factory=list, description="Matching recent and active flights"
    )


class PilotFlightsResponse(BaseModel):
    """Standard response envelope for GET /api/v1/pilots/{if_user_id}/flights."""

    success: bool = Field(default=True, description="Request execution success flag")
    data: PilotFlightsData = Field(..., description="Pilot flight history payload")
    meta: ResponseMeta = Field(..., description="Response metadata and cache status")


class PilotIdentifyRequest(BaseModel):
    """Request body for POST /api/v1/pilots/identify."""

    ifc_username: str | None = Field(default=None, description="Infinite Flight Community username")
    if_user_id: str | None = Field(default=None, description="Infinite Flight user UUID")
    discord_id: str | None = Field(default=None, description="Discord snowflake ID")

    @model_validator(mode="after")
    def _ensure_at_least_one_identifier(self) -> "PilotIdentifyRequest":
        if not (
            (self.ifc_username and self.ifc_username.strip())
            or (self.if_user_id and self.if_user_id.strip())
            or (self.discord_id and self.discord_id.strip())
        ):
            raise ValueError(
                "At least one of ifc_username, if_user_id, or discord_id must be provided."
            )
        return self


class PilotIdentifyData(BaseModel):
    """Response data for POST /api/v1/pilots/identify."""

    pilot_id: int = Field(..., description="Internal VA pilot database ID")
    callsign: str = Field(..., description="VA callsign")
    if_user_id: str | None = Field(default=None, description="Infinite Flight user UUID")
    ifc_username: str | None = Field(default=None, description="IFC username")
    matched_by: str = Field(..., description="Identifier field that matched the pilot")


class PilotIdentifyResponse(BaseModel):
    """Standard response envelope for POST /api/v1/pilots/identify."""

    success: bool = Field(default=True, description="Request execution success flag")
    data: PilotIdentifyData = Field(..., description="Identified pilot record")
    meta: ResponseMeta = Field(..., description="Response metadata")
