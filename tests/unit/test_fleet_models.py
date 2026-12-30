"""Unit tests for fleet domain models (TASK-4.1)."""

from datetime import UTC, datetime

import orjson
import pytest
from pydantic import ValidationError

from app.models.fleet import (
    AircraftState,
    AircraftTelemetry,
    LiveAircraftState,
    LiveFleetSnapshot,
    MultiplayerMetadata,
    PilotMetadata,
    ScheduleMetadata,
)


class TestAircraftTelemetry:
    """Tests for AircraftTelemetry schema and bounds."""

    def test_valid_telemetry(self) -> None:
        telemetry = AircraftTelemetry(
            latitude=25.2609,
            longitude=51.5651,
            altitude=38000,
            ground_speed=472.5,
            heading=135.0,
            vertical_speed=0.0,
        )
        assert telemetry.latitude == 25.2609
        assert telemetry.longitude == 51.5651
        assert telemetry.altitude == 38000.0
        assert telemetry.ground_speed == 472.5
        assert telemetry.heading == 135.0
        assert telemetry.vertical_speed == 0.0
        assert telemetry.is_null_island is False

    def test_negative_altitude_allowed(self) -> None:
        """Below-sea-level airports (e.g. EHAM) or altimeter offsets are valid."""
        telemetry = AircraftTelemetry(
            latitude=52.3105,
            longitude=4.7683,
            altitude=-15.0,
            ground_speed=0.0,
            heading=0.0,
            vertical_speed=0.0,
        )
        assert telemetry.altitude == -15.0

    @pytest.mark.parametrize(
        ("lat", "lon", "expected"),
        [
            (0.0, 0.0, True),
            (0.0005, -0.0005, True),
            (-0.0009, 0.0009, True),
            (0.001, 0.0, False),
            (0.0, -0.001, False),
            (25.2609, 51.5651, False),
        ],
    )
    def test_is_null_island(self, lat: float, lon: float, expected: bool) -> None:
        telemetry = AircraftTelemetry(latitude=lat, longitude=lon)
        assert telemetry.is_null_island is expected

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"latitude": -90.1, "longitude": 0.0},
            {"latitude": 90.1, "longitude": 0.0},
            {"latitude": 0.0, "longitude": -180.1},
            {"latitude": 0.0, "longitude": 180.1},
            {"latitude": 25.0, "longitude": 51.0, "ground_speed": -1.0},
            {"latitude": 25.0, "longitude": 51.0, "heading": -0.1},
            {"latitude": 25.0, "longitude": 51.0, "heading": 360.1},
        ],
    )
    def test_invalid_telemetry_raises(self, kwargs: dict[str, float]) -> None:
        with pytest.raises(ValidationError):
            AircraftTelemetry(**kwargs)


