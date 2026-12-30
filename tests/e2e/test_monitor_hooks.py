"""Claims, releases and takeovers keep the monitors up to date (GATE-4)."""

from collections.abc import Callable
from typing import Any

import httpx
import pytest
import respx
from fastapi import FastAPI
from httpx import AsyncClient

from app.api.v1.fleet import get_fleet_claim_provider, get_monitors_repository
from app.api.v1.monitor_source import GatewayMonitorSource
from app.config import Settings
from app.core.exceptions import IFLiveAPIError, MonitorStoreError
from app.models.fleet import AircraftState, LiveAircraftState, PilotMetadata, ScheduleMetadata
from app.models.monitors import MonitorType, ScheduleMonitor
from app.repositories.monitors import MonitorsRepository, utc_now
from app.services.token_manager import TokenLease, TokenManager
from tests.monitor_store import MonitorStore

HEADERS = {"Authorization": "Bearer gw_test_token_alpha"}
CLAIM = "/api/v1/fleet/aircraft/A7-APC/claim"
RELEASE = "/api/v1/fleet/aircraft/A7-APC/release"
TAKEOVER = "/api/v1/fleet/aircraft/A7-APC/takeover"


def _schedule(schedule_id: str = "s-1", *crew: str, status: str = "Scheduled") -> ScheduleMetadata:
    return ScheduleMetadata(
        id=schedule_id,
        callsign="QTR1",
        origin_icao="OTHH",
        destination_icao="EGLL",
        status=status,
        crew=[PilotMetadata(user_id=user) for user in crew],
    )


class ClaimProvider:
    """One aircraft and the crew of its schedules."""

    def __init__(self) -> None:
        self.crew: dict[str, set[str]] = {"s-1": set()}
        self.aircraft = LiveAircraftState(
            aircraft_id="ac-1",
            registration="A7-APC",
            state=AircraftState.ON_GROUND,
            is_on_ground=True,
            is_parked=True,
            v3_state="OnGround",
            nearest_airport_icao="OTHH",
            active_schedule=_schedule(),
        )

    async def resolve_aircraft(self, registration_or_id: str) -> LiveAircraftState | None:
        return self.aircraft

    async def get_schedule_crew(self, aircraft_id: str, schedule_id: str) -> set[str] | None:
        found = self.crew.get(schedule_id)
        return None if found is None else set(found)

    async def create_schedule(self, aircraft_id: str, **details: Any) -> str:
        self.crew["s-new"] = set()
        return "s-new"

    async def assign_crew(self, schedule_id: str, pilot_if_user_id: str) -> None:
        self.crew[schedule_id].add(pilot_if_user_id)

    async def remove_crew(self, schedule_id: str, pilot_if_user_id: str) -> None:
        self.crew[schedule_id].discard(pilot_if_user_id)


@pytest.fixture
def monitors() -> MonitorsRepository:
    return MonitorsRepository(MonitorStore().manager)


@pytest.fixture
def provider(
    test_app: FastAPI, test_settings: Settings, monitors: MonitorsRepository
) -> ClaimProvider:
    test_settings.monitor_enabled = True
    provider = ClaimProvider()
    test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider
    test_app.dependency_overrides[get_monitors_repository] = lambda: monitors
    return provider


async def _post(client: AsyncClient, url: str, **body: str) -> None:
    response = await client.post(url, headers=HEADERS, json=body)
    assert response.status_code == 200, response.text


