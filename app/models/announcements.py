"""Discord announcements API response models."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.models.health import ResponseMeta


class AnnouncementAuthor(BaseModel):
    """Discord announcement author details."""

    name: str
    avatar: str | None = None
    role: str


class AnnouncementPost(BaseModel):
    """Normalized Discord announcement."""

    model_config = ConfigDict(populate_by_name=True)

    id: str
    feed: str
    channel_id: str = Field(alias="channelId")
    guild_id: str = Field(alias="guildId")
    title: str
    body: str
    author: AnnouncementAuthor
    images: list[str] = Field(default_factory=list)
    embeds: list[dict[str, Any]] = Field(default_factory=list)
    reactions: list[dict[str, Any]] = Field(default_factory=list)
    discord_url: str = Field(alias="discordUrl")
    pinned: bool
    published_at: datetime = Field(alias="publishedAt")
    edited_at: datetime | None = Field(default=None, alias="editedAt")


class AnnouncementsData(BaseModel):
    """Announcements feed response data."""

    feed: str
    posts: list[AnnouncementPost]


class AnnouncementsResponse(BaseModel):
    """Standard OryxGate response envelope."""

    success: bool = True
    data: AnnouncementsData
    meta: ResponseMeta
