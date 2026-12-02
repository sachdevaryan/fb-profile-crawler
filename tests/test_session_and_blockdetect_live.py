"""Offline tests with fake Playwright responses/pages for ResponseCollector and blockdetect."""

import json
from pathlib import Path

import pytest
from playwright.async_api import Error as PlaywrightError

from crawler.blockdetect import (
    CrawlBlocked,
    PageState,
    ProfileAvailability,
    check_page_state,
    classify_profile_availability,
)
from crawler.session import ResponseCollector


class _FakeRequest:
    def __init__(
        self,
        *,
        resource_type: str = "xhr",
        navigation: bool = False,
        nav_error: bool = False,
        headers: dict[str, str] | None = None,
        post_data: str | None = None,
    ) -> None:
        self.resource_type = resource_type
        self._navigation = navigation
        self._nav_error = nav_error
        self.headers = headers or {}
        self.post_data = post_data

    def is_navigation_request(self) -> bool:
        if self._nav_error:
            raise PlaywrightError("Navigation frame detached")
        return self._navigation


class _FakeResponse:
    def __init__(
        self,
        url: str,
        request: _FakeRequest,
        *,
        body: bytes = b"",
        body_error: bool = False,
        frame: object | None = None,
    ) -> None:
        self.url = url
        self.request = request
        self._body = body
        self._body_error = body_error
        self.frame = frame

    async def body(self) -> bytes:
        if self._body_error:
            raise PlaywrightError("Protocol error: Target closed")
        return self._body


class _FakePage:
    def __init__(self, url: str, text: str = "", *, main_frame: object | None = None) -> None:
        self.url = url
        self._text = text
        self.main_frame = main_frame or object()

    async def inner_text(self, selector: str) -> str:
        return self._text


@pytest.mark.asyncio
async def test_collector_drops_playwright_errors_and_discards_raw_bodies() -> None:
    main_frame = object()
    page = _FakePage("https://www.facebook.com/alex.example", main_frame=main_frame)
    collector = ResponseCollector()
    collector.set_main_page(page)  # type: ignore[arg-type]

    # 1. Navigation-frame PlaywrightError is dropped cleanly without crashing
    err_req = _FakeRequest(resource_type="document", nav_error=True)
    err_resp = _FakeResponse("https://www.facebook.com/alex.example", err_req, frame=main_frame)
    await collector.handle_response(err_resp)  # type: ignore[arg-type]
    assert collector.responses_seen == 0

    # 2. Body-read PlaywrightError on GraphQL is dropped cleanly
    gql_err_req = _FakeRequest(resource_type="xhr", headers={"x-fb-friendly-name": "ProfileCometHeaderQuery"})
    gql_err_resp = _FakeResponse("https://www.facebook.com/api/graphql/", gql_err_req, body_error=True)
    await collector.handle_response(gql_err_resp)  # type: ignore[arg-type]
    assert collector.responses_seen == 0

    # 3. Non-navigation document is ignored
    sub_doc_req = _FakeRequest(resource_type="document", navigation=False)
    sub_doc_resp = _FakeResponse("https://www.facebook.com/iframe", sub_doc_req, body=b"<html></html>", frame=main_frame)
    await collector.handle_response(sub_doc_resp)  # type: ignore[arg-type]
    assert collector.responses_seen == 0

    # 4. Valid SSR navigation document and GraphQL payload are parsed and raw bodies discarded
    ssr_html = Path("tests/fixtures/ssr_page.html").read_bytes()
    doc_req = _FakeRequest(
        resource_type="document",
        navigation=True,
        headers={"cookie": "secret=should_not_persist"},
    )
    doc_resp = _FakeResponse("https://www.facebook.com/alex.example", doc_req, body=ssr_html, frame=main_frame)
    await collector.handle_response(doc_resp)  # type: ignore[arg-type]

    gql_payload = json.dumps(
        {
            "data": {
                "node": {
                    "timeline_list_feed_units": {
                        "edges": [
                            {
                                "node": {
                                    "__typename": "Story",
                                    "id": "story_1",
                                    "post_id": "77001",
                                    "creation_time": 1700000000,
                                    "permalink_url": "https://example.com/posts/77001",
                                    "comet_sections": {
                                        "content": {"story": {"message": {"text": "RAW_BODY_SENTINEL_TEXT"}}}
                                    },
                                }
                            }
                        ]
                    }
                }
            }
        }
    ).encode("utf-8")
    gql_req = _FakeRequest(
        resource_type="xhr",
        headers={"x-fb-friendly-name": "ProfileCometTimelineFeedRefetchQuery", "cookie": "c=1"},
        post_data="av=0&doc_id=987654321&variables=SECRET_POST_PAYLOAD",
    )
    gql_resp = _FakeResponse("https://www.facebook.com/api/graphql/", gql_req, body=gql_payload)
    await collector.handle_response(gql_resp)  # type: ignore[arg-type]

    batches = await collector.wait_for_new(timeout=1.0)
    assert len(batches) == 2
    assert collector.responses_seen == 2
    assert collector.new_items_seen == 2

    ssr_batch, gql_batch = batches
    assert ssr_batch.source == "ssr"
    assert ssr_batch.profiles[0].id == "100000000000001"
    assert gql_batch.source == "graphql"
    assert gql_batch.doc_id == "987654321"
    assert gql_batch.posts[0].id == "77001"

    # Verify zero raw bodies, headers, cookies, or post_data are retained
    assert not hasattr(collector, "_retained_bodies")
    assert not hasattr(gql_batch, "raw_body")
    assert "SECRET_POST_PAYLOAD" not in repr(vars(gql_batch))
    assert "should_not_persist" not in repr(vars(ssr_batch))
    assert "<!DOCTYPE html>" not in repr(vars(collector))


