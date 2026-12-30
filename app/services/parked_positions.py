"""Where parked aircraft were last seen (docs/fleet-fusion-engine.md section 5b).

Infinite Flight gives no position for hangared aircraft, so positions are remembered
while they can still be read. Live data is only cached, never stored.
"""

from app.core.cache import AsyncTTLCache
from app.models.fleet import AircraftState, LiveAircraftState, LiveFleetSnapshot

_KEY_PREFIX = "fleet:parked-position:"
_KEEP_SECONDS = 30 * 24 * 60 * 60.0


def remember_and_fill(cache: AsyncTTLCache, snapshot: LiveFleetSnapshot) -> LiveFleetSnapshot:
    """Cache the positions of parked aircraft and fill in the missing ones."""
    aircraft: list[LiveAircraftState] = []
    for state in snapshot.aircraft:
        if state.state == AircraftState.ON_GROUND:
            key = _KEY_PREFIX + state.aircraft_id
            if state.telemetry is None:
                if (telemetry := cache.get(key)) is not None:
                    state = state.model_copy(update={"telemetry": telemetry})
            elif not state.telemetry.is_null_island:
                cache.set(key, state.telemetry, ttl=_KEEP_SECONDS)
        aircraft.append(state)
    return snapshot.model_copy(update={"aircraft": aircraft})
