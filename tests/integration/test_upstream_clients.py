"""Sprint 3 consolidated integration verification across IF v3, Crew Center, TokenManager, and AsyncTTLCache (TASK-3.5)."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
import respx

from app.core.cache import AsyncTTLCache
from app.core.exceptions import CrewCenterAPIError, IFLiveAPIError, IFLiveRateLimitError
from app.models.oauth import OAuthTokenRecord, normalize_utc_datetime
from app.services.token_manager import TokenManager
from app.upstream.crew_center import CrewCenterAPIManager
from app.upstream.if_v3_client import IFLiveClient

IF_AUTH_TOKEN_URL = "https://api.infiniteflight.com/auth/v2/connect/token"
IF_V3_BASE = "https://api.infiniteflight.com/public/v3"
ORG_ID = "e9b25123-0000-0000-0000-000000000000"
CC_BASE = "https://crew.qatarairwaysvirtual.com/api"
CC_KEY = "cc_sprint3_secret_key"


class FakeClock:
    """Deterministic monotonic clock for cache TTL verification."""

    def __init__(self, initial: float = 5000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class InMemoryTokenModel:
    """In-memory token store implementing TokenManager's persistence contract."""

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


def _admin_row(pilot_id: int, token: str, *, expires_in_minutes: int = 60) -> dict[str, Any]:
    return {
        "pilot_id": pilot_id,
        "access_token": token,
        "refresh_token": f"refresh_{pilot_id}",
        "expires_at": datetime.now(UTC) + timedelta(minutes=expires_in_minutes),
        "scope": "openid profile offline_access live:organizations.read live:aircraft.read",
        "if_user_id": f"if-user-{pilot_id}",
        "is_valid": True,
        "invalid_reason": None,
    }


@respx.mock
async def test_cache_coalesces_if_v3_fetches_and_serves_stale_on_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent cache misses call IF v3 once, and upstream 504 falls back to stale cache."""
    async def fast_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr("app.upstream.if_v3_client.asyncio.sleep", fast_sleep)

    clock = FakeClock()
    cache = AsyncTTLCache(default_ttl=600.0, clock=clock)
    token_model = InMemoryTokenModel([_admin_row(1, "tok_admin_1")])
    token_manager = TokenManager(token_model, client_id="oryxgate_test")  # type: ignore[arg-type]

    sessions_route = respx.get(f"{IF_V3_BASE}/sessions").mock(
        side_effect=[
            httpx.Response(200, json={"errorCode": 0, "result": [{"id": "sess-1", "name": "Expert"}]}),
            httpx.Response(504, text="Gateway Timeout"),
            httpx.Response(504, text="Gateway Timeout"),
            httpx.Response(504, text="Gateway Timeout"),
        ]
    )

    async with IFLiveClient(
        token_manager,
        organization_id=ORG_ID,
        max_retries=2,
        jitter=False,
    ) as if_client:
        results = await asyncio.gather(
            *(cache.get_or_fetch("if:sessions", if_client.get_sessions, ttl=600.0) for _ in range(20))
        )
        assert sessions_route.call_count == 1
        assert all(r.value == [{"id": "sess-1", "name": "Expert"}] for r in results)
        assert cache.stats().misses == 1
        assert cache.stats().hits == 19

        # Advance past TTL -> upstream returns 504 -> coalesced stale fallback
        clock.advance(601.0)
        stale_results = await asyncio.gather(
            *(
                cache.get_or_fetch(
                    "if:sessions",
                    if_client.get_sessions,
                    ttl=600.0,
                    allow_stale_on_error=True,
                )
                for _ in range(5)
            )
        )

    assert all(r.status == "stale" for r in stale_results)
    assert all(r.value == [{"id": "sess-1", "name": "Expert"}] for r in stale_results)
    assert sessions_route.call_count == 4  # 1 initial + 3 (1 try + 2 retries)


@respx.mock
async def test_if_v3_token_refresh_429_backoff_and_401_failover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expired token refreshes via TokenManager, fails over on 429 without sleeping, and fails over on 401."""
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    monkeypatch.setattr("app.upstream.if_v3_client.asyncio.sleep", fake_sleep)

    token_model = InMemoryTokenModel(
        [
            _admin_row(1, "expired_tok_1", expires_in_minutes=-5),
            _admin_row(2, "valid_tok_2", expires_in_minutes=60),
        ]
    )
    token_manager = TokenManager(token_model, client_id="oryxgate_test")  # type: ignore[arg-type]

    respx.post(IF_AUTH_TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "refreshed_tok_1",
                "refresh_token": "new_refresh_1",
                "expires_in": 3600,
                "scope": "openid profile offline_access",
            },
        )
    )

    aircraft_route = respx.get(f"{IF_V3_BASE}/live/organizations/{ORG_ID}/aircraft").mock(
        side_effect=[
            httpx.Response(429, text="Please retry after 2 seconds"),
            httpx.Response(200, json={"errorCode": 0, "result": [{"id": "ac-1"}]}),
            httpx.Response(401, text="Unauthorized"),
            httpx.Response(200, json={"errorCode": 0, "result": [{"id": "ac-2"}]}),
        ]
    )

    async with IFLiveClient(token_manager, organization_id=ORG_ID, jitter=False) as if_client:
        first = await if_client.list_organization_aircraft()
        second = await if_client.list_organization_aircraft()

    assert first == [{"id": "ac-1"}]
    assert second == [{"id": "ac-2"}]
    assert sleep_calls == []
    assert aircraft_route.calls[0].request.headers["Authorization"] == "Bearer refreshed_tok_1"
    assert aircraft_route.calls[1].request.headers["Authorization"] == "Bearer valid_tok_2"
    assert aircraft_route.calls[2].request.headers["Authorization"] == "Bearer valid_tok_2"
    assert aircraft_route.calls[3].request.headers["Authorization"] == "Bearer refreshed_tok_1"
    assert token_model.invalidated[0][0] == 2