@pytest.mark.asyncio
async def test_check_page_state_raises_crawl_blocked_on_blocks() -> None:
    ok_page = _FakePage("https://www.facebook.com/alex.example", "Alex Example\nPosts")
    assert await check_page_state(ok_page) == PageState.OK

    login_page = _FakePage("https://www.facebook.com/login/?next=...", "Log in to Facebook")
    login_state = None
    try:
        await check_page_state(login_page)
    except CrawlBlocked as exc_login:
        login_state = exc_login.state
    assert login_state == PageState.LOGIN_WALL

    ckpt_page = _FakePage("https://www.facebook.com/checkpoint/", "Confirm your identity")
    ckpt_state = None
    try:
        await check_page_state(ckpt_page)
    except CrawlBlocked as exc_ckpt:
        ckpt_state = exc_ckpt.state
    assert ckpt_state == PageState.CHECKPOINT

    # Rate limit surfaced via GraphQL error payload inside ResponseCollector
    collector = ResponseCollector()
    rate_req = _FakeRequest(resource_type="xhr", headers={"x-fb-friendly-name": "ProfileCometTimelineFeedQuery"})
    rate_body = json.dumps({"errors": [{"code": 613, "message": "Calls exceeded"}]}).encode("utf-8")
    await collector.handle_response(
        _FakeResponse("https://www.facebook.com/api/graphql/", rate_req, body=rate_body)  # type: ignore[arg-type]
    )
    rate_state = None
    try:
        await check_page_state(ok_page, collector)
    except CrawlBlocked as exc_rate:
        rate_state = exc_rate.state
    assert rate_state == PageState.RATE_LIMITED


def test_classify_profile_availability_synthetic_strings() -> None:
    assert (
        classify_profile_availability(text="Alex Example · 12K followers", has_header=True, item_count=4)
        == ProfileAvailability.OK
    )
    assert (
        classify_profile_availability(text="Alex locked his profile. Only friends can see what he shares.")
        == ProfileAvailability.PRIVATE
    )
    assert (
        classify_profile_availability(text="This content isn't available right now.")
        == ProfileAvailability.UNAVAILABLE
    )
    assert (
        classify_profile_availability(text="Alex Example\nNo posts available", has_header=True, item_count=0)
        == ProfileAvailability.EMPTY
    )
    assert (
        classify_profile_availability(text="Alex Example", has_header=True, item_count=0, feed_checked=False)
        == ProfileAvailability.OK
    )
    assert (
        classify_profile_availability(text="Alex Example", has_header=True, item_count=0, feed_checked=True)
        == ProfileAvailability.EMPTY
    )

