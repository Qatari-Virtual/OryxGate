"""End-to-end tests for Sprint 5 Fleet REST endpoints (TASK-5.1)."""

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from app.api.v1.fleet import get_app_cache, get_fleet_clock, get_fleet_fetcher
from app.models.fleet import (
    AircraftState,
    AircraftTelemetry,
    LiveAircraftState,
    LiveFleetSnapshot,
    MultiplayerMetadata,
    PilotMetadata,
    ScheduleMetadata,
)


def _sample_snapshot() -> LiveFleetSnapshot:
    now = datetime(2026, 11, 4, 15, 30, 0, tzinfo=UTC)
    return LiveFleetSnapshot.from_aircraft(
        [
            LiveAircraftState(
                aircraft_id="c1f1076b-df2b-4ba5-8968-3e4dfcf23d9b",
                registration="A7-APA",
                livery_content_id="9df4a329-873b-419b-a3ea-ecfa7cf130a0",
                state=AircraftState.IN_FLIGHT,
                is_on_ground=False,
                is_stopped=False,
                is_actively_flying=True,
                telemetry=AircraftTelemetry(
                    latitude=25.2609,
                    longitude=51.5651,
                    altitude=38000,
                    ground_speed=472.5,
                    heading=135.0,
                    vertical_speed=0.0,
                ),
                multiplayer=MultiplayerMetadata(
                    is_in_multiplayer=True,
                    flight_id="890d7973-c603-455b-bf92-49eeceb1e227",
                    session_name="Expert Server",
                    callsign="QTR101",
                ),
                pilot=PilotMetadata(
                    user_id="2d65f573-0ceb-4139-bf8c-4ae039367468",
                    username="Ayush",
                ),
                active_schedule=ScheduleMetadata(
                    id="7df12345-0000-0000-0000-000000000001",
                    callsign="QTR101",
                    origin_icao="OTHH",
                    destination_icao="EGLL",
                ),
            ),
            LiveAircraftState(
                aircraft_id="b8f047e1-8408-4122-83b3-8cbfa094dbe1",
                registration="A7-APC",
                state=AircraftState.STOPPED,
                is_on_ground=False,
                is_stopped=True,
                is_actively_flying=False,
                stopped_at_tod=True,
                stopped_since=datetime(2026, 11, 4, 14, 15, 0, tzinfo=UTC),
                stopped_duration_seconds=4500.0,
                stopped_display_time="1.2h ago",
                telemetry=AircraftTelemetry(
                    latitude=51.1537,
                    longitude=-0.1821,
                    altitude=12000,
                    ground_speed=0.0,
                    heading=260.0,
                ),
                pilot=PilotMetadata(user_id="9e2c", username="PilotAhmed"),
            ),
            LiveAircraftState(
                aircraft_id="a1111111-1111-1111-1111-111111111111",
                registration="A7-APB",
                state=AircraftState.ON_GROUND,
                is_on_ground=True,
            ),
        ],
        generated_at=now,
    )