@respx.mock
async def test_cross_client_cached_catalog_to_pirep_submission() -> None:
    """Resolve aircraft ID from cached Crew Center catalog and submit PIREP from v3 flight data."""
    cache = AsyncTTLCache(default_ttl=300.0)
    token_model = InMemoryTokenModel([_admin_row(1, "tok_admin_1")])
    token_manager = TokenManager(token_model, client_id="oryxgate_test")  # type: ignore[arg-type]

    respx.get(f"{IF_V3_BASE}/sessions/sess-1/flights").mock(
        return_value=httpx.Response(
            200,
            json={
                "errorCode": 0,
                "result": [{"flightId": "flt-99", "callsign": "QTR1234", "aircraft": "A359"}],
            },
        )
    )
    respx.get(f"{CC_BASE}/aircraft").mock(
        return_value=httpx.Response(
            200,
            json={"aircraft": [{"id": 14, "icao": "A359", "name": "Airbus A350-900"}]},
        )
    )
    pirep_route = respx.post(f"{CC_BASE}/pireps").mock(
        return_value=httpx.Response(
            200,
            json={"status": 0, "pirep_id": 88421, "message": "PIREP logged"},
        )
    )

    async with (
        IFLiveClient(token_manager, organization_id=ORG_ID, jitter=False) as if_client,
        CrewCenterAPIManager(CC_BASE, CC_KEY) as cc_client,
    ):
        flights = await if_client.get_flights("sess-1")
        catalog_res = await cache.get_or_fetch("cc:aircraft", cc_client.fetch_all_aircraft, ttl=300.0)
        aircraft_id = catalog_res.value[flights[0]["aircraft"]]

        pirep = await cc_client.submit_pirep(
            pilot_id=42,
            flight_num="1234",
            departure="OTHH",
            arrival="EGLL",
            flight_time="06:45",
            date="2026-12-01",
            aircraft_id=aircraft_id,
            fuel_used=31200.0,
        )

    assert aircraft_id == 14
    assert pirep == {"status": 0, "pirep_id": 88421, "message": "PIREP logged"}
    sent_form = parse_qs(pirep_route.calls[0].request.content.decode("utf-8"))
    assert sent_form["aircraft"] == ["14"]
    assert sent_form["pilotid"] == ["42"]


@respx.mock
async def test_upstream_error_envelopes_and_secret_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exhausted 429, non-zero errorCode, and CC timeouts/PHP errors raise structured errors without leaking secrets."""
    async def fast_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr("app.upstream.if_v3_client.asyncio.sleep", fast_sleep)

    secret_token = "super_secret_if_token_xyz"
    token_model = InMemoryTokenModel([_admin_row(1, secret_token)])
    token_manager = TokenManager(token_model, client_id="oryxgate_test")  # type: ignore[arg-type]

    respx.get(f"{IF_V3_BASE}/sessions").mock(
        return_value=httpx.Response(429, text="Please retry after 1 second")
    )
    respx.get(f"{IF_V3_BASE}/live/aircraft/ac-1/position").mock(
        return_value=httpx.Response(200, json={"errorCode": 7, "result": None})
    )
    respx.get(f"{CC_BASE}/aircraft").mock(
        side_effect=httpx.ReadTimeout(f"Timeout on {CC_BASE}/aircraft?apikey={CC_KEY}")
    )
    respx.post(f"{CC_BASE}/pireps").mock(
        return_value=httpx.Response(200, json={"success": False, "error": "Duplicate PIREP"})
    )

    async with (
        IFLiveClient(token_manager, organization_id=ORG_ID, max_retries=1, jitter=False) as if_client,
        CrewCenterAPIManager(CC_BASE, CC_KEY) as cc_client,
    ):
        with pytest.raises(IFLiveRateLimitError) as rl_exc:
            await if_client.get_sessions()
        assert secret_token not in str(rl_exc.value)

        with pytest.raises(IFLiveAPIError) as api_exc:
            await if_client.get_aircraft_position("ac-1")
        assert api_exc.value.error_code == "IF_ERROR_7"
        assert secret_token not in str(api_exc.value)

        with pytest.raises(CrewCenterAPIError) as cc_timeout_exc:
            await cc_client.fetch_all_aircraft()
        assert cc_timeout_exc.value.status_code == 504
        assert CC_KEY not in str(cc_timeout_exc.value)

        with pytest.raises(CrewCenterAPIError) as cc_php_exc:
            await cc_client.submit_pirep(
                pilot_id=1,
                flight_num="100",
                departure="OTHH",
                arrival="OMDB",
                flight_time="01:00",
                date="2026-12-01",
                aircraft_id=14,
                fuel_used=2500.0,
            )
        assert cc_php_exc.value.error_code == "CC_PHP_ERROR"
        assert CC_KEY not in str(cc_php_exc.value)
