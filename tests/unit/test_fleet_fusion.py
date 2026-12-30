"""Unit tests for LiveFleetService Pass 1, Pass 2, and TOD detection (TASK-4.4 - TASK-4.6)."""

import asyncio
from datetime import UTC, datetime
from typing import Any

from app.models.fleet import AircraftState, LiveFleetSnapshot
from app.services.fleet_fusion import LiveFleetService


class TestPass1Association:
    """Tests for Pass 1: exact registration & schedule callsign matching."""

    def test_exact_registration_match_with_assigned_crew(self) -> None:
        service = LiveFleetService()
        aircraft = [
            {
                "id": "ac-1",
                "registration": "A7-APC",
                "pilotId": "pilot-1",
            }
        ]
        flights = [
            {
                "flightId": "flt-100",
                "callsign": "A7APC",
                "userId": "pilot-1",
                "username": "PilotOne",
            }
        ]

        matched, claimed = service.run_pass_1(
            aircraft_list=aircraft,
            candidate_flights=flights,
            known_org_member_ids={"pilot-1"},
        )

        assert "ac-1" in matched
        assert matched["ac-1"]["flightId"] == "flt-100"
        assert claimed == {"flt-100"}

    def test_schedule_callsign_match_with_iata_icao_expansion(self) -> None:
        service = LiveFleetService()
        aircraft = [
            {
                "id": "ac-1",
                "registration": "A7-APA",
            }
        ]
        schedules = {
            "ac-1": [
                {
                    "id": "sched-1",
                    "aircraftId": "ac-1",
                    "callsign": "QR 843 HISTORIC",
                    "pilotId": "pilot-2",
                }
            ]
        }
        flights = [
            {
                "flightId": "flt-200",
                "callsign": "QTR843",
                "userId": "pilot-2",
            }
        ]

        matched, claimed = service.run_pass_1(
            aircraft_list=aircraft,
            candidate_flights=flights,
            schedules_by_aircraft=schedules,
            known_org_member_ids={"pilot-2"},
        )

        assert matched["ac-1"]["flightId"] == "flt-200"
        assert claimed == {"flt-200"}

    def test_known_org_member_matches_even_when_not_assigned_on_schedule(self) -> None:
        service = LiveFleetService()
        aircraft = [{"id": "ac-1", "registration": "A7-APA"}]
        schedules = {"ac-1": [{"id": "sched-1", "callsign": "QTR101"}]}
        flights = [{"flightId": "flt-300", "callsign": "QR101", "userId": "org-member-9"}]

        matched, claimed = service.run_pass_1(
            aircraft_list=aircraft,
            candidate_flights=flights,
            schedules_by_aircraft=schedules,
            known_org_member_ids={"org-member-9"},
        )

        assert matched["ac-1"]["flightId"] == "flt-300"
        assert claimed == {"flt-300"}

    def test_non_org_pilot_is_rejected_in_pass_1(self) -> None:
        service = LiveFleetService()
        aircraft = [{"id": "ac-1", "registration": "A7-APA", "pilotId": "pilot-1"}]
        flights = [{"flightId": "flt-999", "callsign": "A7-APA", "userId": "random-public-user"}]

        matched, claimed = service.run_pass_1(
            aircraft_list=aircraft,
            candidate_flights=flights,
            known_org_member_ids={"pilot-1", "pilot-2"},
        )

        assert matched == {}
        assert claimed == set()

    def test_unassigned_crew_with_no_org_roster_is_rejected_in_pass_1(self) -> None:
        """Default known_org_member_ids=None must not allow arbitrary public pilots."""
        service = LiveFleetService()
        aircraft = [{"id": "ac-1", "registration": "A7-APC"}]
        flights = [{"flightId": "flt-999", "callsign": "A7APC", "userId": "random-public-user"}]

        matched, claimed = service.run_pass_1(
            aircraft_list=aircraft,
            candidate_flights=flights,
        )

        assert matched == {}
        assert claimed == set()

    def test_double_allocation_prevented(self) -> None:
        service = LiveFleetService()
        aircraft = [
            {"id": "ac-1", "registration": "A7-APA", "pilotId": "pilot-1"},
            {"id": "ac-2", "registration": "A7-APB", "pilotId": "pilot-1"},
        ]
        schedules = {
            "ac-2": [{"id": "sched-2", "callsign": "A7-APA", "pilotId": "pilot-1"}],
        }
        flights = [
            {"flightId": "flt-100", "callsign": "A7APA", "userId": "pilot-1"},
        ]

        matched, claimed = service.run_pass_1(
            aircraft_list=aircraft,
            candidate_flights=flights,
            schedules_by_aircraft=schedules,
            known_org_member_ids={"pilot-1"},
        )

        assert list(matched.keys()) == ["ac-1"]
        assert matched["ac-1"]["flightId"] == "flt-100"
        assert claimed == {"flt-100"}

    def test_registration_match_takes_priority_over_schedule_match(self) -> None:
        service = LiveFleetService()
        aircraft = [{"id": "ac-1", "registration": "A7-APA", "pilotId": "pilot-1"}]
        schedules = {"ac-1": [{"id": "sched-1", "callsign": "QTR101", "pilotId": "pilot-1"}]}
        flights = [
            {"flightId": "flt-sched", "callsign": "QTR101", "userId": "pilot-1"},
            {"flightId": "flt-reg", "callsign": "A7-APA", "userId": "pilot-1"},
        ]

        matched, claimed = service.run_pass_1(
            aircraft_list=aircraft,
            candidate_flights=flights,
            schedules_by_aircraft=schedules,
            known_org_member_ids={"pilot-1"},
        )

        assert matched["ac-1"]["flightId"] == "flt-reg"
        assert claimed == {"flt-reg"}


