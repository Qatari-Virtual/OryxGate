"""Fleet domain models and schemas for OryxGate (TASK-4.1)."""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_validator

from app.models.oauth import normalize_utc_datetime


class AircraftState(StrEnum):
    """Consolidated operational state of an organization aircraft."""

    IN_FLIGHT = "IN_FLIGHT"
    ON_GROUND = "ON_GROUND"
    STOPPED = "STOPPED"


class AircraftTelemetry(BaseModel):
    """Real-time or last-known physical telemetry for an aircraft."""

    latitude: float = Field(..., ge=-90.0, le=90.0, description="Latitude in decimal degrees")
    longitude: float = Field(..., ge=-180.0, le=180.0, description="Longitude in decimal degrees")
    altitude: float = Field(default=0.0, description="Altitude in feet MSL")
    ground_speed: float = Field(default=0.0, ge=0.0, description="Ground speed in knots")
    heading: float = Field(default=0.0, ge=0.0, le=360.0, description="Heading in degrees")
    vertical_speed: float = Field(default=0.0, description="Vertical speed in feet per minute")

    @property
    def is_null_island(self) -> bool:
        """Return True if coordinates fall within +/-0.001 deg of Null Island (0.0, 0.0)."""
        return abs(self.latitude) < 0.001 and abs(self.longitude) < 0.001


class MultiplayerMetadata(BaseModel):
    """Infinite Flight live multiplayer session association metadata."""

    is_in_multiplayer: bool = Field(
        default=False, description="Whether aircraft is currently active in a multiplayer session"
    )
    flight_id: str | None = Field(
        default=None, description="Infinite Flight multiplayer flight UUID"
    )
    session_id: str | None = Field(
        default=None, description="Infinite Flight multiplayer session UUID"
    )
    session_name: str | None = Field(
        default=None, description="Multiplayer server name (e.g. Expert Server)"
    )
    callsign: str | None = Field(default=None, description="Active multiplayer callsign")


class PilotMetadata(BaseModel):
    """Pilot identity metadata associated with an aircraft or flight."""

    user_id: str = Field(..., min_length=1, description="Infinite Flight user UUID")
    username: str | None = Field(default=None, description="Infinite Flight display username")


class ScheduleMetadata(BaseModel):
    """Active organization schedule assignment metadata."""

    id: str | None = Field(default=None, description="Infinite Flight v3 schedule UUID")
    callsign: str = Field(..., min_length=1, description="Scheduled flight callsign")
    origin_icao: str | None = Field(default=None, description="Departure airport ICAO code")
    destination_icao: str | None = Field(default=None, description="Arrival airport ICAO code")
    status: str | None = Field(
        default=None, description="Normalized schedule status (e.g. Scheduled, InFlight)"
    )
    is_assigned: bool = Field(
        default=False, description="Whether at least one crew member is assigned to this schedule"
    )
    crew: list[PilotMetadata] = Field(
        default_factory=list, description="Assigned crew members on this schedule"
    )
    sequence: int | None = Field(default=None, description="Schedule sequence order")
    is_timeless: bool | None = Field(
        default=None,
        description="True when the schedule has no times and pilots fly it when they want",
    )
    scheduled_departure_utc: datetime | None = Field(
        default=None,
        description="Planned departure UTC; null for timeless legs "
        "(Infinite Flight reports 0001-01-01T00:00:00Z)",
    )
    scheduled_arrival_utc: datetime | None = Field(
        default=None,
        description="Planned arrival UTC; null for timeless legs "
        "(Infinite Flight reports 0001-01-01T00:00:00Z)",
    )
    actual_departure_utc: datetime | None = Field(
        default=None, description="Actual departure UTC timestamp"
    )
    actual_arrival_utc: datetime | None = Field(
        default=None, description="Actual arrival UTC timestamp"
    )
    updated_at: datetime | None = Field(
        default=None, description="Last schedule update UTC timestamp"
    )

    @field_validator(
        "scheduled_departure_utc",
        "scheduled_arrival_utc",
        "actual_departure_utc",
        "actual_arrival_utc",
        "updated_at",
        mode="before",
    )
    @classmethod
    def _coerce_schedule_datetimes_utc(cls, v: Any) -> datetime | None:
        """Normalize upstream times and map 0001-01-01, sent for no time, to null."""
        if v is None or v == "":
            return None
        parsed = normalize_utc_datetime(v)
        return parsed if parsed.year > 1 else None


class OrganizationScheduleItem(ScheduleMetadata):
    """Organization schedule item returned by fleet schedule listing endpoints."""

    aircraft_id: str | None = Field(default=None, description="Organization aircraft UUID")
    registration: str | None = Field(default=None, description="Resolved airframe registration")


