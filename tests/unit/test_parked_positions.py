"""Positions of hangared and parked aircraft (docs/fleet-fusion-engine.md section 5b)."""

from typing import Any

from app.models.fleet import (
    AircraftState,
    AircraftTelemetry,
    LiveAircraftState,
    LiveFleetSnapshot,
)
from app.services.fleet_fusion import LiveFleetService
from app.services.parked_positions import remember_and_fill

HANGARED = {"id": "ac-1", "registration": "A7-BBB", "visibility": 2}


def _point(speed: float, latitude: float = -37.0) -> dict[str, Any]:
    return {"latitude": latitude, "longitude": 174.8, "groundSpeed": speed, "heading": 90.0}


async def _fuse(
    aircraft: dict[str, Any], track: list[dict[str, Any]] | Exception
) -> tuple[LiveAircraftState, list[tuple[str, str]]]:
    calls: list[tuple[str, str]] = []

    async def read(session_id: str, flight_id: str) -> list[dict[str, Any]]:
        calls.append((session_id, flight_id))
        if isinstance(track, Exception):
            raise track
        return track

    snapshot = await LiveFleetService().fuse_fleet(
        aircraft_list=[aircraft],
        candidate_flights=[],
        get_hangar_route=read,
        route_session_id="expert",
    )
    return snapshot.aircraft[0], calls


class TestHangaredAircraft:
    async def test_is_flagged_and_placed_at_the_end_of_its_track(self) -> None:
        state, calls = await _fuse(HANGARED, [_point(140.0, -36.0), _point(0.0)])

        assert state.is_hangared is True
        assert state.state == AircraftState.ON_GROUND
        assert state.telemetry is not None
        assert (state.telemetry.latitude, state.telemetry.longitude) == (-37.0, 174.8)
        assert calls == [("expert", "ac-1")]

    async def test_a_track_that_ends_moving_gives_no_position(self) -> None:
        state, _ = await _fuse(HANGARED, [_point(250.0)])

        assert state.telemetry is None

    async def test_an_unreadable_track_gives_no_position(self) -> None:
        state, _ = await _fuse(HANGARED, RuntimeError("upstream"))

        assert state.is_hangared is True
        assert state.telemetry is None

    async def test_a_visible_aircraft_is_not_flagged_or_looked_up(self) -> None:
        state, calls = await _fuse({**HANGARED, "visibility": 1}, [_point(0.0)])

        assert state.is_hangared is False
        assert calls == []


class _Db:
    def __init__(self, rows: list[dict[str, Any]] | None = None, fail: bool = False) -> None:
        self.rows = rows or []
        self.fail = fail
        self.saved: list[tuple[Any, ...]] = []

    async def fetch_all(self, _query: str) -> list[dict[str, Any]]:
        if self.fail:
            raise RuntimeError("Table 'oryxgate_parked_positions' doesn't exist")
        return self.rows

    async def execute(self, _query: str, params: tuple[Any, ...]) -> int:
        self.saved.append(params)
        return 1


def _snapshot(
    telemetry: AircraftTelemetry | None, state: AircraftState = AircraftState.ON_GROUND
) -> LiveFleetSnapshot:
    return LiveFleetSnapshot.from_aircraft(
        [
            LiveAircraftState(
                aircraft_id="ac-1",
                registration="A7-BBB",
                state=state,
                is_on_ground=state == AircraftState.ON_GROUND,
                telemetry=telemetry,
            )
        ]
    )


ROW = {"aircraft_id": "ac-1", "latitude": -37.0, "longitude": 174.8, "altitude": 20.0, "heading": 90.0}
HERE = AircraftTelemetry(latitude=-37.0, longitude=174.8, altitude=20.0, heading=90.0)


class TestRememberedPositions:
    async def test_a_parked_position_is_saved(self) -> None:
        db = _Db()

        await remember_and_fill(db, _snapshot(HERE))

        assert db.saved == [("ac-1", -37.0, 174.8, 20.0, 90.0)]

    async def test_an_unmoved_aircraft_is_not_saved_again(self) -> None:
        db = _Db([ROW])

        await remember_and_fill(db, _snapshot(HERE))

        assert db.saved == []

    async def test_a_missing_position_is_filled_from_the_table(self) -> None:
        snapshot = await remember_and_fill(_Db([ROW]), _snapshot(None))

        telemetry = snapshot.aircraft[0].telemetry
        assert telemetry is not None
        assert (telemetry.latitude, telemetry.longitude) == (-37.0, 174.8)

    async def test_a_flying_aircraft_is_left_alone(self) -> None:
        db = _Db([ROW])

        snapshot = await remember_and_fill(db, _snapshot(None, AircraftState.IN_FLIGHT))

        assert snapshot.aircraft[0].telemetry is None
        assert db.saved == []

    async def test_a_database_failure_serves_the_snapshot_as_it_is(self) -> None:
        snapshot = await remember_and_fill(_Db(fail=True), _snapshot(None))

        assert snapshot.aircraft[0].telemetry is None