class TestPass2Association:
    """Tests for Pass 2: heuristic scoring for personal callsigns and unclaimed flights."""

    def test_personal_callsign_matched_via_pilot_livery_phase_and_corridor(self) -> None:
        service = LiveFleetService()
        aircraft = [
            {
                "id": "ac-wrong",
                "registration": "A7-APB",
                "liveryId": "liv-b777",
                "isOnGround": True,
                "state": "ON_GROUND",
            },
            {
                "id": "ac-right",
                "registration": "A7-APA",
                "liveryId": "liv-a359",
                "pilotId": "pilot-1",
                "isOnGround": False,
                "state": "IN_FLIGHT",
            },
        ]
        schedules = {
            "ac-right": [
                {
                    "id": "sched-1",
                    "callsign": "QTR101",
                    "state": "IN_FLIGHT",
                    "originIcao": "OTHH",
                    "destinationIcao": "EGLL",
                }
            ]
        }
        airport_coords = {
            "OTHH": (25.2731, 51.6081),
            "EGLL": (51.4700, -0.4543),
        }
        flights = [
            {
                "flightId": "flt-personal",
                "callsign": "AYUSH77",
                "userId": "pilot-1",
                "liveryId": "liv-a359",
                "isOnGround": False,
                "latitude": 41.0,
                "longitude": 29.0,
                "altitude": 38000,
                "speed": 470.0,
                "heading": 305.0,
            }
        ]

        matched, claimed = service.run_pass_2(
            aircraft_list=aircraft,
            candidate_flights=flights,
            schedules_by_aircraft=schedules,
            known_org_member_ids={"pilot-1"},
            airport_coords=airport_coords,
        )

        assert list(matched.keys()) == ["ac-right"]
        assert matched["ac-right"]["flightId"] == "flt-personal"
        assert claimed == {"flt-personal"}

    def test_no_positive_scoring_candidate_remains_unclaimed(self) -> None:
        service = LiveFleetService()
        aircraft = [
            {
                "id": "ac-1",
                "registration": "A7-APA",
                "liveryId": "liv-a359",
                "isOnGround": True,
                "state": "ON_GROUND",
            }
        ]
        flights = [
            {
                "flightId": "flt-1",
                "callsign": "PERSONAL1",
                "userId": "pilot-1",
                "liveryId": "liv-b777",
                "isOnGround": False,
                "latitude": 25.27,
                "longitude": 51.60,
                "speed": 450.0,
            }
        ]

        matched, claimed = service.run_pass_2(
            aircraft_list=aircraft,
            candidate_flights=flights,
            known_org_member_ids={"pilot-1"},
        )

        assert matched == {}
        assert claimed == set()

    def test_null_island_telemetry_does_not_skew_corridor_score(self) -> None:
        service = LiveFleetService()
        aircraft = [
            {
                "id": "ac-1",
                "registration": "A7-APA",
                "pilotId": "pilot-1",
                "liveryId": "liv-a359",
                "isOnGround": False,
            }
        ]
        schedules = {
            "ac-1": [
                {
                    "id": "sched-1",
                    "callsign": "QTR101",
                    "originLat": 25.2731,
                    "originLon": 51.6081,
                    "destinationLat": 51.4700,
                    "destinationLon": -0.4543,
                }
            ]
        }
        flights = [
            {
                "flightId": "flt-null",
                "callsign": "RANDOM99",
                "userId": "pilot-1",
                "liveryId": "liv-a359",
                "isOnGround": False,
                "latitude": 0.0,
                "longitude": 0.0,
                "speed": 450.0,
                "heading": 300.0,
            }
        ]

        matched, claimed = service.run_pass_2(
            aircraft_list=aircraft,
            candidate_flights=flights,
            schedules_by_aircraft=schedules,
            known_org_member_ids={"pilot-1"},
        )

        assert matched["ac-1"]["flightId"] == "flt-null"
        assert claimed == {"flt-null"}

    def test_skips_already_claimed_flights_and_aircraft(self) -> None:
        service = LiveFleetService()
        aircraft = [
            {"id": "ac-1", "registration": "A7-APA", "pilotId": "pilot-1", "liveryId": "liv-a359"},
            {"id": "ac-2", "registration": "A7-APB", "pilotId": "pilot-1", "liveryId": "liv-a359"},
        ]
        flights = [
            {
                "flightId": "flt-1",
                "callsign": "PERSONAL1",
                "userId": "pilot-1",
                "liveryId": "liv-a359",
            },
            {
                "flightId": "flt-2",
                "callsign": "PERSONAL2",
                "userId": "pilot-1",
                "liveryId": "liv-a359",
            },
        ]

        matched, claimed = service.run_pass_2(
            aircraft_list=aircraft,
            candidate_flights=flights,
            known_org_member_ids={"pilot-1"},
            already_matched_aircraft={"ac-1": flights[0]},
            claimed_v2_flight_ids={"flt-1"},
        )

        assert matched["ac-1"]["flightId"] == "flt-1"
        assert matched["ac-2"]["flightId"] == "flt-2"
        assert claimed == {"flt-1", "flt-2"}

    def test_non_org_pilot_ignored_in_pass_2(self) -> None:
        service = LiveFleetService()
        aircraft = [{"id": "ac-1", "registration": "A7-APA", "liveryId": "liv-a359"}]
        flights = [
            {
                "flightId": "flt-public",
                "callsign": "PUBLIC1",
                "userId": "random-public",
                "liveryId": "liv-a359",
            }
        ]

        matched, claimed = service.run_pass_2(
            aircraft_list=aircraft,
            candidate_flights=flights,
            known_org_member_ids={"pilot-1"},
        )

        assert matched == {}
        assert claimed == set()

    def test_tie_breaking_assigns_first_airframe_deterministically(self) -> None:
        """Equal-scoring airframes resolve deterministically to the first in input order."""
        service = LiveFleetService()
        aircraft = [
            {
                "id": "ac-first",
                "registration": "A7-APA",
                "pilotId": "pilot-1",
                "liveryId": "liv-a359",
                "isOnGround": False,
            },
            {
                "id": "ac-second",
                "registration": "A7-APB",
                "pilotId": "pilot-1",
                "liveryId": "liv-a359",
                "isOnGround": False,
            },
        ]
        flights = [
            {
                "flightId": "flt-tie",
                "callsign": "PERSONAL9",
                "userId": "pilot-1",
                "liveryId": "liv-a359",
                "isOnGround": False,
                "speed": 450.0,
            }
        ]

        matched, claimed = service.run_pass_2(
            aircraft_list=aircraft,
            candidate_flights=flights,
            known_org_member_ids={"pilot-1"},
        )

        assert list(matched.keys()) == ["ac-first"]
        assert matched["ac-first"]["flightId"] == "flt-tie"
        assert "ac-second" not in matched
        assert claimed == {"flt-tie"}

    def test_contradictions_cancel_positive_signals_to_zero_or_negative(self) -> None:
        """Flight remains unclaimed when contradictions cancel positive signals (score <= 0)."""
        service = LiveFleetService()
        # Case 1: Exact zero (+150 livery match + -150 ground phase contradiction = 0.0)
        aircraft_zero = [
            {
                "id": "ac-zero",
                "registration": "A7-APA",
                "liveryId": "liv-a359",
                "isOnGround": True,
                "state": "ON_GROUND",
            }
        ]
        flights_zero = [
            {
                "flightId": "flt-zero",
                "callsign": "PERSONAL1",
                "userId": "pilot-1",
                "liveryId": "liv-a359",
                "isOnGround": False,
                "speed": 450.0,
            }
        ]
        matched_zero, claimed_zero = service.run_pass_2(
            aircraft_list=aircraft_zero,
            candidate_flights=flights_zero,
            known_org_member_ids={"pilot-1"},
        )
        assert matched_zero == {}
        assert claimed_zero == set()

        # Case 2: Net negative (+20 pilot + +100 sched in-flight - 150 livery - 150 ground - 250 corridor = -430)
        aircraft_neg = [
            {
                "id": "ac-neg",
                "registration": "A7-APB",
                "pilotId": "pilot-1",
                "liveryId": "liv-a359",
                "isOnGround": True,
                "state": "ON_GROUND",
            }
        ]
        schedules_neg = {
            "ac-neg": [
                {
                    "id": "sched-neg",
                    "callsign": "QTR101",
                    "state": "IN_FLIGHT",
                    "originLat": 25.2731,
                    "originLon": 51.6081,
                    "destinationLat": 51.4700,
                    "destinationLon": -0.4543,
                }
            ]
        }
        flights_neg = [
            {
                "flightId": "flt-neg",
                "callsign": "PERSONAL2",
                "userId": "pilot-1",
                "liveryId": "liv-b777",
                "isOnGround": False,
                "latitude": -33.9,
                "longitude": 151.2,
                "speed": 450.0,
            }
        ]
        matched_neg, claimed_neg = service.run_pass_2(
            aircraft_list=aircraft_neg,
            candidate_flights=flights_neg,
            schedules_by_aircraft=schedules_neg,
            known_org_member_ids={"pilot-1"},
        )
        assert matched_neg == {}
        assert claimed_neg == set()

    def test_on_ground_flight_does_not_receive_heading_bonus(self) -> None:
        """Heading alignment bonus (+100) only applies when the candidate flight is airborne."""
        service = LiveFleetService()
        aircraft = [
            {
                "id": "ac-1",
                "registration": "A7-APA",
                "isOnGround": True,
                "state": "ON_GROUND",
            }
        ]
        schedules = {
            "ac-1": [
                {
                    "id": "sched-1",
                    "callsign": "QTR101",
                    "originLat": 0.0,
                    "originLon": 1.0,
                    "destinationLat": 0.0,
                    "destinationLon": 20.0,
                }
            ]
        }
        # Position (8.0, 10.5) has ~30% corridor excess (>15%, <=500 NM => 0.0 corridor score),
        # while heading=130.0 points within 45 deg of destination (0.0, 20.0).
        flights = [
            {
                "flightId": "flt-ground",
                "callsign": "PERSONAL9",
                "userId": "pilot-1",
                "isOnGround": True,
                "latitude": 8.0,
                "longitude": 10.5,
                "altitude": 0.0,
                "speed": 0.0,
                "heading": 130.0,
            }
        ]

        matched, claimed = service.run_pass_2(
            aircraft_list=aircraft,
            candidate_flights=flights,
            schedules_by_aircraft=schedules,
            known_org_member_ids={"pilot-1"},
        )

        assert matched == {}
        assert claimed == set()

    def test_schedule_callsign_token_bonus_offsets_livery_mismatch(self) -> None:
        """Schedule callsign token (+200) offsets a livery mismatch (-150) for net +50."""
        service = LiveFleetService()
        aircraft = [
            {
                "id": "ac-1",
                "registration": "A7-APA",
                "liveryId": "liv-a359",
            }
        ]
        schedules = {
            "ac-1": [
                {
                    "id": "sched-1",
                    "callsign": "QR 843 HISTORIC",
                }
            ]
        }
        flights = [
            {
                "flightId": "flt-token",
                "callsign": "QTR843",
                "userId": "pilot-1",
                "liveryId": "liv-b777",
                "isOnGround": False,
                "speed": 450.0,
            }
        ]

        matched, claimed = service.run_pass_2(
            aircraft_list=aircraft,
            candidate_flights=flights,
            schedules_by_aircraft=schedules,
            known_org_member_ids={"pilot-1"},
        )

        assert list(matched.keys()) == ["ac-1"]
        assert matched["ac-1"]["flightId"] == "flt-token"
        assert claimed == {"flt-token"}


