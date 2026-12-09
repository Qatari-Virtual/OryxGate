"""End-to-end tests for the Developer Verification Web UI (GET /dev)."""

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.config import Settings
from app.main import create_app


class TestDevVerificationUI:
    """E2E tests for GET /dev availability, safety guardrails, and endpoint coverage."""

    async def test_dev_ui_served_in_development_mode(self, async_client: AsyncClient) -> None:
        resp = await async_client.get("/dev")
        assert resp.status_code == 200
        assert "text/html" in resp.headers.get("content-type", "")
        html = resp.text

        # Verify all in-scope endpoints are wired in the verification bench
        for required_path in (
            "/api/v1/fleet/live",
            "/api/v1/fleet/stopped",
            "/api/v1/fleet/schedules",
            "/api/v1/fleet/events",
            "/api/v1/fleet/aircraft/",
            "/schedules",
            "/claim",
            "/release",
            "/api/v1/flights/",
            "/route",
            "/flightplan",
            "/api/v1/aircraft/catalog",
            "/api/v1/pireps",
            "/api/v1/pilots/",
            "/api/v1/pilots/identify",
            "/api/v1/health",
            "/api/v1/cache/stats",
            "/api/v1/cache/invalidate",
            "/api/v1/auth/if/status",
        ):
            assert required_path in html

        # Verify infinitex.app live map deep-link and diagnostics/cache metadata fields
        assert "https://www.infinitex.app/live" in html
        assert "cache_age_seconds" in html
        assert "request_id" in html
        # Minimum 20s auto-refresh guardrail
        assert "20" in html

    async def test_dev_ui_disabled_in_production_and_staging(
        self, test_settings: Settings
    ) -> None:
        for env_name in ("production", "staging"):
            prod_settings = test_settings.model_copy(update={"environment": env_name, "debug": False})
            prod_app: FastAPI = create_app(settings=prod_settings)
            async with AsyncClient(
                transport=ASGITransport(app=prod_app),
                base_url="http://testserver",
            ) as client:
                resp = await client.get("/dev")
                assert resp.status_code == 404
                body = resp.json()
                assert body["success"] is False
                assert body["error"]["code"] == "NOT_FOUND"