class TestMetadataModels:
    """Tests for MultiplayerMetadata, PilotMetadata, and ScheduleMetadata."""

    def test_multiplayer_defaults(self) -> None:
        mp = MultiplayerMetadata()
        assert mp.is_in_multiplayer is False
        assert mp.flight_id is None
        assert mp.session_name is None
        assert mp.callsign is None

    def test_multiplayer_active(self) -> None:
        mp = MultiplayerMetadata(
            is_in_multiplayer=True,
            flight_id="890d7973-c603-455b-bf92-49eeceb1e227",
            session_name="Expert Server",
            callsign="QTR101",
        )
        assert mp.is_in_multiplayer is True
        assert mp.flight_id == "890d7973-c603-455b-bf92-49eeceb1e227"
        assert mp.session_name == "Expert Server"
        assert mp.callsign == "QTR101"

    def test_pilot_metadata_valid_and_nullable_username(self) -> None:
        pilot = PilotMetadata(user_id="2d65f573-0ceb-4139-bf8c-4ae039367468", username="Ayush")
        assert pilot.user_id == "2d65f573-0ceb-4139-bf8c-4ae039367468"
        assert pilot.username == "Ayush"

        anon = PilotMetadata(user_id="2d65f573-0ceb-4139-bf8c-4ae039367468")
        assert anon.username is None

    def test_pilot_metadata_empty_user_id_raises(self) -> None:
        with pytest.raises(ValidationError):
            PilotMetadata(user_id="")

    def test_schedule_metadata_valid_and_optional_fields(self) -> None:
        sched = ScheduleMetadata(
            id="7df12345-0000-0000-0000-000000000001",
            callsign="QTR101",
            origin_icao="OTHH",
            destination_icao="EGLL",
            status="InFlight",
            is_assigned=True,
            crew=[PilotMetadata(user_id="pilot-1", username="Ayush")],
        )
        assert sched.id == "7df12345-0000-0000-0000-000000000001"
        assert sched.callsign == "QTR101"
        assert sched.status == "InFlight"
        assert sched.is_assigned is True
        assert len(sched.crew) == 1
        assert sched.crew[0].user_id == "pilot-1"

        minimal = ScheduleMetadata(callsign="QTR003")
        assert minimal.id is None
        assert minimal.origin_icao is None
        assert minimal.destination_icao is None
        assert minimal.status is None
        assert minimal.is_assigned is False
        assert minimal.crew == []
        assert minimal.sequence is None
        assert minimal.is_timeless is None
        assert minimal.scheduled_departure_utc is None
        assert minimal.actual_departure_utc is None
        assert minimal.actual_arrival_utc is None
        assert minimal.updated_at is None

    def test_schedule_metadata_timestamps_and_sequence(self) -> None:
        sched = ScheduleMetadata(
            id="sched-ts",
            callsign="QTR101",
            sequence=3,
            is_timeless=False,
            scheduled_departure_utc="2026-12-24T12:00:00Z",  # type: ignore[arg-type]
            actual_departure_utc="2026-12-24T12:05:00Z",  # type: ignore[arg-type]
            actual_arrival_utc=None,
            updated_at="2026-12-24T12:06:00Z",  # type: ignore[arg-type]
        )
        assert sched.sequence == 3
        assert sched.is_timeless is False
        assert sched.scheduled_departure_utc == datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)
        assert sched.actual_departure_utc == datetime(2026, 12, 24, 12, 5, 0, tzinfo=UTC)
        assert sched.actual_arrival_utc is None
        assert sched.updated_at == datetime(2026, 12, 24, 12, 6, 0, tzinfo=UTC)

    def test_schedule_metadata_empty_callsign_raises(self) -> None:
        with pytest.raises(ValidationError):
            ScheduleMetadata(callsign="")


