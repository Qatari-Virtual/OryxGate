"""End-to-end tests for Aircraft Catalog endpoint (GET /api/v1/aircraft/catalog, TASK-6.2)."""

from fastapi import FastAPI
from httpx import AsyncClient

from app.core.exceptions import CrewCenterAPIError


class TestAircraftCatalogEndpoint:
    """E2E tests for GET /api/v1/aircraft/catalog."""

    async def test_requires_authentication(self, async_client: AsyncClient) -> None:
        resp = await async_client.get("/api/v1/aircraft/catalog")
        assert resp.status_code == 401
        assert resp.json()["error"]["code"] == "UNAUTHORIZED"

    async def test_returns_cached_catalog_mapping(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.aircraft import get_crew_center_catalog_provider

        calls = 0

        class MockCatalogProvider:
            async def fetch_all_aircraft(self) -> dict[str, int]:
                nonlocal calls
                calls += 1
                return {"A359": 14, "A35K": 18, "B77W": 2, "B789": 7}

        test_app.dependency_overrides[get_crew_center_catalog_provider] = (
            lambda: MockCatalogProvider()
        )
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        r1 = await async_client.get("/api/v1/aircraft/catalog", headers=headers)
        assert r1.status_code == 200
        body1 = r1.json()
        assert body1["success"] is True
        assert body1["data"] == {"A359": 14, "A35K": 18, "B77W": 2, "B789": 7}
        assert body1["meta"]["cached"] is False
        assert calls == 1

        r2 = await async_client.get("/api/v1/aircraft/catalog", headers=headers)
        assert r2.status_code == 200
        body2 = r2.json()
        assert body2["data"] == {"A359": 14, "A35K": 18, "B77W": 2, "B789": 7}
        assert body2["meta"]["cached"] is True
        assert calls == 1

    async def test_upstream_error_returns_structured_502(
        self,
        test_app: FastAPI,
        async_client: AsyncClient,
    ) -> None:
        from app.api.v1.aircraft import get_crew_center_catalog_provider

        class FailingCatalogProvider:
            async def fetch_all_aircraft(self) -> dict[str, int]:
                raise CrewCenterAPIError(
                    "Crew Center API unreachable on GET /aircraft",
                    error_code="BAD_GATEWAY",
                    status_code=502,
                )

        test_app.dependency_overrides[get_crew_center_catalog_provider] = (
            lambda: FailingCatalogProvider()
        )
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        resp = await async_client.get("/api/v1/aircraft/catalog", headers=headers)
        assert resp.status_code == 502
        body = resp.json()
        assert body["success"] is False
        assert body["error"]["code"] == "BAD_GATEWAY"
        assert "request_id" in body["meta"]
