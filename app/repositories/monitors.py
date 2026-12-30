"""Reads and writes ``if_schedule_monitor_state`` and ``if_aircraft_alerts``.

Changes that depend on the current state are single conditional updates, so two callers
cannot both succeed. The tables are created by hand from ``deploy/sql/monitors.sql``.
"""

from collections.abc import AsyncIterator, Collection, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import aiomysql

from app.models.monitors import (
    OPEN,
    AircraftAlert,
    MonitorLifecycle,
    MonitorType,
    ScheduleMonitor,
)
from app.models.oauth import normalize_utc_datetime
from app.upstream.database import DatabaseManager

_MONITOR_COLUMNS = (
    "schedule_id, monitor_type, aircraft_id, registration, lifecycle, timer_started_at, "
    "parked_icao, limit_hours, warning_sent_at, warning_attempts, claim_user_id, "
    "alert_channel_id, alert_message_id, snapshot_json, updated_at"
)
_ALERT_COLUMNS = (
    "aircraft_id, registration, status_text, has_active_routes, route_alert_sent, updated_at"
)
# What Discord was not told yet. Parameters: now, warning minutes.
_NEEDS_NOTIFICATION = (
    "(lifecycle = 'monitoring' AND ("
    "(monitor_type = 'stopped' AND alert_message_id IS NULL) OR "
    "(monitor_type = 'takeoff' AND "
    "TIMESTAMPDIFF(MINUTE, timer_started_at, %s) >= COALESCE(limit_hours, 0) * 60 - %s)))"
)
_ACK_COLUMNS = ("warning_sent_at", "warning_attempts", "alert_channel_id", "alert_message_id")


class MonitorStoreError(Exception):
    """The database failed or the monitor tables are missing."""


@asynccontextmanager
async def _store() -> AsyncIterator[None]:
    try:
        yield
    except (aiomysql.MySQLError, OSError, TimeoutError) as exc:
        raise MonitorStoreError("The monitor tables are unavailable.") from exc


def utc_now() -> datetime:
    """Current UTC time in whole seconds, as the tables store it."""
    return datetime.now(UTC).replace(microsecond=0)


def _sql_time(value: datetime | None) -> datetime | None:
    """Naive UTC without microseconds, which MySQL would round."""
    if value is None:
        return None
    return normalize_utc_datetime(value).replace(tzinfo=None, microsecond=0)


def _marks(values: Collection[Any]) -> str:
    return ", ".join(["%s"] * len(values))


def _normalize_registration(value: str) -> str:
    return value.replace("-", "").strip().upper()