class TestStoppedAtTODDetection:
    """Tests for TASK-4.6: Stopped / AP+ TOD detection and Semaphore(2) throttling."""

    async def test_stopped_aircraft_uses_final_non_null_island_breadcrumb(self) -> None:
        now = datetime(2026, 11, 4, 15, 45, 0, tzinfo=UTC)
        aircraft = [
            {
                "id": "ac-stopped",
                "registration": "A7-APC",
                "state": "IN_FLIGHT",
                "isOnGround": False,
                "flightId": "flt-old-1",
                "sessionId": "sess-expert",
                "pilotId": "pilot-ahmed",
                "pilotUsername": "PilotAhmed",
            }
        ]

        async def mock_get_route(session_id: str, flight_id: str) -> list[dict[str, Any]]:
            assert session_id == "sess-expert"
            assert flight_id == "flt-old-1"
            return [
                {
                    "latitude": 48.0,
                    "longitude": 10.0,
                    "altitude": 38000,
                    "track": 270.0,
                    "date": "2026-11-04T13:00:00Z",
                },
                {
                    "latitude": 51.1537,
                    "longitude": -0.1821,
                    "altitude": 12000,
                    "track": 260.0,
                    "date": "2026-11-04T14:15:00Z",
                },
                {
                    "latitude": 0.0,
                    "longitude": 0.0,
                    "altitude": 0,
                    "track": 0.0,
                    "date": "2026-11-04T14:16:00Z",
                },
            ]

        service = LiveFleetService()
        stopped_states = await service.detect_stopped_aircraft(
            unclaimed_aircraft=aircraft,
            get_flight_route=mock_get_route,
            now=now,
        )

        assert len(stopped_states) == 1
        state = stopped_states[0]
        assert state.state == AircraftState.STOPPED
        assert state.is_stopped is True
        assert state.is_actively_flying is False
        assert state.stopped_at_tod is True
        assert state.stopped_since == datetime(2026, 11, 4, 14, 15, 0, tzinfo=UTC)
        assert state.stopped_duration_seconds == 5400.0
        assert state.stopped_display_time == "1.5h ago"
        assert state.telemetry is not None
        assert state.telemetry.latitude == 51.1537
        assert state.telemetry.longitude == -0.1821
        assert state.telemetry.altitude == 12000.0
        assert state.telemetry.ground_speed == 0.0
        assert state.telemetry.vertical_speed == 0.0

    async def test_stopped_aircraft_fallback_to_v3_when_no_valid_breadcrumbs(self) -> None:
        now = datetime(2026, 11, 4, 15, 0, 0, tzinfo=UTC)
        aircraft = [
            {
                "id": "ac-fallback",
                "registration": "A7-APD",
                "state": "IN_FLIGHT",
                "isOnGround": False,
                "flightId": "flt-old-2",
                "sessionId": "sess-expert",
            }
        ]
        v3_positions = {
            "ac-fallback": {
                "latitude": 35.5,
                "longitude": 30.2,
                "altitude": 36000.0,
                "heading": 295.0,
                "updatedAt": "2026-11-04T14:30:00Z",
            }
        }

        async def mock_get_route(_session_id: str, _flight_id: str) -> list[dict[str, Any]]:
            return [{"latitude": 0.0, "longitude": 0.0, "date": "2026-11-04T14:40:00Z"}]

        service = LiveFleetService()
        stopped_states = await service.detect_stopped_aircraft(
            unclaimed_aircraft=aircraft,
            get_flight_route=mock_get_route,
            v3_positions_by_aircraft=v3_positions,
            now=now,
        )

        assert len(stopped_states) == 1
        state = stopped_states[0]
        assert state.state == AircraftState.STOPPED
        assert state.is_stopped is True
        assert state.stopped_at_tod is False
        assert state.stopped_since == datetime(2026, 11, 4, 14, 30, 0, tzinfo=UTC)
        assert state.stopped_duration_seconds == 1800.0
        assert state.stopped_display_time == "30m ago"
        assert state.telemetry is not None
        assert state.telemetry.latitude == 35.5
        assert state.telemetry.longitude == 30.2
        assert state.telemetry.ground_speed == 0.0
        assert state.telemetry.vertical_speed == 0.0

    async def test_aircraft_without_flight_ids_reads_its_track_by_aircraft_id(self) -> None:
        now = datetime(2026, 11, 4, 18, 0, 0, tzinfo=UTC)
        aircraft = [{"id": "ac-1", "registration": "A7-APC", "state": "IN_FLIGHT", "isOnGround": False}]
        v3_positions = {"ac-1": {"latitude": 47.6, "longitude": 6.5, "updatedAt": "2026-11-04T10:00:00Z"}}
        asked: list[tuple[str, str]] = []

        async def mock_get_route(session_id: str, flight_id: str) -> list[dict[str, Any]]:
            asked.append((session_id, flight_id))
            return [{"latitude": 47.58, "longitude": 6.51, "altitude": 38000, "date": "2026-11-04T17:00:00Z"}]

        states = await LiveFleetService().detect_stopped_aircraft(
            unclaimed_aircraft=aircraft,
            get_flight_route=mock_get_route,
            route_session_id="sess-expert",
            v3_positions_by_aircraft=v3_positions,
            now=now,
        )

        assert asked == [("sess-expert", "ac-1")]
        assert states[0].stopped_at_tod is True
        assert states[0].stopped_since == datetime(2026, 11, 4, 17, 0, 0, tzinfo=UTC)
        assert states[0].stopped_duration_seconds == 3600.0

    async def test_track_still_growing_means_flying_on_ap_plus(self) -> None:
        now = datetime(2026, 11, 4, 18, 0, 0, tzinfo=UTC)
        aircraft = [{"id": "ac-1", "registration": "A7-APC", "state": "IN_FLIGHT", "isOnGround": False}]

        async def mock_get_route(_session_id: str, _flight_id: str) -> list[dict[str, Any]]:
            return [
                {
                    "latitude": 47.58,
                    "longitude": 6.51,
                    "altitude": 38000,
                    "track": 320.0,
                    "groundSpeed": 450.0,
                    "date": "2026-11-04T17:58:00Z",
                }
            ]

        states = await LiveFleetService().detect_stopped_aircraft(
            unclaimed_aircraft=aircraft,
            get_flight_route=mock_get_route,
            route_session_id="sess-expert",
            now=now,
        )

        state = states[0]
        assert state.state == AircraftState.IN_FLIGHT
        assert state.is_stopped is False
        assert state.is_actively_flying is True
        assert state.multiplayer.is_in_multiplayer is False
        assert state.stopped_since is None
        assert state.stopped_at_tod is False
        assert state.telemetry is not None
        assert state.telemetry.ground_speed == 450.0

    async def test_breadcrumb_queries_throttled_by_semaphore_2(self) -> None:
        aircraft = [
            {
                "id": f"ac-{i}",
                "registration": f"A7-AP{i}",
                "state": "IN_FLIGHT",
                "isOnGround": False,
                "flightId": f"flt-{i}",
                "sessionId": "sess-expert",
            }
            for i in range(6)
        ]

        current_inflight = 0
        max_inflight = 0

        async def mock_get_route(_session_id: str, _flight_id: str) -> list[dict[str, Any]]:
            nonlocal current_inflight, max_inflight
            current_inflight += 1
            max_inflight = max(max_inflight, current_inflight)
            await asyncio.sleep(0.02)
            current_inflight -= 1
            return [
                {
                    "latitude": 25.27,
                    "longitude": 51.60,
                    "altitude": 10000,
                    "date": "2026-11-04T14:00:00Z",
                }
            ]

        service = LiveFleetService()
        stopped_states = await service.detect_stopped_aircraft(
            unclaimed_aircraft=aircraft,
            get_flight_route=mock_get_route,
            now=datetime(2026, 11, 4, 15, 0, 0, tzinfo=UTC),
        )

        assert len(stopped_states) == 6
        assert max_inflight <= 2

    async def test_fuse_fleet_end_to_end_produces_live_fleet_snapshot(self) -> None:
        now = datetime(2026, 11, 4, 15, 0, 0, tzinfo=UTC)
        aircraft = [
            {
                "id": "ac-1",
                "registration": "A7-APA",
                "liveryId": "liv-a359",
                "state": "IN_FLIGHT",
                "isOnGround": False,
                "pilotId": "pilot-1",
            },
            {
                "id": "ac-2",
                "registration": "A7-APB",
                "liveryId": "liv-b777",
                "state": "IN_FLIGHT",
                "isOnGround": False,
                "pilotId": "pilot-2",
            },
            {
                "id": "ac-3",
                "registration": "A7-APC",
                "state": "IN_FLIGHT",
                "isOnGround": False,
                "flightId": "flt-stopped",
                "sessionId": "sess-expert",
            },
            {
                "id": "ac-4",
                "registration": "A7-APD",
                "state": "ON_GROUND",
                "isOnGround": True,
            },
        ]
        flights = [
            {
                "flightId": "flt-1",
                "callsign": "A7-APA",
                "userId": "pilot-1",
                "username": "Ayush",
                "latitude": 25.26,
                "longitude": 51.56,
                "altitude": 38000,
                "speed": 472.5,
                "heading": 135.0,
                "sessionName": "Expert Server",
            },
            {
                "flightId": "flt-2",
                "callsign": "PERSONAL2",
                "userId": "pilot-2",
                "username": "Ahmed",
                "liveryId": "liv-b777",
                "isOnGround": False,
                "latitude": 40.0,
                "longitude": 28.0,
                "altitude": 36000,
                "speed": 460.0,
                "heading": 300.0,
            },
        ]

        async def mock_get_route(_session_id: str, _flight_id: str) -> list[dict[str, Any]]:
            return [
                {
                    "latitude": 51.1537,
                    "longitude": -0.1821,
                    "altitude": 12000,
                    "track": 260.0,
                    "date": "2026-11-04T14:00:00Z",
                }
            ]

        service = LiveFleetService()
        snapshot = await service.fuse_fleet(
            aircraft_list=aircraft,
            candidate_flights=flights,
            known_org_member_ids={"pilot-1", "pilot-2"},
            get_flight_route=mock_get_route,
            now=now,
        )

        assert isinstance(snapshot, LiveFleetSnapshot)
        assert snapshot.total_aircraft == 4
        assert snapshot.active_flights_count == 2
        assert snapshot.stopped_aircraft_count == 1
        assert snapshot.parked_aircraft_count == 1
        assert snapshot.generated_at == now


