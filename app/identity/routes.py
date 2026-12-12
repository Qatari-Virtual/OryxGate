"""OpenID Connect authorization code flow with PKCE, login and logout."""

import asyncio
import base64
import binascii
import hashlib
import logging
import secrets
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Annotated
from urllib.parse import parse_qs, parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from app.identity import pages, passwords
from app.identity.clients import Client
from app.identity.config import IdentitySettings
from app.identity.keys import Signer
from app.identity.ratelimit import FailureLimiter
from app.identity.store import AuthCode, IdentityStore, Pilot, Session

logger = logging.getLogger("oryxgate.identity")
router = APIRouter()

LOGIN_ERROR = "Incorrect email or password."
AUTHORIZE_PREFIX = "/oauth/authorize?"
_MAX_BODY = 16_384


@dataclass(slots=True)
class Identity:
    """Everything a request handler needs, bound once to app.state."""

    settings: IdentitySettings
    store: IdentityStore
    clients: dict[str, Client]
    signer: Signer
    limiter: FailureLimiter
    dummy_hash: str

    def cookie_name(self, name: str) -> str:
        return f"__Host-{name}" if self.settings.secure_cookies else name


def get_identity(request: Request) -> Identity:
    identity: Identity = request.app.state.identity
    return identity


Ctx = Annotated[Identity, Depends(get_identity)]


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _epoch(value: datetime) -> int:
    return int(value.replace(tzinfo=UTC).timestamp())


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _equal(left: str, right: str) -> bool:
    return secrets.compare_digest(left.encode(), right.encode())


def _with_query(url: str, params: dict[str, str]) -> str:
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    query += [(k, v) for k, v in params.items() if v]
    return urlunsplit(parts._replace(query=urlencode(query)))


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


async def _form(request: Request) -> dict[str, str]:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > _MAX_BODY:
            return {}
    parsed = parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True)
    return {key: values[0] for key, values in parsed.items()}


def _set_cookie(identity: Identity, response: Response, name: str, value: str, max_age: int) -> None:
    response.set_cookie(
        identity.cookie_name(name),
        value,
        max_age=max_age,
        path="/",
        httponly=True,
        secure=identity.settings.secure_cookies,
        samesite="lax",
    )


def _form_page(identity: Identity, request: Request, render: str, status: int = 200) -> HTMLResponse:
    """Wrap a page containing `{csrf}` output and keep the CSRF cookie in step."""
    response = HTMLResponse(render, status_code=status)
    _set_cookie(identity, response, "qv_csrf", _csrf_token(identity, request), 3600)
    return response


def _csrf_token(identity: Identity, request: Request) -> str:
    existing = request.cookies.get(identity.cookie_name("qv_csrf"))
    if existing and len(existing) >= 32:
        return existing
    if not hasattr(request.state, "csrf"):
        request.state.csrf = secrets.token_urlsafe(32)
    token: str = request.state.csrf
    return token


def _csrf_ok(identity: Identity, request: Request, submitted: str) -> bool:
    cookie = request.cookies.get(identity.cookie_name("qv_csrf"), "")
    return bool(cookie) and _equal(cookie, submitted)


async def _current_session(identity: Identity, request: Request) -> tuple[Session, Pilot] | None:
    token = request.cookies.get(identity.cookie_name("qv_sso"))
    if not token:
        return None
    session = await identity.store.get_session(_sha256(token))
    if session is None or session.expires_at <= _now():
        return None
    pilot = await identity.store.get_active_pilot(session.pilot_id)
    if pilot is None or not _equal(session.password_fingerprint, _sha256(pilot.password)):
        await identity.store.delete_session(session.session_hash)
        return None
    return session, pilot


def _claims(pilot: Pilot) -> dict[str, str | None]:
    return {
        "sub": str(pilot.id),
        "callsign": pilot.callsign,
        "name": pilot.name,
        "email": pilot.email,
        "discordid": pilot.discordid,
        "ifuserid": pilot.ifuserid,
    }


# --- Discovery ---------------------------------------------------------------


