"""End-to-end tests for the identity service (docs/identity-service-spec.md)."""

from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import bcrypt
import jwt
import pytest
from httpx import ASGITransport, AsyncClient

from app.identity.config import IdentitySettings
from app.identity.main import create_identity_app
from tests.identity_support import (
    CLIENT_SECRET,
    EMAIL,
    ISSUER,
    LOGOUT_URI,
    PASSWORD,
    REDIRECT_URI,
    MemoryStore,
    authorize_url,
    csrf_of,
    exchange,
    get_code,
    login,
    make_hash,
    make_pilot,
    query_of,
    write_clients,
    write_key,
)


@pytest.fixture(scope="module")
def identity_files(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    root = tmp_path_factory.mktemp("identity")
    return write_key(root / "key.pem"), write_clients(root / "clients.json")


@pytest.fixture
def settings(identity_files: tuple[Path, Path]) -> IdentitySettings:
    return IdentitySettings(
        db_host="127.0.0.1",
        db_user="u",
        db_password="p",
        db_name="d",
        auth_issuer=ISSUER,
        auth_signing_key_path=identity_files[0],
        auth_clients_file=identity_files[1],
        auth_bcrypt_rounds=10,
        _env_file=None,
    )


@pytest.fixture
def store() -> MemoryStore:
    memory = MemoryStore()
    memory.pilots[7] = make_pilot()
    return memory


@pytest.fixture
async def client(settings: IdentitySettings, store: MemoryStore) -> AsyncIterator[AsyncClient]:
    app = create_identity_app(settings=settings, store=store)
    async with AsyncClient(transport=ASGITransport(app=app), base_url=ISSUER) as http:
        yield http


async def decode(client: AsyncClient, token: str, audience: str) -> dict[str, Any]:
    jwk = (await client.get("/oauth/jwks")).json()["keys"][0]
    key = jwt.PyJWK(jwk).key
    claims: dict[str, Any] = jwt.decode(
        token, key, algorithms=["RS256"], audience=audience, issuer=ISSUER
    )
    return claims


async def test_discovery_health_and_root(client: AsyncClient, store: MemoryStore) -> None:
    doc = (await client.get("/.well-known/openid-configuration")).json()
    assert doc["issuer"] == ISSUER
    assert doc["authorization_endpoint"] == f"{ISSUER}/oauth/authorize"
    assert doc["code_challenge_methods_supported"] == ["S256"]
    assert (await client.get("/health")).status_code == 200
    store.healthy = False
    assert (await client.get("/health")).status_code == 503
    assert (await client.get("/")).headers["location"] == "/login"
    assert (await client.get("/docs")).status_code == 404


async def test_full_code_flow(client: AsyncClient) -> None:
    start = await client.get(authorize_url())
    assert start.status_code == 303
    assert start.headers["location"].startswith("/login?next=")

    done = await login(client, next_url=authorize_url())
    assert done.status_code == 303
    assert done.headers["location"] == authorize_url()
    cookie = done.headers["set-cookie"]
    assert "__Host-qv_sso=" in cookie and "HttpOnly" in cookie and "Secure" in cookie

    back = await client.get(done.headers["location"])
    assert back.headers["location"].startswith(REDIRECT_URI)
    assert query_of(back)["state"] == "state-1"

    token = await exchange(client, query_of(back)["code"])
    assert token.status_code == 200
    assert token.headers["cache-control"] == "no-store"
    claims = await decode(client, token.json()["id_token"], "ops")
    assert claims["sub"] == "7"
    assert claims["callsign"] == "QRV007"
    assert claims["nonce"] == "nonce-1"
    assert claims["email"] == EMAIL
    assert "password" not in claims

    info = await client.get(
        "/oauth/userinfo",
        headers={"Authorization": f"Bearer {token.json()['access_token']}"},
    )
    assert info.json()["sub"] == "7"


async def test_second_app_is_signed_in_without_a_form(client: AsyncClient) -> None:
    await login(client)
    response = await client.get(authorize_url(client_id="spa", prompt="none"))
    assert "code" in query_of(response)


async def test_prompt_values(client: AsyncClient) -> None:
    anonymous = await client.get(authorize_url(prompt="none"))
    assert query_of(anonymous) == {"error": "login_required", "state": "state-1"}
    await login(client)
    forced = await client.get(authorize_url(prompt="login"))
    assert forced.headers["location"].startswith("/login?next=")
    assert "prompt" not in forced.headers["location"]


@pytest.mark.parametrize(
    "overrides",
    [{"client_id": "nope"}, {"redirect_uri": "https://evil.test/cb"}, {"redirect_uri": None}],
)
async def test_untrusted_redirect_is_never_followed(
    client: AsyncClient, overrides: dict[str, str | None]
) -> None:
    response = await client.get(authorize_url(**overrides))
    assert response.status_code == 400
    assert "location" not in response.headers


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"response_type": "token"}, "unsupported_response_type"),
        ({"scope": "profile"}, "invalid_scope"),
        ({"code_challenge": None}, "invalid_request"),
        ({"code_challenge_method": "plain"}, "invalid_request"),
    ],
)
async def test_invalid_authorize_requests(
    client: AsyncClient, overrides: dict[str, str | None], error: str
) -> None:
    response = await client.get(authorize_url(**overrides))
    assert query_of(response)["error"] == error


