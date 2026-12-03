"""Generic humanized scroll engine with stall recovery, fast-forward resume, and JSONL output."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from crawler.blockdetect import CrawlBlocked, RecoveryAction, StallDetector, check_page_state
from crawler.checkpoint import CheckpointStore, merge_payload_dicts
from crawler.config import StallConfig
from crawler.humanize import Humanizer
from crawler.models import PageInfo
from crawler.session import CollectedBatch, ResponseCollector

logger = logging.getLogger(__name__)


class StopReason(str, Enum):
    """Terminal reason recorded when a section scroll run finishes or stops."""

    END_OF_FEED = "END_OF_FEED"
    CAP = "CAP"
    STALL_ABORT = "STALL_ABORT"
    BLOCK = "BLOCK"
    INTERRUPTED = "INTERRUPTED"


@dataclass(frozen=True)
class SectionResult:
    """Summary returned by ScrollEngine.run() for a single profile section."""

    section: str
    stop_reason: StopReason
    new_items: int = 0
    total_items: int = 0
    scrolls: int = 0
    skipped_done: bool = False
    last_cursor: str | None = None
    confirmation_path: str | None = None


_MEDIA_LINK_OVERWRITE_FIELDS = frozenset(
    {
        "local_path",
        "sha256",
        "thumbnail_local_path",
        "thumbnail_sha256",
        "quality_chosen",
        "media_missing_reason",
        "media_local_paths",
        "media_sha256s",
        "media",
    }
)
_URL_REFRESH_FIELDS = frozenset(
    {
        "progressive_url",
        "progressive_urls",
        "progressive_quality",
        "thumbnail_url",
        "dash_video_url",
        "dash_audio_url",
        "image_urls",
        "image_url",
        "video_urls",
        "media",
    }
)


class JsonlSectionWriter:
    """Append-only incremental JSONL writer with late-merge rewrite and final JSON materialization."""

    def __init__(self, jsonl_path: Path, final_json_path: Path) -> None:
        self.jsonl_path = jsonl_path
        self.final_json_path = final_json_path
        self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        self._records_by_id: dict[str, dict[str, Any]] = {}
        self._anon_records: list[dict[str, Any]] = []
        self._written_ids: set[str] = self._load_existing_ids()
        self._dirty_rewrite: bool = False
        self._fh = self.jsonl_path.open("a", encoding="utf-8")

    def _load_existing_ids(self) -> set[str]:
        ids: set[str] = set()
        if not self.jsonl_path.exists():
            return ids
        for raw_line in self.jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                item_id = obj.get("id")
                if item_id:
                    sid = str(item_id)
                    ids.add(sid)
                    self._records_by_id[sid] = obj
                else:
                    self._anon_records.append(obj)
        return ids

    def append(self, item: BaseModel) -> None:
        """Write one unseen Pydantic item as a JSONL line and flush immediately."""
        item_id = str(getattr(item, "id", ""))
        if item_id and item_id in self._written_ids:
            return
        serialized = item.model_dump_json()
        self._fh.write(serialized + "\n")
        self._fh.flush()
        if item_id:
            self._written_ids.add(item_id)
            self._records_by_id[item_id] = json.loads(serialized)

    def merge_item(
        self,
        item: BaseModel | dict[str, Any],
        *,
        overwrite_fields: frozenset[str] = frozenset(),
    ) -> bool:
        """Merge updated fields into an existing JSONL record by ID; schedules rewrite at section end."""
        incoming = json.loads(item.model_dump_json()) if isinstance(item, BaseModel) else dict(item)
        item_id = str(incoming.get("id") or "")
        if not item_id:
            return False
        existing = self._records_by_id.get(item_id)
        if existing is None:
            line = json.dumps(incoming, ensure_ascii=False, default=str)
            self._fh.write(line + "\n")
            self._fh.flush()
            self._written_ids.add(item_id)
            self._records_by_id[item_id] = incoming
            return True

        merged, changed = merge_payload_dicts(existing, incoming, overwrite_fields=overwrite_fields)
        if not changed:
            return False
        self._records_by_id[item_id] = merged
        self._dirty_rewrite = True
        return True

    def rewrite_jsonl(self) -> None:
        """Atomically rewrite the JSONL file from deduplicated in-memory records."""
        if not self._fh.closed:
            self._fh.flush()
            self._fh.close()
        all_items = [*self._records_by_id.values(), *self._anon_records]
        tmp_path = self.jsonl_path.with_suffix(".jsonl.tmp")
        with tmp_path.open("w", encoding="utf-8") as tmp_fh:
            for obj in all_items:
                tmp_fh.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
            tmp_fh.flush()
        tmp_path.replace(self.jsonl_path)
        self._dirty_rewrite = False
        self._fh = self.jsonl_path.open("a", encoding="utf-8")

    def flush(self) -> None:
        if not self._fh.closed:
            self._fh.flush()

    def close(self) -> None:
        if self._dirty_rewrite:
            self.rewrite_jsonl()
        if not self._fh.closed:
            self._fh.flush()
            self._fh.close()

    def finalize_json_array(self) -> int:
        """Rewrite JSONL if merged, close stream, and write deduplicated final JSON array file."""
        if self._dirty_rewrite:
            self.rewrite_jsonl()
        self.close()
        items_by_id: dict[str, dict[str, Any]] = {}
        anon_items: list[dict[str, Any]] = []
        if self.jsonl_path.exists():
            for raw_line in self.jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    item_id = obj.get("id")
                    if item_id:
                        items_by_id[str(item_id)] = obj
                    else:
                        anon_items.append(obj)

        all_items = [*items_by_id.values(), *anon_items]
        self.final_json_path.write_text(json.dumps(all_items, indent=2, ensure_ascii=False), encoding="utf-8")
        return len(all_items)


ExtractorFn = Callable[[list[CollectedBatch]], tuple[list[Any], PageInfo]]
SleepFn = Callable[[float], Awaitable[None]]


def is_page_info_scoped(pi: PageInfo, accepted_connections: tuple[str, ...] | None) -> bool:
    """Return True if PageInfo belongs to one of the section's accepted connections."""
    if not accepted_connections:
        return True
    if pi.connection_key is not None:
        return pi.connection_key in accepted_connections
    if pi.json_path:
        parts = [p for p in pi.json_path.split(".") if p and p != "page_info"]
        if parts and parts[-1] in accepted_connections:
            return True
    return False


