"""Integration tests for Crew Center PHP API Client (TASK-3.4)."""

from urllib.parse import parse_qs

import httpx
import pytest
import respx
from pydantic import SecretStr

from app.core.exceptions import CrewCenterAPIError
from app.upstream.crew_center import CrewCenterAPIManager

CC_BASE = "https://crew.qatarairwaysvirtual.com/api"
CC_KEY = "cc_secret_api_key_999"


@respx.mock
async def test_submit_pirep_formats_form_payload_and_returns_result() -> None:
    """submit_pirep sends PHP form-encoded fields with ?apikey and parses PIREP ID/status."""
    route = respx.post(f"{CC_BASE}/pireps").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": 0,
                "pirep_id": 14920,
                "message": "PIREP submitted successfully.",
            },
        )
    )

    async with CrewCenterAPIManager(CC_BASE, SecretStr(CC_KEY)) as client:
        result = await client.submit_pirep(
            pilot_id=2,
            flight_num="1234",
            departure="EGLL",
            arrival="OTHH",
            flight_time="06:45",
            date="2026-11-04",
            aircraft_id=6,
            fuel_used=28500.0,
            multiplier="Event",
        )

    assert route.called
    req = route.calls[0].request
    assert req.url.params["apikey"] == CC_KEY
    sent_form = parse_qs(req.content.decode("utf-8"))
    assert sent_form["pilotid"] == ["2"]
    assert sent_form["flightnum"] == ["1234"]
    assert sent_form["departure"] == ["EGLL"]
    assert sent_form["arrival"] == ["OTHH"]
    assert sent_form["flighttime"] == ["06:45"]
    assert sent_form["date"] == ["2026-11-04"]
    assert sent_form["aircraft"] == ["6"]
    assert sent_form["fuel"] == ["28500.0"]
    assert sent_form["multi"] == ["Event"]

    assert result == {
        "status": 0,
        "pirep_id": 14920,
        "message": "PIREP submitted successfully.",
    }


@respx.mock
async def test_submit_pirep_omits_multi_when_none() -> None:
    """submit_pirep omits optional 'multi' field when multiplier is None."""
    route = respx.post(f"{CC_BASE}/pireps").mock(
        return_value=httpx.Response(
            200,
            json={"status": 0, "id": 15001, "message": "Accepted"},
        )
    )

    async with CrewCenterAPIManager(CC_BASE, CC_KEY) as client:
        result = await client.submit_pirep(
            pilot_id=5,
            flight_num="007",
            departure="OTHH",
            arrival="KJFK",
            flight_time="14:10",
            date="2026-11-20",
            aircraft_id=14,
            fuel_used=95000.5,
        )

    sent_form = parse_qs(route.calls[0].request.content.decode("utf-8"))
    assert "multi" not in sent_form
    assert result["pirep_id"] == 15001
    assert result["status"] == 0


@respx.mock
async def test_submit_pirep_php_error_envelope_raises_crew_center_error() -> None:
    """HTTP 200 with PHP error envelope (status != 0 or success=false) raises CrewCenterAPIError."""
    respx.post(f"{CC_BASE}/pireps").mock(
        return_value=httpx.Response(
            200,
            json={"status": 1, "message": "Invalid pilot ID"},
        )
    )

    async with CrewCenterAPIManager(CC_BASE, CC_KEY) as client:
        with pytest.raises(CrewCenterAPIError) as exc_info:
            await client.submit_pirep(
                pilot_id=99999,
                flight_num="100",
                departure="OTHH",
                arrival="OMDB",
                flight_time="01:00",
                date="2026-11-20",
                aircraft_id=6,
                fuel_used=3000.0,
            )

    assert exc_info.value.error_code == "CC_PHP_ERROR"
    assert "Invalid pilot ID" in str(exc_info.value)


@respx.mock
async def test_fetch_all_aircraft_normalizes_list_catalog() -> None:
    """fetch_all_aircraft maps both ICAO codes and aircraft names to numeric IDs."""
    route = respx.get(f"{CC_BASE}/aircraft").mock(
        return_value=httpx.Response(
            200,
            json={
                "aircraft": [
                    {"id": 14, "icao": "A359", "name": "Airbus A350-900"},
                    {"id": "18", "icao": "A35K", "fullname": "Airbus A350-1000"},
                    {"aircraft_id": 2, "icao": "B77W", "name": "Boeing 777-300ER"},
                ]
            },
        )
    )

    async with CrewCenterAPIManager(CC_BASE, CC_KEY) as client:
        mapping = await client.fetch_all_aircraft()

    assert route.calls[0].request.url.params["apikey"] == CC_KEY
    assert mapping["A359"] == 14
    assert mapping["Airbus A350-900"] == 14
    assert mapping["A35K"] == 18
    assert mapping["Airbus A350-1000"] == 18
    assert mapping["B77W"] == 2
    assert mapping["Boeing 777-300ER"] == 2


@respx.mock
async def test_fetch_all_aircraft_normalizes_dict_mapping() -> None:
    """fetch_all_aircraft supports direct dict mapping responses."""
    respx.get(f"{CC_BASE}/aircraft").mock(
        return_value=httpx.Response(
            200,
            json={"A359": 14, "B789": 7},
        )
    )

    async with CrewCenterAPIManager(CC_BASE, CC_KEY) as client:
        mapping = await client.fetch_all_aircraft()

    assert mapping == {"A359": 14, "B789": 7}


@respx.mock
async def test_non_200_response_raises_without_leaking_api_key() -> None:
    """Non-2xx HTTP status raises CrewCenterAPIError without exposing CC_API_KEY."""
    respx.get(f"{CC_BASE}/aircraft").mock(
        return_value=httpx.Response(500, text="Internal Server Error")
    )

    async with CrewCenterAPIManager(CC_BASE, CC_KEY) as client:
        with pytest.raises(CrewCenterAPIError) as exc_info:
            await client.fetch_all_aircraft()

    assert exc_info.value.status_code == 500
    assert CC_KEY not in str(exc_info.value)


@respx.mock
async def test_timeout_and_invalid_json_raise_without_leaking_api_key() -> None:
    """Timeouts and invalid JSON raise CrewCenterAPIError without exposing CC_API_KEY."""
    respx.get(f"{CC_BASE}/aircraft").mock(
        side_effect=httpx.ReadTimeout(f"Timed out calling {CC_BASE}/aircraft?apikey={CC_KEY}")
    )

    async with CrewCenterAPIManager(CC_BASE, CC_KEY) as client:
        with pytest.raises(CrewCenterAPIError) as timeout_exc:
            await client.fetch_all_aircraft()

    assert timeout_exc.value.status_code == 504
    assert CC_KEY not in str(timeout_exc.value)

    respx.get(f"{CC_BASE}/aircraft").mock(
        return_value=httpx.Response(200, text="<html>PHP Fatal Error</html>")
    )

    async with CrewCenterAPIManager(CC_BASE, CC_KEY) as client:
        with pytest.raises(CrewCenterAPIError) as json_exc:
            await client.fetch_all_aircraft()

    assert json_exc.value.error_code == "INVALID_UPSTREAM_JSON"
    assert CC_KEY not in str(json_exc.value)
