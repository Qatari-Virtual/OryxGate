"""Move schedules directly below an aircraft's assigned block (GATE-8).

The rule is Oryxie's, from `cogs/request_flight_cog.py`; see docs/api-spec.md.
"""

import logging
from dataclasses import dataclass
from typing import Any, Protocol

from app.services.fleet_fusion import (
    extract_schedule_crew,
    is_inactive_schedule_status,
    normalize_schedule_status,
)

logger = logging.getLogger("oryxgate.services.schedule_reorder")


class ScheduleSource(Protocol):
    async def list_schedules(self) -> list[dict[str, Any]]:
        """Read the organization schedules from Infinite Flight, not from a cache."""
        ...

    async def move_schedule(
        self, aircraft_id: str, schedule_id: str, after_id: str | None
    ) -> bool: ...


class ReorderError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass(frozen=True)
class ReorderResult:
    after_id: str | None
    """Last schedule of the assigned block, or None when the top one has no crew."""
    moved: bool


@dataclass(frozen=True)
class _Schedule:
    id: str
    crewed: bool


def _active_schedules(raw: list[dict[str, Any]], aircraft_id: str) -> list[_Schedule]:
    """This aircraft's schedules in order, de-duplicated, without finished ones."""

    def sequence(record: dict[str, Any]) -> float:
        value = record.get("sequence")
        return value if isinstance(value, int) else float("inf")

    active: dict[str, bool] = {}
    finished: set[str] = set()
    for record in sorted(raw, key=sequence):
        schedule_id = str(record.get("id") or record.get("scheduleId") or "")
        owner = str(record.get("aircraftId") or record.get("aircraft_id") or "")
        if not schedule_id or owner.lower() != aircraft_id.lower():
            continue
        if is_inactive_schedule_status(normalize_schedule_status(record)):
            finished.add(schedule_id)
            continue
        active[schedule_id] = active.get(schedule_id, False) or bool(extract_schedule_crew(record))
    return [_Schedule(sid, crewed) for sid, crewed in active.items() if sid not in finished]


def _assigned_block(schedules: list[_Schedule]) -> int:
    """How many schedules at the top have crew."""
    return next((i for i, s in enumerate(schedules) if not s.crewed), len(schedules))


def _in_place(schedules: list[_Schedule], schedule_ids: list[str]) -> bool:
    start = _assigned_block(schedules)
    return [s.id for s in schedules[start : start + len(schedule_ids)]] == schedule_ids


def _partial(message: str, moved: int) -> ReorderError:
    if moved:
        message += f" Up to {moved} schedule(s) may already have moved."
    return ReorderError(502, message)


async def reorder_schedules(
    source: ScheduleSource, aircraft_id: str, schedule_ids: list[str]
) -> ReorderResult:
    """Put `schedule_ids`, in order, directly below the assigned block. Crew is not touched."""
    schedules = _active_schedules(await source.list_schedules(), aircraft_id)
    by_id = {s.id: s for s in schedules}
    for schedule_id in schedule_ids:
        if schedule_id not in by_id:
            raise ReorderError(404, f"Schedule '{schedule_id}' is not on this aircraft.")
        if by_id[schedule_id].crewed:
            raise ReorderError(409, f"Schedule '{schedule_id}' already has crew assigned.")

    start = _assigned_block(schedules)
    after_id = schedules[start - 1].id if start else None
    if _in_place(schedules, schedule_ids):
        return ReorderResult(after_id=after_id, moved=False)

    previous = after_id
    for moved, schedule_id in enumerate(schedule_ids):
        try:
            accepted = await source.move_schedule(aircraft_id, schedule_id, previous)
        except Exception as exc:
            logger.exception("Could not move schedule %s on aircraft %s", schedule_id, aircraft_id)
            # The call that failed may still have been applied.
            raise _partial("Infinite Flight could not move a schedule.", moved + 1) from exc
        if not accepted:
            raise _partial("Infinite Flight rejected a schedule move.", moved)
        previous = schedule_id

    try:
        verified = _active_schedules(await source.list_schedules(), aircraft_id)
    except Exception as exc:
        logger.exception("Could not read back the schedules of aircraft %s", aircraft_id)
        raise _partial("The new order could not be verified.", len(schedule_ids)) from exc
    if not _in_place(verified, schedule_ids):
        raise _partial("Infinite Flight did not keep the requested order.", len(schedule_ids))
    return ReorderResult(after_id=after_id, moved=True)
