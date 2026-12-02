"""Pydantic data models for crawled profile sections and outputs."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class OwnerRef(BaseModel):
    """Canonical owner reference resolved from a video, reel, or profile payload."""

    id: str
    name: str | None = None
    url: str | None = None


class PageInfo(BaseModel):
    """GraphQL Relay pagination cursor state with optional source provenance tags."""

    end_cursor: str | None = None
    has_next_page: bool = False
    friendly_name: str | None = None
    json_path: str | None = None
    connection_key: str | None = None


class MediaAsset(BaseModel):
    """Reference to an image or video asset associated with a profile or item."""

    id: str
    media_type: Literal["image", "video", "reel", "profile_photo", "cover_photo"]
    url: str | None = None
    local_path: str | None = None
    width: int | None = None
    height: int | None = None
    duration_ms: int | None = None
    accessibility_caption: str | None = None
    sha256: str | None = None
    size_bytes: int | None = None


class AboutSection(BaseModel):
    """Structured section extracted from the profile About tab or intro tiles."""

    id: str
    section_type: str | None = None
    title: str | None = None
    subtitle: str | None = None
    url: str | None = None
    values: list[str] = Field(default_factory=list)
    fields: list[dict[str, str | None]] = Field(default_factory=list)


class Profile(BaseModel):
    """Public Facebook profile metadata."""

    id: str
    name: str | None = None
    username: str | None = None
    url: str | None = None
    bio: str | None = None
    category: str | None = None
    follower_count: int | None = None
    follower_count_text: str | None = None
    friend_count: int | None = None
    friend_count_text: str | None = None
    profile_photo_url: str | None = None
    profile_photo_local_path: str | None = None
    profile_photo_sha256: str | None = None
    cover_photo_url: str | None = None
    cover_photo_local_path: str | None = None
    cover_photo_sha256: str | None = None
    about: list[AboutSection] = Field(default_factory=list)


class SharedPost(BaseModel):
    """Original post summary when a timeline Post is a reshare (attached_story)."""

    id: str
    author_name: str | None = None
    text: str | None = None
    url: str | None = None


class Post(BaseModel):
    """Timeline post item with text, media references, and engagement counts."""

    id: str
    node_id: str | None = None
    owner_id: str | None = None
    owner_name: str | None = None
    permalink: str | None = None
    text: str | None = None
    created_at: datetime | None = None
    image_urls: list[str] = Field(default_factory=list)
    video_urls: list[str] = Field(default_factory=list)
    media: list[MediaAsset] = Field(default_factory=list)
    media_local_paths: list[str] = Field(default_factory=list)
    media_sha256s: dict[str, str] = Field(default_factory=dict)
    reaction_count: int | None = None
    reaction_breakdown: dict[str, int] = Field(default_factory=dict)
    comment_count: int | None = None
    share_count: int | None = None
    shared_post: SharedPost | None = None


class Video(BaseModel):
    """Reel or video item with stream URLs, duration, and engagement metrics."""

    id: str
    post_id: str | None = None
    is_reel: bool = False
    owner_id: str | None = None
    owner_name: str | None = None
    owner_url: str | None = None
    permalink: str | None = None
    title: str | None = None
    text: str | None = None
    created_at: datetime | None = None
    progressive_url: str | None = None
    progressive_quality: str | None = None
    progressive_urls: list[str] = Field(default_factory=list)
    thumbnail_url: str | None = None
    local_path: str | None = None
    sha256: str | None = None
    thumbnail_local_path: str | None = None
    thumbnail_sha256: str | None = None
    quality_chosen: str | None = None
    media_missing_reason: str | None = None
    dash_video_url: str | None = None
    dash_audio_url: str | None = None
    duration_ms: int | None = None
    duration_seconds: float | None = None
    play_count_raw: str | None = None
    play_count_approx: int | None = None
    view_count: int | None = None
    view_count_text: str | None = None
    reaction_count: int | None = None
    comment_count: int | None = None
    share_count: int | None = None
    share_count_text: str | None = None
    counts_missing_reason: str | None = None


class Photo(BaseModel):
    """Profile photo item from Photos grid or tile sections."""

    id: str
    owner_id: str | None = None
    permalink: str | None = None
    image_url: str | None = None
    thumbnail_url: str | None = None
    local_path: str | None = None
    sha256: str | None = None
    width: int | None = None
    height: int | None = None
    accessibility_caption: str | None = None
    created_at: datetime | None = None


class CrawlSummary(BaseModel):
    """Execution summary and coverage counters for a crawled profile."""

    profile_id: str
    profile_url: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    posts_count: int = 0
    videos_count: int = 0
    reels_count: int = 0
    photos_count: int = 0
    media_downloaded: int = 0
    media_failed: int = 0
    sections_completed: list[str] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
