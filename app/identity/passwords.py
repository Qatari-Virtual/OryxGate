"""bcrypt verification compatible with PHP password_verify, plus weak-hash upgrade."""

import re

import bcrypt

_BCRYPT = re.compile(r"^\$2[aby]\$(\d{2})\$[./A-Za-z0-9]{53}$")


def _encode(password: str) -> bytes:
    # PHP silently uses the first 72 bytes; bcrypt>=5 raises instead.
    return password.encode("utf-8")[:72]


def cost_of(stored: str) -> int | None:
    """Return the bcrypt cost, or None when the value is not a bcrypt hash."""
    match = _BCRYPT.match(stored)
    return int(match.group(1)) if match else None


def verify(password: str, stored: str) -> bool:
    if cost_of(stored) is None:
        return False
    try:
        return bcrypt.checkpw(_encode(password), stored.encode("ascii"))
    except ValueError:
        return False


def make_hash(password: str, rounds: int) -> str:
    """Hash with the $2y$ prefix that Crew Center (PHP) writes and reads."""
    hashed = bcrypt.hashpw(_encode(password), bcrypt.gensalt(rounds)).decode("ascii")
    return "$2y$" + hashed[4:]
