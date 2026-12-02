"""Detection of login walls, checkpoints, rate limits, and feed stalls."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from playwright.async_api import Error as PlaywrightError

from crawler.config import StallConfig


class PageState(str, Enum):
    """Classified state of the current Facebook page or GraphQL response."""

    OK = "OK"
    LOGIN_WALL = "LOGIN_WALL"
    CHECKPOINT = "CHECKPOINT"
    RATE_LIMITED = "RATE_LIMITED"
    PROFILE_UNAVAILABLE = "PROFILE_UNAVAILABLE"
    FEED_STALLED = "FEED_STALLED"


class ProfileAvailability(str, Enum):
    """Public accessibility and content status of a target profile."""

    OK = "OK"
    PRIVATE = "PRIVATE"
    UNAVAILABLE = "UNAVAILABLE"
    EMPTY = "EMPTY"


class CrawlBlocked(RuntimeError):
    """Raised when a login wall, checkpoint, or rate limit requires halting the crawl."""

    def __init__(self, assessment: BlockAssessment) -> None:
        self.assessment = assessment
        self.state = assessment.state
        super().__init__(f"{assessment.state.value}: {assessment.reason}")


class RecoveryAction(str, Enum):
    """Ordered recovery ladder steps when a feed stalls."""

    WAIT = "WAIT"
    SCROLL_JIGGLE = "SCROLL_JIGGLE"
    RELOAD = "RELOAD"
    RENAVIGATE = "RENAVIGATE"
    ABORT = "ABORT"


@dataclass(frozen=True)
class BlockAssessment:
    """Result of evaluating page URL, visible text, and GraphQL error payloads."""

    state: PageState
    reason: str
    error_codes: list[int] = field(default_factory=list)


_CHECKPOINT_URL_MARKERS = (
    "/checkpoint",
    "two_step_verification",
    "/challenge",
    "account_suspended",
)
_CHECKPOINT_TEXT_MARKERS = (
    "confirm your identity",
    "your account has been locked",
    "account has been suspended",
    "we suspended your account",
    "temporarily locked",
    "security check",
    "enter the code from your",
)

_LOGIN_URL_MARKERS = (
    "/login",
    "login.php",
    "/reg/",
)
_LOGIN_TEXT_MARKERS = (
    "you must log in to continue",
    "log in to facebook",
    "log into facebook",
    "log in or sign up to view",
)

_RATE_LIMIT_TEXT_MARKERS = (
    "you're temporarily blocked",
    "you’re temporarily blocked",
    "it looks like you were misusing this feature",
    "going too fast",
    "slow down",
    "rate limit exceeded",
    "too many requests",
    "you can't use this feature right now",
)
_RATE_LIMIT_GQL_CODES = {4, 17, 32, 341, 613, 1675004, 3252001}
_CHECKPOINT_GQL_CODES = {190, 368, 459}

_UNAVAILABLE_TEXT_MARKERS = (
    "this content isn't available right now",
    "this content isn’t available right now",
    "this content isn't available",
    "this content isn’t available",
    "this page isn't available",
    "this page isn’t available",
    "the link you followed may be broken",
    "content not found",
    "isn't available at the moment",
)

_PRIVATE_TEXT_MARKERS = (
    "locked his profile",
    "locked her profile",
    "locked their profile",
    "this profile is locked",
    "only shares some information with everyone",
    "this account is private",
    "you must be friends",
    "add friend to see",
)

_EMPTY_TEXT_MARKERS = (
    "no posts available",
    "no posts to show",
    "hasn't posted",
    "hasn’t posted",
    "nothing to show",
    "no reels yet",
    "no videos yet",
)


def extract_graphql_errors(payloads: Sequence[dict[str, Any]]) -> tuple[list[int], list[str]]:
    """Collect numeric error codes and messages from GraphQL response dicts."""
    codes: list[int] = []
    messages: list[str] = []
    stack: list[Any] = list(payloads)

    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            if "errors" in current and isinstance(current["errors"], list):
                for err in current["errors"]:
                    if isinstance(err, dict):
                        _collect_error_dict(err, codes, messages)
            if "error" in current and isinstance(current["error"], int):
                if current["error"] not in codes:
                    codes.append(current["error"])
            if "errorSummary" in current or "errorDescription" in current or "code" in current:
                _collect_error_dict(current, codes, messages)
            for value in current.values():
                if isinstance(value, (dict, list)):
                    stack.append(value)
        elif isinstance(current, list):
            for item in current:
                if isinstance(item, (dict, list)):
                    stack.append(item)

    return codes, messages


def _collect_error_dict(err: dict[str, Any], codes: list[int], messages: list[str]) -> None:
    raw_code = err.get("code")
    if isinstance(raw_code, int) and raw_code not in codes:
        codes.append(raw_code)
    for key in ("message", "summary", "description", "errorSummary", "errorDescription"):
        val = err.get(key)
        if isinstance(val, str) and val.strip():
            messages.append(val.strip())


def classify_page_state(
    *,
    url: str = "",
    text: str = "",
    graphql_payloads: Sequence[dict[str, Any]] = (),
    http_status: int | None = None,
    is_stalled: bool = False,
) -> BlockAssessment:
    """Classify current page/response state into a PageState without touching a browser."""
    url_l = url.lower()
    text_l = text.lower()
    codes, gql_messages = extract_graphql_errors(graphql_payloads)
    combined_gql = " ".join(gql_messages).lower()
    combined_text = f"{text_l}\n{combined_gql}"

    if any(marker in url_l for marker in _CHECKPOINT_URL_MARKERS):
        return BlockAssessment(PageState.CHECKPOINT, "Checkpoint URL detected", codes)
    if any(code in _CHECKPOINT_GQL_CODES for code in codes) or any(
        marker in combined_text for marker in _CHECKPOINT_TEXT_MARKERS
    ):
        return BlockAssessment(PageState.CHECKPOINT, "Checkpoint or account lock detected", codes)

    if any(marker in url_l for marker in _LOGIN_URL_MARKERS):
        return BlockAssessment(PageState.LOGIN_WALL, "Redirected to Facebook login URL", codes)
    if 1357004 in codes or any(marker in combined_text for marker in _LOGIN_TEXT_MARKERS):
        return BlockAssessment(PageState.LOGIN_WALL, "Login wall detected in page/GraphQL payload", codes)

    if http_status == 429:
        return BlockAssessment(PageState.RATE_LIMITED, "HTTP 429 rate limit", codes)
    if any(code in _RATE_LIMIT_GQL_CODES for code in codes) or any(
        marker in combined_text for marker in _RATE_LIMIT_TEXT_MARKERS
    ):
        return BlockAssessment(PageState.RATE_LIMITED, "Rate limit / temporary block detected", codes)

    if http_status in (404, 410) or any(marker in combined_text for marker in _UNAVAILABLE_TEXT_MARKERS):
        return BlockAssessment(PageState.PROFILE_UNAVAILABLE, "Profile or content unavailable", codes)

    if is_stalled:
        return BlockAssessment(PageState.FEED_STALLED, "Feed stopped yielding new items or responses", codes)

    return BlockAssessment(PageState.OK, "Page healthy", codes)


def classify_profile_availability(
    *,
    text: str = "",
    has_header: bool = False,
    item_count: int = 0,
    feed_checked: bool = False,
) -> ProfileAvailability:
    """Classify a non-blocked profile as OK, PRIVATE, UNAVAILABLE, or EMPTY."""
    text_l = text.lower()
    if any(marker in text_l for marker in _UNAVAILABLE_TEXT_MARKERS):
        return ProfileAvailability.UNAVAILABLE
    if any(marker in text_l for marker in _PRIVATE_TEXT_MARKERS):
        return ProfileAvailability.PRIVATE
    if any(marker in text_l for marker in _EMPTY_TEXT_MARKERS):
        return ProfileAvailability.EMPTY
    if feed_checked and has_header and item_count == 0:
        return ProfileAvailability.EMPTY
    return ProfileAvailability.OK


_HARD_BLOCK_STATES = frozenset(
    {
        PageState.LOGIN_WALL,
        PageState.CHECKPOINT,
        PageState.RATE_LIMITED,
    }
)


async def check_page_state(
    page: Any,
    collector: Any = None,
    *,
    http_status: int | None = None,
    is_stalled: bool = False,
) -> PageState:
    """Inspect live/fake page URL, visible text, and collector errors; raise CrawlBlocked on blocks."""
    url = str(getattr(page, "url", "") or "")
    visible_text = ""
    try:
        if hasattr(page, "inner_text"):
            visible_text = str(await page.inner_text("body") or "")
        elif hasattr(page, "evaluate"):
            visible_text = str(await page.evaluate("() => document.body ? document.body.innerText : ''") or "")
    except (PlaywrightError, AttributeError, RuntimeError):
        visible_text = ""

    graphql_payloads = getattr(collector, "recent_error_payloads", ()) if collector is not None else ()
    assessment = classify_page_state(
        url=url,
        text=visible_text,
        graphql_payloads=graphql_payloads,
        http_status=http_status,
        is_stalled=is_stalled,
    )
    if assessment.state in _HARD_BLOCK_STATES:
        raise CrawlBlocked(assessment)
    return assessment.state


class StallDetector:
    """Detect stagnant feed scrolling and step through an ordered recovery ladder."""

    def __init__(
        self,
        config: StallConfig | None = None,
        *,
        now_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config or StallConfig()
        self._now = now_fn
        self.stagnant_scrolls = 0
        self.last_progress_at = self._now()
        self._ladder: list[RecoveryAction] = self._build_ladder()
        self._recovery_step = 0

    def _build_ladder(self) -> list[RecoveryAction]:
        ladder: list[RecoveryAction] = []
        ladder.extend([RecoveryAction.WAIT] * self.config.max_wait_retries)
        ladder.extend([RecoveryAction.SCROLL_JIGGLE] * self.config.max_jiggle_retries)
        ladder.extend([RecoveryAction.RELOAD] * self.config.max_reload_retries)
        ladder.extend([RecoveryAction.RENAVIGATE] * self.config.max_renavigate_retries)
        return ladder

    def reset(self) -> None:
        """Reset stagnant counters and recovery ladder after real progress."""
        self.stagnant_scrolls = 0
        self.last_progress_at = self._now()
        self._recovery_step = 0

    def record_progress(self, *, new_items: int = 0, new_responses: int = 0) -> None:
        """Reset stall state if any new item IDs or GraphQL responses arrived."""
        if new_items > 0 or new_responses > 0:
            self.reset()

    def is_stalled(self) -> bool:
        """Return True if stagnant scroll count or stagnant elapsed time exceeded threshold."""
        elapsed = max(0.0, self._now() - self.last_progress_at)
        return (
            self.stagnant_scrolls >= self.config.max_stagnant_scrolls
            or elapsed >= self.config.max_stagnant_seconds
        )

    def record_scroll(self, *, new_items: int = 0, new_responses: int = 0) -> RecoveryAction | None:
        """Record a scroll cycle and return the next RecoveryAction when stalled."""
        if new_items > 0 or new_responses > 0:
            self.reset()
            return None

        self.stagnant_scrolls += 1
        if not self.is_stalled():
            return None

        return self.next_recovery_action()

    def next_recovery_action(self) -> RecoveryAction:
        """Return and advance the next step on the recovery ladder, ending with ABORT."""
        if self._recovery_step < len(self._ladder):
            action = self._ladder[self._recovery_step]
            self._recovery_step += 1
            return action
        return RecoveryAction.ABORT
