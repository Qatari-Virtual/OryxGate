"""Discord announcements API endpoint."""

import json
import logging
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.config import Settings, get_settings
from app.core.cache import AsyncTTLCache
from app.core.exceptions import current_iso_timestamp, get_request_id
from app.core.security import CallerContext, require_scope
from app.models.announcements import (
    AnnouncementAuthor,
    AnnouncementPost,
    AnnouncementsData,
    AnnouncementsResponse,
)
from app.models.health import ResponseMeta
from app.upstream.database import DatabaseManager

logger = logging.getLogger("oryxgate.api.announcements")

router = APIRouter(tags=["Announcements"])

CACHE_TTL_SECONDS = 300


def _json_list(value: object) -> list[Any]:
    """Decode a JSON array from a database value."""
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
            return decoded if isinstance(decoded, list) else []
        except (json.JSONDecodeError, TypeError):
            return []
    return []


def _as_utc(value: datetime | None) -> datetime | None:
    """Ensure database timestamps are represented as UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _required_utc(value: datetime) -> datetime:
    """Normalize a required database timestamp to UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _normalize_post(row: dict[str, Any]) -> AnnouncementPost:
    """Convert a database row into the public API response shape."""
    return AnnouncementPost(
        id=str(row["message_id"]),
        feed=str(row["feed"]),
        channelId=str(row["channel_id"]),
        guildId=str(row["guild_id"]),
        title=str(row["title"]),
        body=str(row["body"]),
        author=AnnouncementAuthor(
            name=str(row["author_name"]),
            avatar=row.get("author_avatar"),
            role=str(row["author_role"]),
        ),
        images=_json_list(row.get("images_json")),
        embeds=_json_list(row.get("embeds_json")),
        reactions=_json_list(row.get("reactions_json")),
        discordUrl=str(row["discord_url"]),
        pinned=bool(row["pinned"]),
        publishedAt=_required_utc(row["published_at"]),
        editedAt=_as_utc(row.get("edited_at")),
    )


@router.get(
    "/announcements",
    response_model=AnnouncementsResponse,
    summary="Get Discord announcements",
    description="Return cached Discord announcements or route news (requires read scope).",
)
async def get_announcements(
    request: Request,
    _caller: Annotated[CallerContext, Depends(require_scope("read"))],
    settings: Annotated[Settings, Depends(get_settings)],
    feed: Literal["announcements", "route_news"] = Query("announcements"),
    limit: int = Query(25, ge=1, le=100),
    pinned_only: bool = Query(False),
) -> AnnouncementsResponse:
    """Return normalized announcements from the shared MySQL table."""
    database = getattr(request.app.state, "db_manager", None)
    if database is None:
        database = DatabaseManager(settings=settings)
        request.app.state.db_manager = database

    cache = getattr(request.app.state, "cache", None)
    if not isinstance(cache, AsyncTTLCache):
        cache = AsyncTTLCache(default_ttl=CACHE_TTL_SECONDS)
        request.app.state.cache = cache

    cache_key = f"discord-announcements:{feed}:{limit}:{pinned_only}"

    async def fetch_posts() -> list[AnnouncementPost]:
        query = """
            SELECT
                message_id, feed, channel_id, guild_id, title, body,
                author_name, author_avatar, author_role, images_json,
                embeds_json, reactions_json, discord_url, pinned,
                published_at, edited_at
            FROM discord_announcements
            WHERE feed = %s
        """
        params: list[object] = [feed]

        if pinned_only:
            query += " AND pinned = 1"

        query += " ORDER BY pinned DESC, published_at DESC LIMIT %s"
        params.append(limit)

        rows = await database.fetch_all(query, tuple(params))
        return [_normalize_post(row) for row in rows]

    try:
        result = await cache.get_or_fetch(
            cache_key,
            fetch_posts,
            ttl=CACHE_TTL_SECONDS,
            allow_stale_on_error=True,
        )
    except Exception as exc:
        logger.exception("Unable to retrieve Discord announcements")
        raise HTTPException(
            status_code=503,
            detail="Announcements are temporarily unavailable.",
        ) from exc

    return AnnouncementsResponse(
        success=True,
        data=AnnouncementsData(feed=feed, posts=result.value),
        meta=ResponseMeta(
            timestamp=current_iso_timestamp(),
            request_id=get_request_id(request),
            cached=result.status in ("hit", "stale"),
            cache_age_seconds=result.age_seconds,
        ),
    )
