"""Integration tests for Infinite Flight v3 Client (TASK-3.2)."""

import asyncio
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import orjson
import pytest
import respx

from app.core.exceptions import IFLiveAPIError, IFLiveAuthError, IFLiveRateLimitError
from app.models.oauth import OAuthTokenRecord, normalize_utc_datetime
from app.services.token_manager import TokenManager
from app.upstream.if_v3_client import IFLiveClient

V3_BASE = "https://api.infiniteflight.com/public/v3"
ORG_ID = "e9b25123-0000-0000-0000-000000000000"


class FakeTokenModel:
    """In-memory token model for IFLiveClient integration tests."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = {row["pilot_id"]: dict(row) for row in rows}
        self.invalidated: list[tuple[int, str]] = []

    async def get_by_pilot_id(self, pilot_id: int) -> dict[str, Any] | None:
        row = self.rows.get(pilot_id)
        return dict(row) if row is not None else None

    async def get_token_record(self, pilot_id: int) -> OAuthTokenRecord | None:
        row = await self.get_by_pilot_id(pilot_id)
        if row is None:
            return None
        return OAuthTokenRecord.model_validate(row)

    async def get_valid_tokens(self) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in sorted(self.rows.values(), key=lambda r: r["pilot_id"])
            if row["is_valid"] and not str(row["access_token"]).startswith("pending:")
        ]

    async def mark_invalid(self, pilot_id: int, reason: str) -> int:
        self.invalidated.append((pilot_id, reason))
        if pilot_id in self.rows:
            self.rows[pilot_id]["is_valid"] = False
            self.rows[pilot_id]["invalid_reason"] = reason
            return 1
        return 0

    async def list_all_tokens(self) -> list[dict[str, Any]]:
        return [dict(row) for row in sorted(self.rows.values(), key=lambda r: r["pilot_id"])]

    async def update_token(
        self,
        pilot_id: int,
        access_token: str,
        refresh_token: str,
        expires_at: Any,
        scope: str,
    ) -> int:
        if pilot_id in self.rows:
            self.rows[pilot_id]["access_token"] = access_token
            self.rows[pilot_id]["refresh_token"] = refresh_token
            self.rows[pilot_id]["expires_at"] = normalize_utc_datetime(expires_at)
            self.rows[pilot_id]["scope"] = scope
            return 1
        return 0


def _admin_row(pilot_id: int, token: str) -> dict[str, Any]:
    return {
        "pilot_id": pilot_id,
        "access_token": token,
        "refresh_token": f"refresh_{pilot_id}",
        "expires_at": datetime.now(UTC) + timedelta(hours=1),
        "scope": "openid profile offline_access live:organizations.read",
        "if_user_id": f"if-user-{pilot_id}",
        "is_valid": True,
        "invalid_reason": None,
    }


@pytest.fixture
def token_model() -> FakeTokenModel:
    return FakeTokenModel([_admin_row(1, "tok_admin_1"), _admin_row(2, "tok_admin_2")])


@pytest.fixture
def token_manager(token_model: FakeTokenModel) -> TokenManager:
    return TokenManager(token_model, client_id="oryxgate_test_client")  # type: ignore[arg-type]


@respx.mock
async def test_get_aircraft_flights_passes_pagination(token_manager: TokenManager) -> None:
    """get_aircraft_flights fetches GET /live/aircraft/{id}/flights with optional pagination."""
    route = respx.get(f"{V3_BASE}/live/aircraft/ac-1/flights").mock(
        return_value=httpx.Response(
            200,
            json={
                "errorCode": 0,
                "result": {
                    "items": [
                        {
                            "id": "flt-log-1",
                            "actualDepartureUtc": "2026-12-24T10:00:00Z",
                            "actualArrivalUtc": None,
                        }
                    ],
                    "totalPages": 1,
                },
            },
        )
    )
    async with IFLiveClient(token_manager, organization_id=ORG_ID, jitter=False) as client:
        flights = await client.get_aircraft_flights("ac-1", page=1, page_size=10)
    assert route.call_count == 1
    assert route.calls[0].request.url.params["page"] == "1"
    assert route.calls[0].request.url.params["pageSize"] == "10"
    assert len(flights) == 1
    assert flights[0]["id"] == "flt-log-1"


@respx.mock
async def test_v3_methods_and_token_rotation(token_manager: TokenManager) -> None:
    """All three v3 methods return parsed responses and rotate across valid admin tokens."""
    aircraft_route = respx.get(f"{V3_BASE}/live/organizations/{ORG_ID}/aircraft").mock(
        return_value=httpx.Response(
            200,
            json={"result": [{"id": "ac-1", "registration": "A7-ALA"}]},
        )
    )
    position_route = respx.get(f"{V3_BASE}/live/aircraft/ac-1/position").mock(
        return_value=httpx.Response(
            200,
            json={"result": {"aircraftId": "ac-1", "latitude": 25.27, "longitude": 51.61}},
        )
    )
    schedules_route = respx.get(f"{V3_BASE}/live/organizations/{ORG_ID}/schedules").mock(
        return_value=httpx.Response(
            200,
            json={"result": [{"id": "sched-1", "flightNumber": "QTR1"}]},
        )
    )

    async with IFLiveClient(token_manager, organization_id=ORG_ID, jitter=False) as client:
        aircraft = await client.list_organization_aircraft()
        position = await client.get_aircraft_position("ac-1")
        schedules = await client.list_organization_schedules()

    assert aircraft == [{"id": "ac-1", "registration": "A7-ALA"}]
    assert position == {"aircraftId": "ac-1", "latitude": 25.27, "longitude": 51.61}
    assert schedules == [{"id": "sched-1", "flightNumber": "QTR1"}]

    assert aircraft_route.calls[0].request.headers["Authorization"] == "Bearer tok_admin_1"
    assert position_route.calls[0].request.headers["Authorization"] == "Bearer tok_admin_2"
    assert schedules_route.calls[0].request.headers["Authorization"] == "Bearer tok_admin_1"


def _single_token_manager() -> TokenManager:
    future = datetime.now(UTC) + timedelta(minutes=30)
    model = FakeTokenModel(
        [
            {
                "pilot_id": 1,
                "access_token": "tok-single-1",
                "refresh_token": "ref-single-1",
                "expires_at": future,
                "scope": "openid",
                "is_valid": True,
            }
        ]
    )
    return TokenManager(token_model=model)  # type: ignore[arg-type]


@respx.mock
async def test_429_parses_seconds_from_body_and_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """429 response parses 'N seconds' from body, sleeps when no failover token exists, and retries."""
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    monkeypatch.setattr("app.upstream.if_v3_client.asyncio.sleep", fake_sleep)

    route = respx.get(f"{V3_BASE}/live/organizations/{ORG_ID}/aircraft").mock(
        side_effect=[
            httpx.Response(
                429, json={"message": "Rate limit exceeded. Please retry after 5 seconds."}
            ),
            httpx.Response(200, json={"result": [{"id": "ac-9"}]}),
        ]
    )

    async with IFLiveClient(
        _single_token_manager(), organization_id=ORG_ID, jitter=False
    ) as client:
        result = await client.list_organization_aircraft()

    assert result == [{"id": "ac-9"}]
    assert route.call_count == 2
    assert sleep_calls == [5.0]


@respx.mock
async def test_429_parses_retry_after_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """429 response honors numeric Retry-After header when no failover token exists."""
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    monkeypatch.setattr("app.upstream.if_v3_client.asyncio.sleep", fake_sleep)

    respx.get(f"{V3_BASE}/live/aircraft/ac-1/position").mock(
        side_effect=[
            httpx.Response(429, headers={"Retry-After": "3"}, text="Too Many Requests"),
            httpx.Response(200, json={"result": {"aircraftId": "ac-1"}}),
        ]
    )

    async with IFLiveClient(
        _single_token_manager(), organization_id=ORG_ID, jitter=False
    ) as client:
        pos = await client.get_aircraft_position("ac-1")

    assert pos == {"aircraftId": "ac-1"}
    assert sleep_calls == [3.0]


@respx.mock
async def test_429_exhausts_max_3_retries_and_raises_rate_limit_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """429 exceeding max_retries=3 raises IFLiveRateLimitError after 4 total attempts."""
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    monkeypatch.setattr("app.upstream.if_v3_client.asyncio.sleep", fake_sleep)

    route = respx.get(f"{V3_BASE}/live/organizations/{ORG_ID}/schedules").mock(
        return_value=httpx.Response(429, text="Please retry after 2 seconds")
    )

    async with IFLiveClient(
        _single_token_manager(),
        organization_id=ORG_ID,
        max_retries=3,
        jitter=False,
    ) as client:
        with pytest.raises(IFLiveRateLimitError) as exc_info:
            await client.list_organization_schedules()

    assert exc_info.value.status_code == 429
    assert exc_info.value.error_code == "RATE_LIMITED"
    assert exc_info.value.retry_after == 2.0
    assert route.call_count == 4
    assert len(sleep_calls) == 3


@respx.mock
async def test_401_marks_token_invalid_and_fails_over(
    token_model: FakeTokenModel,
    token_manager: TokenManager,
) -> None:
    """401 on one admin marks it invalid via TokenManager and fails over to next admin."""
    route = respx.get(f"{V3_BASE}/live/organizations/{ORG_ID}/aircraft").mock(
        side_effect=[
            httpx.Response(401, text="Unauthorized"),
            httpx.Response(200, json={"result": [{"id": "ac-ok"}]}),
        ]
    )

    async with IFLiveClient(token_manager, organization_id=ORG_ID, jitter=False) as client:
        aircraft = await client.list_organization_aircraft()

    assert aircraft == [{"id": "ac-ok"}]
    assert route.call_count == 2
    assert route.calls[0].request.headers["Authorization"] == "Bearer tok_admin_1"
    assert route.calls[1].request.headers["Authorization"] == "Bearer tok_admin_2"
    assert len(token_model.invalidated) == 1
    assert token_model.invalidated[0][0] == 1


@respx.mock
async def test_401_with_no_remaining_tokens_raises_auth_error(
    token_manager: TokenManager,
) -> None:
    """401 across all admin tokens exhausts pool and raises IFLiveAuthError."""
    respx.get(f"{V3_BASE}/live/organizations/{ORG_ID}/aircraft").mock(
        return_value=httpx.Response(401, text="Unauthorized")
    )

    async with IFLiveClient(token_manager, organization_id=ORG_ID, jitter=False) as client:
        with pytest.raises(IFLiveAuthError):
            await client.list_organization_aircraft()


@respx.mock
async def test_5xx_retries_and_raises_api_error_on_exhaustion(
    token_manager: TokenManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """504 Gateway Timeout retries with exponential backoff then raises IFLiveAPIError."""
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    monkeypatch.setattr("app.upstream.if_v3_client.asyncio.sleep", fake_sleep)

    route = respx.get(f"{V3_BASE}/live/aircraft/ac-1/position").mock(
        return_value=httpx.Response(504, text="Gateway Timeout")
    )

    async with IFLiveClient(
        token_manager,
        organization_id=ORG_ID,
        max_retries=2,
        base_backoff_seconds=1.0,
        jitter=False,
    ) as client:
        with pytest.raises(IFLiveAPIError) as exc_info:
            await client.get_aircraft_position("ac-1")

    assert exc_info.value.status_code == 504
    assert route.call_count == 3
    assert sleep_calls == [1.0, 2.0]


@respx.mock
async def test_404_raises_immediately_without_retry(token_manager: TokenManager) -> None:
    """Non-retryable 4xx errors raise IFLiveAPIError immediately."""
    route = respx.get(f"{V3_BASE}/live/aircraft/missing-id/position").mock(
        return_value=httpx.Response(404, json={"message": "Aircraft not found"})
    )

    async with IFLiveClient(token_manager, organization_id=ORG_ID, jitter=False) as client:
        with pytest.raises(IFLiveAPIError) as exc_info:
            await client.get_aircraft_position("missing-id")

    assert exc_info.value.status_code == 404
    assert route.call_count == 1


@respx.mock
async def test_public_data_endpoints(token_manager: TokenManager) -> None:
    """Public data endpoints (sessions, flights, route, flightplan, user flights) work via v3."""
    respx.get(f"{V3_BASE}/sessions").mock(
        return_value=httpx.Response(
            200,
            json={"errorCode": 0, "result": [{"id": "sess-expert", "name": "Expert Server"}]},
        )
    )
    respx.get(f"{V3_BASE}/sessions/sess-expert/flights").mock(
        return_value=httpx.Response(
            200,
            json={"errorCode": 0, "result": [{"flightId": "flt-1", "callsign": "QTR001"}]},
        )
    )
    respx.get(f"{V3_BASE}/sessions/sess-expert/flights/flt-1/route").mock(
        return_value=httpx.Response(
            200,
            json={
                "errorCode": 0,
                "result": [{"latitude": 25.27, "longitude": 51.61, "groundSpeed": 450}],
            },
        )
    )
    respx.get(f"{V3_BASE}/sessions/sess-expert/flights/flt-1/flightplan").mock(
        return_value=httpx.Response(
            200,
            json={
                "errorCode": 0,
                "result": {"flightId": "flt-1", "waypoints": ["OTHH", "EGLL"]},
            },
        )
    )
    respx.get(f"{V3_BASE}/users/user-123/flights").mock(
        return_value=httpx.Response(
            200,
            json={"errorCode": 0, "result": {"data": [{"id": "flt-1", "origin": "OTHH"}]}},
        )
    )

    async with IFLiveClient(token_manager, organization_id=ORG_ID, jitter=False) as client:
        sessions = await client.get_sessions()
        flights = await client.get_flights("sess-expert")
        route_pts = await client.get_flight_route("sess-expert", "flt-1")
        plan = await client.get_flight_plan("sess-expert", "flt-1")
        user_flights = await client.get_user_flights("user-123")

    assert sessions == [{"id": "sess-expert", "name": "Expert Server"}]
    assert flights == [{"flightId": "flt-1", "callsign": "QTR001"}]
    assert route_pts == [{"latitude": 25.27, "longitude": 51.61, "groundSpeed": 450}]
    assert plan == {"flightId": "flt-1", "waypoints": ["OTHH", "EGLL"]}
    assert user_flights == [{"id": "flt-1", "origin": "OTHH"}]


@respx.mock
async def test_nonzero_error_code_raises_api_error(token_manager: TokenManager) -> None:
    """PublicApi v3 response with non-zero errorCode raises IFLiveAPIError."""
    respx.get(f"{V3_BASE}/sessions").mock(
        return_value=httpx.Response(
            200,
            json={"errorCode": 4, "result": None},
        )
    )

    async with IFLiveClient(token_manager, organization_id=ORG_ID, jitter=False) as client:
        with pytest.raises(IFLiveAPIError) as exc_info:
            await client.get_sessions()

    assert exc_info.value.error_code == "IF_ERROR_4"


@respx.mock
async def test_1500_flight_payload_deserializes_under_5ms(token_manager: TokenManager) -> None:
    """1,500+ flight JSON payload deserializes cleanly in < 5ms via orjson."""
    flights_payload = [
        {
            "flightId": f"flt-{i}",
            "callsign": f"QTR{i:04d}",
            "latitude": 25.27,
            "longitude": 51.61,
            "altitude": 38000,
            "speed": 465,
            "track": 310,
            "username": f"pilot_{i}",
        }
        for i in range(1500)
    ]
    raw_bytes = orjson.dumps({"errorCode": 0, "result": flights_payload})

    respx.get(f"{V3_BASE}/sessions/sess-expert/flights").mock(
        return_value=httpx.Response(200, content=raw_bytes)
    )

    async with IFLiveClient(token_manager, organization_id=ORG_ID, jitter=False) as client:
        flights = await client.get_flights("sess-expert")
        assert len(flights) == 1500

        # Measure orjson decode performance directly on the 1,500-flight payload
        start = time.perf_counter()
        decoded = client._decode_json(httpx.Response(200, content=raw_bytes))
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        assert len(decoded["result"]) == 1500
        assert elapsed_ms < 5.0


@respx.mock
async def test_list_organization_members(token_manager: TokenManager) -> None:
    """list_organization_members fetches GET /live/organizations/{orgId}/members."""
    respx.get(f"{V3_BASE}/live/organizations/{ORG_ID}/members").mock(
        return_value=httpx.Response(
            200,
            json={
                "errorCode": 0,
                "result": [
                    {
                        "userId": "u-1",
                        "username": "CaptainAshley",
                        "role": 2,
                        "joinedAt": "2026-07-03T12:00:00Z",
                        "activeLifts": 3,
                    },
                    {
                        "userId": "u-2",
                        "username": "LineCaptain",
                        "role": 0,
                        "joinedAt": "2026-08-14T09:30:00Z",
                        "activeLifts": 0,
                    },
                ],
            },
        )
    )

    async with IFLiveClient(token_manager, organization_id=ORG_ID, jitter=False) as client:
        members = await client.list_organization_members()

    assert len(members) == 2
    assert members[0]["userId"] == "u-1"
    assert members[1]["userId"] == "u-2"


@respx.mock
async def test_list_organization_schedules_auto_paginates(token_manager: TokenManager) -> None:
    """list_organization_schedules fetches all pages when page is omitted."""
    route = respx.get(f"{V3_BASE}/live/organizations/{ORG_ID}/schedules").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "errorCode": 0,
                    "result": {
                        "items": [{"id": "sched-1", "aircraftId": "ac-1", "callsign": "QR1"}],
                        "page": 1,
                        "pageSize": 100,
                        "totalCount": 2,
                        "totalPages": 2,
                    },
                },
            ),
            httpx.Response(
                200,
                json={
                    "errorCode": 0,
                    "result": {
                        "items": [{"id": "sched-2", "aircraftId": "ac-2", "callsign": "QR2"}],
                        "page": 2,
                        "pageSize": 100,
                        "totalCount": 2,
                        "totalPages": 2,
                    },
                },
            ),
        ]
    )

    async with IFLiveClient(token_manager, organization_id=ORG_ID, jitter=False) as client:
        schedules = await client.list_organization_schedules()

    assert route.call_count == 2
    assert [s["id"] for s in schedules] == ["sched-1", "sched-2"]


@respx.mock
async def test_429_fails_over_to_second_admin_without_sleeping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When pilot 1 hits 429, IFLiveClient immediately fails over to pilot 422 without sleeping."""
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    now = datetime.now(UTC) + timedelta(minutes=30)
    model = FakeTokenModel(
        [
            {
                "pilot_id": 1,
                "access_token": "tok-pilot-1",
                "refresh_token": "ref-1",
                "expires_at": now,
                "scope": "openid",
                "is_valid": True,
            },
            {
                "pilot_id": 422,
                "access_token": "tok-pilot-422",
                "refresh_token": "ref-422",
                "expires_at": now,
                "scope": "openid",
                "is_valid": True,
            },
        ]
    )
    multi_manager = TokenManager(token_model=model)  # type: ignore[arg-type]

    def handle_request(request: httpx.Request) -> httpx.Response:
        if request.headers.get("Authorization") == "Bearer tok-pilot-1":
            return httpx.Response(429, text="Please retry after 52 seconds")
        return httpx.Response(200, json={"errorCode": 0, "result": [{"id": "ac-1"}]})

    route = respx.get(f"{V3_BASE}/live/organizations/{ORG_ID}/aircraft").mock(
        side_effect=handle_request
    )

    async with IFLiveClient(multi_manager, organization_id=ORG_ID, jitter=False) as client:
        aircraft = await client.list_organization_aircraft()

    assert aircraft == [{"id": "ac-1"}]
    assert route.call_count == 2
    assert sleep_calls == []


