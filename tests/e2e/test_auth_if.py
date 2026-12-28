"""End-to-End tests for Admin PKCE OAuth & Pool Status endpoints (TASK-2.5)."""

import base64
import hashlib
import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import respx
from fastapi.security import HTTPAuthorizationCredentials
from httpx import ASGITransport, AsyncClient

from app.api.v1.auth import (
    PendingPKCEStore,
    get_history_db,
    get_pending_pkce_store,
    get_token_manager,
    get_token_model,
)
from app.config import Settings
from app.core.security import get_current_token
from app.main import create_app
from app.models.oauth import OAuthTokenRecord, normalize_utc_datetime
from app.services.token_manager import TokenManager, reset_request_log

IF_TOKEN_URL = "https://api.infiniteflight.com/auth/v2/connect/token"


class InMemoryTokenModel:
    """In-memory implementation of IFLiveTokensModel for E2E auth testing."""

    def __init__(self) -> None:
        self.rows: dict[int, dict[str, Any]] = {}

    async def get_by_pilot_id(self, pilot_id: int) -> dict[str, Any] | None:
        row = self.rows.get(pilot_id)
        return dict(row) if row is not None else None

    async def get_valid_tokens(self) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in sorted(self.rows.values(), key=lambda r: r["pilot_id"])
            if row["is_valid"] and not str(row["access_token"]).startswith("pending:")
        ]

    async def list_all_tokens(self) -> list[dict[str, Any]]:
        return [dict(row) for row in sorted(self.rows.values(), key=lambda r: r["pilot_id"])]

    async def get_pending_by_state(self, state: str) -> dict[str, Any] | None:
        for row in self.rows.values():
            token = str(row.get("access_token", ""))
            parts = token.split(":", 2)
            if len(parts) == 3 and parts[0] == "pending" and secrets.compare_digest(parts[1], state):
                return dict(row)
        return None

    async def set_pending(self, pilot_id: int, state: str, verifier: str) -> int:
        now = datetime.now(UTC)
        self.rows[pilot_id] = {
            "pilot_id": pilot_id,
            "access_token": f"pending:{state}:{verifier}",
            "refresh_token": "",
            "expires_at": now,
            "scope": "",
            "if_user_id": None,
            "is_valid": True,
            "invalid_reason": None,
            "created_at": now,
            "updated_at": now,
        }
        return 1

    async def save_token(
        self,
        pilot_id: int,
        access_token: str,
        refresh_token: str,
        expires_at: Any,
        scope: str,
        if_user_id: str | None = None,
    ) -> int:
        now = datetime.now(UTC)
        self.rows[pilot_id] = {
            "pilot_id": pilot_id,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_at": normalize_utc_datetime(expires_at),
            "scope": scope,
            "if_user_id": if_user_id,
            "is_valid": True,
            "invalid_reason": None,
            "created_at": self.rows.get(pilot_id, {}).get("created_at", now),
            "updated_at": now,
        }
        return 1

    async def get_token_record(self, pilot_id: int) -> OAuthTokenRecord | None:
        row = await self.get_by_pilot_id(pilot_id)
        if row is None:
            return None
        return OAuthTokenRecord.model_validate(row)


def _make_settings(*, if_client_id: str | None = "oryxgate_test_client") -> Settings:
    return Settings(
        gateway_api_tokens="gw_token_alpha,gw_token_ops",
        admin_api_tokens="admin_token_master",
        if_login_api_tokens="gw_token_ops",
        if_api_key="if_test_api_key",
        if_organization_id="e9b25123-0000-0000-0000-000000000000",
        if_client_id=if_client_id,
        cc_api_key="cc_test_api_key",
        cc_api_base_url="https://crew.qatarairwaysvirtual.com/api",
        db_host="127.0.0.1",
        db_user="test_user",
        db_password="test_password",
        db_name="test_db",
        _env_file=None,
    )


@pytest.fixture
def token_model() -> InMemoryTokenModel:
    return InMemoryTokenModel()


@pytest.fixture
def pending_store() -> PendingPKCEStore:
    return PendingPKCEStore()


