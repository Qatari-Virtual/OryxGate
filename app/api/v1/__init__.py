"""API version 1 root router configuration."""

from fastapi import APIRouter

from app.api.v1.aircraft import router as aircraft_router
from app.api.v1.announcements import router as announcements_router
from app.api.v1.auth import router as auth_router
from app.api.v1.cache import router as cache_router
from app.api.v1.fleet import router as fleet_router
from app.api.v1.fleet_flights import router as fleet_flights_router
from app.api.v1.fleet_pireps import router as fleet_pireps_router
from app.api.v1.flights import router as flights_router
from app.api.v1.health import router as health_router
from app.api.v1.monitors import alerts_router, monitors_router
from app.api.v1.pilots import router as pilots_router
from app.api.v1.pireps import router as pireps_router

v1_router = APIRouter(prefix="/api/v1")
v1_router.include_router(health_router)
v1_router.include_router(announcements_router)
v1_router.include_router(auth_router)
v1_router.include_router(cache_router)
v1_router.include_router(fleet_router)
v1_router.include_router(fleet_flights_router)
v1_router.include_router(flights_router)
v1_router.include_router(aircraft_router)
v1_router.include_router(pireps_router)
v1_router.include_router(fleet_pireps_router)
v1_router.include_router(pilots_router)
v1_router.include_router(monitors_router)
v1_router.include_router(alerts_router)

__all__ = ["v1_router"]