class LiveAircraftState(BaseModel):
    """Consolidated state of a single organization airframe after v3/v2 fusion."""

    aircraft_id: str = Field(..., min_length=1, description="Organization aircraft UUID")
    registration: str = Field(..., min_length=1, description="Airframe registration (e.g. A7-APA)")
    livery_content_id: str | None = Field(
        default=None, description="Infinite Flight livery content UUID"
    )
    state: AircraftState = Field(..., description="Consolidated operational state")
    is_on_ground: bool = Field(..., description="Whether the aircraft is on the ground")
    is_stopped: bool = Field(
        default=False, description="Whether the aircraft is airborne but stopped / holding"
    )
    is_actively_flying: bool = Field(
        default=False, description="Whether the aircraft is actively flying in multiplayer"
    )
    is_hangared: bool = Field(
        default=False, description="Whether IF v3 visibility reports the aircraft as Hangared (2)"
    )
    next_departure_icao: str | None = Field(
        default=None, description="Where a hangared aircraft's next scheduled flight leaves from"
    )
    is_parked: bool = Field(
        default=False,
        description="Whether aircraft is ON_GROUND and not hangared, maintenance, or stopped",
    )
    v3_state: str | None = Field(
        default=None,
        description="Normalized IF v3 persistence state (Unknown, OnGround, InFlight, Cancelled, Stopped, Maintenance)",
    )
    position_updated_at: datetime | None = Field(
        default=None,
        description="UTC timestamp from IF v3 AircraftPosition.updatedAt",
    )
    nearest_airport_icao: str | None = Field(
        default=None,
        description="Nearest airport ICAO within 25 NM when on ground; null if airborne or invalid",
    )
    telemetry: AircraftTelemetry | None = Field(
        default=None, description="Current or last-known aircraft telemetry"
    )
    multiplayer: MultiplayerMetadata = Field(
        default_factory=MultiplayerMetadata,
        description="Multiplayer session details if active",
    )
    pilot: PilotMetadata | None = Field(
        default=None, description="Current or last-known pilot metadata"
    )
    active_schedule: ScheduleMetadata | None = Field(
        default=None, description="Active organization schedule metadata"
    )
    on_ground_since: datetime | None = Field(
        default=None,
        description="UTC time a parked aircraft came to rest",
    )
    stopped_at_tod: bool = Field(
        default=False, description="Whether stopped aircraft is holding at Top of Descent"
    )
    stopped_since: datetime | None = Field(
        default=None, description="UTC timestamp when the aircraft stopped"
    )
    stopped_duration_seconds: float | None = Field(
        default=None, ge=0.0, description="Elapsed stopped duration in seconds"
    )
    stopped_display_time: str | None = Field(
        default=None, description="Human-readable stopped duration (e.g. '1.2h ago')"
    )

    @field_validator("stopped_since", "on_ground_since", "position_updated_at", mode="before")
    @classmethod
    def _coerce_stopped_since_utc(cls, v: Any) -> datetime | None:
        if v is None:
            return None
        return normalize_utc_datetime(v)


class LiveFleetSnapshot(BaseModel):
    """Consolidated live snapshot of the entire organization fleet."""

    total_aircraft: int = Field(default=0, ge=0, description="Total organization airframes")
    active_flights_count: int = Field(default=0, ge=0, description="Count of active flights")
    stopped_aircraft_count: int = Field(default=0, ge=0, description="Count of stopped aircraft")
    parked_aircraft_count: int = Field(default=0, ge=0, description="Count of parked aircraft")
    aircraft: list[LiveAircraftState] = Field(
        default_factory=list, description="List of consolidated aircraft states"
    )
    generated_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="UTC timestamp when this snapshot was generated",
    )

    @field_validator("generated_at", mode="before")
    @classmethod
    def _coerce_generated_at_utc(cls, v: Any) -> datetime:
        if v is None:
            return datetime.now(UTC)
        return normalize_utc_datetime(v)

    @classmethod
    def from_aircraft(
        cls,
        aircraft: list[LiveAircraftState],
        generated_at: datetime | None = None,
    ) -> "LiveFleetSnapshot":
        """Build a LiveFleetSnapshot and compute summary counts from aircraft states."""
        active_count = sum(1 for item in aircraft if item.state == AircraftState.IN_FLIGHT)
        stopped_count = sum(1 for item in aircraft if item.state == AircraftState.STOPPED)
        parked_count = sum(1 for item in aircraft if item.state == AircraftState.ON_GROUND)
        return cls(
            total_aircraft=len(aircraft),
            active_flights_count=active_count,
            stopped_aircraft_count=stopped_count,
            parked_aircraft_count=parked_count,
            aircraft=aircraft,
            generated_at=generated_at or datetime.now(UTC),
        )


class PilotFlightTimeEntry(BaseModel):
    """One period an Infinite Flight pilot was in control of a flight log leg."""

    user_id: str = Field(..., min_length=1, description="Infinite Flight user UUID of the pilot")
    username: str | None = Field(
        default=None, description="Current public username, if available"
    )
    flight_time_seconds: float = Field(
        default=0.0,
        ge=0.0,
        description="Seconds this pilot was in control during this period",
    )
    start_seconds: float | None = Field(
        default=None,
        description="Aircraft flight time since engine start, in seconds, when this period started",
    )
    end_seconds: float | None = Field(
        default=None,
        description=(
            "Aircraft flight time since engine start, in seconds, at the last update; "
            "null until the first update"
        ),
    )


