"""End-to-end tests for the Discord announcements endpoint."""

from datetime import UTC, datetime
from typing import Any

import pytest

from app.core.cache import AsyncTTLCache


class FakeClock:
    """Deterministic monotonic clock for cache TTL and stale fallback tests."""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeAnnouncementsDatabase:
    """Small database substitute for endpoint tests."""

    def __init__(
        self,
        rows: list[dict[str, Any]],
        *,
        error: Exception | None = None,
    ) -> None:
        self.rows = rows
        self.error = error
        self.fetch_calls = 0
        self.calls: list[tuple[str, tuple[Any, ...] | None]] = []

    async def fetch_all(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> list[dict[str, Any]]:
        self.fetch_calls += 1
        self.calls.append((query, params))
        if self.error is not None:
            raise self.error
        return self.rows


@pytest.fixture
def announcement_rows() -> list[dict[str, Any]]:
    return [
        {
            "message_id": "123456789012345678",
            "feed": "announcements",
            "channel_id": "111111111111111111",
            "guild_id": "222222222222222222",
            "title": "Operations Update",
            "body": "The weekly operations schedule is available.",
            "author_name": "QRV Staff",
            "author_avatar": "https://example.com/avatar.png",
            "author_role": "Staff Announcement",
            "images_json": '["https://example.com/image.png"]',
            "embeds_json": "[]",
            "reactions_json": '[{"emoji":"👍","count":3}]',
            "discord_url": "https://discord.com/channels/1/2/3",
            "pinned": 1,
            "published_at": datetime(2026, 12, 9, 12, 0, tzinfo=UTC),
            "edited_at": None,
        }
    ]


@pytest.mark.anyio
async def test_announcements_requires_authentication(async_client: Any) -> None:
    response = await async_client.get("/api/v1/announcements")

    assert response.status_code == 401


@pytest.mark.anyio
@pytest.mark.parametrize(
    "params",
    [
        {"feed": "invalid"},
        {"limit": 0},
        {"limit": 101},
        {"pinned_only": "not-a-boolean"},
    ],
)
async def test_announcements_rejects_invalid_query_parameters(
    async_client: Any, params: dict[str, Any]
) -> None:
    response = await async_client.get(
        "/api/v1/announcements",
        params=params,
        headers={"Authorization": "Bearer gw_test_token_alpha"},
    )

    assert response.status_code == 422


@pytest.mark.anyio
async def test_announcements_returns_normalized_posts(
    test_app: Any, async_client: Any, announcement_rows: list[dict[str, Any]]
) -> None:
    database = FakeAnnouncementsDatabase(announcement_rows)
    test_app.state.db = database

    response = await async_client.get(
        "/api/v1/announcements",
        headers={"Authorization": "Bearer gw_test_token_alpha"},
    )

    assert response.status_code == 200
    body = response.json()

    assert body["success"] is True
    assert body["data"]["feed"] == "announcements"
    assert len(body["data"]["posts"]) == 1

    post = body["data"]["posts"][0]
    assert post["id"] == "123456789012345678"
    assert post["title"] == "Operations Update"
    assert post["author"]["name"] == "QRV Staff"
    assert post["author"]["role"] == "Staff Announcement"
    assert post["images"] == ["https://example.com/image.png"]
    assert post["pinned"] is True
    assert post["discordUrl"] == "https://discord.com/channels/1/2/3"


@pytest.mark.anyio
async def test_announcements_uses_cache(
    test_app: Any, async_client: Any, announcement_rows: list[dict[str, Any]]
) -> None:
    database = FakeAnnouncementsDatabase(announcement_rows)
    test_app.state.db = database

    headers = {"Authorization": "Bearer gw_test_token_alpha"}

    first = await async_client.get("/api/v1/announcements", headers=headers)
    second = await async_client.get("/api/v1/announcements", headers=headers)

    assert first.status_code == 200
    assert second.status_code == 200
    assert database.fetch_calls == 1
    assert first.json()["meta"]["cached"] is False
    assert second.json()["meta"]["cached"] is True


@pytest.mark.anyio
async def test_announcements_supports_route_news_feed_and_pinned_only(
    test_app: Any, async_client: Any, announcement_rows: list[dict[str, Any]]
) -> None:
    database = FakeAnnouncementsDatabase(announcement_rows)
    test_app.state.db = database

    response = await async_client.get(
        "/api/v1/announcements",
        params={"feed": "route_news", "limit": 10, "pinned_only": True},
        headers={"Authorization": "Bearer gw_test_token_alpha"},
    )

    assert response.status_code == 200
    assert response.json()["data"]["feed"] == "route_news"
    assert len(database.calls) == 1
    query, params = database.calls[0]
    assert "AND pinned = 1" in query
    assert "ORDER BY pinned DESC, published_at DESC LIMIT %s" in query
    assert params == ("route_news", 10)


@pytest.mark.anyio
async def test_announcements_returns_503_when_db_unavailable_without_cache(
    test_app: Any, async_client: Any
) -> None:
    database = FakeAnnouncementsDatabase([], error=RuntimeError("MySQL unreachable"))
    test_app.state.db = database

    response = await async_client.get(
        "/api/v1/announcements",
        headers={"Authorization": "Bearer gw_test_token_alpha"},
    )

    assert response.status_code == 503
    body = response.json()
    assert body["success"] is False
    assert body["error"]["code"] == "SERVICE_UNAVAILABLE"


@pytest.mark.anyio
async def test_announcements_serves_stale_cache_on_db_error(
    test_app: Any, async_client: Any, announcement_rows: list[dict[str, Any]]
) -> None:
    clock = FakeClock()
    test_app.state.announcements_cache = AsyncTTLCache(default_ttl=300, clock=clock)
    database = FakeAnnouncementsDatabase(announcement_rows)
    test_app.state.db = database
    headers = {"Authorization": "Bearer gw_test_token_alpha"}

    first = await async_client.get("/api/v1/announcements", headers=headers)
    assert first.status_code == 200
    assert first.json()["meta"]["cached"] is False

    # Expire cache and simulate transient database failure.
    clock.advance(301)
    database.error = RuntimeError("MySQL connection lost")

    stale = await async_client.get("/api/v1/announcements", headers=headers)
    assert stale.status_code == 200
    body = stale.json()
    assert body["success"] is True
    assert body["meta"]["cached"] is True
    assert body["meta"]["cache_age_seconds"] >= 301
    assert len(body["data"]["posts"]) == 1
    assert database.fetch_calls == 2


@pytest.mark.anyio
async def test_announcements_normalizes_naive_timestamps_and_malformed_json(
    test_app: Any, async_client: Any, announcement_rows: list[dict[str, Any]]
) -> None:
    row = dict(announcement_rows[0])
    row["published_at"] = datetime(2026, 12, 9, 12, 0)  # naive datetime from MySQL
    row["edited_at"] = datetime(2026, 12, 9, 13, 30)  # naive edited datetime
    row["images_json"] = "{not valid json"
    row["embeds_json"] = '{"unexpected": "object"}'
    test_app.state.db = FakeAnnouncementsDatabase([row])

    response = await async_client.get(
        "/api/v1/announcements",
        headers={"Authorization": "Bearer gw_test_token_alpha"},
    )

    assert response.status_code == 200
    post = response.json()["data"]["posts"][0]
    assert post["publishedAt"] == "2026-12-09T12:00:00Z"
    assert post["editedAt"] == "2026-12-09T13:30:00Z"
    assert post["images"] == []
    assert post["embeds"] == []
