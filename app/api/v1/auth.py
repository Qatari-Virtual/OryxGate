"""Infinite Flight Admin PKCE OAuth and Pool Status endpoints (TASK-2.5)."""

import base64
import hashlib
import logging
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from app.config import Settings, get_settings
from app.core.exceptions import current_iso_timestamp, get_request_id
from app.core.security import CallerContext, require_if_login
from app.models.health import ResponseMeta
from app.models.oauth import IFLiveTokensModel
from app.services import request_history
from app.services.token_manager import TokenManager
from app.upstream.database import DatabaseManager

logger = logging.getLogger("oryxgate.api.v1.auth")

DEFAULT_OAUTH_SCOPES = (
    "openid profile offline_access "
    "live:organizations.read live:aircraft.read live:schedules.read live:members.read"
)
PKCE_STATE_TTL_SECONDS = 900
RPM_PER_VALID_ADMIN = 20

router = APIRouter(prefix="/auth/if", tags=["Auth"])


class IFLoginData(BaseModel):
    """Payload returned when initiating an Infinite Flight PKCE login flow."""

    pilot_id: int
    state: str
    authorization_url: str


class IFLoginResponse(BaseModel):
    """Response envelope for GET /api/v1/auth/if/login."""

    success: bool = True
    data: IFLoginData
    meta: ResponseMeta


class IFCallbackData(BaseModel):
    """Sanitized token activation details returned after PKCE callback exchange."""

    pilot_id: int
    if_user_id: str | None = None
    scope: str
    expires_at: datetime
    is_valid: bool = True


class IFCallbackResponse(BaseModel):
    """Response envelope for GET /api/v1/auth/if/callback."""

    success: bool = True
    data: IFCallbackData
    meta: ResponseMeta


class AdminPoolEntry(BaseModel):
    """Sanitized status metadata for a single admin session in the rotation pool."""

    pilot_id: int
    if_user_id: str | None = None
    is_valid: bool
    invalid_reason: str | None = None
    is_pending: bool
    expires_at: datetime
    is_expired: bool
    scope: str | None = None
    updated_at: datetime | None = None
    cooldown_until: datetime | None = None
    requests_last_minute: int = Field(0, ge=0)


class IFPoolStatusData(BaseModel):
    """Summary and per-admin breakdown of the IF v3 OAuth rotation pool."""

    valid_admins: int = Field(..., ge=0)
    total_admins: int = Field(..., ge=0)
    effective_rpm_limit: int = Field(..., ge=0)
    requests_last_minute: int = Field(0, ge=0)
    admins: list[AdminPoolEntry]


class IFPoolStatusResponse(BaseModel):
    """Response envelope for GET /api/v1/auth/if/status."""

    success: bool = True
    data: IFPoolStatusData
    meta: ResponseMeta


def get_token_model(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
) -> IFLiveTokensModel:
    """Resolve or lazily initialize the IFLiveTokensModel bound to app.state."""
    model: IFLiveTokensModel | None = getattr(request.app.state, "token_model", None)
    if model is not None:
        return model

    db_manager: DatabaseManager | None = getattr(request.app.state, "db_manager", None)
    if db_manager is None:
        db_manager = DatabaseManager(settings=settings)
        request.app.state.db_manager = db_manager

    model = IFLiveTokensModel(db_manager)
    request.app.state.token_model = model
    return model


def get_history_db(
    request: Request,
    model: Annotated[IFLiveTokensModel, Depends(get_token_model)],
) -> Any:
    """The database the request counts are stored in."""
    return getattr(request.app.state, "db_manager", None) or model.db


def get_token_manager(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    token_model: Annotated[IFLiveTokensModel, Depends(get_token_model)],
) -> TokenManager:
    """Resolve or lazily initialize the TokenManager bound to app.state."""
    manager: TokenManager | None = getattr(request.app.state, "token_manager", None)
    if manager is not None:
        return manager

    # The same cooldowns the request paths mark, so status can report them.
    cooldowns: dict[int, float] | None = getattr(request.app.state, "if_token_cooldowns", None)
    if cooldowns is None:
        cooldowns = {}
        request.app.state.if_token_cooldowns = cooldowns

    manager = TokenManager(
        token_model,
        client_id=settings.if_client_id,
        client_secret=(
            settings.if_client_secret.get_secret_value()
            if settings.if_client_secret is not None
            else None
        ),
        auth_base_url=settings.if_auth_base_url,
        cooldowns=cooldowns,
    )
    request.app.state.token_manager = manager
    return manager


