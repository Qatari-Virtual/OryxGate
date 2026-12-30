"""Multi-Admin OAuth Token Manager, Rotation & Auto-Refresh for Infinite Flight v3 (TASK-2.3)."""

import asyncio
import logging
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from app.core.exceptions import IFLiveAuthError
from app.models.oauth import IFLiveTokensModel, OAuthTokenRecord
from app.services import request_history

logger = logging.getLogger("oryxgate.services.token_manager")

DEFAULT_IF_AUTH_BASE_URL = "https://api.infiniteflight.com/auth/v2"

__all__ = ["IFLiveAuthError", "ServerTokenProvider", "TokenLease", "TokenManager"]


REQUEST_WINDOW_SECONDS = 60.0

# When each admin's token was used. Shared by every TokenManager of this process (one worker).
_request_log: dict[int, deque[float]] = {}


def reset_request_log() -> None:
    """Forget all recorded requests."""
    _request_log.clear()


def _prune(times: deque[float]) -> None:
    oldest = time.monotonic() - REQUEST_WINDOW_SECONDS
    while times and times[0] <= oldest:
        times.popleft()


@dataclass(frozen=True, slots=True)
class TokenLease:
    """Represents a leased access token paired with the owning admin's pilot_id."""

    pilot_id: int
    access_token: str


