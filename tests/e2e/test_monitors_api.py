"""End-to-end tests for /api/v1/monitors and /api/v1/alerts (GATE-5)."""

import asyncio
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import aiomysql
import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from app.api.v1.fleet import get_app_db, get_fleet_claim_provider
from app.core.exceptions import IFLiveAPIError
from app.core.security import CallerContext, get_current_token
from app.models.fleet import AircraftState, LiveAircraftState, PilotMetadata, ScheduleMetadata
from app.models.monitors import MonitorType, ScheduleMonitor
from app.repositories.monitors import AircraftAlertsRepository, MonitorsRepository, utc_now
from tests.monitor_store import MonitorStore

HEADERS = {"Authorization": "Bearer gw_test_token_alpha"}
MONITORS = "/api/v1/monitors"
ALERTS = "/api/v1/alerts"


class InfiniteFlight:
    """One aircraft stopped in the air, flown by pilot ``a``."""

    def __init__(self) -> None:
        self.crew = {"a"}
        self.state = AircraftState.STOPPED
        self.schedule_id = "s-1"
        self.open = True
        self.failing: set[str] = set()

    async def resolve_aircraft(self, registration_or_id: str) -> LiveAircraftState:
        assert registration_or_id == "ac-1"
        return LiveAircraftState(
            aircraft_id="ac-1",
            registration="A7-APC",
            state=self.state,
            is_on_ground=self.state is AircraftState.ON_GROUND,
            pilot=PilotMetadata(user_id="a"),
            active_schedule=ScheduleMetadata(
                id=self.schedule_id, callsign="QTR1", status="InFlight"
            ),
        )

    async def get_schedule_crew(self, aircraft_id: str, schedule_id: str) -> set[str]:
        return set(self.crew)

    async def list_schedules(self) -> list[dict[str, Any]]:
        if not self.open:
            return []
        crew = [{"userId": user} for user in sorted(self.crew)]
        return [{"id": "s-1", "aircraftId": "ac-1", "callsign": "QTR1", "crew": crew}]

    async def assign_crew(self, schedule_id: str, pilot_if_user_id: str) -> None:
        await asyncio.sleep(0)
        if f"assign {pilot_if_user_id}" in self.failing:
            raise IFLiveAPIError("Infinite Flight is down", status_code=500)
        self.crew.add(pilot_if_user_id)

    async def remove_crew(self, schedule_id: str, pilot_if_user_id: str) -> None:
        await asyncio.sleep(0)
        if f"remove {pilot_if_user_id}" in self.failing:
            raise IFLiveAPIError("Infinite Flight is down", status_code=500)
        self.crew.discard(pilot_if_user_id)


@pytest.fixture
def store(test_app: FastAPI) -> MonitorStore:
    store = MonitorStore()
    test_app.dependency_overrides[get_app_db] = lambda: store.manager
    return store


@pytest.fixture
def monitors(store: MonitorStore) -> MonitorsRepository:
    return MonitorsRepository(store.manager)


@pytest.fixture
def upstream(test_app: FastAPI) -> InfiniteFlight:
    upstream = InfiniteFlight()
    test_app.dependency_overrides[get_fleet_claim_provider] = lambda: upstream
    return upstream


def _monitor(schedule_id: str = "s-1", kind: str = "stopped", **changes: Any) -> ScheduleMonitor:
    values: dict[str, Any] = {
        "schedule_id": schedule_id,
        "monitor_type": MonitorType(kind),
        "aircraft_id": "ac-1",
        "registration": "A7-APC",
        "timer_started_at": utc_now(),
        "limit_hours": 6 if kind == "takeoff" else None,
    }
    return ScheduleMonitor.model_validate({**values, **changes})


async def _lifecycle(monitors: MonitorsRepository) -> tuple[str, str | None]:
    monitor = await monitors.get("s-1")
    assert monitor is not None
    return monitor.lifecycle.value, monitor.claim_user_id