class TestSprint4SuiteAndBenchmark:
    """Comprehensive synthetic fleet scenarios and 50-aircraft performance benchmark (TASK-4.7)."""

    async def test_comprehensive_synthetic_fleet_with_non_standard_callsigns_and_null_island(
        self,
    ) -> None:
        now = datetime(2026, 11, 4, 16, 0, 0, tzinfo=UTC)
        aircraft = [
            {
                "id": "ac-p1-reg",
                "registration": "A7-APA",
                "state": "IN_FLIGHT",
                "isOnGround": False,
                "pilotId": "pilot-1",
            },
            {
                "id": "ac-p1-sched",
                "registration": "A7-APB",
                "state": "IN_FLIGHT",
                "isOnGround": False,
                "pilotId": "pilot-2",
            },
            {
                "id": "ac-p2-personal",
                "registration": "A7-APC",
                "liveryId": "liv-a359",
                "state": "IN_FLIGHT",
                "isOnGround": False,
                "pilotId": "pilot-3",
            },
            {
                "id": "ac-stopped-tod",
                "registration": "A7-APD",
                "state": "IN_FLIGHT",
                "isOnGround": False,
                "flightId": "flt-old-tod",
                "sessionId": "sess-expert",
                "pilotId": "pilot-4",
            },
            {
                "id": "ac-stopped-err",
                "registration": "A7-APE",
                "state": "IN_FLIGHT",
                "isOnGround": False,
                "flightId": "flt-old-err",
                "sessionId": "sess-expert",
                "latitude": 30.0,
                "longitude": 40.0,
                "altitude": 35000.0,
                "updatedAt": "2026-11-04T15:30:00Z",
            },
            {
                "id": "ac-parked-null",
                "registration": "A7-APF",
                "state": "ON_GROUND",
                "isOnGround": True,
                "latitude": 0.0,
                "longitude": 0.0,
            },
        ]
        schedules = {
            "ac-p1-sched": [{"id": "s1", "callsign": "QR 843 HISTORIC", "pilotId": "pilot-2"}],
            "ac-p2-personal": [
                {
                    "id": "s2",
                    "callsign": "QTR101",
                    "state": "IN_FLIGHT",
                    "originIcao": "OTHH",
                    "destinationIcao": "EGLL",
                }
            ],
        }
        airport_coords = {"OTHH": (25.2731, 51.6081), "EGLL": (51.4700, -0.4543)}
        flights = [
            {
                "flightId": "flt-1",
                "callsign": "A7 APA",
                "userId": "pilot-1",
                "latitude": 25.3,
                "longitude": 51.6,
                "altitude": 38000,
                "speed": 470.0,
            },
            {
                "flightId": "flt-2",
                "callsign": "QTR843",
                "userId": "pilot-2",
                "latitude": 30.0,
                "longitude": 45.0,
                "altitude": 39000,
                "speed": 480.0,
            },
            {
                "flightId": "flt-3",
                "callsign": "MYCALL99",
                "userId": "pilot-3",
                "liveryId": "liv-a359",
                "isOnGround": False,
                "latitude": 41.0,
                "longitude": 29.0,
                "altitude": 38000,
                "speed": 470.0,
                "heading": 305.0,
            },
            # Public player spoofing parked aircraft registration must be ignored
            {
                "flightId": "flt-spoof",
                "callsign": "A7-APF",
                "userId": "public-spoof",
                "latitude": 25.0,
                "longitude": 51.0,
            },
        ]

        async def mock_get_route(_session_id: str, flight_id: str) -> list[dict[str, Any]]:
            if flight_id == "flt-old-err":
                raise RuntimeError("Upstream 429")
            return [
                {
                    "latitude": 51.15,
                    "longitude": -0.18,
                    "altitude": 12000,
                    "date": "2026-11-04T15:00:00Z",
                },
                {"latitude": 0.0, "longitude": 0.0, "date": "2026-11-04T15:01:00Z"},
            ]

        service = LiveFleetService()
        snapshot = await service.fuse_fleet(
            aircraft_list=aircraft,
            candidate_flights=flights,
            schedules_by_aircraft=schedules,
            known_org_member_ids={"pilot-1", "pilot-2", "pilot-3", "pilot-4"},
            airport_coords=airport_coords,
            get_flight_route=mock_get_route,
            now=now,
        )

        by_id = {ac.aircraft_id: ac for ac in snapshot.aircraft}
        assert snapshot.total_aircraft == 6
        assert snapshot.active_flights_count == 3
        assert snapshot.stopped_aircraft_count == 2
        assert snapshot.parked_aircraft_count == 1

        assert by_id["ac-p1-reg"].state == AircraftState.IN_FLIGHT
        assert by_id["ac-p1-sched"].state == AircraftState.IN_FLIGHT
        assert by_id["ac-p2-personal"].state == AircraftState.IN_FLIGHT
        assert by_id["ac-stopped-tod"].stopped_at_tod is True
        assert by_id["ac-stopped-err"].stopped_at_tod is False
        assert by_id["ac-stopped-err"].telemetry is not None
        assert by_id["ac-stopped-err"].telemetry.latitude == 30.0
        assert by_id["ac-parked-null"].state == AircraftState.ON_GROUND
        assert by_id["ac-parked-null"].telemetry is None

    async def test_full_fusion_pass_50_aircraft_under_20ms_benchmark(self) -> None:
        import statistics
        import time

        now = datetime(2026, 11, 4, 16, 0, 0, tzinfo=UTC)
        aircraft: list[dict[str, Any]] = []
        schedules: dict[str, list[dict[str, Any]]] = {}
        flights: list[dict[str, Any]] = []
        org_members: set[str] = set()

        for i in range(50):
            ac_id = f"ac-{i:02d}"
            pilot_id = f"pilot-{i:02d}"
            org_members.add(pilot_id)
            if i < 15:
                # Pass 1 active flights
                aircraft.append(
                    {
                        "id": ac_id,
                        "registration": f"A7-A{i:02d}",
                        "state": "IN_FLIGHT",
                        "isOnGround": False,
                        "pilotId": pilot_id,
                    }
                )
                flights.append(
                    {
                        "flightId": f"flt-p1-{i}",
                        "callsign": f"A7-A{i:02d}",
                        "userId": pilot_id,
                        "latitude": 25.0 + i * 0.1,
                        "longitude": 51.0 + i * 0.1,
                        "altitude": 38000.0,
                        "speed": 470.0,
                        "heading": 300.0,
                    }
                )
            elif i < 25:
                # Pass 2 personal callsign flights
                aircraft.append(
                    {
                        "id": ac_id,
                        "registration": f"A7-B{i:02d}",
                        "liveryId": "liv-a359",
                        "state": "IN_FLIGHT",
                        "isOnGround": False,
                        "pilotId": pilot_id,
                    }
                )
                schedules[ac_id] = [
                    {
                        "id": f"sched-{i}",
                        "callsign": f"QTR{100 + i}",
                        "state": "IN_FLIGHT",
                        "originIcao": "OTHH",
                        "destinationIcao": "EGLL",
                    }
                ]
                flights.append(
                    {
                        "flightId": f"flt-p2-{i}",
                        "callsign": f"PERS{i}",
                        "userId": pilot_id,
                        "liveryId": "liv-a359",
                        "isOnGround": False,
                        "latitude": 41.0,
                        "longitude": 29.0,
                        "altitude": 38000.0,
                        "speed": 465.0,
                        "heading": 305.0,
                    }
                )
            elif i < 30:
                # Stopped at TOD
                aircraft.append(
                    {
                        "id": ac_id,
                        "registration": f"A7-C{i:02d}",
                        "state": "IN_FLIGHT",
                        "isOnGround": False,
                        "flightId": f"flt-tod-{i}",
                        "sessionId": "sess-expert",
                        "pilotId": pilot_id,
                    }
                )
            else:
                # Parked on ground
                aircraft.append(
                    {
                        "id": ac_id,
                        "registration": f"A7-D{i:02d}",
                        "state": "ON_GROUND",
                        "isOnGround": True,
                        "latitude": 25.27,
                        "longitude": 51.60,
                    }
                )

        # Add background public multiplayer traffic
        for j in range(200):
            flights.append(
                {
                    "flightId": f"flt-pub-{j}",
                    "callsign": f"UAL{1000 + j}",
                    "userId": f"pub-{j}",
                    "latitude": 40.0,
                    "longitude": -74.0,
                    "altitude": 35000.0,
                    "speed": 450.0,
                }
            )

        async def mock_get_route(_session_id: str, _flight_id: str) -> list[dict[str, Any]]:
            return [
                {
                    "latitude": 51.15,
                    "longitude": -0.18,
                    "altitude": 12000.0,
                    "date": "2026-11-04T15:00:00Z",
                }
            ]

        airport_coords = {"OTHH": (25.2731, 51.6081), "EGLL": (51.4700, -0.4543)}
        service = LiveFleetService()

        # Untimed warmup pass to avoid cold-start / GC / event-loop overhead
        snapshot = await service.fuse_fleet(
            aircraft_list=aircraft,
            candidate_flights=flights,
            schedules_by_aircraft=schedules,
            known_org_member_ids=org_members,
            airport_coords=airport_coords,
            get_flight_route=mock_get_route,
            now=now,
        )

        samples_ms: list[float] = []
        for _ in range(5):
            start = time.perf_counter()
            snapshot = await service.fuse_fleet(
                aircraft_list=aircraft,
                candidate_flights=flights,
                schedules_by_aircraft=schedules,
                known_org_member_ids=org_members,
                airport_coords=airport_coords,
                get_flight_route=mock_get_route,
                now=now,
            )
            samples_ms.append((time.perf_counter() - start) * 1000.0)

        median_ms = statistics.median(samples_ms)
        assert snapshot.total_aircraft == 50
        assert snapshot.active_flights_count == 25
        assert snapshot.stopped_aircraft_count == 5
        assert snapshot.parked_aircraft_count == 20
        assert median_ms < 20.0, (
            f"Median fusion pass took {median_ms:.2f}ms (samples={samples_ms}, expected < 20ms)"
        )

    async def test_fuse_fleet_real_v3_schemas_active_stopped_parked_hangared(self) -> None:
        """Exact IF PublicApi v3 shapes: Aircraft, AircraftPosition, Schedule, FlightEntry."""
        now = datetime(2026, 12, 3, 15, 0, 0, tzinfo=UTC)
        aircraft_list = [
            # 1. Flying (matched via Pass 2 using Aircraft.aircraftId == FlightEntry.liveryId)
            {
                "id": "ac-flying",
                "aircraftId": "liv-a35k",
                "registration": "A7-ANN",
                "status": 0,
                "visibility": 1,
                "isFleetActiveSlot": True,
            },
            # 2. Stopped (AircraftPosition.state == 4, not in multiplayer)
            {
                "id": "ac-stopped",
                "aircraftId": "liv-a388",
                "registration": "A7-APC",
                "status": 0,
                "visibility": 1,
                "isFleetActiveSlot": True,
            },
            # 3. Parked (AircraftPosition.state == 1, isOnGround == True)
            {
                "id": "ac-parked",
                "aircraftId": "liv-77w",
                "registration": "A7-BAC",
                "status": 0,
                "visibility": 1,
                "isFleetActiveSlot": True,
            },
            # 4. Hangared (visibility == 2, even if stale position exists, stays ON_GROUND)
            {
                "id": "ac-hangared",
                "aircraftId": "liv-788",
                "registration": "A7-BCD",
                "status": 0,
                "visibility": 2,
                "isFleetActiveSlot": True,
            },
        ]
        v3_positions = {
            "ac-flying": {
                "id": "ac-flying",
                "state": 2,
                "isOnGround": False,
                "latitude": 35.0,
                "longitude": 75.0,
                "altitude": 38000.0,
                "heading": 75.0,
                "speed": 480.0,
                "verticalSpeed": 0.0,
                "lastPilotId": "pilot-santiago",
                "lastPilotUsername": "Santiago_Mendoza",
                "updatedAt": "2026-12-03T14:59:00Z",
            },
            "ac-stopped": {
                "id": "ac-stopped",
                "state": 4,
                "isOnGround": False,
                "latitude": 29.1,
                "longitude": 45.2,
                "altitude": 36000.0,
                "heading": 120.0,
                "speed": 0.0,
                "verticalSpeed": 0.0,
                "lastPilotId": "pilot-emmanuel",
                "lastPilotUsername": "Emmanuel_Oladipo",
                "updatedAt": "2026-12-03T14:00:00Z",
            },
            "ac-parked": {
                "id": "ac-parked",
                "state": 1,
                "isOnGround": True,
                "latitude": 25.2731,
                "longitude": 51.6081,
                "altitude": 13.0,
                "heading": 340.0,
                "speed": 0.0,
                "verticalSpeed": 0.0,
                "lastPilotId": "pilot-jack",
                "lastPilotUsername": "Jack1107",
                "updatedAt": "2026-12-03T14:00:00Z",
            },
            "ac-hangared": {
                "id": "ac-hangared",
                "state": 1,
                "isOnGround": True,
                "latitude": 25.2731,
                "longitude": 51.6081,
                "altitude": 13.0,
                "heading": 0.0,
                "speed": 0.0,
                "verticalSpeed": 0.0,
                "lastPilotId": "pilot-medle",
                "lastPilotUsername": "Medle22X",
                "updatedAt": "2026-12-01T14:00:00Z",
            },
        }
        schedules_by_aircraft = {
            "ac-flying": [
                {
                    "id": "sched-cancelled",
                    "status": 9,
                    "callsign": "QR999",
                    "originIcao": "OTHH",
                    "destinationIcao": "KJFK",
                    "crew": [],
                    "sequence": 1,
                },
                {
                    "id": "sched-active",
                    "status": 6,
                    "callsign": "QR892",
                    "originIcao": "OTHH",
                    "destinationIcao": "ZBAD",
                    "crew": [],
                    "sequence": 2,
                },
            ]
        }
        candidate_flights = [
            {
                "flightId": "flt-mp-1",
                "userId": "pilot-santiago",
                "username": "Santiago_Mendoza",
                "aircraftId": "type-a35k",
                "liveryId": "liv-a35k",
                "callsign": "QATAR 892 HEAVY",
                "latitude": 35.1,
                "longitude": 75.2,
                "altitude": 38000.0,
                "speed": 482.0,
                "verticalSpeed": 0.0,
                "heading": 74.0,
                "sessionName": "Expert Server",
            }
        ]
        org_members = {"pilot-santiago", "pilot-emmanuel", "pilot-jack", "pilot-medle"}

        service = LiveFleetService()
        snapshot = await service.fuse_fleet(
            aircraft_list=aircraft_list,
            candidate_flights=candidate_flights,
            schedules_by_aircraft=schedules_by_aircraft,
            known_org_member_ids=org_members,
            v3_positions_by_aircraft=v3_positions,
            now=now,
        )

        assert snapshot.total_aircraft == 4
        assert snapshot.active_flights_count == 1
        assert snapshot.stopped_aircraft_count == 1
        assert snapshot.parked_aircraft_count == 2

        by_reg = {ac.registration: ac for ac in snapshot.aircraft}

        flying = by_reg["A7-ANN"]
        assert flying.state == AircraftState.IN_FLIGHT
        assert flying.livery_content_id == "liv-a35k"
        assert flying.multiplayer.session_name == "Expert Server"
        assert flying.pilot is not None and flying.pilot.username == "Santiago_Mendoza"
        assert flying.active_schedule is not None and flying.active_schedule.id == "sched-active"

        stopped = by_reg["A7-APC"]
        assert stopped.state == AircraftState.STOPPED
        assert stopped.is_stopped is True
        assert stopped.livery_content_id == "liv-a388"
        assert stopped.telemetry is not None and stopped.telemetry.latitude == 29.1
        assert stopped.pilot is not None and stopped.pilot.username == "Emmanuel_Oladipo"
        assert stopped.stopped_display_time == "1.0h ago"

        parked = by_reg["A7-BAC"]
        assert parked.state == AircraftState.ON_GROUND
        assert parked.telemetry is not None and parked.telemetry.latitude == 25.2731
        assert parked.pilot is not None and parked.pilot.username == "Jack1107"

        hangared = by_reg["A7-BCD"]
        assert hangared.state == AircraftState.ON_GROUND
        assert hangared.is_on_ground is True

    async def test_pass_0_flight_id_prevents_swap_and_ground_multiplayer_is_on_ground(self) -> None:
        """Pass 0 claims FlightEntry.flightId == Aircraft.id; ground multiplayer is ON_GROUND."""
        now = datetime(2026, 12, 3, 16, 0, 0, tzinfo=UTC)
        aircraft_list = [
            {
                "id": "ac-ann",
                "aircraftId": "liv-a35k",
                "registration": "A7-ANN",
                "visibility": 1,
            },
            {
                "id": "ac-bvva",
                "aircraftId": "liv-a35k",
                "registration": "IF-BVVA",
                "visibility": 1,
            },
            {
                "id": "ac-bac",
                "aircraftId": "liv-77w",
                "registration": "A7-BAC",
                "visibility": 1,
            },
        ]
        v3_positions = {
            "ac-ann": {
                "id": "ac-ann",
                "state": 4,
                "isOnGround": False,
                "latitude": 20.0,
                "longitude": 80.0,
                "altitude": 35000.0,
                "lastPilotId": "pilot-santiago",
                "lastPilotUsername": "Santiago_Mendoza",
                "updatedAt": "2026-12-03T10:00:00Z",
            },
            "ac-bvva": {
                "id": "ac-bvva",
                "state": 2,
                "isOnGround": False,
                "latitude": -37.0,
                "longitude": 174.7,
                "altitude": 34000.0,
                "lastPilotId": "pilot-santiago",
                "lastPilotUsername": "Santiago_Mendoza",
                "updatedAt": "2026-12-03T15:59:00Z",
            },
            "ac-bac": {
                "id": "ac-bac",
                "state": 1,
                "isOnGround": True,
                "latitude": 25.26,
                "longitude": 51.61,
                "altitude": 28.0,
                "lastPilotId": "pilot-jack",
                "lastPilotUsername": "Jack1107",
                "updatedAt": "2026-12-03T15:59:00Z",
            },
        }
        candidate_flights = [
            {
                "flightId": "ac-bvva",
                "userId": "pilot-santiago",
                "username": "Santiago_Mendoza",
                "liveryId": "liv-a35k",
                "callsign": "Qatari 081VA Heavy",
                "latitude": -37.0,
                "longitude": 174.7,
                "altitude": 34000.0,
                "speed": 450.0,
                "heading": 110.0,
                "sessionName": "Expert",
            },
            {
                "flightId": "ac-bac",
                "userId": "pilot-jack",
                "username": "Jack1107",
                "liveryId": "liv-77w",
                "callsign": "Qatari 170VA Heavy",
                "latitude": 25.26,
                "longitude": 51.61,
                "altitude": 28.0,
                "speed": 0.0,
                "heading": 247.0,
                "sessionName": "Expert",
            },
        ]
        service = LiveFleetService()
        snapshot = await service.fuse_fleet(
            aircraft_list=aircraft_list,
            candidate_flights=candidate_flights,
            known_org_member_ids={"pilot-santiago", "pilot-jack"},
            v3_positions_by_aircraft=v3_positions,
            now=now,
        )

        by_reg = {ac.registration: ac for ac in snapshot.aircraft}
        assert by_reg["IF-BVVA"].state == AircraftState.IN_FLIGHT
        assert by_reg["IF-BVVA"].multiplayer.flight_id == "ac-bvva"
        assert by_reg["A7-ANN"].state == AircraftState.STOPPED
        assert by_reg["A7-BAC"].state == AircraftState.ON_GROUND
        assert by_reg["A7-BAC"].is_on_ground is True
        assert by_reg["A7-BAC"].is_actively_flying is False
        assert by_reg["A7-BAC"].multiplayer.is_in_multiplayer is True
        assert snapshot.active_flights_count == 1
        assert snapshot.stopped_aircraft_count == 1
        assert snapshot.parked_aircraft_count == 1

    async def test_stopped_aircraft_not_stolen_in_pass_2_and_high_elevation_ground_is_on_ground(
        self,
    ) -> None:
        """Stopped (state=4) is not matched to unrelated org members; SBGR 2476ft 0kt is ON_GROUND."""
        now = datetime(2026, 12, 3, 16, 20, 0, tzinfo=UTC)
        aircraft_list = [
            {
                "id": "ac-apc",
                "aircraftId": "liv-a388",
                "registration": "A7-APC",
                "visibility": 1,
            },
            {
                "id": "ac-bba",
                "aircraftId": "liv-77l",
                "registration": "A7BBA",
                "visibility": 1,
            },
        ]
        v3_positions = {
            "ac-apc": {
                "id": "ac-apc",
                "state": 4,
                "isOnGround": False,
                "latitude": 29.0,
                "longitude": 45.0,
                "altitude": 35000.0,
                "lastPilotId": "pilot-emmanuel",
                "lastPilotUsername": "Emmanuel_Oladipo",
                "updatedAt": "2026-12-03T10:00:00Z",
            },
            "ac-bba": {
                "id": "ac-bba",
                "state": 1,
                "isOnGround": True,
                "latitude": -23.4294,
                "longitude": -46.4822,
                "altitude": 2476.69,
                "lastPilotId": "pilot-nyle",
                "lastPilotUsername": "Nyle_Babar",
                "updatedAt": "2026-12-03T16:19:00Z",
            },
        }
        candidate_flights = [
            # Unrelated org member flying same A380 livery
            {
                "flightId": "flt-unrelated-a380",
                "userId": "pilot-adhil",
                "username": "AdhilAviation",
                "liveryId": "liv-a388",
                "callsign": "Jetbus 050XY",
                "latitude": 41.5,
                "longitude": -81.2,
                "altitude": 35000.0,
                "speed": 538.0,
                "heading": 68.0,
                "sessionName": "Expert",
            },
            # A7BBA parked on ground at SBGR (2476 ft MSL, 0 kt)
            {
                "flightId": "ac-bba",
                "userId": "pilot-nyle",
                "username": "Nyle_Babar",
                "liveryId": "liv-77l",
                "callsign": "Qatari 100VA Heavy",
                "latitude": -23.4294,
                "longitude": -46.4822,
                "altitude": 2476.69,
                "speed": 0.0,
                "heading": 323.8,
                "sessionName": "Expert",
            },
        ]
        service = LiveFleetService()
        snapshot = await service.fuse_fleet(
            aircraft_list=aircraft_list,
            candidate_flights=candidate_flights,
            known_org_member_ids={"pilot-emmanuel", "pilot-adhil", "pilot-nyle"},
            v3_positions_by_aircraft=v3_positions,
            now=now,
        )

        by_reg = {ac.registration: ac for ac in snapshot.aircraft}
        assert by_reg["A7-APC"].state == AircraftState.STOPPED
        assert by_reg["A7-APC"].pilot is not None
        assert by_reg["A7-APC"].pilot.username == "Emmanuel_Oladipo"
        assert by_reg["A7BBA"].state == AircraftState.ON_GROUND
        assert by_reg["A7BBA"].is_on_ground is True
        assert by_reg["A7BBA"].is_actively_flying is False

    async def test_stopped_aircraft_not_matched_to_last_pilot_unrelated_flight_in_pass_2(
        self,
    ) -> None:
        """Stopped (state=4) is not matched in Pass 2 even when lastPilotId flies another flight."""
        aircraft_list = [
            {
                "id": "ac-bab",
                "aircraftId": "liv-77w",
                "registration": "A7-BAB",
                "visibility": 1,
            }
        ]
        v3_positions = {
            "ac-bab": {
                "id": "ac-bab",
                "state": 4,
                "isOnGround": False,
                "latitude": 15.0,
                "longitude": 75.0,
                "altitude": 35000.0,
                "lastPilotId": "pilot-hunterxx",
                "lastPilotUsername": "Hunterxx",
                "updatedAt": "2026-12-08T15:00:00Z",
            }
        }
        schedules = {
            "ac-bab": [
                {
                    "id": "sched-bab",
                    "callsign": "QRV101",
                    "originIcao": "WIII",
                    "destinationIcao": "OTHH",
                    "status": 1,
                }
            ]
        }
        candidate_flights = [
            {
                "flightId": "flt-ethiopian-234",
                "userId": "pilot-hunterxx",
                "username": "Hunterxx",
                "liveryId": "liv-77w",
                "callsign": "Ethiopian 234VA Heavy",
                "latitude": 53.7464,
                "longitude": -4.9291,
                "altitude": 16302.0,
                "speed": 314.0,
                "heading": 276.0,
                "sessionName": "Expert",
            }
        ]
        service = LiveFleetService()
        snapshot = await service.fuse_fleet(
            aircraft_list=aircraft_list,
            candidate_flights=candidate_flights,
            schedules_by_aircraft=schedules,
            known_org_member_ids={"pilot-hunterxx"},
            v3_positions_by_aircraft=v3_positions,
        )

        assert snapshot.stopped_aircraft_count == 1
        assert snapshot.active_flights_count == 0
        bab = snapshot.aircraft[0]
        assert bab.state == AircraftState.STOPPED
        assert bab.multiplayer.is_in_multiplayer is False

    async def test_active_schedule_prefers_crewed_and_pilot_matched_schedules(self) -> None:
        """Crewed schedules take precedence over earlier unassigned Scheduled entries."""
        aircraft_list = [
            {
                "id": "ac-ape",
                "registration": "A7-APE",
                "aircraftId": "liv-a35k",
                "state": 0,
            }
        ]
        v3_positions = {
            "ac-ape": {
                "aircraftId": "ac-ape",
                "latitude": 25.2841,
                "longitude": 51.6083,
                "altitude": 31.0,
                "isOnGround": True,
            }
        }
        schedules = {
            "ac-ape": [
                {
                    "id": "sched-unassigned-1",
                    "callsign": "QRV861",
                    "originIcao": "OTHH",
                    "destinationIcao": "LFPG",
                    "status": 1,
                    "crew": [],
                },
                {
                    "id": "sched-crewed-jack",
                    "callsign": "QRV357",
                    "originIcao": "LFPG",
                    "destinationIcao": "OTHH",
                    "status": 1,
                    "crew": [{"userId": "pilot-jack", "username": "Jack1107"}],
                },
                {
                    "id": "sched-unassigned-2",
                    "callsign": "QRV157",
                    "originIcao": "OTHH",
                    "destinationIcao": "LFPG",
                    "status": 1,
                    "crew": [],
                },
            ]
        }
        service = LiveFleetService()
        snapshot = await service.fuse_fleet(
            aircraft_list=aircraft_list,
            candidate_flights=[],
            schedules_by_aircraft=schedules,
            v3_positions_by_aircraft=v3_positions,
        )
        ape = snapshot.aircraft[0]
        assert ape.active_schedule is not None
        assert ape.active_schedule.id == "sched-crewed-jack"
        assert ape.active_schedule.callsign == "QRV357"
        assert ape.active_schedule.status == "Scheduled"
        assert ape.active_schedule.is_assigned is True
        assert [c.user_id for c in ape.active_schedule.crew] == ["pilot-jack"]
        assert ape.active_schedule.crew[0].username == "Jack1107"
        assert ape.pilot is not None
        assert ape.pilot.user_id == "pilot-jack"

    async def test_active_schedule_unassigned_has_empty_crew_and_is_assigned_false(self) -> None:
        """Unassigned schedules explicitly expose is_assigned=False and empty crew."""
        aircraft_list = [
            {
                "id": "ac-apa",
                "registration": "A7-APA",
                "aircraftId": "liv-a35k",
                "state": 0,
            }
        ]
        v3_positions = {
            "ac-apa": {
                "aircraftId": "ac-apa",
                "latitude": 25.2841,
                "longitude": 51.6083,
                "altitude": 31.0,
                "isOnGround": True,
                "lastPilotId": "prev-pilot",
                "lastPilotUsername": "PrevPilot",
            }
        }
        schedules = {
            "ac-apa": [
                {
                    "id": "sched-unassigned-1",
                    "callsign": "QRV861",
                    "originIcao": "OTHH",
                    "destinationIcao": "LFPG",
                    "status": 1,
                    "crew": [],
                },
            ]
        }
        service = LiveFleetService()
        snapshot = await service.fuse_fleet(
            aircraft_list=aircraft_list,
            candidate_flights=[],
            schedules_by_aircraft=schedules,
            v3_positions_by_aircraft=v3_positions,
        )
        apa = snapshot.aircraft[0]
        assert apa.active_schedule is not None
        assert apa.active_schedule.id == "sched-unassigned-1"
        assert apa.active_schedule.status == "Scheduled"
        assert apa.active_schedule.is_assigned is False
        assert apa.active_schedule.crew == []
        # Previous pilot may still appear on parked aircraft telemetry, while schedule is unassigned
        assert apa.pilot is not None
        assert apa.pilot.user_id == "prev-pilot"

    async def test_active_schedule_normalizes_and_prioritizes_takeoff_status_5(self) -> None:
        """ScheduledFlightStatus 5 (Takeoff) normalizes to 'Takeoff' and outranks Scheduled (1)."""
        aircraft_list = [
            {
                "id": "ac-apa",
                "registration": "A7-APA",
                "aircraftId": "liv-a35k",
                "state": 0,
            }
        ]
        v3_positions = {
            "ac-apa": {
                "aircraftId": "ac-apa",
                "latitude": 25.2841,
                "longitude": 51.6083,
                "altitude": 31.0,
                "isOnGround": True,
            }
        }
        schedules = {
            "ac-apa": [
                {
                    "id": "sched-scheduled",
                    "callsign": "QRV861",
                    "originIcao": "OTHH",
                    "destinationIcao": "LFPG",
                    "status": 1,
                    "crew": [{"userId": "pilot-1", "username": "PilotOne"}],
                },
                {
                    "id": "sched-takeoff",
                    "callsign": "QRV357",
                    "originIcao": "LFPG",
                    "destinationIcao": "OTHH",
                    "status": 5,
                    "crew": [],
                },
            ]
        }
        service = LiveFleetService()
        snapshot = await service.fuse_fleet(
            aircraft_list=aircraft_list,
            candidate_flights=[],
            schedules_by_aircraft=schedules,
            v3_positions_by_aircraft=v3_positions,
        )
        apa = snapshot.aircraft[0]
        assert apa.active_schedule is not None
        assert apa.active_schedule.id == "sched-takeoff"
        assert apa.active_schedule.status == "Takeoff"