async def test_claim_starts_the_timer_and_release_ends_it(
    async_client: AsyncClient, provider: ClaimProvider, monitors: MonitorsRepository
) -> None:
    await _post(async_client, CLAIM, pilot_if_user_id="a", schedule_id="s-1")
    monitor = await monitors.get("s-1")
    assert monitor is not None and monitor.snapshot is not None
    assert (monitor.monitor_type, monitor.lifecycle) == ("takeoff", "monitoring")
    assert (monitor.parked_icao, monitor.limit_hours, monitor.claim_user_id) == ("OTHH", 6, "a")
    assert monitor.snapshot.callsign == "QTR1"

    await _post(async_client, RELEASE, schedule_id="s-1")
    released = await monitors.get("s-1")
    assert released is not None and released.lifecycle == "unassigned"

    # Claimed again: a new timer.
    await _post(async_client, CLAIM, pilot_if_user_id="b", schedule_id="s-1")
    again = await monitors.get("s-1")
    assert again is not None
    assert (again.lifecycle, again.claim_user_id) == ("monitoring", "b")


async def test_claim_that_creates_a_schedule_starts_the_timer(
    async_client: AsyncClient, provider: ClaimProvider, monitors: MonitorsRepository
) -> None:
    provider.aircraft.active_schedule = None
    provider.aircraft.nearest_airport_icao = None
    await _post(
        async_client,
        CLAIM,
        pilot_if_user_id="a",
        callsign="QTR9",
        origin_icao="EGLL",
        destination_icao="OTHH",
    )
    monitor = await monitors.get("s-new")
    assert monitor is not None and monitor.snapshot is not None
    assert (monitor.parked_icao, monitor.limit_hours) == ("EGLL", 12)
    assert monitor.snapshot.callsign == "QTR9"


async def test_claiming_the_return_leg_starts_no_timer(
    async_client: AsyncClient, provider: ClaimProvider, monitors: MonitorsRepository
) -> None:
    provider.aircraft.active_schedule = _schedule("s-1", "a")
    provider.crew = {"s-1": {"a"}, "s-2": set()}
    await _post(async_client, CLAIM, pilot_if_user_id="a", schedule_id="s-2")
    assert await monitors.get("s-2") is None


@pytest.mark.parametrize("changes", [{"is_hangared": True}, {"v3_state": "Maintenance"}])
async def test_no_timer_in_the_hangar_or_maintenance(
    async_client: AsyncClient,
    provider: ClaimProvider,
    monitors: MonitorsRepository,
    changes: dict[str, Any],
) -> None:
    provider.aircraft = provider.aircraft.model_copy(update=changes)
    await _post(async_client, CLAIM, pilot_if_user_id="a", schedule_id="s-1")
    assert await monitors.get("s-1") is None


async def test_release_of_one_of_two_pilots_keeps_the_timer(
    async_client: AsyncClient, provider: ClaimProvider, monitors: MonitorsRepository
) -> None:
    await _post(async_client, CLAIM, pilot_if_user_id="a", schedule_id="s-1")
    provider.crew["s-1"].add("b")
    await _post(async_client, RELEASE, schedule_id="s-1", pilot_if_user_id="b")
    monitor = await monitors.get("s-1")
    assert monitor is not None and monitor.lifecycle == "monitoring"


async def test_takeover_claims_the_stopped_flight(
    async_client: AsyncClient, provider: ClaimProvider, monitors: MonitorsRepository
) -> None:
    provider.crew = {"s-1": {"a"}}
    provider.aircraft = provider.aircraft.model_copy(
        update={
            "state": AircraftState.STOPPED,
            "pilot": PilotMetadata(user_id="a"),
            "active_schedule": _schedule("s-1", "a", status="InFlight"),
        }
    )
    await monitors.start(
        ScheduleMonitor(
            schedule_id="s-1",
            monitor_type=MonitorType.STOPPED,
            aircraft_id="ac-1",
            registration="A7-APC",
            timer_started_at=utc_now(),
        )
    )
    await _post(async_client, TAKEOVER, pilot_if_user_id="b")
    monitor = await monitors.get("s-1")
    assert monitor is not None
    assert (monitor.lifecycle, monitor.claim_user_id) == ("claimed", "b")


