"""FastAPI Application Factory and Lifecycle Management."""

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.responses import ORJSONResponse
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Host

from app import __version__
from app.api.dev import router as dev_router
from app.api.v1 import v1_router
from app.api.v1.monitor_source import build_monitor_worker
from app.config import Settings, get_settings
from app.core.exceptions import register_exception_handlers, unhandled_exception_handler
from app.identity.main import create_identity_app
from app.services import request_history
from app.services.aircraft_flights import FLIGHT_LOG_CACHE_PREFIX, FLIGHT_LOG_PRUNE_SECONDS
from app.upstream.database import DatabaseManager, get_db_manager

logger = logging.getLogger("oryxgate.http")


logger = logging.getLogger("oryxgate.http")


def _configure_logging() -> None:
    """Attach a timestamped formatter to the oryxgate logger hierarchy if unconfigured."""
    oryx_logger = logging.getLogger("oryxgate")
    if not oryx_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter(
                fmt="%(asctime)s.%(msecs)03d %(levelname)s [%(name)s] %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        oryx_logger.addHandler(handler)
        oryx_logger.setLevel(logging.INFO)
        oryx_logger.propagate = False


class RequestIdMiddleware(BaseHTTPMiddleware):
    """Ensure every HTTP request has a unique tracing request_id attached."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        started = time.perf_counter()
        req_id = request.headers.get("X-Request-ID")
        if not req_id or not req_id.strip():
            req_id = f"req_{uuid.uuid4().hex[:12]}"
        request.state.request_id = req_id

        try:
            response = await call_next(request)
        except Exception as exc:
            response = await unhandled_exception_handler(request, exc)

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        client_host = request.client.host if request.client else "-"
        asyncio.get_running_loop().call_soon(
            logger.info,
            '%s - "%s %s" %d (%.1fms) [%s]',
            client_host,
            request.method,
            request.url.path,
            response.status_code,
            elapsed_ms,
            req_id,
        )
        response.headers["X-Request-ID"] = req_id
        response.headers["X-Process-Time-Ms"] = f"{elapsed_ms:.1f}"
        return response


def history_db(app: FastAPI) -> DatabaseManager:
    state = app.state
    return getattr(state, "db_manager", None) or getattr(state, "db", None) or get_db_manager()


async def save_request_history(app: FastAPI) -> None:
    """Write the Infinite Flight request counts to the database now and then."""
    while True:
        await asyncio.sleep(request_history.FLUSH_SECONDS)
        await request_history.flush(history_db(app))


async def prune_flight_log_cache(app: FastAPI) -> None:
    """Drop expired flight log pages: Infinite Flight data may not be kept."""
    while True:
        await asyncio.sleep(FLIGHT_LOG_PRUNE_SECONDS)
        cache = getattr(app.state, "cache", None)
        if cache is not None:
            cache.prune_expired(FLIGHT_LOG_CACHE_PREFIX)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Application lifespan manager for startup and shutdown hooks."""
    if not hasattr(app.state, "start_time") or app.state.start_time is None:
        app.state.start_time = time.monotonic()
    settings_provider = app.dependency_overrides.get(get_settings, get_settings)
    settings = settings_provider()
    if not isinstance(getattr(app.state, "db", None), DatabaseManager):
        app.state.db = DatabaseManager(settings)
    saver = asyncio.create_task(save_request_history(app))
    pruner = asyncio.create_task(prune_flight_log_cache(app))
    monitor_worker = build_monitor_worker(app, settings) if settings.monitor_enabled else None
    if monitor_worker is not None:
        monitor_worker.start()
    yield
    if monitor_worker is not None:
        await monitor_worker.stop()
    pruner.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await pruner
    saver.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await saver
    await request_history.flush(history_db(app))
    warmer = getattr(app.state, "fleet_warmer", None)
    if warmer is not None:
        await warmer.stop()
    db: DatabaseManager | None = getattr(app.state, "db", None)
    if db is not None:
        await db.close()
    identity: FastAPI | None = app.state.identity_app
    if identity is not None:
        # Mounted apps get no lifespan events of their own.
        async with identity.router.lifespan_context(identity):
            pass


def load_identity_app() -> FastAPI | None:
    """Build the sign-in service, or return None so a setup problem never stops the gateway."""
    try:
        return create_identity_app()
    except Exception as exc:
        logger.warning("Sign-in service is disabled: %s", exc)
        return None


def create_app(settings: Settings | None = None, identity_app: FastAPI | None = None) -> FastAPI:
    """Create and configure an OryxGate FastAPI application instance."""
    _configure_logging()
    app = FastAPI(
        title="OryxGate API Gateway",
        description="Asynchronous API Gateway, state fusion engine, and caching microservice for virtual aviation operations.",
        version=__version__,
        default_response_class=ORJSONResponse,
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url=None,
        openapi_url="/openapi.json",
    )

    # Initial start time fallback for immediate test client execution
    app.state.start_time = time.monotonic()
    app.default_response_class = ORJSONResponse  # type: ignore[attr-defined]
    if settings is not None:
        app.dependency_overrides[get_settings] = lambda: settings

    # Middlewares
    app.add_middleware(RequestIdMiddleware)

    # Global Exception Handlers
    register_exception_handlers(app)

    # Routers
    app.include_router(v1_router)
    app.include_router(dev_router)

    # The sign-in service answers only on the hostname of AUTH_ISSUER.
    app.state.identity_app = identity_app
    if identity_app is not None:
        host = urlsplit(identity_app.state.identity.settings.auth_issuer).hostname
        app.router.routes.insert(0, Host(str(host), app=identity_app))

    return app


app = create_app(identity_app=load_identity_app())