class MonitorsRepository:
    """Takeoff timers and stopped flights, one row per schedule."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    async def get(self, schedule_id: str) -> ScheduleMonitor | None:
        """Return the monitor of a schedule, open or closed."""
        async with _store():
            row = await self._db.fetch_one(
                f"SELECT {_MONITOR_COLUMNS} FROM if_schedule_monitor_state WHERE schedule_id = %s",
                (schedule_id,),
            )
        return ScheduleMonitor.from_row(row) if row else None

    async def find(
        self,
        *,
        monitor_type: MonitorType | None = None,
        lifecycle: MonitorLifecycle | None = None,
        registration_or_id: str | None = None,
        needs_notification: bool | None = None,
        warning_hours: int = 0,
        now: datetime | None = None,
        limit: int = 100,
    ) -> list[ScheduleMonitor]:
        """List monitors, last changed first."""
        where: list[str] = []
        params: list[Any] = []
        if monitor_type is not None:
            where.append("monitor_type = %s")
            params.append(monitor_type.value)
        if lifecycle is not None:
            where.append("lifecycle = %s")
            params.append(lifecycle.value)
        if registration_or_id is not None:
            where.append("(aircraft_id = %s OR REPLACE(UPPER(registration), '-', '') = %s)")
            params += [registration_or_id.strip(), _normalize_registration(registration_or_id)]
        if needs_notification is not None:
            where.append(_NEEDS_NOTIFICATION if needs_notification else f"NOT {_NEEDS_NOTIFICATION}")
            params += [_sql_time(now or utc_now()), warning_hours * 60]
        condition = f"WHERE {' AND '.join(where)} " if where else ""
        async with _store():
            rows = await self._db.fetch_all(
                f"SELECT {_MONITOR_COLUMNS} FROM if_schedule_monitor_state {condition}"
                "ORDER BY updated_at DESC, schedule_id LIMIT %s",
                (*params, limit),
            )
        return [ScheduleMonitor.from_row(row) for row in rows]

    async def find_current(self, schedule_ids: Collection[str]) -> dict[str, ScheduleMonitor]:
        """Monitors still in use, and those of the given schedules in any state."""
        ids = sorted(schedule_ids)
        of_schedules = f" OR schedule_id IN ({_marks(ids)})" if ids else ""
        async with _store():
            rows = await self._db.fetch_all(
                f"SELECT {_MONITOR_COLUMNS} FROM if_schedule_monitor_state "
                f"WHERE lifecycle IN ({_marks(OPEN)}) "
                f"OR (monitor_type = 'stopped' AND lifecycle = 'unassigned'){of_schedules}",
                (*(state.value for state in OPEN), *ids),
            )
        return {row["schedule_id"]: ScheduleMonitor.from_row(row) for row in rows}

    async def start(self, monitor: ScheduleMonitor) -> None:
        """Start a monitor, replacing what the schedule had before."""
        snapshot = monitor.snapshot.model_dump_json() if monitor.snapshot else None
        updates = ", ".join(
            f"{column} = VALUES({column})"
            for column in _MONITOR_COLUMNS.split(", ")
            if column != "schedule_id"
        )
        async with _store():
            await self._db.execute(
                f"INSERT INTO if_schedule_monitor_state ({_MONITOR_COLUMNS}) "
                f"VALUES ({_marks(range(15))}) ON DUPLICATE KEY UPDATE {updates}",
                (
                    monitor.schedule_id,
                    monitor.monitor_type.value,
                    monitor.aircraft_id,
                    monitor.registration,
                    monitor.lifecycle.value,
                    _sql_time(monitor.timer_started_at),
                    monitor.parked_icao,
                    monitor.limit_hours,
                    _sql_time(monitor.warning_sent_at),
                    monitor.warning_attempts,
                    monitor.claim_user_id,
                    monitor.alert_channel_id,
                    monitor.alert_message_id,
                    snapshot,
                    _sql_time(monitor.updated_at or utc_now()),
                ),
            )

    async def move(
        self,
        schedule_id: str,
        to: MonitorLifecycle,
        *,
        allowed: Sequence[MonitorLifecycle],
        timer_started_at: datetime | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Change the lifecycle if it is one of ``allowed``. False when something else came first.

        With ``timer_started_at``, a timer that was started again meanwhile is left alone.
        """
        same_timer = " AND timer_started_at = %s" if timer_started_at is not None else ""
        params: list[Any] = [
            to.value,
            _sql_time(now or utc_now()),
            schedule_id,
            *(state.value for state in allowed),
        ]
        if timer_started_at is not None:
            params.append(_sql_time(timer_started_at))
        async with _store():
            changed = await self._db.execute(
                "UPDATE if_schedule_monitor_state SET lifecycle = %s, updated_at = %s "
                f"WHERE schedule_id = %s AND lifecycle IN ({_marks(allowed)}){same_timer}",
                tuple(params),
            )
        return changed > 0

    async def claim_stopped(self, schedule_id: str, user_id: str) -> bool:
        """Give a stopped flight to one pilot. False when it is not free."""
        async with _store():
            changed = await self._db.execute(
                "UPDATE if_schedule_monitor_state "
                "SET lifecycle = 'claimed', claim_user_id = %s, updated_at = %s "
                "WHERE schedule_id = %s AND monitor_type = 'stopped' "
                "AND lifecycle IN ('monitoring', 'warned', 'unassigned')",
                (user_id, _sql_time(utc_now()), schedule_id),
            )
        return changed > 0

    async def undo_claim(self, before: ScheduleMonitor, user_id: str) -> bool:
        """Put a stopped flight back to what it was before this pilot claimed it."""
        async with _store():
            changed = await self._db.execute(
                "UPDATE if_schedule_monitor_state "
                "SET lifecycle = %s, claim_user_id = %s, updated_at = %s "
                "WHERE schedule_id = %s AND lifecycle = 'claimed' AND claim_user_id = %s",
                (
                    before.lifecycle.value,
                    before.claim_user_id,
                    _sql_time(utc_now()),
                    before.schedule_id,
                    user_id,
                ),
            )
        return changed > 0

    async def acknowledge(
        self, schedule_id: str, sent: dict[str, Any], *, warning_hours: int
    ) -> None:
        """Record what was sent to Discord. A reminder near the deadline makes a timer warned."""
        columns = [column for column in _ACK_COLUMNS if column in sent]
        if not columns:
            return
        assignments: list[str] = []
        params: list[Any] = []
        warned_at = _sql_time(sent.get("warning_sent_at"))
        if warned_at is not None:
            assignments.append(
                "lifecycle = CASE WHEN monitor_type = 'takeoff' AND lifecycle = 'monitoring' "
                "AND TIMESTAMPDIFF(MINUTE, timer_started_at, %s) "
                ">= COALESCE(limit_hours, 0) * 60 - %s THEN 'warned' ELSE lifecycle END"
            )
            params += [warned_at, warning_hours * 60]
        for column in columns:
            assignments.append(f"{column} = %s")
            params.append(warned_at if column == "warning_sent_at" else sent[column])
        async with _store():
            await self._db.execute(
                f"UPDATE if_schedule_monitor_state SET {', '.join(assignments)}, updated_at = %s "
                "WHERE schedule_id = %s",
                (*params, _sql_time(utc_now()), schedule_id),
            )