class TestOnGroundSince:
    """A parked aircraft reports since when it has been on the ground."""

    async def _fuse(self, aircraft: dict[str, Any], positions: dict[str, Any]) -> Any:
        snapshot = await LiveFleetService().fuse_fleet(
            aircraft_list=[aircraft],
            candidate_flights=[],
            v3_positions_by_aircraft=positions,
        )
        return snapshot.aircraft[0]

    async def test_parked_aircraft_uses_v3_position_update_time(self) -> None:
        state = await self._fuse(
            {"id": "ac-1", "registration": "A7-APA", "state": "ON_GROUND"},
            {"ac-1": {"state": 1, "isOnGround": True, "updatedAt": "2026-12-03T10:00:00Z"}},
        )

        assert state.on_ground_since == datetime(2026, 12, 3, 10, 0, tzinfo=UTC)

    async def test_roster_update_time_is_not_used_without_a_position(self) -> None:
        state = await self._fuse(
            {
                "id": "ac-1",
                "registration": "A7-APA",
                "state": "ON_GROUND",
                "updatedAt": "2026-12-03T10:00:00Z",
            },
            {},
        )

        assert state.on_ground_since is None

    async def test_unreadable_time_is_left_out(self) -> None:
        state = await self._fuse(
            {"id": "ac-1", "registration": "A7-APA", "state": "ON_GROUND"},
            {"ac-1": {"state": 1, "isOnGround": True, "updatedAt": "not-a-date"}},
        )

        assert state.on_ground_since is None


