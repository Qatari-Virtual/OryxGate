"""Unit tests for the per-aircraft / whole-fleet flight log service (GATE-12 / issue #108).

Infinite Flight's data rules allow flight log data only in a cache: latest
response, 5 minutes minimum, 1 hour maximum, nothing persisted. These tests pin
that contract together with the windowing, paging, and partial-result behaviour.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.cache import CacheLookupResult
from app.core.exceptions import IFLiveAPIError, IFLiveRateLimitError
from app.models.fleet import AircraftFlightEntry
from app.services.aircraft_flights import (
    DEFAULT_MAX_PAGES_PER_AIRCRAFT,
    FLEET_FLIGHTS_PAGE_SIZE,
    FLIGHT_LOG_TTL_MAX_SECONDS,
    FLIGHT_LOG_TTL_MIN_SECONDS,
    clamp_flight_log_ttl,
    collect_fleet_flights,
    normalize_flight_entry,
    normalize_flight_page,
    normalize_flight_status,
    read_aircraft_flights,
    roster_flight_targets,
)

SINCE = datetime(2026, 12, 29, 0, 0, tzinfo=UTC)
NOW = datetime(2026, 12, 30, 12, 0, 5, tzinfo=UTC)


def _lookup(
    value: dict[str, Any],
    *,
    age_seconds: float = 0.0,
    status: str = "miss",
) -> CacheLookupResult[dict[str, Any]]:
    return CacheLookupResult(
        value=value,
        status=status,  # type: ignore[arg-type]
        age_seconds=age_seconds,
        ttl_remaining=FLIGHT_LOG_TTL_MIN_SECONDS - age_seconds,
    )


def _raw_flight(
    flight_id: str,
    *,
    departure: str | None = "2026-12-30T06:42:00Z",
    arrival: str | None = "2026-12-30T11:51:00Z",
    callsign: str = "QTR101",
    origin: str = "OTHH",
    destination: str = "EGLL",
) -> dict[str, Any]:
    return {
        "id": flight_id,
        "aircraftId": "ac-1",
        "organizationId": "org-1",
        "callsign": callsign,
        "originIcao": origin,
        "destinationIcao": destination,
        "actualDepartureUtc": departure,
        "actualArrivalUtc": arrival,
        "status": 1,
        "flightTimeMinutes": 309,
        "airframeTimeMinutes": 18240,
        "crew": [{"userId": "u-1", "username": "Ayush"}],
        "pilotFlightTimes": [
            {
                "userId": "u-1",
                "username": "Ayush",
                "flightTimeSeconds": 18540,
                "startSeconds": 0,
                "endSeconds": 18540,
            }
        ],
    }


def _page(items: list[dict[str, Any]], *, total_pages: int = 1) -> dict[str, Any]:
    return {
        "items": items,
        "page": 1,
        "pageSize": FLEET_FLIGHTS_PAGE_SIZE,
        "totalCount": len(items),
        "totalPages": total_pages,
    }


class TestFlightLogTtlClamp:
    """AC: nothing from the flight log is kept longer than 1 hour."""

    def test_ttl_floor_is_five_minutes(self) -> None:
        assert clamp_flight_log_ttl(0) == FLIGHT_LOG_TTL_MIN_SECONDS == 300.0
        assert clamp_flight_log_ttl(60) == 300.0
        assert clamp_flight_log_ttl(-5) == 300.0

    def test_ttl_ceiling_is_one_hour(self) -> None:
        assert clamp_flight_log_ttl(999_999) == FLIGHT_LOG_TTL_MAX_SECONDS == 3540.0
        assert clamp_flight_log_ttl(7200) == 3540.0

    def test_ttl_inside_the_window_is_untouched(self) -> None:
        assert clamp_flight_log_ttl(450) == 450.0


class TestNormalizeFlightStatus:
    def test_maps_documented_codes(self) -> None:
        assert normalize_flight_status(0) == "Active"
        assert normalize_flight_status(1) == "Completed"
        assert normalize_flight_status(2) == "Cancelled"
        assert normalize_flight_status("1") == "Completed"

    def test_missing_and_unknown_values(self) -> None:
        assert normalize_flight_status(None) is None
        assert normalize_flight_status("") is None
        # Unknown future codes pass through verbatim instead of being dropped.
        assert normalize_flight_status(7) == "7"


class TestNormalizeFlightPage:
    def test_extracts_the_page_envelope(self) -> None:
        normalized = normalize_flight_page(
            {
                "items": [{"id": "flt-1"}],
                "page": 2,
                "pageSize": 25,
                "totalCount": 42,
                "totalPages": 2,
            }
        )
        assert normalized["items"] == [{"id": "flt-1"}]
        assert normalized["page"] == 2
        assert normalized["page_size"] == 25
        assert normalized["total_count"] == 42
        assert normalized["total_pages"] == 2

    def test_defaults_for_empty_or_malformed_payloads(self) -> None:
        for raw in ({}, None, "oops", {"items": "nope"}):
            normalized = normalize_flight_page(raw)
            assert normalized["items"] == []
            assert normalized["page"] == 1
            assert normalized["page_size"] == FLEET_FLIGHTS_PAGE_SIZE
            assert normalized["total_count"] == 0
            assert normalized["total_pages"] == 1


class TestNormalizeFlightEntry:
    def test_maps_upstream_camelcase_fields(self) -> None:
        raw = _raw_flight("flt-9")
        entry = normalize_flight_entry(raw, registration="A7-APA")

        assert isinstance(entry, AircraftFlightEntry)
        assert entry.flight_id == "flt-9"
        assert entry.registration == "A7-APA"
        assert entry.callsign == "QTR101"
        assert entry.origin_icao == "OTHH"
        assert entry.destination_icao == "EGLL"
        assert entry.actual_departure_utc == datetime(2026, 12, 30, 6, 42, tzinfo=UTC)
        assert entry.actual_arrival_utc == datetime(2026, 12, 30, 11, 51, tzinfo=UTC)
        assert entry.status == "Completed"
        assert entry.flight_time_minutes == 309.0
        assert [c.user_id for c in entry.crew] == ["u-1"]
        assert entry.crew[0].username == "Ayush"
        assert len(entry.pilot_flight_times) == 1
        period = entry.pilot_flight_times[0]
        assert period.user_id == "u-1"
        assert period.flight_time_seconds == 18540.0
        assert period.start_seconds == 0.0
        assert period.end_seconds == 18540.0

    def test_keeps_null_upstream_fields(self) -> None:
        raw = _raw_flight("flt-live", departure="2026-12-30T09:00:00Z", arrival=None)
        raw["originIcao"] = None
        raw["status"] = 0
        entry = normalize_flight_entry(raw, registration="A7-APA")

        assert entry.actual_arrival_utc is None
        assert entry.origin_icao is None
        assert entry.status == "Active"

    def test_skips_malformed_crew_and_control_periods(self) -> None:
        raw = _raw_flight("flt-10")
        raw["crew"] = [{"noUserId": True}, "junk", {"userId": "u-2"}]
        raw["pilotFlightTimes"] = [{"userId": "u-2"}, {"userId": None}, 7]
        entry = normalize_flight_entry(raw, registration="A7-APA")

        assert [c.user_id for c in entry.crew] == ["u-2"]
        assert [p.user_id for p in entry.pilot_flight_times] == ["u-2"]


class TestReadAircraftFlights:
    """AC: one aircraft's log is read newest first and the walk stops at `since`."""

    async def test_stops_within_the_first_page_at_since(self) -> None:
        pages = {
            1: _page(
                [
                    _raw_flight("flt-new", departure="2026-12-30T06:42:00Z"),
                    _raw_flight("flt-mid", departure="2026-12-29T12:00:00Z"),
                    _raw_flight("flt-old", departure="2026-12-20T06:42:00Z"),
                    _raw_flight("flt-older", departure="2026-12-19T06:42:00Z"),
                ]
            )
        }

        async def fetch_page(aircraft_id: str, page: int) -> CacheLookupResult[dict[str, Any]]:
            return _lookup(pages[page])

        read = await read_aircraft_flights(
            fetch_page,
            aircraft_id="ac-1",
            registration="A7-APA",
            since=SINCE,
            now=lambda: NOW,
        )

        assert [f.flight_id for f in read.flights] == ["flt-new", "flt-mid"]
        assert read.stopped_at_since is True
        assert read.page_limit_reached is False
        assert read.pages_read == 1

    async def test_flight_departing_exactly_at_since_is_included(self) -> None:
        pages = {
            1: _page(
                [
                    _raw_flight("flt-edge", departure="2026-12-29T00:00:00Z"),
                    _raw_flight("flt-old", departure="2026-12-28T23:59:00Z"),
                ]
            )
        }

        async def fetch_page(aircraft_id: str, page: int) -> CacheLookupResult[dict[str, Any]]:
            return _lookup(pages[page])

        read = await read_aircraft_flights(
            fetch_page, aircraft_id="ac-1", registration="A7-APA", since=SINCE, now=lambda: NOW
        )

        assert [f.flight_id for f in read.flights] == ["flt-edge"]

    async def test_walks_older_pages_until_since_is_reached(self) -> None:
        pages = {
            1: _page([_raw_flight("flt-a", departure="2026-12-30T06:42:00Z")], total_pages=3),
            2: _page(
                [
                    _raw_flight("flt-b", departure="2026-12-29T12:00:00Z"),
                    _raw_flight("flt-c", departure="2026-12-28T00:00:00Z"),
                ],
                total_pages=3,
            ),
        }

        async def fetch_page(aircraft_id: str, page: int) -> CacheLookupResult[dict[str, Any]]:
            return _lookup(pages[page])

        read = await read_aircraft_flights(
            fetch_page, aircraft_id="ac-1", registration="A7-APA", since=SINCE, now=lambda: NOW
        )

        assert [f.flight_id for f in read.flights] == ["flt-a", "flt-b"]
        assert read.pages_read == 2
        assert read.stopped_at_since is True

    async def test_reads_to_the_end_of_the_log_when_since_is_older(self) -> None:
        pages = {
            1: _page([_raw_flight("flt-a", departure="2026-12-30T06:42:00Z")], total_pages=2),
            2: _page([_raw_flight("flt-b", departure="2026-12-29T12:00:00Z")], total_pages=2),
        }

        async def fetch_page(aircraft_id: str, page: int) -> CacheLookupResult[dict[str, Any]]:
            return _lookup(pages[page])

        read = await read_aircraft_flights(
            fetch_page, aircraft_id="ac-1", registration="A7-APA", since=SINCE, now=lambda: NOW
        )

        assert [f.flight_id for f in read.flights] == ["flt-a", "flt-b"]
        assert read.pages_read == 2
        assert read.stopped_at_since is False

    async def test_page_limit_is_reported(self) -> None:
        def _full_page(page: int) -> dict[str, Any]:
            return _page(
                [
                    _raw_flight(f"flt-{page}-1", departure="2026-12-30T06:42:00Z"),
                    _raw_flight(f"flt-{page}-2", departure="2026-12-30T05:42:00Z"),
                ],
                total_pages=50,
            )

        async def fetch_page(aircraft_id: str, page: int) -> CacheLookupResult[dict[str, Any]]:
            return _lookup(_full_page(page))

        read = await read_aircraft_flights(
            fetch_page,
            aircraft_id="ac-1",
            registration="A7-APA",
            since=SINCE,
            max_pages=3,
            now=lambda: NOW,
        )

        assert read.pages_read == 3
        assert read.page_limit_reached is True
        assert read.stopped_at_since is False
        assert len(read.flights) == 6

    async def test_default_page_cap_bounds_the_walk(self) -> None:
        async def fetch_page(aircraft_id: str, page: int) -> CacheLookupResult[dict[str, Any]]:
            return _lookup(
                _page(
                    [_raw_flight(f"flt-{page}", departure="2026-12-30T06:42:00Z")], total_pages=99
                )
            )

        read = await read_aircraft_flights(
            fetch_page, aircraft_id="ac-1", registration="A7-APA", since=SINCE, now=lambda: NOW
        )

        assert read.pages_read == DEFAULT_MAX_PAGES_PER_AIRCRAFT
        assert read.page_limit_reached is True

    async def test_flight_without_departure_anchors_on_arrival(self) -> None:
        pages = {
            1: _page(
                [
                    {
                        **_raw_flight(
                            "flt-arr-new", departure=None, arrival="2026-12-30T11:51:00Z"
                        ),
                        "status": 1,
                    },
                    {
                        **_raw_flight(
                            "flt-arr-old", departure=None, arrival="2026-12-01T11:51:00Z"
                        ),
                        "status": 1,
                    },
                ]
            )
        }

        async def fetch_page(aircraft_id: str, page: int) -> CacheLookupResult[dict[str, Any]]:
            return _lookup(pages[page])

        read = await read_aircraft_flights(
            fetch_page, aircraft_id="ac-1", registration="A7-APA", since=SINCE, now=lambda: NOW
        )

        assert [f.flight_id for f in read.flights] == ["flt-arr-new"]
        assert read.stopped_at_since is True

    async def test_fetched_at_reflects_the_oldest_page_age(self) -> None:
        pages = {
            1: _page([_raw_flight("flt-a", departure="2026-12-30T06:42:00Z")], total_pages=2),
            2: _page([_raw_flight("flt-b", departure="2026-12-29T12:00:00Z")], total_pages=2),
        }
        ages = {1: 0.0, 2: 30.0}

        async def fetch_page(aircraft_id: str, page: int) -> CacheLookupResult[dict[str, Any]]:
            return _lookup(pages[page], age_seconds=ages[page])

        read = await read_aircraft_flights(
            fetch_page, aircraft_id="ac-1", registration="A7-APA", since=SINCE, now=lambda: NOW
        )

        assert read.fetched_at == NOW - timedelta(seconds=30)