class AircraftAlertsRepository:
    """Status and route availability, one row per aircraft."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    async def get(self, aircraft_id: str) -> AircraftAlert | None:
        """Return the alert row of an aircraft."""
        async with _store():
            row = await self._db.fetch_one(
                f"SELECT {_ALERT_COLUMNS} FROM if_aircraft_alerts WHERE aircraft_id = %s",
                (aircraft_id,),
            )
        return AircraftAlert.model_validate(row) if row else None

    async def find(self, *, needs_route_alert: bool | None = None) -> list[AircraftAlert]:
        """List alert rows by registration."""
        due = "(has_active_routes = 0 AND route_alert_sent = 0)"
        condition = ""
        if needs_route_alert is not None:
            condition = f"WHERE {due} " if needs_route_alert else f"WHERE NOT {due} "
        async with _store():
            rows = await self._db.fetch_all(
                f"SELECT {_ALERT_COLUMNS} FROM if_aircraft_alerts {condition}ORDER BY registration"
            )
        return [AircraftAlert.model_validate(row) for row in rows]

    async def save(
        self, aircraft_id: str, registration: str, status_text: str, has_active_routes: bool
    ) -> None:
        """Store the current status.

        Routes that are back make the next alert due again. An aircraft first seen without
        routes counts as announced.
        """
        async with _store():
            await self._db.execute(
                f"INSERT INTO if_aircraft_alerts ({_ALERT_COLUMNS}) "
                "VALUES (%s, %s, %s, %s, %s, %s) ON DUPLICATE KEY UPDATE "
                "registration = VALUES(registration), status_text = VALUES(status_text), "
                "has_active_routes = VALUES(has_active_routes), "
                "route_alert_sent = CASE WHEN VALUES(has_active_routes) = 1 THEN 0 "
                "ELSE route_alert_sent END, "
                "updated_at = VALUES(updated_at)",
                (
                    aircraft_id,
                    registration,
                    status_text,
                    int(has_active_routes),
                    int(not has_active_routes),
                    _sql_time(utc_now()),
                ),
            )

    async def acknowledge(self, aircraft_id: str) -> None:
        """Record that the route alert was sent, unless the aircraft has routes again."""
        async with _store():
            await self._db.execute(
                "UPDATE if_aircraft_alerts SET route_alert_sent = 1, updated_at = %s "
                "WHERE aircraft_id = %s AND has_active_routes = 0",
                (_sql_time(utc_now()), aircraft_id),
            )
