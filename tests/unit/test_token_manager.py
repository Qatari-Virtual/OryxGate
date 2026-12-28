"""Unit tests for Multi-Admin OAuth TokenManager, Rotation & Auto-Refresh (TASK-2.3)."""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from app.core.exceptions import IFLiveAuthError
from app.models.oauth import OAuthTokenRecord
from app.services.token_manager import TokenLease, TokenManager

IF_TOKEN_URL = "https://api.infiniteflight.com/auth/v2/connect/token"


class InMemoryTokenModel:
    """In-memory mock of IFLiveTokensModel supporting multiple signed-in admins."""

    def __init__(self, records: list[OAuthTokenRecord] | None = None) -> None:
        self.records: dict[int, OAuthTokenRecord] = {
            r.pilot_id: r for r in (records or [])
        }
        self.get_token_record = AsyncMock(side_effect=self._get_token_record)
        self.get_valid_tokens = AsyncMock(side_effect=self._get_valid_tokens)
        self.list_all_tokens = AsyncMock(side_effect=self._list_all_tokens)
        self.update_token = AsyncMock(side_effect=self._update_token)
        self.mark_invalid = AsyncMock(side_effect=self._mark_invalid)
        self.mark_valid = AsyncMock(side_effect=self._mark_valid)

    async def _get_token_record(self, pilot_id: int) -> OAuthTokenRecord | None:
        return self.records.get(pilot_id)

    async def _get_valid_tokens(self) -> list[dict[str, Any]]:
        valid = [
            r.model_dump()
            for r in sorted(self.records.values(), key=lambda x: x.pilot_id)
            if r.is_valid and not r.is_pending
        ]
        return valid

    async def _list_all_tokens(self) -> list[dict[str, Any]]:
        return [
            r.model_dump()
            for r in sorted(self.records.values(), key=lambda x: x.pilot_id)
        ]

    async def _update_token(
        self,
        pilot_id: int,
        access_token: str,
        refresh_token: str,
        expires_at: Any,
        scope: str,
    ) -> int:
        existing = self.records.get(pilot_id)
        if existing is None:
            return 0
        self.records[pilot_id] = OAuthTokenRecord(
            pilot_id=pilot_id,
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=expires_at,
            scope=scope,
            if_user_id=existing.if_user_id,
            is_valid=True,
            invalid_reason=None,
            created_at=existing.created_at,
            updated_at=datetime.now(UTC),
        )
        return 1

    async def _mark_invalid(self, pilot_id: int, reason: str) -> int:
        existing = self.records.get(pilot_id)
        if existing is None:
            return 0
        self.records[pilot_id] = existing.model_copy(
            update={"is_valid": False, "invalid_reason": reason, "updated_at": datetime.now(UTC)}
        )
        return 1

    async def _mark_valid(self, pilot_id: int) -> int:
        existing = self.records.get(pilot_id)
        if existing is None:
            return 0
        self.records[pilot_id] = existing.model_copy(
            update={"is_valid": True, "invalid_reason": None, "updated_at": datetime.now(UTC)}
        )
        return 1


def _make_record(
    *,
    pilot_id: int = 10,
    access_token: str = "valid_access_token_abc",
    refresh_token: str = "valid_refresh_token_xyz",
    expires_delta: timedelta = timedelta(minutes=10),
    scope: str = "openid profile offline_access live:organizations.read",
    is_valid: bool = True,
    invalid_reason: str | None = None,
) -> OAuthTokenRecord:
    now = datetime.now(UTC)
    return OAuthTokenRecord(
        pilot_id=pilot_id,
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=now + expires_delta,
        scope=scope,
        if_user_id=f"uuid-pilot-{pilot_id}",
        is_valid=is_valid,
        invalid_reason=invalid_reason,
        created_at=now - timedelta(hours=1),
        updated_at=now - timedelta(minutes=50),
    )


# =========================================================================
# AC 1: Unexpired token returns stored access_token & rotates across admins
# =========================================================================


