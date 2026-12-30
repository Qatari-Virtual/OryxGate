"""Airport coordinates by ICAO code (docs/fleet-fusion-engine.md)."""

import csv
from functools import lru_cache
from pathlib import Path

# Large and medium airports from OurAirports (public domain).
_AIRPORTS_CSV = Path(__file__).parent.parent / "assets" / "airports.csv"


@lru_cache(maxsize=1)
def load_airport_coords() -> dict[str, tuple[float, float]]:
    """ICAO code to (latitude, longitude). Read once per process."""
    with _AIRPORTS_CSV.open(encoding="utf-8", newline="") as file:
        return {
            row["icao"]: (float(row["latitude"]), float(row["longitude"]))
            for row in csv.DictReader(file)
        }
