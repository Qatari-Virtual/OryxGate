"""Where parked aircraft were last seen (docs/fleet-fusion-engine.md section 5b).

Infinite Flight gives no position for hangared aircraft, so positions are kept in
``oryxgate_parked_positions`` while they can still be read.
"""

import logging
from typing import Any

from app.models.fleet import (
    AircraftState,
    AircraftTelemetry,
    LiveAircraftState,
    LiveFleetSnapshot,
)

logger = logging.getLogger("oryxgate.services.parked_positions")

# About 50 m; smaller changes are not saved.
_MOVED_DEGREES = 0.0005


def _moved(row: dict[str, Any], telemetry: AircraftTelemetry) -> bool:
    return (
        abs(float(row["latitude"]) - telemetry.latitude) > _MOVED_DEGREES
        or abs(float(row["longitude"]) - telemetry.longitude) > _MOVED_DEGREES
    )


async def remember_and_fill(db: Any, snapshot: LiveFleetSnapshot) -> LiveFleetSnapshot:
    """Save the positions of parked aircraft and fill in the missing ones."""
    try:
        rows = {
            str(row["aircraft_id"]): row
            for row in await db.fetch_all(
                "SELECT aircraft_id, latitude, longitude, altitude, heading "
                "FROM oryxgate_parked_positions"
            )
        }
        aircraft: list[LiveAircraftState] = []
        for state in snapshot.aircraft:
            row = rows.get(state.aircraft_id)
            telemetry = state.telemetry
            if state.state == AircraftState.ON_GROUND:
                if telemetry is None and row is not None:
                    state = state.model_copy(
                        update={
                            "telemetry": AircraftTelemetry(
                                latitude=row["latitude"],
                                longitude=row["longitude"],
                                altitude=row["altitude"],
                                heading=row["heading"],
                            )
                        }
                    )
                elif (
                    telemetry is not None
                    and not telemetry.is_null_island
                    and (row is None or _moved(row, telemetry))
                ):
                    await db.execute(
                        "INSERT INTO oryxgate_parked_positions "
                        "(aircraft_id, latitude, longitude, altitude, heading) "
                        "VALUES (%s, %s, %s, %s, %s) ON DUPLICATE KEY UPDATE "
                        "latitude = VALUES(latitude), longitude = VALUES(longitude), "
                        "altitude = VALUES(altitude), heading = VALUES(heading)",
                        (
                            state.aircraft_id,
                            telemetry.latitude,
                            telemetry.longitude,
                            telemetry.altitude,
                            telemetry.heading,
                        ),
                    )
            aircraft.append(state)
        return snapshot.model_copy(update={"aircraft": aircraft})
    except Exception as exc:
        logger.warning("Could not use the stored parked positions: %s", exc)
        return snapshot
