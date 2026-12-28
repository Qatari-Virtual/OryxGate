"""Stored history of calls to Infinite Flight."""

from datetime import UTC, datetime
from typing import Any

import pytest

from app.services import request_history


class FakeDb:
    def __init__(self, rows: list[dict[str, Any]] | None = None, fail: bool = False) -> None:
        self.rows = rows or []
        self.fail = fail
        self.writes: list[tuple[str, tuple[Any, ...]]] = []

    async def execute(self, query: str, args: tuple[Any, ...]) -> int:
        if self.fail:
            raise RuntimeError("no table")
        self.writes.append((query.split()[0], args))
        return 1

    async def fetch_all(self, query: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        if self.fail:
            raise RuntimeError("no table")
        if "MIN(minute)" in query:
            return [{"since": datetime(2026, 1, 1)}]
        return self.rows


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> None:
    request_history.reset()
    monkeypatch.setattr("app.services.request_history.time.time", lambda: 1_800_000_000.0)


async def test_counts_are_saved_per_minute_once() -> None:
    db = FakeDb()
    request_history.record()
    request_history.record()

    await request_history.flush(db)
    await request_history.flush(db)

    inserts = [args for verb, args in db.writes if verb == "INSERT"]
    assert inserts == [(datetime(2027, 1, 15, 8, 0), 2)]


async def test_counts_wait_when_the_database_fails() -> None:
    request_history.record()
    await request_history.flush(FakeDb(fail=True))

    db = FakeDb()
    await request_history.flush(db)

    assert [args[1] for verb, args in db.writes if verb == "INSERT"] == [1]


@pytest.mark.parametrize(
    ("range_name", "points", "seconds"),
    [("30m", 30, 60), ("1h", 60, 60), ("12h", 72, 600), ("24h", 48, 1800),
     ("7d", 56, 10800), ("30d", 60, 43200), ("365d", 53, 604800)],
)
async def test_ranges_are_grouped_into_buckets(range_name: str, points: int, seconds: int) -> None:
    last = 30_000_000 // (seconds // 60)
    db = FakeDb(rows=[{"bucket": last, "requests": 9, "peak": 4}])

    data = await request_history.read(db, range_name)

    assert len(data["points"]) == points
    assert data["bucket_seconds"] == seconds
    assert data["points"][-1]["requests"] == 9
    assert data["points"][-1]["peak"] == 4
    assert data["points"][0]["requests"] == 0
    assert data["recorded_since"] == datetime(2026, 1, 1, tzinfo=UTC)