class TestLiveFleetEndpoint:
    """E2E tests for GET /api/v1/fleet/live."""

    async def test_requires_authentication(self, async_client: AsyncClient) -> None:
        resp = await async_client.get("/api/v1/fleet/live")
        assert resp.status_code == 401
        body = resp.json()
        assert body["success"] is False
        assert body["error"]["code"] == "UNAUTHORIZED"

    async def test_live_fleet_caches_and_serves_under_5ms(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        fetch_calls = 0

        async def mock_fetcher() -> LiveFleetSnapshot:
            nonlocal fetch_calls
            fetch_calls += 1
            return _sample_snapshot()

        test_app.dependency_overrides[get_fleet_fetcher] = lambda: mock_fetcher
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        # First request: cache miss
        resp1 = await async_client.get("/api/v1/fleet/live", headers=headers)
        assert resp1.status_code == 200
        body1 = resp1.json()
        assert body1["success"] is True
        assert body1["meta"]["cached"] is False
        assert body1["data"]["total_aircraft"] == 3
        assert body1["data"]["active_flights_count"] == 1
        assert body1["data"]["stopped_aircraft_count"] == 1
        assert body1["data"]["parked_aircraft_count"] == 1
        assert len(body1["data"]["aircraft"]) == 3
        assert fetch_calls == 1

        # Second request: cache hit in < 5ms
        start = time.perf_counter()
        resp2 = await async_client.get("/api/v1/fleet/live", headers=headers)
        elapsed_ms = (time.perf_counter() - start) * 1000.0

        assert resp2.status_code == 200
        body2 = resp2.json()
        assert body2["meta"]["cached"] is True
        assert body2["meta"]["cache_age_seconds"] >= 0.0
        assert fetch_calls == 1
        assert elapsed_ms < 5.0, f"Cached response took {elapsed_ms:.2f}ms (expected < 5ms)"

    async def test_status_filter_and_validation_error(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        async def mock_fetcher() -> LiveFleetSnapshot:
            return _sample_snapshot()

        test_app.dependency_overrides[get_fleet_fetcher] = lambda: mock_fetcher
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        resp = await async_client.get("/api/v1/fleet/live?status=STOPPED", headers=headers)
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["total_aircraft"] == 3
        assert len(data["aircraft"]) == 1
        assert data["aircraft"][0]["registration"] == "A7-APC"

        invalid = await async_client.get("/api/v1/fleet/live?status=INVALID", headers=headers)
        assert invalid.status_code == 422
        assert invalid.json()["error"]["code"] == "VALIDATION_ERROR"

    async def test_non_admin_force_refresh_ignored_and_returns_cached(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        fetch_calls = 0

        async def mock_fetcher() -> LiveFleetSnapshot:
            nonlocal fetch_calls
            fetch_calls += 1
            return _sample_snapshot()

        test_app.dependency_overrides[get_fleet_fetcher] = lambda: mock_fetcher
        gw_headers = {"Authorization": "Bearer gw_test_token_alpha"}

        # Warm cache
        resp1 = await async_client.get("/api/v1/fleet/live", headers=gw_headers)
        assert resp1.status_code == 200
        assert fetch_calls == 1

        # Non-admin passing force_refresh=true must receive cached data without bypass
        resp2 = await async_client.get("/api/v1/fleet/live?force_refresh=true", headers=gw_headers)
        assert resp2.status_code == 200
        assert resp2.json()["meta"]["cached"] is True
        assert fetch_calls == 1

    async def test_admin_force_refresh_enforces_15s_global_debounce(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        clock_now = 100.0
        fetch_calls = 0

        async def mock_fetcher() -> LiveFleetSnapshot:
            nonlocal fetch_calls
            fetch_calls += 1
            return _sample_snapshot()

        test_app.dependency_overrides[get_fleet_fetcher] = lambda: mock_fetcher
        test_app.dependency_overrides[get_fleet_clock] = lambda: lambda: clock_now
        admin_headers = {"Authorization": "Bearer admin_test_token_master"}

        # Warm cache
        resp1 = await async_client.get("/api/v1/fleet/live", headers=admin_headers)
        assert resp1.status_code == 200
        assert resp1.json()["meta"]["cached"] is False
        assert fetch_calls == 1

        # First admin force_refresh=true succeeds and bypasses cache
        clock_now = 102.0
        resp2 = await async_client.get(
            "/api/v1/fleet/live?force_refresh=true", headers=admin_headers
        )
        assert resp2.status_code == 200
        assert resp2.json()["meta"]["cached"] is False
        assert fetch_calls == 2

        # Rapid second admin force_refresh=true within 15s is debounced -> cached
        clock_now = 110.0
        resp3 = await async_client.get(
            "/api/v1/fleet/live?force_refresh=true", headers=admin_headers
        )
        assert resp3.status_code == 200
        assert resp3.json()["meta"]["cached"] is True
        assert fetch_calls == 2

        # After >= 15s from last force_refresh (102.0 + 15.0 = 117.0), refresh is allowed again
        clock_now = 117.0
        resp4 = await async_client.get(
            "/api/v1/fleet/live?force_refresh=true", headers=admin_headers
        )
        assert resp4.status_code == 200
        assert resp4.json()["meta"]["cached"] is False
        assert fetch_calls == 3


class TestStoppedAircraftEndpoint:
    """E2E tests for GET /api/v1/fleet/stopped (TASK-5.2)."""

    async def test_requires_authentication(self, async_client: AsyncClient) -> None:
        resp = await async_client.get("/api/v1/fleet/stopped")
        assert resp.status_code == 401
        body = resp.json()
        assert body["success"] is False
        assert body["error"]["code"] == "UNAUTHORIZED"

    async def test_returns_only_stopped_aircraft_with_human_readable_duration(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        async def mock_fetcher() -> LiveFleetSnapshot:
            return _sample_snapshot()

        test_app.dependency_overrides[get_fleet_fetcher] = lambda: mock_fetcher
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        resp = await async_client.get("/api/v1/fleet/stopped", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["meta"]["cached"] is False

        data = body["data"]
        assert data["count"] == 1
        assert len(data["stopped_aircraft"]) == 1

        stopped = data["stopped_aircraft"][0]
        assert stopped["aircraft_id"] == "b8f047e1-8408-4122-83b3-8cbfa094dbe1"
        assert stopped["registration"] == "A7-APC"
        assert stopped["stopped_since"] == "2026-11-04T14:15:00Z"
        assert stopped["stopped_duration_seconds"] == 4500.0
        assert stopped["stopped_display_time"] == "1.2h ago"
        assert stopped["stopped_at_tod"] is True
        assert stopped["telemetry"]["latitude"] == 51.1537
        assert stopped["telemetry"]["ground_speed"] == 0.0
        assert stopped["last_pilot"]["username"] == "PilotAhmed"

        # Second call hits shared snapshot cache
        resp2 = await async_client.get("/api/v1/fleet/stopped", headers=headers)
        assert resp2.status_code == 200
        assert resp2.json()["meta"]["cached"] is True

    async def test_returns_empty_list_when_no_aircraft_stopped(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        async def mock_fetcher() -> LiveFleetSnapshot:
            return LiveFleetSnapshot.from_aircraft(
                [
                    LiveAircraftState(
                        aircraft_id="ac-parked",
                        registration="A7-APB",
                        state=AircraftState.ON_GROUND,
                        is_on_ground=True,
                    )
                ]
            )

        test_app.dependency_overrides[get_fleet_fetcher] = lambda: mock_fetcher
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        resp = await async_client.get("/api/v1/fleet/stopped", headers=headers)
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["count"] == 0
        assert data["stopped_aircraft"] == []


class TestDefaultFleetFetcherWiring:
    """Verify get_fleet_fetcher wires IF v3 members, positions, and session names."""

    async def test_default_fetcher_wires_members_positions_and_session_name(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from unittest.mock import AsyncMock, MagicMock

        import app.api.v1.fleet as fleet_module

        mock_db = MagicMock()
        mock_db.connect = AsyncMock()
        mock_db.close = AsyncMock()
        monkeypatch.setattr(fleet_module, "DatabaseManager", lambda _settings: mock_db)
        monkeypatch.setattr(fleet_module, "IFLiveTokensModel", lambda _db: MagicMock())
        monkeypatch.setattr(
            fleet_module,
            "TokenManager",
            lambda *_args, **_kwargs: MagicMock(),
        )

        mock_if = MagicMock()
        mock_if.__aenter__ = AsyncMock(return_value=mock_if)
        mock_if.__aexit__ = AsyncMock(return_value=None)
        mock_if.list_organization_aircraft = AsyncMock(
            return_value=[
                {
                    "id": "ac-1",
                    "aircraftId": "liv-1",
                    "registration": "A7-ANN",
                    "visibility": 1,
                },
                {
                    "id": "ac-2",
                    "aircraftId": "liv-2",
                    "registration": "A7-APC",
                    "visibility": 1,
                },
                {
                    "id": "ac-3",
                    "aircraftId": "liv-3",
                    "registration": "A7-BCD",
                    "visibility": 2,
                },
                {
                    "id": "ac-4",
                    "aircraftId": "liv-4",
                    "registration": "A7-BAA",
                    "visibility": 1,
                },
            ]
        )
        mock_if.list_organization_members = AsyncMock(
            return_value=[
                {"userId": "u-1", "username": "PilotOne"},
                {"userId": "u-2", "username": "PilotTwo"},
            ]
        )
        mock_if.list_organization_schedules = AsyncMock(return_value=[])
        mock_if.get_sessions = AsyncMock(return_value=[{"id": "sess-1", "name": "Expert Server"}])
        mock_if.get_flights = AsyncMock(
            return_value=[
                {
                    "flightId": "flt-1",
                    "userId": "u-1",
                    "username": "PilotOne",
                    "liveryId": "liv-1",
                    "callsign": "A7-ANN",
                    "latitude": 25.5,
                    "longitude": 51.8,
                    "altitude": 36000.0,
                    "speed": 470.0,
                    "heading": 90.0,
                }
            ]
        )

        async def mock_pos(ac_id: str) -> dict[str, Any]:
            if ac_id == "ac-2":
                return {
                    "id": "ac-2",
                    "state": 4,
                    "isOnGround": False,
                    "latitude": 28.0,
                    "longitude": 48.0,
                    "altitude": 35000.0,
                    "heading": 110.0,
                    "speed": 0.0,
                    "lastPilotId": "u-2",
                    "lastPilotUsername": "PilotTwo",
                    "updatedAt": "2026-12-03T14:00:00Z",
                }
            if ac_id == "ac-4":
                return {
                    "id": "ac-4",
                    "state": 1,
                    "isOnGround": True,
                    "latitude": 25.27,
                    "longitude": 51.61,
                    "altitude": 13.0,
                    "heading": 0.0,
                    "speed": 0.0,
                    "updatedAt": "2026-12-03T14:59:00Z",
                }
            return {
                "id": ac_id,
                "state": 2,
                "isOnGround": False,
                "latitude": 25.5,
                "longitude": 51.8,
                "altitude": 36000.0,
                "heading": 90.0,
                "speed": 470.0,
                "lastPilotId": "u-1",
                "lastPilotUsername": "PilotOne",
                "updatedAt": "2026-12-03T14:59:00Z",
            }

        mock_if.get_aircraft_position = AsyncMock(side_effect=mock_pos)
        monkeypatch.setattr(fleet_module, "IFLiveClient", lambda *_args, **_kwargs: mock_if)

        test_app.dependency_overrides.pop(get_fleet_fetcher, None)
        headers = {"Authorization": "Bearer gw_test_token_alpha"}
        resp = await async_client.get("/api/v1/fleet/live", headers=headers)
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["active_flights_count"] == 1
        assert data["stopped_aircraft_count"] == 1
        nearest = {ac["registration"]: ac["nearest_airport_icao"] for ac in data["aircraft"]}
        assert nearest["A7-BAA"] == "OTHH"
        assert nearest["A7-ANN"] is None
        assert nearest["A7-APC"] is None
        assert data["parked_aircraft_count"] == 2

        by_reg = {ac["registration"]: ac for ac in data["aircraft"]}
        assert by_reg["A7-ANN"]["multiplayer"]["session_name"] == "Expert Server"
        assert by_reg["A7-APC"]["state"] == "STOPPED"
        assert by_reg["A7-BCD"]["state"] == "ON_GROUND"
        assert by_reg["A7-BCD"]["is_hangared"] is True
        # Hangared aircraft (visibility == 2) should not have its position queried
        queried_ids = [call.args[0] for call in mock_if.get_aircraft_position.call_args_list]
        assert "ac-3" not in queried_ids

    async def test_session_404_is_skipped_gracefully(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If one session returns 404 on /flights, remaining sessions still succeed."""
        from unittest.mock import AsyncMock, MagicMock

        import app.api.v1.fleet as fleet_module
        from app.core.exceptions import IFLiveAPIError

        mock_db = MagicMock()
        mock_db.connect = AsyncMock()
        mock_db.close = AsyncMock()
        monkeypatch.setattr(fleet_module, "DatabaseManager", lambda _settings: mock_db)
        monkeypatch.setattr(fleet_module, "IFLiveTokensModel", lambda _db: MagicMock())
        monkeypatch.setattr(fleet_module, "TokenManager", lambda *_args, **_kwargs: MagicMock())

        mock_if = MagicMock()
        mock_if.__aenter__ = AsyncMock(return_value=mock_if)
        mock_if.__aexit__ = AsyncMock(return_value=None)
        mock_if.list_organization_aircraft = AsyncMock(
            return_value=[
                {"id": "ac-1", "aircraftId": "liv-1", "registration": "A7-ANN", "visibility": 1}
            ]
        )
        mock_if.list_organization_members = AsyncMock(return_value=[{"userId": "u-1"}])
        mock_if.list_organization_schedules = AsyncMock(return_value=[])
        mock_if.get_aircraft_position = AsyncMock(
            return_value={"id": "ac-1", "state": 2, "isOnGround": False}
        )
        mock_if.get_sessions = AsyncMock(
            return_value=[
                {"id": "sess-stale", "name": "Stale"},
                {"id": "sess-expert", "name": "Expert"},
            ]
        )

        async def mock_flights(sid: str) -> list[dict[str, Any]]:
            if sid == "sess-stale":
                raise IFLiveAPIError("Not found", status_code=404)
            return [
                {
                    "flightId": "ac-1",
                    "userId": "u-1",
                    "callsign": "A7-ANN",
                    "latitude": 25.5,
                    "longitude": 51.8,
                    "altitude": 36000.0,
                    "speed": 470.0,
                    "heading": 90.0,
                }
            ]

        mock_if.get_flights = AsyncMock(side_effect=mock_flights)
        monkeypatch.setattr(fleet_module, "IFLiveClient", lambda *_args, **_kwargs: mock_if)

        test_app.dependency_overrides.pop(get_fleet_fetcher, None)
        resp = await async_client.get(
            "/api/v1/fleet/live",
            headers={"Authorization": "Bearer gw_test_token_alpha"},
        )
        assert resp.status_code == 200
        assert resp.json()["data"]["active_flights_count"] == 1


class TestFleetCacheWarmer:
    """Verify traffic-gated background cache warming and 3-minute idle auto-stop."""

    async def test_warmer_refreshes_while_active_and_stops_after_idle_timeout(self) -> None:
        import asyncio

        from app.api.v1.fleet import LIVE_SNAPSHOT_CACHE_KEY, FleetCacheWarmer
        from app.core.cache import AsyncTTLCache

        clock_now = 100.0
        cache = AsyncTTLCache(default_ttl=20.0, clock=lambda: clock_now)
        fetch_count = 0

        async def mock_fetcher() -> LiveFleetSnapshot:
            nonlocal fetch_count
            fetch_count += 1
            return _sample_snapshot()

        warmer = FleetCacheWarmer(
            refresh_interval=0.02,
            idle_timeout_seconds=180.0,
            clock=lambda: clock_now,
        )
        warmer.record_activity(cache=cache, fetcher=mock_fetcher, ttl=20.0)
        assert warmer.is_running is True

        # Wait long enough for at least 1 background refresh while active
        await asyncio.sleep(0.06)
        assert fetch_count >= 1
        assert cache.get(LIVE_SNAPSHOT_CACHE_KEY) is not None

        # Advance clock past 3-minute idle timeout (180s)
        clock_now = 285.0
        await asyncio.sleep(0.05)
        assert warmer.is_running is False
        count_at_stop = fetch_count
        await asyncio.sleep(0.05)
        assert fetch_count == count_at_stop

    async def test_fleet_live_starts_warmer_and_cleans_up(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        async def mock_fetcher() -> LiveFleetSnapshot:
            return _sample_snapshot()

        test_app.dependency_overrides[get_fleet_fetcher] = lambda: mock_fetcher
        resp = await async_client.get(
            "/api/v1/fleet/live",
            headers={"Authorization": "Bearer gw_test_token_alpha"},
        )
        assert resp.status_code == 200
        warmer = getattr(test_app.state, "fleet_warmer", None)
        assert warmer is not None
        assert warmer.is_running is True
        await warmer.stop()
        assert warmer.is_running is False


class TestAircraftDetailEndpoint:
    """E2E tests for GET /api/v1/fleet/aircraft/{registration_or_id} (TASK-5.3)."""

    async def test_requires_authentication(self, async_client: AsyncClient) -> None:
        resp = await async_client.get("/api/v1/fleet/aircraft/A7-APC")
        assert resp.status_code == 401
        body = resp.json()
        assert body["success"] is False
        assert body["error"]["code"] == "UNAUTHORIZED"

    async def test_matches_registration_case_insensitive_hyphenless_and_uuid(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        async def mock_fetcher() -> LiveFleetSnapshot:
            return _sample_snapshot()

        test_app.dependency_overrides[get_fleet_fetcher] = lambda: mock_fetcher
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        for identifier in (
            "A7-APC",
            "a7-apc",
            "A7APC",
            "a7apc",
            "b8f047e1-8408-4122-83b3-8cbfa094dbe1",
        ):
            resp = await async_client.get(f"/api/v1/fleet/aircraft/{identifier}", headers=headers)
            assert resp.status_code == 200
            body = resp.json()
            assert body["success"] is True
            assert body["data"]["aircraft_id"] == "b8f047e1-8408-4122-83b3-8cbfa094dbe1"
            assert body["data"]["registration"] == "A7-APC"

    async def test_non_existent_aircraft_returns_404_envelope(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        async def mock_fetcher() -> LiveFleetSnapshot:
            return _sample_snapshot()

        test_app.dependency_overrides[get_fleet_fetcher] = lambda: mock_fetcher
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        resp = await async_client.get("/api/v1/fleet/aircraft/A7-XYZ", headers=headers)
        assert resp.status_code == 404
        body = resp.json()
        assert body["success"] is False
        assert body["error"]["code"] == "NOT_FOUND"
        assert "A7-XYZ" in body["error"]["message"]


class TestFlightRouteAndPlanEndpoints:
    """E2E tests for GET /api/v1/flights/{flight_id}/route and /flightplan (TASK-5.4)."""

    async def test_route_and_flightplan_require_authentication(
        self, async_client: AsyncClient
    ) -> None:
        r1 = await async_client.get("/api/v1/flights/flt-1/route")
        assert r1.status_code == 401
        assert r1.json()["error"]["code"] == "UNAUTHORIZED"

        r2 = await async_client.get("/api/v1/flights/flt-1/flightplan")
        assert r2.status_code == 401
        assert r2.json()["error"]["code"] == "UNAUTHORIZED"

    async def test_flight_route_filters_null_island_and_caches_60s(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from typing import Any

        from app.api.v1.flights import get_flight_upstream_provider

        route_calls = 0

        class FakeProvider:
            async def resolve_session_id(self, flight_id: str) -> str | None:
                return "sess-expert" if flight_id == "flt-1" else None

            async def get_route(self, session_id: str, flight_id: str) -> list[dict[str, Any]]:
                nonlocal route_calls
                route_calls += 1
                return [
                    {
                        "latitude": 0.0,
                        "longitude": 0.0,
                        "altitude": 0.0,
                        "track": 0.0,
                        "groundSpeed": 0.0,
                        "date": "2026-12-04T19:00:00Z",
                    },
                    {
                        "latitude": 0.0005,
                        "longitude": -0.0005,
                        "altitude": 100.0,
                        "track": 90.0,
                        "groundSpeed": 120.0,
                        "date": "2026-12-04T19:01:00Z",
                    },
                    {
                        "latitude": 25.5299,
                        "longitude": 51.6081,
                        "altitude": 18429.9,
                        "track": 75.0,
                        "groundSpeed": 194.7,
                        "date": "2026-12-04T19:05:00Z",
                    },
                ]

            async def get_flight_plan(self, session_id: str, flight_id: str) -> dict[str, Any]:
                return {}

        test_app.dependency_overrides[get_flight_upstream_provider] = lambda: FakeProvider()
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        resp1 = await async_client.get("/api/v1/flights/flt-1/route", headers=headers)
        assert resp1.status_code == 200
        body1 = resp1.json()
        assert body1["success"] is True
        assert body1["meta"]["cached"] is False
        assert body1["data"]["flight_id"] == "flt-1"
        assert body1["data"]["session_id"] == "sess-expert"
        assert body1["data"]["count"] == 1
        assert len(body1["data"]["points"]) == 1
        assert body1["data"]["points"][0]["latitude"] == 25.5299
        assert body1["data"]["points"][0]["ground_speed"] == 194.7
        assert route_calls == 1

        # Second call within 60s hits cache
        resp2 = await async_client.get("/api/v1/flights/flt-1/route", headers=headers)
        assert resp2.status_code == 200
        assert resp2.json()["meta"]["cached"] is True
        assert route_calls == 1

    async def test_flight_plan_filters_null_island_and_caches_60s(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from typing import Any

        from app.api.v1.flights import get_flight_upstream_provider

        plan_calls = 0

        class FakeProvider:
            async def resolve_session_id(self, flight_id: str) -> str | None:
                return "sess-expert"

            async def get_route(self, session_id: str, flight_id: str) -> list[dict[str, Any]]:
                return []

            async def get_flight_plan(self, session_id: str, flight_id: str) -> dict[str, Any]:
                nonlocal plan_calls
                plan_calls += 1
                return {
                    "flightPlanId": "fp-123",
                    "flightId": flight_id,
                    "flightPlanType": 1,
                    "lastUpdate": "2026-12-04 19:00:00Z",
                    "waypoints": ["OTHH", "NULL_LEAF", "L12R"],
                    "flightPlanItems": [
                        {
                            "name": "OTHH",
                            "type": 0,
                            "identifier": "OTHH",
                            "altitude": -1,
                            "location": {"latitude": 25.2731, "longitude": 51.6081},
                            "children": None,
                        },
                        {
                            "name": "NULL_LEAF",
                            "type": 0,
                            "identifier": "NULL_LEAF",
                            "altitude": -1,
                            "location": {"latitude": 0.0, "longitude": 0.0},
                            "children": None,
                        },
                        {
                            "name": "L12R",
                            "type": 2,
                            "identifier": "L12R",
                            "altitude": 0,
                            "location": {"latitude": 0.0, "longitude": 0.0},
                            "children": [
                                {
                                    "name": "ZESTY",
                                    "type": 0,
                                    "identifier": "ZESTY",
                                    "altitude": 4000,
                                    "location": {"latitude": 44.9719, "longitude": -93.4297},
                                    "children": None,
                                },
                                {
                                    "name": "BAD_CHILD",
                                    "type": 0,
                                    "identifier": "BAD_CHILD",
                                    "altitude": -1,
                                    "location": {"latitude": 0.0002, "longitude": -0.0002},
                                    "children": None,
                                },
                            ],
                        },
                    ],
                }

        test_app.dependency_overrides[get_flight_upstream_provider] = lambda: FakeProvider()
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        resp1 = await async_client.get(
            "/api/v1/flights/flt-1/flightplan?session_id=sess-expert", headers=headers
        )
        assert resp1.status_code == 200
        body1 = resp1.json()
        assert body1["success"] is True
        assert body1["meta"]["cached"] is False
        data = body1["data"]
        assert data["flight_plan_id"] == "fp-123"
        assert data["flight_plan_type"] == 1
        assert len(data["items"]) == 2
        assert data["items"][0]["name"] == "OTHH"
        assert data["items"][1]["name"] == "L12R"
        assert data["items"][1]["latitude"] is None
        assert data["items"][1]["longitude"] is None
        assert len(data["items"][1]["children"]) == 1
        assert data["items"][1]["children"][0]["name"] == "ZESTY"
        assert plan_calls == 1

        # Second call hits cache
        resp2 = await async_client.get(
            "/api/v1/flights/flt-1/flightplan?session_id=sess-expert", headers=headers
        )
        assert resp2.status_code == 200
        assert resp2.json()["meta"]["cached"] is True
        assert plan_calls == 1

    async def test_unknown_flight_id_returns_404(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from typing import Any

        from app.api.v1.flights import get_flight_upstream_provider

        class FakeProvider:
            async def resolve_session_id(self, flight_id: str) -> str | None:
                return None

            async def get_route(self, session_id: str, flight_id: str) -> list[dict[str, Any]]:
                return []

            async def get_flight_plan(self, session_id: str, flight_id: str) -> dict[str, Any]:
                return {}

        test_app.dependency_overrides[get_flight_upstream_provider] = lambda: FakeProvider()
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        resp = await async_client.get("/api/v1/flights/missing-flt/route", headers=headers)
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "NOT_FOUND"


class TestCacheManagementEndpoints:
    """E2E tests for GET /api/v1/cache/stats and POST /api/v1/cache/invalidate (TASK-5.5)."""

    async def test_cache_routes_require_authentication(self, async_client: AsyncClient) -> None:
        stats_resp = await async_client.get("/api/v1/cache/stats")
        assert stats_resp.status_code == 401
        assert stats_resp.json()["error"]["code"] == "UNAUTHORIZED"

        inv_resp = await async_client.post("/api/v1/cache/invalidate")
        assert inv_resp.status_code == 401
        assert inv_resp.json()["error"]["code"] == "UNAUTHORIZED"

    async def test_cache_invalidate_requires_admin_scope(self, async_client: AsyncClient) -> None:
        headers = {"Authorization": "Bearer gw_test_token_alpha"}
        resp = await async_client.post("/api/v1/cache/invalidate", headers=headers)
        assert resp.status_code == 403
        body = resp.json()
        assert body["success"] is False
        assert body["error"]["code"] == "FORBIDDEN"

    async def test_cache_stats_tracks_hits_misses_and_snapshot_counts(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        fetcher_calls = 0

        async def mock_fetcher() -> LiveFleetSnapshot:
            nonlocal fetcher_calls
            fetcher_calls += 1
            return _sample_snapshot()

        test_app.dependency_overrides[get_fleet_fetcher] = lambda: mock_fetcher
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        initial = await async_client.get("/api/v1/cache/stats", headers=headers)
        assert initial.status_code == 200
        init_data = initial.json()["data"]
        assert init_data["cache_hits"] == 0
        assert init_data["cache_misses"] == 0
        assert init_data["refetch_count"] == 0
        assert init_data["hit_ratio"] == 0.0
        assert init_data["cached_aircraft_count"] == 0
        assert init_data["cached_active_flights_count"] == 0
        assert init_data["last_refetch_time"] is None
        assert set(init_data["api_call_counts"].keys()) == {
            "v3_aircraft",
            "v3_schedules",
            "v3_positions",
            "v2_sessions",
            "v2_flights",
            "v2_routes",
        }

        # Trigger 1 miss + 2 hits on /fleet/live
        assert (await async_client.get("/api/v1/fleet/live", headers=headers)).status_code == 200
        assert (await async_client.get("/api/v1/fleet/live", headers=headers)).status_code == 200
        assert (await async_client.get("/api/v1/fleet/live", headers=headers)).status_code == 200
        assert fetcher_calls == 1

        after = await async_client.get("/api/v1/cache/stats", headers=headers)
        assert after.status_code == 200
        data = after.json()["data"]
        assert data["cache_hits"] == 2
        assert data["cache_misses"] == 1
        assert data["refetch_count"] == 1
        assert data["hit_ratio"] == pytest.approx(2 / 3)
        assert data["active_keys"] >= 1
        assert data["total_keys"] >= 1
        assert data["last_refetch_time"] is not None
        assert data["cached_aircraft_count"] == 3
        assert data["cached_active_flights_count"] == 1

    async def test_cache_invalidate_evicts_entries_and_forces_upstream_refetch(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        fetcher_calls = 0

        async def mock_fetcher() -> LiveFleetSnapshot:
            nonlocal fetcher_calls
            fetcher_calls += 1
            return _sample_snapshot()

        test_app.dependency_overrides[get_fleet_fetcher] = lambda: mock_fetcher
        std_headers = {"Authorization": "Bearer gw_test_token_alpha"}
        admin_headers = {"Authorization": "Bearer admin_test_token_master"}

        # Populate and hit cache
        assert (
            await async_client.get("/api/v1/fleet/live", headers=std_headers)
        ).status_code == 200
        assert (
            await async_client.get("/api/v1/fleet/live", headers=std_headers)
        ).status_code == 200
        assert fetcher_calls == 1

        # Invalidate with admin token
        inv_resp = await async_client.post("/api/v1/cache/invalidate", headers=admin_headers)
        assert inv_resp.status_code == 200
        inv_body = inv_resp.json()
        assert inv_body["success"] is True
        assert inv_body["data"]["message"] == "Cache invalidated successfully."
        assert inv_body["data"]["evicted_keys"] >= 1

        # Next read must miss cache and re-poll upstream
        next_resp = await async_client.get("/api/v1/fleet/live", headers=std_headers)
        assert next_resp.status_code == 200
        assert next_resp.json()["meta"]["cached"] is False
        assert fetcher_calls == 2


class TestAircraftClaimAndReleaseEndpoints:
    """E2E tests for POST /api/v1/fleet/aircraft/{registration_or_id}/claim and /release (TASK-5.8)."""

    async def test_claim_and_release_require_auth_and_write_scope(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.core.security import CallerContext, get_current_token

        r1 = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APB/claim",
            json={"pilot_if_user_id": "pilot-1"},
        )
        assert r1.status_code == 401
        assert r1.json()["error"]["code"] == "UNAUTHORIZED"

        r2 = await async_client.post("/api/v1/fleet/aircraft/A7-APB/release", json={})
        assert r2.status_code == 401
        assert r2.json()["error"]["code"] == "UNAUTHORIZED"

        test_app.dependency_overrides[get_current_token] = lambda: CallerContext(
            token="readonly_token", scopes={"read"}
        )
        headers = {"Authorization": "Bearer readonly_token"}

        r3 = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APB/claim",
            headers=headers,
            json={"pilot_if_user_id": "pilot-1"},
        )
        assert r3.status_code == 403
        assert r3.json()["error"]["code"] == "FORBIDDEN"

        r4 = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APB/release",
            headers=headers,
            json={},
        )
        assert r4.status_code == 403
        assert r4.json()["error"]["code"] == "FORBIDDEN"

    async def test_claim_and_release_flow_with_404_and_409_guards(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_claim_provider

        assigned_calls: list[tuple[str, str]] = []
        created_calls: list[tuple[str, str]] = []
        removed_calls: list[tuple[str, str]] = []

        class FakeClaimProvider:
            async def resolve_aircraft(self, registration_or_id: str) -> LiveAircraftState | None:
                norm = registration_or_id.strip().replace("-", "").upper()
                for ac in _sample_snapshot().aircraft:
                    if (
                        ac.aircraft_id.lower() == registration_or_id.strip().lower()
                        or ac.registration.replace("-", "").upper() == norm
                    ):
                        return ac
                return None

            async def get_schedule_crew(
                self, aircraft_id: str, schedule_id: str
            ) -> set[str] | None:
                if schedule_id == f"sched-for-{aircraft_id}":
                    return set()
                return None

            async def create_schedule(
                self,
                aircraft_id: str,
                *,
                callsign: str,
                origin_icao: str,
                destination_icao: str,
                flight_type: int = 1,
                is_timeless: bool = True,
                briefing: str | None = None,
                scheduled_departure_utc: Any = None,
                scheduled_arrival_utc: Any = None,
            ) -> str:
                created_calls.append((aircraft_id, callsign))
                return "sched-new-001"

            async def assign_crew(self, schedule_id: str, pilot_if_user_id: str) -> None:
                assigned_calls.append((schedule_id, pilot_if_user_id))

            async def remove_crew(self, schedule_id: str, pilot_if_user_id: str) -> None:
                removed_calls.append((schedule_id, pilot_if_user_id))

        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: FakeClaimProvider()
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        # 404 on unknown aircraft
        missing_resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-XYZ/claim",
            headers=headers,
            json={"pilot_if_user_id": "pilot-1", "schedule_id": "sched-1"},
        )
        assert missing_resp.status_code == 404
        assert missing_resp.json()["error"]["code"] == "NOT_FOUND"

        # 409 on already-claimed / active aircraft (A7-APA has active_schedule + pilot)
        conflict_resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APA/claim",
            headers=headers,
            json={"pilot_if_user_id": "pilot-other", "schedule_id": "sched-2"},
        )
        assert conflict_resp.status_code == 409
        assert conflict_resp.json()["error"]["code"] == "CONFLICT"

        # 200 on claiming available aircraft A7-APB with ad-hoc schedule
        claim_resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APB/claim",
            headers=headers,
            json={
                "pilot_if_user_id": "pilot-new",
                "callsign": "QRV888",
                "origin_icao": "OTHH",
                "destination_icao": "EGLL",
            },
        )
        assert claim_resp.status_code == 200
        claim_data = claim_resp.json()["data"]
        assert claim_data["aircraft_id"] == "a1111111-1111-1111-1111-111111111111"
        assert claim_data["registration"] == "A7-APB"
        assert claim_data["schedule_id"] == "sched-new-001"
        assert claim_data["assigned_pilot_if_user_id"] == "pilot-new"
        assert claim_data["status"] == "CLAIMED"
        assert created_calls == [("a1111111-1111-1111-1111-111111111111", "QRV888")]
        assert assigned_calls == [("sched-new-001", "pilot-new")]

        # 404 when claiming with a schedule_id that does not belong to A7-APB
        foreign_sched_resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APB/claim",
            headers=headers,
            json={"pilot_if_user_id": "pilot-new", "schedule_id": "sched-other-aircraft"},
        )
        assert foreign_sched_resp.status_code == 404
        assert foreign_sched_resp.json()["error"]["code"] == "NOT_FOUND"

        # 409 when releasing A7-APA with a pilot_if_user_id not assigned to A7-APA
        wrong_pilot_resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APA/release",
            headers=headers,
            json={
                "pilot_if_user_id": "someone-else",
                "schedule_id": "7df12345-0000-0000-0000-000000000001",
            },
        )
        assert wrong_pilot_resp.status_code == 409
        assert wrong_pilot_resp.json()["error"]["code"] == "CONFLICT"

        # 409 when releasing A7-APA with another schedule on A7-APA that has no pilot assigned
        other_sched_rel_resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APA/release",
            headers=headers,
            json={"schedule_id": "sched-for-c1f1076b-df2b-4ba5-8968-3e4dfcf23d9b"},
        )
        assert other_sched_rel_resp.status_code == 409
        assert other_sched_rel_resp.json()["error"]["code"] == "CONFLICT"

        # 200 on releasing A7-APA with explicit schedule_id + pilot_if_user_id
        rel_resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APA/release",
            headers=headers,
            json={
                "pilot_if_user_id": "2d65f573-0ceb-4139-bf8c-4ae039367468",
                "schedule_id": "7df12345-0000-0000-0000-000000000001",
                "reason": "Pilot released aircraft",
            },
        )
        assert rel_resp.status_code == 200
        rel_data = rel_resp.json()["data"]
        assert rel_data["aircraft_id"] == "c1f1076b-df2b-4ba5-8968-3e4dfcf23d9b"
        assert rel_data["registration"] == "A7-APA"
        assert rel_data["released_schedule_id"] == "7df12345-0000-0000-0000-000000000001"
        assert rel_data["status"] == "AVAILABLE"
        assert removed_calls == [
            ("7df12345-0000-0000-0000-000000000001", "2d65f573-0ceb-4139-bf8c-4ae039367468")
        ]

    async def test_claim_allows_parked_persistent_aircraft_with_previous_pilot(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        """ON_GROUND persistent aircraft with previous pilot can claim an unassigned schedule."""
        from app.api.v1.fleet import get_fleet_claim_provider

        assigned_calls: list[tuple[str, str]] = []
        parked_with_prev_pilot = LiveAircraftState(
            aircraft_id="1676fb85-f25d-41c1-9647-45839444a323",
            registration="A7-APE",
            state=AircraftState.ON_GROUND,
            is_on_ground=True,
            is_stopped=False,
            is_actively_flying=False,
            multiplayer=MultiplayerMetadata(
                is_in_multiplayer=True,
                flight_id="1676fb85-f25d-41c1-9647-45839444a323",
                session_name="Expert",
                callsign="Qatari 081VA Super",
            ),
            pilot=PilotMetadata(
                user_id="ee623f21-321d-4b8c-aaa8-db9b23df3e40",
                username="Santiago_Mendoza",
            ),
            active_schedule=ScheduleMetadata(
                id="52833dd9-0dd7-46f2-810f-7b53c757d9a0",
                callsign="QRV357",
                origin_icao="LFPG",
                destination_icao="OTHH",
            ),
        )

        class ParkedClaimProvider:
            async def resolve_aircraft(self, registration_or_id: str) -> LiveAircraftState | None:
                if registration_or_id.upper() == "A7-APE":
                    return parked_with_prev_pilot
                return None

            async def get_schedule_crew(
                self, aircraft_id: str, schedule_id: str
            ) -> set[str] | None:
                if schedule_id == "376bf899-3fdc-4b2e-ad55-9fbee7e7eeb3":
                    return set()
                if schedule_id == "52833dd9-0dd7-46f2-810f-7b53c757d9a0":
                    return {"jack-uuid"}
                return None

            async def create_schedule(
                self,
                aircraft_id: str,
                *,
                callsign: str,
                origin_icao: str,
                destination_icao: str,
                flight_type: int = 1,
                is_timeless: bool = True,
                briefing: str | None = None,
                scheduled_departure_utc: Any = None,
                scheduled_arrival_utc: Any = None,
            ) -> str:
                return "sched-unused"

            async def assign_crew(self, schedule_id: str, pilot_if_user_id: str) -> None:
                assigned_calls.append((schedule_id, pilot_if_user_id))

            async def remove_crew(self, schedule_id: str, pilot_if_user_id: str) -> None:
                pass

        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: ParkedClaimProvider()
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        # Claiming the unassigned schedule QRV861 succeeds despite previous parked pilot
        ok_resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APE/claim",
            headers=headers,
            json={
                "pilot_if_user_id": "6f747720-12ca-4a80-b699-80aca07b7159",
                "schedule_id": "376bf899-3fdc-4b2e-ad55-9fbee7e7eeb3",
            },
        )
        assert ok_resp.status_code == 200
        assert ok_resp.json()["data"]["status"] == "CLAIMED"
        assert assigned_calls == [
            ("376bf899-3fdc-4b2e-ad55-9fbee7e7eeb3", "6f747720-12ca-4a80-b699-80aca07b7159")
        ]

        # Claiming Jack's already-assigned schedule QRV357 still returns 409
        conflict_resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APE/claim",
            headers=headers,
            json={
                "pilot_if_user_id": "6f747720-12ca-4a80-b699-80aca07b7159",
                "schedule_id": "52833dd9-0dd7-46f2-810f-7b53c757d9a0",
            },
        )
        assert conflict_resp.status_code == 409
        assert conflict_resp.json()["error"]["code"] == "CONFLICT"


class TestFleetEventsEndpoint:
    """E2E tests for GET /api/v1/fleet/events (TASK-5.7)."""

    async def test_requires_authentication(self, async_client: AsyncClient) -> None:
        resp = await async_client.get("/api/v1/fleet/events")
        assert resp.status_code == 401
        body = resp.json()
        assert body["success"] is False
        assert body["error"]["code"] == "UNAUTHORIZED"

    async def test_limit_validation_enforces_1_to_500(self, async_client: AsyncClient) -> None:
        headers = {"Authorization": "Bearer gw_test_token_alpha"}
        assert (
            await async_client.get("/api/v1/fleet/events?limit=0", headers=headers)
        ).status_code == 422
        assert (
            await async_client.get("/api/v1/fleet/events?limit=501", headers=headers)
        ).status_code == 422

    async def test_detects_transitions_and_supports_since_event_type_and_limit(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        clock_now = 100.0

        def mock_clock() -> float:
            return clock_now

        # Snapshot 0 (baseline): A7-APA ON_GROUND, A7-APB IN_FLIGHT
        t0 = datetime(2026, 11, 4, 15, 0, 0, tzinfo=UTC)
        snap0 = LiveFleetSnapshot.from_aircraft(
            [
                LiveAircraftState(
                    aircraft_id="ac-1",
                    registration="A7-APA",
                    state=AircraftState.ON_GROUND,
                    is_on_ground=True,
                ),
                LiveAircraftState(
                    aircraft_id="ac-2",
                    registration="A7-APB",
                    state=AircraftState.IN_FLIGHT,
                    is_on_ground=False,
                    is_actively_flying=True,
                    multiplayer=MultiplayerMetadata(
                        is_in_multiplayer=True,
                        flight_id="flt-2",
                        callsign="QTR202",
                    ),
                    pilot=PilotMetadata(user_id="p-2", username="PilotTwo"),
                    telemetry=AircraftTelemetry(
                        latitude=25.27,
                        longitude=51.60,
                        altitude=35000,
                        ground_speed=450.0,
                    ),
                ),
            ],
            generated_at=t0,
        )

        # Snapshot 1: A7-APA TAKEOFF (ON_GROUND -> IN_FLIGHT), A7-APB STOPPED_TOD (IN_FLIGHT -> STOPPED)
        t1 = datetime(2026, 11, 4, 15, 5, 0, tzinfo=UTC)
        snap1 = LiveFleetSnapshot.from_aircraft(
            [
                LiveAircraftState(
                    aircraft_id="ac-1",
                    registration="A7-APA",
                    state=AircraftState.IN_FLIGHT,
                    is_on_ground=False,
                    is_actively_flying=True,
                    multiplayer=MultiplayerMetadata(
                        is_in_multiplayer=True,
                        flight_id="flt-1",
                        callsign="QTR101",
                    ),
                    pilot=PilotMetadata(user_id="p-1", username="PilotOne"),
                    telemetry=AircraftTelemetry(
                        latitude=25.28,
                        longitude=51.61,
                        altitude=2200,
                        ground_speed=170.0,
                    ),
                ),
                LiveAircraftState(
                    aircraft_id="ac-2",
                    registration="A7-APB",
                    state=AircraftState.STOPPED,
                    is_on_ground=False,
                    is_stopped=True,
                    stopped_at_tod=True,
                    pilot=PilotMetadata(user_id="p-2", username="PilotTwo"),
                    telemetry=AircraftTelemetry(
                        latitude=26.0,
                        longitude=50.5,
                        altitude=35000,
                        ground_speed=0.0,
                    ),
                ),
            ],
            generated_at=t1,
        )

        # Snapshot 2: A7-APA LANDING (IN_FLIGHT -> ON_GROUND), A7-APB RESUMED (STOPPED -> IN_FLIGHT)
        t2 = datetime(2026, 11, 4, 15, 10, 0, tzinfo=UTC)
        snap2 = LiveFleetSnapshot.from_aircraft(
            [
                LiveAircraftState(
                    aircraft_id="ac-1",
                    registration="A7-APA",
                    state=AircraftState.ON_GROUND,
                    is_on_ground=True,
                ),
                LiveAircraftState(
                    aircraft_id="ac-2",
                    registration="A7-APB",
                    state=AircraftState.IN_FLIGHT,
                    is_on_ground=False,
                    is_actively_flying=True,
                ),
            ],
            generated_at=t2,
        )

        snapshots = iter([snap0, snap1, snap2])

        async def mock_fetcher() -> LiveFleetSnapshot:
            return next(snapshots)

        test_app.dependency_overrides[get_fleet_clock] = lambda: mock_clock
        test_app.dependency_overrides[get_fleet_fetcher] = lambda: mock_fetcher
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        # Poll 3 cycles by advancing clock past TTL (20s)
        assert (await async_client.get("/api/v1/fleet/live", headers=headers)).status_code == 200
        clock_now += 25.0
        assert (await async_client.get("/api/v1/fleet/live", headers=headers)).status_code == 200
        clock_now += 25.0
        assert (await async_client.get("/api/v1/fleet/live", headers=headers)).status_code == 200

        # Query all events (newest-first)
        all_resp = await async_client.get("/api/v1/fleet/events", headers=headers)
        assert all_resp.status_code == 200
        all_body = all_resp.json()
        assert all_body["success"] is True
        assert all_body["data"]["count"] == 4
        events = all_body["data"]["events"]
        # First two events must be at t2 (newest), next two at t1
        assert events[0]["occurred_at"].startswith("2026-11-04T15:10:00")
        assert events[1]["occurred_at"].startswith("2026-11-04T15:10:00")
        assert {events[0]["event_type"], events[1]["event_type"]} == {"LANDING", "RESUMED"}
        assert {events[2]["event_type"], events[3]["event_type"]} == {"TAKEOFF", "STOPPED_TOD"}

        # Filter by event_type
        takeoff_resp = await async_client.get(
            "/api/v1/fleet/events?event_type=TAKEOFF", headers=headers
        )
        assert takeoff_resp.status_code == 200
        assert takeoff_resp.json()["data"]["count"] == 1
        assert takeoff_resp.json()["data"]["events"][0]["registration"] == "A7-APA"

        # Filter by since (strictly after t1 -> only t2 events)
        since_resp = await async_client.get(
            "/api/v1/fleet/events?since=2026-11-04T15:05:00Z", headers=headers
        )
        assert since_resp.status_code == 200
        assert since_resp.json()["data"]["count"] == 2

        # Limit parameter
        limited_resp = await async_client.get("/api/v1/fleet/events?limit=2", headers=headers)
        assert limited_resp.status_code == 200
        assert limited_resp.json()["data"]["count"] == 2
        assert len(limited_resp.json()["data"]["events"]) == 2

    async def test_events_endpoint_keeps_background_warmer_active(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        async def mock_fetcher() -> LiveFleetSnapshot:
            return _sample_snapshot()

        test_app.dependency_overrides[get_fleet_fetcher] = lambda: mock_fetcher
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        resp = await async_client.get("/api/v1/fleet/events", headers=headers)
        assert resp.status_code == 200
        warmer = getattr(test_app.state, "fleet_warmer", None)
        assert warmer is not None
        assert warmer.is_running is True
        await warmer.stop()
        assert warmer.is_running is False

    async def test_non_tod_stop_emits_stopped_event(self) -> None:
        from app.services.fleet_fusion import FleetEventTracker

        tracker = FleetEventTracker()
        t0 = datetime(2026, 11, 4, 15, 0, 0, tzinfo=UTC)
        t1 = datetime(2026, 11, 4, 15, 5, 0, tzinfo=UTC)

        tracker.record_snapshot(
            LiveFleetSnapshot.from_aircraft(
                [
                    LiveAircraftState(
                        aircraft_id="ac-non-tod",
                        registration="A7-ZAP",
                        state=AircraftState.IN_FLIGHT,
                        is_on_ground=False,
                        is_actively_flying=True,
                    )
                ],
                generated_at=t0,
            )
        )
        emitted = tracker.record_snapshot(
            LiveFleetSnapshot.from_aircraft(
                [
                    LiveAircraftState(
                        aircraft_id="ac-non-tod",
                        registration="A7-ZAP",
                        state=AircraftState.STOPPED,
                        is_on_ground=False,
                        is_stopped=True,
                        stopped_at_tod=False,
                    )
                ],
                generated_at=t1,
            )
        )
        assert len(emitted) == 1
        assert emitted[0].event_type.value == "STOPPED"
        assert emitted[0].aircraft_id == "ac-non-tod"


class TestFleetSchedulesEndpoints:
    """E2E tests for GET /api/v1/fleet/schedules and /api/v1/fleet/aircraft/{id}/schedules."""

    @staticmethod
    def _build_provider() -> tuple[Any, dict[str, int]]:
        calls = {"schedules": 0, "roster": 0}

        class MockSchedulesProvider:
            async def list_schedules(self) -> list[dict[str, Any]]:
                calls["schedules"] += 1
                return [
                    {
                        "id": "sched-1",
                        "aircraftId": "ac-apa",
                        "callsign": "QRV861",
                        "originIcao": "OTHH",
                        "destinationIcao": "LFPG",
                        "status": 1,
                        "sequence": 1,
                        "crew": [],
                    },
                    {
                        "id": "sched-2",
                        "aircraftId": "ac-apa",
                        "callsign": "QRV357",
                        "originIcao": "LFPG",
                        "destinationIcao": "OTHH",
                        "status": 1,
                        "sequence": 2,
                        "crew": [{"userId": "pilot-jack", "username": "Jack1107"}],
                    },
                    {
                        "id": "sched-3",
                        "aircraftId": "ac-apa",
                        "callsign": "QRV157",
                        "originIcao": "OTHH",
                        "destinationIcao": "EGLL",
                        "status": 9,  # Cancelled
                        "sequence": 3,
                        "crew": [],
                    },
                    {
                        "id": "sched-4",
                        "aircraftId": "ac-apb",
                        "callsign": "QRV202",
                        "originIcao": "OTHH",
                        "destinationIcao": "OMDB",
                        "status": 6,  # InFlight
                        "sequence": 1,
                        "crew": [{"userId": "pilot-ayush", "username": "Ayush"}],
                    },
                ]

            async def list_roster(self) -> list[dict[str, Any]]:
                calls["roster"] += 1
                return [
                    {"id": "ac-apa", "registration": "A7-APA"},
                    {"id": "ac-apb", "registration": "A7-APB"},
                ]

        return MockSchedulesProvider(), calls

    async def test_schedules_require_authentication(self, async_client: AsyncClient) -> None:
        resp1 = await async_client.get("/api/v1/fleet/schedules")
        assert resp1.status_code == 401
        resp2 = await async_client.get("/api/v1/fleet/aircraft/A7-APA/schedules")
        assert resp2.status_code == 401

    async def test_get_org_schedules_and_filters_with_cache(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_schedules_provider

        provider, calls = self._build_provider()
        test_app.dependency_overrides[get_fleet_schedules_provider] = lambda: provider
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        # Default: active schedules across org (excludes Cancelled sched-3)
        resp = await async_client.get("/api/v1/fleet/schedules", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["data"]["count"] == 3
        assert [s["callsign"] for s in body["data"]["schedules"]] == ["QRV861", "QRV357", "QRV202"]
        assert body["data"]["schedules"][0]["registration"] == "A7-APA"
        assert body["data"]["schedules"][0]["status"] == "Scheduled"
        assert body["data"]["schedules"][0]["is_assigned"] is False
        assert body["data"]["schedules"][0]["crew"] == []
        assert body["data"]["schedules"][1]["is_assigned"] is True
        assert body["data"]["schedules"][1]["crew"] == [
            {"user_id": "pilot-jack", "username": "Jack1107"}
        ]
        assert body["meta"]["cached"] is False
        assert calls["schedules"] == 1
        assert calls["roster"] == 1

        # Second call hits 60s cache
        resp_cached = await async_client.get(
            "/api/v1/fleet/schedules?unassigned_only=true", headers=headers
        )
        assert resp_cached.status_code == 200
        cached_body = resp_cached.json()
        assert cached_body["data"]["count"] == 1
        assert cached_body["data"]["schedules"][0]["callsign"] == "QRV861"
        assert cached_body["meta"]["cached"] is True
        assert calls["schedules"] == 1

        # Filter by registration (without hyphen) + include_inactive=true
        resp_filtered = await async_client.get(
            "/api/v1/fleet/schedules?registration_or_id=a7apa&include_inactive=true",
            headers=headers,
        )
        assert resp_filtered.status_code == 200
        filtered_body = resp_filtered.json()
        assert filtered_body["data"]["count"] == 3
        assert [s["callsign"] for s in filtered_body["data"]["schedules"]] == [
            "QRV861",
            "QRV357",
            "QRV157",
        ]
        assert filtered_body["data"]["schedules"][2]["status"] == "Cancelled"

    async def test_get_aircraft_schedules_and_404(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_schedules_provider

        provider, _calls = self._build_provider()
        test_app.dependency_overrides[get_fleet_schedules_provider] = lambda: provider
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        resp = await async_client.get("/api/v1/fleet/aircraft/A7-APA/schedules", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["data"]["count"] == 2
        assert [s["callsign"] for s in body["data"]["schedules"]] == ["QRV861", "QRV357"]

        resp_missing = await async_client.get(
            "/api/v1/fleet/aircraft/A7-ZZZ/schedules", headers=headers
        )
        assert resp_missing.status_code == 404
        assert resp_missing.json()["error"]["code"] == "NOT_FOUND"

    async def test_schedules_expose_timestamps_and_sort_by_aircraft_and_sequence(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_schedules_provider

        class UnsortedProvider:
            async def list_schedules(self) -> list[dict[str, Any]]:
                return [
                    {
                        "id": "s-b2",
                        "aircraftId": "ac-b",
                        "callsign": "QRV202",
                        "status": 1,
                        "sequence": 2,
                        "isTimeless": False,
                        "scheduledDepartureUtc": "2026-12-25T10:00:00Z",
                    },
                    {
                        "id": "s-a2",
                        "aircraftId": "ac-a",
                        "callsign": "QRV102",
                        "status": 1,
                        "sequence": 2,
                        "isTimeless": True,
                        "updatedAt": "2026-12-24T12:00:00Z",
                    },
                    {
                        "id": "s-a1",
                        "aircraftId": "ac-a",
                        "callsign": "QRV101",
                        "status": 6,
                        "sequence": 1,
                        "isTimeless": True,
                        "actualDepartureUtc": "2026-12-24T11:30:00Z",
                        "actualArrivalUtc": None,
                        "updatedAt": "2026-12-24T11:31:00Z",
                    },
                ]

            async def list_roster(self) -> list[dict[str, Any]]:
                return [
                    {"id": "ac-a", "registration": "A7-AAA"},
                    {"id": "ac-b", "registration": "A7-BBB"},
                ]

        test_app.dependency_overrides[get_fleet_schedules_provider] = lambda: UnsortedProvider()
        headers = {"Authorization": "Bearer gw_test_token_alpha"}
        resp = await async_client.get("/api/v1/fleet/schedules", headers=headers)
        assert resp.status_code == 200
        schedules = resp.json()["data"]["schedules"]
        assert [s["id"] for s in schedules] == ["s-a1", "s-a2", "s-b2"]
        assert schedules[0]["is_timeless"] is True
        assert schedules[0]["actual_departure_utc"] == "2026-12-24T11:30:00Z"
        assert schedules[0]["updated_at"] == "2026-12-24T11:31:00Z"
        assert schedules[2]["scheduled_departure_utc"] == "2026-12-25T10:00:00Z"

@pytest.mark.parametrize(
    ("state", "crew", "status", "fails", "expected"),
    [
        (AircraftState.STOPPED, ["old"], "InFlight", False, 200),
        (AircraftState.IN_FLIGHT, ["old"], "InFlight", False, 409),
        (AircraftState.STOPPED, ["old"], "Scheduled", False, 409),
        (AircraftState.STOPPED, ["someone-else"], "InFlight", False, 409),
        (AircraftState.STOPPED, ["old"], "InFlight", True, 502),
    ],
)
async def test_takeover_of_a_stopped_flight(
    test_app: FastAPI,
    async_client: AsyncClient,
    state: AircraftState,
    crew: list[str],
    status: str,
    fails: bool,
    expected: int,
) -> None:
    from app.api.v1.fleet import get_fleet_claim_provider
    from app.core.exceptions import IFLiveRateLimitError

    aircraft = LiveAircraftState(
        aircraft_id="ac-1",
        registration="A7-APA",
        state=state,
        is_on_ground=False,
        is_stopped=state == AircraftState.STOPPED,
        pilot=PilotMetadata(user_id="old"),
        active_schedule=ScheduleMetadata(
            id="sched-1",
            callsign="QRV1",
            status=status,
            crew=[PilotMetadata(user_id=user) for user in crew],
        ),
    )
    calls: list[tuple[str, str]] = []

    class Provider:
        async def resolve_aircraft(self, registration_or_id: str) -> LiveAircraftState:
            return aircraft

        async def get_schedule_crew(self, aircraft_id: str, schedule_id: str) -> set[str]:
            return set(crew)

        async def assign_crew(self, schedule_id: str, pilot_if_user_id: str) -> None:
            calls.append(("assign", pilot_if_user_id))
            if fails and pilot_if_user_id == "new":
                raise IFLiveRateLimitError("Infinite Flight v3 rate limit exceeded")

        async def remove_crew(self, schedule_id: str, pilot_if_user_id: str) -> None:
            calls.append(("remove", pilot_if_user_id))

    test_app.dependency_overrides[get_fleet_claim_provider] = lambda: Provider()
    response = await async_client.post(
        "/api/v1/fleet/aircraft/A7-APA/takeover",
        headers={"Authorization": "Bearer gw_test_token_alpha"},
        json={"pilot_if_user_id": "new"},
    )

    if fails:
        assert response.status_code >= 400
        assert calls == [("remove", "old"), ("assign", "new"), ("assign", "old")]
    else:
        assert response.status_code == expected
        assert calls == ([("remove", "old"), ("assign", "new")] if expected == 200 else [])


def get_app_cache_of(app: FastAPI) -> Any:
    """The cache the app's requests use."""
    request = type("R", (), {"app": app})()
    return get_app_cache(request, time.monotonic)


def get_reorder_lock_of(app: FastAPI, aircraft_id: str) -> asyncio.Lock:
    """The per-aircraft lock the app's fleet mutations use."""
    from app.api.v1.fleet import _get_reorder_lock

    request = type("R", (), {"app": app})()
    return _get_reorder_lock(request, aircraft_id)


class TestFleetRefresh:
    """POST /api/v1/fleet/refresh drops the cached live data for a `write` caller."""

    HEADERS = {"Authorization": "Bearer gw_test_token_alpha"}
    LIVE_KEYS = (
        "fleet:live:snapshot",
        "upstream:v3:schedules",
        "upstream:v3:position:ac-1",
        "upstream:v2:flights:sess",
        "upstream:v2:route:sess:flight",
    )
    KEPT_KEYS = ("upstream:v3:roster", "upstream:v2:sessions", "upstream:v2:parked-route:sess:f")

    async def test_requires_authentication(self, async_client: AsyncClient) -> None:
        response = await async_client.post("/api/v1/fleet/refresh")

        assert response.status_code == 401

    async def test_drops_live_data_and_keeps_the_rest(
        self, test_app: FastAPI, async_client: AsyncClient
    ) -> None:
        cache = get_app_cache_of(test_app)
        for key in (*self.LIVE_KEYS, *self.KEPT_KEYS):
            cache.set(key, [], ttl=600)

        response = await async_client.post("/api/v1/fleet/refresh", headers=self.HEADERS)

        assert response.status_code == 200
        assert response.json()["data"] == {"refreshed": True, "retry_after_seconds": 30}
        assert [key for key in self.LIVE_KEYS if cache.peek_entry(key)] == []
        assert [key for key in self.KEPT_KEYS if not cache.peek_entry(key)] == []

    async def test_is_shared_and_limited_to_once_every_30_seconds(
        self, test_app: FastAPI, async_client: AsyncClient
    ) -> None:
        now = [1000.0]
        test_app.dependency_overrides[get_fleet_clock] = lambda: lambda: now[0]
        cache = get_app_cache_of(test_app)
        await async_client.post("/api/v1/fleet/refresh", headers=self.HEADERS)
        cache.set("upstream:v3:schedules", [], ttl=600)

        now[0] += 12
        early = await async_client.post("/api/v1/fleet/refresh", headers=self.HEADERS)

        assert early.json()["data"] == {"refreshed": False, "retry_after_seconds": 18}
        assert cache.peek_entry("upstream:v3:schedules")

        now[0] += 18
        later = await async_client.post("/api/v1/fleet/refresh", headers=self.HEADERS)

        assert later.json()["data"]["refreshed"] is True


async def test_reorder_needs_write_scope_and_maps_errors(test_app: Any) -> None:
    """The reorder endpoint resolves the aircraft and reports refusals."""
    from httpx import ASGITransport

    from app.api.v1.fleet import get_fleet_claim_provider

    class Provider:
        async def resolve_aircraft(self, registration_or_id: str) -> Any:
            if registration_or_id != "A7-APA":
                return None
            return _sample_snapshot().aircraft[0]

        async def list_schedules(self) -> list[dict[str, Any]]:
            aircraft_id = _sample_snapshot().aircraft[0].aircraft_id
            return [
                {"id": "s1", "aircraftId": aircraft_id, "sequence": 0, "crew": [{"userId": "u"}]},
                {"id": "s2", "aircraftId": aircraft_id, "sequence": 1, "crew": []},
            ]

        async def move_schedule(self, *_: Any) -> bool:
            raise AssertionError("already in place")

    test_app.dependency_overrides[get_fleet_claim_provider] = lambda: Provider()
    url = "/api/v1/fleet/aircraft/{}/schedules/reorder"
    headers = {"Authorization": "Bearer gw_test_token_alpha"}
    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as client:

        async def post(registration: str, ids: list[str], auth: bool = True) -> Any:
            return await client.post(
                url.format(registration),
                json={"schedule_ids": ids},
                headers=headers if auth else {},
            )

        assert (await post("A7-APA", ["s2"], auth=False)).status_code == 401
        ok = await post("A7-APA", ["s2"])
        assert ok.status_code == 200
        assert (ok.json()["data"]["after_id"], ok.json()["data"]["moved"]) == ("s1", False)
        assert (await post("A7-ZZZ", ["s2"])).status_code == 404
        assert (await post("A7-APA", ["s1"])).status_code == 409
        assert (await post("A7-APA", ["s2", "s2"])).status_code == 422


class TestAircraftFlightsEndpoint:
    """E2E tests for GET /api/v1/fleet/aircraft/{registration_or_id}/flights."""

    async def test_aircraft_flights_requires_auth(self, async_client: AsyncClient) -> None:
        resp = await async_client.get("/api/v1/fleet/aircraft/A7-APA/flights")
        assert resp.status_code == 401

    async def test_aircraft_flights_cached_and_404(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_aircraft_flights_provider

        calls = {"roster": 0, "flights": 0}

        class MockFlightsProvider:
            async def list_roster(self) -> list[dict[str, Any]]:
                calls["roster"] += 1
                return [{"id": "ac-apa", "registration": "A7-APA"}]

            async def list_aircraft_flights(
                self,
                aircraft_id: str,
                *,
                page: int | None = None,
                page_size: int | None = None,
            ) -> list[dict[str, Any]]:
                calls["flights"] += 1
                assert aircraft_id == "ac-apa"
                return [
                    {
                        "id": "flt-1",
                        "callsign": "QRV101",
                        "actualDepartureUtc": "2026-12-24T10:00:00Z",
                        "actualArrivalUtc": None,
                    }
                ]

        test_app.dependency_overrides[get_fleet_aircraft_flights_provider] = (
            lambda: MockFlightsProvider()
        )
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        resp = await async_client.get("/api/v1/fleet/aircraft/A7-APA/flights", headers=headers)
        assert resp.status_code == 200
        body = resp.json()
        assert body["data"]["aircraft_id"] == "ac-apa"
        assert body["data"]["registration"] == "A7-APA"
        assert body["data"]["count"] == 1
        assert body["meta"]["cached"] is False
        assert calls["flights"] == 1

        resp2 = await async_client.get("/api/v1/fleet/aircraft/a7apa/flights", headers=headers)
        assert resp2.status_code == 200
        assert resp2.json()["meta"]["cached"] is True
        assert calls["flights"] == 1

        resp_missing = await async_client.get(
            "/api/v1/fleet/aircraft/A7-MISSING/flights", headers=headers
        )
        assert resp_missing.status_code == 404


class TestSharedAppDatabaseLifespan:
    """Verify app lifespan shares a single DatabaseManager on app.state.db and closes on shutdown."""

    async def test_lifespan_initializes_and_closes_shared_db(
        self,
        test_settings: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.main import create_app, lifespan
        from app.upstream.database import DatabaseManager

        closed_instances: list[DatabaseManager] = []
        orig_close = DatabaseManager.close

        async def _spy_close(self: DatabaseManager) -> None:
            closed_instances.append(self)
            await orig_close(self)

        monkeypatch.setattr(DatabaseManager, "close", _spy_close)
        app = create_app(settings=test_settings)
        async with lifespan(app):
            db = getattr(app.state, "db", None)
            assert isinstance(db, DatabaseManager)
        assert len(closed_instances) == 1
        assert closed_instances[0] is app.state.db


AC_APB_ID = "a1111111-1111-1111-1111-111111111111"


class FakeScheduleWriteProvider:
    """Fake FleetClaimProvider simulating the IF v3 schedule store (GATE-9/GATE-11)."""

    def __init__(
        self,
        *,
        aircraft: LiveAircraftState | None = None,
        org_schedules: list[dict[str, Any]] | None = None,
        fail_create_callsigns: set[str] | None = None,
        fail_reorder: bool = False,
        fail_assign_pilots: set[str] | None = None,
        delete_result: bool = True,
        on_list_call: Callable[["FakeScheduleWriteProvider"], None] | None = None,
        on_list_call_at: int = 1,
    ) -> None:
        self.aircraft = aircraft if aircraft is not None else _sample_snapshot().aircraft[2]
        self.org_schedules: list[dict[str, Any]] = [dict(s) for s in (org_schedules or [])]
        self.fail_create_callsigns = fail_create_callsigns or set()
        self.fail_reorder = fail_reorder
        self.fail_assign_pilots = fail_assign_pilots or set()
        self.delete_result = delete_result
        # Runs after the Nth list_schedules call returns its rows, simulating a
        # concurrent claim between the gateway's two reads.
        self.on_list_call = on_list_call
        self.on_list_call_at = on_list_call_at
        self.create_calls: list[dict[str, Any]] = []
        self.assign_calls: list[tuple[str, str, int]] = []
        self.update_calls: list[dict[str, Any]] = []
        self.delete_calls: list[str] = []
        self.move_calls: list[tuple[str, str, str | None]] = []
        self.list_calls = 0

    async def resolve_aircraft(self, registration_or_id: str) -> LiveAircraftState | None:
        norm = registration_or_id.strip().replace("-", "").upper()
        if (
            self.aircraft.aircraft_id.lower() == registration_or_id.strip().lower()
            or self.aircraft.registration.replace("-", "").upper() == norm
        ):
            return self.aircraft
        return None

    async def get_schedule_crew(self, aircraft_id: str, schedule_id: str) -> set[str] | None:
        for sched in self.org_schedules:
            if sched.get("id") == schedule_id:
                return {
                    str(member["userId"])
                    for member in sched.get("crew", [])
                    if isinstance(member, dict) and member.get("userId")
                }
        return None

    async def create_schedule(
        self,
        aircraft_id: str,
        *,
        callsign: str,
        origin_icao: str,
        destination_icao: str,
        flight_type: int = 1,
        is_timeless: bool = True,
        briefing: str | None = None,
        scheduled_departure_utc: Any = None,
        scheduled_arrival_utc: Any = None,
    ) -> str:
        self.create_calls.append(
            {
                "aircraft_id": aircraft_id,
                "callsign": callsign,
                "origin_icao": origin_icao,
                "destination_icao": destination_icao,
                "flight_type": flight_type,
                "is_timeless": is_timeless,
                "briefing": briefing,
                "scheduled_departure_utc": scheduled_departure_utc,
                "scheduled_arrival_utc": scheduled_arrival_utc,
            }
        )
        if callsign in self.fail_create_callsigns:
            from app.core.exceptions import IFLiveAPIError

            raise IFLiveAPIError("Infinite Flight v3 client error (HTTP 400)")
        new_id = f"sched-new-{len(self.create_calls):03d}"
        record: dict[str, Any] = {
            "id": new_id,
            "aircraftId": aircraft_id,
            "callsign": callsign,
            "originIcao": origin_icao,
            "destinationIcao": destination_icao,
            "flightType": flight_type,
            "isTimeless": is_timeless,
            "status": 1,
            "sequence": 100 + len(self.create_calls),
            "crew": [],
        }
        if not is_timeless:
            record["scheduledDepartureUtc"] = "2026-12-31T18:30:00Z"
            record["scheduledArrivalUtc"] = "2026-12-31T23:45:00Z"
        self.org_schedules.append(record)
        return new_id

    async def assign_crew(self, schedule_id: str, pilot_if_user_id: str, *, role: int = 0) -> None:
        self.assign_calls.append((schedule_id, pilot_if_user_id, role))
        if pilot_if_user_id in self.fail_assign_pilots:
            from app.core.exceptions import IFLiveAPIError

            raise IFLiveAPIError("Infinite Flight v3 client error (HTTP 400)")
        for sched in self.org_schedules:
            if sched.get("id") == schedule_id:
                sched.setdefault("crew", []).append({"userId": pilot_if_user_id, "role": role})

    async def remove_crew(self, schedule_id: str, pilot_if_user_id: str) -> None:
        for sched in self.org_schedules:
            if sched.get("id") == schedule_id:
                sched["crew"] = [
                    m for m in sched.get("crew", []) if m.get("userId") != pilot_if_user_id
                ]

    async def list_schedules(self) -> list[dict[str, Any]]:
        self.list_calls += 1
        # Sequence follows the list order, the way Infinite Flight keeps it.
        rows = [dict(s, sequence=i) for i, s in enumerate(self.org_schedules)]
        if self.on_list_call is not None and self.list_calls == self.on_list_call_at:
            self.on_list_call(self)
        return rows

    async def move_schedule(self, aircraft_id: str, schedule_id: str, after_id: str | None) -> bool:
        self.move_calls.append((aircraft_id, schedule_id, after_id))
        if self.fail_reorder:
            return False
        item = next(s for s in self.org_schedules if s.get("id") == schedule_id)
        self.org_schedules.remove(item)
        if after_id is None:
            self.org_schedules.insert(0, item)
        else:
            after_index = next(
                i for i, s in enumerate(self.org_schedules) if s.get("id") == after_id
            )
            self.org_schedules.insert(after_index + 1, item)
        return True

    async def update_schedule(
        self,
        schedule_id: str,
        *,
        callsign: str,
        origin_icao: str,
        destination_icao: str,
        flight_type: int = 1,
        is_timeless: bool = True,
        briefing: str | None = None,
        scheduled_departure_utc: Any = None,
        scheduled_arrival_utc: Any = None,
        flight_plan: Any = None,
    ) -> dict[str, Any]:
        self.update_calls.append(
            {
                "callsign": callsign,
                "origin_icao": origin_icao,
                "destination_icao": destination_icao,
                "flight_type": flight_type,
                "is_timeless": is_timeless,
                "briefing": briefing,
                "scheduled_departure_utc": scheduled_departure_utc,
                "scheduled_arrival_utc": scheduled_arrival_utc,
                "flight_plan": flight_plan,
            }
        )
        record = next(s for s in self.org_schedules if s.get("id") == schedule_id)

        def _fmt(value: Any) -> Any:
            if isinstance(value, datetime):
                return value.isoformat().replace("+00:00", "Z")
            return value

        record.update(
            {
                "callsign": callsign,
                "originIcao": origin_icao,
                "destinationIcao": destination_icao,
                "flightType": flight_type,
                "isTimeless": is_timeless,
            }
        )
        if is_timeless:
            record["scheduledDepartureUtc"] = "0001-01-01T00:00:00Z"
            record["scheduledArrivalUtc"] = "0001-01-01T00:00:00Z"
        else:
            record["scheduledDepartureUtc"] = _fmt(scheduled_departure_utc)
            record["scheduledArrivalUtc"] = _fmt(scheduled_arrival_utc)
        return dict(record)

    async def delete_schedule(self, schedule_id: str) -> bool:
        self.delete_calls.append(schedule_id)
        if not self.delete_result:
            return False
        self.org_schedules = [s for s in self.org_schedules if s.get("id") != schedule_id]
        return True


def _seed_caches(test_app: FastAPI) -> None:
    cache = get_app_cache_of(test_app)
    cache.set("upstream:v3:schedules", ["stale"], ttl=600)
    cache.set("fleet:live:snapshot", ["stale"], ttl=600)
    return None


def _caches_dropped(test_app: FastAPI) -> bool:
    cache = get_app_cache_of(test_app)
    return not cache.peek_entry("upstream:v3:schedules") and not cache.peek_entry(
        "fleet:live:snapshot"
    )


class TestCreateAircraftSchedulesEndpoint:
    """E2E tests for POST /api/v1/fleet/aircraft/{registration_or_id}/schedules (#102, #107)."""

    WRITE_HEADERS = {"Authorization": "Bearer gw_test_token_alpha"}

    async def test_requires_auth_and_write_scope(self, async_client: AsyncClient) -> None:
        r1 = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APB/schedules", json={"callsign": "QTR1"}
        )
        assert r1.status_code == 401
        assert r1.json()["error"]["code"] == "UNAUTHORIZED"

    async def test_readonly_token_is_forbidden(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.core.security import CallerContext, get_current_token

        test_app.dependency_overrides[get_current_token] = lambda: CallerContext(
            token="readonly_token", scopes={"read"}
        )
        r = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APB/schedules",
            headers={"Authorization": "Bearer readonly_token"},
            json={"callsign": "QTR1", "origin_icao": "OTHH", "destination_icao": "OMDB"},
        )
        assert r.status_code == 403
        assert r.json()["error"]["code"] == "FORBIDDEN"

    async def test_create_cargo_leg_with_crew_and_move_to_top(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider(
            org_schedules=[
                {
                    "id": "s-crewed",
                    "aircraftId": AC_APB_ID,
                    "callsign": "QRV001",
                    "status": 1,
                    "sequence": 0,
                    "crew": [{"userId": "u-captain"}],
                },
                {
                    "id": "s-open",
                    "aircraftId": AC_APB_ID,
                    "callsign": "QRV002",
                    "status": 1,
                    "sequence": 1,
                    "crew": [],
                },
            ]
        )
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider
        _seed_caches(test_app)

        resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APB/schedules",
            headers=self.WRITE_HEADERS,
            json={
                "callsign": "QTR8102",
                "origin_icao": "OTHH",
                "destination_icao": "EBLG",
                "flight_type": 3,
                "is_timeless": True,
                "briefing": "QRV CARGO DISPATCH\nMANIFEST #12",
                "crew": [
                    {"pilot_if_user_id": "pilot-captain", "role": 0},
                    {"pilot_if_user_id": "pilot-fo", "role": 1},
                ],
                "move_to_top": True,
            },
        )
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["aircraft_id"] == AC_APB_ID
        assert data["registration"] == "A7-APB"
        assert data["schedule_id"] == "sched-new-001"
        assert data["flight_type"] == 3
        assert data["is_timeless"] is True
        assert data["scheduled_departure_utc"] is None
        assert data["scheduled_arrival_utc"] is None
        assert data["crew"] == [
            {"pilot_if_user_id": "pilot-captain", "role": 0},
            {"pilot_if_user_id": "pilot-fo", "role": 1},
        ]
        assert data["moved"] is True

        assert provider.create_calls == [
            {
                "aircraft_id": AC_APB_ID,
                "callsign": "QTR8102",
                "origin_icao": "OTHH",
                "destination_icao": "EBLG",
                "flight_type": 3,
                "is_timeless": True,
                "briefing": "QRV CARGO DISPATCH\nMANIFEST #12",
                "scheduled_departure_utc": None,
                "scheduled_arrival_utc": None,
            }
        ]
        # Moved directly below the assigned block (after the crewed leg), verified by read-back.
        assert provider.move_calls == [(AC_APB_ID, "sched-new-001", "s-crewed")]
        assert provider.list_calls >= 2
        # Crew assigned with explicit roles, after the reorder.
        assert provider.assign_calls == [
            ("sched-new-001", "pilot-captain", 0),
            ("sched-new-001", "pilot-fo", 1),
        ]
        assert provider.delete_calls == []
        assert _caches_dropped(test_app)

    async def test_create_open_passenger_leg_defaults(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        """An uncrewed passenger leg lands at the end of the queue (planner default)."""
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider(
            org_schedules=[
                {
                    "id": "s-open",
                    "aircraftId": AC_APB_ID,
                    "callsign": "QRV002",
                    "status": 1,
                    "sequence": 0,
                    "crew": [],
                }
            ]
        )
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider
        _seed_caches(test_app)

        resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APB/schedules",
            headers=self.WRITE_HEADERS,
            json={
                "callsign": "QTR101",
                "origin_icao": "OTHH",
                "destination_icao": "EGLL",
            },
        )
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["flight_type"] == 1
        assert data["is_timeless"] is True
        assert data["crew"] == []
        assert data["moved"] is False
        assert provider.create_calls[0]["flight_type"] == 1
        assert provider.move_calls == []
        assert provider.assign_calls == []
        assert [s["id"] for s in provider.org_schedules] == ["s-open", "sched-new-001"]

    async def test_create_timed_leg_returns_times(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider()
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider

        resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APB/schedules",
            headers=self.WRITE_HEADERS,
            json={
                "callsign": "QTR101",
                "origin_icao": "OTHH",
                "destination_icao": "EGLL",
                "flight_type": 1,
                "is_timeless": False,
                "scheduled_departure_utc": "2026-12-31T18:30:00Z",
                "scheduled_arrival_utc": "2026-12-31T23:45:00Z",
            },
        )
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["is_timeless"] is False
        assert data["scheduled_departure_utc"] == "2026-12-31T18:30:00Z"
        assert data["scheduled_arrival_utc"] == "2026-12-31T23:45:00Z"
        assert provider.create_calls[0]["is_timeless"] is False

    async def test_create_on_empty_queue_reports_not_moved(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider(org_schedules=[])
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider

        resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APB/schedules",
            headers=self.WRITE_HEADERS,
            json={
                "callsign": "QTR101",
                "origin_icao": "OTHH",
                "destination_icao": "EGLL",
                "move_to_top": True,
            },
        )
        assert resp.status_code == 200
        assert resp.json()["data"]["moved"] is False
        assert provider.move_calls == []

    async def test_create_returns_404_for_unknown_aircraft(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider()
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider

        resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-ZZZ/schedules",
            headers=self.WRITE_HEADERS,
            json={
                "callsign": "QTR101",
                "origin_icao": "OTHH",
                "destination_icao": "EGLL",
            },
        )
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "NOT_FOUND"
        assert provider.create_calls == []

    @pytest.mark.parametrize(
        "payload",
        [
            {},  # neither flat fields nor legs
            {
                "callsign": "QTR1",
                "origin_icao": "OTHH",
                "destination_icao": "EGLL",
                "legs": [{"callsign": "QTR2", "origin_icao": "OTHH", "destination_icao": "OMDB"}],
            },  # both forms
            {"legs": []},  # empty legs
            {"callsign": "QTR1", "origin_icao": "OTHH"},  # missing destination
            {
                "callsign": "QTR1",
                "origin_icao": "OTHH",
                "destination_icao": "EGLL",
                "is_timeless": False,
            },  # timed leg without times
            {
                "callsign": "QTR1",
                "origin_icao": "OTHH",
                "destination_icao": "EGLL",
                "is_timeless": False,
                "scheduled_departure_utc": "2026-12-31T18:30:00Z",
                "scheduled_arrival_utc": "2026-12-31T18:30:00Z",
            },  # arrival must be strictly after departure
            {
                "callsign": "QTR1",
                "origin_icao": "OTHH",
                "destination_icao": "EGLL",
                "is_timeless": False,
                "scheduled_departure_utc": "2026-12-31T19:30:00Z",
                "scheduled_arrival_utc": "2026-12-31T18:30:00Z",
            },  # arrival before departure
            {
                "callsign": "QTR1",
                "origin_icao": "OTHH",
                "destination_icao": "EGLL",
                "crew": [{"pilot_if_user_id": f"p{i}", "role": 0} for i in range(4)],
            },  # more than 3 crew
            {
                "callsign": "QTR1",
                "origin_icao": "OTHH",
                "destination_icao": "EGLL",
                "crew": [{"pilot_if_user_id": "p1", "role": 5}],
            },  # invalid role
            {
                "callsign": "QTR1",
                "origin_icao": "OTHH",
                "destination_icao": "EGLL",
                "crew": [
                    {"pilot_if_user_id": "p1", "role": 0},
                    {"pilot_if_user_id": "p1", "role": 1},
                ],
            },  # repeated pilot
            {
                "legs": [
                    {
                        "callsign": "QTR2",
                        "origin_icao": "OTHH",
                        "destination_icao": "OMDB",
                        "is_timeless": False,
                    }
                ]
            },  # timed leg in legs form without times
            {
                "callsign": "QTR1",
                "origin_icao": "OTHH",
                "destination_icao": "EGLL",
                "is_timeless": True,
                "scheduled_departure_utc": "2026-12-31T18:30:00Z",
                "scheduled_arrival_utc": "2026-12-31T23:45:00Z",
            },  # times given for a leg that stays timeless
            {
                "legs": [
                    {
                        "callsign": "QTR2",
                        "origin_icao": "OTHH",
                        "destination_icao": "OMDB",
                        "is_timeless": True,
                        "scheduled_departure_utc": "2026-12-31T18:30:00Z",
                        "scheduled_arrival_utc": "2026-12-31T23:45:00Z",
                    }
                ]
            },  # times given for a legs-form leg that stays timeless
        ],
    )
    async def test_create_validation_errors(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
        payload: dict[str, Any],
    ) -> None:
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider()
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider

        resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APB/schedules",
            headers=self.WRITE_HEADERS,
            json=payload,
        )
        assert resp.status_code == 422
        assert resp.json()["success"] is False
        assert provider.create_calls == []

    async def test_reorder_failure_rolls_back_created_schedule(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider(
            org_schedules=[
                {
                    "id": "s-open",
                    "aircraftId": AC_APB_ID,
                    "callsign": "QRV002",
                    "status": 1,
                    "sequence": 0,
                    "crew": [],
                }
            ],
            fail_reorder=True,
        )
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider

        resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APB/schedules",
            headers=self.WRITE_HEADERS,
            json={
                "callsign": "QTR8102",
                "origin_icao": "OTHH",
                "destination_icao": "EBLG",
                "move_to_top": True,
                "crew": [{"pilot_if_user_id": "pilot-captain", "role": 0}],
            },
        )
        assert resp.status_code == 502
        assert provider.create_calls[0]["callsign"] == "QTR8102"
        # The freshly created schedule was deleted again; no orphan remains.
        assert provider.delete_calls == ["sched-new-001"]
        assert [s["id"] for s in provider.org_schedules] == ["s-open"]
        # Crew is never assigned when the reorder fails.
        assert provider.assign_calls == []

    async def test_crew_failure_rolls_back_created_schedule(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider(fail_assign_pilots={"pilot-fo"})
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider

        resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APB/schedules",
            headers=self.WRITE_HEADERS,
            json={
                "callsign": "QTR8102",
                "origin_icao": "OTHH",
                "destination_icao": "EBLG",
                "crew": [
                    {"pilot_if_user_id": "pilot-captain", "role": 0},
                    {"pilot_if_user_id": "pilot-fo", "role": 1},
                ],
            },
        )
        assert resp.status_code == 502
        assert provider.assign_calls == [
            ("sched-new-001", "pilot-captain", 0),
            ("sched-new-001", "pilot-fo", 1),
        ]
        assert provider.delete_calls == ["sched-new-001"]
        assert [s["id"] for s in provider.org_schedules] == []

    async def test_several_legs_created_in_order(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider()
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider
        _seed_caches(test_app)

        resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APB/schedules",
            headers=self.WRITE_HEADERS,
            json={
                "legs": [
                    {"callsign": "QTR201", "origin_icao": "OTHH", "destination_icao": "OMDB"},
                    {"callsign": "QTR202", "origin_icao": "OMDB", "destination_icao": "OTHH"},
                    {
                        "callsign": "QTR203",
                        "origin_icao": "OTHH",
                        "destination_icao": "EGLL",
                        "flight_type": 3,
                    },
                ]
            },
        )
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["aircraft_id"] == AC_APB_ID
        assert data["registration"] == "A7-APB"
        assert data["created_count"] == 3
        assert data["failed_count"] == 0
        assert [leg["status"] for leg in data["legs"]] == ["created", "created", "created"]
        assert [leg["schedule_id"] for leg in data["legs"]] == [
            "sched-new-001",
            "sched-new-002",
            "sched-new-003",
        ]
        assert [leg["callsign"] for leg in data["legs"]] == ["QTR201", "QTR202", "QTR203"]
        assert data["legs"][2]["flight_type"] == 3
        assert [c["callsign"] for c in provider.create_calls] == [
            "QTR201",
            "QTR202",
            "QTR203",
        ]
        assert [s["id"] for s in provider.org_schedules] == [
            "sched-new-001",
            "sched-new-002",
            "sched-new-003",
        ]
        assert provider.move_calls == []
        assert _caches_dropped(test_app)

    async def test_several_legs_stop_at_first_failure_and_keep_earlier_legs(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider(fail_create_callsigns={"QTR202"})
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider
        _seed_caches(test_app)

        resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APB/schedules",
            headers=self.WRITE_HEADERS,
            json={
                "legs": [
                    {"callsign": "QTR201", "origin_icao": "OTHH", "destination_icao": "OMDB"},
                    {"callsign": "QTR202", "origin_icao": "OMDB", "destination_icao": "OTHH"},
                    {"callsign": "QTR203", "origin_icao": "OTHH", "destination_icao": "EGLL"},
                ]
            },
        )
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["created_count"] == 1
        assert data["failed_count"] == 1
        assert len(data["legs"]) == 2
        assert data["legs"][0]["status"] == "created"
        assert data["legs"][0]["schedule_id"] == "sched-new-001"
        assert data["legs"][1]["status"] == "failed"
        assert data["legs"][1]["schedule_id"] is None
        assert "Infinite Flight" in data["legs"][1]["detail"]
        # The third leg was never attempted.
        assert [c["callsign"] for c in provider.create_calls] == ["QTR201", "QTR202"]
        # The earlier leg is kept; nothing was rolled back.
        assert provider.delete_calls == []
        assert [s["id"] for s in provider.org_schedules] == ["sched-new-001"]
        assert _caches_dropped(test_app)

    async def test_several_legs_rollback_legs_that_cannot_be_completed(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        """A failed batch reorder rolls back the legs it could not place; complete legs stay.

        All legs are created first (one batch), so the plain leg QTR202 is
        created and complete even though QTR201's move_to_top failed; QTR201
        is deleted again.
        """
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider(
            org_schedules=[
                {
                    "id": "s-open",
                    "aircraftId": AC_APB_ID,
                    "callsign": "QRV002",
                    "status": 1,
                    "sequence": 0,
                    "crew": [],
                }
            ],
            fail_reorder=True,
        )
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider

        resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APB/schedules",
            headers=self.WRITE_HEADERS,
            json={
                "legs": [
                    {
                        "callsign": "QTR201",
                        "origin_icao": "OTHH",
                        "destination_icao": "OMDB",
                        "move_to_top": True,
                    },
                    {"callsign": "QTR202", "origin_icao": "OMDB", "destination_icao": "OTHH"},
                ]
            },
        )
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["created_count"] == 1
        assert data["failed_count"] == 1
        assert data["legs"][0]["status"] == "failed"
        assert "move" in data["legs"][0]["detail"].lower()
        assert data["legs"][1]["status"] == "created"
        assert data["legs"][1]["schedule_id"] == "sched-new-002"
        # Every leg was created first; only the unplaceable one is deleted again.
        assert [c["callsign"] for c in provider.create_calls] == ["QTR201", "QTR202"]
        assert provider.delete_calls == ["sched-new-001"]
        assert [s["id"] for s in provider.org_schedules] == ["s-open", "sched-new-002"]

    async def test_several_move_to_top_legs_keep_their_order_below_the_assigned_block(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        """One batch reorder keeps uncrewed [A, B] below the assigned block as A, B (#review 1)."""
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider(
            org_schedules=[
                {
                    "id": "s-crewed",
                    "aircraftId": AC_APB_ID,
                    "callsign": "QRV001",
                    "status": 1,
                    "sequence": 0,
                    "crew": [{"userId": "u-captain"}],
                },
                {
                    "id": "s-open",
                    "aircraftId": AC_APB_ID,
                    "callsign": "QRV002",
                    "status": 1,
                    "sequence": 1,
                    "crew": [],
                },
            ]
        )
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider

        resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APB/schedules",
            headers=self.WRITE_HEADERS,
            json={
                "legs": [
                    {
                        "callsign": "QTR201",
                        "origin_icao": "OTHH",
                        "destination_icao": "OMDB",
                        "move_to_top": True,
                    },
                    {
                        "callsign": "QTR202",
                        "origin_icao": "OMDB",
                        "destination_icao": "OTHH",
                        "move_to_top": True,
                    },
                ]
            },
        )
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["created_count"] == 2
        assert [leg["status"] for leg in data["legs"]] == ["created", "created"]
        assert [leg["moved"] for leg in data["legs"]] == [True, True]
        # One reorder call moves A below the assigned block, then B directly
        # after A, so the queue reads s-crewed, A, B, s-open.
        assert provider.move_calls == [
            (AC_APB_ID, "sched-new-001", "s-crewed"),
            (AC_APB_ID, "sched-new-002", "sched-new-001"),
        ]
        assert [s["id"] for s in provider.org_schedules] == [
            "s-crewed",
            "sched-new-001",
            "sched-new-002",
            "s-open",
        ]
        assert provider.assign_calls == []
        assert provider.delete_calls == []

    async def test_crew_failure_rolls_back_incomplete_legs_and_keeps_completed_ones(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        """A crew failure rolls back that leg and the not-yet-crewed ones after it."""
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider(fail_assign_pilots={"pilot-b"})
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider

        resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APB/schedules",
            headers=self.WRITE_HEADERS,
            json={
                "legs": [
                    {
                        "callsign": "QTR201",
                        "origin_icao": "OTHH",
                        "destination_icao": "OMDB",
                        "crew": [{"pilot_if_user_id": "pilot-a", "role": 0}],
                    },
                    {
                        "callsign": "QTR202",
                        "origin_icao": "OMDB",
                        "destination_icao": "OTHH",
                        "crew": [{"pilot_if_user_id": "pilot-b", "role": 0}],
                    },
                    {
                        "callsign": "QTR203",
                        "origin_icao": "OTHH",
                        "destination_icao": "EGLL",
                        "crew": [{"pilot_if_user_id": "pilot-c", "role": 0}],
                    },
                ]
            },
        )
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert [leg["status"] for leg in data["legs"]] == ["created", "failed", "failed"]
        assert data["legs"][0]["schedule_id"] == "sched-new-001"
        assert data["legs"][1]["schedule_id"] is None
        assert "Infinite Flight" in data["legs"][1]["detail"]
        assert data["legs"][2]["schedule_id"] is None
        assert "rolled back" in data["legs"][2]["detail"].lower()
        # All legs were created; the completed first leg is kept, the rest deleted.
        assert [c["callsign"] for c in provider.create_calls] == [
            "QTR201",
            "QTR202",
            "QTR203",
        ]
        assert provider.assign_calls == [
            ("sched-new-001", "pilot-a", 0),
            ("sched-new-002", "pilot-b", 0),
        ]
        assert provider.delete_calls == ["sched-new-002", "sched-new-003"]
        assert [s["id"] for s in provider.org_schedules] == ["sched-new-001"]

    async def test_create_reports_flight_type_zero(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        """flight_type 0 (IF 'None') is forwarded and reported, not turned into 1 (#review 7)."""
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider()
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider

        resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APB/schedules",
            headers=self.WRITE_HEADERS,
            json={
                "callsign": "QTR101",
                "origin_icao": "OTHH",
                "destination_icao": "EGLL",
                "flight_type": 0,
            },
        )
        assert resp.status_code == 200
        assert resp.json()["data"]["flight_type"] == 0
        assert provider.create_calls[0]["flight_type"] == 0

    async def test_rollback_delete_refusal_logs_an_orphan(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
        caplog: Any,
    ) -> None:
        """When the rollback delete is refused, the orphaned leg is logged (#review 6)."""
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider(fail_assign_pilots={"pilot-fo"}, delete_result=False)
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider

        with caplog.at_level(logging.ERROR, logger="oryxgate.api.fleet"):
            resp = await async_client.post(
                "/api/v1/fleet/aircraft/A7-APB/schedules",
                headers=self.WRITE_HEADERS,
                json={
                    "callsign": "QTR8102",
                    "origin_icao": "OTHH",
                    "destination_icao": "EBLG",
                    "crew": [
                        {"pilot_if_user_id": "pilot-captain", "role": 0},
                        {"pilot_if_user_id": "pilot-fo", "role": 1},
                    ],
                },
            )
        assert resp.status_code == 502
        assert provider.delete_calls == ["sched-new-001"]
        orphan_logs = [
            record for record in caplog.records if "orphan" in record.getMessage().lower()
        ]
        assert orphan_logs, "expected an orphan log record for the refused rollback"
        assert any("sched-new-001" in record.getMessage() for record in orphan_logs)


class TestUpdateAndDeleteScheduleEndpoints:
    """E2E tests for PUT/DELETE /api/v1/fleet/schedules/{schedule_id} (#102, #107)."""

    WRITE_HEADERS = {"Authorization": "Bearer gw_test_token_alpha"}
    ADMIN_HEADERS = {"Authorization": "Bearer admin_test_token_master"}

    @staticmethod
    def _open_leg(**overrides: Any) -> dict[str, Any]:
        record: dict[str, Any] = {
            "id": "sched-1",
            "aircraftId": AC_APB_ID,
            "callsign": "QTR8102",
            "originIcao": "OTHH",
            "destinationIcao": "EBLG",
            "flightType": 3,
            "isTimeless": True,
            "status": 1,
            "sequence": 2,
            "crew": [],
        }
        record.update(overrides)
        return record

    async def test_update_and_delete_require_auth_and_write_scope(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.core.security import CallerContext, get_current_token

        r1 = await async_client.put("/api/v1/fleet/schedules/sched-1", json={})
        assert r1.status_code == 401
        r2 = await async_client.delete("/api/v1/fleet/schedules/sched-1")
        assert r2.status_code == 401

        test_app.dependency_overrides[get_current_token] = lambda: CallerContext(
            token="readonly_token", scopes={"read"}
        )
        headers = {"Authorization": "Bearer readonly_token"}
        r3 = await async_client.put("/api/v1/fleet/schedules/sched-1", headers=headers, json={})
        assert r3.status_code == 403
        r4 = await async_client.delete("/api/v1/fleet/schedules/sched-1", headers=headers)
        assert r4.status_code == 403

    async def test_update_open_leg_times_and_callsign(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider(org_schedules=[self._open_leg()])
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider
        _seed_caches(test_app)

        resp = await async_client.put(
            "/api/v1/fleet/schedules/sched-1",
            headers=self.WRITE_HEADERS,
            json={
                "callsign": "QTR8103",
                "origin_icao": "OTHH",
                "destination_icao": "EBLG",
                "flight_type": 3,
                "is_timeless": False,
                "scheduled_departure_utc": "2026-12-31T18:30:00Z",
                "scheduled_arrival_utc": "2026-12-31T23:45:00Z",
                "briefing": "Updated dispatch briefing.",
            },
        )
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["schedule_id"] == "sched-1"
        assert data["aircraft_id"] == AC_APB_ID
        assert data["callsign"] == "QTR8103"
        assert data["origin_icao"] == "OTHH"
        assert data["destination_icao"] == "EBLG"
        assert data["flight_type"] == 3
        assert data["is_timeless"] is False
        assert data["scheduled_departure_utc"] == "2026-12-31T18:30:00Z"
        assert data["scheduled_arrival_utc"] == "2026-12-31T23:45:00Z"
        assert data["status"] == "Scheduled"
        assert provider.update_calls == [
            {
                "callsign": "QTR8103",
                "origin_icao": "OTHH",
                "destination_icao": "EBLG",
                "flight_type": 3,
                "is_timeless": False,
                "briefing": "Updated dispatch briefing.",
                "scheduled_departure_utc": datetime(2026, 12, 31, 18, 30, tzinfo=UTC),
                "scheduled_arrival_utc": datetime(2026, 12, 31, 23, 45, tzinfo=UTC),
                "flight_plan": None,
            }
        ]
        assert _caches_dropped(test_app)

    async def test_update_to_timeless_returns_null_times(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider(
            org_schedules=[
                self._open_leg(
                    isTimeless=False,
                    scheduledDepartureUtc="2026-12-31T18:30:00Z",
                    scheduledArrivalUtc="2026-12-31T23:45:00Z",
                )
            ]
        )
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider

        resp = await async_client.put(
            "/api/v1/fleet/schedules/sched-1",
            headers=self.WRITE_HEADERS,
            json={
                "callsign": "QTR8103",
                "origin_icao": "OTHH",
                "destination_icao": "EBLG",
                "flight_type": 3,
                "is_timeless": True,
            },
        )
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["is_timeless"] is True
        # Infinite Flight answers 0001-01-01T00:00:00Z for timeless legs; we return null.
        assert data["scheduled_departure_utc"] is None
        assert data["scheduled_arrival_utc"] is None

    async def test_update_refusals(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider(
            org_schedules=[
                self._open_leg(),  # open leg: sched-1
                self._open_leg(id="sched-crewed", crew=[{"userId": "u-captain"}]),
                self._open_leg(id="sched-flying", status=6),
            ]
        )
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider

        body = {
            "callsign": "QTR8103",
            "origin_icao": "OTHH",
            "destination_icao": "EBLG",
            "flight_type": 3,
        }

        missing = await async_client.put(
            "/api/v1/fleet/schedules/missing", headers=self.WRITE_HEADERS, json=body
        )
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "NOT_FOUND"

        crewed = await async_client.put(
            "/api/v1/fleet/schedules/sched-crewed", headers=self.WRITE_HEADERS, json=body
        )
        assert crewed.status_code == 409
        assert "crew" in crewed.json()["error"]["message"]

        flying = await async_client.put(
            "/api/v1/fleet/schedules/sched-flying", headers=self.WRITE_HEADERS, json=body
        )
        assert flying.status_code == 409

        invalid = await async_client.put(
            "/api/v1/fleet/schedules/sched-1",
            headers=self.WRITE_HEADERS,
            json={
                "callsign": "QTR8103",
                "origin_icao": "OTHH",
                "destination_icao": "EBLG",
                "flight_type": 3,
                "is_timeless": False,
            },
        )
        assert invalid.status_code == 422
        assert provider.update_calls == []

    async def test_delete_open_leg(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider(org_schedules=[self._open_leg()])
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider
        _seed_caches(test_app)

        resp = await async_client.delete(
            "/api/v1/fleet/schedules/sched-1", headers=self.WRITE_HEADERS
        )
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data == {
            "schedule_id": "sched-1",
            "aircraft_id": AC_APB_ID,
            "deleted": True,
        }
        assert provider.delete_calls == ["sched-1"]
        assert provider.org_schedules == []
        assert _caches_dropped(test_app)

    async def test_delete_refusals(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider(
            org_schedules=[
                self._open_leg(id="sched-crewed", crew=[{"userId": "u-captain", "role": 0}]),
                self._open_leg(id="sched-flying", status=6),
            ]
        )
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider

        missing = await async_client.delete(
            "/api/v1/fleet/schedules/missing", headers=self.WRITE_HEADERS
        )
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "NOT_FOUND"

        crewed = await async_client.delete(
            "/api/v1/fleet/schedules/sched-crewed", headers=self.WRITE_HEADERS
        )
        assert crewed.status_code == 409
        assert "crew" in crewed.json()["error"]["message"]

        flying = await async_client.delete(
            "/api/v1/fleet/schedules/sched-flying", headers=self.WRITE_HEADERS
        )
        assert flying.status_code == 409
        assert "in flight" in flying.json()["error"]["message"]

        # A write-only caller cannot force.
        forced_readonly = await async_client.delete(
            "/api/v1/fleet/schedules/sched-crewed?force=true",
            headers=self.WRITE_HEADERS,
        )
        assert forced_readonly.status_code == 403
        assert forced_readonly.json()["error"]["code"] == "FORBIDDEN"

        # An admin can force a crewed leg.
        forced_admin = await async_client.delete(
            "/api/v1/fleet/schedules/sched-crewed?force=true", headers=self.ADMIN_HEADERS
        )
        assert forced_admin.status_code == 200
        assert forced_admin.json()["data"]["deleted"] is True
        assert provider.delete_calls == ["sched-crewed"]

    async def test_delete_upstream_refusal_returns_502(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider(org_schedules=[self._open_leg()], delete_result=False)
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider

        resp = await async_client.delete(
            "/api/v1/fleet/schedules/sched-1", headers=self.WRITE_HEADERS
        )
        assert resp.status_code == 502
        assert resp.json()["success"] is False

    async def test_update_rereads_the_leg_under_the_aircraft_lock(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        """A leg claimed between the read and the write is seen on the re-read (#review 2)."""
        from app.api.v1.fleet import get_fleet_claim_provider

        def claim_the_leg(provider: FakeScheduleWriteProvider) -> None:
            for sched in provider.org_schedules:
                if sched["id"] == "sched-1":
                    sched["crew"] = [{"userId": "someone-else", "role": 0}]

        provider = FakeScheduleWriteProvider(
            org_schedules=[self._open_leg()],
            on_list_call=claim_the_leg,
            on_list_call_at=1,
        )
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider

        resp = await async_client.put(
            "/api/v1/fleet/schedules/sched-1",
            headers=self.WRITE_HEADERS,
            json={
                "callsign": "QTR8103",
                "origin_icao": "OTHH",
                "destination_icao": "EBLG",
            },
        )
        assert resp.status_code == 409
        assert "crew" in resp.json()["error"]["message"]
        assert provider.list_calls == 2  # read to find the aircraft, re-read under the lock
        assert provider.update_calls == []

    async def test_delete_rereads_the_leg_under_the_aircraft_lock(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        """A leg claimed between the read and the delete is refused (#review 2)."""
        from app.api.v1.fleet import get_fleet_claim_provider

        def claim_the_leg(provider: FakeScheduleWriteProvider) -> None:
            for sched in provider.org_schedules:
                if sched["id"] == "sched-1":
                    sched["crew"] = [{"userId": "someone-else", "role": 0}]

        provider = FakeScheduleWriteProvider(
            org_schedules=[self._open_leg()],
            on_list_call=claim_the_leg,
            on_list_call_at=1,
        )
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider

        resp = await async_client.delete(
            "/api/v1/fleet/schedules/sched-1", headers=self.WRITE_HEADERS
        )
        assert resp.status_code == 409
        assert provider.list_calls == 2
        assert provider.delete_calls == []

    async def test_update_refuses_times_while_the_leg_stays_timeless(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        """Times sent for a leg that stays timeless are a 422, not dropped (#review 3)."""
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider(org_schedules=[self._open_leg()])
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider
        base = {
            "callsign": "QTR8103",
            "origin_icao": "OTHH",
            "destination_icao": "EBLG",
        }
        times = {
            "scheduled_departure_utc": "2026-12-31T18:30:00Z",
            "scheduled_arrival_utc": "2026-12-31T23:45:00Z",
        }

        # is_timeless omitted: the leg keeps its timeless flag, so times conflict.
        resp = await async_client.put(
            "/api/v1/fleet/schedules/sched-1",
            headers=self.WRITE_HEADERS,
            json={**base, **times},
        )
        assert resp.status_code == 422

        # is_timeless explicitly true with times is the same conflict.
        resp_explicit = await async_client.put(
            "/api/v1/fleet/schedules/sched-1",
            headers=self.WRITE_HEADERS,
            json={**base, **times, "is_timeless": True},
        )
        assert resp_explicit.status_code == 422
        assert provider.update_calls == []

    async def test_update_validates_the_merged_times(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        """Times merged from the request and the existing leg are validated (#review 4)."""
        from app.api.v1.fleet import get_fleet_claim_provider

        timed_leg = self._open_leg(
            isTimeless=False,
            scheduledDepartureUtc="2026-12-31T18:30:00Z",
            scheduledArrivalUtc="2026-12-31T23:45:00Z",
        )
        base = {
            "callsign": "QTR8103",
            "origin_icao": "OTHH",
            "destination_icao": "EBLG",
        }

        provider = FakeScheduleWriteProvider(org_schedules=[timed_leg])
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider

        # Departure after the leg's inherited arrival: invalid merged pair.
        resp = await async_client.put(
            "/api/v1/fleet/schedules/sched-1",
            headers=self.WRITE_HEADERS,
            json={**base, "scheduled_departure_utc": "2027-01-01T00:00:00Z"},
        )
        assert resp.status_code == 422
        assert "after" in resp.json()["error"]["message"]
        assert provider.update_calls == []

        # Departure before the inherited arrival: valid; arrival is inherited.
        resp_ok = await async_client.put(
            "/api/v1/fleet/schedules/sched-1",
            headers=self.WRITE_HEADERS,
            json={**base, "scheduled_departure_utc": "2026-12-31T16:00:00Z"},
        )
        assert resp_ok.status_code == 200
        assert provider.update_calls[0]["scheduled_departure_utc"] == datetime(
            2026, 12, 31, 16, 0, tzinfo=UTC
        )
        assert provider.update_calls[0]["scheduled_arrival_utc"] == datetime(
            2026, 12, 31, 23, 45, tzinfo=UTC
        )

    async def test_delete_and_update_refuse_taxiing_legs_without_force(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        """TaxiingToRunway / TaxiingToParking legs are treated as in flight (#review 5)."""
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider(
            org_schedules=[
                self._open_leg(id="sched-to-runway", status=4),
                self._open_leg(id="sched-to-parking", status=10),
            ]
        )
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider
        update_body = {
            "callsign": "QTR8103",
            "origin_icao": "OTHH",
            "destination_icao": "EBLG",
        }

        update_resp = await async_client.put(
            "/api/v1/fleet/schedules/sched-to-runway",
            headers=self.WRITE_HEADERS,
            json=update_body,
        )
        assert update_resp.status_code == 409
        assert "in flight" in update_resp.json()["error"]["message"]
        assert provider.update_calls == []

        runway_resp = await async_client.delete(
            "/api/v1/fleet/schedules/sched-to-runway", headers=self.WRITE_HEADERS
        )
        assert runway_resp.status_code == 409

        parking_resp = await async_client.delete(
            "/api/v1/fleet/schedules/sched-to-parking", headers=self.WRITE_HEADERS
        )
        assert parking_resp.status_code == 409
        assert provider.delete_calls == []

        forced = await async_client.delete(
            "/api/v1/fleet/schedules/sched-to-runway?force=true",
            headers=self.ADMIN_HEADERS,
        )
        assert forced.status_code == 200
        assert provider.delete_calls == ["sched-to-runway"]

    async def test_update_keeps_flight_type_zero(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        """An omitted flight_type keeps the leg's 0 instead of turning it into 1 (#review 7)."""
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider(org_schedules=[self._open_leg(flightType=0)])
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider

        resp = await async_client.put(
            "/api/v1/fleet/schedules/sched-1",
            headers=self.WRITE_HEADERS,
            json={
                "callsign": "QTR8103",
                "origin_icao": "OTHH",
                "destination_icao": "EBLG",
            },
        )
        assert resp.status_code == 200
        assert provider.update_calls[0]["flight_type"] == 0
        assert resp.json()["data"]["flight_type"] == 0

    async def test_update_resends_the_existing_flight_plan(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        """PUT resends the leg's stored flightPlan (JSON string parsed) so IF keeps it (#review 8)."""
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider(
            org_schedules=[
                self._open_leg(
                    flightPlan='{"flightPlanItems": [{"name": "OTHH", "identifier": "OTHH"}]}'
                )
            ]
        )
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider

        resp = await async_client.put(
            "/api/v1/fleet/schedules/sched-1",
            headers=self.WRITE_HEADERS,
            json={
                "callsign": "QTR8103",
                "origin_icao": "OTHH",
                "destination_icao": "EBLG",
            },
        )
        assert resp.status_code == 200
        assert provider.update_calls[0]["flight_plan"] == {
            "flightPlanItems": [{"name": "OTHH", "identifier": "OTHH"}]
        }

    async def test_update_flight_plan_plain_text_and_absent(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        """A plain-text flightPlan is resent as-is; an absent one is not sent (#review 8)."""
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider(
            org_schedules=[
                self._open_leg(id="sched-plain", flightPlan="OTHH DCT EGLL"),
                self._open_leg(id="sched-none"),
            ]
        )
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider
        body = {
            "callsign": "QTR8103",
            "origin_icao": "OTHH",
            "destination_icao": "EBLG",
        }

        resp_plain = await async_client.put(
            "/api/v1/fleet/schedules/sched-plain",
            headers=self.WRITE_HEADERS,
            json=body,
        )
        assert resp_plain.status_code == 200
        assert provider.update_calls[0]["flight_plan"] == "OTHH DCT EGLL"

        resp_none = await async_client.put(
            "/api/v1/fleet/schedules/sched-none",
            headers=self.WRITE_HEADERS,
            json=body,
        )
        assert resp_none.status_code == 200
        assert provider.update_calls[1]["flight_plan"] is None


class TestAircraftMutationLocking:
    """Claim and takeover serialize with schedule update/delete on the per-aircraft lock (#review 2)."""

    async def test_claim_waits_for_the_per_aircraft_lock(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider()
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        lock = get_reorder_lock_of(test_app, AC_APB_ID)
        async with lock:
            task = asyncio.create_task(
                async_client.post(
                    "/api/v1/fleet/aircraft/A7-APB/claim",
                    headers=headers,
                    json={
                        "pilot_if_user_id": "pilot-new",
                        "callsign": "QRV777",
                        "origin_icao": "OTHH",
                        "destination_icao": "OMDB",
                    },
                )
            )
            await asyncio.sleep(0.2)
            # The claim cannot finish while another mutation holds the lock.
            assert not task.done()

        response = await task
        assert response.status_code == 200
        assert response.json()["data"]["status"] == "CLAIMED"
        assert provider.assign_calls == [("sched-new-001", "pilot-new", 0)]

    async def test_takeover_waits_for_the_per_aircraft_lock(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_claim_provider

        aircraft = LiveAircraftState(
            aircraft_id="ac-1",
            registration="A7-APA",
            state=AircraftState.STOPPED,
            is_on_ground=False,
            is_stopped=True,
            pilot=PilotMetadata(user_id="old"),
            active_schedule=ScheduleMetadata(
                id="sched-1",
                callsign="QRV1",
                status="InFlight",
                crew=[PilotMetadata(user_id="old")],
            ),
        )
        calls: list[tuple[str, str]] = []

        class Provider(FakeScheduleWriteProvider):
            def __init__(self) -> None:
                super().__init__(aircraft=aircraft)

            async def get_schedule_crew(self, aircraft_id: str, schedule_id: str) -> set[str]:
                return {"old"}

            async def remove_crew(self, schedule_id: str, pilot_if_user_id: str) -> None:
                calls.append(("remove", pilot_if_user_id))

            async def assign_crew(
                self, schedule_id: str, pilot_if_user_id: str, *, role: int = 0
            ) -> None:
                calls.append(("assign", pilot_if_user_id))

        provider = Provider()
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        lock = get_reorder_lock_of(test_app, "ac-1")
        async with lock:
            task = asyncio.create_task(
                async_client.post(
                    "/api/v1/fleet/aircraft/A7-APA/takeover",
                    headers=headers,
                    json={"pilot_if_user_id": "new"},
                )
            )
            await asyncio.sleep(0.2)
            assert not task.done()

        response = await task
        assert response.status_code == 200
        assert calls == [("remove", "old"), ("assign", "new")]


class TestClaimPassesThroughFlightTypeAndBriefing:
    """POST /claim forwards optional flight_type and briefing to schedule creation (#102)."""

    async def test_claim_adhoc_create_forwards_flight_type_and_briefing(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_claim_provider

        provider = FakeScheduleWriteProvider()
        test_app.dependency_overrides[get_fleet_claim_provider] = lambda: provider

        resp = await async_client.post(
            "/api/v1/fleet/aircraft/A7-APB/claim",
            headers={"Authorization": "Bearer gw_test_token_alpha"},
            json={
                "pilot_if_user_id": "pilot-new",
                "callsign": "QTR8102",
                "origin_icao": "OTHH",
                "destination_icao": "EBLG",
                "flight_type": 3,
                "briefing": "QRV CARGO DISPATCH",
            },
        )
        assert resp.status_code == 200
        assert resp.json()["data"]["status"] == "CLAIMED"
        assert provider.create_calls == [
            {
                "aircraft_id": AC_APB_ID,
                "callsign": "QTR8102",
                "origin_icao": "OTHH",
                "destination_icao": "EBLG",
                "flight_type": 3,
                "is_timeless": True,
                "briefing": "QRV CARGO DISPATCH",
                "scheduled_departure_utc": None,
                "scheduled_arrival_utc": None,
            }
        ]
        assert provider.assign_calls == [("sched-new-001", "pilot-new", 0)]


class TestFleetSchedulesTimesReadthrough:
    """GET schedule listings return is_timeless and scheduled times (#107)."""

    async def test_schedule_listing_returns_times_with_sentinel_as_null(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.fleet import get_fleet_schedules_provider

        class Provider:
            async def list_schedules(self) -> list[dict[str, Any]]:
                return [
                    {
                        "id": "sched-timeless",
                        "aircraftId": "ac-apb",
                        "callsign": "QTR201",
                        "originIcao": "OTHH",
                        "destinationIcao": "OMDB",
                        "status": 1,
                        "sequence": 1,
                        "crew": [],
                        "isTimeless": True,
                        "scheduledDepartureUtc": "0001-01-01T00:00:00Z",
                        "scheduledArrivalUtc": "0001-01-01T00:00:00Z",
                    },
                    {
                        "id": "sched-timed",
                        "aircraftId": "ac-apb",
                        "callsign": "QTR202",
                        "originIcao": "OMDB",
                        "destinationIcao": "OTHH",
                        "status": 1,
                        "sequence": 2,
                        "crew": [],
                        "isTimeless": False,
                        "scheduledDepartureUtc": "2026-12-31T18:30:00Z",
                        "scheduledArrivalUtc": "2026-12-31T23:45:00Z",
                    },
                    {
                        "id": "sched-legacy",
                        "aircraftId": "ac-apb",
                        "callsign": "QTR203",
                        "originIcao": "OTHH",
                        "destinationIcao": "EGLL",
                        "status": 1,
                        "sequence": 3,
                        "crew": [],
                    },
                ]

            async def list_roster(self) -> list[dict[str, Any]]:
                return [{"id": "ac-apb", "registration": "A7-APB"}]

        test_app.dependency_overrides[get_fleet_schedules_provider] = lambda: Provider()
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        resp = await async_client.get("/api/v1/fleet/schedules", headers=headers)
        assert resp.status_code == 200
        schedules = resp.json()["data"]["schedules"]
        assert [s["id"] for s in schedules] == [
            "sched-timeless",
            "sched-timed",
            "sched-legacy",
        ]
        assert schedules[0]["is_timeless"] is True
        assert schedules[0]["scheduled_departure_utc"] is None
        assert schedules[0]["scheduled_arrival_utc"] is None
        assert schedules[1]["is_timeless"] is False
        assert schedules[1]["scheduled_departure_utc"] == "2026-12-31T18:30:00Z"
        assert schedules[1]["scheduled_arrival_utc"] == "2026-12-31T23:45:00Z"
        # No isTimeless upstream: derived timeless when both times are absent.
        assert schedules[2]["is_timeless"] is True
        assert schedules[2]["scheduled_departure_utc"] is None

        aircraft_resp = await async_client.get(
            "/api/v1/fleet/aircraft/A7-APB/schedules", headers=headers
        )
        assert aircraft_resp.status_code == 200
        aircraft_schedules = aircraft_resp.json()["data"]["schedules"]
        assert aircraft_schedules[1]["scheduled_departure_utc"] == "2026-12-31T18:30:00Z"
