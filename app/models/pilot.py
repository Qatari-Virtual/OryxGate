"""Pydantic schemas for Pilot Lookup, Flight History & Identification (TASK-6.3)."""

from datetime import datetime
from typing import Any, ClassVar

from pydantic import BaseModel, Field, field_validator, model_validator

from app.models.fleet import AircraftTelemetry
from app.models.health import ResponseMeta
from app.models.oauth import normalize_utc_datetime


class PilotCurrentFlight(BaseModel):
    """Active live flight summary attached to GET /api/v1/pilots/{identifier}."""

    flight_id: str | None = Field(default=None, description="Multiplayer flight UUID")
    registration: str = Field(..., description="Organization aircraft registration")
    callsign: str | None = Field(
        default=None, description="Active multiplayer or schedule callsign"
    )
    stopped_at_tod: bool = Field(default=False, description="Whether aircraft is stopped at TOD")
    telemetry: AircraftTelemetry | None = Field(
        default=None, description="Live or last-known telemetry"
    )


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


class PilotLandingStat(BaseModel):
    """Single touchdown statistic from IF v3 landingStats[] (added upstream 2026-06-01)."""

    _IF_KEY_MAP: ClassVar[dict[str, str]] = {
        "maxGForce": "max_g_force",
        "groundSpeed": "ground_speed_mps",
        "indicatedAirspeed": "indicated_airspeed_kts",
        "centerlineDistance": "centerline_distance_m",
        "verticalSpeed": "vertical_speed_mps",
        "distanceFrom1kftMarker": "distance_from_1kft_marker_m",
        "groundRollDistance": "ground_roll_distance_m",
        "timeSinceLastLanding": "time_since_last_landing_s",
    }

    timestamp: datetime | None = Field(default=None, description="UTC time of the landing")
    max_g_force: float | None = Field(
        default=None, description="Maximum G-force during landing impact (maxGForce)"
    )
    ground_speed_mps: float | None = Field(
        default=None, description="Ground speed at touchdown in metres per second (groundSpeed)"
    )
    indicated_airspeed_kts: float | None = Field(
        default=None, description="Indicated airspeed at touchdown in knots (indicatedAirspeed)"
    )
    latitude: float | None = Field(default=None, description="Touchdown latitude")
    longitude: float | None = Field(default=None, description="Touchdown longitude")
    centerline_distance_m: float | None = Field(
        default=None, description="Distance from runway centerline at touchdown in metres"
    )
    vertical_speed_mps: float | None = Field(
        default=None,
        description="Vertical speed at touchdown in metres per second (verticalSpeed); "
        "callers convert to fpm via × 196.850394 on display",
    )
    distance_from_1kft_marker_m: float | None = Field(
        default=None,
        description="Distance from the 1000 ft / touchdown zone marker in metres "
        "(distanceFrom1kftMarker)",
    )
    ground_roll_distance_m: float | None = Field(
        default=None, description="Ground roll distance after touchdown in metres"
    )
    time_since_last_landing_s: float | None = Field(
        default=None, description="Seconds since the previous landing (timeSinceLastLanding)"
    )

    @model_validator(mode="before")
    @classmethod
    def _map_if_keys(cls, data: Any) -> Any:
        """Rename IF v3 camelCase keys to the gateway's snake_case fields."""
        if isinstance(data, dict):
            return {cls._IF_KEY_MAP.get(key, key): value for key, value in data.items()}
        return data

    @field_validator("timestamp", mode="before")
    @classmethod
    def _coerce_utc(cls, v: Any) -> datetime | None:
        if v is None or v == "":
            return None
        return normalize_utc_datetime(v)


class PilotFlightHistoryItem(BaseModel):
    """Single recent or active flight entry returned by GET /api/v1/pilots/{if_user_id}/flights."""

    flight_id: str = Field(..., description="Infinite Flight flight UUID")
    session_id: str | None = Field(default=None, description="Multiplayer session UUID")
    callsign: str | None = Field(default=None, description="Flight callsign")
    aircraft_id: str | None = Field(
        default=None, description="Infinite Flight aircraft/livery UUID"
    )
    origin_icao: str | None = Field(default=None, description="Departure airport ICAO")
    destination_icao: str | None = Field(default=None, description="Arrival airport ICAO")
    created_at: datetime | None = Field(default=None, description="Flight creation UTC timestamp")
    is_active: bool = Field(default=False, description="Whether flight is currently active")
    has_taken_off: bool = Field(default=False, description="Whether takeoff has occurred")
    takeoff_at: datetime | None = Field(default=None, description="Takeoff UTC timestamp if known")
    fuel_used_kg: float | None = Field(
        default=None,
        description="Total fuel used in kilograms (fuelUsedKg); null for legacy flights",
    )
    landing_stats: list[PilotLandingStat] = Field(
        default_factory=list,
        description="Touchdown statistics (landingStats); empty when unavailable upstream",
    )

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
