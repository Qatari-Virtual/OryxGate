"""E2E tests for Live Fleet PIREPs (GATE-14), against docs/api-spec.md."""

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from app.api.v1.fleet_flights import get_aircraft_flights_provider
from app.api.v1.fleet_pireps import get_fleet_pirep_store
from app.api.v1.pireps import get_crew_center_manager
from app.core.exceptions import CrewCenterAPIError

HEADERS = {"Authorization": "Bearer gw_test_token_alpha"}
ROSTER = [{"id": "ac-1", "registration": "A7-BAA"}]
LANDED = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=2)
DAY: date = LANDED.date()
ME, OTHER, THIRD = "u-me", "u-other", "u-third"


def _flight(
    flight_id: str = "flt-1",
    *,
    landed: datetime = LANDED,
    minutes: float = 309,
    status: int = 1,
    origin: str | None = "OTHH",
    crew: tuple[str, ...] = (OTHER,),
    control: tuple[tuple[str, int, int], ...] = ((ME, 0, 10800), (OTHER, 10800, 18540)),
) -> dict[str, Any]:
    return {
        "id": flight_id,
        "callsign": "QTR101",
        "originIcao": origin,
        "destinationIcao": "EGLL",
        "actualDepartureUtc": (landed - timedelta(minutes=minutes)).isoformat(),
        "actualArrivalUtc": landed.isoformat(),
        "status": status,
        "flightTimeMinutes": minutes,
        "crew": [{"userId": u} for u in crew],
        "pilotFlightTimes": [
            {"userId": u, "startSeconds": s, "endSeconds": e, "flightTimeSeconds": e - s}
            for u, s, e in control
        ],
    }


class FakeFlights:
    def __init__(self, flights: list[dict[str, Any]]) -> None:
        self.flights = flights

    async def list_roster(self) -> list[dict[str, Any]]:
        return ROSTER

    async def get_aircraft_flights(
        self, aircraft_id: str, *, page: int = 1, page_size: int = 100
    ) -> dict[str, Any]:
        return {"items": self.flights, "page": 1, "totalPages": 1}


class FakeStore:
    def __init__(self) -> None:
        self.pilots = {ME: (1, "QRV001"), OTHER: (2, "QRV002")}
        self.pireps: list[dict[str, Any]] = []
        self.members: list[dict[str, Any]] | None = [
            {"userId": ME, "activeLifts": 1},
            {"userId": OTHER, "activeLifts": 0},
        ]

    async def pilots_by_if_user_ids(self, if_user_ids: list[str]) -> dict[str, dict[str, Any]]:
        return {
            uid: {"id": self.pilots[uid][0], "callsign": self.pilots[uid][1], "name": None}
            for uid in if_user_ids
            if uid in self.pilots
        }

    async def pireps_since(self, pilot_ids: list[int], since: date) -> list[dict[str, Any]]:
        return [p for p in self.pireps if p["pilotid"] in pilot_ids and p["date"] >= since]

    async def organization_members(self) -> list[dict[str, Any]]:
        if self.members is None:
            raise RuntimeError("unavailable")
        return self.members


def _pirep(pilot_id: int, **over: Any) -> dict[str, Any]:
    row = {
        "pilotid": pilot_id,
        "flightnum": "A7-BAA",
        "departure": "OTHH",
        "arrival": "EGLL",
        "date": DAY,
        "aircraftid": 11,
        "status": 0,
    }
    return {**row, **over}


class FakeCrewCenter:
    def __init__(self, store: FakeStore) -> None:
        self.store = store
        self.sent: list[dict[str, Any]] = []
        self.fail_for: set[int] = set()

    async def submit_pirep(self, **kwargs: Any) -> dict[str, Any]:
        if kwargs["pilot_id"] in self.fail_for:
            raise CrewCenterAPIError("Crew Center said no")
        self.sent.append(kwargs)
        self.store.pireps.append(
            _pirep(
                kwargs["pilot_id"],
                flightnum=kwargs["flight_num"],
                date=date.fromisoformat(kwargs["date"]),
            )
        )
        return {"status": 0, "pirep_id": len(self.sent), "message": "ok"}


@pytest.fixture
def store() -> FakeStore:
    return FakeStore()


@pytest.fixture
def flights() -> FakeFlights:
    return FakeFlights([_flight()])


@pytest.fixture
def crew_center(test_app: FastAPI, store: FakeStore, flights: FakeFlights) -> FakeCrewCenter:
    cc = FakeCrewCenter(store)
    test_app.dependency_overrides[get_aircraft_flights_provider] = lambda: flights
    test_app.dependency_overrides[get_fleet_pirep_store] = lambda: store
    test_app.dependency_overrides[get_crew_center_manager] = lambda: cc
    return cc


async def _list(client: AsyncClient, user: str = ME) -> dict[str, Any]:
    response = await client.get(
        "/api/v1/pireps/fleet/flights", params={"if_user_id": user}, headers=HEADERS
    )
    assert response.status_code == 200, response.text
    data: dict[str, Any] = response.json()["data"]
    return data


async def _file(client: AsyncClient, user: str = ME, flight_id: str = "flt-1") -> Any:
    return await client.post(
        "/api/v1/pireps/fleet",
        json={"if_user_id": user, "aircraft_id": "ac-1", "flight_id": flight_id},
        headers=HEADERS,
    )


async def test_handed_over_flight_is_split_with_each_multiplier(
    async_client: AsyncClient, crew_center: FakeCrewCenter
) -> None:
    for user in (ME, OTHER):
        data = await _list(async_client, user)
        [flight] = data["flights"]
        assert (flight["registration"], flight["total_time"], flight["date"]) == (
            "A7-BAA",
            "05:09",
            DAY.isoformat(),
        )
        assert [
            (p["callsign"], p["flight_time"], p["multiplier"], p["status"])
            for p in flight["pilots"]
        ] == [
            ("QRV001", "02:35", "200000", "ready"),
            ("QRV002", "02:34", "150000", "ready"),
        ]