@pytest.fixture
async def if_auth_client(
    token_model: InMemoryTokenModel,
    pending_store: PendingPKCEStore,
) -> AsyncIterator[AsyncClient]:
    settings = _make_settings()
    app = create_app(settings=settings)
    manager = TokenManager(
        token_model,  # type: ignore[arg-type]
        client_id=settings.if_client_id,
        auth_base_url=settings.if_auth_base_url,
    )
    app.dependency_overrides[get_token_model] = lambda: token_model
    app.dependency_overrides[get_token_manager] = lambda: manager
    app.dependency_overrides[get_pending_pkce_store] = lambda: pending_store

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        client.manager = manager  # type: ignore[attr-defined]
        yield client


# =============================================================================
# 1. GET /api/v1/auth/if/login
# =============================================================================


async def test_if_login_requires_admin_auth(if_auth_client: AsyncClient) -> None:
    """Missing token returns 401 and non-admin gateway token returns 403."""
    no_auth = await if_auth_client.get("/api/v1/auth/if/login", params={"pilot_id": 10})
    assert no_auth.status_code == 401

    gw_auth = await if_auth_client.get(
        "/api/v1/auth/if/login",
        params={"pilot_id": 10},
        headers={"Authorization": "Bearer gw_token_alpha"},
    )
    assert gw_auth.status_code == 403


async def test_if_login_validates_pilot_id(if_auth_client: AsyncClient) -> None:
    """Missing or non-positive pilot_id returns 422 validation error."""
    resp_missing = await if_auth_client.get(
        "/api/v1/auth/if/login",
        headers={"Authorization": "Bearer admin_token_master"},
    )
    assert resp_missing.status_code == 422

    resp_zero = await if_auth_client.get(
        "/api/v1/auth/if/login",
        params={"pilot_id": 0},
        headers={"Authorization": "Bearer admin_token_master"},
    )
    assert resp_zero.status_code == 422


async def test_if_login_missing_client_id_returns_503(token_model: InMemoryTokenModel) -> None:
    """Missing IF_CLIENT_ID configuration returns 503 Service Unavailable."""
    app = create_app(settings=_make_settings(if_client_id=None))
    app.dependency_overrides[get_token_model] = lambda: token_model

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        resp = await client.get(
            "/api/v1/auth/if/login",
            params={"pilot_id": 10},
            headers={"Authorization": "Bearer admin_token_master"},
        )
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "SERVICE_UNAVAILABLE"


