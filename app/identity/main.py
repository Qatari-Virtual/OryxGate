"""The identity ASGI app. `app.main` mounts it on the AUTH_ISSUER hostname."""

import logging
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from starlette.middleware.base import RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from app import __version__
from app.identity import passwords
from app.identity.clients import load_clients
from app.identity.config import IdentitySettings, get_identity_settings
from app.identity.keys import Signer
from app.identity.pages import LOGO_URL
from app.identity.ratelimit import FailureLimiter
from app.identity.routes import Identity, router
from app.identity.store import IdentityStore, MySQLIdentityStore
from app.upstream.database import DatabaseManager

# form-action is deliberately absent: browsers apply it to the redirect back to the client app.
_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; "
    f"img-src {LOGO_URL}; base-uri 'none'; frame-ancestors 'none'"
)


def _configure_logging() -> None:
    log = logging.getLogger("oryxgate")
    if not log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)
        log.propagate = False


def create_identity_app(
    settings: IdentitySettings | None = None, store: IdentityStore | None = None
) -> FastAPI:
    """Build the identity app. Fails fast on a bad key or client registry."""
    _configure_logging()
    settings = settings or get_identity_settings()
    database = None
    if store is None:
        database = DatabaseManager(settings=settings, maxsize=5)
        store = MySQLIdentityStore(database)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        if database is not None:
            await database.close()

    app = FastAPI(
        title="Qatari Virtual Identity",
        version=__version__,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.identity = Identity(
        settings=settings,
        store=store,
        clients=load_clients(settings.auth_clients_file),
        signer=Signer(settings.auth_signing_key_path, settings.auth_issuer),
        limiter=FailureLimiter(),
        dummy_hash=passwords.make_hash(secrets.token_urlsafe(16), settings.auth_bcrypt_rounds),
    )

    @app.middleware("http")
    async def security_headers(request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers["Content-Security-Policy"] = _CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    app.include_router(router)
    return app