@pytest.mark.parametrize(
    ("email", "password"),
    [(EMAIL, "wrong"), ("nobody@example.test", PASSWORD), (EMAIL, "")],
)
async def test_failed_login(client: AsyncClient, email: str, password: str) -> None:
    response = await login(client, email=email, password=password)
    assert response.status_code == 401
    assert "Incorrect email or password." in response.text
    assert "__Host-qv_sso" not in client.cookies


@pytest.mark.parametrize("status", [0, 2])
async def test_inactive_pilot_cannot_sign_in(
    client: AsyncClient, store: MemoryStore, status: int
) -> None:
    store.pilots[7] = make_pilot(status=status)
    assert (await login(client)).status_code == 401


@pytest.mark.parametrize("stored", [PASSWORD, "5f4dcc3b5aa765d61d8327deb882cf99"])
async def test_non_bcrypt_values_are_rejected(
    client: AsyncClient, store: MemoryStore, stored: str
) -> None:
    store.pilots[7] = make_pilot(password=stored)
    assert (await login(client)).status_code == 401


async def test_long_password_matches_php_truncation(
    client: AsyncClient, store: MemoryStore
) -> None:
    long_password = "x" * 100
    store.pilots[7] = make_pilot(password=make_hash(long_password))
    assert (await login(client, password=long_password)).status_code == 303


async def test_weak_hash_is_upgraded(client: AsyncClient, store: MemoryStore) -> None:
    assert store.pilots[7].password.startswith("$2a$04$")
    await login(client)
    upgraded = store.pilots[7].password
    assert upgraded.startswith("$2y$10$")
    assert bcrypt.checkpw(PASSWORD.encode(), upgraded.encode())
    assert "code" in query_of(await client.get(authorize_url()))


async def test_strong_hash_is_left_alone(client: AsyncClient, store: MemoryStore) -> None:
    strong = make_hash(PASSWORD, rounds=10)
    store.pilots[7] = make_pilot(password=strong)
    await login(client)
    assert store.pilots[7].password == strong


async def test_failed_upgrade_does_not_block_login(
    client: AsyncClient, store: MemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*_: object) -> None:
        raise RuntimeError("read only")

    monkeypatch.setattr(store, "update_password", boom)
    assert (await login(client)).status_code == 303


async def test_login_requires_csrf(client: AsyncClient) -> None:
    await client.get("/login")
    response = await client.post(
        "/login", data={"email": EMAIL, "password": PASSWORD, "csrf_token": "forged"}
    )
    assert response.status_code == 400
    assert "__Host-qv_sso" not in client.cookies


@pytest.mark.parametrize(
    "target", ["https://evil.test/", "//evil.test", "/logout", "/oauth/authorizeX?a=1"]
)
async def test_next_cannot_leave_authorize(client: AsyncClient, target: str) -> None:
    response = await login(client, next_url=target)
    assert response.headers["location"] == "/login"


async def test_login_is_rate_limited_per_email(client: AsyncClient) -> None:
    for _ in range(5):
        assert (await login(client, password="wrong")).status_code == 401
    blocked = await login(client)
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) > 0


async def test_login_page_escapes_input_and_sets_headers(client: AsyncClient) -> None:
    response = await login(client, email='"><script>x</script>', password="a")
    assert "<script>x" not in response.text
    assert response.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]