@pytest.mark.asyncio
@respx.mock
async def test_unexpired_token_returns_immediately_without_refresh() -> None:
    """AC 1: Unexpired token (>60s remaining) returns stored access_token with zero HTTP calls."""
    record = _make_record(pilot_id=42, expires_delta=timedelta(minutes=5))
    model = InMemoryTokenModel([record])
    manager = TokenManager(token_model=model)  # type: ignore[arg-type]

    route = respx.post(IF_TOKEN_URL).mock(
        return_value=httpx.Response(200, json={"access_token": "should_not_be_called"})
    )

    lease = await manager.get_next_token()

    assert isinstance(lease, TokenLease)
    assert lease.pilot_id == 42
    assert lease.access_token == "valid_access_token_abc"
    assert await manager.get_access_token() == "valid_access_token_abc"
    assert not route.called
    model.update_token.assert_not_called()


@pytest.mark.asyncio
@respx.mock
async def test_round_robin_rotation_across_signed_in_admins() -> None:
    """Multiple valid signed-in admins are rotated round-robin, skipping invalid/pending rows."""
    records = [
        _make_record(pilot_id=10, access_token="tok_admin_10"),
        _make_record(pilot_id=20, access_token="tok_admin_20", is_valid=False, invalid_reason="revoked"),
        _make_record(pilot_id=30, access_token="pending:st:ver", refresh_token=""),
        _make_record(pilot_id=40, access_token="tok_admin_40"),
        _make_record(pilot_id=50, access_token="tok_admin_50"),
    ]
    model = InMemoryTokenModel(records)
    manager = TokenManager(token_model=model)  # type: ignore[arg-type]

    leases = [await manager.get_next_token() for _ in range(6)]
    assert [(lease.pilot_id, lease.access_token) for lease in leases] == [
        (10, "tok_admin_10"),
        (40, "tok_admin_40"),
        (50, "tok_admin_50"),
        (10, "tok_admin_10"),
        (40, "tok_admin_40"),
        (50, "tok_admin_50"),
    ]


# =========================================================================
# AC 2: Expiring token triggers refresh call and updates MySQL atomically
# =========================================================================


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(
    "expires_delta",
    [
        timedelta(seconds=30),   # Within 60s buffer
        timedelta(seconds=-15),  # Already expired
    ],
)
async def test_expiring_or_expired_token_refreshes_and_persists(
    expires_delta: timedelta,
) -> None:
    """AC 2: Token within 60s of expiry or expired triggers refresh_token grant and updates DB."""
    record = _make_record(pilot_id=15, expires_delta=expires_delta)
    model = InMemoryTokenModel([record])
    manager = TokenManager(token_model=model, client_id="ifc_CGrQ_test")  # type: ignore[arg-type]

    route = respx.post(IF_TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "new_access_token_999",
                "refresh_token": "new_refresh_token_888",
                "expires_in": 3600,
                "token_type": "Bearer",
                "scope": "openid profile offline_access live:aircraft.read",
            },
        )
    )

    before_call = datetime.now(UTC)
    lease = await manager.get_next_token()
    after_call = datetime.now(UTC)

    assert lease.pilot_id == 15
    assert lease.access_token == "new_access_token_999"
    assert route.called
    assert route.call_count == 1

    request_content = route.calls[0].request.content.decode("utf-8")
    assert "grant_type=refresh_token" in request_content
    assert "refresh_token=valid_refresh_token_xyz" in request_content
    assert "client_id=ifc_CGrQ_test" in request_content

    model.update_token.assert_awaited_once()
    call_kwargs = model.update_token.call_args.kwargs
    assert call_kwargs["pilot_id"] == 15
    assert call_kwargs["access_token"] == "new_access_token_999"
    assert call_kwargs["refresh_token"] == "new_refresh_token_888"
    assert call_kwargs["scope"] == "openid profile offline_access live:aircraft.read"

    persisted_expires = call_kwargs["expires_at"]
    assert persisted_expires.tzinfo == UTC
    assert (
        before_call + timedelta(seconds=3595)
        <= persisted_expires
        <= after_call + timedelta(seconds=3605)
    )


