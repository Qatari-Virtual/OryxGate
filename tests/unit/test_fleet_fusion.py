"""Unit tests for LiveFleetService Pass 1 and Pass 2 association (TASK-4.4 & TASK-4.5)."""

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