class TestOnGroundSinceOfConnectedAircraft:
    """Parked aircraft stay in the live flights feed, so their track says when they came to rest."""

    async def _fuse(
        self, points: list[dict[str, Any]] | Exception, *, on_ground: bool = True
    ) -> tuple[Any, list[tuple[str, str]]]:
        calls: list[tuple[str, str]] = []

        async def track(session_id: str, flight_id: str) -> list[dict[str, Any]]:
            calls.append((session_id, flight_id))
            if isinstance(points, Exception):
                raise points
            return points

        snapshot = await LiveFleetService().fuse_fleet(
            aircraft_list=[{"id": "ac-1", "registration": "A7-APA"}],
            candidate_flights=[
                {
                    "flightId": "ac-1",
                    "sessionId": "sess",
                    "latitude": 25.27,
                    "longitude": 51.61,
                    "isOnGround": on_ground,
                    "speed": 0.0 if on_ground else 450.0,
                }
            ],
            get_parked_route=track,
        )
        return snapshot.aircraft[0], calls

    @staticmethod
    def _point(clock: str, speed: float) -> dict[str, Any]:
        return {"date": f"2026-12-03T{clock}Z", "groundSpeed": speed}

    async def test_uses_the_start_of_the_final_standstill(self) -> None:
        state, calls = await self._fuse(
            [
                self._point("08:00:00", 450.0),
                self._point("09:00:00", 12.0),
                self._point("09:10:00", 0.0),
                self._point("11:00:00", 0.2),
            ]
        )

        assert state.on_ground_since == datetime(2026, 12, 3, 9, 10, tzinfo=UTC)
        assert calls == [("sess", "ac-1")]

    async def test_a_track_that_never_moves_counts_from_its_first_point(self) -> None:
        state, _ = await self._fuse(
            [self._point("09:10:00", 0.0), self._point("11:00:00", 0.0)]
        )

        assert state.on_ground_since == datetime(2026, 12, 3, 9, 10, tzinfo=UTC)

    async def test_no_time_while_taxiing(self) -> None:
        state, _ = await self._fuse([self._point("09:10:00", 0.0), self._point("09:20:00", 14.0)])

        assert state.on_ground_since is None

    async def test_no_time_without_a_usable_track(self) -> None:
        for points in ([], RuntimeError("upstream"), [{"date": "2026-12-03T09:00:00Z"}]):
            state, _ = await self._fuse(points)

            assert state.on_ground_since is None

    async def test_airborne_aircraft_have_no_track_lookup(self) -> None:
        state, calls = await self._fuse([self._point("09:10:00", 0.0)], on_ground=False)

        assert state.on_ground_since is None
        assert calls == []