@pytest.mark.asyncio
@respx.mock
async def test_refresh_preserves_existing_refresh_token_and_scope_when_omitted() -> None:
    """If upstream omits refresh_token or scope on refresh, existing values are preserved."""
    record = _make_record(
        pilot_id=99,
        expires_delta=timedelta(seconds=10),
        scope="openid offline_access",
    )
    model = InMemoryTokenModel([record])
    manager = TokenManager(token_model=model)  # type: ignore[arg-type]

    route = respx.post(IF_TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "rotated_access_only",
                "expires_in": 1800,
            },
        )
    )

    token = await manager.get_access_token(pilot_id=99)

    assert token == "rotated_access_only"
    assert route.called
    request_content = route.calls[0].request.content.decode("utf-8")
    assert "client_id=" not in request_content

    call_kwargs = model.update_token.call_args.kwargs
    assert call_kwargs["refresh_token"] == "valid_refresh_token_xyz"
    assert call_kwargs["scope"] == "openid offline_access"


# =========================================================================
# AC 3: Invalid refresh token marks admin invalid & fails over; raises when none left
# =========================================================================


@pytest.mark.asyncio
@respx.mock
async def test_invalid_grant_marks_admin_invalid_and_fails_over_to_next_admin() -> None:
    """When one admin's refresh token is revoked, mark it invalid and use the next valid admin."""
    bad_admin = _make_record(
        pilot_id=10,
        expires_delta=timedelta(seconds=-5),
        refresh_token="super_secret_revoked_refresh_token",
    )
    good_admin = _make_record(
        pilot_id=20,
        access_token="healthy_admin_20_token",
        expires_delta=timedelta(minutes=15),
    )
    model = InMemoryTokenModel([bad_admin, good_admin])
    manager = TokenManager(token_model=model)  # type: ignore[arg-type]

    respx.post(IF_TOKEN_URL).mock(
        return_value=httpx.Response(
            400,
            json={
                "error": "invalid_grant",
                "error_description": "The refresh token is invalid or has been revoked.",
            },
        )
    )

    lease = await manager.get_next_token()

    assert lease.pilot_id == 20
    assert lease.access_token == "healthy_admin_20_token"

    model.mark_invalid.assert_awaited_once()
    inv_pilot_id, inv_reason = model.mark_invalid.call_args[0]
    assert inv_pilot_id == 10
    assert "invalid_grant" in inv_reason
    assert "super_secret_revoked_refresh_token" not in inv_reason
    assert model.records[10].is_valid is False


@pytest.mark.asyncio
@respx.mock
async def test_all_admins_invalid_raises_descriptive_if_live_auth_error() -> None:
    """AC 3: If all signed-in admins fail with invalid_grant, raise descriptive IFLiveAuthError."""
    record = _make_record(
        pilot_id=10,
        expires_delta=timedelta(seconds=-5),
        refresh_token="super_secret_revoked_refresh_token",
    )
    model = InMemoryTokenModel([record])
    manager = TokenManager(token_model=model)  # type: ignore[arg-type]

    respx.post(IF_TOKEN_URL).mock(
        return_value=httpx.Response(
            400,
            json={
                "error": "invalid_grant",
                "error_description": "The refresh token is invalid or has been revoked.",
            },
        )
    )

    with pytest.raises(IFLiveAuthError) as exc_info:
        await manager.get_next_token()

    msg = str(exc_info.value)
    assert "No valid Infinite Flight OAuth tokens" in msg or "invalid_grant" in msg
    assert "super_secret_revoked_refresh_token" not in msg
    assert model.records[10].is_valid is False


