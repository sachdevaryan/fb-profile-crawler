"""Tests for pure block-state classification and the stall recovery ladder."""

from crawler.blockdetect import (
    PageState,
    RecoveryAction,
    StallDetector,
    classify_page_state,
)
from crawler.config import StallConfig


def test_classify_page_state_covers_all_states() -> None:
    assert classify_page_state(url="https://www.facebook.com/TinyTrouble3").state == PageState.OK

    assert (
        classify_page_state(url="https://www.facebook.com/login/?next=https://www.facebook.com/foo").state
        == PageState.LOGIN_WALL
    )
    assert (
        classify_page_state(text="You must log in to continue viewing this profile.").state
        == PageState.LOGIN_WALL
    )

    assert (
        classify_page_state(url="https://www.facebook.com/checkpoint/?next=...").state
        == PageState.CHECKPOINT
    )
    assert (
        classify_page_state(text="Please confirm your identity to unlock your account.").state
        == PageState.CHECKPOINT
    )

    assert classify_page_state(http_status=429).state == PageState.RATE_LIMITED
    assert (
        classify_page_state(graphql_payloads=[{"errors": [{"code": 613, "message": "Calls exceeded"}]}]).state
        == PageState.RATE_LIMITED
    )
    assert (
        classify_page_state(text="You're temporarily blocked from using this feature.").state
        == PageState.RATE_LIMITED
    )

    assert classify_page_state(http_status=404).state == PageState.PROFILE_UNAVAILABLE
    assert (
        classify_page_state(text="This content isn't available right now.").state
        == PageState.PROFILE_UNAVAILABLE
    )

    assert classify_page_state(is_stalled=True).state == PageState.FEED_STALLED


def test_stall_detector_recovery_ladder_and_reset() -> None:
    now = [0.0]
    cfg = StallConfig(
        max_stagnant_scrolls=3,
        max_stagnant_seconds=20.0,
        max_wait_retries=2,
        max_jiggle_retries=2,
        max_reload_retries=1,
        max_renavigate_retries=1,
    )
    detector = StallDetector(cfg, now_fn=lambda: now[0])

    # First two empty scrolls stay below threshold
    assert detector.record_scroll(new_items=0, new_responses=0) is None
    assert detector.record_scroll(new_items=0, new_responses=0) is None
    assert detector.is_stalled() is False

    # 3rd stagnant scroll triggers full ladder in exact order
    observed = [
        detector.record_scroll(new_items=0, new_responses=0)
        for _ in range(7)
    ]
    assert observed == [
        RecoveryAction.WAIT,
        RecoveryAction.WAIT,
        RecoveryAction.SCROLL_JIGGLE,
        RecoveryAction.SCROLL_JIGGLE,
        RecoveryAction.RELOAD,
        RecoveryAction.RENAVIGATE,
        RecoveryAction.ABORT,
    ]

    # New progress resets counters and recovery ladder back to WAIT
    detector.record_progress(new_items=1)
    assert detector.is_stalled() is False
    now[0] += 25.0  # Time-based stall trigger
    assert detector.is_stalled() is True
    assert detector.record_scroll(new_items=0, new_responses=0) == RecoveryAction.WAIT

