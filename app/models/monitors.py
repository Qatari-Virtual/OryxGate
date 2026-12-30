"""Takeoff timers, stopped flights and aircraft alerts (docs/fleet-fusion-engine.md section 6)."""

import json
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_validator

from app.models.oauth import normalize_utc_datetime


class MonitorType(StrEnum):
    """What a monitor watches."""

    TAKEOFF = "takeoff"
    STOPPED = "stopped"


class MonitorLifecycle(StrEnum):
    """Where a monitor is in its life."""

    MONITORING = "monitoring"
    WARNED = "warned"
    CLAIMED = "claimed"
    UNASSIGNED = "unassigned"
    RESOLVED = "resolved"


# The timer runs, or the stopped flight has no pilot yet.
WAITING = (MonitorLifecycle.MONITORING, MonitorLifecycle.WARNED)
# Not finished.
OPEN = (*WAITING, MonitorLifecycle.CLAIMED)


class MonitorSnapshot(BaseModel):
    """The flight as it was when its monitor started."""

    callsign: str | None = Field(default=None, description="Scheduled flight callsign")
    origin_icao: str | None = Field(default=None, description="Departure airport ICAO code")
    destination_icao: str | None = Field(default=None, description="Arrival airport ICAO code")
    crew_user_ids: list[str] = Field(
        default_factory=list, description="Infinite Flight user UUIDs of the crew"
    )


class ScheduleMonitor(BaseModel):
    """One row of ``if_schedule_monitor_state``."""

    schedule_id: str = Field(..., description="Infinite Flight schedule UUID")
    monitor_type: MonitorType = Field(..., description="Takeoff timer or stopped flight")
    aircraft_id: str = Field(..., description="Organization aircraft UUID")
    registration: str = Field(..., description="Airframe registration")
    lifecycle: MonitorLifecycle = Field(
        default=MonitorLifecycle.MONITORING, description="Where the monitor is in its life"
    )
    timer_started_at: datetime = Field(
        ..., description="UTC start of the timer, or when the aircraft stopped"
    )
    parked_icao: str | None = Field(default=None, description="Where the takeoff timer runs")
    limit_hours: int | None = Field(default=None, description="Length of the takeoff timer")
    warning_sent_at: datetime | None = Field(default=None, description="Last reminder, UTC")
    warning_attempts: int = Field(default=0, description="Reminders tried")
    claim_user_id: str | None = Field(
        default=None, description="Infinite Flight user who holds the flight"
    )
    alert_channel_id: str | None = Field(default=None, description="Discord channel ID")
    alert_message_id: str | None = Field(default=None, description="Discord message ID")
    snapshot: MonitorSnapshot | None = Field(
        default=None, description="The flight when the monitor started"
    )
    updated_at: datetime | None = Field(default=None, description="Last change, UTC")

    @field_validator("timer_started_at", "warning_sent_at", "updated_at", mode="before")
    @classmethod
    def _coerce_utc(cls, value: Any) -> datetime | None:
        return None if value is None else normalize_utc_datetime(value)

    @field_validator("warning_attempts", mode="before")
    @classmethod
    def _no_attempts(cls, value: Any) -> Any:
        return 0 if value is None else value

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "ScheduleMonitor":
        """Build a monitor from its table row. An unreadable snapshot counts as none."""
        values = dict(row)
        raw = values.pop("snapshot_json", None)
        try:
            values["snapshot"] = MonitorSnapshot.model_validate(json.loads(raw)) if raw else None
        except ValueError:
            values["snapshot"] = None
        return cls.model_validate(values)

    @property
    def crew_user_ids(self) -> set[str]:
        """The pilots this monitor was started for."""
        crew = set(self.snapshot.crew_user_ids) if self.snapshot else set()
        return crew | ({self.claim_user_id} if self.claim_user_id else set())


class AircraftAlert(BaseModel):
    """One row of ``if_aircraft_alerts``."""

    aircraft_id: str = Field(..., description="Organization aircraft UUID")
    registration: str = Field(..., description="Airframe registration")
    status_text: str = Field(..., description="Short status, e.g. PARKED AT OTHH")
    has_active_routes: bool = Field(..., description="Whether an open schedule is left")
    route_alert_sent: bool = Field(..., description="Whether running out was announced")
    updated_at: datetime | None = Field(default=None, description="Last change, UTC")

    @field_validator("updated_at", mode="before")
    @classmethod
    def _coerce_utc(cls, value: Any) -> datetime | None:
        return None if value is None else normalize_utc_datetime(value)
