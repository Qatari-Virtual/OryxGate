"""Unit tests for LiveFleetService Pass 1 association (TASK-4.4)."""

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