@router.get("/.well-known/openid-configuration")
async def discovery(identity: Ctx) -> JSONResponse:
    issuer = identity.settings.auth_issuer
    return JSONResponse(
        {
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}/oauth/authorize",
            "token_endpoint": f"{issuer}/oauth/token",
            "userinfo_endpoint": f"{issuer}/oauth/userinfo",
            "jwks_uri": f"{issuer}/oauth/jwks",
            "end_session_endpoint": f"{issuer}/logout",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code"],
            "subject_types_supported": ["public"],
            "id_token_signing_alg_values_supported": ["RS256"],
            "scopes_supported": ["openid", "profile", "email"],
            "token_endpoint_auth_methods_supported": [
                "client_secret_basic",
                "client_secret_post",
                "none",
            ],
            "code_challenge_methods_supported": ["S256"],
        },
        headers={"Cache-Control": "public, max-age=300"},
    )


@router.get("/oauth/jwks")
async def jwks(identity: Ctx) -> JSONResponse:
    return JSONResponse(
        {"keys": [identity.signer.jwk]}, headers={"Cache-Control": "public, max-age=300"}
    )


@router.get("/health")
async def health(identity: Ctx) -> JSONResponse:
    if await identity.store.ping():
        return JSONResponse({"status": "ok"})
    return JSONResponse({"status": "unavailable"}, status_code=503)


@router.get("/")
async def root() -> RedirectResponse:
    return _redirect("/login")


# --- Authorization -----------------------------------------------------------


@router.get("/oauth/authorize")
async def authorize(request: Request, identity: Ctx) -> Response:
    params = dict(request.query_params)
    client = identity.clients.get(params.get("client_id", ""))
    redirect_uri = params.get("redirect_uri", "")
    if client is None or redirect_uri not in client.redirect_uris:
        message = "This application is not registered for Qatari Virtual sign-in."
        return HTMLResponse(pages.message_page("Sign-in request rejected", message), 400)

    state = params.get("state", "")

    def fail(error: str) -> RedirectResponse:
        return _redirect(_with_query(redirect_uri, {"error": error, "state": state}))

    scope = params.get("scope", "")
    challenge = params.get("code_challenge", "")
    nonce = params.get("nonce")
    if params.get("response_type") != "code":
        return fail("unsupported_response_type")
    if "openid" not in scope.split():
        return fail("invalid_scope")
    if (
        params.get("code_challenge_method") != "S256"
        or not 43 <= len(challenge) <= 128
        or len(scope) > 255
        or len(nonce or "") > 255
    ):
        return fail("invalid_request")

    prompt = params.get("prompt")
    current = None if prompt == "login" else await _current_session(identity, request)
    if current is None:
        if prompt == "none":
            return fail("login_required")
        carried = {k: v for k, v in params.items() if k != "prompt"}
        next_url = AUTHORIZE_PREFIX + urlencode(carried)
        return _redirect("/login?" + urlencode({"next": next_url}))

    session, pilot = current
    code = secrets.token_urlsafe(32)
    await identity.store.create_code(
        AuthCode(
            code_hash=_sha256(code),
            client_id=client.client_id,
            pilot_id=pilot.id,
            redirect_uri=redirect_uri,
            code_challenge=challenge,
            nonce=nonce,
            scope=scope,
            auth_time=session.auth_time,
            expires_at=_now() + timedelta(seconds=identity.settings.auth_code_ttl_seconds),
        )
    )
    return _redirect(_with_query(redirect_uri, {"code": code, "state": state}))


# --- Login -------------------------------------------------------------------


def _safe_next(value: str) -> str:
    return value if value.startswith(AUTHORIZE_PREFIX) else ""


def _app_name(identity: Identity, next_url: str) -> str:
    client_id = parse_qs(urlsplit(next_url).query).get("client_id", [""])[0]
    client = identity.clients.get(client_id)
    return client.name if client else "your account"


@router.get("/login")
async def login_form(request: Request, identity: Ctx) -> Response:
    next_url = _safe_next(request.query_params.get("next", ""))
    csrf = _csrf_token(identity, request)
    current = None if next_url else await _current_session(identity, request)
    if current:
        pilot = current[1]
        body = pages.account_page(csrf=csrf, callsign=pilot.callsign, name=pilot.name)
    else:
        body = pages.login_page(
            csrf=csrf, next_url=next_url, app_name=_app_name(identity, next_url)
        )
    return _form_page(identity, request, body)


