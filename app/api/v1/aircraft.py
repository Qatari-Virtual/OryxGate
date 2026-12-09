"""Aircraft catalog REST endpoint (TASK-6.2)."""

from collections.abc import AsyncIterator
from typing import Annotated, Protocol

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from app.api.v1.fleet import _build_meta, get_app_cache
from app.config import Settings, get_settings
from app.core.cache import AsyncTTLCache
from app.core.security import CallerContext, get_current_token
from app.models.health import ResponseMeta
from app.upstream.crew_center import CrewCenterAPIManager

AIRCRAFT_CATALOG_CACHE_KEY = "upstream:cc:aircraft_catalog"
MIN_CATALOG_TTL_SECONDS = 300.0

router = APIRouter(prefix="/aircraft", tags=["Aircraft"])


class AircraftCatalogResponse(BaseModel):
    """Standard response envelope for GET /api/v1/aircraft/catalog."""

    success: bool = Field(default=True, description="Request execution success flag")
    data: dict[str, int] = Field(
        default_factory=dict,
        description="Mapping of aircraft ICAO codes and names to Crew Center database IDs",
    )
    meta: ResponseMeta = Field(..., description="Response metadata and cache status")


class CrewCenterCatalogProvider(Protocol):
    """Protocol for fetching the Crew Center aircraft catalog."""

    async def fetch_all_aircraft(self) -> dict[str, int]: ...


async def get_crew_center_catalog_provider(
    settings: Annotated[Settings, Depends(get_settings)],
) -> AsyncIterator[CrewCenterCatalogProvider]:
    """FastAPI dependency yielding a lifecycle-managed CrewCenterAPIManager."""
    async with CrewCenterAPIManager(
        base_url=settings.cc_api_base_url,
        api_key=settings.cc_api_key,
    ) as manager:
        yield manager


@router.get(
    "/catalog",
    response_model=AircraftCatalogResponse,
    summary="Aircraft Catalog",
    description="Return cached mapping of aircraft names and ICAO types to Crew Center database IDs.",
)
async def get_aircraft_catalog(
    request: Request,
    _caller: Annotated[CallerContext, Depends(get_current_token)],
    settings: Annotated[Settings, Depends(get_settings)],
    cache: Annotated[AsyncTTLCache, Depends(get_app_cache)],
    provider: Annotated[
        CrewCenterCatalogProvider, Depends(get_crew_center_catalog_provider)
    ],
) -> AircraftCatalogResponse:
    """Return Crew Center aircraft catalog mapping from 300s cache."""
    ttl = max(MIN_CATALOG_TTL_SECONDS, float(settings.cache_ttl_roster))
    lookup = await cache.get_or_fetch(
        AIRCRAFT_CATALOG_CACHE_KEY,
        provider.fetch_all_aircraft,
        ttl=ttl,
    )
    return AircraftCatalogResponse(
        success=True,
        data=lookup.value,
        meta=_build_meta(request, lookup),
    )
