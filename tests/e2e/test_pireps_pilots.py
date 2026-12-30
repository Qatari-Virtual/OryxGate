"""End-to-end tests for Crew Center PIREP and Aircraft Catalog routes (TASK-6.4).

Exercises the full FastAPI -> CrewCenterAPIManager -> httpx stack with ``respx``
mocking the Crew Center PHP API. Pilot routes (/api/v1/pilots/*) are covered
in tests/e2e/test_pilots_api.py.
"""

from typing import Any
from urllib.parse import parse_qs

import httpx
import respx
from httpx import AsyncClient


class TestCrewCenterRoutesE2E:
    """Full-stack E2E tests for POST /api/v1/pireps and GET /api/v1/aircraft/catalog."""

    @staticmethod
    def _valid_pirep_payload() -> dict[str, Any]:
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

    async def test_post_pirep_sends_form_data_and_apikey_to_crew_center(
        self,
        async_client: AsyncClient,
    ) -> None:
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        with respx.mock(assert_all_called=True) as mock:
            cc_route = mock.post("https://crew.qatarairwaysvirtual.com/api/pireps").mock(
                return_value=httpx.Response(
                    200,
                    json={
                        "status": 0,
                        "pirep_id": 14920,
                        "message": "PIREP submitted successfully.",
                    },
                )
            )

            resp = await async_client.post(
                "/api/v1/pireps",
                headers=headers,
                json=self._valid_pirep_payload(),
            )

        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["data"] == {
            "status": 0,
            "pirep_id": 14920,
            "message": "PIREP submitted successfully.",
        }
        assert "request_id" in body["meta"]

        assert cc_route.call_count == 1
        upstream_req = cc_route.calls[0].request
        assert upstream_req.url.params["apikey"] == "cc_test_key_67890"
        form = parse_qs(upstream_req.content.decode("utf-8"))
        assert form == {
            "pilotid": ["2"],
            "flightnum": ["1234"],
            "departure": ["EGLL"],
            "arrival": ["OTHH"],
            "flighttime": ["06:45"],
            "date": ["2026-11-04"],
            "aircraft": ["6"],
            "fuel": ["28500.0"],
            "multi": ["Event"],
        }

    async def test_post_pirep_php_rejection_and_timeout_and_key_sanitization(
        self,
        async_client: AsyncClient,
    ) -> None:
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        with respx.mock(assert_all_called=False) as mock:
            mock.post("https://crew.qatarairwaysvirtual.com/api/pireps").mock(
                return_value=httpx.Response(
                    200,
                    json={"status": 1, "message": "Duplicate PIREP"},
                )
            )
            r_php = await async_client.post(
                "/api/v1/pireps",
                headers=headers,
                json=self._valid_pirep_payload(),
            )

        assert r_php.status_code == 502
        php_body = r_php.json()
        assert php_body["success"] is False
        assert php_body["error"]["code"] == "CC_PHP_ERROR"
        assert "Duplicate PIREP" in php_body["error"]["message"]
        assert "cc_test_key_67890" not in str(php_body)

        with respx.mock(assert_all_called=False) as mock:
            mock.post("https://crew.qatarairwaysvirtual.com/api/pireps").mock(
                side_effect=httpx.ReadTimeout("timed out")
            )
            r_timeout = await async_client.post(
                "/api/v1/pireps",
                headers=headers,
                json=self._valid_pirep_payload(),
            )

        assert r_timeout.status_code == 504
        timeout_body = r_timeout.json()
        assert timeout_body["success"] is False
        assert timeout_body["error"]["code"] == "GATEWAY_TIMEOUT"
        assert "cc_test_key_67890" not in str(timeout_body)

    async def test_get_aircraft_catalog_fetches_parses_and_caches_300s(
        self,
        async_client: AsyncClient,
    ) -> None:
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        with respx.mock(assert_all_called=True) as mock:
            cc_route = mock.get("https://crew.qatarairwaysvirtual.com/api/aircraft").mock(
                return_value=httpx.Response(
                    200,
                    json={
                        "aircraft": [
                            {"id": 14, "icao": "A359", "fullname": "Airbus A350-900"},
                            {"id": 2, "icao": "B77W", "fullname": "Boeing 777-300ER"},
                        ]
                    },
                )
            )

            r1 = await async_client.get("/api/v1/aircraft/catalog", headers=headers)
            r2 = await async_client.get("/api/v1/aircraft/catalog", headers=headers)

        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["success"] is True
        assert b1["data"] == {
            "A359": 14,
            "Airbus A350-900": 14,
            "B77W": 2,
            "Boeing 777-300ER": 2,
        }
        assert b1["meta"]["cached"] is False

        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["data"] == b1["data"]
        assert b2["meta"]["cached"] is True

        assert cc_route.call_count == 1
        assert cc_route.calls[0].request.url.params["apikey"] == "cc_test_key_67890"

    async def test_get_aircraft_catalog_network_error_returns_502_sanitized(
        self,
        async_client: AsyncClient,
    ) -> None:
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        with respx.mock(assert_all_called=True) as mock:
            mock.get("https://crew.qatarairwaysvirtual.com/api/aircraft").mock(
                side_effect=httpx.ConnectError("connection refused for cc_test_key_67890")
            )

            resp = await async_client.get("/api/v1/aircraft/catalog", headers=headers)

        assert resp.status_code == 502
        body = resp.json()
        assert body["success"] is False
        assert body["error"]["code"] == "BAD_GATEWAY"
        assert "cc_test_key_67890" not in str(body)

    async def test_post_pirep_forwards_if_aircraft_and_flight_ids_in_form(
        self,
        async_client: AsyncClient,
    ) -> None:
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        with respx.mock(assert_all_called=True) as mock:
            cc_route = mock.post("https://crew.qatarairwaysvirtual.com/api/pireps").mock(
                return_value=httpx.Response(
                    200,
                    json={
                        "status": 0,
                        "pirep_id": 14930,
                        "message": "PIREP submitted successfully.",
                    },
                )
            )

            payload = self._valid_pirep_payload()
            payload["if_aircraft_id"] = "11111111-2222-3333-4444-555555555555"
            payload["if_flight_id"] = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

            resp = await async_client.post(
                "/api/v1/pireps",
                headers=headers,
                json=payload,
            )

        assert resp.status_code == 200
        assert cc_route.call_count == 1
        upstream_req = cc_route.calls[0].request
        form = parse_qs(upstream_req.content.decode("utf-8"))
        assert form["if_aircraft_id"] == ["11111111-2222-3333-4444-555555555555"]
        assert form["if_flight_id"] == ["aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"]

    async def test_post_pirep_omits_if_ids_from_form_when_not_given(
        self,
        async_client: AsyncClient,
    ) -> None:
        headers = {"Authorization": "Bearer gw_test_token_alpha"}

        with respx.mock(assert_all_called=True) as mock:
            cc_route = mock.post("https://crew.qatarairwaysvirtual.com/api/pireps").mock(
                return_value=httpx.Response(
                    200,
                    json={
                        "status": 0,
                        "pirep_id": 14931,
                        "message": "PIREP submitted successfully.",
                    },
                )
            )

            resp = await async_client.post(
                "/api/v1/pireps",
                headers=headers,
                json=self._valid_pirep_payload(),
            )

        assert resp.status_code == 200
        assert cc_route.call_count == 1
        upstream_req = cc_route.calls[0].request
        form = parse_qs(upstream_req.content.decode("utf-8"))
        assert "if_aircraft_id" not in form
        assert "if_flight_id" not in form
