"""Callsign and registration normalization utilities (TASK-4.2)."""

import re

STRIP_SUFFIXES: tuple[str, ...] = (
    "HISTORIC",
    "CARGO",
    "CHARTER",
    "VIP",
    "FERRY",
    "TRAINING",
    "TEST",
    "OPERATED",
    "BY",
)

IATA_TO_ICAO: dict[str, str] = {
    "QR": "QTR",
    "BA": "BAW",
    "EK": "UAE",
    "EY": "ETD",
    "LH": "DLH",
    "AF": "AFR",
}

ICAO_TO_IATA: dict[str, str] = {icao: iata for iata, icao in IATA_TO_ICAO.items()}

_SUFFIX_PATTERN = re.compile(r"\b(?:" + "|".join(STRIP_SUFFIXES) + r")\b")
_SEPARATOR_PATTERN = re.compile(r"[\s-]+")
_IATA_FLIGHT_PATTERN = re.compile(r"^([A-Z]{2})(\d.*)$")
_ICAO_FLIGHT_PATTERN = re.compile(r"^([A-Z]{3})(\d.*)$")


def clean_callsign_tokens(raw: str | None) -> set[str]:
    """Normalize a callsign or registration into a set of matchable uppercase tokens.

    1. Strip documented operational suffixes (HISTORIC, CARGO, CHARTER, VIP, etc.).
    2. Remove hyphens and whitespace.
    3. Expand bidirectional IATA <-> ICAO airline designators when followed by a flight number.
    """
    if not raw:
        return set()

    upper = raw.upper()
    stripped = _SUFFIX_PATTERN.sub("", upper)
    base = _SEPARATOR_PATTERN.sub("", stripped)
    if not base:
        return set()

    tokens: set[str] = {base}

    if iata_match := _IATA_FLIGHT_PATTERN.match(base):
        prefix, suffix = iata_match.groups()
        if icao := IATA_TO_ICAO.get(prefix):
            tokens.add(f"{icao}{suffix}")
    elif icao_match := _ICAO_FLIGHT_PATTERN.match(base):
        prefix, suffix = icao_match.groups()
        if iata := ICAO_TO_IATA.get(prefix):
            tokens.add(f"{iata}{suffix}")

    return tokens