class TestRosterFlightTargets:
    def test_keeps_roster_order_and_resolves_registrations(self) -> None:
        roster: list[Any] = [
            {"id": "ac-1", "registration": "A7-APA"},
            {"id": "ac-2", "registration": "A7-APC"},
            "junk",
            {"registration": "no-id"},
            {"id": "ac-1", "registration": "duplicate"},
            {"id": "ac-3"},
        ]

        assert roster_flight_targets(roster) == [
            ("ac-1", "A7-APA"),
            ("ac-2", "A7-APC"),
            ("ac-3", None),
        ]


class TestCollectFleetFlights:
    """AC: the fleet sweep respects rate limits and reports missing aircraft."""

    @staticmethod
    def _roster() -> list[dict[str, Any]]:
        return [
            {"id": "ac-1", "registration": "A7-APA"},
            {"id": "ac-2", "registration": "A7-APB"},
            {"id": "ac-3", "registration": "A7-APC"},
        ]

    async def test_returns_every_aircraft_in_roster_order(self) -> None:
        pages = {
            "ac-1": _page([_raw_flight("flt-1", departure="2026-12-30T06:42:00Z")]),
            "ac-2": _page([]),  # no flights in the window
            "ac-3": _page([_raw_flight("flt-3", departure="2026-12-29T06:42:00Z")]),
        }
        calls: list[tuple[str, int]] = []

        async def fetch_page(aircraft_id: str, page: int) -> CacheLookupResult[dict[str, Any]]:
            calls.append((aircraft_id, page))
            return _lookup(pages[aircraft_id])

        collection = await collect_fleet_flights(
            self._roster(), fetch_page, since=SINCE, now=lambda: NOW
        )

        assert collection.missing == []
        assert [(a.aircraft_id, a.registration) for a in collection.aircraft] == [
            ("ac-1", "A7-APA"),
            ("ac-2", "A7-APB"),
            ("ac-3", "A7-APC"),
        ]
        # Aircraft without flights are returned with count 0, not dropped.
        assert [a.count for a in collection.aircraft] == [1, 0, 1]
        assert collection.aircraft[0].flights[0].registration == "A7-APA"
        assert collection.oldest_fetched_at == NOW

    async def test_upstream_error_marks_one_aircraft_missing_and_keeps_the_rest(self) -> None:
        pages = {
            "ac-1": _page([_raw_flight("flt-1", departure="2026-12-30T06:42:00Z")]),
            "ac-3": _page([_raw_flight("flt-3", departure="2026-12-29T06:42:00Z")]),
        }

        async def fetch_page(aircraft_id: str, page: int) -> CacheLookupResult[dict[str, Any]]:
            if aircraft_id == "ac-2":
                raise IFLiveAPIError(
                    "upstream blew up", status_code=502, error_code="UPSTREAM_ERROR"
                )
            return _lookup(pages[aircraft_id])

        collection = await collect_fleet_flights(
            self._roster(), fetch_page, since=SINCE, now=lambda: NOW
        )

        assert [(m.aircraft_id, m.reason) for m in collection.missing] == [
            ("ac-2", "upstream_error")
        ]
        assert [a.aircraft_id for a in collection.aircraft] == ["ac-1", "ac-3"]

    async def test_rate_limit_aborts_the_sweep_without_attempting_the_rest(self) -> None:
        pages = {
            "ac-1": _page([_raw_flight("flt-1", departure="2026-12-30T06:42:00Z")]),
        }
        attempted: list[str] = []

        async def fetch_page(aircraft_id: str, page: int) -> CacheLookupResult[dict[str, Any]]:
            attempted.append(aircraft_id)
            if aircraft_id == "ac-2":
                raise IFLiveRateLimitError(
                    "rate limited", status_code=429, error_code="RATE_LIMITED", retry_after=5.0
                )
            return _lookup(pages[aircraft_id])

        collection = await collect_fleet_flights(
            self._roster(), fetch_page, since=SINCE, concurrency=1, now=lambda: NOW
        )

        # The sweep stops at the rate limit; the remaining aircraft are reported
        # missing and are never attempted in this call.
        assert attempted == ["ac-1", "ac-2"]
        assert [(m.aircraft_id, m.reason) for m in collection.missing] == [
            ("ac-2", "rate_limited"),
            ("ac-3", "rate_limited"),
        ]
        assert [a.aircraft_id for a in collection.aircraft] == ["ac-1"]

    async def test_page_limit_marks_the_aircraft_missing(self) -> None:
        async def fetch_page(aircraft_id: str, page: int) -> CacheLookupResult[dict[str, Any]]:
            if aircraft_id == "ac-2":
                return _lookup(
                    _page(
                        [_raw_flight(f"flt-{page}", departure="2026-12-30T06:42:00Z")],
                        total_pages=99,
                    )
                )
            return _lookup(_page([_raw_flight("flt-1", departure="2026-12-30T06:42:00Z")]))

        collection = await collect_fleet_flights(
            self._roster(), fetch_page, since=SINCE, concurrency=1, now=lambda: NOW
        )

        assert [(m.aircraft_id, m.reason) for m in collection.missing] == [("ac-2", "page_limit")]
        partial = next(a for a in collection.aircraft if a.aircraft_id == "ac-2")
        assert partial.count == len(partial.flights) > 0
        assert [a.aircraft_id for a in collection.aircraft] == ["ac-1", "ac-2", "ac-3"]

    async def test_concurrent_sweeps_both_return_complete_results(self) -> None:
        pages = {
            "ac-1": _page([_raw_flight("flt-1", departure="2026-12-30T06:42:00Z")]),
            "ac-2": _page([]),
            "ac-3": _page([_raw_flight("flt-3", departure="2026-12-29T06:42:00Z")]),
        }
        fetched: dict[tuple[str, int], int] = {}

        async def fetch_page(aircraft_id: str, page: int) -> CacheLookupResult[dict[str, Any]]:
            key = (aircraft_id, page)
            fetched[key] = fetched.get(key, 0) + 1
            # Emulate a slow upstream so both sweeps overlap.
            await asyncio.sleep(0.01)
            return _lookup(pages[aircraft_id])

        results = await asyncio.gather(
            collect_fleet_flights(self._roster(), fetch_page, since=SINCE, now=lambda: NOW),
            collect_fleet_flights(self._roster(), fetch_page, since=SINCE, now=lambda: NOW),
        )

        # Both sweeps complete with the same data; per-key single-flight
        # coalescing itself is the cache's contract (see tests/unit/test_cache.py).
        for collection in results:
            assert collection.missing == []
            assert [(a.aircraft_id, a.count) for a in collection.aircraft] == [
                ("ac-1", 1),
                ("ac-2", 0),
                ("ac-3", 1),
            ]
        assert set(fetched) == {("ac-1", 1), ("ac-2", 1), ("ac-3", 1)}

    async def test_oldest_fetched_at_is_the_minimum_across_aircraft(self) -> None:
        pages = {
            "ac-1": _page([_raw_flight("flt-1", departure="2026-12-30T06:42:00Z")]),
            "ac-2": _page([]),
            "ac-3": _page([_raw_flight("flt-3", departure="2026-12-29T06:42:00Z")]),
        }
        ages = {"ac-1": 10.0, "ac-2": 300.0, "ac-3": 60.0}

        async def fetch_page(aircraft_id: str, page: int) -> CacheLookupResult[dict[str, Any]]:
            return _lookup(pages[aircraft_id], age_seconds=ages[aircraft_id])

        collection = await collect_fleet_flights(
            self._roster(), fetch_page, since=SINCE, now=lambda: NOW
        )

        assert collection.oldest_fetched_at == NOW - timedelta(seconds=300)
