"""Async Crew Center PHP API Client for PIREPs and Aircraft Catalog (TASK-3.4)."""

import logging
from types import TracebackType
from typing import Any

import httpx
import orjson
from pydantic import SecretStr

from app.core.exceptions import CrewCenterAPIError

logger = logging.getLogger("oryxgate.upstream.crew_center")

__all__ = ["CrewCenterAPIError", "CrewCenterAPIManager"]


class CrewCenterAPIManager:
    """Async HTTP client for the Crew Center PHP API."""

    def __init__(
        self,
        base_url: str,
        api_key: str | SecretStr,
        *,
        http_client: httpx.AsyncClient | None = None,
        request_timeout: float = 15.0,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = (
            api_key.get_secret_value() if isinstance(api_key, SecretStr) else api_key
        )
        self._http_client = http_client
        self._owns_client = http_client is None
        self._request_timeout = request_timeout

    async def __aenter__(self) -> "CrewCenterAPIManager":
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

    def _sanitize_error(self, message: str) -> str:
        """Strip any accidental occurrence of the Crew Center API key from error strings."""
        if self._api_key:
            return message.replace(self._api_key, "***")
        return message

    async def _request(
        self,
        method: str,
        path: str,
        *,
        data: dict[str, Any] | None = None,
    ) -> Any:
        """Send an authenticated request to the Crew Center PHP API."""
        client = self._ensure_client()
        url = f"{self._base_url}{path}"
        params = {"apikey": self._api_key}

        try:
            response = await client.request(
                method,
                url,
                params=params,
                data=data,
                headers={"Accept": "application/json"},
            )
        except httpx.TimeoutException as exc:
            logger.warning("Crew Center API timeout on %s %s", method, path)
            raise CrewCenterAPIError(
                f"Crew Center API request timed out on {method} {path}",
                error_code="GATEWAY_TIMEOUT",
                status_code=504,
            ) from exc
        except httpx.RequestError as exc:
            sanitized = self._sanitize_error(str(exc))
            logger.warning("Crew Center API network error on %s %s: %s", method, path, sanitized)
            raise CrewCenterAPIError(
                f"Crew Center API unreachable on {method} {path}: {sanitized}",
                error_code="BAD_GATEWAY",
                status_code=502,
            ) from exc

        if response.status_code >= 400:
            logger.warning(
                "Crew Center API returned HTTP %d on %s %s",
                response.status_code,
                method,
                path,
            )
            raise CrewCenterAPIError(
                f"Crew Center API returned HTTP {response.status_code} on {method} {path}",
                error_code="UPSTREAM_ERROR",
                status_code=response.status_code,
            )

        if not response.content:
            return {}

        try:
            payload: Any = orjson.loads(response.content)
        except orjson.JSONDecodeError as exc:
            raise CrewCenterAPIError(
                f"Invalid JSON response from Crew Center API on {method} {path}",
                error_code="INVALID_UPSTREAM_JSON",
                status_code=502,
            ) from exc

        self._check_php_error_envelope(payload)
        return payload

    @staticmethod
    def _check_php_error_envelope(payload: Any) -> None:
        """Raise CrewCenterAPIError if PHP JSON body indicates an application-level failure."""
        if not isinstance(payload, dict):
            return

        if payload.get("success") is False:
            msg = str(
                payload.get("message")
                or payload.get("error")
                or "Crew Center API rejected request"
            )
            raise CrewCenterAPIError(
                msg,
                error_code="CC_PHP_ERROR",
                status_code=502,
            )

        raw_status = payload.get("status")
        if (
            raw_status is not None
            and not isinstance(raw_status, bool)
            and isinstance(raw_status, int)
            and raw_status != 0
        ):
            msg = str(
                payload.get("message")
                or payload.get("error")
                or f"Crew Center API returned status={raw_status}"
            )
            raise CrewCenterAPIError(
                msg,
                error_code="CC_PHP_ERROR",
                status_code=502,
            )

        error_val = payload.get("error")
        if isinstance(error_val, str) and error_val.strip():
            raise CrewCenterAPIError(
                error_val.strip(),
                error_code="CC_PHP_ERROR",
                status_code=502,
            )

    async def submit_pirep(
        self,
        *,
        pilot_id: int,
        flight_num: str,
        departure: str,
        arrival: str,
        flight_time: str,
        date: str,
        aircraft_id: int,
        fuel_used: float,
        multiplier: str | None = None,
        if_aircraft_id: str | None = None,
        if_flight_id: str | None = None,
    ) -> dict[str, Any]:
        """Submit a PIREP to the Crew Center PHP backend via form-encoded POST /pireps."""
        form_data: dict[str, Any] = {
            "pilotid": pilot_id,
            "flightnum": flight_num,
            "departure": departure,
            "arrival": arrival,
            "flighttime": flight_time,
            "date": date,
            "aircraft": aircraft_id,
            "fuel": fuel_used,
        }
        if multiplier is not None and multiplier.strip():
            form_data["multi"] = multiplier.strip()
        if if_aircraft_id is not None and if_aircraft_id.strip():
            form_data["if_aircraft_id"] = if_aircraft_id.strip()
        if if_flight_id is not None and if_flight_id.strip():
            form_data["if_flight_id"] = if_flight_id.strip()

        payload = await self._request("POST", "/pireps", data=form_data)
        if not isinstance(payload, dict):
            raise CrewCenterAPIError(
                "Unexpected non-object response from Crew Center /pireps",
                error_code="INVALID_UPSTREAM_JSON",
                status_code=502,
            )

        raw_id = payload.get("pirep_id") if "pirep_id" in payload else payload.get("id")
        pirep_id: int | None = None
        if raw_id is not None and not isinstance(raw_id, bool):
            try:
                pirep_id = int(raw_id)
            except (TypeError, ValueError):
                pirep_id = None

        raw_status = payload.get("status", 0)
        status_val = int(raw_status) if isinstance(raw_status, int) and not isinstance(raw_status, bool) else 0
        message = str(payload.get("message") or "PIREP submitted successfully.")

        return {
            "status": status_val,
            "pirep_id": pirep_id,
            "message": message,
        }

    @staticmethod
    def _parse_aircraft_id(raw_id: Any) -> int | None:
        if raw_id is None or isinstance(raw_id, bool):
            return None
        try:
            return int(raw_id)
        except (TypeError, ValueError):
            return None

    async def fetch_all_aircraft(self) -> dict[str, int]:
        """Fetch active Crew Center aircraft catalog and map ICAO/names to numeric IDs."""
        payload = await self._request("GET", "/aircraft")
        mapping: dict[str, int] = {}

        if isinstance(payload, dict):
            # Support direct mapping {"A359": 14, ...}
            nested_list: Any = None
            for key in ("aircraft", "result", "data", "items"):
                if isinstance(payload.get(key), list):
                    nested_list = payload[key]
                    break
            if nested_list is None:
                for key, val in payload.items():
                    parsed_id = self._parse_aircraft_id(val)
                    if parsed_id is not None and isinstance(key, str) and key.strip():
                        mapping[key.strip()] = parsed_id
                return mapping
            items = nested_list
        elif isinstance(payload, list):
            items = payload
        else:
            return mapping

        for item in items:
            if not isinstance(item, dict):
                continue
            parsed_id = self._parse_aircraft_id(
                item.get("id") if "id" in item else item.get("aircraft_id")
            )
            if parsed_id is None:
                continue
            for field in ("icao", "name", "fullname", "model"):
                label = item.get(field)
                if isinstance(label, str) and label.strip():
                    mapping[label.strip()] = parsed_id

        return mapping
