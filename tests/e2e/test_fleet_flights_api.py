"""E2E tests for the fleet flight log endpoints (GATE-12 / issue #108).

Covers `GET /api/v1/fleet/aircraft/{registration_or_id}/flights` and
`GET /api/v1/fleet/flights?since=` against docs/api-spec.md, with Infinite
Flight mocked deterministically (never the live API).
"""

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from app.api.v1.fleet_flights import get_aircraft_flights_provider
from app.core.exceptions import IFLiveRateLimitError

HEADERS = {"Authorization": "Bearer gw_test_token_alpha"}
SINCE = "2026-12-29T00:00:00Z"

ROSTER: list[dict[str, Any]] = [
    {"id": "ac-1", "registration": "A7-APA", "visibility": 1},
    {"id": "ac-2", "registration": "A7-APB", "visibility": 2},
    {"id": "ac-3", "registration": "A7-APC", "visibility": 1},
]


def _if_flight(
    flight_id: str,
    *,
    departure: str | None,
    arrival: str | None = "2026-12-30T11:51:00Z",
    callsign: str = "QTR101",
    origin: str | None = "OTHH",
    destination: str | None = "EGLL",
    status: int = 1,
) -> dict[str, Any]:
    return {
        "id": flight_id,
        "aircraftId": "ac-1",
        "organizationId": "org-1",
        "callsign": callsign,
        "originIcao": origin,
        "destinationIcao": destination,
        "actualDepartureUtc": departure,
        "actualArrivalUtc": arrival,
        "status": status,
        "flightTimeMinutes": 309,
        "airframeTimeMinutes": 18240,
        "crew": [
            {"userId": "u-1", "username": "Ayush"},
            {"userId": "u-2", "username": "LineCaptain"},
        ],
        "pilotFlightTimes": [
            {
                "userId": "u-1",
                "username": "Ayush",
                "flightTimeSeconds": 10800,
                "startSeconds": 0,
                "endSeconds": 10800,
            },
            {
                "userId": "u-2",
                "username": "LineCaptain",
                "flightTimeSeconds": 7740,
                "startSeconds": 10800,
                "endSeconds": 18540,
            },
        ],
    }


def _page(items: list[dict[str, Any]], *, total_pages: int = 1) -> dict[str, Any]:
    return {
        "items": items,
        "page": 1,
        "pageSize": 25,
        "totalCount": len(items),
        "totalPages": total_pages,
    }


LOG_PAGES: dict[tuple[str, int], dict[str, Any]] = {
    ("ac-1", 1): _page(
        [
            _if_flight("flt-new", departure="2026-12-30T06:42:00Z"),
            _if_flight("flt-old", departure="2026-12-20T06:42:00Z"),
        ]
    ),
    ("ac-2", 1): _page([]),
    ("ac-3", 1): _page([_if_flight("flt-edge", departure="2026-12-29T00:00:00Z")]),
}


class FakeFlightsProvider:
    """Deterministic stand-in for the IFLiveClient-backed flights provider."""

    def __init__(
        self,
        *,
        roster: list[dict[str, Any]] | None = None,
        pages: dict[tuple[str, int], dict[str, Any]] | None = None,
        rate_limit_aircraft: set[str] | None = None,
        fail_aircraft: set[str] | None = None,
    ) -> None:
        self.roster = roster if roster is not None else ROSTER
        self.pages = pages if pages is not None else LOG_PAGES
        self.rate_limit_aircraft = rate_limit_aircraft or set()
        self.fail_aircraft = fail_aircraft or set()
        self.roster_calls = 0
        self.flight_calls: list[tuple[str, int, int]] = []

    async def list_roster(self) -> list[dict[str, Any]]:
        self.roster_calls += 1
        return self.roster

    async def get_aircraft_flights(
        self, aircraft_id: str, *, page: int = 1, page_size: int = 100
    ) -> dict[str, Any]:
        self.flight_calls.append((aircraft_id, page, page_size))
        if aircraft_id in self.rate_limit_aircraft:
            raise IFLiveRateLimitError(
                "rate limited",
                status_code=429,
                error_code="RATE_LIMITED",
                retry_after=5.0,
            )
        if aircraft_id in self.fail_aircraft:
            raise RuntimeError("upstream exploded")
        page_data = self.pages.get((aircraft_id, page))
        if page_data is None:
            return _page([], total_pages=1)
        return dict(page_data)