@dataclass(slots=True, frozen=True)
class PendingPKCEFlow:
    """In-memory staged PKCE authorization state."""

    pilot_id: int
    state: str
    verifier: str
    created_at: datetime


class PendingPKCEStore:
    """Non-destructive, single-use in-memory store for pending PKCE OAuth flows."""

    def __init__(self, ttl_seconds: int = PKCE_STATE_TTL_SECONDS) -> None:
        self._ttl_seconds = ttl_seconds
        self._flows: dict[str, PendingPKCEFlow] = {}

    def _prune_expired(self, now: datetime) -> None:
        expired_keys = [
            key
            for key, flow in self._flows.items()
            if (now - flow.created_at).total_seconds() > self._ttl_seconds
        ]
        for key in expired_keys:
            self._flows.pop(key, None)

    def create(
        self,
        *,
        pilot_id: int,
        state: str,
        verifier: str,
        created_at: datetime | None = None,
    ) -> PendingPKCEFlow:
        """Stage a pending PKCE flow without mutating persistent token storage."""
        now = datetime.now(UTC)
        self._prune_expired(now)
        flow = PendingPKCEFlow(
            pilot_id=pilot_id,
            state=state,
            verifier=verifier,
            created_at=created_at or now,
        )
        self._flows[state] = flow
        return flow

    def peek(self, state: str) -> PendingPKCEFlow | None:
        """Inspect a staged PKCE flow by state without consuming it."""
        return self._flows.get(state)

    def consume(self, state: str) -> PendingPKCEFlow | None:
        """Atomically pop and return a staged PKCE flow for single-use callback validation."""
        for key in list(self._flows.keys()):
            if secrets.compare_digest(key, state):
                return self._flows.pop(key, None)
        return None


def get_pending_pkce_store(request: Request) -> PendingPKCEStore:
    """Resolve or lazily initialize the PendingPKCEStore bound to app.state."""
    store: PendingPKCEStore | None = getattr(request.app.state, "pending_pkce_store", None)
    if store is not None:
        return store

    store = PendingPKCEStore(ttl_seconds=PKCE_STATE_TTL_SECONDS)
    request.app.state.pending_pkce_store = store
    return store


def _require_if_client_id(settings: Settings) -> str:
    """Ensure IF_CLIENT_ID is configured before executing OAuth flows."""
    if not settings.if_client_id or not settings.if_client_id.strip():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Infinite Flight OAuth client_id (IF_CLIENT_ID) is not configured",
        )
    return settings.if_client_id.strip()


def _generate_pkce_pair() -> tuple[str, str]:
    """Generate a RFC 7636 PKCE (code_verifier, S256 code_challenge) pair."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _build_authorize_url(
    *,
    auth_base_url: str,
    client_id: str,
    redirect_uri: str,
    state: str,
    code_challenge: str,
    scope: str = DEFAULT_OAUTH_SCOPES,
) -> str:
    """Construct the Infinite Flight Connect /connect/authorize URL."""
    query = urlencode(
        {
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "scope": scope,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    )
    return f"{auth_base_url.rstrip('/')}/connect/authorize?{query}"


async def _exchange_authorization_code(
    *,
    auth_base_url: str,
    client_id: str,
    client_secret: str | None = None,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Exchange an authorization code and PKCE verifier at IF Auth v2 /connect/token."""
    token_url = f"{auth_base_url.rstrip('/')}/connect/token"
    form_data = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": code_verifier,
    }
    if client_secret:
        form_data["client_secret"] = client_secret

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(token_url, data=form_data)
    except httpx.RequestError as exc:
        logger.error("Failed to reach Infinite Flight Auth v2 during code exchange: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to reach Infinite Flight Auth v2 during token exchange",
        ) from exc

    if response.status_code >= 400:
        logger.warning(
            "Infinite Flight Auth v2 rejected authorization code exchange (status=%s)",
            response.status_code,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Infinite Flight Auth v2 rejected token exchange (HTTP {response.status_code})",
        )

    try:
        payload: Any = response.json()
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Invalid JSON response from Infinite Flight Auth v2",
        ) from exc

    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Unexpected response payload from Infinite Flight Auth v2",
        )

    access_token = payload.get("access_token")
    expires_in = payload.get("expires_in")
    if (
        not isinstance(access_token, str)
        or not access_token
        or isinstance(expires_in, bool)
        or not isinstance(expires_in, int | float)
        or expires_in <= 0
    ):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Infinite Flight Auth v2 response missing required token fields",
        )

    return payload


