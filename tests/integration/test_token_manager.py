"""Database & TokenManager Integration Tests (TASK-2.4).

Wires the real TokenManager, IFLiveTokensModel, and DatabaseManager together
against an in-memory MySQL-emulating pool (and respx-mocked IF Auth v2) to
verify token lifecycle transitions, expiration calculation, multi-admin
rotation/failover, and database synchronization.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiomysql
import httpx
import pytest
import respx

from app.config import Settings
from app.core.exceptions import IFLiveAuthError
from app.models.oauth import IFLiveTokensModel
from app.services.token_manager import TokenLease, TokenManager
from app.upstream.database import DatabaseManager

IF_TOKEN_URL = "https://api.infiniteflight.com/auth/v2/connect/token"


class InMemoryMySQLStore:
    """In-memory emulation of the `live_if_oauth_tokens` MySQL table.

    Stores timestamps as naive UTC datetimes and `is_valid` as 1/0 ints so
    `IFLiveTokensModel` and `DatabaseManager` exercise real MySQL row
    normalization behavior.
    """

    def __init__(self) -> None:
        self.rows: dict[int, dict[str, Any]] = {}
        self.update_count: int = 0
        self.fail_next_reads: int = 0

    @staticmethod
    def _to_naive_utc(dt: datetime) -> datetime:
        if dt.tzinfo is not None:
            return dt.astimezone(UTC).replace(tzinfo=None)
        return dt

    def execute_query(
        self, query: str, params: tuple[Any, ...] | list[Any] | dict[str, Any] | None
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]], int]:
        """Execute a parameterized SQL query against the in-memory table."""
        normalized_sql = " ".join(query.strip().split()).upper()
        args = tuple(params) if isinstance(params, list | tuple) else ()

        if normalized_sql.startswith("SELECT"):
            if self.fail_next_reads > 0:
                self.fail_next_reads -= 1
                raise aiomysql.OperationalError(2006, "MySQL server has gone away")

            if "WHERE PILOT_ID = %S" in normalized_sql:
                row = self.rows.get(int(args[0]))
                return (dict(row) if row else None, [dict(row)] if row else [], 1 if row else 0)

            if "WHERE IS_VALID = 1 AND ACCESS_TOKEN NOT LIKE 'PENDING:%'" in normalized_sql:
                matched = [
                    dict(r)
                    for r in sorted(self.rows.values(), key=lambda x: int(x["pilot_id"]))
                    if r["is_valid"] == 1 and not str(r["access_token"]).startswith("pending:")
                ]
                return (matched[0] if matched else None, matched, len(matched))

            if "ORDER BY PILOT_ID ASC" in normalized_sql:
                matched = [
                    dict(r)
                    for r in sorted(self.rows.values(), key=lambda x: int(x["pilot_id"]))
                ]
                return (matched[0] if matched else None, matched, len(matched))

            if "WHERE IF_USER_ID = %S" in normalized_sql:
                target = str(args[0])
                for r in self.rows.values():
                    if r.get("if_user_id") == target:
                        return (dict(r), [dict(r)], 1)
                return (None, [], 0)

            return (None, [], 0)

        if normalized_sql.startswith("INSERT INTO LIVE_IF_OAUTH_TOKENS"):
            now_naive = datetime.now(UTC).replace(tzinfo=None)
            if "PENDING" in normalized_sql or len(args) == 3:
                pilot_id = int(args[0])
                access_token = str(args[1])
                refresh_token = str(args[2])
                existing = self.rows.get(pilot_id)
                self.rows[pilot_id] = {
                    "pilot_id": pilot_id,
                    "access_token": access_token,
                    "refresh_token": refresh_token,
                    "expires_at": now_naive,
                    "scope": existing["scope"] if existing else "",
                    "if_user_id": existing["if_user_id"] if existing else None,
                    "is_valid": existing["is_valid"] if existing else 1,
                    "invalid_reason": existing["invalid_reason"] if existing else None,
                    "created_at": existing["created_at"] if existing else now_naive,
                    "updated_at": now_naive,
                }
                return (None, [], 1)

            pilot_id = int(args[0])
            access_token = str(args[1])
            refresh_token = str(args[2])
            expires_at = self._to_naive_utc(args[3])
            scope = str(args[4])
            if_user_id = args[5]
            existing = self.rows.get(pilot_id)
            self.rows[pilot_id] = {
                "pilot_id": pilot_id,
                "access_token": access_token,
                "refresh_token": refresh_token,
                "expires_at": expires_at,
                "scope": scope,
                "if_user_id": if_user_id,
                "is_valid": 1,
                "invalid_reason": None,
                "created_at": existing["created_at"] if existing else now_naive,
                "updated_at": now_naive,
            }
            return (None, [], 1)

        if normalized_sql.startswith("UPDATE LIVE_IF_OAUTH_TOKENS"):
            now_naive = datetime.now(UTC).replace(tzinfo=None)
            if "SET ACCESS_TOKEN = %S" in normalized_sql:
                access_token, refresh_token, expires_at, scope, pilot_id = args
                row = self.rows.get(int(pilot_id))
                if row is None:
                    return (None, [], 0)
                row["access_token"] = str(access_token)
                row["refresh_token"] = str(refresh_token)
                row["expires_at"] = self._to_naive_utc(expires_at)
                row["scope"] = str(scope)
                row["is_valid"] = 1
                row["invalid_reason"] = None
                row["updated_at"] = now_naive
                self.update_count += 1
                return (None, [], 1)

            if "SET IS_VALID = 0" in normalized_sql:
                reason, pilot_id = args
                row = self.rows.get(int(pilot_id))
                if row is None:
                    return (None, [], 0)
                row["is_valid"] = 0
                row["invalid_reason"] = str(reason)
                row["updated_at"] = now_naive
                return (None, [], 1)

            if "SET IS_VALID = 1" in normalized_sql:
                (pilot_id,) = args
                row = self.rows.get(int(pilot_id))
                if row is None:
                    return (None, [], 0)
                row["is_valid"] = 1
                row["invalid_reason"] = None
                row["updated_at"] = now_naive
                return (None, [], 1)

        if normalized_sql.startswith("DELETE FROM LIVE_IF_OAUTH_TOKENS"):
            pilot_id = int(args[0])
            existed = pilot_id in self.rows
            self.rows.pop(pilot_id, None)
            return (None, [], 1 if existed else 0)

        raise AssertionError(f"Unhandled SQL in test store: {query}")


def _build_fake_pool(store: InMemoryMySQLStore) -> MagicMock:
    """Create a fake aiomysql Pool backed by InMemoryMySQLStore."""
    pool = MagicMock()
    pool.closed = False

    def _close() -> None:
        pool.closed = True

    pool.close = MagicMock(side_effect=_close)
    pool.wait_closed = AsyncMock()

    @asynccontextmanager
    async def _acquire() -> AsyncIterator[MagicMock]:
        conn = MagicMock()

        @asynccontextmanager
        async def _cursor(*_args: Any, **_kwargs: Any) -> AsyncIterator[MagicMock]:
            cursor = MagicMock()
            last_one: dict[str, Any] | None = None
            last_all: list[dict[str, Any]] = []
            cursor.rowcount = 0

            async def _execute(
                query: str, params: tuple[Any, ...] | list[Any] | dict[str, Any] | None = None
            ) -> None:
                nonlocal last_one, last_all
                last_one, last_all, rc = store.execute_query(query, params)
                cursor.rowcount = rc

            async def _fetchone() -> dict[str, Any] | None:
                return last_one

            async def _fetchall() -> list[dict[str, Any]]:
                return last_all

            cursor.execute = AsyncMock(side_effect=_execute)
            cursor.fetchone = AsyncMock(side_effect=_fetchone)
            cursor.fetchall = AsyncMock(side_effect=_fetchall)
            yield cursor

        conn.cursor = MagicMock(side_effect=_cursor)
        yield conn

    pool.acquire = MagicMock(side_effect=_acquire)
    return pool


@pytest.fixture
def db_settings() -> Settings:
    """Provide test Settings for DatabaseManager."""
    return Settings(
        gateway_api_tokens="gw_test_token_alpha",
        admin_api_tokens="admin_test_token_master",
        if_api_key="if_test_key_12345",
        if_organization_id="e9b25123-0000-0000-0000-000000000000",
        cc_api_key="cc_test_key_67890",
        cc_api_base_url="https://crew.qatarairwaysvirtual.com/api",
        db_host="127.0.0.1",
        db_port=3306,
        db_user="oryx_test",
        db_password="oryx_password",
        db_name="oryx_db",
        _env_file=None,
    )


@pytest.fixture
async def db_env(
    db_settings: Settings,
) -> AsyncIterator[tuple[InMemoryMySQLStore, DatabaseManager, IFLiveTokensModel, TokenManager]]:
    """Wire DatabaseManager, IFLiveTokensModel, and TokenManager with an in-memory MySQL pool."""
    store = InMemoryMySQLStore()

    async def _create_pool(**_kwargs: Any) -> MagicMock:
        return _build_fake_pool(store)

    with patch("aiomysql.create_pool", side_effect=_create_pool):
        db = DatabaseManager(settings=db_settings)
        await db.connect()
        token_model = IFLiveTokensModel(db_manager=db)
        manager = TokenManager(
            token_model=token_model,
            client_id="ifc_oryxgate_integration",
            refresh_buffer_seconds=60,
        )
        try:
            yield store, db, token_model, manager
        finally:
            await db.close()


# =========================================================================
# AC: Token Lifecycle Transitions (Valid -> Near-Expiry -> Refreshed)
# =========================================================================


@pytest.mark.asyncio
@respx.mock
async def test_token_lifecycle_valid_to_near_expiry_to_refreshed_syncs_db(
    db_env: tuple[InMemoryMySQLStore, DatabaseManager, IFLiveTokensModel, TokenManager],
) -> None:
    """Verify full lifecycle: valid -> near-expiry -> refreshed -> persisted in DB."""
    store, _db, token_model, manager = db_env

    # 1. Seed initial valid token (10 minutes remaining)
    initial_expiry = datetime.now(UTC) + timedelta(minutes=10)
    await token_model.save_token(
        pilot_id=101,
        access_token="access_initial_101",
        refresh_token="refresh_initial_101",
        expires_at=initial_expiry,
        scope="openid profile offline_access live:organizations.read",
        if_user_id="user-uuid-101",
    )

    route = respx.post(IF_TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "access_refreshed_101",
                "refresh_token": "refresh_rotated_101",
                "expires_in": 3600,
                "token_type": "Bearer",
                "scope": "openid profile offline_access live:organizations.read live:aircraft.read",
            },
        )
    )

    # Phase A: Valid -> returns stored token without calling IF Auth v2
    lease_1 = await manager.get_next_token()
    assert lease_1 == TokenLease(pilot_id=101, access_token="access_initial_101")
    assert not route.called
    assert store.update_count == 0

    # Phase B: Near-expiry (30s remaining, inside 60s buffer) -> triggers refresh & DB sync
    store.rows[101]["expires_at"] = (datetime.now(UTC) + timedelta(seconds=30)).replace(
        tzinfo=None
    )

    before_refresh = datetime.now(UTC)
    lease_2 = await manager.get_next_token()
    after_refresh = datetime.now(UTC)

    assert lease_2 == TokenLease(pilot_id=101, access_token="access_refreshed_101")
    assert route.call_count == 1
    assert store.update_count == 1

    req_body = route.calls[0].request.content.decode("utf-8")
    assert "grant_type=refresh_token" in req_body
    assert "refresh_token=refresh_initial_101" in req_body
    assert "client_id=ifc_oryxgate_integration" in req_body

    # Verify DB row is synchronized with UTC-aware timestamps and new tokens
    persisted = await token_model.get_by_pilot_id(101)
    assert persisted is not None
    assert persisted["access_token"] == "access_refreshed_101"
    assert persisted["refresh_token"] == "refresh_rotated_101"
    assert persisted["scope"] == "openid profile offline_access live:organizations.read live:aircraft.read"
    assert persisted["is_valid"] is True
    assert persisted["invalid_reason"] is None
    assert persisted["expires_at"].tzinfo == UTC
    assert (
        before_refresh + timedelta(seconds=3595)
        <= persisted["expires_at"]
        <= after_refresh + timedelta(seconds=3605)
    )

    # Phase C: Refreshed -> subsequent reads use the new DB token without HTTP refresh
    lease_3 = await manager.get_next_token()
    assert lease_3 == TokenLease(pilot_id=101, access_token="access_refreshed_101")
    assert route.call_count == 1


@pytest.mark.asyncio
@respx.mock
async def test_refresh_buffer_boundary_expiration_calculation(
    db_env: tuple[InMemoryMySQLStore, DatabaseManager, IFLiveTokensModel, TokenManager],
) -> None:
    """Tokens just outside the 60s buffer stay cached; tokens inside refresh with accurate UTC expiry."""
    _store, _db, token_model, manager = db_env

    # 75s remaining (> 60s buffer) -> should NOT refresh
    await token_model.save_token(
        pilot_id=201,
        access_token="access_201_fresh",
        refresh_token="refresh_201",
        expires_at=datetime.now(UTC) + timedelta(seconds=75),
        scope="openid offline_access",
    )

    route = respx.post(IF_TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "access_201_updated",
                "expires_in": 1800,
            },
        )
    )

    assert await manager.get_access_token(pilot_id=201) == "access_201_fresh"
    assert not route.called

    # Update to 45s remaining (< 60s buffer) -> should refresh and preserve refresh_token/scope
    await token_model.update_token(
        pilot_id=201,
        access_token="access_201_fresh",
        refresh_token="refresh_201",
        expires_at=datetime.now(UTC) + timedelta(seconds=45),
        scope="openid offline_access",
    )

    before = datetime.now(UTC)
    refreshed = await manager.get_access_token(pilot_id=201)
    after = datetime.now(UTC)

    assert refreshed == "access_201_updated"
    assert route.call_count == 1

    record = await token_model.get_token_record(201)
    assert record is not None
    assert record.refresh_token == "refresh_201"
    assert record.scope == "openid offline_access"
    assert not record.is_expired(buffer_seconds=60)
    assert (
        before + timedelta(seconds=1795)
        <= record.expires_at
        <= after + timedelta(seconds=1805)
    )


# =========================================================================
# AC: Multi-Admin Rotation, Invalidation, Failover & Re-authorization
# =========================================================================


@pytest.mark.asyncio
@respx.mock
async def test_multi_admin_rotation_revocation_failover_and_reauth(
    db_env: tuple[InMemoryMySQLStore, DatabaseManager, IFLiveTokensModel, TokenManager],
) -> None:
    """Verify rotation across admins, invalidation on revoked grant, failover, and re-auth recovery."""
    store, _db, token_model, manager = db_env

    future = datetime.now(UTC) + timedelta(minutes=15)
    await token_model.save_token(
        pilot_id=10,
        access_token="tok_admin_10",
        refresh_token="ref_admin_10_revoked",
        expires_at=future,
        scope="openid offline_access",
        if_user_id="uuid-10",
    )
    await token_model.save_token(
        pilot_id=20,
        access_token="tok_admin_20",
        refresh_token="ref_admin_20_good",
        expires_at=future,
        scope="openid offline_access",
        if_user_id="uuid-20",
    )
    await token_model.set_pending(pilot_id=30, state="state_30", verifier="verifier_30")

    # Round-robin skips pending pilot 30 and alternates 10 -> 20 -> 10 -> 20
    leases = [await manager.get_next_token() for _ in range(4)]
    assert [(lease.pilot_id, lease.access_token) for lease in leases] == [
        (10, "tok_admin_10"),
        (20, "tok_admin_20"),
        (10, "tok_admin_10"),
        (20, "tok_admin_20"),
    ]

    # Force pilot 10 near-expiry and mock IF Auth v2 returning invalid_grant
    store.rows[10]["expires_at"] = (datetime.now(UTC) - timedelta(seconds=5)).replace(tzinfo=None)
    respx.post(IF_TOKEN_URL).mock(
        return_value=httpx.Response(
            400,
            json={
                "error": "invalid_grant",
                "error_description": "Refresh token has been revoked.",
            },
        )
    )

    # Next rotation targets 10, fails with invalid_grant, marks 10 invalid in DB, fails over to 20
    failover_lease = await manager.get_next_token()
    assert failover_lease == TokenLease(pilot_id=20, access_token="tok_admin_20")

    row_10 = await token_model.get_by_pilot_id(10)
    assert row_10 is not None
    assert row_10["is_valid"] is False
    assert row_10["invalid_reason"] == "invalid_grant: Refresh token has been revoked."

    # Pool status reflects 10 invalid, 20 valid, 30 pending without leaking tokens
    pool_status = await manager.get_pool_status()
    assert len(pool_status) == 3
    by_id = {item["pilot_id"]: item for item in pool_status}
    assert by_id[10]["is_valid"] is False
    assert by_id[20]["is_valid"] is True
    assert by_id[30]["is_pending"] is True
    assert "tok_admin_" not in str(pool_status)
    assert "ref_admin_" not in str(pool_status)

    # Re-authorize pilot 10 via save_token -> restores is_valid=True and re-enters rotation
    await token_model.save_token(
        pilot_id=10,
        access_token="tok_admin_10_reauthed",
        refresh_token="ref_admin_10_new",
        expires_at=datetime.now(UTC) + timedelta(minutes=20),
        scope="openid offline_access",
        if_user_id="uuid-10",
    )

    next_two = [await manager.get_next_token() for _ in range(2)]
    assert [(lease.pilot_id, lease.access_token) for lease in next_two] == [
        (10, "tok_admin_10_reauthed"),
        (20, "tok_admin_20"),
    ]


@pytest.mark.asyncio
@respx.mock
async def test_all_admins_revoked_marks_all_invalid_and_raises(
    db_env: tuple[InMemoryMySQLStore, DatabaseManager, IFLiveTokensModel, TokenManager],
) -> None:
    """When the only valid admin fails refresh with 401/invalid_grant, DB is marked invalid and IFLiveAuthError is raised."""
    _store, _db, token_model, manager = db_env

    await token_model.save_token(
        pilot_id=55,
        access_token="tok_55",
        refresh_token="secret_revoked_55",
        expires_at=datetime.now(UTC) - timedelta(seconds=10),
        scope="openid offline_access",
    )

    respx.post(IF_TOKEN_URL).mock(
        return_value=httpx.Response(401, json={"error": "invalid_grant"})
    )

    with pytest.raises(IFLiveAuthError) as exc_info:
        await manager.get_next_token()

    assert "secret_revoked_55" not in str(exc_info.value)
    row_55 = await token_model.get_by_pilot_id(55)
    assert row_55 is not None
    assert row_55["is_valid"] is False
    assert row_55["invalid_reason"] == "invalid_grant"


# =========================================================================
# Database Reconnection & Concurrent Refresh Integration
# =========================================================================


@pytest.mark.asyncio
@respx.mock
async def test_db_disconnect_reconnects_transparently_during_token_refresh(
    db_env: tuple[InMemoryMySQLStore, DatabaseManager, IFLiveTokensModel, TokenManager],
) -> None:
    """DatabaseManager reconnects transparently on OperationalError(2006) during TokenManager reads."""
    store, db, token_model, manager = db_env

    await token_model.save_token(
        pilot_id=77,
        access_token="stale_tok_77",
        refresh_token="ref_77",
        expires_at=datetime.now(UTC) + timedelta(seconds=10),
        scope="openid offline_access",
    )

    respx.post(IF_TOKEN_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "fresh_tok_77",
                "refresh_token": "new_ref_77",
                "expires_in": 3600,
            },
        )
    )

    initial_gen = db.generation
    store.fail_next_reads = 1

    lease = await manager.get_next_token()

    assert lease == TokenLease(pilot_id=77, access_token="fresh_tok_77")
    assert db.generation == initial_gen + 1

    persisted = await token_model.get_by_pilot_id(77)
    assert persisted is not None
    assert persisted["access_token"] == "fresh_tok_77"
    assert persisted["refresh_token"] == "new_ref_77"


@pytest.mark.asyncio
@respx.mock
async def test_concurrent_callers_refresh_once_and_sync_db(
    db_env: tuple[InMemoryMySQLStore, DatabaseManager, IFLiveTokensModel, TokenManager],
) -> None:
    """Concurrent callers on a near-expiry token perform one HTTP refresh and one DB update."""
    store, _db, token_model, manager = db_env

    await token_model.save_token(
        pilot_id=88,
        access_token="expiring_tok_88",
        refresh_token="ref_88",
        expires_at=datetime.now(UTC) + timedelta(seconds=15),
        scope="openid offline_access",
    )

    async def _slow_refresh(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.03)
        return httpx.Response(
            200,
            json={
                "access_token": "concurrent_tok_88",
                "refresh_token": "concurrent_ref_88",
                "expires_in": 3600,
            },
        )

    route = respx.post(IF_TOKEN_URL).mock(side_effect=_slow_refresh)

    results = await asyncio.gather(*(manager.get_access_token(pilot_id=88) for _ in range(5)))

    assert results == ["concurrent_tok_88"] * 5
    assert route.call_count == 1
    assert store.update_count == 1

    persisted = await token_model.get_by_pilot_id(88)
    assert persisted is not None
    assert persisted["access_token"] == "concurrent_tok_88"
    assert persisted["refresh_token"] == "concurrent_ref_88"