async def test_pages_show_the_logo_and_csp_allows_only_it(client: AsyncClient) -> None:
    response = await client.get("/login")
    logo = "https://i.imgur.com/LR6wanO.png"
    assert f'src="{logo}"' in response.text
    assert f"img-src {logo};" in response.headers["content-security-policy"]


async def test_signed_in_page(client: AsyncClient) -> None:
    await login(client)
    page = await client.get("/login")
    assert "Signed in" in page.text and "QRV007" in page.text


@pytest.mark.parametrize(
    "overrides",
    [
        {"code_verifier": "w" * 64},
        {"redirect_uri": "https://ops.example.test/other"},
        {"client_id": "spa", "client_secret": ""},
        {"code": "unknown"},
    ],
)
async def test_invalid_grant(client: AsyncClient, overrides: dict[str, str]) -> None:
    await login(client)
    code = await get_code(client)
    response = await exchange(client, **{"code": code, **overrides})
    assert response.status_code == 400
    assert response.json() == {"error": "invalid_grant"}


async def test_code_is_single_use(client: AsyncClient) -> None:
    await login(client)
    code = await get_code(client)
    assert (await exchange(client, code)).status_code == 200
    assert (await exchange(client, code)).status_code == 400


async def test_expired_code(client: AsyncClient, store: MemoryStore) -> None:
    await login(client)
    code = await get_code(client)
    past = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
    store.codes = {k: replace(v, expires_at=past) for k, v in store.codes.items()}
    assert (await exchange(client, code)).status_code == 400


async def test_client_authentication(client: AsyncClient) -> None:
    await login(client)
    code = await get_code(client)
    bad = await exchange(client, code, client_secret="nope")
    assert bad.status_code == 401
    assert bad.json() == {"error": "invalid_client"}
    basic = await client.post(
        "/oauth/token",
        data={"grant_type": "authorization_code", "code": "x"},
        auth=("ops", CLIENT_SECRET),
    )
    assert basic.json() == {"error": "invalid_grant"}
    other = await exchange(client, code, grant_type="password")
    assert other.json() == {"error": "unsupported_grant_type"}


async def test_public_client_needs_no_secret(client: AsyncClient) -> None:
    await login(client)
    code = await get_code(client, client_id="spa")
    response = await exchange(client, code, client_id="spa", client_secret="")
    assert response.status_code == 200


async def test_userinfo_rejects_bad_tokens(client: AsyncClient) -> None:
    await login(client)
    token = (await exchange(client, await get_code(client))).json()
    for bearer in ["garbage", token["id_token"]]:
        response = await client.get(
            "/oauth/userinfo", headers={"Authorization": f"Bearer {bearer}"}
        )
        assert response.status_code == 401
    assert (await client.get("/oauth/userinfo")).status_code == 401


@pytest.mark.parametrize("change", [{"status": 0}, {"password": make_hash("new", rounds=10)}])
async def test_session_ends_when_pilot_changes(
    client: AsyncClient, store: MemoryStore, change: dict[str, object]
) -> None:
    await login(client)
    store.pilots[7] = make_pilot(**change)
    response = await client.get(authorize_url(prompt="none"))
    assert query_of(response)["error"] == "login_required"


async def test_expired_session(client: AsyncClient, store: MemoryStore) -> None:
    await login(client)
    past = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
    store.sessions = {k: replace(v, expires_at=past) for k, v in store.sessions.items()}
    response = await client.get(authorize_url(prompt="none"))
    assert query_of(response)["error"] == "login_required"


async def test_logout_with_id_token_hint(client: AsyncClient, store: MemoryStore) -> None:
    await login(client)
    id_token = (await exchange(client, await get_code(client))).json()["id_token"]
    response = await client.get(
        "/logout",
        params={"id_token_hint": id_token, "post_logout_redirect_uri": LOGOUT_URI, "state": "s"},
    )
    assert response.headers["location"] == f"{LOGOUT_URI}?state=s"
    assert store.sessions == {}


async def test_logout_without_hint_asks_first(client: AsyncClient, store: MemoryStore) -> None:
    await login(client)
    page = await client.get("/logout", params={"post_logout_redirect_uri": "https://evil.test/"})
    assert page.status_code == 200 and store.sessions
    done = await client.post(
        "/logout",
        data={"csrf_token": csrf_of(page), "post_logout_redirect_uri": "https://evil.test/"},
    )
    assert done.status_code == 200
    assert "location" not in done.headers
    assert store.sessions == {}