@router.get(
    "/login",
    response_model=IFLoginResponse,
    summary="Initiate Infinite Flight Admin PKCE OAuth Login",
    description="Generate PKCE state and verifier, stage pending state non-destructively, and return or redirect to Infinite Flight Connect.",
)
async def if_oauth_login(
    request: Request,
    _caller: Annotated[CallerContext, Depends(require_if_login)],
    settings: Annotated[Settings, Depends(get_settings)],
    pending_store: Annotated[PendingPKCEStore, Depends(get_pending_pkce_store)],
    pilot_id: Annotated[int, Query(..., gt=0, description="Admin pilot ID to authorize")],
    redirect_uri: Annotated[str | None, Query(description="Optional OAuth callback URL override")] = None,
    redirect: Annotated[bool, Query(description="Redirect directly to Infinite Flight Connect")] = False,
) -> IFLoginResponse | RedirectResponse:
    """Start an OAuth 2.0 PKCE flow for an organization admin."""
    client_id = _require_if_client_id(settings)
    resolved_redirect = redirect_uri or str(request.url_for("if_oauth_callback"))

    state = secrets.token_urlsafe(32)
    verifier, challenge = _generate_pkce_pair()
    pending_store.create(pilot_id=pilot_id, state=state, verifier=verifier)

    authorization_url = _build_authorize_url(
        auth_base_url=settings.if_auth_base_url,
        client_id=client_id,
        redirect_uri=resolved_redirect,
        state=state,
        code_challenge=challenge,
    )

    if redirect:
        return RedirectResponse(url=authorization_url, status_code=status.HTTP_307_TEMPORARY_REDIRECT)

    return IFLoginResponse(
        data=IFLoginData(
            pilot_id=pilot_id,
            state=state,
            authorization_url=authorization_url,
        ),
        meta=ResponseMeta(
            timestamp=current_iso_timestamp(),
            request_id=get_request_id(request),
        ),
    )


@router.get(
    "/callback",
    name="if_oauth_callback",
    response_model=IFCallbackResponse,
    summary="Infinite Flight PKCE OAuth Callback",
    description="Validate PKCE state, exchange authorization code at IF Auth v2, and activate admin in rotation pool.",
)
async def if_oauth_callback(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    token_model: Annotated[IFLiveTokensModel, Depends(get_token_model)],
    pending_store: Annotated[PendingPKCEStore, Depends(get_pending_pkce_store)],
    code: Annotated[str | None, Query(description="OAuth authorization code")] = None,
    state: Annotated[str | None, Query(description="OAuth CSRF/PKCE state")] = None,
    error: Annotated[str | None, Query(description="OAuth error code")] = None,
    error_description: Annotated[str | None, Query(description="OAuth error description")] = None,
    redirect_uri: Annotated[str | None, Query(description="Optional OAuth callback URL override")] = None,
) -> IFCallbackResponse:
    """Handle Infinite Flight Connect OAuth callback and persist active admin tokens."""
    if error:
        detail = f"{error}: {error_description}" if error_description else error
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Infinite Flight OAuth authorization failed ({detail})",
        )

    if not code or not state:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing required OAuth callback parameters: 'code' and 'state'",
        )

    client_id = _require_if_client_id(settings)

    pending_flow = pending_store.consume(state)
    if pending_flow is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or unknown OAuth state",
        )

    age_seconds = (datetime.now(UTC) - pending_flow.created_at).total_seconds()
    if age_seconds > PKCE_STATE_TTL_SECONDS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="OAuth state has expired; please restart login",
        )

    resolved_redirect = redirect_uri or str(request.url_for("if_oauth_callback"))
    payload = await _exchange_authorization_code(
        auth_base_url=settings.if_auth_base_url,
        client_id=client_id,
        client_secret=(
            settings.if_client_secret.get_secret_value()
            if settings.if_client_secret is not None
            else None
        ),
        code=code,
        redirect_uri=resolved_redirect,
        code_verifier=pending_flow.verifier,
    )

    access_token = str(payload["access_token"])
    refresh_token = str(payload.get("refresh_token") or "")
    expires_at = datetime.now(UTC) + timedelta(seconds=float(payload["expires_in"]))
    scope = str(payload.get("scope") or DEFAULT_OAUTH_SCOPES)
    raw_sub = payload.get("sub")
    if isinstance(raw_sub, str) and raw_sub:
        if_user_id: str | None = raw_sub
    else:
        existing_row = await token_model.get_by_pilot_id(pending_flow.pilot_id)
        raw_existing_id = existing_row.get("if_user_id") if existing_row else None
        if_user_id = str(raw_existing_id) if isinstance(raw_existing_id, str) and raw_existing_id else None

    await token_model.save_token(
        pilot_id=pending_flow.pilot_id,
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at,
        scope=scope,
        if_user_id=if_user_id,
    )

    return IFCallbackResponse(
        data=IFCallbackData(
            pilot_id=pending_flow.pilot_id,
            if_user_id=if_user_id,
            scope=scope,
            expires_at=expires_at,
            is_valid=True,
        ),
        meta=ResponseMeta(
            timestamp=current_iso_timestamp(),
            request_id=get_request_id(request),
        ),
    )


