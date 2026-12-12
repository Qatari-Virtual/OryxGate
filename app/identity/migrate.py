"""Create identity tables and report pilot rows with weak password storage.

Run with `python -m app.identity.migrate`.
"""

import asyncio

from app.identity import passwords
from app.identity.config import IdentitySettings, get_identity_settings
from app.identity.store import SCHEMA
from app.upstream.database import DatabaseManager


async def migrate(settings: IdentitySettings) -> None:
    db = DatabaseManager(settings=settings, maxsize=2)
    try:
        for statement in SCHEMA:
            await db.execute(statement)
        rows = await db.fetch_all("SELECT password FROM pilots WHERE status = 1")
    finally:
        await db.close()
    costs = [passwords.cost_of(str(row["password"] or "")) for row in rows]
    weak = sum(1 for cost in costs if cost is not None and cost < settings.auth_bcrypt_rounds)
    other = sum(1 for cost in costs if cost is None)
    print("Identity tables are ready.")
    print(
        f"Active pilots: {len(rows)}. Weak bcrypt hashes (upgraded on next sign-in): {weak}. "
        f"Not bcrypt (cannot sign in): {other}."
    )


def main() -> None:
    asyncio.run(migrate(get_identity_settings()))


if __name__ == "__main__":
    main()
