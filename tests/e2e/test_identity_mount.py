"""The sign-in service is served by the gateway process, on its own hostname only."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import Settings
from app.identity.config import IdentitySettings
from app.identity.main import create_identity_app
from app.main import create_app, load_identity_app
from tests.identity_support import ISSUER, MemoryStore, write_clients, write_key

GATEWAY = "https://gateway.example.test"


@pytest.fixture
async def http(test_settings: Settings, tmp_path: Path) -> AsyncIterator[AsyncClient]:
    identity_settings = IdentitySettings(
        db_host="h",
        db_user="u",
        db_password="p",
        db_name="d",
        auth_issuer=ISSUER,
        auth_signing_key_path=write_key(tmp_path / "key.pem"),
        auth_clients_file=write_clients(tmp_path / "clients.json"),
        auth_bcrypt_rounds=10,
        _env_file=None,
    )
    identity = create_identity_app(identity_settings, MemoryStore())
    app = create_app(settings=test_settings, identity_app=identity)
    async with AsyncClient(transport=ASGITransport(app=app), base_url=GATEWAY) as client:
        yield client


async def test_auth_hostname_serves_sign_in(http: AsyncClient) -> None:
    page = await http.get(f"{ISSUER}/login")
    assert page.status_code == 200
    assert "img-src" in page.headers["content-security-policy"]
    assert (await http.get(f"{ISSUER}/health")).json() == {"status": "ok"}


async def test_auth_hostname_does_not_expose_the_gateway(http: AsyncClient) -> None:
    assert (await http.get(f"{ISSUER}/api/v1/health")).status_code == 404
    assert (await http.get(f"{ISSUER}/docs")).status_code == 404


async def test_gateway_hostname_is_unchanged(http: AsyncClient) -> None:
    assert (await http.get("/login")).status_code == 404
    response = await http.get("/api/v1/health")
    assert response.status_code == 200
    assert "content-security-policy" not in response.headers


def test_unconfigured_sign_in_does_not_stop_the_gateway(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AUTH_ISSUER", raising=False)
    assert load_identity_app() is None
    monkeypatch.setenv("AUTH_ISSUER", ISSUER)
    assert load_identity_app() is None