class AircraftFlightEntry(BaseModel):
    """One Infinite Flight flight log leg of an organization aircraft (GATE-12)."""

    flight_id: str | None = Field(
        default=None,
        description="Flight log entry UUID (the Live flight ID for most flights)",
    )
    registration: str | None = Field(
        default=None,
        description="Airframe's current organization registration, resolved from the roster",
    )
    callsign: str | None = Field(
        default=None,
        description="Callsign Infinite Flight recorded for this leg (registration flown at the time)",
    )
    origin_icao: str | None = Field(default=None, description="Departure airport ICAO code")
    destination_icao: str | None = Field(
        default=None,
        description="Arrival airport ICAO code (or nearest airport at the last update)",
    )
    actual_departure_utc: datetime | None = Field(
        default=None, description="Takeoff time in UTC; null when the leg never took off"
    )
    actual_arrival_utc: datetime | None = Field(
        default=None, description="Landing time in UTC; null while the leg is active"
    )
    status: str | None = Field(
        default=None,
        description="Normalized flight log status: Active, Completed, or Cancelled",
    )
    flight_time_minutes: float = Field(
        default=0.0, ge=0.0, description="Flight time of this leg in minutes"
    )
    crew: list[PilotMetadata] = Field(
        default_factory=list,
        description="Each pilot who flew this leg, in the order they joined",
    )
    pilot_flight_times: list[PilotFlightTimeEntry] = Field(
        default_factory=list,
        description="One entry per control period, in time order",
    )

    @field_validator("actual_departure_utc", "actual_arrival_utc", mode="before")
    @classmethod
    def _coerce_flight_times_utc(cls, v: Any) -> datetime | None:
        if v is None:
            return None
        return normalize_utc_datetime(v)


class AircraftFlightLogData(BaseModel):
    """Payload data for GET /api/v1/fleet/aircraft/{registration_or_id}/flights."""

    aircraft_id: str = Field(..., min_length=1, description="Organization aircraft UUID")
    registration: str | None = Field(default=None, description="Airframe registration")
    page: int = Field(..., ge=1, description="Requested one-based page number")
    page_size: int = Field(..., ge=1, description="Requested flights per page (1-100)")
    total_count: int = Field(..., ge=0, description="Flights on all pages of the log")
    total_pages: int = Field(..., ge=0, description="Total pages of the log")
    count: int = Field(..., ge=0, description="Flights on this page")
    fetched_at: datetime | None = Field(
        default=None,
        description="UTC time this page was last fetched from Infinite Flight",
    )
    flights: list[AircraftFlightEntry] = Field(
        default_factory=list, description="Flight log legs on this page, newest first"
    )


class FleetAircraftFlights(BaseModel):
    """Flights of one roster aircraft inside a requested window (GATE-12)."""

    aircraft_id: str = Field(..., min_length=1, description="Organization aircraft UUID")
    registration: str | None = Field(default=None, description="Airframe registration")
    count: int = Field(..., ge=0, description="Flights of this aircraft inside the window")
    fetched_at: datetime | None = Field(
        default=None,
        description="UTC time this aircraft's oldest used page was fetched",
    )
    flights: list[AircraftFlightEntry] = Field(
        default_factory=list,
        description="Flights that departed at or after `since`, newest first",
    )


class MissingAircraftInfo(BaseModel):
    """A roster aircraft whose log could not be read for the window."""

    aircraft_id: str = Field(..., min_length=1, description="Organization aircraft UUID")
    registration: str | None = Field(default=None, description="Airframe registration")
    reason: str = Field(
        ...,
        description=(
            "Why the log was not read: rate_limited, upstream_error, or page_limit"
        ),
    )


class FleetFlightsData(BaseModel):
    """Payload data for GET /api/v1/fleet/flights."""

    since: datetime = Field(..., description="Window start (flights departing at or after this)")
    complete: bool = Field(
        default=True, description="False when missing_aircraft is not empty; ask again later"
    )
    count: int = Field(..., ge=0, description="Total flights returned across the fleet")
    oldest_fetched_at: datetime | None = Field(
        default=None,
        description="Oldest per-aircraft fetched_at in this response; null when nothing was read",
    )
    aircraft: list[FleetAircraftFlights] = Field(
        default_factory=list,
        description="Every roster aircraft whose log was read, in roster order",
    )
    missing_aircraft: list[MissingAircraftInfo] = Field(
        default_factory=list,
        description="Roster aircraft that could not be read, in roster order",
    )

    @field_validator("since", "oldest_fetched_at", mode="before")
    @classmethod
    def _coerce_window_times_utc(cls, v: Any) -> datetime | None:
        if v is None:
            return None
        return normalize_utc_datetime(v)
