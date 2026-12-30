"""End-to-end tests for Pilot Lookup, Flight History & Identification routes (TASK-6.3)."""

from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI
from httpx import AsyncClient

from app.api.v1.fleet import get_fleet_fetcher
from app.core.security import CallerContext, get_current_token
from app.models.fleet import (
    AircraftState,
    AircraftTelemetry,
    LiveAircraftState,
    LiveFleetSnapshot,
    MultiplayerMetadata,
    PilotMetadata,
)


def _sample_pilot_row() -> dict[str, Any]:
    return {
        "id": 42,
        "callsign": "QRV101",
        "name": "Pilot Ahmed",
        "ifc": "https://community.infiniteflight.com/u/PilotAhmed",
        "ifuserid": "2d65f573-0ceb-4139-bf8c-4ae039367468",
        "discordid": "123456789012345678",
        "status": 1,
    }


class TestPilotEndpoints:
    """E2E tests for /api/v1/pilots/*."""

    async def test_pilot_endpoints_require_auth_and_write_scope(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        r1 = await async_client.get("/api/v1/pilots/QRV101")
        assert r1.status_code == 401

        r2 = await async_client.get("/api/v1/pilots/2d65f573-0ceb-4139-bf8c-4ae039367468/flights")
        assert r2.status_code == 401

        r3 = await async_client.post(
            "/api/v1/pilots/identify",
            json={"ifc_username": "PilotAhmed"},
        )
        assert r3.status_code == 401

        test_app.dependency_overrides[get_current_token] = lambda: CallerContext(
            token="readonly_token", scopes={"read"}
        )
        r4 = await async_client.post(
            "/api/v1/pilots/identify",
            headers={"Authorization": "Bearer readonly_token"},
            json={"ifc_username": "PilotAhmed"},
        )
        assert r4.status_code == 403
        assert r4.json()["error"]["code"] == "FORBIDDEN"

    async def test_get_pilot_by_identifier_and_404(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.pilots import get_pilot_provider

        row = _sample_pilot_row()

        class MockPilotProvider:
            async def find_pilot(self, identifier: str) -> dict[str, Any] | None:
                if identifier.strip().upper() in {
                    "42",
                    "QRV101",
                    row["discordid"],
                    row["ifuserid"].upper(),
                }:
                    return row
                return None

            async def identify_pilot(
                self,
                *,
                ifc_username: str | None,
                if_user_id: str | None,
                discord_id: str | None,
            ) -> tuple[dict[str, Any], str] | None:
                return None

            async def get_user_flights(self, if_user_id: str) -> list[dict[str, Any]]:
                return []

        async def mock_fleet_fetcher() -> LiveFleetSnapshot:
            return LiveFleetSnapshot.from_aircraft(
                [
                    LiveAircraftState(
                        aircraft_id="ac-apa",
                        registration="A7-APA",
                        state=AircraftState.IN_FLIGHT,
                        is_on_ground=False,
                        is_actively_flying=True,
                        telemetry=AircraftTelemetry(
                            latitude=25.2609,
                            longitude=51.5651,
                            altitude=38000.0,
                            ground_speed=472.5,
                            heading=135.0,
                        ),
                        multiplayer=MultiplayerMetadata(
                            is_in_multiplayer=True,
                            flight_id="flt-101",
                            callsign="QTR101",
                        ),
                        pilot=PilotMetadata(
                            user_id="2d65f573-0ceb-4139-bf8c-4ae039367468",
                            username="PilotAhmed",
                        ),
                    )
                ],
                generated_at=datetime(2026, 12, 9, 17, 0, 0, tzinfo=UTC),
            )

        test_app.dependency_overrides[get_pilot_provider] = lambda: MockPilotProvider()
        test_app.dependency_overrides[get_fleet_fetcher] = lambda: mock_fleet_fetcher
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        for ident in ("42", "QRV101", "123456789012345678", row["ifuserid"]):
            resp = await async_client.get(f"/api/v1/pilots/{ident}", headers=headers)
            assert resp.status_code == 200
            body = resp.json()
            assert body["success"] is True
            assert body["data"]["pilot_id"] == 42
            assert body["data"]["callsign"] == "QRV101"
            assert body["data"]["is_flying"] is True
            assert body["data"]["current_flight"]["flight_id"] == "flt-101"
            assert body["data"]["current_flight"]["registration"] == "A7-APA"

        r_missing = await async_client.get("/api/v1/pilots/QRV999", headers=headers)
        assert r_missing.status_code == 404
        assert r_missing.json()["error"]["code"] == "NOT_FOUND"

    async def test_get_pilot_flights_with_since_limit_and_cache(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.pilots import get_pilot_provider

        calls = 0

        class MockPilotProvider:
            async def find_pilot(self, identifier: str) -> dict[str, Any] | None:
                return None

            async def identify_pilot(
                self,
                *,
                ifc_username: str | None,
                if_user_id: str | None,
                discord_id: str | None,
            ) -> tuple[dict[str, Any], str] | None:
                return None

            async def get_user_flights(self, if_user_id: str) -> list[dict[str, Any]]:
                nonlocal calls
                calls += 1
                return [
                    {
                        "id": "flt-new",
                        "sessionId": "sess-1",
                        "callsign": "QTR101",
                        "aircraftId": "ac-1",
                        "originAirport": "OTHH",
                        "destinationAirport": "EGLL",
                        "created": "2026-12-09T15:10:00Z",
                        "isActive": True,
                        "hasTakenOff": True,
                        "takeoffTime": "2026-12-09T15:24:30Z",
                    },
                    {
                        "id": "flt-old",
                        "sessionId": "sess-1",
                        "callsign": "QTR100",
                        "aircraftId": "ac-1",
                        "originAirport": "EGLL",
                        "destinationAirport": "OTHH",
                        "created": "2026-12-08T10:00:00Z",
                        "isActive": False,
                        "hasTakenOff": True,
                        "takeoffTime": "2026-12-08T10:15:00Z",
                    },
                ]

        test_app.dependency_overrides[get_pilot_provider] = lambda: MockPilotProvider()
        headers = {"Authorization": "Bearer gw_test_token_alpha"}
        uid = "2d65f573-0ceb-4139-bf8c-4ae039367468"

        r1 = await async_client.get(
            f"/api/v1/pilots/{uid}/flights?since=2026-12-09T00:00:00Z&limit=5",
            headers=headers,
        )
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["data"]["count"] == 1
        assert b1["data"]["flights"][0]["flight_id"] == "flt-new"
        assert b1["data"]["flights"][0]["has_taken_off"] is True
        assert b1["meta"]["cached"] is False
        assert calls == 1

        r2 = await async_client.get(
            f"/api/v1/pilots/{uid}/flights?limit=1",
            headers=headers,
        )
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["data"]["count"] == 1
        assert b2["meta"]["cached"] is True
        assert calls == 1

    async def test_get_pilot_flights_passes_through_fuel_and_landing_stats(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        """fuel_used_kg and landing_stats flow through from IF v3 (#102)."""
        from app.api.v1.pilots import get_pilot_provider

        class MockPilotProvider:
            async def find_pilot(self, identifier: str) -> dict[str, Any] | None:
                return None

            async def identify_pilot(
                self,
                *,
                ifc_username: str | None,
                if_user_id: str | None,
                discord_id: str | None,
            ) -> tuple[dict[str, Any], str] | None:
                return None

            async def get_user_flights(self, if_user_id: str) -> list[dict[str, Any]]:
                return [
                    {
                        "id": "flt-landing",
                        "sessionId": "sess-1",
                        "callsign": "QTR101",
                        "aircraftId": "ac-1",
                        "originAirport": "OTHH",
                        "destinationAirport": "EGLL",
                        "created": "2026-12-09T15:10:00Z",
                        "isActive": False,
                        "hasTakenOff": True,
                        "takeoffTime": "2026-12-09T15:24:30Z",
                        "fuelUsedKg": 486.2,
                        "landingStats": [
                            {
                                "timestamp": "2026-12-09T18:05:12Z",
                                "maxGForce": 1.18,
                                "groundSpeed": 61.7,
                                "indicatedAirspeed": 119.5,
                                "latitude": -35.811,
                                "longitude": 148.645,
                                "centerlineDistance": 3.4,
                                "verticalSpeed": -3.0,
                                "distanceFrom1kftMarker": 120.5,
                                "groundRollDistance": 920.3,
                                "timeSinceLastLanding": 3600,
                            }
                        ],
                    },
                    {
                        # Legacy flight: no fuel/telemetry fields upstream.
                        "id": "flt-legacy",
                        "sessionId": "sess-1",
                        "callsign": "QTR100",
                        "aircraftId": "ac-1",
                        "originAirport": "EGLL",
                        "destinationAirport": "OTHH",
                        "created": "2026-12-08T10:00:00Z",
                        "isActive": False,
                        "hasTakenOff": True,
                        "takeoffTime": "2026-12-08T10:15:00Z",
                    },
                ]

        test_app.dependency_overrides[get_pilot_provider] = lambda: MockPilotProvider()
        headers = {"Authorization": "Bearer gw_test_token_alpha"}
        uid = "2d65f573-0ceb-4139-bf8c-4ae039367468"

        resp = await async_client.get(f"/api/v1/pilots/{uid}/flights", headers=headers)
        assert resp.status_code == 200
        flights = resp.json()["data"]["flights"]

        assert flights[0]["fuel_used_kg"] == 486.2
        assert flights[0]["landing_stats"] == [
            {
                "timestamp": "2026-12-09T18:05:12Z",
                "max_g_force": 1.18,
                "ground_speed_mps": 61.7,
                "indicated_airspeed_kts": 119.5,
                "latitude": -35.811,
                "longitude": 148.645,
                "centerline_distance_m": 3.4,
                "vertical_speed_mps": -3.0,
                "distance_from_1kft_marker_m": 120.5,
                "ground_roll_distance_m": 920.3,
                "time_since_last_landing_s": 3600.0,
            }
        ]
        assert flights[1]["fuel_used_kg"] is None
        assert flights[1]["landing_stats"] == []

    async def test_identify_pilot_success_and_validation_and_404(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.pilots import get_pilot_provider

        row = _sample_pilot_row()

        class MockPilotProvider:
            async def find_pilot(self, identifier: str) -> dict[str, Any] | None:
                return None

            async def identify_pilot(
                self,
                *,
                ifc_username: str | None,
                if_user_id: str | None,
                discord_id: str | None,
            ) -> tuple[dict[str, Any], str] | None:
                if ifc_username and ifc_username.lower() == "pilotahmed":
                    return row, "ifc_username"
                if if_user_id == row["ifuserid"]:
                    return row, "if_user_id"
                if discord_id == row["discordid"]:
                    return row, "discord_id"
                return None

            async def get_user_flights(self, if_user_id: str) -> list[dict[str, Any]]:
                return []

        test_app.dependency_overrides[get_pilot_provider] = lambda: MockPilotProvider()
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        r_bad = await async_client.post("/api/v1/pilots/identify", headers=headers, json={})
        assert r_bad.status_code == 422

        r_ok = await async_client.post(
            "/api/v1/pilots/identify",
            headers=headers,
            json={"ifc_username": "PilotAhmed", "discord_id": "123456789012345678"},
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["success"] is True
        assert body["data"]["pilot_id"] == 42
        assert body["data"]["callsign"] == "QRV101"
        assert body["data"]["matched_by"] == "ifc_username"

        r_missing = await async_client.post(
            "/api/v1/pilots/identify",
            headers=headers,
            json={"ifc_username": "UnknownPilot"},
        )
        assert r_missing.status_code == 404
        assert r_missing.json()["error"]["code"] == "NOT_FOUND"


class TestDefaultPilotServiceProviderIdentify:
    """Unit tests for _DefaultPilotServiceProvider.identify_pilot SQL escaping."""

    async def test_identify_pilot_escapes_like_metacharacters(
        self,
        test_settings: Any,
        monkeypatch: Any,
    ) -> None:
        from app.api.v1 import pilots as pilots_module

        captured_queries: list[tuple[str, tuple[Any, ...]]] = []

        class FakeDatabaseManager:
            def __init__(self, _settings: Any) -> None:
                pass

            async def connect(self) -> None:
                pass

            async def close(self) -> None:
                pass

            async def fetch_one(self, query: str, params: tuple[Any, ...]) -> dict[str, Any]:
                captured_queries.append((query, params))
                return _sample_pilot_row()

            async def execute(self, query: str, params: tuple[Any, ...]) -> None:
                captured_queries.append((query, params))

        monkeypatch.setattr(pilots_module, "DatabaseManager", FakeDatabaseManager)
        provider = pilots_module._DefaultPilotServiceProvider(settings=test_settings)

        result = await provider.identify_pilot(
            ifc_username="john_doe%test!1",
            if_user_id=None,
            discord_id=None,
        )
        assert result is not None
        _row, matched_by = result
        assert matched_by == "ifc_username"
        assert len(captured_queries) == 1
        sql, params = captured_queries[0]
        assert "ESCAPE '!'" in sql
        assert params == ("%/u/john!_doe!%test!!1", "john_doe%test!1")
