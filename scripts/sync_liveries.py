"""Add missing fleet liveries to the Crew Center `aircraft` table.

python -m scripts.sync_liveries [--dry-run]
"""

import argparse
import asyncio
import logging

from app.config import get_settings
from app.models.oauth import IFLiveTokensModel
from app.services.livery_sync import sync_liveries
from app.services.token_manager import ServerTokenProvider, TokenManager
from app.upstream.database import DatabaseManager
from app.upstream.if_v3_client import IFLiveClient

logger = logging.getLogger("oryxgate.sync_liveries")


async def main(dry_run: bool) -> None:
    settings = get_settings()
    secret = settings.if_client_secret.get_secret_value() if settings.if_client_secret else None
    server_tokens = None
    if settings.if_client_id and secret:
        server_tokens = ServerTokenProvider(
            client_id=settings.if_client_id,
            client_secret=secret,
            auth_base_url=settings.if_auth_base_url,
        )

    db = DatabaseManager(settings)
    await db.connect()
    try:
        tokens = TokenManager(
            IFLiveTokensModel(db),
            client_id=settings.if_client_id,
            client_secret=secret,
            auth_base_url=settings.if_auth_base_url,
        )
        async with IFLiveClient(
            tokens,
            organization_id=settings.if_organization_id,
            server_token_provider=server_tokens,
        ) as client:
            report = await sync_liveries(client, db, dry_run=dry_run)
    finally:
        await db.close()

    verb = "Would add" if dry_run else "Added"
    for row in report.added:
        logger.info("%s %s %s, %s (%s)", verb, row.icao, row.name, row.liveryname, row.ifliveryid)
    for livery_id, reason in report.skipped:
        logger.warning("Skipped %s: %s", livery_id, reason)
    logger.info("%s %d livery row(s), skipped %d", verb, len(report.added), len(report.skipped))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="report without writing")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(main(args.dry_run))