class TestLiveAircraftStateAndSnapshot:
    """Tests for LiveAircraftState, LiveFleetSnapshot, and orjson serialization."""

    def test_active_in_flight_aircraft(self) -> None:
        aircraft = LiveAircraftState(
            aircraft_id="c1f1076b-df2b-4ba5-8968-3e4dfcf23d9b",
            registration="A7-APA",
            livery_content_id="9df4a329-873b-419b-a3ea-ecfa7cf130a0",
            state=AircraftState.IN_FLIGHT,
            is_on_ground=False,
            is_stopped=False,
            is_actively_flying=True,
            telemetry=AircraftTelemetry(
                latitude=25.2609,
                longitude=51.5651,
                altitude=38000,
                ground_speed=472.5,
                heading=135.0,
                vertical_speed=0.0,
            ),
            multiplayer=MultiplayerMetadata(
                is_in_multiplayer=True,
                flight_id="890d7973-c603-455b-bf92-49eeceb1e227",
                session_name="Expert Server",
                callsign="QTR101",
            ),
            pilot=PilotMetadata(
                user_id="2d65f573-0ceb-4139-bf8c-4ae039367468",
                username="Ayush",
            ),
            active_schedule=ScheduleMetadata(
                id="7df12345-0000-0000-0000-000000000001",
                callsign="QTR101",
                origin_icao="OTHH",
                destination_icao="EGLL",
            ),
        )
        assert aircraft.state == AircraftState.IN_FLIGHT
        assert aircraft.is_actively_flying is True
        assert aircraft.stopped_at_tod is False
        assert aircraft.stopped_since is None

    def test_stopped_at_tod_aircraft_utc_normalization(self) -> None:
        aircraft = LiveAircraftState(
            aircraft_id="b8f047e1-8408-4122-83b3-8cbfa094dbe1",
            registration="A7-APC",
            state=AircraftState.STOPPED,
            is_on_ground=False,
            is_stopped=True,
            is_actively_flying=False,
            stopped_at_tod=True,
            stopped_since="2026-11-04T14:15:00Z",  # type: ignore[arg-type]
            stopped_duration_seconds=4500.0,
            stopped_display_time="1.2h ago",
            telemetry=AircraftTelemetry(
                latitude=51.1537,
                longitude=-0.1821,
                altitude=12000,
                ground_speed=0.0,
                heading=260.0,
            ),
            pilot=PilotMetadata(user_id="9e2c", username="PilotAhmed"),
            active_schedule=ScheduleMetadata(
                callsign="QTR003",
                origin_icao="OTHH",
                destination_icao="EGLL",
            ),
        )
        assert aircraft.state == AircraftState.STOPPED
        assert aircraft.stopped_at_tod is True
        assert aircraft.stopped_since == datetime(2026, 11, 4, 14, 15, 0, tzinfo=UTC)
        assert aircraft.stopped_duration_seconds == 4500.0
        assert aircraft.stopped_display_time == "1.2h ago"

    def test_parked_aircraft_minimal_nullable_fields(self) -> None:
        aircraft = LiveAircraftState(
            aircraft_id="a1111111-1111-1111-1111-111111111111",
            registration="A7-APB",
            state=AircraftState.ON_GROUND,
            is_on_ground=True,
        )
        assert aircraft.livery_content_id is None
        assert aircraft.telemetry is None
        assert aircraft.pilot is None
        assert aircraft.active_schedule is None
        assert aircraft.multiplayer.is_in_multiplayer is False
        assert aircraft.is_stopped is False
        assert aircraft.is_actively_flying is False
        assert aircraft.is_hangared is False
        assert aircraft.is_parked is False
        assert aircraft.v3_state is None
        assert aircraft.position_updated_at is None
        assert aircraft.nearest_airport_icao is None

    def test_invalid_aircraft_state_or_negative_duration_raises(self) -> None:
        with pytest.raises(ValidationError):
            LiveAircraftState(
                aircraft_id="a1",
                registration="A7-APB",
                state="UNKNOWN",  # type: ignore[arg-type]
                is_on_ground=True,
            )

        with pytest.raises(ValidationError):
            LiveAircraftState(
                aircraft_id="a1",
                registration="A7-APB",
                state=AircraftState.STOPPED,
                is_on_ground=False,
                is_stopped=True,
                stopped_duration_seconds=-5.0,
            )

    def test_snapshot_from_aircraft_counts_and_orjson_roundtrip(self) -> None:
        in_flight = LiveAircraftState(
            aircraft_id="id-1",
            registration="A7-APA",
            state=AircraftState.IN_FLIGHT,
            is_on_ground=False,
            is_actively_flying=True,
            telemetry=AircraftTelemetry(latitude=25.26, longitude=51.56, altitude=38000),
        )
        stopped = LiveAircraftState(
            aircraft_id="id-2",
            registration="A7-APC",
            state=AircraftState.STOPPED,
            is_on_ground=False,
            is_stopped=True,
            stopped_at_tod=True,
            stopped_since=datetime(2026, 11, 4, 14, 15, 0, tzinfo=UTC),
            stopped_duration_seconds=3600.0,
            stopped_display_time="1.0h ago",
        )
        parked = LiveAircraftState(
            aircraft_id="id-3",
            registration="A7-APB",
            state=AircraftState.ON_GROUND,
            is_on_ground=True,
        )

        snapshot = LiveFleetSnapshot.from_aircraft([in_flight, stopped, parked])
        assert snapshot.total_aircraft == 3
        assert snapshot.active_flights_count == 1
        assert snapshot.stopped_aircraft_count == 1
        assert snapshot.parked_aircraft_count == 1
        assert snapshot.generated_at.tzinfo == UTC

        raw_bytes = orjson.dumps(snapshot.model_dump(mode="json"))
        decoded = orjson.loads(raw_bytes)
        restored = LiveFleetSnapshot.model_validate(decoded)

        assert restored.total_aircraft == 3
        assert len(restored.aircraft) == 3
        assert restored.aircraft[0].state == AircraftState.IN_FLIGHT
        assert restored.aircraft[1].stopped_since == datetime(2026, 11, 4, 14, 15, 0, tzinfo=UTC)
        assert restored.aircraft[2].telemetry is None

    def test_snapshot_negative_counts_raise(self) -> None:
        with pytest.raises(ValidationError):
            LiveFleetSnapshot(total_aircraft=-1)


@pytest.mark.parametrize("missing", ["0001-01-01T00:00:00Z", "0001-01-01T00:00:00", "", None])
def test_schedule_times_that_mean_no_time_are_null(missing: str | None) -> None:
    """A timeless leg must not look like one that already departed."""
    names = (
        "scheduled_departure_utc",
        "scheduled_arrival_utc",
        "actual_departure_utc",
        "actual_arrival_utc",
    )
    schedule = ScheduleMetadata.model_validate(
        {"callsign": "QTR1", **dict.fromkeys(names, missing)}
    )
    assert [getattr(schedule, name) for name in names] == [None] * 4
