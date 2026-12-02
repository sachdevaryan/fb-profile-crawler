"""Tests for SQLite checkpoint persistence, crash recovery, and YAML config loading."""

from pathlib import Path

from crawler.checkpoint import CheckpointStore
from crawler.config import CrawlerConfig, load_config
from crawler.models import Post


def test_load_config_reads_repo_yaml() -> None:
    cfg = load_config(Path("config.yaml"))
    assert isinstance(cfg, CrawlerConfig)
    assert cfg.browser.channel == "chrome"
    assert cfg.limits.max_actions_per_minute == 18
    assert cfg.stall.max_stagnant_scrolls == 6


def test_checkpoint_resume_after_simulated_crash(tmp_path: Path) -> None:
    db_path = tmp_path / "checkpoint.sqlite"
    profile_id = "100000000000001"

    store1 = CheckpointStore(db_path)
    store1.upsert_profile(profile_id, url="https://example.com/alex", name="Alex")
    assert store1.upsert_item(profile_id, "post", "p1", Post(id="p1", text="First")) is True
    assert store1.upsert_item(profile_id, "post", "p1", Post(id="p1", text="Dup")) is False
    assert store1.upsert_item(profile_id, "post", "p2", Post(id="p2", text="Second")) is True
    store1.save_cursor(profile_id, "posts", "CURSOR_PAGE_2")
    store1.record_media(profile_id, "https://cdn.example.com/a.jpg", "downloaded", item_id="p1", media_type="image")
    store1.record_media(profile_id, "https://cdn.example.com/b.jpg", "failed", item_id="p2", error="timeout")
    store1.close()  # Simulate abrupt process exit before section finishes

    # Reopen in a brand new CheckpointStore instance
    with CheckpointStore(db_path) as store2:
        state = store2.get_resume_state(profile_id, "posts")
        assert state is not None
        assert state.status == "in_progress"
        assert state.last_cursor == "CURSOR_PAGE_2"
        assert store2.is_item_seen(profile_id, "post", "p1") is True
        assert store2.is_item_seen(profile_id, "post", "p999") is False

        # Re-inserting seen items on resume is a no-op
        assert store2.upsert_item(profile_id, "post", "p2", Post(id="p2", text="Second again")) is False
        assert store2.upsert_item(profile_id, "post", "p3", Post(id="p3", text="Third")) is True

        items = store2.get_items(profile_id, "post")
        assert [item["id"] for item in items] == ["p1", "p2", "p3"]

        media_b = store2.get_media_record(profile_id, "https://cdn.example.com/b.jpg")
        assert media_b is not None
        assert media_b["attempts"] == 1
        store2.record_media(profile_id, "https://cdn.example.com/b.jpg", "downloaded", local_path="output/b.jpg")
        media_b2 = store2.get_media_record(profile_id, "https://cdn.example.com/b.jpg")
        assert media_b2 is not None
        assert media_b2["attempts"] == 2
        assert media_b2["status"] == "downloaded"

        store2.mark_section_done(profile_id, "posts", stop_reason="end_of_feed")
        done_state = store2.get_resume_state(profile_id, "posts")
        assert done_state is not None
        assert done_state.status == "done"
        assert done_state.stop_reason == "end_of_feed"
        assert done_state.last_cursor == "CURSOR_PAGE_2"

