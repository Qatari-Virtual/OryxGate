"""Persistence for pilots, central sessions and authorization codes.

All datetimes are naive UTC, matching MySQL DATETIME columns.
"""

from dataclasses import asdict, dataclass, fields
from datetime import datetime
from typing import Any, Protocol

from app.upstream.database import DatabaseManager


@dataclass(frozen=True, slots=True)
class Pilot:
    id: int
    email: str
    password: str
    status: int
    callsign: str
    name: str
    discordid: str | None
    ifuserid: str | None


@dataclass(frozen=True, slots=True)
class Session:
    session_hash: str
    pilot_id: int
    password_fingerprint: str
    auth_time: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class AuthCode:
    code_hash: str
    client_id: str
    pilot_id: int
    redirect_uri: str
    code_challenge: str
    nonce: str | None
    scope: str
    auth_time: datetime
    expires_at: datetime


class IdentityStore(Protocol):
    async def find_active_pilots(self, email: str) -> list[Pilot]: ...
    async def get_active_pilot(self, pilot_id: int) -> Pilot | None: ...
    async def update_password(self, pilot_id: int, old_hash: str, new_hash: str) -> None: ...
    async def create_session(self, session: Session) -> None: ...
    async def get_session(self, session_hash: str) -> Session | None: ...
    async def delete_session(self, session_hash: str) -> None: ...
    async def create_code(self, code: AuthCode) -> None: ...
    async def consume_code(self, code_hash: str, now: datetime) -> AuthCode | None: ...
    async def purge_expired(self, now: datetime) -> None: ...
    async def ping(self) -> bool: ...


SCHEMA: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS auth_sessions (
        session_hash CHAR(64) NOT NULL PRIMARY KEY,
        pilot_id INT NOT NULL,
        password_fingerprint CHAR(64) NOT NULL,
        auth_time DATETIME NOT NULL,
        expires_at DATETIME NOT NULL,
        KEY idx_auth_sessions_expires (expires_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    """CREATE TABLE IF NOT EXISTS auth_codes (
        code_hash CHAR(64) NOT NULL PRIMARY KEY,
        client_id VARCHAR(100) NOT NULL,
        pilot_id INT NOT NULL,
        redirect_uri VARCHAR(500) NOT NULL,
        code_challenge VARCHAR(128) NOT NULL,
        nonce VARCHAR(255) NULL,
        scope VARCHAR(255) NOT NULL,
        auth_time DATETIME NOT NULL,
        expires_at DATETIME NOT NULL,
        used_at DATETIME NULL,
        KEY idx_auth_codes_expires (expires_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
)

_PILOT_COLUMNS = "id, email, password, status, callsign, name, discordid, ifuserid"


def _pilot(row: dict[str, Any]) -> Pilot:
    return Pilot(
        id=int(row["id"]),
        email=str(row["email"] or ""),
        password=str(row["password"] or ""),
        status=int(row["status"]),
        callsign=str(row["callsign"] or "").strip(),
        name=str(row["name"] or "").strip(),
        discordid=str(row["discordid"]) if row["discordid"] else None,
        ifuserid=str(row["ifuserid"]) if row["ifuserid"] else None,
    )


class MySQLIdentityStore:
    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    async def find_active_pilots(self, email: str) -> list[Pilot]:
        rows = await self._db.fetch_all(
            f"SELECT {_PILOT_COLUMNS} FROM pilots WHERE email = %s AND status = 1", (email,)
        )
        return [_pilot(row) for row in rows]

    async def get_active_pilot(self, pilot_id: int) -> Pilot | None:
        row = await self._db.fetch_one(
            f"SELECT {_PILOT_COLUMNS} FROM pilots WHERE id = %s AND status = 1", (pilot_id,)
        )
        return _pilot(row) if row else None

    async def update_password(self, pilot_id: int, old_hash: str, new_hash: str) -> None:
        await self._db.execute(
            "UPDATE pilots SET password = %s WHERE id = %s AND password = %s",
            (new_hash, pilot_id, old_hash),
        )

    async def create_session(self, session: Session) -> None:
        await self._insert("auth_sessions", asdict(session))

    async def get_session(self, session_hash: str) -> Session | None:
        row = await self._db.fetch_one(
            "SELECT * FROM auth_sessions WHERE session_hash = %s", (session_hash,)
        )
        return Session(**{f.name: row[f.name] for f in fields(Session)}) if row else None

    async def delete_session(self, session_hash: str) -> None:
        await self._db.execute("DELETE FROM auth_sessions WHERE session_hash = %s", (session_hash,))

    async def create_code(self, code: AuthCode) -> None:
        await self._insert("auth_codes", asdict(code))

    async def consume_code(self, code_hash: str, now: datetime) -> AuthCode | None:
        claimed = await self._db.execute(
            "UPDATE auth_codes SET used_at = %s WHERE code_hash = %s AND used_at IS NULL",
            (now, code_hash),
        )
        if claimed != 1:
            return None
        row = await self._db.fetch_one("SELECT * FROM auth_codes WHERE code_hash = %s", (code_hash,))
        return AuthCode(**{f.name: row[f.name] for f in fields(AuthCode)}) if row else None

    async def purge_expired(self, now: datetime) -> None:
        await self._db.execute("DELETE FROM auth_sessions WHERE expires_at < %s", (now,))
        await self._db.execute("DELETE FROM auth_codes WHERE expires_at < %s", (now,))

    async def ping(self) -> bool:
        return await self._db.ping()

    async def _insert(self, table: str, values: dict[str, Any]) -> None:
        # Table and column names come from this module's dataclasses, never from input.
        columns = ", ".join(values)
        marks = ", ".join(["%s"] * len(values))
        await self._db.execute(
            f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(values.values())
        )