async def test_if_login_generates_pkce_and_stores_pending(
    if_auth_client: AsyncClient,
    token_model: InMemoryTokenModel,
    pending_store: PendingPKCEStore,
) -> None:
    """Login generates S256 PKCE challenge, stages pending state, and returns authorize URL."""
    resp = await if_auth_client.get(
        "/api/v1/auth/if/login",
        params={"pilot_id": 42},
        headers={"Authorization": "Bearer admin_token_master"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    data = body["data"]
    assert data["pilot_id"] == 42
    state = data["state"]
    auth_url = data["authorization_url"]

    pending = pending_store.peek(state)
    assert pending is not None
    assert pending.pilot_id == 42
    assert pending.state == state
    assert pending.verifier
    assert await token_model.get_by_pilot_id(42) is None

    parsed = urlparse(auth_url)
    assert parsed.scheme == "https"
    assert parsed.netloc == "api.infiniteflight.com"
    assert parsed.path == "/auth/v2/connect/authorize"
    qs = parse_qs(parsed.query)
    assert qs["client_id"] == ["oryxgate_test_client"]
    assert qs["response_type"] == ["code"]
    assert qs["state"] == [state]
    assert qs["code_challenge_method"] == ["S256"]
    assert qs["redirect_uri"] == ["http://testserver/api/v1/auth/if/callback"]

    expected_challenge = (
        base64.urlsafe_b64encode(
            hashlib.sha256(pending.verifier.encode("ascii")).digest()
        )
        .rstrip(b"=")
        .decode("ascii")
    )
    assert qs["code_challenge"] == [expected_challenge]


async def test_if_login_does_not_overwrite_existing_valid_token(
    if_auth_client: AsyncClient,
    token_model: InMemoryTokenModel,
) -> None:
    """Wrong or abandoned /login must not clobber an existing active admin token row."""
    await token_model.save_token(
        pilot_id=10,
        access_token="active_access_tok_10",
        refresh_token="active_refresh_tok_10",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        scope="openid profile offline_access",
        if_user_id="if-user-uuid-10",
    )

    resp = await if_auth_client.get(
        "/api/v1/auth/if/login",
        params={"pilot_id": 10},
        headers={"Authorization": "Bearer admin_token_master"},
    )
    assert resp.status_code == 200

    # Active token row remains intact and admin stays in rotation pool
    stored = await token_model.get_by_pilot_id(10)
    assert stored is not None
    assert stored["access_token"] == "active_access_tok_10"
    assert stored["refresh_token"] == "active_refresh_tok_10"
    assert stored["is_valid"] is True

    status_resp = await if_auth_client.get(
        "/api/v1/auth/if/status",
        headers={"Authorization": "Bearer admin_token_master"},
    )
    assert status_resp.status_code == 200
    status_data = status_resp.json()["data"]
    assert status_data["valid_admins"] == 1
    assert status_data["effective_rpm_limit"] == 20


async def test_if_login_redirect_true_returns_307(if_auth_client: AsyncClient) -> None:
    """Setting redirect=true returns a 307 redirect to Infinite Flight Connect."""
    resp = await if_auth_client.get(
        "/api/v1/auth/if/login",
        params={"pilot_id": 42, "redirect": "true"},
        headers={"Authorization": "Bearer admin_token_master"},
        follow_redirects=False,
    )
    assert resp.status_code == 307
    assert resp.headers["location"].startswith(
        "https://api.infiniteflight.com/auth/v2/connect/authorize?"
    )


# =============================================================================
# 2. GET /api/v1/auth/if/callback
# =============================================================================


@respx.mock
async def test_if_callback_exchanges_code_and_activates_admin(
    if_auth_client: AsyncClient,
    token_model: InMemoryTokenModel,
    pending_store: PendingPKCEStore,
) -> None:
    """Full PKCE flow persists token with is_valid=True and updates pool status."""
    login_resp = await if_auth_client.get(
        "/api/v1/auth/if/login",
        params={"pilot_id": 10},
        headers={"Authorization": "Bearer admin_token_master"},
    )
    state = login_resp.json()["data"]["state"]
    pending_flow = pending_store.peek(state)
    assert pending_flow is not None
    verifier = pending_flow.verifier

    route = respx.post(IF_TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "secret_access_tok_10",
                "refresh_token": "secret_refresh_tok_10",
                "expires_in": 3600,
                "token_type": "Bearer",
                "scope": "openid profile offline_access",
                "sub": "if-user-uuid-10",
            },
        )
    )

    cb_resp = await if_auth_client.get(
        "/api/v1/auth/if/callback",
        params={"code": "auth_code_xyz", "state": state},
    )
    assert cb_resp.status_code == 200
    assert route.called
    sent_form = parse_qs(route.calls[0].request.content.decode("utf-8"))
    assert sent_form["grant_type"] == ["authorization_code"]
    assert sent_form["code"] == ["auth_code_xyz"]
    assert sent_form["code_verifier"] == [verifier]
    assert sent_form["client_id"] == ["oryxgate_test_client"]
    assert sent_form["redirect_uri"] == ["http://testserver/api/v1/auth/if/callback"]

    cb_body = cb_resp.json()
    assert cb_body["success"] is True
    assert cb_body["data"]["pilot_id"] == 10
    assert cb_body["data"]["if_user_id"] == "if-user-uuid-10"
    assert cb_body["data"]["is_valid"] is True
    assert "secret_access_tok_10" not in cb_resp.text
    assert "secret_refresh_tok_10" not in cb_resp.text

    stored = await token_model.get_by_pilot_id(10)
    assert stored is not None
    assert stored["access_token"] == "secret_access_tok_10"
    assert stored["refresh_token"] == "secret_refresh_tok_10"
    assert stored["is_valid"] is True

    # Verify status endpoint reflects the active admin
    status_resp = await if_auth_client.get(
        "/api/v1/auth/if/status",
        headers={"Authorization": "Bearer admin_token_master"},
    )
    assert status_resp.status_code == 200
    status_data = status_resp.json()["data"]
    assert status_data["valid_admins"] == 1
    assert status_data["total_admins"] == 1
    assert status_data["effective_rpm_limit"] == 20
    assert "secret_access_tok_10" not in status_resp.text
    assert "secret_refresh_tok_10" not in status_resp.text


