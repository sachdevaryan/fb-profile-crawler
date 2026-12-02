"""Cookie-free streaming async media downloader with atomic renames and SQLite tracking."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import shutil
import subprocess
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_exponential

from crawler.checkpoint import CheckpointStore
from crawler.config import BackoffConfig, CrawlerConfig
from crawler.models import MediaAsset, Photo, Post, Profile, Video

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9_.-]+")


class TransientMediaError(RuntimeError):
    """Retryable HTTP / network / truncation failure during media download."""


class ExpiredMediaError(RuntimeError):
    """Non-retryable signed URL expiration (HTTP 403 / 410)."""


class PermanentMediaError(RuntimeError):
    """Non-retryable content-type or HTTP 4xx error (excluding 403/410/429)."""


@dataclass(frozen=True)
class DownloadTask:
    """Single media asset download descriptor."""

    profile_id: str
    item_id: str
    section_name: str
    media_type: str
    media_kind: Literal["image", "video"]
    url: str
    dest_path: Path
    quality: str | None = None


@dataclass(frozen=True)
class DownloadResult:
    """Outcome for one downloaded (or skipped/failed) media asset."""

    url: str
    status: Literal["done", "failed", "expired", "skipped"]
    local_path: str | None = None
    sha256: str | None = None
    bytes_written: int = 0
    error: str | None = None
    reused: bool = False


def _sanitize_id(raw: str) -> str:
    return _SAFE_ID_RE.sub("_", raw).strip("_.") or "asset"


def _guess_extension(url: str, *, media_kind: Literal["image", "video"], content_type: str | None = None) -> str:
    if content_type:
        ct = content_type.split(";", 1)[0].strip().lower()
        if ct == "video/mp4":
            return "mp4"
        if ct == "video/webm":
            return "webm"
        if ct in ("image/jpeg", "image/jpg"):
            return "jpg"
        if ct == "image/png":
            return "png"
        if ct == "image/webp":
            return "webp"
    path = urlparse(url).path.lower()
    for ext in ("mp4", "webm", "jpg", "jpeg", "png", "webp"):
        if path.endswith(f".{ext}"):
            return "jpg" if ext == "jpeg" else ext
    return "mp4" if media_kind == "video" else "jpg"


def _is_valid_content_type(content_type: str | None, expected_kind: Literal["image", "video"]) -> bool:
    if not content_type:
        return True
    ct = content_type.split(";", 1)[0].strip().lower()
    if ct in ("text/html", "application/json", "text/plain", "application/xhtml+xml"):
        return False
    if ct == "application/octet-stream" or ct == "binary/octet-stream":
        return True
    if expected_kind == "image":
        return ct.startswith("image/")
    return ct.startswith("video/") or ct.startswith("audio/") or ct == "application/mp4"


def _relative_local_path(dest_path: Path, profile_dir: Path) -> str:
    try:
        return dest_path.relative_to(profile_dir).as_posix()
    except ValueError:
        return dest_path.as_posix()


class MediaDownloader:
    """Cookie-free async httpx media downloader backed by SQLite checkpoints."""

    def __init__(
        self,
        checkpoint: CheckpointStore,
        *,
        concurrency: int = 3,
        throttle_seconds: float = 0.2,
        timeout_seconds: float = 30.0,
        backoff: BackoffConfig | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self.checkpoint = checkpoint
        self.concurrency = max(1, min(3, int(concurrency)))
        self.throttle_seconds = max(0.0, float(throttle_seconds))
        self.timeout_seconds = max(1.0, float(timeout_seconds))
        self.backoff = backoff or BackoffConfig()
        self._transport = transport
        self._sleep = sleep_fn
        self._user_agent = user_agent
        self._semaphore = asyncio.Semaphore(self.concurrency)
        self._throttle_lock = asyncio.Lock()
        self._last_request_at = 0.0
        self._client: httpx.AsyncClient | None = None

    @classmethod
    def from_config(
        cls,
        checkpoint: CheckpointStore,
        config: CrawlerConfig,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> MediaDownloader:
        return cls(
            checkpoint=checkpoint,
            concurrency=config.limits.media_concurrency,
            backoff=config.backoff,
            transport=transport,
            sleep_fn=sleep_fn,
        )

    async def __aenter__(self) -> MediaDownloader:
        self._ensure_client()
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.aclose()

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                headers={
                    "User-Agent": self._user_agent,
                    "Accept": "*/*",
                },
                cookies=httpx.Cookies(),
                timeout=httpx.Timeout(self.timeout_seconds, connect=min(10.0, self.timeout_seconds)),
                follow_redirects=True,
                transport=self._transport,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _throttle(self) -> None:
        if self.throttle_seconds <= 0:
            return
        async with self._throttle_lock:
            now = time.monotonic()
            wait_for = self.throttle_seconds - (now - self._last_request_at)
            if wait_for > 0:
                await self._sleep(wait_for)
            self._last_request_at = time.monotonic()

    def _cleanup_part(self, part_path: Path) -> None:
        try:
            if part_path.exists():
                part_path.unlink()
        except OSError:
            pass

    async def download_task(
        self,
        task: DownloadTask,
        *,
        profile_dir: Path,
        force_retry: bool = False,
    ) -> DownloadResult:
        """Download one DownloadTask with resume, retry, streaming .part validation, and atomic rename."""
        existing = self.checkpoint.get_media_record(task.profile_id, task.url)
        if (
            existing is not None
            and existing.get("status") == "done"
            and task.dest_path.exists()
            and task.dest_path.stat().st_size > 0
        ):
            return DownloadResult(
                url=task.url,
                status="done",
                local_path=existing.get("local_path") or _relative_local_path(task.dest_path, profile_dir),
                sha256=existing.get("sha256"),
                bytes_written=int(existing.get("bytes_written") or task.dest_path.stat().st_size),
                reused=True,
            )

        if existing is not None and existing.get("status") == "expired" and not force_retry:
            return DownloadResult(
                url=task.url,
                status="expired",
                error=existing.get("last_error") or "Signed URL previously expired",
            )

        task.dest_path.parent.mkdir(parents=True, exist_ok=True)
        part_path = task.dest_path.with_name(task.dest_path.name + ".part")
        self.checkpoint.record_media(
            task.profile_id,
            task.url,
            "pending",
            item_id=task.item_id,
            media_type=task.media_type,
            section_name=task.section_name,
            increment_attempts=False,
        )

        async with self._semaphore:
            client = self._ensure_client()
            try:
                async for attempt in AsyncRetrying(
                    retry=retry_if_exception_type((TransientMediaError, httpx.TimeoutException, httpx.NetworkError)),
                    wait=wait_exponential(
                        multiplier=self.backoff.initial_seconds,
                        max=self.backoff.max_seconds,
                    ),
                    stop=stop_after_attempt(self.backoff.max_attempts),
                    sleep=self._sleep,
                    reraise=True,
                ):
                    with attempt:
                        await self._throttle()
                        # Never carry cookies across requests
                        client.cookies.clear()
                        bytes_written, digest = await self._stream_once(client, task, part_path)
                        part_path.replace(task.dest_path)
                        rel_path = _relative_local_path(task.dest_path, profile_dir)
                        self.checkpoint.record_media(
                            task.profile_id,
                            task.url,
                            "done",
                            item_id=task.item_id,
                            media_type=task.media_type,
                            local_path=rel_path,
                            bytes_written=bytes_written,
                            sha256=digest,
                            section_name=task.section_name,
                            error=None,
                            increment_attempts=True,
                        )
                        return DownloadResult(
                            url=task.url,
                            status="done",
                            local_path=rel_path,
                            sha256=digest,
                            bytes_written=bytes_written,
                        )
            except ExpiredMediaError as exc:
                self._cleanup_part(part_path)
                self.checkpoint.record_media(
                    task.profile_id,
                    task.url,
                    "expired",
                    item_id=task.item_id,
                    media_type=task.media_type,
                    section_name=task.section_name,
                    error=str(exc),
                    increment_attempts=True,
                )
                return DownloadResult(url=task.url, status="expired", error=str(exc))
            except (PermanentMediaError, TransientMediaError, httpx.HTTPError, OSError) as exc:
                self._cleanup_part(part_path)
                self.checkpoint.record_media(
                    task.profile_id,
                    task.url,
                    "failed",
                    item_id=task.item_id,
                    media_type=task.media_type,
                    section_name=task.section_name,
                    error=str(exc),
                    increment_attempts=True,
                )
                return DownloadResult(url=task.url, status="failed", error=str(exc))

        # Defensive fallback (re-raise above guarantees exit via return/except)
        return DownloadResult(url=task.url, status="failed", error="Unknown failure")

    async def _stream_once(
        self,
        client: httpx.AsyncClient,
        task: DownloadTask,
        part_path: Path,
    ) -> tuple[int, str]:
        self._cleanup_part(part_path)
        async with client.stream("GET", task.url) as resp:
            status = resp.status_code
            if status in (403, 410):
                raise ExpiredMediaError(f"HTTP {status} expired signed URL")
            if status == 429 or status >= 500:
                raise TransientMediaError(f"HTTP {status} transient error")
            if status >= 400:
                raise PermanentMediaError(f"HTTP {status} client error")

            content_type = resp.headers.get("content-type")
            if not _is_valid_content_type(content_type, task.media_kind):
                raise PermanentMediaError(f"Unexpected content-type {content_type!r} for {task.media_kind}")

            expected_len: int | None = None
            raw_len = resp.headers.get("content-length")
            if raw_len and raw_len.strip().isdigit():
                expected_len = int(raw_len.strip())

            hasher = hashlib.sha256()
            written = 0
            try:
                with part_path.open("wb") as fh:
                    async for chunk in resp.aiter_bytes(65536):
                        if not chunk:
                            continue
                        fh.write(chunk)
                        hasher.update(chunk)
                        written += len(chunk)
                    fh.flush()
            except (httpx.HTTPError, OSError) as exc:
                self._cleanup_part(part_path)
                raise TransientMediaError(f"Stream interrupted after {written} bytes: {exc}") from exc

        if written <= 0:
            self._cleanup_part(part_path)
            raise TransientMediaError("Zero-byte response body")
        if expected_len is not None and expected_len > 0 and written != expected_len:
            self._cleanup_part(part_path)
            raise TransientMediaError(f"Truncated download: {written}/{expected_len} bytes")

        return written, hasher.hexdigest()

    async def download_many(
        self,
        tasks: Sequence[DownloadTask],
        *,
        profile_dir: Path,
        force_retry: bool = False,
    ) -> list[DownloadResult]:
        if not tasks:
            return []
        return list(
            await asyncio.gather(
                *(self.download_task(t, profile_dir=profile_dir, force_retry=force_retry) for t in tasks)
            )
        )


def _merge_dash_with_ffmpeg(video_part: Path, audio_part: Path, dest_mp4: Path) -> bool:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False
    tmp_out = dest_mp4.with_name(dest_mp4.name + ".mux.part")
    try:
        proc = subprocess.run(
            [
                ffmpeg,
                "-y",
                "-i",
                str(video_part),
                "-i",
                str(audio_part),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(tmp_out),
            ],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0 and tmp_out.exists() and tmp_out.stat().st_size > 0:
            tmp_out.replace(dest_mp4)
            return True
    except OSError:
        pass
    finally:
        for leftover in (tmp_out, video_part, audio_part):
            try:
                if leftover.exists():
                    leftover.unlink()
            except OSError:
                pass
    return False


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            buf = fh.read(65536)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


async def download_profile_media(
    profile: Profile,
    *,
    profile_dir: Path,
    downloader: MediaDownloader,
    force_retry: bool = False,
) -> Profile:
    """Download profile and cover photos into media/profile/ and link local_path + sha256."""
    media_root = profile_dir / "media" / "profile"
    safe_pid = _sanitize_id(profile.id)
    tasks: list[tuple[str, DownloadTask]] = []
    if profile.profile_photo_url:
        ext = _guess_extension(profile.profile_photo_url, media_kind="image")
        tasks.append(
            (
                "profile_photo",
                DownloadTask(
                    profile_id=profile.id,
                    item_id=profile.id,
                    section_name="header",
                    media_type="profile_photo",
                    media_kind="image",
                    url=profile.profile_photo_url,
                    dest_path=media_root / f"{safe_pid}_profile.{ext}",
                ),
            )
        )
    if profile.cover_photo_url:
        ext = _guess_extension(profile.cover_photo_url, media_kind="image")
        tasks.append(
            (
                "cover_photo",
                DownloadTask(
                    profile_id=profile.id,
                    item_id=profile.id,
                    section_name="header",
                    media_type="cover_photo",
                    media_kind="image",
                    url=profile.cover_photo_url,
                    dest_path=media_root / f"{safe_pid}_cover.{ext}",
                ),
            )
        )
    if not tasks:
        return profile

    results = await downloader.download_many([t for _, t in tasks], profile_dir=profile_dir, force_retry=force_retry)
    updates: dict[str, Any] = {}
    for (kind, _), res in zip(tasks, results):
        if res.status == "done" and res.local_path:
            updates[f"{kind}_local_path"] = res.local_path
            if res.sha256:
                updates[f"{kind}_sha256"] = res.sha256
    return profile.model_copy(update=updates) if updates else profile


async def download_posts_media(
    posts: Sequence[Post],
    *,
    profile_id: str,
    profile_dir: Path,
    downloader: MediaDownloader,
    force_retry: bool = False,
) -> list[Post]:
    """Download post images & videos into media/posts/ and link local_path + sha256 onto each Post."""
    media_root = profile_dir / "media" / "posts"
    tasks: list[tuple[int, str, str | None, DownloadTask]] = []

    for idx, post in enumerate(posts):
        safe_post_id = _sanitize_id(post.id)
        seen_urls: set[str] = set()
        for asset in post.media:
            if not asset.url or asset.url in seen_urls:
                continue
            seen_urls.add(asset.url)
            mk: Literal["image", "video"] = "video" if asset.media_type in ("video", "reel") else "image"
            ext = _guess_extension(asset.url, media_kind=mk)
            fname = f"{_sanitize_id(asset.id)}.{ext}"
            tasks.append(
                (
                    idx,
                    asset.id,
                    asset.url,
                    DownloadTask(
                        profile_id=profile_id,
                        item_id=post.id,
                        section_name="posts",
                        media_type=asset.media_type,
                        media_kind=mk,
                        url=asset.url,
                        dest_path=media_root / fname,
                    ),
                )
            )
        for img_i, img_url in enumerate(post.image_urls):
            if img_url in seen_urls:
                continue
            seen_urls.add(img_url)
            ext = _guess_extension(img_url, media_kind="image")
            tasks.append(
                (
                    idx,
                    f"{safe_post_id}_img_{img_i}",
                    img_url,
                    DownloadTask(
                        profile_id=profile_id,
                        item_id=post.id,
                        section_name="posts",
                        media_type="image",
                        media_kind="image",
                        url=img_url,
                        dest_path=media_root / f"{safe_post_id}_img_{img_i}.{ext}",
                    ),
                )
            )
        for vid_i, vid_url in enumerate(post.video_urls):
            if vid_url in seen_urls:
                continue
            seen_urls.add(vid_url)
            ext = _guess_extension(vid_url, media_kind="video")
            tasks.append(
                (
                    idx,
                    f"{safe_post_id}_vid_{vid_i}",
                    vid_url,
                    DownloadTask(
                        profile_id=profile_id,
                        item_id=post.id,
                        section_name="posts",
                        media_type="video",
                        media_kind="video",
                        url=vid_url,
                        dest_path=media_root / f"{safe_post_id}_vid_{vid_i}.{ext}",
                    ),
                )
            )

    if not tasks:
        return list(posts)

    results = await downloader.download_many([t for _, _, _, t in tasks], profile_dir=profile_dir, force_retry=force_retry)
    by_post_idx: dict[int, dict[str, DownloadResult]] = {}
    for (pidx, _, url, _), res in zip(tasks, results):
        if url:
            by_post_idx.setdefault(pidx, {})[url] = res

    updated_posts: list[Post] = []
    for idx, post in enumerate(posts):
        res_map = by_post_idx.get(idx)
        if not res_map:
            updated_posts.append(post)
            continue
        new_assets: list[MediaAsset] = []
        local_paths = list(post.media_local_paths)
        sha_map = dict(post.media_sha256s)
        for asset in post.media:
            r = res_map.get(asset.url or "")
            if r and r.status == "done" and r.local_path:
                new_assets.append(
                    asset.model_copy(
                        update={
                            "local_path": r.local_path,
                            "sha256": r.sha256,
                            "size_bytes": r.bytes_written,
                        }
                    )
                )
                if r.local_path not in local_paths:
                    local_paths.append(r.local_path)
                if r.sha256:
                    sha_map[r.local_path] = r.sha256
            else:
                new_assets.append(asset)
        for url in (*post.image_urls, *post.video_urls):
            r = res_map.get(url)
            if r and r.status == "done" and r.local_path:
                if r.local_path not in local_paths:
                    local_paths.append(r.local_path)
                if r.sha256:
                    sha_map[r.local_path] = r.sha256
        if res_map and all(r.status == "done" for r in res_map.values()):
            downloader.checkpoint.clear_expired_for_item(profile_id, post.id)
        updated_posts.append(
            post.model_copy(
                update={
                    "media": new_assets,
                    "media_local_paths": local_paths,
                    "media_sha256s": sha_map,
                }
            )
        )
    return updated_posts


async def download_videos_media(
    videos: Sequence[Video],
    *,
    profile_id: str,
    profile_dir: Path,
    section_name: str,
    downloader: MediaDownloader,
    force_retry: bool = False,
) -> list[Video]:
    """Download reel/video streams + thumbnails and link local_path, sha256, and quality_chosen."""
    subdir = "reels" if section_name == "reels" else "videos"
    media_root = profile_dir / "media" / subdir
    tasks: list[tuple[int, str, DownloadTask]] = []

    for idx, video in enumerate(videos):
        safe_vid = _sanitize_id(video.id)
        chosen_url = video.progressive_urls[0] if video.progressive_urls else video.progressive_url
        if chosen_url:
            ext = _guess_extension(chosen_url, media_kind="video")
            tasks.append(
                (
                    idx,
                    "video",
                    DownloadTask(
                        profile_id=profile_id,
                        item_id=video.id,
                        section_name=section_name,
                        media_type="reel" if video.is_reel else "video",
                        media_kind="video",
                        url=chosen_url,
                        dest_path=media_root / f"{safe_vid}.{ext}",
                        quality=video.quality_chosen or video.progressive_quality,
                    ),
                )
            )
        if video.thumbnail_url:
            thumb_ext = _guess_extension(video.thumbnail_url, media_kind="image")
            tasks.append(
                (
                    idx,
                    "thumb",
                    DownloadTask(
                        profile_id=profile_id,
                        item_id=video.id,
                        section_name=section_name,
                        media_type="thumbnail",
                        media_kind="image",
                        url=video.thumbnail_url,
                        dest_path=media_root / f"{safe_vid}_thumb.{thumb_ext}",
                    ),
                )
            )

    results = await downloader.download_many([t for _, _, t in tasks], profile_dir=profile_dir, force_retry=force_retry)
    video_results: dict[int, dict[str, DownloadResult]] = {}
    for (vidx, slot, _), res in zip(tasks, results):
        video_results.setdefault(vidx, {})[slot] = res

    updated_videos: list[Video] = []
    for idx, video in enumerate(videos):
        updates: dict[str, Any] = {}
        slots = video_results.get(idx, {})
        vres = slots.get("video")
        if vres and vres.status == "done" and vres.local_path:
            updates["local_path"] = vres.local_path
            updates["sha256"] = vres.sha256
            updates["quality_chosen"] = video.quality_chosen or video.progressive_quality
            updates["media_missing_reason"] = None
        elif vres and vres.status == "expired":
            updates["media_missing_reason"] = "expired_403_410"
        elif not video.progressive_url and not video.progressive_urls:
            # Optional DASH muxing if separate streams exist and ffmpeg is on PATH
            if video.dash_video_url and video.dash_audio_url and shutil.which("ffmpeg"):
                safe_vid = _sanitize_id(video.id)
                v_part = media_root / f"{safe_vid}.dash_v.part"
                a_part = media_root / f"{safe_vid}.dash_a.part"
                final_mp4 = media_root / f"{safe_vid}.mp4"
                dash_res = await downloader.download_many(
                    [
                        DownloadTask(profile_id, video.id, section_name, "dash_video", "video", video.dash_video_url, v_part),
                        DownloadTask(profile_id, video.id, section_name, "dash_audio", "video", video.dash_audio_url, a_part),
                    ],
                    profile_dir=profile_dir,
                    force_retry=force_retry,
                )
                if all(r.status == "done" for r in dash_res) and _merge_dash_with_ffmpeg(v_part, a_part, final_mp4):
                    updates["local_path"] = _relative_local_path(final_mp4, profile_dir)
                    updates["sha256"] = _file_sha256(final_mp4)
                    updates["quality_chosen"] = "DASH_MERGED"
                    updates["media_missing_reason"] = None
                else:
                    updates["media_missing_reason"] = "dash_only"
            elif video.media_missing_reason or video.dash_video_url or video.dash_audio_url:
                updates["media_missing_reason"] = "dash_only"

        tres = slots.get("thumb")
        if tres and tres.status == "done" and tres.local_path:
            updates["thumbnail_local_path"] = tres.local_path
            updates["thumbnail_sha256"] = tres.sha256

        updated_videos.append(video.model_copy(update=updates) if updates else video)
    return updated_videos


async def download_photos_media(
    photos: Sequence[Photo],
    *,
    profile_id: str,
    profile_dir: Path,
    downloader: MediaDownloader,
    force_retry: bool = False,
) -> list[Photo]:
    """Download Photo grid images into media/photos/ and link local_path + sha256."""
    media_root = profile_dir / "media" / "photos"
    tasks: list[tuple[int, DownloadTask]] = []
    for idx, photo in enumerate(photos):
        url = photo.image_url or photo.thumbnail_url
        if not url:
            continue
        ext = _guess_extension(url, media_kind="image")
        tasks.append(
            (
                idx,
                DownloadTask(
                    profile_id=profile_id,
                    item_id=photo.id,
                    section_name="photos",
                    media_type="photo",
                    media_kind="image",
                    url=url,
                    dest_path=media_root / f"{_sanitize_id(photo.id)}.{ext}",
                ),
            )
        )
    if not tasks:
        return list(photos)

    results = await downloader.download_many([t for _, t in tasks], profile_dir=profile_dir, force_retry=force_retry)
    by_idx = {pidx: res for (pidx, _), res in zip(tasks, results)}
    updated: list[Photo] = []
    for idx, photo in enumerate(photos):
        res = by_idx.get(idx)
        if res and res.status == "done" and res.local_path:
            updated.append(photo.model_copy(update={"local_path": res.local_path, "sha256": res.sha256}))
        else:
            updated.append(photo)
    return updated