async def test_requests_succeed_without_the_tables(
    test_app: FastAPI, async_client: AsyncClient, provider: ClaimProvider
) -> None:
    class Missing:
        async def start(self, *_: Any, **__: Any) -> None:
            raise MonitorStoreError("The monitor tables are unavailable.")

        move = start

    test_app.dependency_overrides[get_monitors_repository] = lambda: Missing()
    await _post(async_client, CLAIM, pilot_if_user_id="a", schedule_id="s-1")
    await _post(async_client, RELEASE, schedule_id="s-1")


async def test_switched_off_writes_nothing(
    async_client: AsyncClient,
    provider: ClaimProvider,
    monitors: MonitorsRepository,
    test_settings: Settings,
) -> None:
    test_settings.monitor_enabled = False
    await _post(async_client, CLAIM, pilot_if_user_id="a", schedule_id="s-1")
    assert await monitors.find() == []


# ----------------------------------------------------------------------
# GatewayMonitorSource against a mocked Infinite Flight
# ----------------------------------------------------------------------

IF_API = "https://api.infiniteflight.com/public/v3"


def _page(items: list[dict[str, Any]], pages: int = 1) -> httpx.Response:
    return httpx.Response(
        200, json={"errorCode": 0, "result": {"items": items, "totalPages": pages}}
    )


@pytest.fixture
def source(
    test_app: FastAPI, test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> GatewayMonitorSource:
    async def lease(self: TokenManager) -> TokenLease:
        return TokenLease(pilot_id=1, access_token="test-token")

    monkeypatch.setattr(TokenManager, "get_next_token", lease)
    test_app.state.db = MonitorStore().manager
    monkeypatch.setattr("app.api.v1.pilots.DatabaseManager", lambda _: MonitorStore().manager)
    monkeypatch.setattr(
        "app.api.v1.fleet_flights.DatabaseManager", lambda _: MonitorStore().manager
    )
    return GatewayMonitorSource(test_app, test_settings)


def _by_page(second: httpx.Response) -> Callable[[httpx.Request], httpx.Response]:
    first = _page(
        [{"id": "s-1", "aircraftId": "ac-1", "callsign": "QTR1", "sequence": 2, "status": 1}], 2
    )
    return lambda request: first if request.url.params["page"] == "1" else second


async def test_source_never_returns_part_of_the_schedules(
    source: GatewayMonitorSource, test_settings: Settings
) -> None:
    url = f"{IF_API}/live/organizations/{test_settings.if_organization_id}/schedules"
    more = _page([{"id": "s-0", "aircraftId": "ac-1", "callsign": "QTR0", "sequence": 1}], 2)
    with respx.mock:
        respx.get(url).mock(side_effect=_by_page(more))
        assert [item.id for item in await source.schedules()] == ["s-0", "s-1"]
        found = await source.current_schedule("s-1")
        assert found is not None and found.status == "Scheduled"
        assert await source.current_schedule("s-5") is None
    with respx.mock:
        respx.get(url).mock(side_effect=_by_page(httpx.Response(400)))
        with pytest.raises(IFLiveAPIError):
            await source.schedules()


async def test_source_reads_flights_and_removes_crew(source: GatewayMonitorSource) -> None:
    with respx.mock:
        log = respx.get(f"{IF_API}/live/aircraft/ac-1/flights")
        log.mock(return_value=_page([{"actualDepartureUtc": "2026-12-30T10:00:00Z"}]))
        assert len(await source.aircraft_flights("ac-1")) == 1
        assert len(await source.aircraft_flights("ac-1")) == 1
        assert log.call_count == 1

        respx.get(f"{IF_API}/users/a/flights").mock(return_value=_page([{"totalTime": 5}]))
        assert await source.pilot_flights("a") == [{"totalTime": 5}]

        removal = respx.delete(f"{IF_API}/live/schedules/s-1/crew/a")
        removal.mock(return_value=httpx.Response(200, json={"errorCode": 0, "result": True}))
        await source.remove_crew("s-1", "a")
        assert removal.called
        source.forget_schedules()
        assert source.crew_lock("ac-1") is source.crew_lock("ac-1")
        assert source.crew_lock("ac-1") is not source.crew_lock("ac-2")
