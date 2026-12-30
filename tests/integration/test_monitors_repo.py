"""Integration tests for the monitor and alert repositories (GATE-3)."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import aiomysql
import pytest

from app.config import Settings
from app.core.exceptions import MonitorStoreError
from app.models.monitors import (
    WAITING,
    MonitorLifecycle,
    MonitorSnapshot,
    MonitorType,
    ScheduleMonitor,
)
from app.repositories.monitors import AircraftAlertsRepository, MonitorsRepository
from app.upstream.database import DatabaseManager
from tests.monitor_store import MonitorStore

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)


@pytest.fixture
def store() -> MonitorStore:
    return MonitorStore()


@pytest.fixture
def monitors(store: MonitorStore) -> MonitorsRepository:
    return MonitorsRepository(store.manager)


@pytest.fixture
def alerts(store: MonitorStore) -> AircraftAlertsRepository:
    return AircraftAlertsRepository(store.manager)


def _monitor(schedule_id: str = "s-1", **changes: Any) -> ScheduleMonitor:
    values: dict[str, Any] = {
        "schedule_id": schedule_id,
        "monitor_type": MonitorType.TAKEOFF,
        "aircraft_id": "ac-1",
        "registration": "A7-APC",
        "timer_started_at": NOW,
        "parked_icao": "OTHH",
        "limit_hours": 6,
        "claim_user_id": "pilot-a",
        "snapshot": MonitorSnapshot(callsign="QTR1", crew_user_ids=["pilot-a"]),
        "updated_at": NOW,
    }
    return ScheduleMonitor.model_validate({**values, **changes})


def _stopped(schedule_id: str = "s-1", **changes: Any) -> ScheduleMonitor:
    return _monitor(
        schedule_id,
        **{
            "monitor_type": MonitorType.STOPPED,
            "parked_icao": None,
            "limit_hours": None,
            "claim_user_id": None,
            **changes,
        },
    )


async def test_start_stores_utc_and_replaces_the_previous_monitor(
    monitors: MonitorsRepository,
) -> None:
    local = datetime(2026, 12, 30, 15, 0, 0, 700_000, tzinfo=UTC).astimezone()
    await monitors.start(_monitor(timer_started_at=local, warning_sent_at=NOW, warning_attempts=1))
    saved = await monitors.get("s-1")
    assert saved is not None
    assert saved.timer_started_at == datetime(2026, 12, 30, 15, 0, tzinfo=UTC)
    assert saved.warning_sent_at == NOW
    assert saved.snapshot == MonitorSnapshot(callsign="QTR1", crew_user_ids=["pilot-a"])

    await monitors.start(_stopped())
    replaced = await monitors.get("s-1")
    assert replaced == _stopped()
    assert await monitors.get("unknown") is None


async def test_only_one_of_two_claims_succeeds(monitors: MonitorsRepository) -> None:
    await monitors.start(_stopped())
    results = await asyncio.gather(
        monitors.claim_stopped("s-1", "pilot-b"), monitors.claim_stopped("s-1", "pilot-c")
    )
    assert sorted(results) == [False, True]
    saved = await monitors.get("s-1")
    assert saved is not None
    assert saved.lifecycle is MonitorLifecycle.CLAIMED
    assert saved.claim_user_id == ("pilot-b" if results[0] else "pilot-c")


@pytest.mark.parametrize(
    "monitor",
    [_monitor(), _stopped(lifecycle="resolved"), _stopped(lifecycle="claimed")],
)
async def test_claim_needs_a_free_stopped_flight(
    monitors: MonitorsRepository, monitor: ScheduleMonitor
) -> None:
    await monitors.start(monitor)
    assert await monitors.claim_stopped("s-1", "pilot-b") is False
    assert await monitors.get("s-1") == monitor


async def test_undo_claim_restores_only_the_own_claim(monitors: MonitorsRepository) -> None:
    before = _stopped(lifecycle="unassigned", claim_user_id="pilot-a")
    await monitors.start(before)
    assert await monitors.claim_stopped("s-1", "pilot-b")
    assert await monitors.undo_claim(before, "pilot-c") is False
    assert await monitors.undo_claim(before, "pilot-b") is True
    saved = await monitors.get("s-1")
    assert saved is not None
    assert (saved.lifecycle, saved.claim_user_id) == ("unassigned", "pilot-a")


async def test_move_is_conditional(monitors: MonitorsRepository) -> None:
    await monitors.start(_monitor())
    to = MonitorLifecycle.UNASSIGNED
    # The timer was started again after the caller read it.
    earlier = NOW - timedelta(hours=1)
    assert not await monitors.move("s-1", to, allowed=WAITING, timer_started_at=earlier)
    assert await monitors.move("s-1", to, allowed=WAITING, timer_started_at=NOW)
    assert not await monitors.move("s-1", MonitorLifecycle.RESOLVED, allowed=WAITING)
    saved = await monitors.get("s-1")
    assert saved is not None and saved.lifecycle is to


@pytest.mark.parametrize(
    ("sent_after_hours", "expected"), [(3, "monitoring"), (4, "warned"), (5, "warned")]
)
async def test_acknowledged_reminder(
    monitors: MonitorsRepository, sent_after_hours: int, expected: str
) -> None:
    await monitors.start(_monitor())
    sent_at = NOW + timedelta(hours=sent_after_hours)
    await monitors.acknowledge(
        "s-1", {"warning_sent_at": sent_at, "warning_attempts": 1}, warning_hours=2
    )
    saved = await monitors.get("s-1")
    assert saved is not None
    assert (saved.lifecycle, saved.warning_sent_at, saved.warning_attempts) == (expected, sent_at, 1)


async def test_acknowledged_message_leaves_the_rest(monitors: MonitorsRepository) -> None:
    await monitors.start(_stopped())
    await monitors.acknowledge(
        "s-1", {"alert_channel_id": "1", "alert_message_id": "2"}, warning_hours=2
    )
    await monitors.acknowledge("s-1", {"warning_sent_at": NOW}, warning_hours=2)
    saved = await monitors.get("s-1")
    assert saved is not None
    assert saved.lifecycle is MonitorLifecycle.MONITORING
    assert (saved.alert_channel_id, saved.alert_message_id) == ("1", "2")


async def test_find_filters(monitors: MonitorsRepository) -> None:
    await monitors.start(_monitor("due", timer_started_at=NOW - timedelta(hours=4)))
    await monitors.start(_monitor("early", timer_started_at=NOW - timedelta(hours=3)))
    await monitors.start(
        _monitor("warned", timer_started_at=NOW - timedelta(hours=5), lifecycle="warned")
    )
    await monitors.start(_stopped("new-stop", aircraft_id="ac-2", registration="B-LRO"))
    await monitors.start(_stopped("told", alert_message_id="9"))

    async def found(**filters: Any) -> set[str]:
        rows = await monitors.find(now=NOW, warning_hours=2, **filters)
        return {row.schedule_id for row in rows}

    assert await found() == {"due", "early", "warned", "new-stop", "told"}
    assert await found(needs_notification=True) == {"due", "new-stop"}
    assert await found(needs_notification=False) == {"early", "warned", "told"}
    assert await found(monitor_type=MonitorType.STOPPED) == {"new-stop", "told"}
    assert await found(lifecycle=MonitorLifecycle.WARNED) == {"warned"}
    assert await found(registration_or_id="blro") == {"new-stop"}
    assert await found(registration_or_id="ac-2") == {"new-stop"}
    assert len(await monitors.find(limit=2)) == 2


async def test_find_current_skips_finished_monitors(monitors: MonitorsRepository) -> None:
    await monitors.start(_monitor("open"))
    await monitors.start(_monitor("over", lifecycle="resolved"))
    await monitors.start(_monitor("released", lifecycle="unassigned"))
    await monitors.start(_stopped("free-again", lifecycle="unassigned"))
    assert set(await monitors.find_current([])) == {"open", "free-again"}
    assert set(await monitors.find_current(["over"])) == {"open", "free-again", "over"}


async def test_route_alert_is_due_once_per_time_without_routes(
    alerts: AircraftAlertsRepository,
) -> None:
    async def due() -> list[str]:
        return [alert.aircraft_id for alert in await alerts.find(needs_route_alert=True)]

    # Without routes from the start: not news.
    await alerts.save("ac-0", "A7-AAA", "PARKED", False)
    await alerts.save("ac-1", "A7-APC", "ENROUTE", True)
    assert await due() == []
    await alerts.acknowledge("ac-1")

    await alerts.save("ac-1", "A7-APC", "PARKED AT OTHH", False)
    assert await due() == ["ac-1"]
    await alerts.acknowledge("ac-1")
    await alerts.save("ac-1", "A7-APC", "PARKED AT EGLL", False)
    assert await due() == []

    await alerts.save("ac-1", "A7-APC", "PARKED AT EGLL", True)
    await alerts.save("ac-1", "A7-APC", "PARKED AT EGLL", False)
    assert await due() == ["ac-1"]
    assert len(await alerts.find()) == 2
    assert [a.aircraft_id for a in await alerts.find(needs_route_alert=False)] == ["ac-0"]
    assert await alerts.get("unknown") is None


async def test_lost_database_is_reported(test_settings: Settings) -> None:
    lost = AsyncMock(side_effect=aiomysql.OperationalError(2003, "Can't connect to MySQL server"))
    with patch("app.upstream.database.aiomysql.create_pool", lost):
        db = DatabaseManager(test_settings)
        with pytest.raises(MonitorStoreError):
            await MonitorsRepository(db).get("s-1")
        with pytest.raises(MonitorStoreError):
            await MonitorsRepository(db).start(_monitor())
        with pytest.raises(MonitorStoreError):
            await AircraftAlertsRepository(db).find()


async def test_missing_table_is_reported(test_settings: Settings) -> None:
    db = DatabaseManager(test_settings)
    missing = aiomysql.ProgrammingError(1146, "Table doesn't exist")
    with (
        patch.object(db, "execute", AsyncMock(side_effect=missing)) as execute,
        pytest.raises(MonitorStoreError),
    ):
        await MonitorsRepository(db).claim_stopped("s-1", "pilot-a")
    # A write is never sent twice.
    execute.assert_awaited_once()