async def test_filing_sends_one_pirep_per_pilot_once(
    async_client: AsyncClient, crew_center: FakeCrewCenter
) -> None:
    response = await _file(async_client)
    assert response.status_code == 200, response.text
    assert [r["status"] for r in response.json()["data"]["results"]] == ["filed", "filed"]
    assert crew_center.sent[0] == {
        "pilot_id": 1,
        "flight_num": "A7-BAA",
        "departure": "OTHH",
        "arrival": "EGLL",
        "flight_time": "02:35",
        "date": DAY.isoformat(),
        "aircraft_id": 11,
        "fuel_used": 0,
        "multiplier": "200000",
    }
    again = await _file(async_client, OTHER)
    assert [r["status"] for r in again.json()["data"]["results"]] == [
        "already_filed",
        "already_filed",
    ]
    assert len(crew_center.sent) == 2
    [flight] = (await _list(async_client))["flights"]
    assert [p["status"] for p in flight["pilots"]] == ["filed", "filed"]


async def test_partial_failure_can_be_retried(
    async_client: AsyncClient, crew_center: FakeCrewCenter
) -> None:
    crew_center.fail_for = {2}
    first = (await _file(async_client)).json()["data"]["results"]
    assert [(r["status"], r["message"]) for r in first][1] == ("failed", "Crew Center said no")
    crew_center.fail_for = set()
    second = (await _file(async_client)).json()["data"]["results"]
    assert [r["status"] for r in second] == ["already_filed", "filed"]


async def test_rejected_pirep_can_be_filed_again(
    async_client: AsyncClient, crew_center: FakeCrewCenter, store: FakeStore
) -> None:
    store.pireps = [_pirep(1, status=2)]
    [flight] = (await _list(async_client))["flights"]
    assert flight["pilots"][0]["status"] == "ready"


@pytest.mark.parametrize(
    "over",
    [
        {"flightnum": "a7baa"},
        {"flightnum": "FLEET"},
        {"date": DAY + timedelta(days=1), "aircraftid": 3},
    ],
)
async def test_pireps_filed_elsewhere_are_recognised(
    async_client: AsyncClient,
    crew_center: FakeCrewCenter,
    store: FakeStore,
    over: dict[str, Any],
) -> None:
    store.pireps = [_pirep(1, **over)]
    [flight] = (await _list(async_client))["flights"]
    assert flight["pilots"][0]["status"] == "filed"


async def test_one_pirep_covers_only_one_of_two_like_flights(
    async_client: AsyncClient,
    crew_center: FakeCrewCenter,
    store: FakeStore,
    flights: FakeFlights,
) -> None:
    flights.flights = [_flight("flt-2"), _flight("flt-1", landed=LANDED - timedelta(seconds=60))]
    store.pireps = [_pirep(1)]
    listed = (await _list(async_client))["flights"]
    assert [(f["flight_id"], f["pilots"][0]["status"]) for f in listed] == [
        ("flt-2", "ready"),
        ("flt-1", "filed"),
    ]


async def test_similar_pirep_only_warns(
    async_client: AsyncClient, crew_center: FakeCrewCenter, store: FakeStore
) -> None:
    store.pireps = [_pirep(1, flightnum="QR101")]
    [flight] = (await _list(async_client))["flights"]
    assert (flight["pilots"][0]["status"], flight["pilots"][0]["similar_pirep"]) == ("ready", True)


async def test_unlinked_pilot_keeps_their_share_and_failed_lift_check_gives_one_and_a_half(
    async_client: AsyncClient, crew_center: FakeCrewCenter, store: FakeStore
) -> None:
    del store.pilots[OTHER]
    store.members = None
    data = await _list(async_client)
    assert data["lift_check_ok"] is False
    assert [
        (p["flight_time"], p["multiplier"], p["status"]) for p in data["flights"][0]["pilots"]
    ] == [("02:35", "150000", "ready"), ("02:34", "150000", "not_linked")]
    results = (await _file(async_client)).json()["data"]["results"]
    assert [r["status"] for r in results] == ["filed", "not_linked"]
    assert len(crew_center.sent) == 1


async def test_only_completed_recent_flights_of_the_two_who_flew_most(
    async_client: AsyncClient, crew_center: FakeCrewCenter, flights: FakeFlights
) -> None:
    flights.flights = [
        _flight("active", status=0),
        _flight("cancelled", status=2),
        _flight(
            "three", crew=(THIRD,), control=((THIRD, 0, 60), (ME, 60, 9000), (OTHER, 9000, 18000))
        ),
        _flight("old", landed=LANDED - timedelta(hours=80)),
    ]
    listed = (await _list(async_client))["flights"]
    assert [f["flight_id"] for f in listed] == ["three"]
    assert [p["if_user_id"] for p in listed[0]["pilots"]] == [ME, OTHER]
    assert (await _list(async_client, THIRD))["flights"] == []


async def test_refusals(
    async_client: AsyncClient, crew_center: FakeCrewCenter, flights: FakeFlights
) -> None:
    assert (await _file(async_client, "u-stranger")).status_code == 403
    assert (await _file(async_client, flight_id="nope")).status_code == 404
    assert crew_center.sent == []


async def test_flight_without_a_route_cannot_be_filed(
    async_client: AsyncClient, crew_center: FakeCrewCenter, flights: FakeFlights
) -> None:
    flights.flights = [_flight(origin=None)]
    [flight] = (await _list(async_client))["flights"]
    assert flight["blocker"] == "no_route"
    assert (await _file(async_client)).status_code == 422
