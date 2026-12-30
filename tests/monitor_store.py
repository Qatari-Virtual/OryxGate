"""The monitor tables in SQLite, so tests run the real queries."""

import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from app.upstream.database import DatabaseManager

_SQL_FILE = Path(__file__).parent.parent / "deploy" / "sql" / "monitors.sql"


def _minutes_between(start: str, end: str) -> int:
    seconds = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()
    return int(seconds // 60)


def _to_sqlite(query: str) -> str:
    query = re.sub(r"TIMESTAMPDIFF\(MINUTE, ", "MINUTES_BETWEEN(", query)
    query = query.replace("ON DUPLICATE KEY UPDATE", "ON CONFLICT DO UPDATE SET")
    return re.sub(r"VALUES\((\w+)\)", r"excluded.\1", query).replace("%s", "?")


def _to_text(value: Any) -> Any:
    if isinstance(value, datetime):
        assert value.tzinfo is None and value.microsecond == 0, "MySQL needs naive whole seconds"
        return value.isoformat(sep=" ")
    return value


class MonitorStore:
    """Stands in for DatabaseManager. ``deploy/sql/monitors.sql`` creates the tables."""

    def __init__(self) -> None:
        self._db = sqlite3.connect(":memory:", isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.create_function("MINUTES_BETWEEN", 2, _minutes_between)
        script = _SQL_FILE.read_text(encoding="utf-8")
        for table in re.findall(r"CREATE TABLE.*?\) ENGINE", script, re.DOTALL):
            statement = table.removesuffix(" ENGINE")
            self._db.execute(re.sub(r",\s*KEY \w+ \([^)]*\)", "", statement))

    @property
    def manager(self) -> DatabaseManager:
        return cast(DatabaseManager, self)

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def fetch_all(self, query: str, params: Any = ()) -> list[dict[str, Any]]:
        rows = self._db.execute(_to_sqlite(query), [_to_text(p) for p in params])
        return [dict(row) for row in rows]

    async def fetch_one(self, query: str, params: Any = ()) -> dict[str, Any] | None:
        rows = await self.fetch_all(query, params)
        return rows[0] if rows else None

    async def execute(self, query: str, params: Any = ()) -> int:
        return self._db.execute(_to_sqlite(query), [_to_text(p) for p in params]).rowcount

    def age(self, schedule_id: str, updated_at: datetime) -> None:
        """Pretend that a monitor last changed at this time."""
        self._db.execute(
            "UPDATE if_schedule_monitor_state SET updated_at = ? WHERE schedule_id = ?",
            (_to_text(updated_at.astimezone(UTC).replace(tzinfo=None, microsecond=0)), schedule_id),
        )