@pytest.mark.asyncio
@respx.mock
async def test_targeted_pilot_invalid_grant_raises_descriptive_error() -> None:
    """Targeting a specific pilot_id with revoked refresh_token marks invalid and raises IFLiveAuthError."""
    record = _make_record(
        pilot_id=7,
        expires_delta=timedelta(seconds=-5),
        refresh_token="secret_revoked_7",
    )
    model = InMemoryTokenModel([record])
    manager = TokenManager(token_model=model)  # type: ignore[arg-type]

    respx.post(IF_TOKEN_URL).mock(
        return_value=httpx.Response(
            400,
            json={
                "error": "invalid_grant",
                "error_description": "Token revoked.",
            },
        )
    )

    with pytest.raises(IFLiveAuthError) as exc_info:
        await manager.get_access_token(pilot_id=7)

    assert "invalid_grant" in str(exc_info.value)
    assert "secret_revoked_7" not in str(exc_info.value)
    assert exc_info.value.error_code == "invalid_grant"
    assert exc_info.value.status_code == 400
    assert exc_info.value.pilot_id == 7
    assert model.records[7].is_valid is False


@pytest.mark.asyncio
@respx.mock
async def test_transient_503_does_not_mark_admin_permanently_invalid() -> None:
    """Transient 503 outage raises/fails over without permanently marking admin is_valid=False."""
    record = _make_record(pilot_id=10, expires_delta=timedelta(seconds=0))
    model = InMemoryTokenModel([record])
    manager = TokenManager(token_model=model)  # type: ignore[arg-type]

    respx.post(IF_TOKEN_URL).mock(return_value=httpx.Response(503, text="Service Unavailable"))

    with pytest.raises(IFLiveAuthError):
        await manager.get_access_token(pilot_id=10)

    model.mark_invalid.assert_not_called()
    assert model.records[10].is_valid is True


@pytest.mark.asyncio
@respx.mock
async def test_network_timeout_raises_if_live_auth_error() -> None:
    """Network/timeout exception from httpx raises descriptive IFLiveAuthError."""
    record = _make_record(pilot_id=10, expires_delta=timedelta(seconds=0))
    model = InMemoryTokenModel([record])
    manager = TokenManager(token_model=model)  # type: ignore[arg-type]

    respx.post(IF_TOKEN_URL).mock(side_effect=httpx.ReadTimeout("timed out"))

    with pytest.raises(IFLiveAuthError, match="Failed to reach Infinite Flight Auth"):
        await manager.get_access_token(pilot_id=10)

    model.mark_invalid.assert_not_called()


@pytest.mark.asyncio
@respx.mock
async def test_malformed_token_response_raises_if_live_auth_error() -> None:
    """Missing access_token in 200 response raises IFLiveAuthError."""
    record = _make_record(pilot_id=10, expires_delta=timedelta(seconds=0))
    model = InMemoryTokenModel([record])
    manager = TokenManager(token_model=model)  # type: ignore[arg-type]

    respx.post(IF_TOKEN_URL).mock(
        return_value=httpx.Response(200, json={"token_type": "Bearer"})
    )

    with pytest.raises(IFLiveAuthError, match="missing 'access_token'"):
        await manager.get_access_token(pilot_id=10)


@pytest.mark.asyncio
async def test_empty_pool_raises_if_live_auth_error() -> None:
    """Empty token pool raises descriptive IFLiveAuthError."""
    model = InMemoryTokenModel([])
    manager = TokenManager(token_model=model)  # type: ignore[arg-type]

    with pytest.raises(IFLiveAuthError, match="No valid Infinite Flight OAuth tokens"):
        await manager.get_next_token()


@pytest.mark.asyncio
async def test_pending_token_record_raises_if_live_auth_error() -> None:
    """Pending PKCE record targeted directly raises descriptive IFLiveAuthError."""
    record = _make_record(pilot_id=10, access_token="pending:state123:verifier456", refresh_token="")
    model = InMemoryTokenModel([record])
    manager = TokenManager(token_model=model)  # type: ignore[arg-type]

    with pytest.raises(IFLiveAuthError, match="pending"):
        await manager.get_access_token(pilot_id=10)


