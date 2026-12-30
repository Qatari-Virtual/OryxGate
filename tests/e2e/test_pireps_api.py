"""End-to-end tests for PIREP submission endpoint (POST /api/v1/pireps, TASK-6.1)."""

from typing import Any

from fastapi import FastAPI
from httpx import AsyncClient

from app.core.exceptions import CrewCenterAPIError
from app.core.security import CallerContext, get_current_token


class TestPirepSubmissionEndpoint:
    """E2E tests for POST /api/v1/pireps."""

    @staticmethod
    def _valid_payload() -> dict[str, Any]:
        return {
            "pilot_id": 2,
            "flight_num": "1234",
            "departure": "egll",
            "arrival": "othh",
            "flight_time": "06:45",
            "date": "2026-11-04",
            "aircraft_id": 6,
            "fuel_used": 28500.0,
            "multiplier": "Event",
        }

    async def test_requires_authentication_and_write_scope(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        r_unauth = await async_client.post("/api/v1/pireps", json=self._valid_payload())
        assert r_unauth.status_code == 401
        assert r_unauth.json()["error"]["code"] == "UNAUTHORIZED"

        test_app.dependency_overrides[get_current_token] = lambda: CallerContext(
            token="readonly_token", scopes={"read"}
        )
        r_forbidden = await async_client.post(
            "/api/v1/pireps",
            headers={"Authorization": "Bearer readonly_token"},
            json=self._valid_payload(),
        )
        assert r_forbidden.status_code == 403
        assert r_forbidden.json()["error"]["code"] == "FORBIDDEN"

    async def test_submit_pirep_success(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.pireps import get_crew_center_manager

        captured: list[dict[str, Any]] = []

        class MockCrewCenterManager:
            async def submit_pirep(self, **kwargs: Any) -> dict[str, Any]:
                captured.append(kwargs)
                return {
                    "status": 0,
                    "pirep_id": 14920,
                    "message": "PIREP submitted successfully.",
                }

        test_app.dependency_overrides[get_crew_center_manager] = lambda: MockCrewCenterManager()
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        resp = await async_client.post("/api/v1/pireps", headers=headers, json=self._valid_payload())
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["data"] == {
            "status": 0,
            "pirep_id": 14920,
            "message": "PIREP submitted successfully.",
        }
        assert "request_id" in body["meta"]
        assert "timestamp" in body["meta"]

        assert len(captured) == 1
        assert captured[0]["departure"] == "EGLL"
        assert captured[0]["arrival"] == "OTHH"
        assert captured[0]["pilot_id"] == 2
        assert captured[0]["aircraft_id"] == 6

    async def test_submit_pirep_validation_errors_return_422(
        self,
        async_client: AsyncClient,
    ) -> None:
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        bad_payload = {
            "pilot_id": 0,
            "flight_num": "",
            "departure": "EGL",
            "arrival": "OTHH1",
            "flight_time": "6:99",
            "date": "2026-13-45",
            "aircraft_id": -1,
            "fuel_used": -10.0,
        }
        resp = await async_client.post("/api/v1/pireps", headers=headers, json=bad_payload)
        assert resp.status_code == 422
        body = resp.json()
        assert body["success"] is False
        assert body["error"]["code"] == "VALIDATION_ERROR"
        assert isinstance(body["error"]["detail"], list)
        assert len(body["error"]["detail"]) >= 5

    async def test_submit_pirep_upstream_errors_return_structured_envelope(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.pireps import get_crew_center_manager

        class FailingCrewCenterManager:
            async def submit_pirep(self, **kwargs: Any) -> dict[str, Any]:
                raise CrewCenterAPIError(
                    "Crew Center API request timed out on POST /pireps",
                    error_code="GATEWAY_TIMEOUT",
                    status_code=504,
                )

        test_app.dependency_overrides[get_crew_center_manager] = lambda: FailingCrewCenterManager()
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        resp = await async_client.post("/api/v1/pireps", headers=headers, json=self._valid_payload())
        assert resp.status_code == 504
        body = resp.json()
        assert body["success"] is False
        assert body["error"]["code"] == "GATEWAY_TIMEOUT"
        assert "timed out" in body["error"]["message"]
        assert "request_id" in body["meta"]

    async def test_submit_pirep_forwards_if_aircraft_and_flight_ids(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.pireps import get_crew_center_manager

        captured: list[dict[str, Any]] = []

        class MockCrewCenterManager:
            async def submit_pirep(self, **kwargs: Any) -> dict[str, Any]:
                captured.append(kwargs)
                return {
                    "status": 0,
                    "pirep_id": 14921,
                    "message": "PIREP submitted successfully.",
                }

        test_app.dependency_overrides[get_crew_center_manager] = lambda: MockCrewCenterManager()
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        payload = self._valid_payload()
        payload["if_aircraft_id"] = "11111111-2222-3333-4444-555555555555"
        payload["if_flight_id"] = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

        resp = await async_client.post("/api/v1/pireps", headers=headers, json=payload)
        assert resp.status_code == 200

        assert len(captured) == 1
        assert captured[0]["if_aircraft_id"] == "11111111-2222-3333-4444-555555555555"
        assert captured[0]["if_flight_id"] == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    async def test_submit_pirep_omits_if_ids_when_not_given(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.pireps import get_crew_center_manager

        captured: list[dict[str, Any]] = []

        class MockCrewCenterManager:
            async def submit_pirep(self, **kwargs: Any) -> dict[str, Any]:
                captured.append(kwargs)
                return {
                    "status": 0,
                    "pirep_id": 14922,
                    "message": "PIREP submitted successfully.",
                }

        test_app.dependency_overrides[get_crew_center_manager] = lambda: MockCrewCenterManager()
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        resp = await async_client.post(
            "/api/v1/pireps", headers=headers, json=self._valid_payload()
        )
        assert resp.status_code == 200

        assert len(captured) == 1
        assert captured[0].get("if_aircraft_id") is None
        assert captured[0].get("if_flight_id") is None

    async def test_submit_pirep_rejects_invalid_if_aircraft_id_uuid(
        self,
        async_client: AsyncClient,
    ) -> None:
        headers = {"Authorization": "Bearer gw_test_token_alpha"}
        payload = self._valid_payload()
        payload["if_aircraft_id"] = "not-a-uuid"

        resp = await async_client.post("/api/v1/pireps", headers=headers, json=payload)
        assert resp.status_code == 422
        body = resp.json()
        assert body["success"] is False
        assert body["error"]["code"] == "VALIDATION_ERROR"
