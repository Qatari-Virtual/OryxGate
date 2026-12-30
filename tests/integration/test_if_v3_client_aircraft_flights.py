"""Integration tests for IFLiveClient.get_aircraft_flights (GATE-12 / issue #108)."""

import httpx
import pytest
import respx

from app.services.token_manager import TokenManager
from app.upstream.if_v3_client import IFLiveClient
from tests.integration.test_if_v3_client import (
    ORG_ID,
    V3_BASE,
    FakeTokenModel,
    _admin_row,
)

AIRCRAFT_ID = "28fb4508-9eca-4120-abe4-3c4f06f6e71c"

_FLIGHT = {
    "id": "0b8cc273-d97d-4223-afac-907d09d8ca8b",
    "aircraftId": AIRCRAFT_ID,
    "organizationId": "1337830a-abf9-4315-9488-e8cebd7f485a",
    "callsign": "N682XL",
    "originIcao": "KLAX",
    "destinationIcao": "KJFK",
    "actualDepartureUtc": "2026-07-03T18:42:00Z",
    "actualArrivalUtc": "2026-07-03T23:51:00Z",
    "status": 1,
    "flightTimeMinutes": 309,
    "airframeTimeMinutes": 18240,
    "crew": [{"userId": "3f8b28bf-bbb1-4024-80ae-2a0ea9b30685", "username": "Chhettri22"}],
    "pilotFlightTimes": [
        {
            "userId": "3f8b28bf-bbb1-4024-80ae-2a0ea9b30685",
            "username": "Chhettri22",
            "flightTimeSeconds": 10800,
            "startSeconds": 0,
            "endSeconds": 10800,
        }
    ],
}


@pytest.fixture
def token_model() -> FakeTokenModel:
    return FakeTokenModel([_admin_row(1, "tok_admin_1"), _admin_row(2, "tok_admin_2")])


@pytest.fixture
def token_manager(token_model: FakeTokenModel) -> TokenManager:
    return TokenManager(token_model, client_id="oryxgate_test_client")  # type: ignore[arg-type]


@respx.mock
async def test_get_aircraft_flights_returns_the_page_envelope(token_manager: TokenManager) -> None:
    """get_aircraft_flights returns the Page result dict with items and pagination."""
    route = respx.get(f"{V3_BASE}/live/aircraft/{AIRCRAFT_ID}/flights").mock(
        return_value=httpx.Response(
            200,
            json={
                "errorCode": 0,
                "result": {
                    "items": [_FLIGHT],
                    "page": 1,
                    "pageSize": 25,
                    "totalCount": 1,
                    "totalPages": 1,
                },
            },
        )
    )

    async with IFLiveClient(token_manager, organization_id=ORG_ID) as client:
        page = await client.get_aircraft_flights(AIRCRAFT_ID, page=1, page_size=25)

    assert page["items"] == [_FLIGHT]
    assert page["page"] == 1
    assert page["pageSize"] == 25
    assert page["totalCount"] == 1
    assert page["totalPages"] == 1

    request = route.calls[0].request
    assert request.url.params["page"] == "1"
    assert request.url.params["pageSize"] == "25"


@respx.mock
async def test_get_aircraft_flights_passes_paging_and_uses_the_admin_pool(
    token_manager: TokenManager,
) -> None:
    """Flight log requests carry page/pageSize and use the org-admin token pool."""
    provider_token = "tok_server_s2s"
    route = respx.get(f"{V3_BASE}/live/aircraft/{AIRCRAFT_ID}/flights").mock(
        return_value=httpx.Response(200, json={"errorCode": 0, "result": {"items": []}})
    )

    class _Provider:
        async def get_token(self) -> str:
            return provider_token

    async with IFLiveClient(
        token_manager,
        organization_id=ORG_ID,
        server_token_provider=_Provider(),  # type: ignore[arg-type]
    ) as client:
        await client.get_aircraft_flights(AIRCRAFT_ID, page=3, page_size=100)

    request = route.calls[0].request
    # Org-scoped /live/aircraft/* endpoints always use the admin pool, never S2S.
    assert request.headers["Authorization"] == "Bearer tok_admin_1"
    assert request.url.params["page"] == "3"
    assert request.url.params["pageSize"] == "100"


@respx.mock
async def test_get_aircraft_flights_defaults_send_no_paging_params(
    token_manager: TokenManager,
) -> None:
    """Without page/page_size the upstream defaults (1 / 25) apply implicitly."""
    route = respx.get(f"{V3_BASE}/live/aircraft/{AIRCRAFT_ID}/flights").mock(
        return_value=httpx.Response(200, json={"errorCode": 0, "result": {"items": []}})
    )

    async with IFLiveClient(token_manager, organization_id=ORG_ID) as client:
        page = await client.get_aircraft_flights(AIRCRAFT_ID)

    assert page["items"] == []
    request = route.calls[0].request
    assert "page" not in request.url.params
    assert "pageSize" not in request.url.params


@respx.mock
async def test_get_aircraft_flights_raises_on_nonzero_error_code(
    token_manager: TokenManager,
) -> None:
    """A non-zero errorCode envelope surfaces as IFLiveAPIError."""
    respx.get(f"{V3_BASE}/live/aircraft/{AIRCRAFT_ID}/flights").mock(
        return_value=httpx.Response(200, json={"errorCode": 1404})
    )

    from app.core.exceptions import IFLiveAPIError

    async with IFLiveClient(token_manager, organization_id=ORG_ID) as client:
        with pytest.raises(IFLiveAPIError):
            await client.get_aircraft_flights(AIRCRAFT_ID)