def select_scoped_page_info(
    batches: Sequence[CollectedBatch],
    *,
    extra_pi: PageInfo | None = None,
    accepted_connections: tuple[str, ...] | None = None,
    profile_id: str = "",
    section_name: str = "",
) -> PageInfo | None:
    """Select the latest PageInfo belonging to accepted_connections and log accepted/ignored."""
    candidates: list[PageInfo] = []
    for batch in batches:
        batch_infos = list(getattr(batch, "page_infos", []) or [])
        if batch_infos:
            candidates.extend(batch_infos)
        else:
            candidates.append(batch.page_info)
    if extra_pi is not None:
        candidates.append(extra_pi)

    accepted: list[PageInfo] = []
    for pi in candidates:
        has_signal = (
            pi.end_cursor is not None
            or pi.has_next_page
            or pi.connection_key is not None
            or pi.json_path is not None
        )
        if not has_signal:
            continue
        if is_page_info_scoped(pi, accepted_connections):
            accepted.append(pi)
        else:
            logger.debug(
                "[%s:%s] Ignored PageInfo source=%s conn=%s path=%s has_next=%s",
                profile_id,
                section_name,
                pi.friendly_name or "unknown",
                pi.connection_key,
                pi.json_path,
                pi.has_next_page,
            )

    if not accepted:
        return None
    chosen = accepted[-1]
    logger.info(
        "[%s:%s] Accepted PageInfo source=%s conn=%s path=%s has_next=%s cursor=%s",
        profile_id,
        section_name,
        chosen.friendly_name or "unknown",
        chosen.connection_key,
        chosen.json_path,
        chosen.has_next_page,
        bool(chosen.end_cursor),
    )
    return chosen