# ----------------------------------------------------------------------
# Access
# ----------------------------------------------------------------------

READS = [("GET", MONITORS), ("GET", f"{MONITORS}/s-1"), ("GET", ALERTS)]
WRITES = [
    ("POST", f"{MONITORS}/s-1/ack"),
    ("POST", f"{MONITORS}/s-1/claim"),
    ("POST", f"{MONITORS}/s-1/release"),
    ("POST", f"{ALERTS}/ac-1/ack"),
]


@pytest.mark.parametrize(("method", "url"), [*READS, *WRITES])
async def test_token_is_required(async_client: AsyncClient, method: str, url: str) -> None:
    response = await async_client.request(method, url)
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"


@pytest.mark.parametrize(("method", "url"), WRITES)
async def test_read_scope_may_not_write(
    test_app: FastAPI, async_client: AsyncClient, method: str, url: str
) -> None:
    test_app.dependency_overrides[get_current_token] = lambda: CallerContext(
        token="readonly", scopes={"read"}
    )
    response = await async_client.request(method, url, headers=HEADERS, json={})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"


@pytest.mark.parametrize(
    ("method", "url", "body"),
    [
        ("GET", f"{MONITORS}/unknown", None),
        ("POST", f"{MONITORS}/unknown/ack", {"warning_attempts": 1}),
        ("POST", f"{MONITORS}/unknown/claim", {"pilot_if_user_id": "b"}),
        ("POST", f"{MONITORS}/unknown/release", {}),
        ("POST", f"{ALERTS}/unknown/ack", None),
    ],
)
async def test_unknown_ids(
    async_client: AsyncClient,
    store: MonitorStore,
    upstream: InfiniteFlight,
    method: str,
    url: str,
    body: dict[str, Any] | None,
) -> None:
    response = await async_client.request(method, url, headers=HEADERS, json=body)
    assert response.status_code == 404
    assert response.json()["success"] is False


async def test_missing_tables_are_a_503(async_client: AsyncClient) -> None:
    missing = AsyncMock(side_effect=aiomysql.ProgrammingError(1146, "Table doesn't exist"))
    with patch("app.upstream.database.DatabaseManager.fetch_all", missing):
        for url in (MONITORS, ALERTS):
            response = await async_client.get(url, headers=HEADERS)
            assert response.status_code == 503
            assert response.json()["error"]["code"] == "MONITORS_UNAVAILABLE"


# ----------------------------------------------------------------------
# Reading
# ----------------------------------------------------------------------


async def test_list_and_detail(async_client: AsyncClient, monitors: MonitorsRepository) -> None:
    due = utc_now() - timedelta(hours=5)
    await monitors.start(_monitor())
    await monitors.start(_monitor("s-2", "takeoff", timer_started_at=due, registration="B-LRO"))
    await monitors.start(_monitor("s-3", "takeoff", lifecycle="resolved"))

    async def listed(**params: Any) -> list[str]:
        response = await async_client.get(MONITORS, headers=HEADERS, params=params)
        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True and body["meta"]["request_id"]
        assert body["data"]["count"] == len(body["data"]["monitors"])
        return sorted(monitor["schedule_id"] for monitor in body["data"]["monitors"])

    assert await listed() == ["s-1", "s-2", "s-3"]
    assert await listed(monitor_type="takeoff") == ["s-2", "s-3"]
    assert await listed(lifecycle="resolved") == ["s-3"]
    assert await listed(registration_or_id="BLRO") == ["s-2"]
    assert await listed(needs_notification="true") == ["s-1", "s-2"]
    assert len(await listed(limit=1)) == 1

    detail = await async_client.get(f"{MONITORS}/s-2", headers=HEADERS)
    data = detail.json()["data"]
    assert data["limit_hours"] == 6
    assert data["timer_started_at"] == due.isoformat().replace("+00:00", "Z")

    for wrong in ({"lifecycle": "lost"}, {"monitor_type": "x"}, {"limit": 0}):
        response = await async_client.get(MONITORS, headers=HEADERS, params=wrong)
        assert response.status_code == 422


