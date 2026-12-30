"""Unit tests for the monitor worker (GATE-4)."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI

from app.config import Settings
from app.core.exceptions import IFLiveAPIError
from app.models.fleet import (
    AircraftState,
    LiveAircraftState,
    LiveFleetSnapshot,
    OrganizationScheduleItem,
    PilotMetadata,
    ScheduleMetadata,
)
from app.models.monitors import ScheduleMonitor
from app.repositories.monitors import AircraftAlertsRepository, MonitorsRepository, utc_now
from app.services.monitor_worker import MonitorWorker, takeoff_limit_hours
from tests.monitor_store import MonitorStore


def _aircraft(**changes: Any) -> LiveAircraftState:
    values: dict[str, Any] = {
        "aircraft_id": "ac-1",
        "registration": "A7-APC",
        "state": AircraftState.ON_GROUND,
        "is_on_ground": True,
        "is_parked": True,
        "v3_state": "OnGround",
        "nearest_airport_icao": "OTHH",
    }
    return LiveAircraftState.model_validate({**values, **changes})


def _leg(schedule_id: str = "s-1", crew: tuple[str, ...] = ("a",), **changes: Any) -> Any:
    values: dict[str, Any] = {
        "id": schedule_id,
        "aircraft_id": "ac-1",
        "callsign": "QTR1",
        "origin_icao": "OTHH",
        "destination_icao": "EGLL",
        "status": "Scheduled",
        "crew": [PilotMetadata(user_id=user) for user in crew],
    }
    return OrganizationScheduleItem.model_validate({**values, **changes})


def _in_the_air(state: AircraftState, crew: tuple[str, ...] = ("a",), **changes: Any) -> Any:
    flight = ScheduleMetadata.model_validate(_leg(crew=crew, status="InFlight").model_dump())
    return _aircraft(
        **{
            "state": state,
            "is_on_ground": False,
            "is_parked": False,
            "v3_state": "Stopped" if state is AircraftState.STOPPED else "InFlight",
            "nearest_airport_icao": None,
            "pilot": PilotMetadata(user_id="a"),
            "active_schedule": flight,
            **changes,
        }
    )


class World:
    """Infinite Flight, the database and the clock."""

    def __init__(self, settings: Settings) -> None:
        self.store = MonitorStore()
        self.monitors = MonitorsRepository(self.store.manager)
        self.alerts = AircraftAlertsRepository(self.store.manager)
        self.now = utc_now()
        self.legs: list[OrganizationScheduleItem] = [_leg()]
        self.fleet: list[LiveAircraftState] = [_aircraft()]
        self.fresh_legs: list[OrganizationScheduleItem] | None = None
        self.flown: list[dict[str, Any]] = []
        self.logbooks: dict[str, list[dict[str, Any]]] = {}
        self.removed: list[tuple[str, str]] = []
        self.broken: set[str] = set()
        self.lock = asyncio.Lock()
        self.worker = MonitorWorker(
            source=self,
            monitors=self.monitors,
            alerts=self.alerts,
            settings=settings,
            clock=lambda: self.now,
        )

    def _answer(self, what: str) -> None:
        if what in self.broken:
            raise IFLiveAPIError("Infinite Flight is down", status_code=503)

    async def schedules(self) -> list[OrganizationScheduleItem]:
        self._answer("schedules")
        return self.legs

    async def snapshot(self) -> LiveFleetSnapshot:
        self._answer("snapshot")
        return LiveFleetSnapshot.from_aircraft(self.fleet)

    async def current_schedule(self, schedule_id: str) -> OrganizationScheduleItem | None:
        self._answer("current_schedule")
        legs = self.legs if self.fresh_legs is None else self.fresh_legs
        return next((leg for leg in legs if leg.id == schedule_id), None)

    async def aircraft_flights(self, aircraft_id: str) -> list[dict[str, Any]]:
        self._answer("aircraft_flights")
        return self.flown

    async def pilot_flights(self, user_id: str) -> list[dict[str, Any]]:
        self._answer("pilot_flights")
        return self.logbooks.get(user_id, [])

    async def remove_crew(self, schedule_id: str, user_id: str) -> None:
        assert self.lock.locked()
        self._answer(f"remove_crew:{user_id}")
        self.removed.append((schedule_id, user_id))
        self.legs = [
            leg.model_copy(update={"crew": [m for m in leg.crew if m.user_id != user_id]})
            if leg.id == schedule_id
            else leg
            for leg in self.legs
        ]

    def crew_lock(self, aircraft_id: str) -> asyncio.Lock:
        return self.lock

    def forget_schedules(self) -> None:
        return None

    async def after(self, *, hours: float = 0, minutes: float = 0) -> None:
        """Let time pass, then run one cycle."""
        self.now += timedelta(hours=hours, minutes=minutes)
        await self.worker.run_cycle()

    async def see_stopped(self) -> None:
        """A stopped flight is taken up in the second cycle that shows it."""
        await self.worker.run_cycle()
        await self.worker.run_cycle()

    async def monitor(self, schedule_id: str = "s-1") -> ScheduleMonitor:
        found = await self.monitors.get(schedule_id)
        assert found is not None
        return found

    async def lifecycle(self, schedule_id: str = "s-1") -> str:
        return (await self.monitor(schedule_id)).lifecycle.value


@pytest.fixture
def world(test_settings: Settings) -> World:
    return World(test_settings)


# ----------------------------------------------------------------------
# Takeoff timers
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("registration", "airport", "hours"),
    [
        ("A7-APC", "OTHH", 6),
        ("A7-APC", "EGLL", 12),
        ("A7-APC", None, 12),
        ("IF-KSKI", "EGLL", 6),
        ("IF-KSKI", "OTHH", 12),
        ("N762AN", "KMIA", 6),
    ],
)
def test_limit_at_hubs_and_outstations(
    test_settings: Settings, registration: str, airport: str | None, hours: int
) -> None:
    assert takeoff_limit_hours(test_settings, registration, airport) == hours


@pytest.mark.parametrize(("airport", "hours"), [("OTHH", 6), ("EGLL", 12)])
async def test_crew_is_released_at_the_limit(world: World, airport: str, hours: int) -> None:
    world.fleet = [_aircraft(nearest_airport_icao=airport)]
    await world.worker.run_cycle()
    started = await world.monitor()
    assert (started.monitor_type, started.lifecycle) == ("takeoff", "monitoring")
    assert (started.parked_icao, started.limit_hours) == (airport, hours)
    assert (started.claim_user_id, started.timer_started_at) == ("a", world.now)

    await world.after(hours=hours, minutes=-1)
    assert await world.lifecycle() == "monitoring"
    assert world.removed == []

    await world.after(minutes=1)
    assert world.removed == [("s-1", "a")]
    released = await world.monitor()
    assert (released.lifecycle, released.claim_user_id) == ("unassigned", "a")

    # Nothing happens again for a flight that has no crew.
    await world.after(minutes=10)
    assert await world.lifecycle() == "unassigned"
    assert len(world.removed) == 1


async def test_a_warned_timer_is_released_too(world: World) -> None:
    await world.worker.run_cycle()
    sent = {"warning_sent_at": world.now + timedelta(hours=5)}
    await world.monitors.acknowledge("s-1", sent, warning_hours=2)
    assert await world.lifecycle() == "warned"
    await world.after(hours=6)
    assert await world.lifecycle() == "unassigned"


@pytest.mark.parametrize(
    "aircraft",
    [
        _aircraft(is_hangared=True, is_parked=False, v3_state=None),
        _aircraft(is_parked=False, v3_state="Maintenance"),
        # Infinite Flight did not return the position.
        _aircraft(v3_state=None, nearest_airport_icao=None),
        _in_the_air(AircraftState.IN_FLIGHT),
    ],
)
async def test_no_timer_starts(world: World, aircraft: LiveAircraftState) -> None:
    world.fleet = [aircraft]
    await world.worker.run_cycle()
    assert await world.monitors.find() == []


@pytest.mark.parametrize(
    "leg",
    [
        _leg(actual_departure_utc=datetime(2026, 12, 30, tzinfo=UTC)),
        _leg(status="InFlight"),
        _leg(crew=()),
    ],
)
async def test_no_timer_for_a_departed_or_free_flight(
    world: World, leg: OrganizationScheduleItem
) -> None:
    world.legs = [leg]
    await world.worker.run_cycle()
    assert await world.monitors.find() == []


@pytest.mark.parametrize(
    "aircraft",
    [
        _aircraft(is_hangared=True, is_parked=False, v3_state=None),
        _aircraft(is_parked=False, v3_state="Maintenance"),
        _in_the_air(AircraftState.IN_FLIGHT),
    ],
)
async def test_running_timer_ends_without_release(
    world: World, aircraft: LiveAircraftState
) -> None:
    await world.worker.run_cycle()
    world.fleet = [aircraft]
    await world.after(hours=20)
    assert await world.lifecycle() == "resolved"
    assert world.removed == []

    # Back at the gate: a full new timer.
    world.fleet = [_aircraft()]
    await world.after(minutes=1)
    again = await world.monitor()
    assert (again.lifecycle, again.timer_started_at) == ("monitoring", world.now)


async def test_departure_time_ends_the_timer(world: World) -> None:
    await world.worker.run_cycle()
    world.legs = [_leg(actual_departure_utc=world.now + timedelta(hours=5))]
    await world.after(hours=7)
    assert await world.lifecycle() == "resolved"
    assert world.removed == []


async def test_return_leg_waits_for_the_first_leg(world: World) -> None:
    world.legs = [_leg("out"), _leg("back")]
    await world.worker.run_cycle()
    assert await world.lifecycle("out") == "monitoring"
    assert await world.monitors.get("back") is None

    world.legs = [_leg("back")]
    await world.after(hours=5)
    assert await world.lifecycle("out") == "resolved"
    assert (await world.monitor("back")).timer_started_at == world.now


async def test_other_crew_gets_a_new_timer(world: World) -> None:
    await world.worker.run_cycle()
    world.legs = [_leg(crew=("b",))]
    await world.after(hours=5)
    restarted = await world.monitor()
    assert (restarted.claim_user_id, restarted.timer_started_at) == ("b", world.now)

    # A second crew member does not restart it.
    world.legs = [_leg(crew=("b", "c"))]
    await world.after(hours=1)
    assert (await world.monitor()).timer_started_at == restarted.timer_started_at


async def test_crew_removed_elsewhere_frees_the_flight(world: World) -> None:
    await world.worker.run_cycle()
    world.legs = [_leg(crew=())]
    # The schedules may be older than the claim, so this is not believed at once.
    await world.after(minutes=1)
    assert await world.lifecycle() == "monitoring"
    await world.after(minutes=5)
    assert await world.lifecycle() == "unassigned"


async def test_release_is_not_undone_by_older_schedules(world: World) -> None:
    await world.worker.run_cycle()
    await world.after(hours=6)
    world.legs = [_leg()]
    await world.after(minutes=1)
    assert await world.lifecycle() == "unassigned"
    # Still crewed later: assigned again outside OryxGate.
    await world.after(minutes=5)
    assert await world.lifecycle() == "monitoring"


@pytest.mark.parametrize(
    "broken",
    ["current_schedule", "aircraft_flights", "pilot_flights", "remove_crew:a"],
)
async def test_upstream_error_cancels_the_release(world: World, broken: str) -> None:
    await world.worker.run_cycle()
    world.broken = {broken}
    await world.after(hours=7)
    assert await world.lifecycle() == "monitoring"
    assert world.removed == []

    world.broken = set()
    await world.after(minutes=1)
    assert await world.lifecycle() == "unassigned"
    assert world.removed == [("s-1", "a")]


async def test_half_finished_release_is_completed(world: World) -> None:
    world.legs = [_leg(crew=("a", "b"))]
    await world.worker.run_cycle()
    world.broken = {"remove_crew:b"}
    await world.after(hours=6)
    assert await world.lifecycle() == "monitoring"
    world.broken = set()
    await world.after(minutes=1)
    assert world.removed == [("s-1", "a"), ("s-1", "b")]
    assert await world.lifecycle() == "unassigned"


async def test_failed_check_of_one_flight_leaves_the_others(world: World) -> None:
    world.legs = [_leg(), _leg("s-2", crew=("b",), aircraft_id="ac-2")]
    world.fleet = [_aircraft(), _aircraft(aircraft_id="ac-2", registration="A7-BAA")]
    await world.worker.run_cycle()
    world.broken = {"remove_crew:a"}
    await world.after(hours=6)
    assert await world.lifecycle("s-1") == "monitoring"
    assert await world.lifecycle("s-2") == "unassigned"


@pytest.mark.parametrize(
    ("minutes_after_start", "flown"),
    [(10, True), (-10, False)],
)
async def test_takeoff_in_the_aircraft_log_keeps_the_crew(
    world: World, minutes_after_start: int, flown: bool
) -> None:
    await world.worker.run_cycle()
    departed = world.now + timedelta(minutes=minutes_after_start)
    world.flown = [
        {"actualDepartureUtc": None},
        {"actualDepartureUtc": departed.isoformat().replace("+00:00", "Z")},
    ]
    await world.after(hours=6)
    assert world.removed == ([] if flown else [("s-1", "a")])


@pytest.mark.parametrize(
    ("entry", "flown"),
    [
        ({"callsign": "QTR1", "totalTime": 30}, True),
        ({"callsign": "A7-APC", "totalTime": 30}, True),
        ({"callsign": "QTR1", "totalTime": 0}, False),
        ({"callsign": "N123AB", "totalTime": 30}, False),
        ({"callsign": "QTR1", "totalTime": 30, "created": "2020-01-01T00:00:00Z"}, False),
    ],
)
async def test_flight_in_the_logbook_keeps_the_crew(
    world: World, entry: dict[str, Any], flown: bool
) -> None:
    await world.worker.run_cycle()
    world.logbooks = {"a": [{"created": world.now.isoformat(), **entry}]}
    await world.after(hours=6)
    assert world.removed == ([] if flown else [("s-1", "a")])


async def test_release_waits_for_a_claim_in_progress(world: World) -> None:
    await world.worker.run_cycle()
    async with world.lock:
        cycle = asyncio.create_task(world.after(hours=6))
        await asyncio.sleep(0.05)
        world.legs = [_leg(crew=("b",))]
    await cycle
    assert world.removed == []


async def test_schedule_is_read_again_before_the_release(world: World) -> None:
    await world.worker.run_cycle()
    world.fresh_legs = [_leg(status="InFlight")]
    await world.after(hours=6)
    assert world.removed == []


# ----------------------------------------------------------------------
# Stopped flights
# ----------------------------------------------------------------------


@pytest.mark.parametrize("at_tod", [True, False])
@pytest.mark.parametrize(
    ("aircraft", "legs"),
    [
        (_in_the_air(AircraftState.IN_FLIGHT), [_leg(status="InFlight")]),
        (_aircraft(), []),
    ],
)
async def test_stopped_flight_until_it_resumes_or_lands(
    world: World,
    at_tod: bool,
    aircraft: LiveAircraftState,
    legs: list[OrganizationScheduleItem],
) -> None:
    since = world.now - timedelta(hours=3)
    world.legs = [_leg(status="InFlight")]
    world.fleet = [
        _in_the_air(AircraftState.STOPPED, stopped_at_tod=at_tod, stopped_since=since)
    ]
    await world.see_stopped()
    await world.after(hours=10)
    rows = await world.monitors.find()
    assert [(row.monitor_type, row.lifecycle) for row in rows] == [("stopped", "monitoring")]
    assert (rows[0].timer_started_at, rows[0].limit_hours) == (since, None)
    # Stopped flights are never released automatically.
    assert world.removed == []

    world.fleet, world.legs = [aircraft], legs
    await world.after(minutes=1)
    assert await world.lifecycle() == "resolved"


async def test_takeoff_timer_becomes_a_stopped_flight(world: World) -> None:
    await world.worker.run_cycle()
    world.legs = [_leg(status="InFlight")]
    world.fleet = [_in_the_air(AircraftState.STOPPED)]
    await world.after(hours=3)
    await world.after(minutes=1)
    monitor = await world.monitor()
    assert (monitor.monitor_type, monitor.lifecycle) == ("stopped", "monitoring")
    assert monitor.claim_user_id is None


async def test_claimed_stopped_flight_stays_claimed_until_it_goes_on(world: World) -> None:
    world.legs = [_leg(status="InFlight")]
    world.fleet = [_in_the_air(AircraftState.STOPPED)]
    await world.see_stopped()
    await world.monitors.claim_stopped("s-1", "b")
    await world.after(minutes=10)
    assert await world.lifecycle() == "claimed"
    world.fleet = [_in_the_air(AircraftState.IN_FLIGHT)]
    await world.after(minutes=1)
    assert await world.lifecycle() == "resolved"

    world.fleet = [_in_the_air(AircraftState.STOPPED, ("b",), pilot=PilotMetadata(user_id="b"))]
    await world.after(hours=1)
    await world.after(minutes=1)
    stopped_again = await world.monitor()
    assert (stopped_again.lifecycle, stopped_again.claim_user_id) == ("monitoring", None)


async def test_flight_taken_over_before_it_was_seen(world: World) -> None:
    world.legs = [_leg(crew=("b",), status="InFlight")]
    world.fleet = [_in_the_air(AircraftState.STOPPED, ("b",))]
    await world.see_stopped()
    monitor = await world.monitor()
    assert (monitor.lifecycle, monitor.claim_user_id) == ("claimed", "b")


async def test_missing_position_does_not_close_a_stopped_flight(world: World) -> None:
    world.legs = [_leg(status="InFlight")]
    world.fleet = [_in_the_air(AircraftState.STOPPED)]
    await world.see_stopped()
    world.fleet = [_aircraft(v3_state=None, nearest_airport_icao=None)]
    await world.after(minutes=1)
    assert await world.lifecycle() == "monitoring"
    world.fleet = []
    await world.after(minutes=1)
    assert await world.lifecycle() == "monitoring"


async def test_one_stopped_reading_is_not_enough(world: World) -> None:
    world.legs = [_leg(status="InFlight")]
    world.fleet = [_in_the_air(AircraftState.STOPPED)]
    await world.worker.run_cycle()
    world.fleet = [_in_the_air(AircraftState.IN_FLIGHT)]
    await world.after(minutes=1)
    world.fleet = [_in_the_air(AircraftState.STOPPED)]
    await world.after(minutes=1)
    assert await world.monitors.find() == []


async def test_overdue_timer_that_was_not_watched_gets_notice(world: World) -> None:
    await world.worker.run_cycle()
    # As after a pause, or for a row copied from the bot.
    world.worker._watched.clear()
    await world.after(hours=30)
    assert world.removed == []
    assert await world.lifecycle() == "monitoring"
    await world.after(hours=2, minutes=-1)
    assert world.removed == []
    await world.after(minutes=1)
    assert world.removed == [("s-1", "a")]


async def test_timer_counts_from_a_later_scheduled_departure(world: World) -> None:
    departure = world.now + timedelta(days=2)
    world.legs = [_leg(scheduled_departure_utc=departure)]
    await world.worker.run_cycle()
    await world.after(minutes=1)
    assert (await world.monitor()).timer_started_at == departure
    await world.after(hours=47)
    assert world.removed == []


async def test_release_leaves_a_timer_that_was_started_again(world: World) -> None:
    await world.worker.run_cycle()
    stale = await world.monitor()
    await world.monitors.start(stale.model_copy(update={"timer_started_at": world.now + timedelta(hours=1)}))
    async with world.lock:
        await world.worker._release(stale)
    assert world.removed == []


# ----------------------------------------------------------------------
# Aircraft alerts
# ----------------------------------------------------------------------


async def test_route_alert_is_due_again_after_routes_reappear(world: World) -> None:
    other = _leg("s-9", aircraft_id="ac-9")

    async def due() -> list[str]:
        return [alert.aircraft_id for alert in await world.alerts.find(needs_route_alert=True)]

    await world.worker.run_cycle()
    assert await due() == []
    world.legs = [other]
    await world.after(minutes=1)
    assert await due() == ["ac-1"]
    await world.alerts.acknowledge("ac-1")
    await world.after(minutes=1)
    assert await due() == []

    world.legs = [_leg(crew=()), other]
    await world.after(minutes=1)
    alert = await world.alerts.get("ac-1")
    assert alert is not None
    assert (alert.has_active_routes, alert.route_alert_sent) == (True, False)
    world.legs = [other]
    await world.after(minutes=1)
    assert await due() == ["ac-1"]


async def test_no_schedules_at_all_changes_no_alert(world: World) -> None:
    await world.worker.run_cycle()
    world.legs = []
    await world.after(minutes=1)
    assert await world.alerts.find(needs_route_alert=True) == []


@pytest.mark.parametrize(
    ("aircraft", "text"),
    [
        (_in_the_air(AircraftState.STOPPED), "STOPPED IN AIR"),
        (_in_the_air(AircraftState.IN_FLIGHT), "ENROUTE"),
        (_aircraft(v3_state="Maintenance"), "IN MAINTENANCE"),
        (_aircraft(), "PARKED AT OTHH"),
        (_aircraft(nearest_airport_icao=None), "PARKED"),
        (
            _aircraft(
                is_hangared=True,
                v3_state=None,
                nearest_airport_icao=None,
                next_departure_icao="EGLL",
            ),
            "PARKED AT EGLL",
        ),
    ],
)
async def test_status_text(world: World, aircraft: LiveAircraftState, text: str) -> None:
    world.fleet = [aircraft]
    await world.worker.run_cycle()
    # Without a position the last known status stays.
    world.fleet = [_aircraft(v3_state=None, nearest_airport_icao=None)]
    await world.after(minutes=1)
    alert = await world.alerts.get("ac-1")
    assert alert is not None and alert.status_text == text


# ----------------------------------------------------------------------
# The background task
# ----------------------------------------------------------------------


@pytest.mark.parametrize("broken", ["schedules", "snapshot"])
async def test_failed_read_changes_nothing(world: World, broken: str) -> None:
    await world.worker.run_cycle()
    world.broken = {broken}
    with pytest.raises(IFLiveAPIError):
        await world.after(hours=7)
    assert await world.lifecycle() == "monitoring"


async def test_loop_survives_errors_and_stops(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    test_settings.monitor_interval_seconds = 0
    world = World(test_settings)
    cycles = 0
    done = asyncio.Event()

    async def run_cycle() -> None:
        nonlocal cycles
        cycles += 1
        if cycles == 3:
            done.set()
        raise RuntimeError("boom")

    monkeypatch.setattr(world.worker, "run_cycle", run_cycle)
    world.worker.start()
    world.worker.start()
    await asyncio.wait_for(done.wait(), 5)
    await world.worker.stop()
    stopped_at = cycles
    await asyncio.sleep(0.01)
    assert cycles == stopped_at


@pytest.mark.parametrize("enabled", [True, False])
async def test_lifespan_runs_the_worker_only_when_enabled(
    test_app: FastAPI,
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
) -> None:
    from app.main import lifespan

    test_settings.monitor_enabled = enabled
    calls: list[str] = []
    monkeypatch.setattr(MonitorWorker, "start", lambda self: calls.append("start"))

    async def stop(self: MonitorWorker) -> None:
        calls.append("stop")

    monkeypatch.setattr(MonitorWorker, "stop", stop)
    async with lifespan(test_app):
        assert calls == (["start"] if enabled else [])
    assert calls == (["start", "stop"] if enabled else [])


def test_settings_accept_hubs_as_text(test_settings: Settings) -> None:
    values = test_settings.model_dump() | {
        "monitor_hub_icaos": "othh, otbd",
        "monitor_partner_hubs": {"b-lro": ["vhhh"]},
    }
    settings = Settings(_env_file=None, **values)
    assert settings.monitor_hub_icaos == ["OTHH", "OTBD"]
    assert settings.monitor_partner_hubs == {"BLRO": ["VHHH"]}
    with pytest.raises(ValueError):
        Settings(_env_file=None, **(values | {"monitor_interval_seconds": 30}))
