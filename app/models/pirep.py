"""Pydantic schemas for PIREP submission (TASK-6.1)."""

import re
from datetime import date as dt_date

from pydantic import BaseModel, Field, field_validator

from app.models.health import ResponseMeta

_ICAO_RE = re.compile(r"^[A-Za-z0-9]{4}$")
_FLIGHT_TIME_RE = re.compile(r"^\d{1,3}:[0-5]\d$")


class PirepSubmitRequest(BaseModel):
    """Request body for POST /api/v1/pireps."""

    pilot_id: int = Field(..., gt=0, description="Crew Center pilot database ID")
    flight_num: str = Field(..., min_length=1, description="Flight number without airline prefix")
    departure: str = Field(..., min_length=4, max_length=4, description="Departure airport ICAO")
    arrival: str = Field(..., min_length=4, max_length=4, description="Arrival airport ICAO")
    flight_time: str = Field(..., description="Flight duration formatted as HH:MM")
    date: str = Field(..., description="Flight date formatted as YYYY-MM-DD")
    aircraft_id: int = Field(..., gt=0, description="Crew Center internal aircraft ID")
    fuel_used: float = Field(..., ge=0.0, description="Fuel consumed")
    multiplier: str | None = Field(default=None, description="Optional event multiplier name")

    @field_validator("flight_num")
    @classmethod
    def _validate_flight_num(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("flight_num must not be empty.")
        return cleaned

    @field_validator("departure", "arrival")
    @classmethod
    def _validate_icao(cls, v: str) -> str:
        cleaned = v.strip().upper()
        if not _ICAO_RE.match(cleaned):
            raise ValueError("Airport code must be a 4-character alphanumeric ICAO code.")
        return cleaned

    @field_validator("flight_time")
    @classmethod
    def _validate_flight_time(cls, v: str) -> str:
        cleaned = v.strip()
        if not _FLIGHT_TIME_RE.match(cleaned):
            raise ValueError("flight_time must be formatted as HH:MM (e.g. '06:45').")
        return cleaned

    @field_validator("date")
    @classmethod
    def _validate_date(cls, v: str) -> str:
        cleaned = v.strip()
        try:
            dt_date.fromisoformat(cleaned)
        except ValueError as exc:
            raise ValueError("date must be formatted as YYYY-MM-DD.") from exc
        return cleaned


class PirepSubmitData(BaseModel):
    """Response data for POST /api/v1/pireps."""

    status: int = Field(..., description="Crew Center PHP status code (0 = success)")
    pirep_id: int | None = Field(default=None, description="Created Crew Center PIREP ID")
    message: str = Field(..., description="Submission status message")


class PirepSubmitResponse(BaseModel):
    """Standard response envelope for POST /api/v1/pireps."""

    success: bool = Field(default=True, description="Request execution success flag")
    data: PirepSubmitData = Field(..., description="Submitted PIREP result")
    meta: ResponseMeta = Field(..., description="Response metadata")