@pytest.mark.asyncio
async def test_empty_refresh_token_marks_invalid_and_raises() -> None:
    """Expired token with empty refresh_token marks record invalid and raises IFLiveAuthError."""
    record = _make_record(pilot_id=10, expires_delta=timedelta(seconds=-10), refresh_token="")
    model = InMemoryTokenModel([record])
    manager = TokenManager(token_model=model)  # type: ignore[arg-type]

    with pytest.raises(IFLiveAuthError, match="Missing refresh_token"):
        await manager.get_access_token(pilot_id=10)

    assert model.records[10].is_valid is False


@pytest.mark.asyncio
async def test_get_pool_status_sanitizes_tokens() -> None:
    """get_pool_status exposes validity metadata without leaking raw access or refresh tokens."""
    records = [
        _make_record(pilot_id=10, access_token="secret_tok_10", refresh_token="secret_ref_10"),
        _make_record(
            pilot_id=20,
            access_token="secret_tok_20",
            refresh_token="secret_ref_20",
            is_valid=False,
            invalid_reason="invalid_grant",
        ),
    ]
    model = InMemoryTokenModel(records)
    manager = TokenManager(token_model=model)  # type: ignore[arg-type]

    status = await manager.get_pool_status()

    assert len(status) == 2
    assert status[0]["pilot_id"] == 10
    assert status[0]["is_valid"] is True
    assert status[1]["pilot_id"] == 20
    assert status[1]["is_valid"] is False
    assert status[1]["invalid_reason"] == "invalid_grant"
    serialized = str(status)
    assert "secret_tok_" not in serialized
    assert "secret_ref_" not in serialized


# =========================================================================
# Concurrency & Double-Checked Locking
# =========================================================================


@pytest.mark.asyncio
@respx.mock
async def test_concurrent_refresh_executes_only_once() -> None:
    """Multiple concurrent callers on an expiring token trigger only a single refresh HTTP call."""
    record = _make_record(pilot_id=10, expires_delta=timedelta(seconds=5))
    model = InMemoryTokenModel([record])
    manager = TokenManager(token_model=model)  # type: ignore[arg-type]

    async def slow_token_response(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.05)
        return httpx.Response(
            200,
            json={
                "access_token": "concurrent_refreshed_token",
                "refresh_token": "concurrent_new_refresh",
                "expires_in": 3600,
                "scope": "openid profile offline_access",
            },
        )

    route = respx.post(IF_TOKEN_URL).mock(side_effect=slow_token_response)

    results = await asyncio.gather(*(manager.get_access_token(pilot_id=10) for _ in range(5)))

    assert results == ["concurrent_refreshed_token"] * 5
    assert route.call_count == 1
    assert model.update_token.await_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_refresh_includes_client_secret_when_configured() -> None:
    """Confidential OAuth clients send client_secret in grant_type=refresh_token form body."""
    record = _make_record(pilot_id=10, expires_delta=timedelta(seconds=5))
    model = InMemoryTokenModel([record])
    manager = TokenManager(
        token_model=model,  # type: ignore[arg-type]
        client_id="ifc_confidential",
        client_secret="super_secret_value",
    )

    captured_body: dict[str, str] = {}

    def capture_request(request: httpx.Request) -> httpx.Response:
        from urllib.parse import parse_qs

        parsed = parse_qs(request.content.decode())
        captured_body.update({k: v[0] for k, v in parsed.items()})
        return httpx.Response(
            200,
            json={
                "access_token": "new_conf_token",
                "refresh_token": "new_conf_refresh",
                "expires_in": 1800,
                "scope": "openid profile offline_access",
            },
        )

    respx.post(IF_TOKEN_URL).mock(side_effect=capture_request)

    token = await manager.get_access_token(pilot_id=10)
    assert token == "new_conf_token"
    assert captured_body["client_id"] == "ifc_confidential"
    assert captured_body["client_secret"] == "super_secret_value"
    assert captured_body["grant_type"] == "refresh_token"


