"""In-memory store and helpers shared by identity service tests."""

import base64
import hashlib
import json
import re
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import bcrypt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import AsyncClient, Response

from app.identity.store import AuthCode, Pilot, Session

ISSUER = "https://auth.example.test"
REDIRECT_URI = "https://ops.example.test/auth/callback"
LOGOUT_URI = "https://ops.example.test/"
CLIENT_SECRET = "ops-test-secret"
PASSWORD = "correct horse battery"
EMAIL = "pilot@example.test"
VERIFIER = "v" * 64
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
)


def make_hash(password: str, rounds: int = 4, prefix: str = "$2a$") -> str:
    hashed = bcrypt.hashpw(password.encode()[:72], bcrypt.gensalt(rounds)).decode()
    return prefix + hashed[4:]


def make_pilot(**changes: object) -> Pilot:
    pilot = Pilot(
        id=7,
        email=EMAIL,
        password=make_hash(PASSWORD),
        status=1,
        callsign="QRV007",
        name="Test Pilot",
        discordid="1234",
        ifuserid="if-uuid",
    )
    return replace(pilot, **changes)  # type: ignore[arg-type]


class MemoryStore:
    """Test double implementing the IdentityStore protocol."""

    def __init__(self) -> None:
        self.pilots: dict[int, Pilot] = {}
        self.sessions: dict[str, Session] = {}
        self.codes: dict[str, AuthCode] = {}
        self.used_codes: set[str] = set()
        self.healthy = True

    async def find_active_pilots(self, email: str) -> list[Pilot]:
        return [
            p for p in self.pilots.values() if p.status == 1 and p.email.lower() == email.lower()
        ]

    async def get_active_pilot(self, pilot_id: int) -> Pilot | None:
        pilot = self.pilots.get(pilot_id)
        return pilot if pilot and pilot.status == 1 else None

    async def update_password(self, pilot_id: int, old_hash: str, new_hash: str) -> None:
        if self.pilots[pilot_id].password == old_hash:
            self.pilots[pilot_id] = replace(self.pilots[pilot_id], password=new_hash)

    async def create_session(self, session: Session) -> None:
        self.sessions[session.session_hash] = session

    async def get_session(self, session_hash: str) -> Session | None:
        return self.sessions.get(session_hash)

    async def delete_session(self, session_hash: str) -> None:
        self.sessions.pop(session_hash, None)

    async def create_code(self, code: AuthCode) -> None:
        self.codes[code.code_hash] = code

    async def consume_code(self, code_hash: str, now: datetime) -> AuthCode | None:
        if code_hash in self.used_codes or code_hash not in self.codes:
            return None
        self.used_codes.add(code_hash)
        return self.codes[code_hash]

    async def purge_expired(self, now: datetime) -> None:
        self.sessions = {k: v for k, v in self.sessions.items() if v.expires_at > now}

    async def ping(self) -> bool:
        return self.healthy


def write_key(path: Path) -> Path:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return path


def write_clients(path: Path) -> Path:
    clients = [
        {
            "client_id": "ops",
            "name": "OryxOps",
            "client_secret_sha256": hashlib.sha256(CLIENT_SECRET.encode()).hexdigest(),
            "redirect_uris": [REDIRECT_URI],
            "post_logout_redirect_uris": [LOGOUT_URI],
        },
        {"client_id": "spa", "name": "SPA", "redirect_uris": [REDIRECT_URI]},
    ]
    path.write_text(json.dumps({"clients": clients}), encoding="utf-8")
    return path


def authorize_url(**overrides: str | None) -> str:
    params: dict[str, str | None] = {
        "response_type": "code",
        "client_id": "ops",
        "redirect_uri": REDIRECT_URI,
        "scope": "openid profile email",
        "state": "state-1",
        "nonce": "nonce-1",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
    }
    params.update(overrides)
    return "/oauth/authorize?" + urlencode({k: v for k, v in params.items() if v is not None})


def query_of(response: Response) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(response.headers["location"]).query).items()}


def csrf_of(response: Response) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', response.text)
    assert match, "page has no CSRF field"
    return match.group(1)


async def login(
    client: AsyncClient,
    *,
    email: str = EMAIL,
    password: str = PASSWORD,
    next_url: str = "",
) -> Response:
    page = await client.get("/login")
    if 'name="email"' not in page.text:
        client.cookies.clear()
        page = await client.get("/login")
    return await client.post(
        "/login",
        data={
            "email": email,
            "password": password,
            "next": next_url,
            "csrf_token": csrf_of(page),
        },
    )


async def get_code(client: AsyncClient, **overrides: str | None) -> str:
    response = await client.get(authorize_url(**overrides))
    return query_of(response)["code"]


async def exchange(client: AsyncClient, code: str, **overrides: str) -> Response:
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
        "code_verifier": VERIFIER,
        "client_id": "ops",
        "client_secret": CLIENT_SECRET,
    }
    data.update(overrides)
    return await client.post("/oauth/token", data=data)