class TestTakeoffAndStoppedMonitorEnhancements:
    """Tests for hangared/maintenance/parked flags, airport lookup, stopped refs, and events."""

    async def test_parked_hangared_maintenance_and_airport_lookup(self) -> None:
        aircraft_list = [
            {"id": "ac-parked", "registration": "A7-PKD", "visibility": 1},
            {"id": "ac-hangared", "registration": "A7-HNG", "visibility": 2},
            {"id": "ac-maint", "registration": "A7-MNT", "visibility": 1},
            {"id": "ac-far", "registration": "A7-FAR", "visibility": 1},
        ]
        v3_positions = {
            "ac-parked": {
                "id": "ac-parked",
                "state": 1,
                "isOnGround": True,
                "latitude": 25.2731,
                "longitude": 51.6081,
                "updatedAt": "2026-12-24T10:00:00Z",
            },
            "ac-hangared": {
                "id": "ac-hangared",
                "state": 1,
                "isOnGround": True,
                "latitude": 25.2731,
                "longitude": 51.6081,
                "updatedAt": "2026-12-24T09:00:00Z",
            },
            "ac-maint": {
                "id": "ac-maint",
                "state": 5,  # Maintenance
                "isOnGround": True,
                "latitude": 25.2731,
                "longitude": 51.6081,
                "updatedAt": "2026-12-24T08:00:00Z",
            },
            "ac-far": {
                "id": "ac-far",
                "state": 1,
                "isOnGround": True,
                "latitude": 10.0,
                "longitude": 10.0,
                "updatedAt": "2026-12-24T07:00:00Z",
            },
        }
        airport_coords = {
            "OTHH": (25.2731, 51.6081),
            "EGLL": (51.4700, -0.4543),
        }
        service = LiveFleetService()
        snapshot = await service.fuse_fleet(
            aircraft_list=aircraft_list,
            candidate_flights=[],
            airport_coords=airport_coords,
            v3_positions_by_aircraft=v3_positions,
        )
        by_id = {ac.aircraft_id: ac for ac in snapshot.aircraft}

        assert by_id["ac-parked"].is_parked is True
        assert by_id["ac-parked"].is_hangared is False
        assert by_id["ac-parked"].v3_state == "OnGround"
        assert by_id["ac-parked"].position_updated_at == datetime(2026, 12, 24, 10, 0, 0, tzinfo=UTC)
        assert by_id["ac-parked"].nearest_airport_icao == "OTHH"

        assert by_id["ac-hangared"].is_hangared is True
        assert by_id["ac-hangared"].is_parked is False

        assert by_id["ac-maint"].v3_state == "Maintenance"
        assert by_id["ac-maint"].is_parked is False

        assert by_id["ac-far"].is_parked is True
        assert by_id["ac-far"].nearest_airport_icao is None

    async def test_remembers_last_multiplayer_ref_for_stopped_breadcrumb(self) -> None:
        service = LiveFleetService()
        aircraft = [{"id": "ac-1", "registration": "A7-APA", "visibility": 1}]
        t0 = datetime(2026, 12, 24, 10, 0, 0, tzinfo=UTC)
        t1 = datetime(2026, 12, 24, 10, 10, 0, tzinfo=UTC)

        # Cycle 1: aircraft is flying in multiplayer with sessionId + flightId
        await service.fuse_fleet(
            aircraft_list=aircraft,
            candidate_flights=[
                {
                    "flightId": "ac-1",
                    "sessionId": "sess-expert",
                    "callsign": "QTR101",
                    "userId": "pilot-1",
                    "latitude": 35.0,
                    "longitude": 40.0,
                    "altitude": 36000.0,
                    "speed": 460.0,
                }
            ],
            now=t0,
        )

        fetched_refs: list[tuple[str, str]] = []

        async def _mock_route(session_id: str, flight_id: str) -> list[dict[str, Any]]:
            fetched_refs.append((session_id, flight_id))
            return [
                {
                    "latitude": 35.5,
                    "longitude": 40.5,
                    "altitude": 36000.0,
                    "heading": 300.0,
                    "date": "2026-12-24T10:05:00Z",
                }
            ]

        # Cycle 2: disappears from multiplayer, v3 reports Stopped with NO flightId/sessionId
        snapshot = await service.fuse_fleet(
            aircraft_list=aircraft,
            candidate_flights=[],
            v3_positions_by_aircraft={
                "ac-1": {
                    "id": "ac-1",
                    "state": 4,
                    "isOnGround": False,
                    "latitude": 35.4,
                    "longitude": 40.4,
                    "altitude": 36000.0,
                    "updatedAt": "2026-12-24T10:06:00Z",
                }
            },
            get_flight_route=_mock_route,
            now=t1,
        )

        assert fetched_refs == [("sess-expert", "ac-1")]
        ac = snapshot.aircraft[0]
        assert ac.state == AircraftState.STOPPED
        assert ac.stopped_at_tod is True
        assert ac.stopped_since == datetime(2026, 12, 24, 10, 5, 0, tzinfo=UTC)

    async def test_pass_0_stuck_in_multiplayer_with_v3_stopped_is_surfaced_as_stopped(
        self,
    ) -> None:
        service = LiveFleetService()
        t_now = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)
        snapshot = await service.fuse_fleet(
            aircraft_list=[{"id": "ac-stuck", "registration": "A7-STK", "visibility": 1}],
            candidate_flights=[
                {
                    "flightId": "ac-stuck",
                    "sessionId": "sess-1",
                    "callsign": "QTR999",
                    "userId": "pilot-1",
                    "latitude": 48.0,
                    "longitude": 11.0,
                    "altitude": 38000.0,
                    "speed": 0.0,
                    "isOnGround": True,
                }
            ],
            v3_positions_by_aircraft={
                "ac-stuck": {
                    "id": "ac-stuck",
                    "state": 4,  # Stopped
                    "isOnGround": False,
                    "updatedAt": "2026-12-24T11:30:00Z",
                }
            },
            now=t_now,
        )

        ac = snapshot.aircraft[0]
        assert ac.state == AircraftState.STOPPED
        assert ac.is_stopped is True
        assert ac.is_parked is False
        assert ac.v3_state == "Stopped"
        assert ac.stopped_since == datetime(2026, 12, 24, 11, 30, 0, tzinfo=UTC)

    async def test_active_schedule_tie_breaks_by_sequence_and_exposes_timestamps(self) -> None:
        service = LiveFleetService()
        snapshot = await service.fuse_fleet(
            aircraft_list=[{"id": "ac-seq", "registration": "A7-SEQ", "visibility": 1}],
            candidate_flights=[],
            schedules_by_aircraft={
                "ac-seq": [
                    {
                        "id": "sched-seq-2",
                        "callsign": "QRV200",
                        "status": 1,
                        "sequence": 2,
                        "isTimeless": False,
                        "scheduledDepartureUtc": "2026-12-25T10:00:00Z",
                        "crew": [],
                    },
                    {
                        "id": "sched-seq-1",
                        "callsign": "QRV100",
                        "status": 1,
                        "sequence": 1,
                        "isTimeless": True,
                        "actualDepartureUtc": "2026-12-24T09:00:00Z",
                        "actualArrivalUtc": None,
                        "updatedAt": "2026-12-24T09:01:00Z",
                        "crew": [],
                    },
                ]
            },
        )
        sched = snapshot.aircraft[0].active_schedule
        assert sched is not None
        assert sched.id == "sched-seq-1"
        assert sched.sequence == 1
        assert sched.is_timeless is True
        assert sched.actual_departure_utc == datetime(2026, 12, 24, 9, 0, 0, tzinfo=UTC)
        assert sched.updated_at == datetime(2026, 12, 24, 9, 1, 0, tzinfo=UTC)
