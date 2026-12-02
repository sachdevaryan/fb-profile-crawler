"""Generic humanized scroll engine with stall recovery, fast-forward resume, and JSONL output."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from crawler.blockdetect import CrawlBlocked, RecoveryAction, StallDetector, check_page_state
from crawler.checkpoint import CheckpointStore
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


class JsonlSectionWriter:
    """Append-only incremental JSONL writer that materializes a final JSON array cleanly."""

    def __init__(self, jsonl_path: Path, final_json_path: Path) -> None:
        self.jsonl_path = jsonl_path
        self.final_json_path = final_json_path
        self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        self._written_ids: set[str] = self._load_existing_ids()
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
            if isinstance(obj, dict) and obj.get("id"):
                ids.add(str(obj["id"]))
        return ids

    def append(self, item: BaseModel) -> None:
        """Write one unseen Pydantic item as a JSONL line and flush immediately."""
        item_id = str(getattr(item, "id", ""))
        if item_id and item_id in self._written_ids:
            return
        self._fh.write(item.model_dump_json() + "\n")
        self._fh.flush()
        if item_id:
            self._written_ids.add(item_id)

    def flush(self) -> None:
        if not self._fh.closed:
            self._fh.flush()

    def close(self) -> None:
        if not self._fh.closed:
            self._fh.flush()
            self._fh.close()

    def finalize_json_array(self) -> int:
        """Close the JSONL stream and write a deduplicated final JSON array file."""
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
        end_confirm_scrolls: int = 2,
        on_new_item: Callable[[BaseModel], None] | None = None,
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
        self.on_new_item = on_new_item
        self.resume = resume
        self.wait_timeout = wait_timeout
        self._sleep = sleep_fn
        self._now = now_fn

    async def run(self) -> SectionResult:
        """Execute the scroll loop until END_OF_FEED, CAP, STALL_ABORT, BLOCK, or INTERRUPTED."""
        resume_state = self.checkpoint.get_resume_state(self.profile_id, self.section_name)
        seen_ids = self.checkpoint.get_seen_ids(self.profile_id, self.item_type)

        if self.resume and resume_state is not None and resume_state.status == "done":
            reason_str = resume_state.stop_reason or StopReason.END_OF_FEED.value
            reason = StopReason(reason_str) if reason_str in StopReason._value2member_map_ else StopReason.END_OF_FEED
            logger.info("[%s:%s] Already marked done (%s); skipping", self.profile_id, self.section_name, reason.value)
            return SectionResult(
                section=self.section_name,
                stop_reason=reason,
                new_items=0,
                total_items=len(seen_ids),
                scrolls=0,
                skipped_done=True,
                last_cursor=resume_state.last_cursor,
            )

        last_cursor: str | None = resume_state.last_cursor if resume_state else None
        new_saved = 0
        scrolls = 0
        saw_end_flag = False
        end_confirm_count = 0
        fast_forwarding = len(seen_ids) > 0
        stall_detector = StallDetector(self.stall_config, now_fn=self._now)

        def consume(batches: list[CollectedBatch]) -> tuple[int, int, PageInfo, bool]:
            nonlocal last_cursor, new_saved, saw_end_flag, end_confirm_count, fast_forwarding
            if not batches:
                return 0, 0, PageInfo(), False

            items, page_info = self.extract_items(batches)
            batch_new = 0
            batch_skipped_seen = 0
            hit_cap = False

            for item in items:
                if self.max_items is not None and len(seen_ids) >= self.max_items:
                    hit_cap = True
                    break
                item_id = str(item.id)
                if item_id in seen_ids:
                    batch_skipped_seen += 1
                    continue
                inserted = self.checkpoint.upsert_item(self.profile_id, self.item_type, item_id, item)
                seen_ids.add(item_id)
                fast_forwarding = False
                if inserted:
                    new_saved += 1
                    batch_new += 1
                    if self.on_new_item is not None:
                        self.on_new_item(item)
                if self.max_items is not None and len(seen_ids) >= self.max_items:
                    hit_cap = True
                    break

            if page_info.end_cursor:
                last_cursor = page_info.end_cursor
                self.checkpoint.save_cursor(self.profile_id, self.section_name, last_cursor)

            if page_info.has_next_page:
                saw_end_flag = False
                end_confirm_count = 0
            elif items or page_info.end_cursor is not None:
                if saw_end_flag and batch_new > 0:
                    end_confirm_count = 0
                saw_end_flag = True

            return batch_new, batch_skipped_seen, page_info, hit_cap

        try:
            # Consume initial landing batches before scrolling
            initial_batches = self.collector.drain()
            init_new, _, init_pi, init_cap = consume(initial_batches)
            if init_new > 0:
                stall_detector.record_progress(new_items=init_new, new_responses=len(initial_batches))

            await self._check_block(last_cursor)

            if init_cap or (self.max_items is not None and len(seen_ids) >= self.max_items):
                self.checkpoint.mark_section_done(
                    self.profile_id,
                    self.section_name,
                    stop_reason=StopReason.CAP.value,
                    last_cursor=last_cursor,
                )
                return SectionResult(
                    section=self.section_name,
                    stop_reason=StopReason.CAP,
                    new_items=new_saved,
                    total_items=len(seen_ids),
                    scrolls=scrolls,
                    last_cursor=last_cursor,
                )

            while scrolls < self.max_scrolls:
                scrolls += 1
                await self.humanizer.human_scroll(self.page)

                batches = await self.collector.wait_for_new(timeout=self.wait_timeout)
                batches.extend(self.collector.drain())
                batch_new, batch_skipped_seen, page_info, hit_cap = consume(batches)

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
                        page_info.has_next_page,
                        stall_detector._recovery_step,
                    )
                    self.checkpoint.mark_section_done(
                        self.profile_id,
                        self.section_name,
                        stop_reason=StopReason.CAP.value,
                        last_cursor=last_cursor,
                    )
                    return SectionResult(
                        section=self.section_name,
                        stop_reason=StopReason.CAP,
                        new_items=new_saved,
                        total_items=len(seen_ids),
                        scrolls=scrolls,
                        last_cursor=last_cursor,
                    )

                if saw_end_flag:
                    if batch_new > 0:
                        end_confirm_count = 0
                        stall_detector.record_progress(new_items=batch_new, new_responses=len(batches))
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
                            )
                        continue

                # During fast-forward over already-seen items, receiving seen items still counts as response progress
                progress_responses = len(batches) + (1 if (fast_forwarding and batch_skipped_seen > 0) else 0)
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
                    page_info.has_next_page,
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
                        fast_forwarding = len(seen_ids) > 0
                        extra = await self.collector.wait_for_new(timeout=self.wait_timeout)
                        extra.extend(self.collector.drain())
                        rec_new, _, _, rec_cap = consume(extra)
                        if rec_new > 0:
                            stall_detector.record_progress(new_items=rec_new, new_responses=len(extra))
                        await self._check_block(last_cursor)
                        if rec_cap:
                            self.checkpoint.mark_section_done(
                                self.profile_id,
                                self.section_name,
                                stop_reason=StopReason.CAP.value,
                                last_cursor=last_cursor,
                            )
                            return SectionResult(
                                section=self.section_name,
                                stop_reason=StopReason.CAP,
                                new_items=new_saved,
                                total_items=len(seen_ids),
                                scrolls=scrolls,
                                last_cursor=last_cursor,
                            )

            self.checkpoint.mark_section_done(
                self.profile_id,
                self.section_name,
                stop_reason=StopReason.CAP.value,
                last_cursor=last_cursor,
            )
            return SectionResult(
                section=self.section_name,
                stop_reason=StopReason.CAP,
                new_items=new_saved,
                total_items=len(seen_ids),
                scrolls=scrolls,
                last_cursor=last_cursor,
            )

        except (KeyboardInterrupt, asyncio.CancelledError):
            self.checkpoint.save_cursor(
                self.profile_id,
                self.section_name,
                last_cursor,
                status="interrupted",
                stop_reason=StopReason.INTERRUPTED.value,
            )
            raise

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
            await self.page.goto(self.section_url, wait_until="domcontentloaded")