@pytest.mark.asyncio
async def test_concurrent_get_next_token_rotates_round_robin() -> None:
    """Concurrent get_next_token calls under asyncio.gather distribute across all valid admins."""
    records = [
        _make_record(pilot_id=1, expires_delta=timedelta(minutes=30)),
        _make_record(pilot_id=422, expires_delta=timedelta(minutes=30)),
        _make_record(pilot_id=967, expires_delta=timedelta(minutes=30)),
    ]
    model = InMemoryTokenModel(records)
    manager = TokenManager(token_model=model)  # type: ignore[arg-type]

    leases = await asyncio.gather(*(manager.get_next_token() for _ in range(6)))
    assert [lease.pilot_id for lease in leases] == [1, 422, 967, 1, 422, 967]


@pytest.mark.asyncio
async def test_mark_rate_limited_skips_cooled_down_admin() -> None:
    """Rate-limited pilot_id is skipped until its cooldown expires."""
    records = [
        _make_record(pilot_id=1, expires_delta=timedelta(minutes=30)),
        _make_record(pilot_id=422, expires_delta=timedelta(minutes=30)),
        _make_record(pilot_id=967, expires_delta=timedelta(minutes=30)),
    ]
    model = InMemoryTokenModel(records)
    manager = TokenManager(token_model=model)  # type: ignore[arg-type]

    manager.mark_rate_limited(1, 60.0)
    leases = [await manager.get_next_token() for _ in range(4)]
    assert [lease.pilot_id for lease in leases] == [422, 967, 422, 967]


@pytest.mark.asyncio
@respx.mock
async def test_server_token_provider_caches_and_refreshes_before_expiry() -> None:
    """ServerTokenProvider caches client_credentials token and refreshes within buffer."""
    from app.services.token_manager import ServerTokenProvider

    now = 1000.0

    def clock() -> float:
        return now

    token_calls = 0

    def handle_token(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        token_calls += 1
        body = request.content.decode("utf-8")
        assert "grant_type=client_credentials" in body
        assert "client_id=s2s-client" in body
        assert "client_secret=s2s-secret" in body
        assert "scope=" not in body
        return httpx.Response(
            200,
            json={"access_token": f"s2s_tok_{token_calls}", "expires_in": 1800},
        )

    respx.post(IF_TOKEN_URL).mock(side_effect=handle_token)
    provider = ServerTokenProvider(
        client_id="s2s-client",
        client_secret="s2s-secret",
        refresh_buffer_seconds=60,
        clock=clock,
    )

    assert await provider.get_token() == "s2s_tok_1"
    now += 1700.0  # 100s remaining > 60s buffer -> still cached
    assert await provider.get_token() == "s2s_tok_1"
    assert token_calls == 1

    now += 50.0  # 50s remaining < 60s buffer -> pre-expiry refresh
    assert await provider.get_token() == "s2s_tok_2"
    assert token_calls == 2


@pytest.mark.asyncio
@respx.mock
async def test_server_token_provider_raises_if_live_auth_error_on_failure() -> None:
    """ServerTokenProvider raises IFLiveAuthError on non-200 /connect/token responses."""
    from app.services.token_manager import ServerTokenProvider

    respx.post(IF_TOKEN_URL).mock(
        return_value=httpx.Response(401, json={"error": "invalid_client"})
    )
    provider = ServerTokenProvider(client_id="bad-id", client_secret="bad-secret")
    with pytest.raises(IFLiveAuthError):
        await provider.get_token()


def test_request_log_forgets_calls_older_than_a_minute(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import token_manager as module

    module.reset_request_log()
    now = 1000.0
    monkeypatch.setattr("app.services.token_manager.time.monotonic", lambda: now)
    manager = TokenManager(InMemoryTokenModel())  # type: ignore[arg-type]
    manager.record_request(1)
    now = 1030.0
    manager.record_request(1)
    now = 1061.0
    assert manager.requests_last_minute() == {1: 1}