async def _authenticate(identity: Identity, email: str, password: str) -> Pilot | None:
    candidates = await identity.store.find_active_pilots(email) if email else []
    for pilot in candidates:
        if await asyncio.to_thread(passwords.verify, password, pilot.password):
            return pilot
    if not candidates:
        # Spend comparable time for unknown emails.
        await asyncio.to_thread(passwords.verify, password, identity.dummy_hash)
    return None


async def _upgrade_hash(identity: Identity, pilot: Pilot, password: str) -> Pilot:
    rounds = identity.settings.auth_bcrypt_rounds
    cost = passwords.cost_of(pilot.password)
    if cost is None or cost >= rounds:
        return pilot
    new_hash = await asyncio.to_thread(passwords.make_hash, password, rounds)
    try:
        await identity.store.update_password(pilot.id, pilot.password, new_hash)
    except Exception:
        logger.exception("Could not upgrade password hash for pilot %s", pilot.id)
        return pilot
    logger.info("Upgraded password hash for pilot %s (cost %s -> %s)", pilot.id, cost, rounds)
    return replace(pilot, password=new_hash)


@router.post("/login")
async def login_submit(request: Request, identity: Ctx) -> Response:
    form = await _form(request)
    email = form.get("email", "").strip()
    password = form.get("password", "")
    next_url = _safe_next(form.get("next", ""))

    def page(error: str, status: int) -> HTMLResponse:
        body = pages.login_page(
            csrf=_csrf_token(identity, request),
            next_url=next_url,
            app_name=_app_name(identity, next_url),
            email=email,
            error=error,
        )
        return _form_page(identity, request, body, status)

    if not _csrf_ok(identity, request, form.get("csrf_token", "")):
        return page("Your sign-in form expired. Please try again.", 400)

    ip_key = "ip:" + (request.client.host if request.client else "-")
    email_key = "email:" + email.lower()[:254]
    settings = identity.settings
    wait = max(
        identity.limiter.retry_after(ip_key, settings.auth_max_failures_per_ip),
        identity.limiter.retry_after(email_key, settings.auth_max_failures_per_email),
    )
    if wait:
        response = page("Too many failed attempts. Please try again later.", 429)
        response.headers["Retry-After"] = str(wait)
        return response

    pilot = await _authenticate(identity, email, password) if password else None
    if pilot is None:
        identity.limiter.record(ip_key)
        identity.limiter.record(email_key)
        logger.warning("Failed sign-in from %s", ip_key)
        return page(LOGIN_ERROR, 401)

    identity.limiter.clear(email_key)
    pilot = await _upgrade_hash(identity, pilot, password)

    now = _now()
    await identity.store.purge_expired(now)
    old = request.cookies.get(identity.cookie_name("qv_sso"))
    if old:
        await identity.store.delete_session(_sha256(old))
    token = secrets.token_urlsafe(32)
    await identity.store.create_session(
        Session(
            session_hash=_sha256(token),
            pilot_id=pilot.id,
            password_fingerprint=_sha256(pilot.password),
            auth_time=now.replace(microsecond=0),
            expires_at=now + timedelta(seconds=settings.auth_session_ttl_seconds),
        )
    )
    logger.info("Pilot %s signed in", pilot.id)
    signed_in = _redirect(next_url or "/login")
    _set_cookie(identity, signed_in, "qv_sso", token, settings.auth_session_ttl_seconds)
    return signed_in


# --- Tokens ------------------------------------------------------------------


def _oauth_error(error: str, status: int = 400) -> JSONResponse:
    headers = {"WWW-Authenticate": "Basic"} if status == 401 else None
    return JSONResponse({"error": error}, status_code=status, headers=headers)


def _basic_credentials(request: Request) -> tuple[str, str] | None:
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "basic":
        return None
    try:
        user, _, secret = base64.b64decode(value, validate=True).decode().partition(":")
    except (binascii.Error, UnicodeDecodeError):
        return "", ""
    return unquote(user), unquote(secret)


