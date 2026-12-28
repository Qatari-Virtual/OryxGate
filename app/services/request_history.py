"""How many calls OryxGate made to Infinite Flight over time.

Calls are counted per minute in memory, then added to ``if_api_request_minutes``
so the history survives restarts.
"""

import logging
import math
import time
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger("oryxgate.services.request_history")

FLUSH_SECONDS = 20
KEEP_DAYS = 366
MAX_UNSAVED_MINUTES = 24 * 60

# Range name -> (length in minutes, bucket size in minutes).
RANGES: dict[str, tuple[int, int]] = {
    "30m": (30, 1),
    "1h": (60, 1),
    "12h": (12 * 60, 10),
    "24h": (24 * 60, 30),
    "7d": (7 * 24 * 60, 3 * 60),
    "30d": (30 * 24 * 60, 12 * 60),
    "365d": (365 * 24 * 60, 7 * 24 * 60),
}

# Calls not saved yet, per minute since the epoch.
_unsaved: dict[int, int] = {}
_pruned_on: int | None = None


def reset() -> None:
    """Forget what is waiting to be saved."""
    global _pruned_on
    _unsaved.clear()
    _pruned_on = None


def record() -> None:
    """Count one call to Infinite Flight."""
    minute = int(time.time() // 60)
    _unsaved[minute] = _unsaved.get(minute, 0) + 1
    while len(_unsaved) > MAX_UNSAVED_MINUTES:
        del _unsaved[min(_unsaved)]


def _as_datetime(minute: int) -> datetime:
    """Naive UTC, as stored in the table."""
    return datetime.fromtimestamp(minute * 60, UTC).replace(tzinfo=None)


async def flush(db: Any) -> None:
    """Add the waiting counts to the table. Keeps them for next time if it fails."""
    global _pruned_on
    waiting = dict(_unsaved)
    _unsaved.clear()
    try:
        for minute in sorted(waiting):
            await db.execute(
                "INSERT INTO if_api_request_minutes (minute, requests) VALUES (%s, %s) "
                "ON DUPLICATE KEY UPDATE requests = requests + VALUES(requests)",
                (_as_datetime(minute), waiting[minute]),
            )
            del waiting[minute]

        today = int(time.time() // 86400)
        if _pruned_on != today:
            await db.execute(
                "DELETE FROM if_api_request_minutes WHERE minute < %s",
                (datetime.now(UTC).replace(tzinfo=None) - timedelta(days=KEEP_DAYS),),
            )
            _pruned_on = today
    except Exception as exc:
        logger.warning("Could not save Infinite Flight request counts: %s", exc)
        for minute, count in waiting.items():
            _unsaved[minute] = _unsaved.get(minute, 0) + count


async def read(db: Any, range_name: str) -> dict[str, Any]:
    """Calls per bucket over the range, oldest first; the last bucket is still filling."""
    length, size = RANGES[range_name]
    count = math.ceil(length / size)
    last = int(time.time() // 60) // size
    first = last - count + 1

    rows = await db.fetch_all(
        "SELECT TIMESTAMPDIFF(MINUTE, '1970-01-01', minute) DIV %s AS bucket, "
        "SUM(requests) AS requests, MAX(requests) AS peak "
        "FROM if_api_request_minutes WHERE minute >= %s GROUP BY bucket",
        (size, _as_datetime(first * size)),
    )
    oldest = await db.fetch_all("SELECT MIN(minute) AS since FROM if_api_request_minutes")
    since = oldest[0]["since"] if oldest else None
    found = {int(row["bucket"]): row for row in rows}

    return {
        "range": range_name,
        "bucket_seconds": size * 60,
        "recorded_since": since.replace(tzinfo=UTC) if since else None,
        "points": [
            {
                "start": datetime.fromtimestamp(bucket * size * 60, UTC),
                "requests": int(found[bucket]["requests"]) if bucket in found else 0,
                "peak": int(found[bucket]["peak"]) if bucket in found else 0,
            }
            for bucket in range(first, last + 1)
        ],
    }
