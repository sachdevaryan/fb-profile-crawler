"""Run automated mutation checks in an isolated temp copy and write docs/MUTATION_REPORT.md."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from rich.console import Console
from rich.table import Table

REPO_ROOT = Path(__file__).resolve().parent.parent
REPORT_PATH = REPO_ROOT / "docs" / "MUTATION_REPORT.md"


@dataclass(frozen=True)
class MutationCase:
    """Single source-code mutation paired with the test file(s) expected to fail."""

    name: str
    rel_path: str
    old_text: str
    new_text: str
    test_files: tuple[str, ...]


MUTATIONS: tuple[MutationCase, ...] = (
    MutationCase(
        name="parse_header skips delegate_page.category_name",
        rel_path="crawler/parsers/graphql.py",
        old_text='if not category:\n            category = _as_str(dp.get("category_name"))',
        new_text='if False and not category:\n            category = _as_str(dp.get("category_name"))',
        test_files=("tests/test_parser_gaps.py",),
    ),
    MutationCase(
        name="parse_posts_page stops filtering sponsored_data",
        rel_path="crawler/parsers/graphql.py",
        old_text=(
            'if story.get("sponsored_data") is not None:\n'
            '        logger.debug("Skipping sponsored Story node %s", story.get("post_id") or story.get("id"))\n'
            "        return None"
        ),
        new_text=(
            'if False and story.get("sponsored_data") is not None:\n'
            '        logger.debug("Skipping sponsored Story node %s", story.get("post_id") or story.get("id"))\n'
            "        return None"
        ),
        test_files=("tests/test_ssr_and_audit.py",),
    ),
    MutationCase(
        name="parse_reels_page picks SD over HD",
        rel_path="crawler/parsers/graphql.py",
        old_text='_QUALITY_RANK = {"HD": 3, "SD": 1}',
        new_text='_QUALITY_RANK = {"HD": 1, "SD": 3}',
        test_files=("tests/test_parser_gaps.py",),
    ),
    MutationCase(
        name="checkpoint.save_cursor becomes a no-op",
        rel_path="crawler/checkpoint.py",
        old_text='"""Persist the latest pagination cursor for a section."""\n        now = _utc_now_iso()',
        new_text='"""Persist the latest pagination cursor for a section."""\n        return\n        now = _utc_now_iso()',
        test_files=("tests/test_checkpoint.py",),
    ),
    MutationCase(
        name="blockdetect returns OK for checkpoint page",
        rel_path="crawler/blockdetect.py",
        old_text=(
            "if any(marker in url_l for marker in _CHECKPOINT_URL_MARKERS):\n"
            '        return BlockAssessment(PageState.CHECKPOINT, "Checkpoint URL detected", codes)\n'
            "    if any(code in _CHECKPOINT_GQL_CODES for code in codes) or any(\n"
            "        marker in combined_text for marker in _CHECKPOINT_TEXT_MARKERS\n"
            "    ):\n"
            '        return BlockAssessment(PageState.CHECKPOINT, "Checkpoint or account lock detected", codes)'
        ),
        new_text=(
            "if any(marker in url_l for marker in _CHECKPOINT_URL_MARKERS):\n"
            '        return BlockAssessment(PageState.OK, "Checkpoint URL detected", codes)\n'
            "    if any(code in _CHECKPOINT_GQL_CODES for code in codes) or any(\n"
            "        marker in combined_text for marker in _CHECKPOINT_TEXT_MARKERS\n"
            "    ):\n"
            '        return BlockAssessment(PageState.OK, "Checkpoint or account lock detected", codes)'
        ),
        test_files=("tests/test_blockdetect.py",),
    ),
    MutationCase(
        name="classify_url maps /reel/ to VANITY_PROFILE",
        rel_path="crawler/resolver.py",
        old_text='if segments[0] == "reel":\n        return UrlKind.REEL',
        new_text='if segments[0] == "reel":\n        return UrlKind.VANITY_PROFILE',
        test_files=("tests/test_resolver_url.py",),
    ),
    MutationCase(
        name="classify_url treats /profile.php as VANITY_PROFILE",
        rel_path="crawler/resolver.py",
        old_text='if id_vals and id_vals[0].strip().isdigit():\n            return UrlKind.PROFILE_ID',
        new_text='if id_vals and id_vals[0].strip().isdigit():\n            return UrlKind.VANITY_PROFILE',
        test_files=("tests/test_resolver_url.py",),
    ),
    MutationCase(
        name="check_page_state ignores CHECKPOINT",
        rel_path="crawler/blockdetect.py",
        old_text="if assessment.state in _HARD_BLOCK_STATES:\n        raise CrawlBlocked(assessment)",
        new_text=(
            "if assessment.state in (PageState.LOGIN_WALL, PageState.RATE_LIMITED):\n"
            "        raise CrawlBlocked(assessment)"
        ),
        test_files=("tests/test_session_and_blockdetect_live.py",),
    ),
    MutationCase(
        name="ResponseCollector retains raw bodies",
        rel_path="crawler/session.py",
        old_text='objs = parse_response(body_bytes.decode("utf-8", errors="replace"))\n        del body_bytes',
        new_text=(
            'self._retained_bodies = getattr(self, "_retained_bodies", [])\n'
            '        self._retained_bodies.append(body_bytes)\n'
            '        objs = parse_response(body_bytes.decode("utf-8", errors="replace"))'
        ),
        test_files=("tests/test_session_and_blockdetect_live.py",),
    ),
    MutationCase(
        name="enforce_cooldown_guard skips floor check",
        rel_path="crawler/humanize.py",
        old_text="if cooldown.min_s < COOLDOWN_FLOOR_SECONDS:\n        if not allow_fast:",
        new_text="if False and cooldown.min_s < COOLDOWN_FLOOR_SECONDS:\n        if not allow_fast:",
        test_files=("tests/test_cooldown_guard.py",),
    ),
    MutationCase(
        name="ScrollEngine declares END_OF_FEED without confirmation scrolls",
        rel_path="crawler/sections/engine.py",
        old_text="if end_confirm_count >= self.end_confirm_scrolls:",
        new_text="if end_confirm_count >= 1:",
        test_files=("tests/test_scroll_engine.py",),
    ),
    MutationCase(
        name="StallDetector ladder skips RELOAD",
        rel_path="crawler/blockdetect.py",
        old_text="ladder.extend([RecoveryAction.RELOAD] * self.config.max_reload_retries)",
        new_text="ladder.extend([RecoveryAction.RELOAD] * 0)",
        test_files=("tests/test_scroll_engine.py",),
    ),
    MutationCase(
        name="ScrollEngine re-saves seen IDs on resume",
        rel_path="crawler/sections/engine.py",
        old_text="if item_id in seen_ids:\n                    ff_passed_ids.add(item_id)\n                    batch_skipped_seen += 1",
        new_text="if False and item_id in seen_ids:\n                    ff_passed_ids.add(item_id)\n                    batch_skipped_seen += 1",
        test_files=("tests/test_scroll_engine.py",),
    ),
    MutationCase(
        name="ScrollEngine max_items cap off by one",
        rel_path="crawler/sections/engine.py",
        old_text=(
            "                if self.max_items is not None and len(seen_ids) >= self.max_items:\n"
            "                    hit_cap = True\n"
            "                    break\n"
            "                if self.on_new_item is not None:\n"
            "                    self.on_new_item(item)\n"
            "                inserted = self.checkpoint.upsert_item(self.profile_id, self.item_type, item_id, item)\n"
            "                seen_ids.add(item_id)\n"
            "                records_cache[item_id] = (\n"
            "                    json.loads(item.model_dump_json()) if isinstance(item, BaseModel) else dict(item)\n"
            "                )\n"
            "                if inserted:\n"
            "                    new_saved += 1\n"
            "                    batch_new += 1\n"
            "                    if self.repair_media_ids is None or item_id in self.repair_media_ids:\n"
            "                        pending_batch_items.append(item)\n"
            "                if self.max_items is not None and len(seen_ids) >= self.max_items:"
        ),
        new_text=(
            "                if self.max_items is not None and len(seen_ids) > self.max_items:\n"
            "                    hit_cap = True\n"
            "                    break\n"
            "                if self.on_new_item is not None:\n"
            "                    self.on_new_item(item)\n"
            "                inserted = self.checkpoint.upsert_item(self.profile_id, self.item_type, item_id, item)\n"
            "                seen_ids.add(item_id)\n"
            "                records_cache[item_id] = (\n"
            "                    json.loads(item.model_dump_json()) if isinstance(item, BaseModel) else dict(item)\n"
            "                )\n"
            "                if inserted:\n"
            "                    new_saved += 1\n"
            "                    batch_new += 1\n"
            "                    if self.repair_media_ids is None or item_id in self.repair_media_ids:\n"
            "                        pending_batch_items.append(item)\n"
            "                if self.max_items is not None and len(seen_ids) > self.max_items:"
        ),
        test_files=("tests/test_scroll_engine.py",),
    ),
    MutationCase(
        name="ScrollEngine accepts unscoped PageInfo",
        rel_path="crawler/sections/engine.py",
        old_text=(
            'def is_page_info_scoped(pi: PageInfo, accepted_connections: tuple[str, ...] | None) -> bool:\n'
            '    """Return True if PageInfo belongs to one of the section\'s accepted connections."""\n'
            '    if not accepted_connections:\n'
            '        return True'
        ),
        new_text=(
            'def is_page_info_scoped(pi: PageInfo, accepted_connections: tuple[str, ...] | None) -> bool:\n'
            '    """Return True if PageInfo belongs to one of the section\'s accepted connections."""\n'
            '    return True\n'
            '    if not accepted_connections:\n'
            '        return True'
        ),
        test_files=("tests/test_scroll_engine.py",),
    ),
    MutationCase(
        name="ScrollEngine skips END_OF_FEED confirmation pass",
        rel_path="crawler/sections/engine.py",
        old_text=(
            "                                confirmed_eof, confirm_cap = await self._run_confirmation_pass(\n"
            "                                    consume_fn=lambda b: consume(b, allow_retract_on_has_next=False),\n"
            "                                    stall_detector=stall_detector,\n"
            "                                    get_cursor=lambda: last_cursor,\n"
            "                                    previous_scrolls=scrolls,\n"
            "                                )"
        ),
        new_text="                                confirmed_eof, confirm_cap = True, False",
        test_files=("tests/test_scroll_engine.py",),
    ),
    MutationCase(
        name="ScrollEngine confirmation pass retracts on has_next=True",
        rel_path="crawler/sections/engine.py",
        old_text="if scoped_pi.has_next_page:\n                    if allow_retract_on_has_next:",
        new_text="if scoped_pi.has_next_page:\n                    if True:",
        test_files=("tests/test_scroll_engine.py",),
    ),
    MutationCase(
        name="ScrollEngine CAP marks section done instead of resumable",
        rel_path="crawler/sections/engine.py",
        old_text=(
            "        def _cap_result() -> SectionResult:\n"
            "            self.checkpoint.save_cursor(\n"
            "                self.profile_id,\n"
            "                self.section_name,\n"
            "                last_cursor,\n"
            '                status="capped",\n'
            "                stop_reason=StopReason.CAP.value,\n"
            "            )"
        ),
        new_text=(
            "        def _cap_result() -> SectionResult:\n"
            "            self.checkpoint.mark_section_done(\n"
            "                self.profile_id,\n"
            "                self.section_name,\n"
            "                stop_reason=StopReason.CAP.value,\n"
            "                last_cursor=last_cursor,\n"
            "            )"
        ),
        test_files=("tests/test_scroll_engine.py",),
    ),
    MutationCase(
        name="ScrollEngine marks SQLite seen before JSONL write",
        rel_path="crawler/sections/engine.py",
        old_text=(
            "                if self.on_new_item is not None:\n"
            "                    self.on_new_item(item)\n"
            "                inserted = self.checkpoint.upsert_item(self.profile_id, self.item_type, item_id, item)\n"
            "                seen_ids.add(item_id)"
        ),
        new_text=(
            "                inserted = self.checkpoint.upsert_item(self.profile_id, self.item_type, item_id, item)\n"
            "                seen_ids.add(item_id)\n"
            "                if self.on_new_item is not None:\n"
            "                    self.on_new_item(item)"
        ),
        test_files=("tests/test_scroll_engine.py",),
    ),
    MutationCase(
        name="parse_reels_page saves before edge correlation",
        rel_path="crawler/parsers/graphql.py",
        old_text="chunks = _chunks_for_reel_node(node, shorts_deferred.get(edge_idx, []), deferred_by_id)",
        new_text="chunks = []",
        test_files=("tests/test_scroll_engine.py",),
    ),
    MutationCase(
        name="ScrollEngine late merge disabled",
        rel_path="crawler/sections/engine.py",
        old_text="merged_dict, changed = merge_payload_dicts(existing_dict, incoming_dict, overwrite_fields=ov_fields)\n                    if changed:",
        new_text="merged_dict, changed = merge_payload_dicts(existing_dict, incoming_dict, overwrite_fields=ov_fields)\n                    if False and changed:",
        test_files=("tests/test_scroll_engine.py",),
    ),
    MutationCase(
        name="parse_reels_page stores 0 instead of None for missing count",
        rel_path="crawler/parsers/graphql.py",
        old_text="    reaction_count: int | None = None\n    comment_count: int | None = None\n    share_count: int | None = None",
        new_text="    reaction_count: int | None = 0\n    comment_count: int | None = 0\n    share_count: int | None = 0",
        test_files=("tests/test_scroll_engine.py",),
    ),
    MutationCase(
        name="MediaDownloader leaks cookies onto CDN request",
        rel_path="crawler/downloader.py",
        old_text="                        # Never carry cookies across requests\n                        client.cookies.clear()",
        new_text='                        # Never carry cookies across requests\n                        client.headers["Cookie"] = "session=leaked_test_val"',
        test_files=("tests/test_downloader.py",),
    ),
    MutationCase(
        name="MediaDownloader renames .part before content-length validation",
        rel_path="crawler/downloader.py",
        old_text="        if expected_len is not None and expected_len > 0 and written != expected_len:\n            self._cleanup_part(part_path)\n            raise TransientMediaError(f\"Truncated download: {written}/{expected_len} bytes\")",
        new_text="        if expected_len is not None and expected_len > 0 and written != expected_len:\n            part_path.replace(task.dest_path)\n            raise TransientMediaError(f\"Truncated download: {written}/{expected_len} bytes\")",
        test_files=("tests/test_downloader.py",),
    ),
    MutationCase(
        name="MediaDownloader marks failed download as done",
        rel_path="crawler/downloader.py",
        old_text='                self.checkpoint.record_media(\n                    task.profile_id,\n                    task.url,\n                    "failed",\n                    item_id=task.item_id,',
        new_text='                self.checkpoint.record_media(\n                    task.profile_id,\n                    task.url,\n                    "done",\n                    item_id=task.item_id,',
        test_files=("tests/test_downloader.py",),
    ),
    MutationCase(
        name="crawl_about skips discovered sub-tabs",
        rel_path="crawler/sections/about.py",
        old_text="while subtab_queue and subtabs_visited < max_subtabs:",
        new_text="while False and subtab_queue and subtabs_visited < max_subtabs:",
        test_files=("tests/test_sections_b2b.py",),
    ),
    MutationCase(
        name="parse_sections_arg skips invalid section validation",
        rel_path="crawler/main.py",
        old_text='    if unknown:\n        raise ValueError(f"Unknown section(s): {\', \'.join(unknown)}. Expected: all or {\', \'.join(ALL_SECTIONS)}")',
        new_text='    if False and unknown:\n        raise ValueError(f"Unknown section(s): {\', \'.join(unknown)}. Expected: all or {\', \'.join(ALL_SECTIONS)}")',
        test_files=("tests/test_sections_b2b.py",),
    ),
    MutationCase(
        name="crawl_photos skips batch photo download",
        rel_path="crawler/sections/photos.py",
        old_text="download_batch_fn=_download_batch if downloader is not None else None,",
        new_text="download_batch_fn=None,",
        test_files=("tests/test_sections_b2b.py",),
    ),
    MutationCase(
        name="Batch circuit breaker ignores consecutive blocks threshold",
        rel_path="crawler/main.py",
        old_text="if consecutive_blocks >= cfg.limits.circuit_breaker_consecutive_blocks:",
        new_text="if False and consecutive_blocks >= cfg.limits.circuit_breaker_consecutive_blocks:",
        test_files=("tests/test_batch_orchestration.py",),
    ),
    MutationCase(
        name="CheckpointStore.get_daily_actions ignores persisted budget usage",
        rel_path="crawler/checkpoint.py",
        old_text='        return int(row["actions_used"]) if row is not None else 0',
        new_text="        return 0",
        test_files=("tests/test_batch_orchestration.py",),
    ),
    MutationCase(
        name="parse_photos_page skips pb.<id> owner fallback",
        rel_path="crawler/parsers/graphql.py",
        old_text='        pb_match = re.search(r"[?&]set=pb\\.(\\d+)", permalink)',
        new_text="        pb_match = None",
        test_files=("tests/test_sections_b2b.py",),
    ),
    MutationCase(
        name="UI media resolver allows path traversal outside output_dir",
        rel_path="ui/data.py",
        old_text="if not candidate.is_file() or not candidate.is_relative_to(root):",
        new_text="if not candidate.is_file():",
        test_files=("tests/test_ui.py",),
    ),
)