@router.get(
    "/status",
    response_model=IFPoolStatusResponse,
    summary="Infinite Flight Admin OAuth Pool Status",
    description="Return validity and expiration metadata for all signed-in org admins without exposing raw tokens.",
)
async def if_oauth_status(
    request: Request,
    _caller: Annotated[CallerContext, Depends(require_if_login)],
    token_manager: Annotated[TokenManager, Depends(get_token_manager)],
) -> IFPoolStatusResponse:
    """Return sanitized pool status for all Infinite Flight admin OAuth sessions."""
    raw_admins = await token_manager.get_pool_status()
    requests = token_manager.requests_last_minute()
    cooldowns = token_manager.cooldown_until()
    admins = [
        AdminPoolEntry(
            pilot_id=entry["pilot_id"],
            if_user_id=entry["if_user_id"],
            is_valid=entry["is_valid"],
            invalid_reason=entry["invalid_reason"],
            is_pending=entry["is_pending"],
            expires_at=entry["expires_at"],
            is_expired=entry["is_expired"],
            scope=entry["scope"],
            updated_at=entry["updated_at"],
            cooldown_until=cooldowns.get(entry["pilot_id"]),
            requests_last_minute=requests.get(entry["pilot_id"], 0),
        )
        for entry in raw_admins
    ]
    valid_admins = sum(1 for entry in admins if entry.is_valid and not entry.is_pending)

    return IFPoolStatusResponse(
        data=IFPoolStatusData(
            valid_admins=valid_admins,
            total_admins=len(admins),
            effective_rpm_limit=valid_admins * RPM_PER_VALID_ADMIN,
            requests_last_minute=sum(requests.values()),
            admins=admins,
        ),
        meta=ResponseMeta(
            timestamp=current_iso_timestamp(),
            request_id=get_request_id(request),
        ),
    )


class RequestPoint(BaseModel):
    """Calls to Infinite Flight in one stretch of time."""

    start: datetime
    requests: int = Field(..., ge=0)
    peak: int = Field(..., ge=0, description="Calls in the busiest minute")


class IFRequestHistoryData(BaseModel):
    """Calls over a range, grouped into equal buckets."""

    range: str
    bucket_seconds: int
    recorded_since: datetime | None
    points: list[RequestPoint]


class IFRequestHistoryResponse(BaseModel):
    """Response envelope for GET /api/v1/auth/if/history."""

    success: bool = True
    data: IFRequestHistoryData
    meta: ResponseMeta


@router.get(
    "/history",
    response_model=IFRequestHistoryResponse,
    summary="Infinite Flight request history",
    description="Calls OryxGate made to Infinite Flight over a range, grouped for a chart.",
)
async def if_request_history(
    request: Request,
    _caller: Annotated[CallerContext, Depends(require_if_login)],
    db: Annotated[Any, Depends(get_history_db)],
    range_name: Annotated[str, Query(alias="range")] = "30m",
) -> IFRequestHistoryResponse:
    """Calls per bucket for the range."""
    if range_name not in request_history.RANGES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"range must be one of: {', '.join(request_history.RANGES)}",
        )
    try:
        await request_history.flush(db)
        data = await request_history.read(db, range_name)
    except Exception as exc:
        logger.error("Could not read Infinite Flight request history: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Request history is not available. Is the if_api_request_minutes table there?",
        ) from exc

    return IFRequestHistoryResponse(
        data=IFRequestHistoryData.model_validate(data),
        meta=ResponseMeta(
            timestamp=current_iso_timestamp(),
            request_id=get_request_id(request),
        ),
    )