@respx.mock
async def test_429_fails_fast_when_retry_after_exceeds_max_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When all tokens are rate-limited with a long Retry-After (>5s), fail fast without sleeping."""
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    monkeypatch.setattr("app.upstream.if_v3_client.asyncio.sleep", fake_sleep)

    respx.get(f"{V3_BASE}/live/organizations/{ORG_ID}/aircraft").mock(
        return_value=httpx.Response(429, text="Please retry after 52 seconds")
    )

    async with IFLiveClient(
        _single_token_manager(), organization_id=ORG_ID, jitter=False
    ) as client:
        with pytest.raises(IFLiveRateLimitError) as exc_info:
            await client.list_organization_aircraft()

    assert exc_info.value.retry_after == 52.0
    assert sleep_calls == []


@respx.mock
async def test_403_api_key_forbidden_marks_token_invalid_and_fails_over() -> None:
    """403 'API key is forbidden' marks that admin invalid and fails over to the next admin."""
    now = datetime.now(UTC) + timedelta(minutes=30)
    model = FakeTokenModel(
        [
            {
                "pilot_id": 29,
                "access_token": "tok-forbidden-29",
                "refresh_token": "ref-29",
                "expires_at": now,
                "scope": "openid",
                "is_valid": True,
            },
            {
                "pilot_id": 422,
                "access_token": "tok-valid-422",
                "refresh_token": "ref-422",
                "expires_at": now,
                "scope": "openid",
                "is_valid": True,
            },
        ]
    )
    manager = TokenManager(token_model=model)  # type: ignore[arg-type]

    def handle_request(request: httpx.Request) -> httpx.Response:
        if request.headers.get("Authorization") == "Bearer tok-forbidden-29":
            return httpx.Response(
                403,
                json={
                    "errorCode": 4,
                    "result": "API key is forbidden. Please contact hello@infiniteflight.com",
                },
            )
        return httpx.Response(200, json={"errorCode": 0, "result": [{"id": "ac-1"}]})

    respx.get(f"{V3_BASE}/live/organizations/{ORG_ID}/aircraft").mock(side_effect=handle_request)

    async with IFLiveClient(manager, organization_id=ORG_ID, jitter=False) as client:
        aircraft = await client.list_organization_aircraft()

    assert aircraft == [{"id": "ac-1"}]
    assert any(pid == 29 for pid, _reason in model.invalidated)


@respx.mock
async def test_public_endpoints_use_server_token_while_org_endpoints_use_admin_pool(
    token_manager: TokenManager,
) -> None:
    """Public data endpoints use ServerTokenProvider; org endpoints stay on TokenManager."""
    from app.services.token_manager import ServerTokenProvider

    token_calls = 0

    def handle_s2s(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        token_calls += 1
        return httpx.Response(200, json={"access_token": "s2s_public_tok", "expires_in": 1800})

    respx.post("https://api.infiniteflight.com/auth/v2/connect/token").mock(side_effect=handle_s2s)

    seen_auth: dict[str, str | None] = {}

    def capture_auth(key: str, payload: Any) -> Any:
        def _handler(request: httpx.Request) -> httpx.Response:
            seen_auth[key] = request.headers.get("Authorization")
            return httpx.Response(200, json=payload)

        return _handler

    respx.get(f"{V3_BASE}/sessions").mock(
        side_effect=capture_auth("sessions", {"errorCode": 0, "result": [{"id": "s1"}]})
    )
    respx.get(f"{V3_BASE}/sessions/s1/flights").mock(
        side_effect=capture_auth("flights", {"errorCode": 0, "result": [{"flightId": "f1"}]})
    )
    respx.get(f"{V3_BASE}/sessions/s1/flights/f1/route").mock(
        side_effect=capture_auth("route", {"errorCode": 0, "result": []})
    )
    respx.get(f"{V3_BASE}/sessions/s1/flights/f1/flightplan").mock(
        side_effect=capture_auth("flightplan", {"errorCode": 0, "result": {"flightId": "f1"}})
    )
    respx.get(f"{V3_BASE}/users/u1/flights").mock(
        side_effect=capture_auth("user_flights", {"errorCode": 0, "result": {"data": []}})
    )
    respx.get(f"{V3_BASE}/live/organizations/{ORG_ID}/aircraft").mock(
        side_effect=capture_auth("org_aircraft", {"errorCode": 0, "result": [{"id": "ac-1"}]})
    )

    s2s_provider = ServerTokenProvider(client_id="cid", client_secret="csec")
    async with IFLiveClient(
        token_manager,
        organization_id=ORG_ID,
        server_token_provider=s2s_provider,
        jitter=False,
    ) as client:
        await client.get_sessions()
        await client.get_flights("s1")
        await client.get_flight_route("s1", "f1")
        await client.get_flight_plan("s1", "f1")
        await client.get_user_flights("u1")
        await client.list_organization_aircraft()

    assert token_calls == 1  # Cached across all 5 public calls
    for public_key in ("sessions", "flights", "route", "flightplan", "user_flights"):
        assert seen_auth[public_key] == "Bearer s2s_public_tok"
    assert seen_auth["org_aircraft"] == "Bearer tok_admin_1"


@respx.mock
async def test_server_token_401_invalidates_and_refreshes_once(
    token_manager: TokenManager,
) -> None:
    """A 401 on a public endpoint invalidates the cached S2S token and retries with a fresh one."""
    from app.services.token_manager import ServerTokenProvider

    issued = 0

    def handle_s2s(request: httpx.Request) -> httpx.Response:
        nonlocal issued
        issued += 1
        return httpx.Response(200, json={"access_token": f"s2s_v{issued}", "expires_in": 1800})

    respx.post("https://api.infiniteflight.com/auth/v2/connect/token").mock(side_effect=handle_s2s)

    def handle_sessions(request: httpx.Request) -> httpx.Response:
        if request.headers.get("Authorization") == "Bearer s2s_v1":
            return httpx.Response(401, json={"error": "expired"})
        return httpx.Response(200, json={"errorCode": 0, "result": [{"id": "s1"}]})

    respx.get(f"{V3_BASE}/sessions").mock(side_effect=handle_sessions)

    s2s_provider = ServerTokenProvider(client_id="cid", client_secret="csec")
    async with IFLiveClient(
        token_manager,
        organization_id=ORG_ID,
        server_token_provider=s2s_provider,
        jitter=False,
    ) as client:
        sessions = await client.get_sessions()

    assert sessions == [{"id": "s1"}]
    assert issued == 2


@respx.mock
async def test_server_token_unauthorized_client_falls_back_to_admin_pool(
    token_manager: TokenManager,
) -> None:
    """When client_credentials fails (e.g. 400 unauthorized_client), fall back to TokenManager with cooldown."""
    from app.services.token_manager import ServerTokenProvider

    token_calls = 0

    def handle_s2s(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        token_calls += 1
        return httpx.Response(
            400,
            json={
                "error": "unauthorized_client",
                "error_description": "This client application is not allowed to use the specified grant type.",
            },
        )

    respx.post("https://api.infiniteflight.com/auth/v2/connect/token").mock(side_effect=handle_s2s)

    seen_auth: list[str | None] = []

    def handle_sessions(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("Authorization"))
        return httpx.Response(200, json={"errorCode": 0, "result": [{"id": "s1"}]})

    respx.get(f"{V3_BASE}/sessions").mock(side_effect=handle_sessions)

    s2s_provider = ServerTokenProvider(client_id="cid", client_secret="csec")
    async with IFLiveClient(
        token_manager,
        organization_id=ORG_ID,
        server_token_provider=s2s_provider,
        jitter=False,
    ) as client:
        first = await client.get_sessions()
        second = await client.get_sessions()

    assert first == [{"id": "s1"}]
    assert second == [{"id": "s1"}]
    assert seen_auth == ["Bearer tok_admin_1", "Bearer tok_admin_2"]
    assert token_calls == 1


@respx.mock
async def test_list_liveries_uses_the_shared_liveries_path() -> None:
    route = respx.get(f"{V3_BASE}/aircraft/liveries").mock(
        return_value=httpx.Response(
            200, json={"errorCode": 0, "result": [{"id": "liv-1", "liveryName": "Qatar"}]}
        )
    )
    manager = TokenManager(FakeTokenModel([_admin_row(1, "tok")]))  # type: ignore[arg-type]

    async with IFLiveClient(manager, organization_id=ORG_ID) as client:
        liveries = await client.list_liveries()

    assert route.called
    assert liveries == [{"id": "liv-1", "liveryName": "Qatar"}]


@respx.mock
async def test_reorder_aircraft_schedule_sends_the_move() -> None:
    route = respx.put(f"{V3_BASE}/live/aircraft/ac-1/schedules/reorder").mock(
        return_value=httpx.Response(200, json={"errorCode": 0, "result": True})
    )
    manager = TokenManager(FakeTokenModel([_admin_row(1, "tok")]))  # type: ignore[arg-type]

    async with IFLiveClient(manager, organization_id=ORG_ID) as client:
        assert await client.reorder_aircraft_schedule("ac-1", "s2", after_id=None) is True

    assert orjson.loads(route.calls.last.request.content) == {"scheduleId": "s2", "afterId": None}


@respx.mock
async def test_create_aircraft_schedule_sends_briefing_and_times() -> None:
    """A timed cargo create forwards briefing and both scheduled times (GATE-9/#102)."""
    route = respx.post(f"{V3_BASE}/live/aircraft/ac-1/schedules").mock(
        return_value=httpx.Response(200, json={"errorCode": 0, "result": {"id": "sched-9"}})
    )
    manager = TokenManager(FakeTokenModel([_admin_row(1, "tok")]))  # type: ignore[arg-type]

    async with IFLiveClient(manager, organization_id=ORG_ID) as client:
        created = await client.create_aircraft_schedule(
            "ac-1",
            callsign="QTR8102",
            origin_icao="OTHH",
            destination_icao="EBLG",
            flight_type=3,
            is_timeless=False,
            briefing="QRV CARGO DISPATCH",
            scheduled_departure_utc=datetime(2026, 12, 31, 18, 30, tzinfo=UTC),
            scheduled_arrival_utc="2026-12-31T23:45:00Z",
        )

    assert created == {"id": "sched-9"}
    assert orjson.loads(route.calls.last.request.content) == {
        "callsign": "QTR8102",
        "flightType": 3,
        "originIcao": "OTHH",
        "destinationIcao": "EBLG",
        "isTimeless": False,
        "briefing": "QRV CARGO DISPATCH",
        "scheduledDepartureUtc": "2026-12-31T18:30:00Z",
        "scheduledArrivalUtc": "2026-12-31T23:45:00Z",
    }


@respx.mock
async def test_create_aircraft_schedule_timeless_omits_times_and_empty_briefing() -> None:
    """A timeless create omits the times and an empty briefing from the body."""
    route = respx.post(f"{V3_BASE}/live/aircraft/ac-1/schedules").mock(
        return_value=httpx.Response(200, json={"errorCode": 0, "result": {"id": "sched-1"}})
    )
    manager = TokenManager(FakeTokenModel([_admin_row(1, "tok")]))  # type: ignore[arg-type]

    async with IFLiveClient(manager, organization_id=ORG_ID) as client:
        created = await client.create_aircraft_schedule(
            "ac-1",
            callsign="QTR8102",
            origin_icao="OTHH",
            destination_icao="EBLG",
        )

    assert created == {"id": "sched-1"}
    assert orjson.loads(route.calls.last.request.content) == {
        "callsign": "QTR8102",
        "flightType": 1,
        "originIcao": "OTHH",
        "destinationIcao": "EBLG",
        "isTimeless": True,
    }


@respx.mock
async def test_update_aircraft_schedule_puts_the_same_body_as_create() -> None:
    """PUT /live/schedules/{id} sends the ScheduleRequest body and returns the Schedule."""
    route = respx.put(f"{V3_BASE}/live/schedules/sched-9").mock(
        return_value=httpx.Response(
            200,
            json={
                "errorCode": 0,
                "result": {
                    "id": "sched-9",
                    "callsign": "QTR8102",
                    "isTimeless": False,
                    "scheduledDepartureUtc": "2026-12-31T18:30:00Z",
                    "scheduledArrivalUtc": "2026-12-31T23:45:00Z",
                },
            },
        )
    )
    manager = TokenManager(FakeTokenModel([_admin_row(1, "tok")]))  # type: ignore[arg-type]

    async with IFLiveClient(manager, organization_id=ORG_ID) as client:
        updated = await client.update_aircraft_schedule(
            "sched-9",
            callsign="QTR8102",
            origin_icao="OTHH",
            destination_icao="EBLG",
            flight_type=3,
            is_timeless=False,
            briefing="Updated",
            scheduled_departure_utc="2026-12-31T18:30:00Z",
            scheduled_arrival_utc="2026-12-31T23:45:00Z",
        )

    assert updated["id"] == "sched-9"
    assert orjson.loads(route.calls.last.request.content) == {
        "callsign": "QTR8102",
        "flightType": 3,
        "originIcao": "OTHH",
        "destinationIcao": "EBLG",
        "isTimeless": False,
        "briefing": "Updated",
        "scheduledDepartureUtc": "2026-12-31T18:30:00Z",
        "scheduledArrivalUtc": "2026-12-31T23:45:00Z",
    }


@respx.mock
async def test_update_aircraft_schedule_resends_flight_plan() -> None:
    """PUT resends the schedule's stored flightPlan so Infinite Flight keeps it."""
    route = respx.put(f"{V3_BASE}/live/schedules/sched-9").mock(
        return_value=httpx.Response(200, json={"errorCode": 0, "result": {"id": "sched-9"}})
    )
    manager = TokenManager(FakeTokenModel([_admin_row(1, "tok")]))  # type: ignore[arg-type]
    plan = {"flightPlanItems": [{"name": "KLAX", "identifier": "KLAX"}]}

    async with IFLiveClient(manager, organization_id=ORG_ID) as client:
        updated = await client.update_aircraft_schedule(
            "sched-9",
            callsign="PJX421",
            origin_icao="KLAX",
            destination_icao="KJFK",
            is_timeless=True,
            flight_plan=plan,
        )

    assert updated == {"id": "sched-9"}
    assert orjson.loads(route.calls.last.request.content)["flightPlan"] == plan


@respx.mock
async def test_delete_aircraft_schedule_returns_true() -> None:
    """DELETE /live/schedules/{id} returns the boolean result."""
    route = respx.delete(f"{V3_BASE}/live/schedules/sched-9").mock(
        return_value=httpx.Response(200, json={"errorCode": 0, "result": True})
    )
    manager = TokenManager(FakeTokenModel([_admin_row(1, "tok")]))  # type: ignore[arg-type]

    async with IFLiveClient(manager, organization_id=ORG_ID) as client:
        assert await client.delete_aircraft_schedule("sched-9") is True

    assert route.call_count == 1


@respx.mock
async def test_delete_aircraft_schedule_404_raises_without_retry() -> None:
    """An unknown schedule raises IFLiveAPIError immediately (no ambiguous retry)."""
    route = respx.delete(f"{V3_BASE}/live/schedules/missing").mock(
        return_value=httpx.Response(404, json={"errorCode": 5})
    )
    manager = TokenManager(FakeTokenModel([_admin_row(1, "tok")]))  # type: ignore[arg-type]

    async with IFLiveClient(manager, organization_id=ORG_ID, max_retries=3) as client:
        with pytest.raises(IFLiveAPIError):
            await client.delete_aircraft_schedule("missing")

    assert route.call_count == 1
