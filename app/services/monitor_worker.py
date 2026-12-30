"""Watches takeoff timers and stopped flights (docs/fleet-fusion-engine.md section 6).

One background task in the single gateway process. The rules live here; how to read and change
Infinite Flight is behind ``MonitorSource``.
"""

import asyncio
import contextlib
import logging
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Protocol

from app.config import Settings
from app.models.fleet import (
    AircraftState,
    LiveAircraftState,
    LiveFleetSnapshot,
    OrganizationScheduleItem,
    ScheduleMetadata,
)
from app.models.monitors import (
    OPEN,
    WAITING,
    AircraftAlert,
    MonitorLifecycle,
    MonitorSnapshot,
    MonitorType,
    ScheduleMonitor,
)
from app.models.oauth import normalize_utc_datetime
from app.repositories.monitors import AircraftAlertsRepository, MonitorsRepository, utc_now

logger = logging.getLogger("oryxgate.services.monitor_worker")

# A claim or release may be newer than the schedules read for a cycle. Until a monitor is this
# old, missing or other crew is not believed.
SETTLE_TIME = timedelta(minutes=5)
# A timer this long past its limit that this process never saw running was not being enforced:
# the worker was off, or the row was copied from the bot. The pilot then gets a last notice.
OVERDUE_AFTER = timedelta(minutes=30)
MIN_NOTICE = timedelta(hours=1)

_AIRBORNE_STATUSES = frozenset({"TAKEOFF", "INFLIGHT", "DIVERTED"})
_DEPARTED_STATUSES = _AIRBORNE_STATUSES | {"TAXIINGTOPARKING"}


class MonitorSource(Protocol):
    """What the worker needs from Infinite Flight. Every method raises on an upstream error."""

    async def schedules(self) -> list[OrganizationScheduleItem]:
        """All open schedules by aircraft and sequence, never a part of them."""
        ...

    async def snapshot(self) -> LiveFleetSnapshot: ...

    async def current_schedule(self, schedule_id: str) -> OrganizationScheduleItem | None:
        """The schedule as it is now, or None when it is no longer open."""
        ...

    async def aircraft_flights(self, aircraft_id: str) -> list[dict[str, Any]]: ...

    async def pilot_flights(self, user_id: str) -> list[dict[str, Any]]: ...

    async def remove_crew(self, schedule_id: str, user_id: str) -> None: ...

    def crew_lock(self, aircraft_id: str) -> asyncio.Lock:
        """Held by everything that changes the crew or schedules of this aircraft."""
        ...

    def forget_schedules(self) -> None:
        """Drop cached schedules after a change."""
        ...


