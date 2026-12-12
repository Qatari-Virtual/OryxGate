"""Unit tests for identity configuration, client registry, store SQL and commands."""

import json
from dataclasses import fields
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.identity.clients import load_clients, new_secret
from app.identity.config import IdentitySettings
from app.identity.keys import ensure_key
from app.identity.store import AuthCode, MySQLIdentityStore, Session


def build(**changes: object) -> IdentitySettings:
    values: dict[str, object] = {
        "db_host": "h",
        "db_user": "u",
        "db_password": "p",
        "db_name": "d",
        "auth_issuer": "https://auth.example.test/",
        "auth_signing_key_path": "key.pem",
        **changes,
    }
    return IdentitySettings(_env_file=None, **values)


def test_issuer_is_normalized_and_requires_https() -> None:
    assert build().auth_issuer == "https://auth.example.test"
    assert build(auth_issuer="http://localhost:8004").auth_issuer == "http://localhost:8004"
    with pytest.raises(ValidationError):
        build(auth_issuer="http://auth.example.test")


def test_bcrypt_rounds_floor() -> None:
    with pytest.raises(ValidationError):
        build(auth_bcrypt_rounds=4)


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        '{"clients": []}',
        '{"clients": [{"client_id": "a", "name": "A", "redirect_uris": []}]}',
        json.dumps({"clients": [{"client_id": "a", "name": "A", "redirect_uris": ["https://x"]}] * 2}),
    ],
)
def test_invalid_client_file(tmp_path: Path, content: str) -> None:
    path = tmp_path / "clients.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError):
        load_clients(path)


def test_example_client_file_is_valid() -> None:
    root = Path(__file__).resolve().parents[2]
    assert set(load_clients(root / "auth-clients.example.json")) >= {"oryxops", "oryxpace"}


def test_new_secret() -> None:
    secret, digest = new_secret()
    assert len(secret) >= 40 and len(digest) == 64 and secret != digest


def test_ensure_key_never_overwrites(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "key.pem"
    assert ensure_key(path) is True
    first = path.read_bytes()
    assert ensure_key(path) is False
    assert path.read_bytes() == first


async def test_password_update_is_conditional_on_old_hash() -> None:
    db = AsyncMock()
    await MySQLIdentityStore(db).update_password(7, "old", "new")
    query, params = db.execute.await_args.args
    assert "WHERE id = %s AND password = %s" in query
    assert params == ("new", 7, "old")


async def test_pilot_lookup_only_returns_active_rows() -> None:
    db = AsyncMock()
    db.fetch_all.return_value = []
    await MySQLIdentityStore(db).find_active_pilots("a@b.test")
    query, params = db.fetch_all.await_args.args
    assert "status = 1" in query and params == ("a@b.test",)


async def test_code_consumption_is_atomic() -> None:
    db = AsyncMock()
    db.execute.return_value = 0
    assert await MySQLIdentityStore(db).consume_code("h", datetime(2026, 1, 1)) is None
    assert "used_at IS NULL" in db.execute.await_args.args[0]
    db.fetch_one.assert_not_awaited()


def test_hand_run_sql_has_every_column_the_store_writes() -> None:
    sql = (Path(__file__).resolve().parents[2] / "deploy/sql/identity.sql").read_text("utf-8")
    for table, model in (("auth_sessions", Session), ("auth_codes", AuthCode)):
        body = sql.split(f"CREATE TABLE IF NOT EXISTS {table} (")[1].split(";")[0]
        for field in fields(model):
            assert f"\n    {field.name} " in body, f"{table}.{field.name}"