class TestAircraftFlightLogEndpoint:
    """`GET /api/v1/fleet/aircraft/{registration_or_id}/flights`."""

    async def test_requires_authentication(self, async_client: AsyncClient) -> None:
        resp = await async_client.get("/api/v1/fleet/aircraft/A7-APA/flights")
        assert resp.status_code == 401
        body = resp.json()
        assert body["success"] is False
        assert body["error"]["code"] == "UNAUTHORIZED"

    async def test_returns_flight_log_with_route_times_and_crew(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        provider = FakeFlightsProvider()
        test_app.dependency_overrides[get_aircraft_flights_provider] = lambda: provider

        resp = await async_client.get("/api/v1/fleet/aircraft/a7apa/flights", headers=HEADERS)
        assert resp.status_code == 200
        body = resp.json()

        data = body["data"]
        assert data["aircraft_id"] == "ac-1"
        assert data["registration"] == "A7-APA"
        assert data["page"] == 1
        assert data["page_size"] == 25
        assert data["total_count"] == 2
        assert data["total_pages"] == 1
        assert data["count"] == 2
        assert data["fetched_at"] is not None

        flight = data["flights"][0]
        assert flight["flight_id"] == "flt-new"
        assert flight["registration"] == "A7-APA"
        assert flight["callsign"] == "QTR101"
        assert flight["origin_icao"] == "OTHH"
        assert flight["destination_icao"] == "EGLL"
        assert flight["actual_departure_utc"] == "2026-12-30T06:42:00Z"
        assert flight["actual_arrival_utc"] == "2026-12-30T11:51:00Z"
        assert flight["status"] == "Completed"
        assert flight["flight_time_minutes"] == 309
        assert [member["user_id"] for member in flight["crew"]] == ["u-1", "u-2"]
        assert [period["user_id"] for period in flight["pilot_flight_times"]] == ["u-1", "u-2"]
        assert flight["pilot_flight_times"][0]["flight_time_seconds"] == 10800

        assert provider.flight_calls == [("ac-1", 1, 25)]

    async def test_resolves_registration_case_insensitive_and_uuid(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        provider = FakeFlightsProvider()
        test_app.dependency_overrides[get_aircraft_flights_provider] = lambda: provider

        for identifier in ("A7-APA", "a7apa", "A7APA", "ac-1"):
            resp = await async_client.get(
                f"/api/v1/fleet/aircraft/{identifier}/flights", headers=HEADERS
            )
            assert resp.status_code == 200, identifier
            assert resp.json()["data"]["aircraft_id"] == "ac-1"

    async def test_unknown_aircraft_returns_404_envelope(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        provider = FakeFlightsProvider()
        test_app.dependency_overrides[get_aircraft_flights_provider] = lambda: provider

        resp = await async_client.get("/api/v1/fleet/aircraft/A7-ZZZ/flights", headers=HEADERS)
        assert resp.status_code == 404
        body = resp.json()
        assert body["success"] is False
        assert body["error"]["code"] == "NOT_FOUND"
        assert "A7-ZZZ" in body["error"]["message"]

    async def test_paging_params_are_validated(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        provider = FakeFlightsProvider()
        test_app.dependency_overrides[get_aircraft_flights_provider] = lambda: provider

        for query in ("page=0", "page=-1", "page_size=0", "page_size=101"):
            resp = await async_client.get(
                f"/api/v1/fleet/aircraft/A7-APA/flights?{query}", headers=HEADERS
            )
            assert resp.status_code == 422, query
            body = resp.json()
            assert body["success"] is False
            assert body["error"]["code"] == "VALIDATION_ERROR"

    async def test_serves_the_shared_cache_within_the_ttl_window(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        provider = FakeFlightsProvider()
        test_app.dependency_overrides[get_aircraft_flights_provider] = lambda: provider

        first = await async_client.get("/api/v1/fleet/aircraft/A7-APA/flights", headers=HEADERS)
        second = await async_client.get("/api/v1/fleet/aircraft/A7-APA/flights", headers=HEADERS)
        assert first.status_code == second.status_code == 200

        # One upstream fetch per (aircraft, page, page size); the second caller
        # is served from the shared in-memory cache.
        assert provider.flight_calls == [("ac-1", 1, 25)]
        assert first.json()["meta"]["cached"] is False
        assert second.json()["meta"]["cached"] is True

        entry = test_app.state.cache.peek_entry("fleet:flights:log:ac-1:p1:s25")
        assert entry is not None
        # Data rules: kept in memory only, 5 minutes minimum, 1 hour maximum.
        assert 300.0 <= entry.ttl <= 3600.0

    async def test_default_provider_wires_if_client_and_shared_cooldowns(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import app.api.v1.fleet_flights as fleet_flights_module

        mock_db = MagicMock()
        mock_db.connect = AsyncMock()
        mock_db.close = AsyncMock()
        monkeypatch.setattr(fleet_flights_module, "DatabaseManager", lambda _s: mock_db)
        monkeypatch.setattr(fleet_flights_module, "IFLiveTokensModel", lambda _db: MagicMock())

        token_manager_kwargs: dict[str, Any] = {}

        def _fake_token_manager(*_args: Any, **kwargs: Any) -> MagicMock:
            token_manager_kwargs.clear()
            token_manager_kwargs.update(kwargs)
            return MagicMock()

        monkeypatch.setattr(fleet_flights_module, "TokenManager", _fake_token_manager)

        mock_if = MagicMock()
        mock_if.__aenter__ = AsyncMock(return_value=mock_if)
        mock_if.__aexit__ = AsyncMock(return_value=None)
        mock_if.list_organization_aircraft = AsyncMock(return_value=list(ROSTER))
        mock_if.get_aircraft_flights = AsyncMock(
            return_value=_page([_if_flight("flt-new", departure="2026-12-30T06:42:00Z")])
        )
        monkeypatch.setattr(fleet_flights_module, "IFLiveClient", lambda *_args, **_kwargs: mock_if)

        test_app.dependency_overrides.pop(get_aircraft_flights_provider, None)
        resp = await async_client.get(
            "/api/v1/fleet/aircraft/A7-APA/flights?page=2&page_size=50", headers=HEADERS
        )
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["page"] == 2
        assert data["page_size"] == 50

        # Roster and flight log flow through IFLiveClient on the admin pool.
        assert mock_if.list_organization_aircraft.await_count == 1
        mock_if.get_aircraft_flights.assert_awaited_once_with("ac-1", page=2, page_size=50)

        # The flight log shares the app-wide per-admin cooldown budget with
        # live telemetry instead of keeping its own.
        assert token_manager_kwargs.get("cooldowns") is test_app.state.if_token_cooldowns


class TestFleetFlightsEndpoint:
    """`GET /api/v1/fleet/flights?since=`."""

    async def test_requires_authentication(self, async_client: AsyncClient) -> None:
        resp = await async_client.get(f"/api/v1/fleet/flights?since={SINCE}")
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "UNAUTHORIZED"

    async def test_since_is_required_and_validated(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        provider = FakeFlightsProvider()
        test_app.dependency_overrides[get_aircraft_flights_provider] = lambda: provider

        missing = await async_client.get("/api/v1/fleet/flights", headers=HEADERS)
        assert missing.status_code == 422
        assert missing.json()["error"]["code"] == "VALIDATION_ERROR"

        invalid = await async_client.get("/api/v1/fleet/flights?since=not-a-date", headers=HEADERS)
        assert invalid.status_code == 422
        assert invalid.json()["error"]["code"] == "VALIDATION_ERROR"

        # Naive timestamps are read as UTC.
        naive = await async_client.get(
            "/api/v1/fleet/flights?since=2026-12-29T00:00:00", headers=HEADERS
        )
        assert naive.status_code == 200

    async def test_returns_flights_since_grouped_per_aircraft(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        provider = FakeFlightsProvider()
        test_app.dependency_overrides[get_aircraft_flights_provider] = lambda: provider

        resp = await async_client.get(f"/api/v1/fleet/flights?since={SINCE}", headers=HEADERS)
        assert resp.status_code == 200
        body = resp.json()
        data = body["data"]

        assert data["since"] == "2026-12-29T00:00:00Z"
        assert data["complete"] is True
        assert data["count"] == 2
        assert data["missing_aircraft"] == []
        assert data["oldest_fetched_at"] is not None

        by_reg = {entry["registration"]: entry for entry in data["aircraft"]}
        # Every roster aircraft is reported, hangared ones included, in roster order.
        assert [entry["registration"] for entry in data["aircraft"]] == [
            "A7-APA",
            "A7-APB",
            "A7-APC",
        ]
        # Only flights that departed at or after `since` are returned.
        assert [f["flight_id"] for f in by_reg["A7-APA"]["flights"]] == ["flt-new"]
        # An aircraft with no flights in the window is still listed (count 0).
        assert by_reg["A7-APB"]["count"] == 0
        assert by_reg["A7-APB"]["flights"] == []
        # A flight departing exactly at `since` is included.
        assert by_reg["A7-APC"]["count"] == 1
        assert by_reg["A7-APC"]["flights"][0]["flight_id"] == "flt-edge"

        # Usually one request per aircraft (first page, upstream max size).
        assert provider.flight_calls == [
            ("ac-1", 1, 100),
            ("ac-2", 1, 100),
            ("ac-3", 1, 100),
        ]

    async def test_reports_missing_aircraft_with_complete_false(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        provider = FakeFlightsProvider(rate_limit_aircraft={"ac-2"})
        test_app.dependency_overrides[get_aircraft_flights_provider] = lambda: provider

        resp = await async_client.get(f"/api/v1/fleet/flights?since={SINCE}", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()["data"]

        assert data["complete"] is False
        assert [m["registration"] for m in data["missing_aircraft"]] == ["A7-APB", "A7-APC"]
        assert {m["reason"] for m in data["missing_aircraft"]} == {"rate_limited"}
        # What was read before the rate limit is still returned.
        assert [entry["registration"] for entry in data["aircraft"]] == ["A7-APA"]
        # The sweep stopped at the rate limit: ac-3 was never attempted.
        assert ("ac-3", 1, 100) not in provider.flight_calls

    async def test_upstream_error_on_one_aircraft_does_not_fail_the_response(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        provider = FakeFlightsProvider(fail_aircraft={"ac-3"})
        test_app.dependency_overrides[get_aircraft_flights_provider] = lambda: provider

        resp = await async_client.get(f"/api/v1/fleet/flights?since={SINCE}", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()["data"]

        assert data["complete"] is False
        assert [m["registration"] for m in data["missing_aircraft"]] == ["A7-APC"]
        assert data["missing_aircraft"][0]["reason"] == "upstream_error"
        assert [entry["registration"] for entry in data["aircraft"]] == ["A7-APA", "A7-APB"]

    async def test_two_callers_share_one_upstream_fetch_per_aircraft(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        provider = FakeFlightsProvider()
        test_app.dependency_overrides[get_aircraft_flights_provider] = lambda: provider

        first = await async_client.get(f"/api/v1/fleet/flights?since={SINCE}", headers=HEADERS)
        second = await async_client.get(f"/api/v1/fleet/flights?since={SINCE}", headers=HEADERS)
        assert first.status_code == second.status_code == 200

        # The roster and every aircraft's first page are fetched once for both
        # callers: one shared in-memory cache for the whole fleet sweep.
        assert provider.roster_calls == 1
        assert provider.flight_calls == [
            ("ac-1", 1, 100),
            ("ac-2", 1, 100),
            ("ac-3", 1, 100),
        ]

    async def test_future_since_returns_empty_but_complete_result(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        provider = FakeFlightsProvider()
        test_app.dependency_overrides[get_aircraft_flights_provider] = lambda: provider

        future = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        resp = await async_client.get(f"/api/v1/fleet/flights?since={future}", headers=HEADERS)
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["complete"] is True
        assert data["count"] == 0
        assert all(entry["count"] == 0 for entry in data["aircraft"])