def _plain(value: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", (value or "").upper())


def _crew(schedule: ScheduleMetadata) -> list[str]:
    return [member.user_id for member in schedule.crew]


def has_departed(schedule: ScheduleMetadata) -> bool:
    return (
        schedule.actual_departure_utc is not None
        or _plain(schedule.status) in _DEPARTED_STATUSES
    )


def _position_is_known(aircraft: LiveAircraftState) -> bool:
    """False when Infinite Flight did not return the position, which looks like parked."""
    return aircraft.v3_state is not None or aircraft.multiplayer.is_in_multiplayer


def can_run_timer(aircraft: LiveAircraftState) -> bool:
    """Hangared aircraft and those in maintenance have no takeoff timer."""
    return not aircraft.is_hangared and aircraft.v3_state != "Maintenance"


def takeoff_limit_hours(settings: Settings, registration: str, airport: str | None) -> int:
    """Hours a pilot has to take off: fewer at a hub of the aircraft's airline."""
    hubs = settings.monitor_partner_hubs.get(_plain(registration), settings.monitor_hub_icaos)
    if airport is not None and airport.upper() in hubs:
        return settings.monitor_hub_hours
    return settings.monitor_outstation_hours


def takeoff_monitor(
    settings: Settings,
    aircraft: LiveAircraftState,
    schedule_id: str,
    flight: MonitorSnapshot,
    now: datetime,
) -> ScheduleMonitor:
    """A takeoff timer for this crew that starts now."""
    airport = aircraft.nearest_airport_icao or flight.origin_icao
    return ScheduleMonitor(
        schedule_id=schedule_id,
        monitor_type=MonitorType.TAKEOFF,
        aircraft_id=aircraft.aircraft_id,
        registration=aircraft.registration,
        timer_started_at=now,
        parked_icao=airport,
        limit_hours=takeoff_limit_hours(settings, aircraft.registration, airport),
        claim_user_id=next(iter(flight.crew_user_ids), None),
        snapshot=flight,
        updated_at=now,
    )


def flight_snapshot(schedule: ScheduleMetadata, crew: Sequence[str]) -> MonitorSnapshot:
    """The parts of a schedule a monitor keeps."""
    return MonitorSnapshot(
        callsign=schedule.callsign,
        origin_icao=schedule.origin_icao,
        destination_icao=schedule.destination_icao,
        crew_user_ids=list(crew),
    )


def _status_text(aircraft: LiveAircraftState) -> str:
    if aircraft.state is AircraftState.STOPPED:
        return "STOPPED IN AIR"
    if aircraft.state is AircraftState.IN_FLIGHT:
        return "ENROUTE"
    if aircraft.v3_state == "Maintenance":
        return "IN MAINTENANCE"
    airport = aircraft.nearest_airport_icao or aircraft.next_departure_icao
    return f"PARKED AT {airport}" if airport else "PARKED"


class MonitorWorker:
    """Runs the monitor cycle until it is stopped."""

    def __init__(
        self,
        *,
        source: MonitorSource,
        monitors: MonitorsRepository,
        alerts: AircraftAlertsRepository,
        settings: Settings,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        self._source = source
        self._monitors = monitors
        self._alerts = alerts
        self._settings = settings
        self._clock = clock
        self._task: asyncio.Task[None] | None = None
        # Flights seen stopped in the last cycle. One failed track request can make a flying
        # aircraft look stopped, so a stopped flight needs two cycles.
        self._seen_stopped: set[str] = set()
        # Timers seen before their limit, so a later delay is only Infinite Flight failing.
        self._watched: set[tuple[str, datetime]] = set()

    def start(self) -> None:
        """Start the background task."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        """Cancel the background task and wait for it."""
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._task = None

    async def _run(self) -> None:
        while True:
            try:
                await self.run_cycle()
            except Exception as exc:
                logger.warning("Monitor cycle failed, trying again next time: %s", exc)
            await asyncio.sleep(self._settings.monitor_interval_seconds)

    async def run_cycle(self) -> None:
        """Look at the whole fleet once."""
        schedules = await self._source.schedules()
        snapshot = await self._source.snapshot()
        by_id = {schedule.id: schedule for schedule in schedules if schedule.id}
        # Sorted by sequence, so the first one with crew is the next to depart.
        next_up: dict[str, OrganizationScheduleItem] = {}
        for schedule in by_id.values():
            if schedule.aircraft_id and schedule.crew:
                next_up.setdefault(schedule.aircraft_id, schedule)
        try:
            await self._watch_flights(snapshot.aircraft, by_id, next_up)
        except Exception as exc:
            logger.warning("Could not check takeoff timers and stopped flights: %s", exc)
        try:
            await self._update_alerts(snapshot.aircraft, schedules)
        except Exception as exc:
            logger.warning("Could not update the aircraft alerts: %s", exc)

    # ------------------------------------------------------------------
    # Takeoff timers and stopped flights
    # ------------------------------------------------------------------

    async def _watch_flights(
        self,
        fleet: Iterable[LiveAircraftState],
        by_id: Mapping[str, OrganizationScheduleItem],
        next_up: Mapping[str, OrganizationScheduleItem],
    ) -> None:
        aircraft_by_id = {aircraft.aircraft_id: aircraft for aircraft in fleet}
        current = await self._monitors.find_current(by_id)
        for schedule_id, monitor in list(current.items()):
            if monitor.monitor_type is MonitorType.TAKEOFF and monitor.lifecycle not in WAITING:
                continue
            if monitor.lifecycle is MonitorLifecycle.RESOLVED:
                continue
            schedule = by_id.get(schedule_id)
            aircraft = aircraft_by_id.get(monitor.aircraft_id)
            try:
                if monitor.monitor_type is MonitorType.STOPPED:
                    updated = await self._check_stopped(monitor, schedule, aircraft)
                else:
                    updated = await self._check_timer(
                        monitor, schedule, aircraft, next_up.get(monitor.aircraft_id)
                    )
                current[schedule_id] = updated
            except Exception as exc:
                logger.warning(
                    "Could not check %s (schedule %s), trying again next time: %s",
                    monitor.registration,
                    schedule_id,
                    exc,
                )

        stopped_before = self._seen_stopped
        self._seen_stopped = {
            flight.id
            for aircraft in aircraft_by_id.values()
            if aircraft.state is AircraftState.STOPPED
            and (flight := aircraft.active_schedule) is not None
            and flight.id is not None
        }
        for aircraft in aircraft_by_id.values():
            if aircraft.state is AircraftState.STOPPED:
                flight = aircraft.active_schedule
                if flight is None or flight.id not in stopped_before:
                    continue
            new = self._missing_monitor(
                aircraft, by_id, next_up.get(aircraft.aircraft_id), current
            )
            if new is not None:
                await self._monitors.start(new)
                self._watched.add((new.schedule_id, new.timer_started_at))
                logger.info(
                    "Watching %s of %s (schedule %s)",
                    new.monitor_type.value,
                    new.registration,
                    new.schedule_id,
                )

    def _missing_monitor(
        self,
        aircraft: LiveAircraftState,
        by_id: Mapping[str, OrganizationScheduleItem],
        next_up: OrganizationScheduleItem | None,
        current: Mapping[str, ScheduleMonitor],
    ) -> ScheduleMonitor | None:
        """The monitor this aircraft should have and does not."""
        if aircraft.state is AircraftState.STOPPED:
            flight = aircraft.active_schedule
            if flight is None or flight.id is None or flight.id not in by_id:
                return None
            if _plain(flight.status) not in _AIRBORNE_STATUSES:
                return None
            known = current.get(flight.id)
            if (
                known is not None
                and known.monitor_type is MonitorType.STOPPED
                and known.lifecycle is not MonitorLifecycle.RESOLVED
            ):
                return None
            return self._stopped_monitor(aircraft, flight.id, flight)

        if not (aircraft.is_parked and can_run_timer(aircraft) and _position_is_known(aircraft)):
            return None
        if next_up is None or next_up.id is None or has_departed(next_up):
            return None
        known = current.get(next_up.id)
        if known is not None and known.lifecycle is not MonitorLifecycle.RESOLVED:
            released = known.lifecycle is MonitorLifecycle.UNASSIGNED
            if not (released and self._is_settled(known)):
                return None
        return self._timer(aircraft, next_up.id, next_up)

    def _timer(
        self, aircraft: LiveAircraftState, schedule_id: str, schedule: ScheduleMetadata
    ) -> ScheduleMonitor:
        flight = flight_snapshot(schedule, _crew(schedule))
        return takeoff_monitor(self._settings, aircraft, schedule_id, flight, self._clock())

    def _stopped_monitor(
        self, aircraft: LiveAircraftState, schedule_id: str, flight: ScheduleMetadata
    ) -> ScheduleMonitor:
        crew = _crew(flight)
        last_pilot = aircraft.pilot.user_id if aircraft.pilot else None
        # Crew without the last pilot: someone already took the flight over.
        taken_over = bool(crew) and last_pilot is not None and last_pilot not in crew
        now = self._clock()
        return ScheduleMonitor(
            schedule_id=schedule_id,
            monitor_type=MonitorType.STOPPED,
            aircraft_id=aircraft.aircraft_id,
            registration=aircraft.registration,
            lifecycle=MonitorLifecycle.CLAIMED if taken_over else MonitorLifecycle.MONITORING,
            timer_started_at=aircraft.stopped_since or now,
            claim_user_id=crew[0] if taken_over else None,
            snapshot=flight_snapshot(flight, crew or ([last_pilot] if last_pilot else [])),
            updated_at=now,
        )

    async def _check_stopped(
        self,
        monitor: ScheduleMonitor,
        schedule: OrganizationScheduleItem | None,
        aircraft: LiveAircraftState | None,
    ) -> ScheduleMonitor:
        """Close a stopped flight that went on, landed or was cancelled."""
        if schedule is not None:
            if aircraft is None:
                return monitor
            if aircraft.state is AircraftState.STOPPED:
                flight = aircraft.active_schedule
                if flight is None or flight.id == monitor.schedule_id:
                    return monitor
            elif aircraft.state is AircraftState.ON_GROUND and not _position_is_known(aircraft):
                return monitor
        return await self._move(
            monitor,
            MonitorLifecycle.RESOLVED,
            allowed=(*OPEN, MonitorLifecycle.UNASSIGNED),
        )

    async def _check_timer(
        self,
        monitor: ScheduleMonitor,
        schedule: OrganizationScheduleItem | None,
        aircraft: LiveAircraftState | None,
        next_up: OrganizationScheduleItem | None,
    ) -> ScheduleMonitor:
        """Close, restart or enforce a running takeoff timer."""
        settled = self._is_settled(monitor)
        if schedule is None:
            return await self._move(monitor, MonitorLifecycle.RESOLVED) if settled else monitor
        if has_departed(schedule):
            return await self._move(monitor, MonitorLifecycle.RESOLVED)
        if aircraft is None:
            return monitor
        if aircraft.state is not AircraftState.ON_GROUND or not can_run_timer(aircraft):
            return await self._move(monitor, MonitorLifecycle.RESOLVED)

        crew = _crew(schedule)
        if not crew:
            return await self._move(monitor, MonitorLifecycle.UNASSIGNED) if settled else monitor
        if monitor.crew_user_ids and monitor.crew_user_ids.isdisjoint(crew):
            if not settled:
                return monitor
            restarted = self._timer(aircraft, monitor.schedule_id, schedule)
            await self._monitors.start(restarted)
            return restarted
        if next_up is not None and next_up.id != monitor.schedule_id:
            # Another flight leaves first.
            return await self._move(monitor, MonitorLifecycle.RESOLVED) if settled else monitor
        departure = schedule.scheduled_departure_utc
        if departure is not None:
            departure = normalize_utc_datetime(departure).replace(microsecond=0)
            if departure > monitor.timer_started_at:
                # A flight booked ahead: the time to take off counts from its departure.
                return await self._restart(monitor, aircraft, schedule, departure)
        limit = timedelta(hours=monitor.limit_hours or self._settings.monitor_outstation_hours)
        overdue = self._clock() - (monitor.timer_started_at + limit)
        watched = (monitor.schedule_id, monitor.timer_started_at)
        if overdue < timedelta(0):
            self._watched.add(watched)
            return monitor
        if overdue > OVERDUE_AFTER and watched not in self._watched:
            notice = max(MIN_NOTICE, timedelta(hours=self._settings.monitor_warning_hours))
            logger.info(
                "%s (schedule %s) is overdue; releasing in %s unless it departs",
                monitor.registration,
                monitor.schedule_id,
                notice,
            )
            return await self._restart(
                monitor, aircraft, schedule, self._clock() - limit + notice
            )
        async with self._source.crew_lock(monitor.aircraft_id):
            return await self._release(monitor)

    async def _restart(
        self,
        monitor: ScheduleMonitor,
        aircraft: LiveAircraftState,
        schedule: ScheduleMetadata,
        started_at: datetime,
    ) -> ScheduleMonitor:
        timer = self._timer(aircraft, monitor.schedule_id, schedule)
        restarted = timer.model_copy(update={"timer_started_at": started_at})
        await self._monitors.start(restarted)
        return restarted

    async def _release(self, monitor: ScheduleMonitor) -> ScheduleMonitor:
        """Take the crew off a flight that did not depart in time.

        Asks Infinite Flight again first. Any error leaves everything as it is.
        """
        # Read under the crew lock: a claim may have started a new timer meanwhile.
        stored = await self._monitors.get(monitor.schedule_id)
        if (
            stored is None
            or stored.lifecycle not in WAITING
            or stored.timer_started_at != monitor.timer_started_at
        ):
            return stored or monitor
        schedule = await self._source.current_schedule(monitor.schedule_id)
        if schedule is None or has_departed(schedule):
            return await self._move(monitor, MonitorLifecycle.RESOLVED)
        crew = _crew(schedule)
        if crew and monitor.crew_user_ids and monitor.crew_user_ids.isdisjoint(crew):
            return monitor
        if await self._has_flown(monitor, schedule, crew):
            logger.info(
                "%s (schedule %s) flew since the timer started; crew stays",
                monitor.registration,
                monitor.schedule_id,
            )
            return await self._move(monitor, MonitorLifecycle.RESOLVED)
        try:
            for user_id in crew:
                await self._source.remove_crew(monitor.schedule_id, user_id)
        finally:
            self._source.forget_schedules()
        logger.info(
            "Released %s (schedule %s) from %s: no takeoff in %s hours",
            monitor.registration,
            monitor.schedule_id,
            ", ".join(crew) or "nobody",
            monitor.limit_hours,
        )
        return await self._move(monitor, MonitorLifecycle.UNASSIGNED)

    async def _has_flown(
        self, monitor: ScheduleMonitor, schedule: ScheduleMetadata, crew: Sequence[str]
    ) -> bool:
        since = monitor.timer_started_at
        for flight in await self._source.aircraft_flights(monitor.aircraft_id):
            departed_at = flight.get("actualDepartureUtc")
            if departed_at is not None and normalize_utc_datetime(departed_at) >= since:
                return True
        names = {_plain(schedule.callsign), _plain(monitor.registration)}
        for user_id in crew:
            for flight in await self._source.pilot_flights(user_id):
                if (
                    _plain(str(flight.get("callsign") or "")) in names
                    and float(flight.get("totalTime") or 0) > 0
                    and normalize_utc_datetime(flight.get("created")) >= since
                ):
                    return True
        return False

    def _is_settled(self, monitor: ScheduleMonitor) -> bool:
        return monitor.updated_at is None or self._clock() - monitor.updated_at >= SETTLE_TIME

    async def _move(
        self,
        monitor: ScheduleMonitor,
        to: MonitorLifecycle,
        *,
        allowed: Sequence[MonitorLifecycle] = WAITING,
    ) -> ScheduleMonitor:
        now = self._clock()
        moved = await self._monitors.move(
            monitor.schedule_id,
            to,
            allowed=allowed,
            timer_started_at=monitor.timer_started_at,
            now=now,
        )
        if not moved:
            # A request changed it meanwhile; the next cycle reads it again.
            return monitor
        logger.info(
            "%s of %s (schedule %s) is %s",
            monitor.monitor_type.value,
            monitor.registration,
            monitor.schedule_id,
            to.value,
        )
        return monitor.model_copy(update={"lifecycle": to, "updated_at": now})

    # ------------------------------------------------------------------
    # Aircraft alerts
    # ------------------------------------------------------------------

    async def _update_alerts(
        self,
        fleet: Iterable[LiveAircraftState],
        schedules: Iterable[OrganizationScheduleItem],
    ) -> None:
        with_routes = {schedule.aircraft_id for schedule in schedules}
        if not with_routes:
            # A whole fleet without routes is more likely a wrong answer than the truth.
            logger.warning("Infinite Flight returned no schedules; aircraft alerts stay as they are")
            return
        known: dict[str, AircraftAlert] = {
            alert.aircraft_id: alert for alert in await self._alerts.find()
        }
        for aircraft in fleet:
            before = known.get(aircraft.aircraft_id)
            status = _status_text(aircraft)
            if before and not aircraft.is_hangared and not _position_is_known(aircraft):
                status = before.status_text
            routes = aircraft.aircraft_id in with_routes
            if (
                before is None
                or (before.registration, before.status_text) != (aircraft.registration, status)
                or before.has_active_routes != routes
            ):
                await self._alerts.save(
                    aircraft.aircraft_id, aircraft.registration, status, routes
                )