@router.post("/oauth/token")
async def token(request: Request, identity: Ctx) -> Response:
    form = await _form(request)
    client_id, secret = _basic_credentials(request) or (
        form.get("client_id", ""),
        form.get("client_secret", ""),
    )
    client = identity.clients.get(client_id)
    if client is None or not client.secret_matches(secret):
        return _oauth_error("invalid_client", 401)
    if form.get("grant_type") != "authorization_code":
        return _oauth_error("unsupported_grant_type")

    now = _now()
    code = await identity.store.consume_code(_sha256(form.get("code", "")), now)
    verifier = form.get("code_verifier", "")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    if (
        code is None
        or code.expires_at <= now
        or code.client_id != client.client_id
        or code.redirect_uri != form.get("redirect_uri", "")
        or not _equal(challenge.rstrip(b"=").decode(), code.code_challenge)
    ):
        return _oauth_error("invalid_grant")
    pilot = await identity.store.get_active_pilot(code.pilot_id)
    if pilot is None:
        return _oauth_error("invalid_grant")

    ttl = identity.settings.auth_token_ttl_seconds
    issued = _epoch(now)
    times = {"iat": issued, "exp": issued + ttl}
    id_claims: dict[str, object] = {
        **_claims(pilot),
        **times,
        "aud": client.client_id,
        "auth_time": _epoch(code.auth_time),
    }
    if code.nonce:
        id_claims["nonce"] = code.nonce
    access = {
        **times,
        "sub": str(pilot.id),
        "aud": f"{identity.settings.auth_issuer}/oauth/userinfo",
        "client_id": client.client_id,
        "scope": code.scope,
    }
    return JSONResponse(
        {
            "access_token": identity.signer.sign(access, "at+jwt"),
            "id_token": identity.signer.sign(id_claims),
            "token_type": "Bearer",
            "expires_in": ttl,
            "scope": code.scope,
        },
        headers={"Pragma": "no-cache"},
    )


@router.get("/oauth/userinfo")
async def userinfo(request: Request, identity: Ctx) -> Response:
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    claims = None
    if scheme.lower() == "bearer":
        claims = identity.signer.verify(
            value,
            audience=f"{identity.settings.auth_issuer}/oauth/userinfo",
            token_type="at+jwt",
        )
    pilot = await identity.store.get_active_pilot(int(claims["sub"])) if claims else None
    if pilot is None:
        return JSONResponse(
            {"error": "invalid_token"}, status_code=401, headers={"WWW-Authenticate": "Bearer"}
        )
    return JSONResponse(_claims(pilot))


# --- Logout ------------------------------------------------------------------


async def _end_session(identity: Identity, request: Request, params: dict[str, str]) -> Response:
    token_value = request.cookies.get(identity.cookie_name("qv_sso"))
    if token_value:
        await identity.store.delete_session(_sha256(token_value))

    client_id = params.get("client_id", "")
    hint = identity.signer.verify(
        params.get("id_token_hint", ""), audience=None, token_type="JWT", allow_expired=True
    )
    if hint and not client_id:
        client_id = str(hint.get("aud", ""))
    target = params.get("post_logout_redirect_uri", "")
    client = identity.clients.get(client_id)
    candidates = [client] if client else list(identity.clients.values())

    response: Response
    if target and any(target in c.post_logout_redirect_uris for c in candidates):
        response = _redirect(_with_query(target, {"state": params.get("state", "")}))
    else:
        response = HTMLResponse(pages.message_page("Signed out", "You can close this page."))
    response.delete_cookie(
        identity.cookie_name("qv_sso"),
        path="/",
        httponly=True,
        secure=identity.settings.secure_cookies,
        samesite="lax",
    )
    return response


@router.get("/logout")
async def logout_prompt(request: Request, identity: Ctx) -> Response:
    params = dict(request.query_params)
    hint = identity.signer.verify(
        params.get("id_token_hint", ""), audience=None, token_type="JWT", allow_expired=True
    )
    current = await _current_session(identity, request)
    if current is None or (hint and hint.get("sub") == str(current[1].id)):
        return await _end_session(identity, request, params)
    allowed = ("client_id", "post_logout_redirect_uri", "state")
    values = {k: params[k] for k in allowed if k in params}
    values["csrf_token"] = _csrf_token(identity, request)
    return _form_page(identity, request, pages.logout_page(values))


@router.post("/logout")
async def logout_submit(request: Request, identity: Ctx) -> Response:
    form = await _form(request)
    if not _csrf_ok(identity, request, form.get("csrf_token", "")):
        message = "Your sign-out form expired. Please try again."
        return HTMLResponse(pages.message_page("Not signed out", message), 400)
    return await _end_session(identity, request, form)
