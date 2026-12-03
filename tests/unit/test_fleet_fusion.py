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
