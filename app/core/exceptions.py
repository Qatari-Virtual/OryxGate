"""Global exception handlers, error envelopes, and exception registration."""

import http
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import ORJSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger("oryxgate.exceptions")


class IFLiveAuthError(Exception):
    """Raised when Infinite Flight OAuth authentication or token refresh fails."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str | None = None,
        status_code: int | None = None,
        pilot_id: int | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.status_code = status_code
        self.pilot_id = pilot_id


class IFLiveAPIError(Exception):
    """Raised when Infinite Flight Live API v3 returns an upstream error."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str | None = None,
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.status_code = status_code
        self.retry_after = retry_after


class IFLiveRateLimitError(IFLiveAPIError):
    """Raised when Infinite Flight Live API v3 rate limits persist after retries."""


class MonitorStoreError(Exception):
    """Raised when the database fails or the monitor tables are missing."""


class CrewCenterAPIError(Exception):
    """Raised when the Crew Center PHP API returns an error or is unreachable."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str | None = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.status_code = status_code

HTTP_422: int = getattr(status, "HTTP_422_UNPROCESSABLE_CONTENT", 422)

_STATUS_CODE_TO_ERROR_CODE: dict[int, str] = {
    status.HTTP_400_BAD_REQUEST: "BAD_REQUEST",
    status.HTTP_401_UNAUTHORIZED: "UNAUTHORIZED",
    status.HTTP_403_FORBIDDEN: "FORBIDDEN",
    status.HTTP_404_NOT_FOUND: "NOT_FOUND",
    status.HTTP_405_METHOD_NOT_ALLOWED: "METHOD_NOT_ALLOWED",
    status.HTTP_408_REQUEST_TIMEOUT: "REQUEST_TIMEOUT",
    status.HTTP_409_CONFLICT: "CONFLICT",
    HTTP_422: "VALIDATION_ERROR",
    status.HTTP_429_TOO_MANY_REQUESTS: "RATE_LIMITED",
    status.HTTP_500_INTERNAL_SERVER_ERROR: "INTERNAL_SERVER_ERROR",
    status.HTTP_502_BAD_GATEWAY: "BAD_GATEWAY",
    status.HTTP_503_SERVICE_UNAVAILABLE: "SERVICE_UNAVAILABLE",
    status.HTTP_504_GATEWAY_TIMEOUT: "GATEWAY_TIMEOUT",
}


def get_request_id(request: Request) -> str:
    """Extract or lazily create a request identifier for the given request."""
    if hasattr(request, "state") and hasattr(request.state, "request_id"):
        return str(request.state.request_id)
    return f"req_{uuid.uuid4().hex[:12]}"


def current_iso_timestamp() -> str:
    """Return formatted UTC ISO 8601 timestamp string ending in Z."""
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def build_error_envelope(
    *,
    code: str,
    message: str,
    detail: Any = None,
    request_id: str,
) -> dict[str, Any]:
    """Construct standard RFC/OryxGate error response dictionary."""
    return {
        "success": False,
        "error": {
            "code": code,
            "message": message,
            "detail": detail,
        },
        "meta": {
            "timestamp": current_iso_timestamp(),
            "request_id": request_id,
        },
    }


async def http_exception_handler(
    request: Request,
    exc: StarletteHTTPException,
) -> ORJSONResponse:
    """Global handler for Starlette and FastAPI HTTPExceptions."""
    request_id = get_request_id(request)
    status_code = exc.status_code
    error_code = _STATUS_CODE_TO_ERROR_CODE.get(
        status_code,
        f"HTTP_{status_code}",
    )

    detail_content: Any = None
    message: str
    if isinstance(exc.detail, str):
        message = exc.detail
    elif isinstance(exc.detail, dict):
        message = str(exc.detail.get("message", http.HTTPStatus(status_code).phrase))
        detail_content = exc.detail
    elif isinstance(exc.detail, list):
        message = http.HTTPStatus(status_code).phrase
        detail_content = exc.detail
    else:
        message = http.HTTPStatus(status_code).phrase

    headers = dict(exc.headers) if exc.headers else {}
    headers["X-Request-ID"] = request_id

    content = build_error_envelope(
        code=error_code,
        message=message,
        detail=detail_content,
        request_id=request_id,
    )
    return ORJSONResponse(
        status_code=status_code,
        content=content,
        headers=headers,
    )


async def validation_exception_handler(
    request: Request,
    exc: RequestValidationError,
) -> ORJSONResponse:
    """Global handler for FastAPI / Pydantic RequestValidationErrors."""
    request_id = get_request_id(request)
    headers = {"X-Request-ID": request_id}

    content = build_error_envelope(
        code="VALIDATION_ERROR",
        message="Request validation failed",
        detail=jsonable_encoder(exc.errors()),
        request_id=request_id,
    )
    return ORJSONResponse(
        status_code=HTTP_422,
        content=content,
        headers=headers,
    )


async def unhandled_exception_handler(
    request: Request,
    exc: Exception,
) -> ORJSONResponse:
    """Catch-all global handler for unhandled exceptions to prevent HTML tracebacks."""
    request_id = get_request_id(request)
    logger.exception(
        "Unhandled server exception occurred during request %s: %s",
        request_id,
        exc,
    )
    headers = {"X-Request-ID": request_id}

    content = build_error_envelope(
        code="INTERNAL_SERVER_ERROR",
        message="An internal server error occurred.",
        detail=None,
        request_id=request_id,
    )
    return ORJSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content=content,
        headers=headers,
    )


def _build_upstream_error_response(
    *,
    request: Request,
    status_code: int,
    code: str,
    message: str,
    extra_headers: dict[str, str] | None = None,
) -> ORJSONResponse:
    request_id = get_request_id(request)
    headers = {"X-Request-ID": request_id}
    if extra_headers:
        headers.update(extra_headers)
    content = build_error_envelope(
        code=code,
        message=message,
        detail=None,
        request_id=request_id,
    )
    return ORJSONResponse(status_code=status_code, content=content, headers=headers)


async def if_live_rate_limit_handler(
    request: Request,
    exc: IFLiveRateLimitError,
) -> ORJSONResponse:
    """Return structured 429 JSON error when all upstream IF tokens are rate-limited."""
    extra = {"Retry-After": str(int(exc.retry_after))} if exc.retry_after else None
    return _build_upstream_error_response(
        request=request,
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        code=exc.error_code or "UPSTREAM_RATE_LIMITED",
        message=str(exc),
        extra_headers=extra,
    )


async def if_live_api_error_handler(
    request: Request,
    exc: IFLiveAPIError,
) -> ORJSONResponse:
    """Return structured 502/503 JSON error when upstream IF API fails."""
    status_code = (
        status.HTTP_503_SERVICE_UNAVAILABLE
        if exc.status_code in (503, 504)
        else status.HTTP_502_BAD_GATEWAY
    )
    return _build_upstream_error_response(
        request=request,
        status_code=status_code,
        code=exc.error_code or "UPSTREAM_ERROR",
        message=str(exc),
    )


async def if_live_auth_error_handler(
    request: Request,
    exc: IFLiveAuthError,
) -> ORJSONResponse:
    """Return structured 503 JSON error when no valid IF admin tokens are available."""
    return _build_upstream_error_response(
        request=request,
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        code=exc.error_code or "UPSTREAM_AUTH_UNAVAILABLE",
        message=str(exc),
    )


async def crew_center_api_error_handler(
    request: Request,
    exc: CrewCenterAPIError,
) -> ORJSONResponse:
    """Return structured 502/504 JSON error when Crew Center PHP API fails."""
    status_code = (
        status.HTTP_504_GATEWAY_TIMEOUT
        if exc.status_code == 504
        else status.HTTP_502_BAD_GATEWAY
    )
    return _build_upstream_error_response(
        request=request,
        status_code=status_code,
        code=exc.error_code or "CREW_CENTER_ERROR",
        message=str(exc),
    )


async def monitor_store_error_handler(
    request: Request,
    exc: MonitorStoreError,
) -> ORJSONResponse:
    """Return structured 503 JSON error when the monitor tables cannot be used."""
    logger.warning("Monitor tables unavailable: %s", exc.__cause__ or exc)
    return _build_upstream_error_response(
        request=request,
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        code="MONITORS_UNAVAILABLE",
        message=str(exc),
    )


def register_exception_handlers(app: FastAPI) -> None:
    """Register all global exception handlers onto the FastAPI application instance."""
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, validation_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(IFLiveRateLimitError, if_live_rate_limit_handler)  # type: ignore[arg-type]
    app.add_exception_handler(IFLiveAPIError, if_live_api_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(IFLiveAuthError, if_live_auth_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(CrewCenterAPIError, crew_center_api_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(MonitorStoreError, monitor_store_error_handler)  # type: ignore[arg-type]
    app.add_exception_handler(Exception, unhandled_exception_handler)