class ScrollEngine:
    """Generic humanized scroll loop with StallDetector recovery and checkpoint resume."""

    def __init__(
        self,
        *,
        page: Any,
        collector: ResponseCollector,
        checkpoint: CheckpointStore,
        profile_id: str,
        section_name: str,
        item_type: str,
        section_url: str,
        extract_items: ExtractorFn,
        humanizer: Humanizer,
        stall_config: StallConfig | None = None,
        max_items: int | None = None,
        max_scrolls: int = 400,
        end_confirm_scrolls: int = 6,
        end_confirm_reload: str = "auto",
        end_confirm_reload_max_items: int = 200,
        accepted_connections: tuple[str, ...] | None = None,
        on_new_item: Callable[[BaseModel], None] | None = None,
        on_merge_item: Callable[..., Any] | None = None,
        on_batch_saved: Callable[[list[Any]], Awaitable[Sequence[Any] | None]] | None = None,
        repair_media_ids: set[str] | None = None,
        resume: bool = True,
        wait_timeout: float = 4.0,
        sleep_fn: SleepFn = asyncio.sleep,
        now_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.page = page
        self.collector = collector
        self.checkpoint = checkpoint
        self.profile_id = profile_id
        self.section_name = section_name
        self.item_type = item_type
        self.section_url = section_url
        self.extract_items = extract_items
        self.humanizer = humanizer
        self.stall_config = stall_config or StallConfig()
        self.max_items = max_items
        self.max_scrolls = max_scrolls
        self.end_confirm_scrolls = max(1, end_confirm_scrolls)
        self.end_confirm_reload = end_confirm_reload
        self.end_confirm_reload_max_items = end_confirm_reload_max_items
        self.accepted_connections = accepted_connections
        self.on_new_item = on_new_item
        self.on_merge_item = on_merge_item
        self.on_batch_saved = on_batch_saved
        self.repair_media_ids = set(repair_media_ids) if repair_media_ids else None
        self.resume = resume
        self.wait_timeout = wait_timeout
        self._sleep = sleep_fn
        self._now = now_fn

    def _select_confirm_path(self, total_items: int) -> str:
        mode = (self.end_confirm_reload or "auto").strip().lower()
        if mode == "always":
            return "reload_fast_forward"
        if mode == "never":
            return "scroll_jiggle"
        if total_items <= self.end_confirm_reload_max_items:
            return "reload_fast_forward"
        return "scroll_jiggle"

    async def run(self) -> SectionResult:
        """Execute the scroll loop until END_OF_FEED, CAP, STALL_ABORT, BLOCK, or INTERRUPTED."""
        resume_state = self.checkpoint.get_resume_state(self.profile_id, self.section_name)
        seen_ids = self.checkpoint.get_seen_ids(self.profile_id, self.item_type)

        if (
            self.resume
            and resume_state is not None
            and resume_state.status == "done"
            and resume_state.stop_reason == StopReason.END_OF_FEED.value
        ):
            logger.info("[%s:%s] Already marked done (END_OF_FEED); skipping", self.profile_id, self.section_name)
            return SectionResult(
                section=self.section_name,
                stop_reason=StopReason.END_OF_FEED,
                new_items=0,
                total_items=len(seen_ids),
                scrolls=0,
                skipped_done=True,
                last_cursor=resume_state.last_cursor,
            )

        last_cursor: str | None = resume_state.last_cursor if resume_state else None
        records_cache: dict[str, dict[str, Any]] = {
            str(rec["id"]): rec
            for rec in self.checkpoint.get_items(self.profile_id, self.item_type)
            if isinstance(rec, dict) and rec.get("id")
        }
        initial_known_seen = len(seen_ids)
        ff_passed_ids: set[str] = set()
        new_saved = 0
        scrolls = 0
        saw_end_flag = False
        end_confirm_count = 0
        stall_detector = StallDetector(self.stall_config, now_fn=self._now)
        pending_batch_items: list[Any] = []

        async def _flush_batch_downloads() -> None:
            if self.on_batch_saved is None or not pending_batch_items:
                pending_batch_items.clear()
                return
            to_download = list(pending_batch_items)
            pending_batch_items.clear()
            updated = await self.on_batch_saved(to_download)
            for upd in updated or ():
                uid = str(getattr(upd, "id", ""))
                if not uid:
                    continue
                upd_dict = json.loads(upd.model_dump_json()) if isinstance(upd, BaseModel) else dict(upd)
                if self.on_merge_item is not None:
                    self.on_merge_item(upd_dict, overwrite_fields=_MEDIA_LINK_OVERWRITE_FIELDS)
                self.checkpoint.merge_item(
                    self.profile_id,
                    self.item_type,
                    uid,
                    upd_dict,
                    overwrite_fields=_MEDIA_LINK_OVERWRITE_FIELDS,
                )
                records_cache[uid] = upd_dict

        def consume(
            batches: list[CollectedBatch],
            *,
            allow_retract_on_has_next: bool = True,
        ) -> tuple[int, int, PageInfo | None, bool]:
            nonlocal last_cursor, new_saved, saw_end_flag, end_confirm_count
            if not batches:
                return 0, 0, None, False

            items, page_info = self.extract_items(batches)
            batch_new = 0
            batch_merged = 0
            batch_skipped_seen = 0
            hit_cap = False

            for item in items:
                item_id = str(item.id)
                if item_id in seen_ids:
                    ff_passed_ids.add(item_id)
                    batch_skipped_seen += 1
                    incoming_dict = json.loads(item.model_dump_json()) if isinstance(item, BaseModel) else dict(item)
                    existing_dict = records_cache.get(item_id)
                    if existing_dict is None:
                        existing_dict = self.checkpoint.get_item(self.profile_id, self.item_type, item_id)
                    is_expired_repair = bool(self.repair_media_ids and item_id in self.repair_media_ids)
                    ov_fields = (
                        frozenset(
                            k for k in _URL_REFRESH_FIELDS if incoming_dict.get(k) not in (None, [], {}, "")
                        )
                        if is_expired_repair
                        else frozenset()
                    )
                    merged_dict, changed = merge_payload_dicts(existing_dict, incoming_dict, overwrite_fields=ov_fields)
                    if changed:
                        if self.on_merge_item is not None:
                            self.on_merge_item(merged_dict, overwrite_fields=ov_fields)
                        self.checkpoint.merge_item(
                            self.profile_id,
                            self.item_type,
                            item_id,
                            merged_dict,
                            overwrite_fields=ov_fields,
                        )
                        records_cache[item_id] = merged_dict
                        batch_merged += 1
                        logger.info("[%s:%s] Merged late fields into existing item id=%s", self.profile_id, self.section_name, item_id)
                    if is_expired_repair:
                        pending_batch_items.append(type(item).model_validate(merged_dict) if isinstance(item, BaseModel) else item)
                    elif changed and self.on_batch_saved is not None:
                        needs_video = bool(
                            (merged_dict.get("progressive_url") or merged_dict.get("progressive_urls"))
                            and not merged_dict.get("local_path")
                        )
                        needs_photo = bool(merged_dict.get("image_url") and not merged_dict.get("local_path"))
                        if needs_video or needs_photo:
                            pending_batch_items.append(
                                type(item).model_validate(merged_dict) if isinstance(item, BaseModel) else merged_dict
                            )
                    continue
                if self.max_items is not None and len(seen_ids) >= self.max_items:
                    hit_cap = True
                    break
                if self.on_new_item is not None:
                    self.on_new_item(item)
                inserted = self.checkpoint.upsert_item(self.profile_id, self.item_type, item_id, item)
                seen_ids.add(item_id)
                records_cache[item_id] = (
                    json.loads(item.model_dump_json()) if isinstance(item, BaseModel) else dict(item)
                )
                if inserted:
                    new_saved += 1
                    batch_new += 1
                    if self.repair_media_ids is None or item_id in self.repair_media_ids:
                        pending_batch_items.append(item)
                if self.max_items is not None and len(seen_ids) >= self.max_items:
                    hit_cap = True
                    break

            if saw_end_flag and (batch_new > 0 or batch_merged > 0):
                if batch_new > 0:
                    logger.warning(
                        "[%s:%s] end signal retracted (new_items=%d after end signal)",
                        self.profile_id,
                        self.section_name,
                        batch_new,
                    )
                    saw_end_flag = False
                end_confirm_count = 0
                stall_detector.reset()

            scoped_pi = select_scoped_page_info(
                batches,
                extra_pi=page_info,
                accepted_connections=self.accepted_connections,
                profile_id=self.profile_id,
                section_name=self.section_name,
            )
            if scoped_pi is not None:
                if scoped_pi.end_cursor:
                    last_cursor = scoped_pi.end_cursor
                    self.checkpoint.save_cursor(self.profile_id, self.section_name, last_cursor)

                if scoped_pi.has_next_page:
                    if allow_retract_on_has_next:
                        if saw_end_flag:
                            logger.warning(
                                "[%s:%s] end signal retracted (scoped has_next_page=True)",
                                self.profile_id,
                                self.section_name,
                            )
                            stall_detector.reset()
                        saw_end_flag = False
                        end_confirm_count = 0
                elif items or scoped_pi.end_cursor is not None or scoped_pi.connection_key is not None:
                    saw_end_flag = True
                    end_confirm_count = 0

            return batch_new, batch_skipped_seen + batch_merged, scoped_pi, hit_cap

        def _cap_result() -> SectionResult:
            self.checkpoint.save_cursor(
                self.profile_id,
                self.section_name,
                last_cursor,
                status="capped",
                stop_reason=StopReason.CAP.value,
            )
            return SectionResult(
                section=self.section_name,
                stop_reason=StopReason.CAP,
                new_items=new_saved,
                total_items=len(seen_ids),
                scrolls=scrolls,
                last_cursor=last_cursor,
            )

        try:
            # Consume initial landing batches before scrolling
            initial_batches = self.collector.drain()
            init_new, _, init_pi, init_cap = consume(initial_batches)
            await _flush_batch_downloads()
            if init_new > 0 or initial_batches:
                stall_detector.record_progress(new_items=init_new, new_responses=len(initial_batches))

            await self._check_block(last_cursor)

            if init_cap or (self.max_items is not None and len(seen_ids) >= self.max_items):
                return _cap_result()

            while scrolls < self.max_scrolls:
                scrolls += 1
                resp_before = getattr(self.collector, "responses_seen", 0)
                await self.humanizer.human_scroll(self.page)

                batches = await self.collector.wait_for_new(timeout=self.wait_timeout)
                batches.extend(self.collector.drain())
                batch_new, batch_skipped_seen, page_info, hit_cap = consume(batches)
                await _flush_batch_downloads()
                resp_delta = max(0, getattr(self.collector, "responses_seen", 0) - resp_before)

                await self._check_block(last_cursor)

                if hit_cap:
                    logger.info(
                        "[%s:%s] scroll=%d new=%d total=%d cursor=%s has_next=%s stall_level=%d -> CAP",
                        self.profile_id,
                        self.section_name,
                        scrolls,
                        batch_new,
                        len(seen_ids),
                        bool(last_cursor),
                        page_info.has_next_page if page_info else None,
                        stall_detector._recovery_step,
                    )
                    return _cap_result()

                if batch_skipped_seen > 0:
                    logger.info(
                        "[%s:%s] Fast-forward: passed=%d/%d known seen items (scroll=%d, batch_skipped=%d)",
                        self.profile_id,
                        self.section_name,
                        len(ff_passed_ids),
                        initial_known_seen,
                        scrolls,
                        batch_skipped_seen,
                    )

                if saw_end_flag:
                    if batch_new > 0:
                        end_confirm_count = 0
                        stall_detector.record_progress(new_items=batch_new, new_responses=len(batches) + resp_delta)
                    else:
                        end_confirm_count += 1
                        logger.info(
                            "[%s:%s] scroll=%d new=0 total=%d cursor=%s has_next=False end_confirm=%d/%d",
                            self.profile_id,
                            self.section_name,
                            scrolls,
                            len(seen_ids),
                            bool(last_cursor),
                            end_confirm_count,
                            self.end_confirm_scrolls,
                        )
                        if end_confirm_count >= self.end_confirm_scrolls:
                            confirm_path = self._select_confirm_path(len(seen_ids))
                            logger.info(
                                "[%s:%s] Running END_OF_FEED confirmation path=%s (total_items=%d)",
                                self.profile_id,
                                self.section_name,
                                confirm_path,
                                len(seen_ids),
                            )
                            if confirm_path == "reload_fast_forward":
                                confirmed_eof, confirm_cap = await self._run_confirmation_pass(
                                    consume_fn=lambda b: consume(b, allow_retract_on_has_next=False),
                                    stall_detector=stall_detector,
                                    get_cursor=lambda: last_cursor,
                                    previous_scrolls=scrolls,
                                )
                            else:
                                confirmed_eof, confirm_cap = await self._run_jiggle_confirmation(
                                    consume_fn=lambda b: consume(b, allow_retract_on_has_next=False),
                                    stall_detector=stall_detector,
                                    get_cursor=lambda: last_cursor,
                                )
                            if confirm_cap:
                                return _cap_result()
                            if confirmed_eof:
                                self.checkpoint.mark_section_done(
                                    self.profile_id,
                                    self.section_name,
                                    stop_reason=StopReason.END_OF_FEED.value,
                                    last_cursor=last_cursor,
                                )
                                return SectionResult(
                                    section=self.section_name,
                                    stop_reason=StopReason.END_OF_FEED,
                                    new_items=new_saved,
                                    total_items=len(seen_ids),
                                    scrolls=scrolls,
                                    last_cursor=last_cursor,
                                    confirmation_path=confirm_path,
                                )
                        continue

                # Seen-item arrivals and collector responses count unconditionally as fast-forward progress
                progress_responses = len(batches) + batch_skipped_seen + resp_delta
                action = stall_detector.record_scroll(new_items=batch_new, new_responses=progress_responses)

                logger.info(
                    "[%s:%s] scroll=%d new=%d skipped_seen=%d total=%d cursor=%s has_next=%s stall_level=%d action=%s",
                    self.profile_id,
                    self.section_name,
                    scrolls,
                    batch_new,
                    batch_skipped_seen,
                    len(seen_ids),
                    bool(last_cursor),
                    page_info.has_next_page if page_info else None,
                    stall_detector._recovery_step,
                    action.value if action else "NONE",
                )

                if action is not None:
                    if action == RecoveryAction.ABORT:
                        self.checkpoint.save_cursor(
                            self.profile_id,
                            self.section_name,
                            last_cursor,
                            status="stalled",
                            stop_reason=StopReason.STALL_ABORT.value,
                        )
                        return SectionResult(
                            section=self.section_name,
                            stop_reason=StopReason.STALL_ABORT,
                            new_items=new_saved,
                            total_items=len(seen_ids),
                            scrolls=scrolls,
                            last_cursor=last_cursor,
                        )
                    await self._run_recovery_action(action)
                    if action in (RecoveryAction.RELOAD, RecoveryAction.RENAVIGATE):
                        extra = await self.collector.wait_for_new(timeout=self.wait_timeout)
                        extra.extend(self.collector.drain())
                        rec_new, rec_skipped, _, rec_cap = consume(extra)
                        if rec_new > 0 or rec_skipped > 0 or extra:
                            stall_detector.record_progress(
                                new_items=rec_new,
                                new_responses=len(extra) + rec_skipped,
                            )
                        await self._check_block(last_cursor)
                        if rec_cap:
                            return _cap_result()

            return _cap_result()

        except (KeyboardInterrupt, asyncio.CancelledError):
            self.checkpoint.save_cursor(
                self.profile_id,
                self.section_name,
                last_cursor,
                status="interrupted",
                stop_reason=StopReason.INTERRUPTED.value,
            )
            self.checkpoint.flush()
            raise

    async def _run_confirmation_pass(
        self,
        *,
        consume_fn: Callable[[list[CollectedBatch]], tuple[int, int, PageInfo | None, bool]],
        stall_detector: StallDetector,
        get_cursor: Callable[[], str | None],
        previous_scrolls: int,
    ) -> tuple[bool, bool]:
        """Reload, fast-forward through seen items, and return (confirmed_eof, hit_cap)."""
        logger.info("[%s:%s] Starting END_OF_FEED confirmation pass (reload + fast-forward)", self.profile_id, self.section_name)
        self.collector.drain()
        await self.page.reload(wait_until="domcontentloaded")

        reload_batches = await self.collector.wait_for_new(timeout=self.wait_timeout)
        reload_batches.extend(self.collector.drain())
        c_new, c_skipped, c_pi, c_cap = consume_fn(reload_batches)
        await self._check_block(get_cursor())

        if c_cap:
            return False, True
        if c_new > 0:
            stall_detector.record_progress(new_items=c_new, new_responses=len(reload_batches))
            return False, False

        saw_scoped_end = bool(c_pi is not None and not c_pi.has_next_page)
        empty_scrolls = 0
        ff_limit = max(previous_scrolls + 2, self.end_confirm_scrolls + 2)

        for ff_step in range(1, ff_limit + 1):
            await self.humanizer.human_scroll(self.page)
            ff_batches = await self.collector.wait_for_new(timeout=self.wait_timeout)
            ff_batches.extend(self.collector.drain())
            f_new, f_skipped, f_pi, f_cap = consume_fn(ff_batches)
            await self._check_block(get_cursor())

            if f_cap:
                return False, True
            if f_new > 0:
                stall_detector.record_progress(new_items=f_new, new_responses=len(ff_batches))
                return False, False

            if f_skipped > 0:
                logger.info(
                    "[%s:%s] Confirmation fast-forward step %d/%d: skipped=%d seen items",
                    self.profile_id,
                    self.section_name,
                    ff_step,
                    ff_limit,
                    f_skipped,
                )

            if f_pi is not None and not f_pi.has_next_page:
                return True, False
            if f_skipped > 0 or ff_batches:
                empty_scrolls = 0
            else:
                empty_scrolls += 1

            if (saw_scoped_end and empty_scrolls >= 1) or empty_scrolls >= 2:
                return True, False

        return True, False

    async def _run_jiggle_confirmation(
        self,
        *,
        consume_fn: Callable[[list[CollectedBatch]], tuple[int, int, PageInfo | None, bool]],
        stall_detector: StallDetector,
        get_cursor: Callable[[], str | None],
    ) -> tuple[bool, bool]:
        """Confirm end-of-feed on large sections via one scroll-up-and-back jiggle."""
        logger.info("[%s:%s] Starting END_OF_FEED confirmation (scroll_jiggle)", self.profile_id, self.section_name)
        self.collector.drain()
        await self._run_recovery_action(RecoveryAction.SCROLL_JIGGLE)
        j_batches = await self.collector.wait_for_new(timeout=self.wait_timeout)
        j_batches.extend(self.collector.drain())
        j_new, _, _, j_cap = consume_fn(j_batches)
        await self._check_block(get_cursor())
        if j_cap:
            return False, True
        if j_new > 0:
            stall_detector.record_progress(new_items=j_new, new_responses=len(j_batches))
            return False, False
        return True, False

    async def _check_block(self, last_cursor: str | None) -> None:
        try:
            await check_page_state(self.page, self.collector)
        except CrawlBlocked:
            self.checkpoint.save_cursor(
                self.profile_id,
                self.section_name,
                last_cursor,
                status="blocked",
                stop_reason=StopReason.BLOCK.value,
            )
            raise

    async def _run_recovery_action(self, action: RecoveryAction) -> None:
        if action == RecoveryAction.WAIT:
            await self._sleep(self.stall_config.wait_seconds)
        elif action == RecoveryAction.SCROLL_JIGGLE:
            await self.humanizer.human_wheel(self.page, -220)
            await self._sleep(0.4)
            await self.humanizer.human_wheel(self.page, 420)
        elif action == RecoveryAction.RELOAD:
            await self.page.reload(wait_until="domcontentloaded")
        elif action == RecoveryAction.RENAVIGATE:
            await goto_with_retry(self.page, self.section_url, wait_until="domcontentloaded", sleep_fn=self._sleep)


async def goto_with_retry(
    page: Any,
    url: str,
    *,
    wait_until: str = "domcontentloaded",
    attempts: int = 3,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> Any:
    """Navigate to url with bounded retries on transient Playwright navigation timeouts."""
    for attempt in range(attempts):
        try:
            return await page.goto(url, wait_until=wait_until)
        except Exception as exc:
            is_timeout = isinstance(exc, TimeoutError) or "Timeout" in type(exc).__name__ or "Timeout" in str(exc)
            if not is_timeout or attempt + 1 >= attempts:
                raise
            logger.warning("Navigation timeout for %s (attempt %d/%d): %s", url, attempt + 1, attempts, exc)
            await sleep_fn(2.0 * (attempt + 1))


async def run_section_scroll(
    *,
    section_name: str,
    item_type: str,
    section_url: str,
    accepted_connections: tuple[str, ...],
    extract_items: ExtractorFn,
    profile_id: str,
    profile_dir: Path,
    session: Any,
    checkpoint: CheckpointStore,
    config: Any,
    humanizer: Humanizer,
    max_items: int | None = None,
    resume: bool = True,
    end_confirm_scrolls: int | None = None,
    wait_timeout: float = 4.0,
    sleep_fn: SleepFn = asyncio.sleep,
    download_batch_fn: Callable[[list[Any]], Awaitable[Sequence[Any] | None]] | None = None,
    repair_media_ids: set[str] | None = None,
) -> SectionResult:
    """Shared ScrollEngine + JsonlSectionWriter runner for paginated profile sections."""
    confirm_scrolls = config.limits.end_confirm_scrolls if end_confirm_scrolls is None else end_confirm_scrolls
    writer = JsonlSectionWriter(profile_dir / f"{section_name}.jsonl", profile_dir / f"{section_name}.json")
    try:
        resume_state = checkpoint.get_resume_state(profile_id, section_name)
        already_done = (
            resume
            and resume_state is not None
            and resume_state.status == "done"
            and resume_state.stop_reason == StopReason.END_OF_FEED.value
        )
        if not already_done:
            current_url = str(getattr(session.page, "url", "") or "").rstrip("/")
            if current_url != section_url.rstrip("/"):
                session.collector.drain()
                await goto_with_retry(session.page, section_url, wait_until="domcontentloaded", sleep_fn=sleep_fn)
                for b in await session.collector.wait_for_new(timeout=wait_timeout):
                    await session.collector.queue.put(b)

        engine = ScrollEngine(
            page=session.page,
            collector=session.collector,
            checkpoint=checkpoint,
            profile_id=profile_id,
            section_name=section_name,
            item_type=item_type,
            section_url=section_url,
            extract_items=extract_items,
            humanizer=humanizer,
            stall_config=config.stall,
            max_items=max_items,
            max_scrolls=config.limits.max_scrolls_per_section,
            end_confirm_scrolls=confirm_scrolls,
            end_confirm_reload=config.limits.end_confirm_reload,
            end_confirm_reload_max_items=config.limits.end_confirm_reload_max_items,
            accepted_connections=accepted_connections,
            on_new_item=writer.append,
            on_merge_item=writer.merge_item,
            on_batch_saved=download_batch_fn,
            repair_media_ids=repair_media_ids,
            resume=resume,
            wait_timeout=wait_timeout,
            sleep_fn=sleep_fn,
        )
        result = await engine.run()
        writer.finalize_json_array()
        return result
    finally:
        writer.close()