class TokenManager:
    """Manages a rotating pool of signed-in org admin OAuth tokens for IF v3."""

    def __init__(
        self,
        token_model: IFLiveTokensModel,
        *,
        client_id: str | None = None,
        client_secret: str | None = None,
        auth_base_url: str = DEFAULT_IF_AUTH_BASE_URL,
        refresh_buffer_seconds: int = 60,
        http_client: httpx.AsyncClient | None = None,
        request_timeout: float = 15.0,
        cooldowns: dict[int, float] | None = None,
        rotation: dict[str, int] | None = None,
    ) -> None:
        self._token_model = token_model
        self._client_id = client_id
        self._client_secret = client_secret
        self._auth_base_url = auth_base_url.rstrip("/")
        self._refresh_buffer_seconds = refresh_buffer_seconds
        self._http_client = http_client
        self._request_timeout = request_timeout
        self._locks: dict[int, asyncio.Lock] = {}
        self._rotation_lock = asyncio.Lock()
        # Pass the same dict to short-lived managers so that they take turns over the pool.
        self._rotation: dict[str, int] = rotation if rotation is not None else {}
        self._cooldowns: dict[int, float] = cooldowns if cooldowns is not None else {}
        self._last_valid_pilot_ids: list[int] = []

    def _prune_expired_cooldowns(self) -> None:
        now = time.monotonic()
        expired = [pid for pid, until in self._cooldowns.items() if until <= now]
        for pid in expired:
            del self._cooldowns[pid]

    def mark_rate_limited(self, pilot_id: int, retry_after_seconds: float) -> None:
        """Place a pilot_id on temporary rate-limit cooldown."""
        until = time.monotonic() + max(0.0, retry_after_seconds)
        existing = self._cooldowns.get(pilot_id, 0.0)
        if until > existing:
            self._cooldowns[pilot_id] = until

    def record_request(self, pilot_id: int) -> None:
        """Count one call to Infinite Flight made with this admin's token."""
        times = _request_log.setdefault(pilot_id, deque())
        _prune(times)
        times.append(time.monotonic())
        request_history.record()

    def requests_last_minute(self) -> dict[int, int]:
        """Calls per admin in the last 60 seconds, for those with any."""
        for times in _request_log.values():
            _prune(times)
        return {pilot_id: len(times) for pilot_id, times in _request_log.items() if times}

    def cooldown_until(self) -> dict[int, datetime]:
        """When each rate-limited admin is used again."""
        self._prune_expired_cooldowns()
        now, clock = datetime.now(UTC), time.monotonic()
        return {pid: now + timedelta(seconds=until - clock) for pid, until in self._cooldowns.items()}

    def has_available_token(self) -> bool:
        """Return True if at least one recently-seen valid admin is not on rate-limit cooldown."""
        self._prune_expired_cooldowns()
        return any(pid not in self._cooldowns for pid in self._last_valid_pilot_ids)

    def _get_lock(self, pilot_id: int) -> asyncio.Lock:
        """Return or create the asyncio.Lock for a given pilot_id."""
        lock = self._locks.get(pilot_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[pilot_id] = lock
        return lock

    async def get_next_token(self) -> TokenLease:
        """Select the next valid admin token via round-robin, refreshing and failing over as needed."""
        async with self._rotation_lock:
            raw_rows = await self._token_model.get_valid_tokens()
            candidates = sorted(
                (
                    record
                    for row in raw_rows
                    if (record := OAuthTokenRecord.model_validate(row)).is_valid
                    and not record.is_pending
                ),
                key=lambda r: r.pilot_id,
            )

            if not candidates:
                raise IFLiveAuthError(
                    "No valid Infinite Flight OAuth tokens available in pool. "
                    "At least one organization admin must sign in."
                )

            self._last_valid_pilot_ids = [c.pilot_id for c in candidates]
            self._prune_expired_cooldowns()
            ordered = self._order_from_cursor(candidates)
            non_cooled = [c for c in ordered if c.pilot_id not in self._cooldowns]
            prioritized = non_cooled if non_cooled else sorted(
                ordered, key=lambda c: self._cooldowns.get(c.pilot_id, 0.0)
            )
            last_error: IFLiveAuthError | None = None

            for candidate in prioritized:
                try:
                    access_token = await self._ensure_fresh_token(candidate.pilot_id)
                except IFLiveAuthError as exc:
                    last_error = exc
                    logger.warning(
                        "Skipping pilot_id=%s during token rotation: %s",
                        candidate.pilot_id,
                        exc,
                    )
                    continue

                self._rotation["cursor"] = candidate.pilot_id
                return TokenLease(pilot_id=candidate.pilot_id, access_token=access_token)

            raise IFLiveAuthError(
                f"No valid Infinite Flight OAuth tokens available after checking "
                f"{len(ordered)} admin(s). Last error: {last_error}",
                error_code=last_error.error_code if last_error else None,
                status_code=last_error.status_code if last_error else None,
            )

    def _order_from_cursor(self, candidates: list[OAuthTokenRecord]) -> list[OAuthTokenRecord]:
        """Order sorted candidates starting immediately after the last-used pilot_id."""
        cursor = self._rotation.get("cursor")
        if cursor is None:
            return candidates
        for idx, record in enumerate(candidates):
            if record.pilot_id > cursor:
                return candidates[idx:] + candidates[:idx]
        return candidates

    async def get_access_token(self, pilot_id: int | None = None) -> str:
        """Return a valid access token for pilot_id, or rotate to the next valid admin if None."""
        if pilot_id is None:
            lease = await self.get_next_token()
            return lease.access_token
        return await self._ensure_fresh_token(pilot_id)

    async def mark_token_invalid(self, pilot_id: int, reason: str) -> None:
        """Mark an admin's token invalid in MySQL so it is excluded from rotation."""
        logger.error(
            "Marking Infinite Flight OAuth token invalid for pilot_id=%s (reason=%s). "
            "Admin re-authorization required.",
            pilot_id,
            reason,
        )
        await self._token_model.mark_invalid(pilot_id, reason)

    async def get_pool_status(self) -> list[dict[str, Any]]:
        """Return sanitized validity metadata for all signed-in admins without exposing secrets."""
        rows = await self._token_model.list_all_tokens()
        status_list: list[dict[str, Any]] = []
        for row in rows:
            record = OAuthTokenRecord.model_validate(row)
            status_list.append(
                {
                    "pilot_id": record.pilot_id,
                    "if_user_id": record.if_user_id,
                    "is_valid": record.is_valid,
                    "invalid_reason": record.invalid_reason,
                    "is_pending": record.is_pending,
                    "expires_at": record.expires_at,
                    "is_expired": record.is_expired(buffer_seconds=self._refresh_buffer_seconds),
                    "scope": record.scope,
                    "updated_at": record.updated_at,
                }
            )
        return status_list

    async def _ensure_fresh_token(self, pilot_id: int) -> str:
        """Ensure pilot_id has a non-expiring token, refreshing atomically if needed."""
        record = await self._load_valid_record(pilot_id)
        if not record.is_expired(buffer_seconds=self._refresh_buffer_seconds):
            return record.access_token

        async with self._get_lock(pilot_id):
            # Double-check after acquiring lock in case another coroutine already refreshed
            record = await self._load_valid_record(pilot_id)
            if not record.is_expired(buffer_seconds=self._refresh_buffer_seconds):
                return record.access_token

            if not record.refresh_token:
                await self.mark_token_invalid(pilot_id, "Missing refresh_token")
                raise IFLiveAuthError(
                    f"Missing refresh_token for pilot_id={pilot_id}. "
                    "Re-authorization required.",
                    pilot_id=pilot_id,
                )

            logger.info(
                "Refreshing Infinite Flight OAuth token for pilot_id=%s "
                "(expired or within %ss buffer).",
                pilot_id,
                self._refresh_buffer_seconds,
            )

            access_token, refresh_token, expires_at, scope = await self._refresh_token_request(
                record
            )

            rows_updated = await self._token_model.update_token(
                pilot_id=pilot_id,
                access_token=access_token,
                refresh_token=refresh_token,
                expires_at=expires_at,
                scope=scope,
            )
            if rows_updated == 0:
                logger.warning(
                    "Token refresh succeeded for pilot_id=%s, but update_token affected 0 rows.",
                    pilot_id,
                )

            return access_token

    async def _load_valid_record(self, pilot_id: int) -> OAuthTokenRecord:
        """Fetch token record from DB and ensure it exists, is valid, and is not pending."""
        record = await self._token_model.get_token_record(pilot_id)
        if record is None:
            raise IFLiveAuthError(
                f"No OAuth token found for pilot_id={pilot_id}. Re-authorization required.",
                pilot_id=pilot_id,
            )
        if record.is_pending:
            raise IFLiveAuthError(
                f"OAuth authorization is pending for pilot_id={pilot_id}. "
                "Complete PKCE flow first.",
                pilot_id=pilot_id,
            )
        if not record.is_valid:
            reason = record.invalid_reason or "marked invalid"
            raise IFLiveAuthError(
                f"OAuth token for pilot_id={pilot_id} is invalid ({reason}). "
                "Re-authorization required.",
                pilot_id=pilot_id,
            )
        return record

    async def _refresh_token_request(
        self, record: OAuthTokenRecord
    ) -> tuple[str, str, datetime, str]:
        """Execute grant_type=refresh_token against Infinite Flight Auth v2."""
        token_url = f"{self._auth_base_url}/connect/token"
        form_data: dict[str, str] = {
            "grant_type": "refresh_token",
            "refresh_token": record.refresh_token,
        }
        if self._client_id:
            form_data["client_id"] = self._client_id
        if self._client_secret:
            form_data["client_secret"] = self._client_secret

        try:
            if self._http_client is not None:
                response = await self._http_client.post(
                    token_url,
                    data=form_data,
                    timeout=self._request_timeout,
                )
            else:
                async with httpx.AsyncClient(timeout=self._request_timeout) as client:
                    response = await client.post(token_url, data=form_data)
        except httpx.RequestError as exc:
            logger.error(
                "Failed to reach Infinite Flight Auth v2 for pilot_id=%s: %s",
                record.pilot_id,
                exc,
            )
            raise IFLiveAuthError(
                f"Failed to reach Infinite Flight Auth v2 during token refresh: {exc}",
                pilot_id=record.pilot_id,
            ) from exc

        if response.status_code >= 400:
            await self._handle_error_response(response, pilot_id=record.pilot_id)

        try:
            payload: Any = response.json()
        except ValueError as exc:
            raise IFLiveAuthError(
                f"Invalid JSON response from Infinite Flight Auth v2 "
                f"(status={response.status_code}).",
                status_code=response.status_code,
                pilot_id=record.pilot_id,
            ) from exc

        if not isinstance(payload, dict):
            raise IFLiveAuthError(
                "Unexpected non-object JSON payload from Infinite Flight Auth v2.",
                status_code=response.status_code,
                pilot_id=record.pilot_id,
            )

        access_token = payload.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise IFLiveAuthError(
                "Infinite Flight Auth v2 response missing 'access_token'.",
                status_code=response.status_code,
                pilot_id=record.pilot_id,
            )

        expires_in = payload.get("expires_in")
        if isinstance(expires_in, bool) or not isinstance(expires_in, int | float) or expires_in <= 0:
            raise IFLiveAuthError(
                "Infinite Flight Auth v2 response missing valid 'expires_in'.",
                status_code=response.status_code,
                pilot_id=record.pilot_id,
            )

        new_refresh_token = payload.get("refresh_token")
        if not isinstance(new_refresh_token, str) or not new_refresh_token:
            new_refresh_token = record.refresh_token

        new_scope = payload.get("scope")
        if not isinstance(new_scope, str) or not new_scope:
            new_scope = record.scope

        new_expires_at = datetime.now(UTC) + timedelta(seconds=float(expires_in))
        return access_token, new_refresh_token, new_expires_at, new_scope

    async def _handle_error_response(
        self, response: httpx.Response, *, pilot_id: int
    ) -> None:
        """Parse error payload from IF Auth v2, mark invalid on permanent auth errors, and raise."""
        error_code: str | None = None
        error_description: str | None = None

        try:
            body = response.json()
            if isinstance(body, dict):
                raw_code = body.get("error")
                raw_desc = body.get("error_description")
                if isinstance(raw_code, str) and raw_code:
                    error_code = raw_code
                if isinstance(raw_desc, str) and raw_desc:
                    error_description = raw_desc
        except ValueError:
            pass

        if error_code and error_description:
            detail = f"{error_code}: {error_description}"
        elif error_code:
            detail = error_code
        elif error_description:
            detail = error_description
        else:
            detail = f"HTTP {response.status_code}"

        # Permanent client/grant rejection (400/401/403) invalidates this admin's session
        if response.status_code in {400, 401, 403}:
            await self.mark_token_invalid(pilot_id, detail)
        else:
            logger.error(
                "Infinite Flight OAuth refresh failed transiently for pilot_id=%s "
                "(status=%s, detail=%s).",
                pilot_id,
                response.status_code,
                detail,
            )

        raise IFLiveAuthError(
            f"Infinite Flight OAuth token refresh failed for pilot_id={pilot_id} "
            f"({detail}). Re-authorization required.",
            error_code=error_code,
            status_code=response.status_code,
            pilot_id=pilot_id,
        )


class ServerTokenProvider:
    """Caches and refreshes an IF Auth v2 client_credentials token for public data routes."""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str,
        auth_base_url: str = DEFAULT_IF_AUTH_BASE_URL,
        refresh_buffer_seconds: int = 60,
        failure_cooldown_seconds: float = 300.0,
        http_client: httpx.AsyncClient | None = None,
        request_timeout: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._auth_base_url = auth_base_url.rstrip("/")
        self._refresh_buffer_seconds = refresh_buffer_seconds
        self._failure_cooldown_seconds = failure_cooldown_seconds
        self._http_client = http_client
        self._request_timeout = request_timeout
        self._clock = clock
        self._lock = asyncio.Lock()
        self._access_token: str | None = None
        self._expires_at: float = 0.0
        self._disabled_until: float = 0.0

    def invalidate(self) -> None:
        """Clear the cached server token so the next get_token() fetches a new one."""
        self._access_token = None
        self._expires_at = 0.0

    async def get_token(self, *, force_refresh: bool = False) -> str:
        """Return a cached client_credentials access token, refreshing before expiry."""
        async with self._lock:
            now = self._clock()
            if (
                not force_refresh
                and self._access_token is not None
                and now < (self._expires_at - self._refresh_buffer_seconds)
            ):
                return self._access_token
            if not force_refresh and now < self._disabled_until:
                raise IFLiveAuthError(
                    "Infinite Flight client_credentials token is in cooldown after rejection",
                    error_code="IF_CLIENT_CREDENTIALS_COOLDOWN",
                    status_code=400,
                )

            token_url = f"{self._auth_base_url}/connect/token"
            form_data = {
                "grant_type": "client_credentials",
                "client_id": self._client_id,
                "client_secret": self._client_secret,
            }

            try:
                if self._http_client is not None:
                    response = await self._http_client.post(
                        token_url,
                        data=form_data,
                        timeout=self._request_timeout,
                    )
                else:
                    async with httpx.AsyncClient(timeout=self._request_timeout) as client:
                        response = await client.post(token_url, data=form_data)
            except httpx.RequestError as exc:
                raise IFLiveAuthError(
                    f"Network error requesting Infinite Flight client_credentials token: {exc}",
                    error_code="IF_AUTH_UNREACHABLE",
                    status_code=503,
                ) from exc

            if response.status_code != 200:
                if response.status_code in (400, 401):
                    self._disabled_until = self._clock() + self._failure_cooldown_seconds
                detail = response.text[:200]
                raise IFLiveAuthError(
                    f"Infinite Flight client_credentials token request failed "
                    f"(HTTP {response.status_code}): {detail}",
                    error_code="IF_CLIENT_CREDENTIALS_FAILED",
                    status_code=response.status_code,
                )

            payload = response.json()
            access_token = payload.get("access_token")
            if not isinstance(access_token, str) or not access_token:
                raise IFLiveAuthError(
                    "Infinite Flight client_credentials response missing access_token",
                    error_code="IF_CLIENT_CREDENTIALS_INVALID",
                    status_code=502,
                )

            expires_in = float(payload.get("expires_in") or 1800)
            self._access_token = access_token
            self._expires_at = self._clock() + max(0.0, expires_in)
            self._disabled_until = 0.0
            return access_token