# ----------------------------------------------------------------------
# Writing
# ----------------------------------------------------------------------


async def test_acknowledge(async_client: AsyncClient, monitors: MonitorsRepository) -> None:
    await monitors.start(_monitor())
    url = f"{MONITORS}/s-1/ack"
    sent = {"alert_channel_id": "10", "alert_message_id": "20"}
    response = await async_client.post(url, headers=HEADERS, json=sent)
    assert response.status_code == 200
    assert response.json()["data"]["alert_message_id"] == "20"
    waiting = await async_client.get(MONITORS, headers=HEADERS, params={"needs_notification": True})
    assert waiting.json()["data"]["count"] == 0

    reminded = {"warning_sent_at": "2026-12-30T12:00:00Z"}
    response = await async_client.post(url, headers=HEADERS, json=reminded)
    data = response.json()["data"]
    assert data["warning_sent_at"] == "2026-12-30T12:00:00Z"
    assert (data["alert_message_id"], data["lifecycle"]) == ("20", "monitoring")
    assert (await async_client.post(url, headers=HEADERS, json={})).status_code == 422


async def test_claim_swaps_the_crew(
    async_client: AsyncClient, monitors: MonitorsRepository, upstream: InfiniteFlight
) -> None:
    await monitors.start(_monitor())
    response = await async_client.post(
        f"{MONITORS}/s-1/claim", headers=HEADERS, json={"pilot_if_user_id": "b"}
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert (data["lifecycle"], data["claim_user_id"]) == ("claimed", "b")
    assert upstream.crew == {"b"}


async def test_two_pilots_claim_at_once(
    async_client: AsyncClient, monitors: MonitorsRepository, upstream: InfiniteFlight
) -> None:
    await monitors.start(_monitor())
    responses = await asyncio.gather(
        *(
            async_client.post(
                f"{MONITORS}/s-1/claim", headers=HEADERS, json={"pilot_if_user_id": pilot}
            )
            for pilot in ("b", "c")
        )
    )
    assert sorted(response.status_code for response in responses) == [200, 409]
    winner = next(r for r in responses if r.status_code == 200).json()["data"]["claim_user_id"]
    assert upstream.crew == {winner}


@pytest.mark.parametrize(
    "monitor",
    [_monitor(kind="takeoff"), _monitor(lifecycle="claimed"), _monitor(lifecycle="resolved")],
)
async def test_claim_needs_a_free_stopped_flight(
    async_client: AsyncClient,
    monitors: MonitorsRepository,
    upstream: InfiniteFlight,
    monitor: ScheduleMonitor,
) -> None:
    await monitors.start(monitor)
    response = await async_client.post(
        f"{MONITORS}/s-1/claim", headers=HEADERS, json={"pilot_if_user_id": "b"}
    )
    assert response.status_code == 409
    assert upstream.crew == {"a"}


@pytest.mark.parametrize(
    ("changes", "status"),
    [
        # Resumed, landed, on another flight.
        ({"state": AircraftState.IN_FLIGHT}, 409),
        ({"state": AircraftState.ON_GROUND}, 409),
        ({"schedule_id": "s-9"}, 409),
        ({"failing": {"remove a"}}, 502),
        ({"failing": {"assign b"}}, 502),
    ],
)
async def test_failed_claim_changes_nothing(
    async_client: AsyncClient,
    monitors: MonitorsRepository,
    upstream: InfiniteFlight,
    changes: dict[str, Any],
    status: int,
) -> None:
    await monitors.start(_monitor())
    for name, value in changes.items():
        setattr(upstream, name, value)
    response = await async_client.post(
        f"{MONITORS}/s-1/claim", headers=HEADERS, json={"pilot_if_user_id": "b"}
    )
    assert response.status_code == status
    assert await _lifecycle(monitors) == ("monitoring", None)
    assert upstream.crew == {"a"}


@pytest.mark.parametrize("kind", ["takeoff", "stopped"])
async def test_release_takes_all_crew_off(
    async_client: AsyncClient, monitors: MonitorsRepository, upstream: InfiniteFlight, kind: str
) -> None:
    await monitors.start(_monitor(kind=kind))
    upstream.crew = {"a", "b"}
    url = f"{MONITORS}/s-1/release"
    response = await async_client.post(url, headers=HEADERS, json={"reason": "force_release"})
    assert response.status_code == 200
    assert response.json()["data"]["lifecycle"] == "unassigned"
    assert upstream.crew == set()
    # Already released.
    assert (await async_client.post(url, headers=HEADERS, json={})).status_code == 409


async def test_released_stopped_flight_can_be_claimed(
    async_client: AsyncClient, monitors: MonitorsRepository, upstream: InfiniteFlight
) -> None:
    await monitors.start(_monitor())
    await async_client.post(f"{MONITORS}/s-1/release", headers=HEADERS, json={})
    response = await async_client.post(
        f"{MONITORS}/s-1/claim", headers=HEADERS, json={"pilot_if_user_id": "b"}
    )
    assert response.status_code == 200
    assert upstream.crew == {"b"}


@pytest.mark.parametrize(
    ("changes", "status"), [({"failing": {"remove a"}}, 502), ({"open": False}, 409)]
)
async def test_failed_release_leaves_the_monitor(
    async_client: AsyncClient,
    monitors: MonitorsRepository,
    upstream: InfiniteFlight,
    changes: dict[str, Any],
    status: int,
) -> None:
    await monitors.start(_monitor())
    for name, value in changes.items():
        setattr(upstream, name, value)
    response = await async_client.post(f"{MONITORS}/s-1/release", headers=HEADERS, json={})
    assert response.status_code == status
    assert await _lifecycle(monitors) == ("monitoring", None)


async def test_departed_takeoff_is_not_released(
    async_client: AsyncClient, monitors: MonitorsRepository, upstream: InfiniteFlight
) -> None:
    await monitors.start(_monitor(kind="takeoff"))
    legs = await upstream.list_schedules()
    legs[0]["actualDepartureUtc"] = utc_now().isoformat()
    upstream.list_schedules = AsyncMock(return_value=legs)  # type: ignore[method-assign]
    response = await async_client.post(f"{MONITORS}/s-1/release", headers=HEADERS, json={})
    assert response.status_code == 409
    assert upstream.crew == {"a"}


async def test_alerts(async_client: AsyncClient, store: MonitorStore) -> None:
    alerts = AircraftAlertsRepository(store.manager)
    await alerts.save("ac-1", "A7-APC", "ENROUTE", True)
    await alerts.save("ac-2", "A7-BAA", "PARKED AT OTHH", True)
    await alerts.save("ac-2", "A7-BAA", "PARKED AT OTHH", False)

    async def listed(**params: Any) -> list[str]:
        response = await async_client.get(ALERTS, headers=HEADERS, params=params)
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["count"] == len(data["alerts"])
        return [alert["aircraft_id"] for alert in data["alerts"]]

    assert await listed() == ["ac-1", "ac-2"]
    assert await listed(needs_route_alert="true") == ["ac-2"]
    assert await listed(needs_route_alert="false") == ["ac-1"]

    response = await async_client.post(f"{ALERTS}/ac-2/ack", headers=HEADERS)
    assert response.json()["data"]["route_alert_sent"] is True
    assert await listed(needs_route_alert="true") == []
    # It has routes, so there is nothing to record.
    response = await async_client.post(f"{ALERTS}/ac-1/ack", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["data"]["route_alert_sent"] is False
