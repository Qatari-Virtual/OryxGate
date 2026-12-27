"""Unit tests for reordering an aircraft's schedules (GATE-8)."""

from typing import Any

import pytest

from app.services.schedule_reorder import ReorderError, reorder_schedules

AC = "ac-1"


def sched(sid: str, seq: int, crew: bool = False, **extra: Any) -> dict[str, Any]:
    return {
        "id": sid,
        "aircraftId": AC,
        "sequence": seq,
        "crew": [{"userId": "someone"}] if crew else [],
        **extra,
    }


class FakeSchedules:
    """Applies moves the way Infinite Flight does, unless told not to."""

    def __init__(
        self,
        rows: list[dict[str, Any]],
        *,
        fail_at: int | None = None,
        reject_at: int | None = None,
        ignore_moves: bool = False,
    ) -> None:
        self.rows = sorted(rows, key=lambda r: r["sequence"])
        self.fail_at = fail_at
        self.reject_at = reject_at
        self.ignore_moves = ignore_moves
        self.moves: list[tuple[str, str | None]] = []

    async def list_schedules(self) -> list[dict[str, Any]]:
        return [dict(row, sequence=i) for i, row in enumerate(self.rows)]

    async def move_schedule(self, aircraft_id: str, schedule_id: str, after_id: str | None) -> bool:
        if len(self.moves) == self.fail_at:
            raise RuntimeError("upstream down")
        if len(self.moves) == self.reject_at:
            return False
        self.moves.append((schedule_id, after_id))
        if not self.ignore_moves:
            moved = next(r for r in self.rows if r["id"] == schedule_id)
            self.rows.remove(moved)
            ids = [r["id"] for r in self.rows]
            self.rows.insert(ids.index(after_id) + 1 if after_id else 0, moved)
        return True


async def test_moves_a_chain_below_the_assigned_block() -> None:
    upstream = FakeSchedules(
        [
            sched("a", 0, crew=True),
            sched("b", 1, crew=True),
            sched("c", 2),
            sched("d", 3),
            sched("e", 4),
        ]
    )

    result = await reorder_schedules(upstream, AC, ["d", "e"])

    assert upstream.moves == [("d", "b"), ("e", "d")]
    assert (result.after_id, result.moved) == ("b", True)
    assert [r["id"] for r in upstream.rows] == ["a", "b", "d", "e", "c"]


async def test_an_empty_assigned_block_moves_to_the_top() -> None:
    upstream = FakeSchedules([sched("a", 0), sched("b", 1), sched("c", 2, crew=True)])

    result = await reorder_schedules(upstream, AC, ["b"])

    assert upstream.moves == [("b", None)]
    assert result.after_id is None


async def test_already_in_place_does_nothing() -> None:
    upstream = FakeSchedules(
        [
            sched("done", 0, status="Completed"),
            sched("a", 1, crew=True),
            sched("x", 2, status="Cancelled"),
            sched("b", 3),
        ]
    )

    result = await reorder_schedules(upstream, AC, ["b"])

    assert upstream.moves == []
    assert (result.after_id, result.moved) == ("a", False)


@pytest.mark.parametrize(
    ("requested", "status"),
    [(["nope"], 404), (["other"], 404), (["old"], 404), (["a"], 409)],
)
async def test_refuses_what_it_cannot_move(requested: list[str], status: int) -> None:
    upstream = FakeSchedules(
        [
            sched("a", 0, crew=True),
            sched("old", 1, status="Completed"),
            sched("other", 2) | {"aircraftId": "ac-2"},
        ]
    )

    with pytest.raises(ReorderError) as error:
        await reorder_schedules(upstream, AC, requested)

    assert error.value.status_code == status
    assert upstream.moves == []


@pytest.mark.parametrize("failure", ["fail_at", "reject_at"])
async def test_a_partial_failure_says_how_many_may_have_moved(failure: str) -> None:
    upstream = FakeSchedules([sched("a", 0), sched("b", 1), sched("c", 2)], **{failure: 1})  # type: ignore[arg-type]

    with pytest.raises(ReorderError) as error:
        await reorder_schedules(upstream, AC, ["b", "c"])

    assert error.value.status_code == 502
    # A call that raised may still have been applied; a rejected one was not.
    assert f"Up to {2 if failure == 'fail_at' else 1} schedule(s)" in error.value.detail


async def test_an_order_that_does_not_verify_is_an_error() -> None:
    upstream = FakeSchedules([sched("a", 0), sched("b", 1)], ignore_moves=True)

    with pytest.raises(ReorderError) as error:
        await reorder_schedules(upstream, AC, ["b"])

    assert error.value.status_code == 502
