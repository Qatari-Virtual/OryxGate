"""Async Infinite Flight Live API v3 Client with 429 backoff and token rotation (TASK-3.2)."""

import asyncio
import logging
import random
import re
import time
from datetime import UTC, datetime
from types import TracebackType
from typing import Any

import httpx
import orjson

from app.core.exceptions import IFLiveAPIError, IFLiveAuthError, IFLiveRateLimitError
from app.services.token_manager import ServerTokenProvider, TokenLease, TokenManager

logger = logging.getLogger("oryxgate.upstream.if_v3")

DEFAULT_IF_V3_BASE_URL = "https://api.infiniteflight.com/public/v3"
_RETRY_SECONDS_RE = re.compile(r"(\d+)\s*second", re.IGNORECASE)

__all__ = ["IFLiveAPIError", "IFLiveClient", "IFLiveRateLimitError"]


class IFLiveClient:
    """Async client for Infinite Flight Live API v3 wired with TokenManager."""

    def __init__(
        self,
        token_manager: TokenManager,
        *,
        organization_id: str,
        server_token_provider: ServerTokenProvider | None = None,
        base_url: str = DEFAULT_IF_V3_BASE_URL,
        http_client: httpx.AsyncClient | None = None,
        request_timeout: float = 15.0,
        max_retries: int = 3,
        base_backoff_seconds: float = 1.0,
        max_backoff_seconds: float = 60.0,
        max_retry_sleep_seconds: float = 5.0,
        jitter: bool = True,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries must be non-negative")
        self._token_manager = token_manager
        self._organization_id = organization_id
        self._server_token_provider = server_token_provider
        self._base_url = base_url.rstrip("/")
        self._http_client = http_client
        self._owns_client = http_client is None
        self._request_timeout = request_timeout
        self._max_retries = max_retries
        self._base_backoff_seconds = base_backoff_seconds
        self._max_backoff_seconds = max_backoff_seconds
        self._max_retry_sleep_seconds = max_retry_sleep_seconds
        self._jitter = jitter

    async def __aenter__(self) -> "IFLiveClient":
        self._ensure_client()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(timeout=self._request_timeout)
            self._owns_client = True
        return self._http_client

    async def aclose(self) -> None:
        """Close the underlying HTTP client if owned by this instance."""
        if self._owns_client and self._http_client is not None:
            await self._http_client.aclose()
            self._http_client = None

    def _parse_retry_after_seconds(self, response: httpx.Response) -> float | None:
        """Extract wait duration from Retry-After header or response body regex."""
        header_val = response.headers.get("Retry-After")
        if header_val:
            try:
                parsed_header = float(header_val.strip())
                if parsed_header > 0:
                    return min(parsed_header, self._max_backoff_seconds)
            except ValueError:
                pass

        match = _RETRY_SECONDS_RE.search(response.text)
        if match:
            parsed_body = float(match.group(1))
            if parsed_body > 0:
                return min(parsed_body, self._max_backoff_seconds)

        return None

    def _compute_backoff(self, attempt: int, parsed_seconds: float | None = None) -> float:
        """Compute backoff delay with optional jitter, capped at max_backoff_seconds."""
        exp_delay = self._base_backoff_seconds * (2**attempt)
        base_delay = parsed_seconds if parsed_seconds is not None else exp_delay
        jitter_offset = random.uniform(0.0, 0.25) if self._jitter else 0.0
        return float(min(base_delay + jitter_offset, self._max_backoff_seconds))

    def _decode_json(self, response: httpx.Response) -> Any:
        """Deserialize response body using orjson and validate PublicApi errorCode."""
        if not response.content:
            return None
        try:
            payload = orjson.loads(response.content)
        except orjson.JSONDecodeError as exc:
            raise IFLiveAPIError(
                "Invalid JSON payload returned by Infinite Flight v3 API",
                status_code=response.status_code,
                error_code="INVALID_UPSTREAM_JSON",
            ) from exc

        if isinstance(payload, dict) and "errorCode" in payload:
            error_code = payload.get("errorCode")
            if error_code not in (None, 0):
                raise IFLiveAPIError(
                    f"Infinite Flight v3 API returned errorCode={error_code}",
                    status_code=response.status_code,
                    error_code=f"IF_ERROR_{error_code}",
                )

        return payload

    @staticmethod
    def _extract_list_payload(payload: Any) -> list[dict[str, Any]]:
        """Normalize v3 list responses wrapped in result/items/data or raw lists."""
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        if isinstance(payload, dict):
            result = payload.get("result")
            if isinstance(result, list):
                return [item for item in result if isinstance(item, dict)]
            if isinstance(result, dict):
                for nested_key in ("data", "items"):
                    nested = result.get(nested_key)
                    if isinstance(nested, list):
                        return [item for item in nested if isinstance(item, dict)]
            for key in ("items", "data"):
                nested = payload.get(key)
                if isinstance(nested, list):
                    return [item for item in nested if isinstance(item, dict)]
        return []

    @staticmethod
    def _extract_dict_payload(payload: Any) -> dict[str, Any]:
        """Normalize v3 object responses wrapped in result/data or raw dicts."""
        if isinstance(payload, dict):
            for key in ("result", "data"):
                nested = payload.get(key)
                if isinstance(nested, dict):
                    return nested
            return payload
        return {}

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        retry_on_ambiguous: bool = True,
        use_server_token: bool = False,
    ) -> Any:
        """Execute an authenticated v3 request with 401 failover and 429/5xx retries."""
        client = self._ensure_client()
        url = f"{self._base_url}{path}"
        retry_attempt = 0
        server_auth_retried = False

        while True:
            using_server = use_server_token and self._server_token_provider is not None
            lease: TokenLease | None = None
            access_token: str
            if using_server and self._server_token_provider is not None:
                try:
                    access_token = await self._server_token_provider.get_token()
                    actor_label = "s2s"
                except IFLiveAuthError as exc:
                    logger.warning(
                        "IF v3 S2S token unavailable (%s); falling back to pilot OAuth token",
                        exc,
                    )
                    using_server = False
            if not using_server:
                lease = await self._token_manager.get_next_token()
                access_token = lease.access_token
                actor_label = f"pilot_id={lease.pilot_id}"

            headers = {
                "Authorization": f"Bearer {access_token}",
                "Accept": "application/json",
            }
            req_start = time.perf_counter()
            if lease is not None:
                self._token_manager.record_request(lease.pilot_id)

            try:
                response = await client.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
            except httpx.RequestError as exc:
                if retry_on_ambiguous and retry_attempt < self._max_retries:
                    delay = self._compute_backoff(retry_attempt)
                    logger.warning(
                        "IF v3 network error on %s %s (%s); retrying in %.2fs (attempt %d/%d)",
                        method,
                        path,
                        exc,
                        delay,
                        retry_attempt + 1,
                        self._max_retries,
                    )
                    retry_attempt += 1
                    await asyncio.sleep(delay)
                    continue
                raise IFLiveAPIError(
                    f"Failed to reach Infinite Flight v3 API after {self._max_retries} retries: {exc}",
                    status_code=502,
                    error_code="UPSTREAM_UNAVAILABLE",
                ) from exc

            elapsed_ms = (time.perf_counter() - req_start) * 1000.0
            logger.info(
                "IF v3 %s %s -> %d (%.1fms, %s)",
                method,
                path,
                response.status_code,
                elapsed_ms,
                actor_label,
            )

            if response.status_code == 401 or (
                response.status_code == 403 and "API key is forbidden" in response.text
            ):
                if using_server and self._server_token_provider is not None:
                    self._server_token_provider.invalidate()
                    if not server_auth_retried:
                        server_auth_retried = True
                        logger.warning(
                            "IF v3 auth error %d on %s %s (s2s); refreshing client_credentials token",
                            response.status_code,
                            method,
                            path,
                        )
                        continue
                    raise IFLiveAuthError(
                        f"Infinite Flight v3 S2S token rejected (HTTP {response.status_code})",
                        error_code="IF_S2S_AUTH_FAILED",
                        status_code=response.status_code,
                    )

                assert lease is not None
                logger.warning(
                    "IF v3 auth/forbidden error %d on %s %s (pilot_id=%s); "
                    "marking token invalid and failing over",
                    response.status_code,
                    method,
                    path,
                    lease.pilot_id,
                )
                await self._token_manager.mark_token_invalid(
                    lease.pilot_id,
                    f"HTTP {response.status_code} from Infinite Flight v3 API",
                )
                continue

            if response.status_code == 429:
                parsed_wait = self._parse_retry_after_seconds(response)
                delay = self._compute_backoff(retry_attempt, parsed_seconds=parsed_wait)
                if not using_server and lease is not None:
                    self._token_manager.mark_rate_limited(lease.pilot_id, delay)
                    if self._token_manager.has_available_token():
                        logger.warning(
                            "IF v3 rate limited (429) on %s %s (pilot_id=%s); "
                            "failing over to next admin token",
                            method,
                            path,
                            lease.pilot_id,
                        )
                        continue
                if retry_attempt < self._max_retries and delay <= self._max_retry_sleep_seconds:
                    logger.warning(
                        "IF v3 rate limited (429) on %s %s (%s); sleeping %.2fs (attempt %d/%d)",
                        method,
                        path,
                        actor_label,
                        delay,
                        retry_attempt + 1,
                        self._max_retries,
                    )
                    retry_attempt += 1
                    await asyncio.sleep(delay)
                    continue
                raise IFLiveRateLimitError(
                    f"Infinite Flight v3 rate limit exceeded (retry_after={delay:.2f}s)",
                    status_code=429,
                    error_code="RATE_LIMITED",
                    retry_after=delay,
                )

            if response.status_code >= 500:
                if retry_on_ambiguous and retry_attempt < self._max_retries:
                    delay = self._compute_backoff(retry_attempt)
                    logger.warning(
                        "IF v3 server error %d on %s %s; retrying in %.2fs (attempt %d/%d)",
                        response.status_code,
                        method,
                        path,
                        delay,
                        retry_attempt + 1,
                        self._max_retries,
                    )
                    retry_attempt += 1
                    await asyncio.sleep(delay)
                    continue
                raise IFLiveAPIError(
                    f"Infinite Flight v3 server error (HTTP {response.status_code})",
                    status_code=response.status_code,
                    error_code="UPSTREAM_ERROR",
                )

            if response.status_code >= 400:
                logger.warning(
                    "IF v3 client error %d on %s %s (%s): %s",
                    response.status_code,
                    method,
                    path,
                    actor_label,
                    response.text[:300],
                )
                raise IFLiveAPIError(
                    f"Infinite Flight v3 client error (HTTP {response.status_code})",
                    status_code=response.status_code,
                    error_code="UPSTREAM_CLIENT_ERROR",
                )

            return self._decode_json(response)

    async def list_organization_aircraft(
        self,
        organization_id: str | None = None,
        *,
        page: int | None = None,
        page_size: int | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch organization aircraft roster from IF v3."""
        org_id = organization_id or self._organization_id
        params: dict[str, Any] = {}
        if page is not None:
            params["page"] = page
        if page_size is not None:
            params["pageSize"] = page_size
        payload = await self._request(
            "GET",
            f"/live/organizations/{org_id}/aircraft",
            params=params or None,
        )
        return self._extract_list_payload(payload)

    async def list_organization_members(
        self,
        organization_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch organization members from IF v3."""
        org_id = organization_id or self._organization_id
        payload = await self._request(
            "GET",
            f"/live/organizations/{org_id}/members",
        )
        return self._extract_list_payload(payload)

    async def get_aircraft_position(self, aircraft_id: str) -> dict[str, Any]:
        """Fetch persistent position and telemetry for a single aircraft from IF v3."""
        payload = await self._request("GET", f"/live/aircraft/{aircraft_id}/position")
        return self._extract_dict_payload(payload)

    async def list_organization_schedules(
        self,
        organization_id: str | None = None,
        *,
        page: int | None = None,
        page_size: int | None = None,
        strict: bool = False,
    ) -> list[dict[str, Any]]:
        """Fetch organization schedules from IF v3, auto-paginating when page is omitted.

        When a later page fails, returns the pages before it, or raises if ``strict``.
        """
        org_id = organization_id or self._organization_id
        if page is not None:
            params: dict[str, Any] = {"page": page}
            if page_size is not None:
                params["pageSize"] = page_size
            payload = await self._request(
                "GET",
                f"/live/organizations/{org_id}/schedules",
                params=params,
            )
            return self._extract_list_payload(payload)

        effective_page_size = page_size if page_size is not None else 100
        first_params: dict[str, Any] = {"page": 1, "pageSize": effective_page_size}
        first_payload = await self._request(
            "GET",
            f"/live/organizations/{org_id}/schedules",
            params=first_params,
        )
        all_items = self._extract_list_payload(first_payload)
        total_pages = 1
        if isinstance(first_payload, dict) and isinstance(first_payload.get("result"), dict):
            raw_total = first_payload["result"].get("totalPages")
            if isinstance(raw_total, int) and raw_total > 1:
                total_pages = raw_total

        for next_page in range(2, total_pages + 1):
            try:
                next_payload = await self._request(
                    "GET",
                    f"/live/organizations/{org_id}/schedules",
                    params={"page": next_page, "pageSize": effective_page_size},
                )
                all_items.extend(self._extract_list_payload(next_payload))
            except IFLiveAPIError as exc:
                if strict:
                    raise
                logger.warning(
                    "Stopping schedule pagination at page %d/%d due to upstream error: %s",
                    next_page,
                    total_pages,
                    exc,
                )
                break

        return all_items

    async def list_liveries(self) -> list[dict[str, Any]]:
        """Fetch every aircraft livery from PublicApi v3."""
        payload = await self._request("GET", "/aircraft/liveries", use_server_token=True)
        return self._extract_list_payload(payload)

    async def get_sessions(self) -> list[dict[str, Any]]:
        """Fetch active Infinite Flight multiplayer sessions from PublicApi v3."""
        payload = await self._request("GET", "/sessions", use_server_token=True)
        return self._extract_list_payload(payload)

    async def get_flights(self, session_id: str) -> list[dict[str, Any]]:
        """Fetch all active flights in a multiplayer session from PublicApi v3."""
        payload = await self._request(
            "GET",
            f"/sessions/{session_id}/flights",
            use_server_token=True,
        )
        return self._extract_list_payload(payload)

    async def get_flight_route(self, session_id: str, flight_id: str) -> list[dict[str, Any]]:
        """Fetch chronological breadcrumb route points for a flight from PublicApi v3."""
        payload = await self._request(
            "GET",
            f"/sessions/{session_id}/flights/{flight_id}/route",
            use_server_token=True,
        )
        return self._extract_list_payload(payload)

    async def get_flight_plan(self, session_id: str, flight_id: str) -> dict[str, Any]:
        """Fetch filed flight plan for a flight from PublicApi v3."""
        payload = await self._request(
            "GET",
            f"/sessions/{session_id}/flights/{flight_id}/flightplan",
            use_server_token=True,
        )
        return self._extract_dict_payload(payload)

    async def get_user_flights(
        self,
        user_id: str,
        *,
        page: int | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch recent flight history for an Infinite Flight user from PublicApi v3."""
        params: dict[str, Any] = {}
        if page is not None:
            params["page"] = page
        payload = await self._request(
            "GET",
            f"/users/{user_id}/flights",
            params=params or None,
            use_server_token=True,
        )
        return self._extract_list_payload(payload)

    async def create_aircraft_schedule(
        self,
        aircraft_id: str,
        *,
        callsign: str,
        origin_icao: str,
        destination_icao: str,
        flight_type: int = 1,
        is_timeless: bool = True,
        briefing: str | None = None,
        scheduled_departure_utc: datetime | str | None = None,
        scheduled_arrival_utc: datetime | str | None = None,
    ) -> dict[str, Any]:
        """Create a schedule for an organization aircraft via live:schedules.write.

        The new schedule is appended to the end of the aircraft's schedule list.
        `briefing` and the scheduled times are only sent when set; a timeless
        schedule (the default) carries no times.
        """
        payload = await self._request(
            "POST",
            f"/live/aircraft/{aircraft_id}/schedules",
            json_body=self._build_schedule_request_body(
                callsign=callsign,
                origin_icao=origin_icao,
                destination_icao=destination_icao,
                flight_type=flight_type,
                is_timeless=is_timeless,
                briefing=briefing,
                scheduled_departure_utc=scheduled_departure_utc,
                scheduled_arrival_utc=scheduled_arrival_utc,
            ),
            retry_on_ambiguous=False,
        )
        return self._extract_dict_payload(payload)

    async def update_aircraft_schedule(
        self,
        schedule_id: str,
        *,
        callsign: str,
        origin_icao: str,
        destination_icao: str,
        flight_type: int = 1,
        is_timeless: bool = True,
        briefing: str | None = None,
        scheduled_departure_utc: datetime | str | None = None,
        scheduled_arrival_utc: datetime | str | None = None,
        flight_plan: Any | None = None,
    ) -> dict[str, Any]:
        """Update a schedule via PUT /live/schedules/{scheduleId} (same body as create).

        `flight_plan` resends the schedule's stored plan (parsed from the read)
        so Infinite Flight does not wipe it; it is omitted when None.
        """
        payload = await self._request(
            "PUT",
            f"/live/schedules/{schedule_id}",
            json_body=self._build_schedule_request_body(
                callsign=callsign,
                origin_icao=origin_icao,
                destination_icao=destination_icao,
                flight_type=flight_type,
                is_timeless=is_timeless,
                briefing=briefing,
                scheduled_departure_utc=scheduled_departure_utc,
                scheduled_arrival_utc=scheduled_arrival_utc,
                flight_plan=flight_plan,
            ),
            retry_on_ambiguous=False,
        )
        return self._extract_dict_payload(payload)

    async def delete_aircraft_schedule(self, schedule_id: str) -> bool:
        """Delete a schedule via DELETE /live/schedules/{scheduleId}."""
        payload = await self._request(
            "DELETE",
            f"/live/schedules/{schedule_id}",
            retry_on_ambiguous=False,
        )
        return payload is True or (isinstance(payload, dict) and payload.get("result") is True)

    @staticmethod
    def _build_schedule_request_body(
        *,
        callsign: str,
        origin_icao: str,
        destination_icao: str,
        flight_type: int,
        is_timeless: bool,
        briefing: str | None,
        scheduled_departure_utc: datetime | str | None,
        scheduled_arrival_utc: datetime | str | None,
        flight_plan: Any | None = None,
    ) -> dict[str, Any]:
        """Build an IF v3 ScheduleRequest body from gateway-side parameters."""
        body: dict[str, Any] = {
            "callsign": callsign,
            "flightType": flight_type,
            "originIcao": origin_icao,
            "destinationIcao": destination_icao,
            "isTimeless": is_timeless,
        }
        if briefing:
            body["briefing"] = briefing
        if flight_plan is not None:
            body["flightPlan"] = flight_plan
        if not is_timeless:
            departure = IFLiveClient._format_if_utc(scheduled_departure_utc)
            arrival = IFLiveClient._format_if_utc(scheduled_arrival_utc)
            if departure is not None:
                body["scheduledDepartureUtc"] = departure
            if arrival is not None:
                body["scheduledArrivalUtc"] = arrival
        return body

    @staticmethod
    def _format_if_utc(value: datetime | str | None) -> str | None:
        """Serialize a datetime or ISO string as an IF v3 UTC date-time string."""
        if value is None or value == "":
            return None
        if isinstance(value, str):
            return value
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat().replace("+00:00", "Z")

    async def reorder_aircraft_schedule(
        self,
        aircraft_id: str,
        schedule_id: str,
        *,
        after_id: str | None,
    ) -> bool:
        """Move one schedule to directly after `after_id` (None moves it to the top)."""
        payload = await self._request(
            "PUT",
            f"/live/aircraft/{aircraft_id}/schedules/reorder",
            json_body={"scheduleId": schedule_id, "afterId": after_id},
        )
        return isinstance(payload, dict) and payload.get("result") is True

    async def assign_schedule_crew(
        self,
        schedule_id: str,
        user_id: str,
        *,
        role: int = 0,
    ) -> dict[str, Any]:
        """Assign or update an organization member on an IF v3 schedule."""
        payload = await self._request(
            "PUT",
            f"/live/schedules/{schedule_id}/crew/{user_id}",
            json_body={"role": role},
        )
        return self._extract_dict_payload(payload)

    async def remove_schedule_crew(
        self,
        schedule_id: str,
        user_id: str,
    ) -> dict[str, Any]:
        """Remove a crew assignment from an IF v3 schedule."""
        payload = await self._request(
            "DELETE",
            f"/live/schedules/{schedule_id}/crew/{user_id}",
        )
        return self._extract_dict_payload(payload)

    async def get_aircraft_flights(
        self,
        aircraft_id: str,
        *,
        page: int | None = None,
        page_size: int | None = None,
    ) -> dict[str, Any]:
        """Fetch one page of an aircraft's flight log from IF v3 (newest first).

        Org-scoped ``GET /live/aircraft/{aircraftId}/flights`` (scope
        ``live:aircraft.read``), always on the rotating admin token pool.
        Returns the ``Page`` result dict (``items``, ``page``, ``pageSize``,
        ``totalCount``, ``totalPages``). Callers must keep responses only in
        the in-memory cache per the Infinite Flight data rules.
        """
        params: dict[str, Any] = {}
        if page is not None:
            params["page"] = page
        if page_size is not None:
            params["pageSize"] = page_size
        payload = await self._request(
            "GET",
            f"/live/aircraft/{aircraft_id}/flights",
            params=params or None,
        )
        return self._extract_dict_payload(payload)