def _copy_repo_for_mutation(dest: Path) -> None:
    """Copy source, scripts, tests, ui, and pytest config into an isolated temp directory."""
    for folder in ("crawler", "scripts", "tests", "ui"):
        shutil.copytree(
            REPO_ROOT / folder,
            dest / folder,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
    for filename in ("config.yaml", "pytest.ini"):
        src = REPO_ROOT / filename
        if src.exists():
            shutil.copy2(src, dest / filename)


def _run_mutation(case: MutationCase) -> tuple[str, int, str]:
    """Apply case in a fresh temp copy and count only AssertionError failures as killed."""
    with tempfile.TemporaryDirectory(prefix="fb_mut_") as tmp_dir:
        work_dir = Path(tmp_dir)
        _copy_repo_for_mutation(work_dir)
        target_file = work_dir / case.rel_path
        content = target_file.read_text(encoding="utf-8")
        if case.old_text not in content:
            return "error", 2, f"Target snippet not found in {case.rel_path}"

        mutated = content.replace(case.old_text, case.new_text, 1)
        target_file.write_text(mutated, encoding="utf-8")

        cmd = [sys.executable, "-m", "pytest", "-x", "-q", "--assert=plain", "--tb=short", *case.test_files]
        try:
            proc = subprocess.run(cmd, cwd=work_dir, capture_output=True, text=True, timeout=45)
        except subprocess.TimeoutExpired:
            return "error", 2, "Mutation test timed out after 45s"
        combined = (proc.stdout + "\n" + proc.stderr).strip()
        summary_line = combined.splitlines()[-1] if combined else ""
        if proc.returncode == 1 and "AssertionError" in combined:
            return "killed", proc.returncode, summary_line
        if proc.returncode != 0:
            return "error", proc.returncode, f"Non-AssertionError failure: {summary_line}"
        return "survived", 0, "Tests unexpectedly passed"


def _write_report(results: list[tuple[MutationCase, str, str]]) -> None:
    now_str = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    killed = sum(1 for _, status, _ in results if status == "killed")
    lines = [
        "# Mutation Check Report",
        "",
        f"Generated: `{now_str}` — **{killed}/{len(results)} mutations killed**.",
        "",
        "| Mutation | Target File | Tests | Outcome | Detail |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    for case, status, detail in results:
        tests_str = ", ".join(case.test_files)
        safe_detail = detail.replace("|", "\\|")
        lines.append(f"| {case.name} | `{case.rel_path}` | `{tests_str}` | **{status}** | {safe_detail} |")
    lines.append("")
    REPORT_PATH.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    console = Console()
    results: list[tuple[MutationCase, str, str]] = []

    for case in MUTATIONS:
        status, _, detail = _run_mutation(case)
        results.append((case, status, detail))

    table = Table(title="Mutation Check Results")
    table.add_column("Mutation", style="cyan")
    table.add_column("File")
    table.add_column("Tests")
    table.add_column("Outcome", justify="center")

    any_failed = False
    for case, status, _ in results:
        style = "green" if status == "killed" else "red bold"
        if status != "killed":
            any_failed = True
        table.add_row(case.name, case.rel_path, ", ".join(case.test_files), f"[{style}]{status.upper()}[/{style}]")

    console.print(table)
    _write_report(results)
    console.print(f"Wrote {REPORT_PATH.relative_to(REPO_ROOT)}")
    return 1 if any_failed else 0


if __name__ == "__main__":
    sys.exit(main())