async def test_if_callback_invalid_state_returns_400(if_auth_client: AsyncClient) -> None:
    """Unknown state parameter is rejected with 400 Bad Request."""
    resp = await if_auth_client.get(
        "/api/v1/auth/if/callback",
        params={"code": "some_code", "state": "nonexistent_state"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "BAD_REQUEST"


async def test_if_callback_expired_state_returns_400(
    if_auth_client: AsyncClient,
    pending_store: PendingPKCEStore,
) -> None:
    """Pending PKCE state older than 15 minutes is rejected with 400 Bad Request."""
    pending_store.create(
        pilot_id=99,
        state="stale_state",
        verifier="stale_verifier",
        created_at=datetime.now(UTC) - timedelta(minutes=20),
    )

    resp = await if_auth_client.get(
        "/api/v1/auth/if/callback",
        params={"code": "some_code", "state": "stale_state"},
    )
    assert resp.status_code == 400
    assert "expired" in resp.json()["error"]["message"].lower()


@respx.mock
async def test_if_callback_state_is_single_use(
    if_auth_client: AsyncClient,
) -> None:
    """Replaying a consumed PKCE state on /callback is rejected with 400 Bad Request."""
    login_resp = await if_auth_client.get(
        "/api/v1/auth/if/login",
        params={"pilot_id": 15},
        headers={"Authorization": "Bearer admin_token_master"},
    )
    state = login_resp.json()["data"]["state"]

    respx.post(IF_TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "access_tok_15",
                "refresh_token": "refresh_tok_15",
                "expires_in": 3600,
                "token_type": "Bearer",
                "scope": "openid profile offline_access",
                "sub": "if-user-uuid-15",
            },
        )
    )

    first = await if_auth_client.get(
        "/api/v1/auth/if/callback",
        params={"code": "auth_code_15", "state": state},
    )
    assert first.status_code == 200

    replay = await if_auth_client.get(
        "/api/v1/auth/if/callback",
        params={"code": "auth_code_15", "state": state},
    )
    assert replay.status_code == 400
    assert replay.json()["error"]["code"] == "BAD_REQUEST"


async def test_if_callback_missing_params_or_provider_error_returns_400(
    if_auth_client: AsyncClient,
) -> None:
    """Missing code/state or OAuth error param returns 400 Bad Request."""
    missing = await if_auth_client.get("/api/v1/auth/if/callback", params={"state": "abc"})
    assert missing.status_code == 400

    denied = await if_auth_client.get(
        "/api/v1/auth/if/callback",
        params={"error": "access_denied", "error_description": "User denied access"},
    )
    assert denied.status_code == 400
    assert "User denied access" in denied.json()["error"]["message"]


@respx.mock
async def test_if_callback_upstream_failure_returns_502(
    if_auth_client: AsyncClient,
) -> None:
    """Upstream /connect/token error returns 502 Bad Gateway."""
    login_resp = await if_auth_client.get(
        "/api/v1/auth/if/login",
        params={"pilot_id": 12},
        headers={"Authorization": "Bearer admin_token_master"},
    )
    state = login_resp.json()["data"]["state"]

    respx.post(IF_TOKEN_URL).mock(
        return_value=httpx.Response(
            400,
            json={"error": "invalid_grant", "error_description": "Authorization code expired"},
        )
    )

    resp = await if_auth_client.get(
        "/api/v1/auth/if/callback",
        params={"code": "bad_code", "state": state},
    )
    assert resp.status_code == 502
    assert resp.json()["error"]["code"] == "BAD_GATEWAY"


# =============================================================================
# 3. GET /api/v1/auth/if/status
# =============================================================================


async def test_if_status_auth_and_non_exposure(
    if_auth_client: AsyncClient,
    token_model: InMemoryTokenModel,
) -> None:
    """Status requires admin scope and reports pool counts without leaking raw tokens."""
    no_auth = await if_auth_client.get("/api/v1/auth/if/status")
    assert no_auth.status_code == 401

    gw_auth = await if_auth_client.get(
        "/api/v1/auth/if/status",
        headers={"Authorization": "Bearer gw_token_alpha"},
    )
    assert gw_auth.status_code == 403

    future = datetime.now(UTC) + timedelta(hours=1)
    past = datetime.now(UTC) - timedelta(hours=1)
    token_model.rows[1] = {
        "pilot_id": 1,
        "access_token": "raw_secret_access_1",
        "refresh_token": "raw_secret_refresh_1",
        "expires_at": future,
        "scope": "openid",
        "if_user_id": "uuid-1",
        "is_valid": True,
        "invalid_reason": None,
        "created_at": past,
        "updated_at": past,
    }
    token_model.rows[2] = {
        "pilot_id": 2,
        "access_token": "raw_secret_access_2",
        "refresh_token": "raw_secret_refresh_2",
        "expires_at": past,
        "scope": "openid",
        "if_user_id": "uuid-2",
        "is_valid": False,
        "invalid_reason": "invalid_grant",
        "created_at": past,
        "updated_at": past,
    }
    await token_model.set_pending(pilot_id=3, state="pending_st", verifier="pending_ver")

    resp = await if_auth_client.get(
        "/api/v1/auth/if/status",
        headers={"Authorization": "Bearer admin_token_master"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    data = body["data"]
    assert data["valid_admins"] == 1
    assert data["total_admins"] == 3
    assert data["effective_rpm_limit"] == 20
    assert len(data["admins"]) == 3

    for admin in data["admins"]:
        assert "access_token" not in admin
        assert "refresh_token" not in admin

    assert "raw_secret_access_1" not in resp.text
    assert "raw_secret_refresh_1" not in resp.text
    assert "raw_secret_access_2" not in resp.text
    assert "raw_secret_refresh_2" not in resp.text
    assert "pending_ver" not in resp.text


@respx.mock
async def test_if_login_requests_live_org_scopes_and_callback_sends_client_secret(
    token_model: InMemoryTokenModel,
    pending_store: PendingPKCEStore,
) -> None:
    """Login requests live:* org scopes, and callback includes client_secret when configured."""
    from pydantic import SecretStr

    conf_settings = _make_settings().model_copy(
        update={"if_client_secret": SecretStr("conf_secret_123")}
    )
    app = create_app(settings=conf_settings)
    app.dependency_overrides[get_token_model] = lambda: token_model
    app.dependency_overrides[get_pending_pkce_store] = lambda: pending_store

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        login_resp = await client.get(
            "/api/v1/auth/if/login",
            params={"pilot_id": 77},
            headers={"Authorization": "Bearer admin_token_master"},
        )
        assert login_resp.status_code == 200
        auth_url = login_resp.json()["data"]["authorization_url"]
        query = parse_qs(urlparse(auth_url).query)
        scopes = set(query["scope"][0].split())
        assert {
            "openid",
            "profile",
            "offline_access",
            "live:organizations.read",
            "live:aircraft.read",
            "live:schedules.read",
            "live:members.read",
        }.issubset(scopes)

        state = login_resp.json()["data"]["state"]
        captured_form: dict[str, str] = {}

        def capture_token(request: httpx.Request) -> httpx.Response:
            parsed = parse_qs(request.content.decode())
            captured_form.update({k: v[0] for k, v in parsed.items()})
            return httpx.Response(
                200,
                json={
                    "access_token": "access_conf_77",
                    "refresh_token": "refresh_conf_77",
                    "expires_in": 1800,
                    "scope": "openid profile offline_access live:organizations.read",
                },
            )

        respx.post(IF_TOKEN_URL).mock(side_effect=capture_token)

        cb_resp = await client.get(
            "/api/v1/auth/if/callback",
            params={"code": "auth_code_77", "state": state},
        )
        assert cb_resp.status_code == 200
        assert captured_form["client_secret"] == "conf_secret_123"


# =============================================================================
# GATE-9: the narrow if_login scope, signing in again, use and cooldowns
# =============================================================================

OPS = {"Authorization": "Bearer gw_token_ops"}


def _broken_row(pilot_id: int) -> dict[str, Any]:
    past = datetime.now(UTC) - timedelta(hours=1)
    return {
        "pilot_id": pilot_id,
        "access_token": "old_access",
        "refresh_token": "old_refresh",
        "expires_at": past,
        "scope": "openid",
        "if_user_id": "uuid-7",
        "is_valid": False,
        "invalid_reason": "invalid_grant",
        "created_at": past,
        "updated_at": past,
    }


@respx.mock
async def test_if_login_token_signs_a_broken_admin_in_again(
    if_auth_client: AsyncClient,
    token_model: InMemoryTokenModel,
) -> None:
    token_model.rows[7] = _broken_row(7)
    respx.post(IF_TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={"access_token": "new_access", "refresh_token": "new_refresh", "expires_in": 1800},
        )
    )

    login = await if_auth_client.get("/api/v1/auth/if/login", params={"pilot_id": 7}, headers=OPS)
    assert login.status_code == 200
    callback = await if_auth_client.get(
        "/api/v1/auth/if/callback",
        params={"code": "abc", "state": login.json()["data"]["state"]},
    )
    assert callback.status_code == 200

    status = await if_auth_client.get("/api/v1/auth/if/status", headers=OPS)
    (admin,) = status.json()["data"]["admins"]
    assert admin["is_valid"] is True
    assert admin["invalid_reason"] is None


async def test_if_status_reports_use_cooldown_and_last_update(
    if_auth_client: AsyncClient,
    token_model: InMemoryTokenModel,
) -> None:
    reset_request_log()
    token_model.rows[7] = _broken_row(7)
    manager = if_auth_client.manager  # type: ignore[attr-defined]
    manager.record_request(7)
    manager.record_request(7)
    manager.mark_rate_limited(7, 30.0)

    resp = await if_auth_client.get("/api/v1/auth/if/status", headers=OPS)

    data = resp.json()["data"]
    assert data["requests_last_minute"] == 2
    (admin,) = data["admins"]
    assert admin["requests_last_minute"] == 2
    assert admin["scope"] == "openid"
    assert admin["updated_at"]
    remaining = datetime.fromisoformat(admin["cooldown_until"]) - datetime.now(UTC)
    assert timedelta(seconds=25) < remaining <= timedelta(seconds=30)
    assert "old_access" not in resp.text and "old_refresh" not in resp.text


async def test_if_login_token_gets_no_other_admin_rights() -> None:
    settings = _make_settings()
    caller = await get_current_token(
        HTTPAuthorizationCredentials(scheme="Bearer", credentials="gw_token_ops"), settings
    )
    assert caller.has_scope("if_login")
    assert not caller.is_admin


async def test_if_history_needs_permission_and_a_known_range(
    if_auth_client: AsyncClient,
    token_model: InMemoryTokenModel,
) -> None:
    class Db:
        async def execute(self, query: str, args: tuple[Any, ...]) -> int:
            return 0

        async def fetch_all(self, query: str, args: tuple[Any, ...] = ()) -> list[Any]:
            return []

    app = if_auth_client._transport.app  # type: ignore[attr-defined]
    app.dependency_overrides[get_history_db] = Db

    assert (await if_auth_client.get("/api/v1/auth/if/history")).status_code == 401
    bad = await if_auth_client.get("/api/v1/auth/if/history?range=2y", headers=OPS)
    assert bad.status_code == 400
    resp = await if_auth_client.get("/api/v1/auth/if/history", headers=OPS)
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["range"] == "30m"
    assert len(resp.json()["data"]["points"]) == 30
