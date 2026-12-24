"""Tests for the home-feed workflow owner."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import asyncio
import logging
import time

import anyio
import pytest
from fastmcp import FastMCP

from linkedin_mcp_server.core.exceptions import AuthenticationError
from linkedin_mcp_server.linkedin import feed as feed_module
from linkedin_mcp_server.linkedin import session as session_module
from linkedin_mcp_server.linkedin.content import PageContentReader
from linkedin_mcp_server.linkedin.contracts import (
    RATE_LIMITED_SECTION_TEXT,
)
from linkedin_mcp_server.linkedin.feed import FeedReader, FeedSection, _FeedCaptures
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.session import PageSession

from .policy_scenarios import _COMMON_ALLOWED, _page, _root, boundaries
from .support.policy_trace import (
    FakeClock,
    ScriptedPage,
    ScriptedResponse,
    TraceRecorder,
)


@pytest.fixture
async def skip_loop_time(monkeypatch) -> Callable[[float], None]:
    """Move the running loop's clock forward by the seconds given.

    AnyIO deadlines and loop timers read ``loop.time()``, so a skip makes the
    ones it passes fall due on the loop's next pass, and ``time.monotonic()``
    keeps real time. A test sizes its deadline for everything before the
    moment it is about, however slow the host, and crosses it with a skip at
    that moment.
    """
    loop = asyncio.get_running_loop()
    real_time = loop.time
    skipped = 0.0

    def skip(seconds: float) -> None:
        nonlocal skipped
        skipped += seconds

    monkeypatch.setattr(loop, "time", lambda: real_time() + skipped)
    return skip


def _reader(page) -> FeedReader:
    """Wire the feed owner the way the facade does."""
    session = PageSession(page)
    return FeedReader(session, PageNavigator(session), PageContentReader(session))


class _ListenerPage:
    """A page that remembers which object was subscribed, not which shape.

    Playwright matches a listener by identity, so an equivalent callable is
    not the registered one. A double that compares behaviour would accept the
    replacement and leave the leak invisible.
    """

    def __init__(self, *, removal_error: Exception | None = None):
        self.added: list[Any] = []
        self.removed: list[Any] = []
        self.subscribed: list[Any] = []
        self._removal_error = removal_error

    def on(self, event: str, callback: Any) -> None:
        assert event == "response"
        self.added.append(callback)
        self.subscribed.append(callback)

    def remove_listener(self, event: str, callback: Any) -> None:
        assert event == "response"
        self.removed.append(callback)
        if self._removal_error is not None:
            raise self._removal_error
        # `list.remove` is identity for a function object, so a freshly built
        # equivalent raises here exactly as the browser would ignore it.
        self.subscribed.remove(callback)


class TestFeedListenerLifecycle:
    """Subscription and teardown around the scroll loop.

    The body is stubbed on the instance: what is under test is the frame
    around it, and the scroll loop needs a full browser to reach at all.
    """

    async def test_the_removed_listener_is_the_object_that_was_registered(self, caplog):
        page = _ListenerPage()
        reader = _reader(page)

        async def body(
            url: str,
            num_posts: int,
            captures: _FeedCaptures,
            pending_reads: list[asyncio.Task[None]],
            max_scrolls: int | None = None,
            **kwargs: Any,
        ) -> FeedSection:
            assert url == "https://www.linkedin.com/feed/"
            assert num_posts == 3
            return FeedSection(text="Feed content", references=[])

        with (
            patch.object(reader, "_extract_feed_body", body),
            caplog.at_level(logging.DEBUG, logger=feed_module.__name__),
        ):
            result = await reader._extract_feed_once(3)

        assert result.text == "Feed content"
        assert len(page.added) == 1
        assert len(page.removed) == 1
        assert page.removed[0] is page.added[0]
        # Nothing is left listening on the page the caller keeps using.
        assert page.subscribed == []
        assert "Failed to remove feed response listener" not in caplog.text

    async def test_the_reads_are_drained_even_when_the_removal_raises(self, caplog):
        page = _ListenerPage(removal_error=RuntimeError("listener already gone"))
        reader = _reader(page)
        reads: list[asyncio.Task[None]] = []

        async def failing_read() -> None:
            raise ValueError("body decode failed")

        async def body(
            url: str,
            num_posts: int,
            captures: _FeedCaptures,
            pending_reads: list[asyncio.Task[None]],
            max_scrolls: int | None = None,
            **kwargs: Any,
        ) -> FeedSection:
            task = asyncio.create_task(failing_read())
            await asyncio.wait({task})
            pending_reads.append(task)
            reads.append(task)
            return FeedSection(text="Feed content", references=[])

        with (
            patch.object(reader, "_extract_feed_body", body),
            caplog.at_level(logging.DEBUG, logger=feed_module.__name__),
        ):
            result = await reader._extract_feed_once(1)

        # The removal failure is swallowed rather than replacing the result.
        assert result.text == "Feed content"
        assert page.removed
        records = [
            record
            for record in caplog.records
            if record.message == "Failed to remove feed response listener"
        ]
        assert len(records) == 1
        assert records[0].exc_info is not None
        # And the drain still ran: the read's failure is consumed here instead
        # of resurfacing from the loop long after the feed call returned.
        assert reads[0]._log_traceback is False


class TestExtractFeedFailures:
    """The envelope ``extract_feed`` wraps around one attempt.

    Two lines decide which of ``get_feed``'s two paths a failure takes. A
    ``LinkedInOperationError`` is re-raised so the tool can hand it to
    ``handle_auth_error`` and ask the caller to close the stale browser and
    sign in again; anything else becomes a section error on a call that
    otherwise reports success. Swallowing the first turns a challenged
    session into a success payload carrying an empty feed, which is the
    one shape the recovery path exists to prevent.

    Patched on the instance: what is under test is the frame, and the
    attempt it wraps needs a full browser to reach at all.
    """

    @staticmethod
    def _once_raising(error: Exception):
        async def _extract_feed_once(
            num_posts: int,
            max_scrolls: int | None = None,
            *,
            sort_by: str | None = None,
        ) -> FeedSection:
            raise error

        return _extract_feed_once

    async def test_an_operation_error_reaches_the_tool_unwrapped(self):
        reader = _reader(_ListenerPage())
        challenged = AuthenticationError("LinkedIn challenged this session")

        with patch.object(reader, "_extract_feed_once", self._once_raising(challenged)):
            with pytest.raises(AuthenticationError) as raised:
                await reader.extract_feed(num_posts=10)

        assert raised.value is challenged

    async def test_any_other_failure_becomes_a_section_error(self, caplog):
        reader = _reader(_ListenerPage())
        broken = RuntimeError("feed payload parser failed")

        with patch.object(reader, "_extract_feed_once", self._once_raising(broken)):
            with caplog.at_level(logging.WARNING):
                result = await reader.extract_feed(num_posts=10)

        assert result.text == ""
        assert result.references == []
        assert result.error is not None
        # The context names this workflow, so the issue report the diagnostics
        # write is filed against the feed rather than against the tool above it.
        assert result.error["context"] == "extract_feed"
        assert result.error["error_type"] == "RuntimeError"
        assert result.error["error_message"] == "feed payload parser failed"
        assert "Failed to extract feed: feed payload parser failed" in caplog.text


class TestFeedScrollCeiling:
    """``_MAX_SCROLLS``, on a feed that never stops producing.

    ``stale_count`` resets on every round that yields a permalink, so a
    feed that keeps loading never stale-stops and the ceiling is the only
    thing left to end the loop. Neither canonical fixture reaches it: one
    stale-stops after three wheels, the other satisfies ``num_posts=1`` on
    the first. The pacing is what differs here: exactly one batch lands per
    wheel, which keeps every round productive without ever reaching
    ``num_posts``, so the count the loop returns is the ceiling itself.
    """

    _CEILING = 12
    # The tool's own upper bound. Anything the loop could reach in twelve
    # rounds at one post per scroll stays far below it, which is the point:
    # the ceiling truncates the result the caller asked for.
    _NUM_POSTS = 50

    @staticmethod
    def _one_batch_per_wheel(page: ScriptedPage, index: int):
        """One SDUI payload, delivered only when the wheel fires."""
        slug = f"ceiling-ugcPost-{index}-example"
        response = ScriptedResponse(
            page.recorder,
            "https://www.linkedin.com/feed/",
            f'{{"postSlugUrl":"https://www.linkedin.com/posts/{slug}"}}'.encode(),
        )
        return lambda: page.emit("response", response)

    async def test_a_producing_feed_is_truncated_at_the_twelfth_scroll(self):
        recorder = TraceRecorder(
            "feed-scroll-ceiling",
            _COMMON_ALLOWED | {"response.body.start", "response.body.finish"},
        )
        clock = FakeClock(recorder)
        page = _page(recorder).script("evaluate:root_content", _root("Feed content"))
        page.script("evaluate:feed_sort", "unknown")
        page.script("evaluate:feed_post_boundaries", {"posts": []})
        page.script(
            "mouse.wheel",
            *[self._one_batch_per_wheel(page, index) for index in range(self._CEILING)],
        )
        reader = _reader(page)

        async with boundaries(recorder, clock):
            with recorder.context("extract_feed", "feed"):
                result = await reader.extract_feed(num_posts=self._NUM_POSTS)

        wheels = [event for event in recorder.events if event["kind"] == "mouse.wheel"]
        # Exactly the literal, in both directions: a thirteenth wheel finds no
        # scripted batch behind it, and an eleventh leaves one unspent, which
        # ``assert_clean`` below reports as well.
        assert len(wheels) == self._CEILING
        # Every round produced, so nothing stopped for staleness here, and the
        # requested count is still nowhere near when the loop gives up.
        assert len(result.references) == self._CEILING
        assert len(result.references) < self._NUM_POSTS
        page.assert_clean()

    async def test_max_scrolls_lowers_the_ceiling(self):
        max_scrolls = 3
        recorder = TraceRecorder(
            "feed-scroll-max-scrolls",
            _COMMON_ALLOWED | {"response.body.start", "response.body.finish"},
        )
        clock = FakeClock(recorder)
        page = _page(recorder).script("evaluate:root_content", _root("Feed content"))
        page.script("evaluate:feed_sort", "unknown")
        page.script("evaluate:feed_post_boundaries", {"posts": []})
        page.script(
            "mouse.wheel",
            *[self._one_batch_per_wheel(page, index) for index in range(max_scrolls)],
        )
        reader = _reader(page)

        async with boundaries(recorder, clock):
            with recorder.context("extract_feed", "feed"):
                result = await reader.extract_feed(
                    num_posts=self._NUM_POSTS, max_scrolls=max_scrolls
                )

        wheels = [event for event in recorder.events if event["kind"] == "mouse.wheel"]
        assert len(wheels) == max_scrolls
        assert len(result.references) == max_scrolls
        page.assert_clean()


class TestFeedScrollRecovery:
    """Response-read progress contracts inside the feed scroll loop."""

    @staticmethod
    def _response(recorder: TraceRecorder, slug: str, **kwargs) -> ScriptedResponse:
        return ScriptedResponse(
            recorder,
            "https://www.linkedin.com/feed/",
            f'{{"postSlugUrl":"https://www.linkedin.com/posts/{slug}"}}'.encode(),
            **kwargs,
        )

    async def test_a_timed_out_read_is_recovered_as_later_progress(self):
        recorder = TraceRecorder(
            "feed-in-loop-drain-recovery",
            _COMMON_ALLOWED | {"response.body.start", "response.body.finish"},
        )
        clock = FakeClock(recorder)
        release = asyncio.Event()
        response = self._response(
            recorder,
            "delayed-ugcPost-1234567890-example",
            release=release,
        )
        page = _page(recorder).script("evaluate:root_content", _root("Feed content"))
        page.script("evaluate:feed_sort", "unknown")
        page.script("evaluate:feed_post_boundaries", {"posts": []})
        page.script("mouse.wheel", lambda: page.emit("response", response))
        reader = _reader(page)
        delay_calls = 0
        real_wait = asyncio.wait
        real_monotonic = time.monotonic
        waits: list[tuple[float | None, int]] = []

        async def delay(_session: PageSession, seconds: float) -> None:
            nonlocal delay_calls
            delay_calls += 1
            if delay_calls == 2:
                release.set()
            await clock.sleep(seconds)

        async def observing_wait(pending, *, timeout=None):
            done, still = await real_wait(pending, timeout=timeout)
            waits.append((timeout, len(still)))
            return done, still

        begun = time.monotonic()
        async with boundaries(recorder, clock):
            with (
                patch.object(PageSession, "delay", delay),
                patch.object(feed_module.asyncio, "wait", observing_wait),
                patch.object(session_module.time, "monotonic", real_monotonic),
                recorder.context("extract_feed", "feed"),
            ):
                result = await asyncio.wait_for(
                    reader.extract_feed(num_posts=1), timeout=3.0
                )
        elapsed = time.monotonic() - begun

        assert waits[0] == (1.0, 1)
        assert any(timeout == 1.0 and pending == 0 for timeout, pending in waits[1:])
        assert elapsed >= 0.9, elapsed
        assert [ref["url"] for ref in result.references] == [
            "/posts/delayed-ugcPost-1234567890-example"
        ]
        assert (
            len([event for event in recorder.events if event["kind"] == "mouse.wheel"])
            == 1
        )
        page.assert_clean()

    async def test_an_unexpected_read_failure_warns_without_losing_valid_progress(
        self, caplog
    ):
        class DecodeFailure(bytes):
            def decode(self, *_args, **_kwargs):
                raise RuntimeError("payload decode exploded")

        recorder = TraceRecorder(
            "feed-unexpected-read-failure",
            _COMMON_ALLOWED | {"response.body.start", "response.body.finish"},
        )
        clock = FakeClock(recorder)
        broken = ScriptedResponse(
            recorder,
            "https://www.linkedin.com/feed/",
            DecodeFailure(b"payload"),
        )
        valid = self._response(recorder, "valid-ugcPost-1234567890-example")
        page = _page(recorder).script("evaluate:root_content", _root("Feed content"))
        page.script("evaluate:feed_sort", "unknown")
        page.script("evaluate:feed_post_boundaries", {"posts": []})
        page.script(
            "mouse.wheel",
            lambda: (page.emit("response", broken), page.emit("response", valid)),
        )
        reader = _reader(page)

        async with boundaries(recorder, clock):
            with (
                caplog.at_level(logging.WARNING, logger=feed_module.__name__),
                recorder.context("extract_feed", "feed"),
            ):
                result = await reader.extract_feed(num_posts=1)

        records = [
            record
            for record in caplog.records
            if record.message.startswith("Unhandled error in feed _read task:")
        ]
        assert len(records) == 1
        assert "payload decode exploded" in records[0].message
        assert [ref["url"] for ref in result.references] == [
            "/posts/valid-ugcPost-1234567890-example"
        ]
        page.assert_clean()

    async def test_duplicate_urls_do_not_satisfy_the_target_or_reset_staleness(self):
        recorder = TraceRecorder(
            "feed-duplicate-progress",
            _COMMON_ALLOWED | {"response.body.start", "response.body.finish"},
        )
        clock = FakeClock(recorder)
        duplicate = self._response(recorder, "same-ugcPost-1234567890-example")
        page = _page(recorder).script("evaluate:root_content", _root("Feed content"))
        page.script("evaluate:feed_sort", "unknown")
        page.script("evaluate:feed_post_boundaries", {"posts": []})
        page.script(
            "mouse.wheel",
            *[lambda: page.emit("response", duplicate) for _ in range(4)],
        )
        reader = _reader(page)

        async with boundaries(recorder, clock):
            with recorder.context("extract_feed", "feed"):
                result = await reader.extract_feed(num_posts=2)

        wheels = [event for event in recorder.events if event["kind"] == "mouse.wheel"]
        assert len(wheels) == 4
        assert [ref["url"] for ref in result.references] == [
            "/posts/same-ugcPost-1234567890-example"
        ]
        page.assert_clean()


class TestFeedOutputBoundaries:
    """Text governs whether captured references are meaningful output."""

    @pytest.mark.parametrize(
        ("raw", "expected_text", "reference_count", "warns"),
        [
            ("", "", 0, False),
            (" \n ", "", 1, False),
            (
                "More profiles for you\nAbout\nAccessibility\nTalent Solutions",
                RATE_LIMITED_SECTION_TEXT,
                0,
                True,
            ),
            ("Readable feed content", "Readable feed content", 1, False),
        ],
        ids=("exact-empty", "whitespace", "chrome-only", "readable"),
    )
    async def test_text_and_reference_boundaries(
        self, raw, expected_text, reference_count, warns, caplog
    ):
        recorder = TraceRecorder(
            f"feed-output-{reference_count}-{warns}", _COMMON_ALLOWED
        )
        clock = FakeClock(recorder)
        page = _page(recorder).script("evaluate:root_content", _root(raw))
        page.script("evaluate:feed_sort", "unknown")
        if raw and not warns:
            page.script("evaluate:feed_post_boundaries", {"posts": []})
        reader = _reader(page)
        captures = _FeedCaptures()
        captures.urls[
            "https://www.linkedin.com/posts/output-ugcPost-1234567890-example"
        ] = None

        async with boundaries(recorder, clock):
            with (
                caplog.at_level(logging.WARNING, logger=feed_module.__name__),
                recorder.context("extract_feed", "feed"),
            ):
                result = await reader._extract_feed_body(
                    "https://www.linkedin.com/feed/",
                    1,
                    captures,
                    [],
                    sort_by=None,
                )

        assert result.text == expected_text
        assert len(result.references) == reference_count
        warning = "returned only LinkedIn chrome (likely rate-limited)"
        assert (warning in caplog.text) is warns
        page.assert_clean()


class TestFeedSort:
    @pytest.mark.parametrize("current", ["recent", "unknown"])
    async def test_current_or_unavailable_sort_leaves_the_feed_control_alone(
        self, current
    ):
        recorder = TraceRecorder("feed-sort-unchanged", _COMMON_ALLOWED)
        page = _page(recorder).script("evaluate:root_content", _root("Feed content"))
        page.script("evaluate:feed_sort", current, current)
        page.script("evaluate:feed_post_boundaries", {"posts": []})

        async with boundaries(recorder, FakeClock(recorder)):
            with recorder.context("extract_feed", "feed"):
                result = await _reader(page).extract_feed(
                    max_scrolls=0, sort_by="recent"
                )

        assert result.effective_sort == current
        assert result.text == "Feed content"
        assert [
            event["arg"]
            for event in recorder.events
            if event.get("operation") == "feed_sort"
        ] == ["read", "read"]
        page.assert_clean()

    @staticmethod
    def _response(recorder, slug, started_at, *, release=None):
        url = "https://www.linkedin.com/feed/"
        body = f'{{"postSlugUrl":"https://www.linkedin.com/posts/{slug}"}}'
        captured = ScriptedResponse(recorder, url, body.encode(), release=release)
        return SimpleNamespace(
            url=url,
            request=SimpleNamespace(timing={"startTime": started_at}),
            body=captured.body,
        )

    async def test_switch_ignores_old_responses_across_the_option_click(self):
        recorder = TraceRecorder(
            "feed-sort-recent",
            _COMMON_ALLOWED | {"response.body.start", "response.body.finish"},
        )
        page = _page(recorder)
        before = {"posts": [{"text": "Top feed", "urn": None}]}
        after = {"posts": [{"text": "Recent feed", "urn": None}]}
        page.script("evaluate:feed_post_boundaries", after, after)
        release_old_body = asyncio.Event()
        old = self._response(recorder, "old-activity-123-example", 100)
        slow = self._response(
            recorder, "slow-activity-234-example", 200, release=release_old_body
        )
        click_gap = self._response(recorder, "gap-activity-345-example", 299)
        late = self._response(recorder, "late-activity-456-example", 299)
        recent = self._response(recorder, "recent-activity-567-example", 301)

        def initial_load():
            page.emit("response", old)
            page.emit("response", slow)
            return "top"

        def choose_recent():
            # Menu rendering yields before the option is clicked at 300.
            page.emit("response", click_gap)
            page.emit("response", late)
            release_old_body.set()
            page.emit("response", recent)
            return {"clickedAt": 300, "before": before}

        page.script(
            "evaluate:feed_sort", initial_load, choose_recent, "top", "recent", "recent"
        )
        page.script("evaluate:root_content", _root("Recent feed"))
        async with boundaries(recorder, FakeClock(recorder)):
            with recorder.context("extract_feed", "feed"):
                result = await _reader(page).extract_feed(
                    num_posts=1, max_scrolls=0, sort_by="recent"
                )

        assert result.effective_sort == "recent"
        assert result.text == "Recent feed"
        assert [ref["url"] for ref in result.references] == [
            "/posts/recent-activity-567-example"
        ]
        page.assert_clean()

    @pytest.mark.parametrize("label", ["top", "recent"])
    async def test_unconfirmed_click_discards_stale_captures_and_resumes_pagination(
        self, label
    ):
        recorder = TraceRecorder(
            "feed-sort-unconfirmed",
            _COMMON_ALLOWED
            | {
                "response.body.start",
                "response.body.finish",
                "mouse.move",
                "mouse.wheel",
            },
        )
        page = _page(recorder).script("evaluate:root_content", _root("Top feed"))
        unchanged = {"posts": [{"text": "Top feed\n1 like", "urn": None}]}
        count_only_change = {"posts": [{"text": "Top feed\n2 likes", "urn": None}]}
        old = self._response(recorder, "old-activity-123-example", 100)
        unverified = self._response(recorder, "unverified-activity-234-example", 301)
        scrolled = self._response(recorder, "scrolled-activity-345-example", 900)

        def initial_load():
            page.emit("response", old)
            return "top"

        def choose_recent():
            page.emit("response", unverified)
            return {"clickedAt": 300, "before": unchanged}

        page.script(
            "evaluate:feed_sort",
            initial_load,
            choose_recent,
            *([label] * 6),
        )
        page.script(
            "evaluate:feed_post_boundaries",
            *([count_only_change] * (6 if label == "recent" else 1)),
        )
        page.script("mouse.wheel", lambda: page.emit("response", scrolled))

        async with boundaries(recorder, FakeClock(recorder)):
            with recorder.context("extract_feed", "feed"):
                result = await _reader(page).extract_feed(
                    num_posts=5, max_scrolls=1, sort_by="recent"
                )

        assert result.effective_sort == ("unknown" if label == "recent" else "top")
        assert result.text == "Top feed"
        # Neither the stale pre-click permalink nor the unverified transition
        # permalink leaks; fresh post-timeout scroll pagination is still captured.
        assert [ref["url"] for ref in result.references] == [
            "/posts/scrolled-activity-345-example"
        ]
        assert [
            event["key"]
            for event in recorder.events
            if event["kind"] == "keyboard.press"
        ] == ["Escape"]
        page.assert_clean()

    async def test_late_refresh_after_timeout_never_mixes_old_permalink(self):
        recorder = TraceRecorder(
            "feed-sort-late-refresh",
            _COMMON_ALLOWED
            | {
                "response.body.start",
                "response.body.finish",
                "mouse.move",
                "mouse.wheel",
            },
        )
        page = _page(recorder).script("evaluate:root_content", _root("Recent feed"))
        before = {"posts": [{"text": "Top post", "urn": "urn:li:activity:100"}]}
        late_dom = {"posts": [{"text": "Recent post", "urn": "urn:li:activity:200"}]}
        old = self._response(recorder, "old-activity-100-example", 100)
        late = self._response(recorder, "recent-activity-200-example", 800)

        def initial_load():
            page.emit("response", old)
            return "top"

        def choose_recent():
            return {"clickedAt": 300, "before": before}

        page.script(
            "evaluate:feed_sort",
            initial_load,
            choose_recent,
            *([("recent")] * 6),
        )
        page.script("evaluate:feed_post_boundaries", *([before] * 5), late_dom)
        page.script("mouse.wheel", lambda: page.emit("response", late))

        async with boundaries(recorder, FakeClock(recorder)):
            with recorder.context("extract_feed", "feed"):
                result = await _reader(page).extract_feed(
                    num_posts=5, max_scrolls=1, sort_by="recent"
                )

        assert result.effective_sort == "unknown"
        urls = [ref["url"] for ref in result.references]
        assert "/posts/old-activity-100-example" not in urls
        assert "/feed/update/urn:li:activity:200/" in urls
        assert "/posts/recent-activity-200-example" in urls
        page.assert_clean()

    async def test_late_body_after_transition_never_enters_post_switch_captures(self):
        recorder = TraceRecorder(
            "feed-sort-late-body",
            _COMMON_ALLOWED | {"response.body.start", "response.body.finish"},
        )
        page = _page(recorder).script("evaluate:root_content", _root("Recent feed"))
        before = {"posts": [{"text": "Top post", "urn": "urn:li:activity:100"}]}
        after = {"posts": [{"text": "Recent post", "urn": "urn:li:activity:200"}]}
        release_late_top = asyncio.Event()
        late_top = self._response(
            recorder, "late-top-activity-100-example", 150, release=release_late_top
        )
        recent = self._response(recorder, "recent-activity-200-example", 350)

        def initial_load():
            page.emit("response", late_top)
            return "top"

        def choose_recent():
            page.emit("response", recent)
            return {"clickedAt": 300, "before": before, "locale": "en"}

        def read_after_confirm():
            release_late_top.set()
            return after

        page.script(
            "evaluate:feed_sort", initial_load, choose_recent, "recent", "recent"
        )
        page.script("evaluate:feed_post_boundaries", after, read_after_confirm)

        async with boundaries(recorder, FakeClock(recorder)):
            with recorder.context("extract_feed", "feed"):
                result = await _reader(page).extract_feed(
                    num_posts=5, max_scrolls=0, sort_by="recent"
                )

        assert result.effective_sort == "recent"
        assert [ref["url"] for ref in result.references] == [
            "/feed/update/urn:li:activity:200/",
            "/posts/recent-activity-200-example",
        ]
        page.assert_clean()

    async def test_missing_sort_option_keeps_top_feed_captures(self):
        recorder = TraceRecorder(
            "feed-sort-missing-choice",
            _COMMON_ALLOWED | {"response.body.start", "response.body.finish"},
        )
        page = _page(recorder).script("evaluate:root_content", _root("Top feed"))
        old = self._response(recorder, "old-activity-123-example", 100)

        page.script("goto", lambda: page.emit("response", old))
        page.script("evaluate:feed_sort", "top", False, "top")
        page.script("evaluate:feed_post_boundaries", {"posts": []})
        evaluate = page.evaluate

        async def allow_initial_capture(*args, **kwargs):
            # Give the navigation response its turn before the sort click.
            await asyncio.sleep(0)
            return await evaluate(*args, **kwargs)

        async with boundaries(recorder, FakeClock(recorder)):
            with (
                recorder.context("extract_feed", "feed"),
                patch.object(page, "evaluate", allow_initial_capture),
            ):
                result = await _reader(page).extract_feed(
                    max_scrolls=0, sort_by="recent"
                )

        assert result.effective_sort == "top"
        assert result.text == "Top feed"
        assert [ref["url"] for ref in result.references] == [
            "/posts/old-activity-123-example"
        ]
        page.assert_clean()


class TestFeedPostBoundaries:
    """The per-post boundary read pairs each reference with its post (#817)."""

    async def test_a_rendered_post_emits_a_paired_reference(self):
        recorder = TraceRecorder("feed-paired-posts", _COMMON_ALLOWED)
        clock = FakeClock(recorder)
        page = _page(recorder).script("evaluate:root_content", _root("Feed content"))
        page.script("evaluate:feed_sort", "unknown")
        page.script(
            "evaluate:feed_post_boundaries",
            {
                "posts": [
                    {
                        "text": "Ada writes about engines",
                        "urn": "urn:li:activity:7214916299838103554",
                    }
                ]
            },
        )
        reader = _reader(page)

        async with boundaries(recorder, clock):
            with recorder.context("extract_feed", "feed"):
                result = await reader._extract_feed_body(
                    "https://www.linkedin.com/feed/",
                    1,
                    _FeedCaptures(),
                    [],
                    sort_by=None,
                )

        assert result.references == [
            {
                "kind": "feed_post",
                "url": "/feed/update/urn:li:activity:7214916299838103554/",
                "context": "feed",
                "text": "Ada writes about engines",
                "value": "urn:li:activity:7214916299838103554",
            }
        ]
        page.assert_clean()

    async def test_a_failing_boundary_read_falls_back_to_unpaired_references(
        self,
    ):
        recorder = TraceRecorder("feed-boundary-read-failure", _COMMON_ALLOWED)
        clock = FakeClock(recorder)
        page = _page(recorder).script("evaluate:root_content", _root("Feed content"))
        page.script("evaluate:feed_sort", "unknown")
        page.script("evaluate:feed_post_boundaries", RuntimeError("detached frame"))
        reader = _reader(page)
        captures = _FeedCaptures()
        captures.urls[
            "https://www.linkedin.com/posts/fallback-activity-1234567890-ex"
        ] = None

        async with boundaries(recorder, clock):
            with recorder.context("extract_feed", "feed"):
                try:
                    result = await reader._extract_feed_body(
                        "https://www.linkedin.com/feed/",
                        1,
                        captures,
                        [],
                        sort_by=None,
                    )
                except RuntimeError:
                    result = None

        assert result is not None
        assert result.text == "Feed content"
        assert [ref["url"] for ref in result.references] == [
            "/posts/fallback-activity-1234567890-ex"
        ]
        page.assert_clean()


class TestDrainListenerTasks:
    """Teardown of the feed response reads, on every path out of it.

    The reads are fire-and-forget: ``_extract_feed_once`` unsubscribes the
    response listener before it drains, so once this helper returns nothing
    in the process holds a reference that could still stop them. Every case
    here is therefore about what is left running afterwards.
    """

    @staticmethod
    async def _blocked_read() -> asyncio.Task[None]:
        """A started, cooperative read that never finishes on its own.

        Stands in for ``resp.body()`` on a response whose body never
        arrives, which is what the browser probe for this behaviour drove.
        """
        started = asyncio.Event()

        async def read() -> None:
            started.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(read())
        await started.wait()
        return task

    async def test_an_empty_list_is_a_no_op(self):
        begun = time.monotonic()
        await FeedReader._drain_listener_tasks([])
        assert time.monotonic() - begun < 0.5

    async def test_an_empty_list_never_suspends(self):
        """The fast path deliberately carries no checkpoint.

        The one at the end of the helper exists to deliver a deadline the
        shield held off, and there is no shield on this path: adding a
        checkpoint here would instead hand the caller's own pending
        cancellation to a teardown that did nothing. A counter that only
        advances when this task yields is what separates the two, and it
        has to be read without awaiting anything in between.
        """
        turns = 0

        async def count_turns() -> None:
            nonlocal turns
            while True:
                turns += 1
                await asyncio.sleep(0)

        counter = asyncio.create_task(count_turns())
        await asyncio.sleep(0)
        before = turns
        try:
            await FeedReader._drain_listener_tasks([])
            after = turns
        finally:
            counter.cancel()

        assert before > 0, "the counter never started"
        assert after == before

    async def test_reads_that_finish_are_left_alone_and_their_failures_read(self):
        order: list[int] = []

        async def read(index: int) -> None:
            await asyncio.sleep(0.01)
            if index == 1:
                raise ValueError("body decode failed")
            order.append(index)

        reads = [asyncio.create_task(read(index)) for index in range(3)]
        begun = time.monotonic()
        await FeedReader._drain_listener_tasks(reads)
        elapsed = time.monotonic() - begun

        assert order == [0, 2]
        assert all(task.done() for task in reads)
        assert not any(task.cancelled() for task in reads)
        # Left unretrieved, the failure resurfaces from the loop long after
        # the feed call returned. ``_log_traceback`` is the flag
        # ``Task.__del__`` reads for that, and no public API exposes it.
        assert reads[1]._log_traceback is False
        assert elapsed < 1.0

    async def test_a_stuck_read_is_cancelled_without_failing_the_call(self, caplog):
        """The ordinary slow-response path, with no outer cancellation.

        The read is cancelled here by the helper itself, so reading its
        result has to account for that: a bare ``exception()`` on it would
        re-raise the ``CancelledError`` and turn a successful feed call into
        a cancelled one from inside its own ``finally``.
        """
        read = await self._blocked_read()

        begun = time.monotonic()
        with caplog.at_level(logging.WARNING):
            await FeedReader._drain_listener_tasks([read])
        elapsed = time.monotonic() - begun

        assert read.cancelled()
        # Two seconds of settling; the cancel is honoured well inside the
        # second that follows, so nothing is reported as left behind.
        assert 1.9 <= elapsed < 3.0, elapsed
        assert "leaking" not in caplog.text

    async def test_a_failed_read_is_still_read_when_the_drain_is_cancelled(self):
        """Cancelling the caller used to skip the consumption step entirely.

        The failure then belongs to nobody: the listener is gone, the feed
        call is unwinding, and the loop reports it whenever the task is
        finally collected.
        """

        async def read() -> None:
            raise ValueError("body decode failed")

        failed = asyncio.create_task(read())
        await asyncio.wait({failed})
        blocked = await self._blocked_read()

        drain = asyncio.create_task(FeedReader._drain_listener_tasks([failed, blocked]))
        await asyncio.sleep(0.05)
        drain.cancel()

        done, _pending = await asyncio.wait({drain}, timeout=2.0)
        assert done == {drain}
        assert failed._log_traceback is False

    async def test_cancelling_the_drain_still_cancels_the_reads(self):
        """The caller's cancellation reaches this helper mid-wait.

        A tool timeout lands here, and previously the first
        ``asyncio.wait`` just propagated it: measured against a real
        ``resp.body()``, the read stayed pending afterwards with
        ``cancelling() == 0``, with the listener already unsubscribed.
        """
        read = await self._blocked_read()

        drain = asyncio.create_task(FeedReader._drain_listener_tasks([read]))
        # Let the drain reach its first wait before cancelling it.
        await asyncio.sleep(0.05)
        drain.cancel()

        done, _pending = await asyncio.wait({drain}, timeout=2.0)

        assert done == {drain}
        # Cancellation is not converted into a successful teardown.
        assert drain.cancelled()
        # The read was asked to stop, and being cooperative it is already
        # finished by the time the helper gives up ownership of it.
        assert read.cancelling() >= 1
        assert read.done()
        assert read.cancelled()

    async def test_a_repeated_cancellation_still_leaves_the_reads_cancelled(self):
        """A second request lands while the helper is already in teardown."""
        read = await self._blocked_read()

        drain = asyncio.create_task(FeedReader._drain_listener_tasks([read]))
        await asyncio.sleep(0.05)
        drain.cancel()
        await asyncio.sleep(0)
        drain.cancel()

        done, _pending = await asyncio.wait({drain}, timeout=2.0)
        assert done == {drain}
        assert drain.cancelled()
        assert read.cancelling() >= 1

        finished, _still = await asyncio.wait({read}, timeout=2.0)
        assert finished == {read}
        assert read.cancelled()

    async def test_a_second_cancellation_inside_the_cleanup_still_reports(self, caplog):
        """The shield holds off AnyIO's delivery, not a plain ``cancel()``.

        The cooperative case above cannot see this: both reads are settled
        by the time the second request lands, so nothing is left to read or
        report. Here a failure arrived before the cancel and a read outlives
        it, and the second request cuts the bounded wait short between the
        two.
        """

        async def failing() -> None:
            raise ValueError("body decode failed")

        failed = asyncio.create_task(failing())
        await asyncio.wait({failed})

        release = asyncio.Event()
        started = asyncio.Event()

        async def stubborn() -> None:
            started.set()
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass

        read = asyncio.create_task(stubborn())
        await started.wait()
        drain = asyncio.create_task(FeedReader._drain_listener_tasks([failed, read]))

        try:
            with caplog.at_level(logging.WARNING):
                await asyncio.sleep(0.05)
                drain.cancel()
                # Land the second request inside the bounded wait. The cancel
                # loop and that wait are one stretch with no await between
                # them, so a read that has been asked to stop means the drain
                # is already suspended in it.
                for _ in range(100):
                    await asyncio.sleep(0)
                    if read.cancelling() >= 1:
                        break
                assert read.cancelling() >= 1, "drain never reached its cleanup"
                drain.cancel()

                done, _pending = await asyncio.wait({drain}, timeout=2.0)

            assert done == {drain}
            assert drain.cancelled()
            # The read refused the cancel, so it is genuinely still running
            # and has to be named rather than passed over in silence.
            assert not read.done()
            assert "leaking 1 task(s)" in caplog.text
            # And the failure that landed before any of this is read, not
            # left for the loop to report against an unrelated call.
            assert failed._log_traceback is False
        finally:
            release.set()
            await asyncio.wait({drain, read}, timeout=2.0)

    async def test_a_tool_deadline_does_not_cut_the_bounded_cleanup_short(self):
        """FastMCP runs every tool call inside ``anyio.fail_after``.

        That scope re-delivers its cancellation on every loop iteration
        until the task leaves it, so an unshielded wait in the teardown is
        cancelled again as soon as it starts. A read that unwinds within a
        single iteration cannot show this, because the one iteration it
        needs is granted either way; this one awaits on its cleanup path,
        which is what makes the difference observable.
        """
        started = asyncio.Event()
        unwound = False

        async def read() -> None:
            nonlocal unwound
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                for _ in range(20):
                    await asyncio.sleep(0)
                unwound = True

        task = asyncio.create_task(read())
        await started.wait()

        with pytest.raises(TimeoutError):
            with anyio.fail_after(0.2):
                await FeedReader._drain_listener_tasks([task])

        # Asserted without awaiting anything first: further loop iterations
        # would let the read unwind on its own, and the assertions would then
        # hold whether or not the cleanup was shielded.
        assert task.cancelling() >= 1
        assert unwound
        assert task.done()

    async def test_a_deadline_falling_due_inside_the_shield_still_fires(
        self, skip_loop_time
    ):
        """The shield can swallow the moment a deadline comes due.

        AnyIO skips a shielded scope while delivering, and the restart on
        the way out runs inside this task, where it can only schedule
        delivery for the next turn. The ``fail_after(0.2)`` case above
        never reaches that: its deadline is already past before the first
        wait ends, so the cancel is delivered before the shield is entered.
        Here it first comes due while the shield is open, and a caller that
        does not suspend again would carry the expired deadline to a
        successful return.
        """
        started = asyncio.Event()
        # Outlasts the drain's two-second wait on any host. The read's
        # cleanup crosses it on the loop's clock instead.
        timeout = 30.0
        crossed = False

        async def read() -> None:
            nonlocal crossed
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                # The drain has cancelled this read and waits for it inside
                # its shield, so the deadline falls due with the shield open.
                # The drain resumes on a later pass of the loop than the one
                # that runs the expired deadline.
                skip_loop_time(timeout)
                crossed = True

        task = asyncio.create_task(read())
        await started.wait()

        reached_the_caller = False
        with pytest.raises(TimeoutError):
            with anyio.fail_after(timeout):
                await FeedReader._drain_listener_tasks([task])
                # Nothing between here and the scope's close suspends, which
                # is exactly get_feed's own report_progress when the client
                # sent no progress token.
                reached_the_caller = True

        assert crossed, "the deadline did not fall due inside the cleanup"
        assert not reached_the_caller
        assert task.cancelling() >= 1

    async def test_a_read_refusing_cancellation_cannot_outlast_the_ceiling(
        self, caplog
    ):
        """The three-second ceiling the docstring claims, measured.

        Waiting on ``gather`` waits for the requested cancellation to
        *complete*, so a read that swallows ``CancelledError`` held teardown
        open for as long as it liked. The outer deadline here is an
        ``asyncio.wait`` rather than a ``wait_for``, which would cancel the
        drain itself and measure something else.
        """
        release = asyncio.Event()
        started = asyncio.Event()
        cancels = 0

        async def stubborn() -> None:
            nonlocal cancels
            started.set()
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancels += 1

        read = asyncio.create_task(stubborn())
        await started.wait()
        drain = asyncio.create_task(FeedReader._drain_listener_tasks([read]))

        try:
            with caplog.at_level(logging.WARNING):
                begun = time.monotonic()
                done, _pending = await asyncio.wait({drain}, timeout=4.5)
                elapsed = time.monotonic() - begun

            assert done == {drain}, "drain still running 4.5s into a 3s ceiling"
            assert drain.exception() is None
            # Two seconds of settling plus one after the cancel, and nothing
            # spent waiting on the cancellation itself to be honoured.
            assert 2.9 <= elapsed < 4.0, elapsed
            assert cancels == 1
            assert not read.done()
            assert "leaking 1 task(s)" in caplog.text
        finally:
            release.set()
            await asyncio.wait({drain, read}, timeout=2.0)


async def test_listener_drain_waits_two_seconds_then_cancels_with_one_second_cap(
    monkeypatch,
):
    waits: list[float | None] = []

    async def blocked() -> None:
        await asyncio.Event().wait()

    task = asyncio.create_task(blocked())

    async def wait(
        pending: Any, *, timeout: float | None = None
    ) -> tuple[set[Any], set[Any]]:
        waits.append(timeout)
        return set(), set(pending)

    monkeypatch.setattr(asyncio, "wait", wait)

    await FeedReader._drain_listener_tasks([task])

    assert task.cancelled()
    assert waits == [2.0, 1.0]


async def test_listener_drain_logs_an_uncooperative_task(monkeypatch, caplog):
    class PendingTask:
        cancelled = False

        def cancel(self) -> None:
            self.cancelled = True

        def done(self) -> bool:
            return False

    task = PendingTask()

    waits: list[float | None] = []

    async def wait(
        _pending: Any, *, timeout: float | None = None
    ) -> tuple[set[Any], set[Any]]:
        waits.append(timeout)
        return set(), {task}

    monkeypatch.setattr(asyncio, "wait", wait)

    with caplog.at_level(logging.WARNING):
        await FeedReader._drain_listener_tasks([cast(asyncio.Task[None], task)])

    assert task.cancelled is True
    assert waits == [2.0, 1.0]
    assert "leaking 1 task(s)" in caplog.text


class TestFeedToolDeadline:
    """A tool deadline that comes due inside the cleanup shield.

    ``_drain_listener_tasks`` shields its bounded teardown, and AnyIO does
    not deliver into a shielded scope: on the way out it can only schedule
    delivery for the next turn. ``get_feed`` then calls ``report_progress``,
    which suspends only when the client sent a progress token, so the two
    cases have to be driven separately. Both go over a real client session
    against a real ``anyio.fail_after``. The tool deadline outlasts the
    session start and the drain's two-second wait on any host, and the
    fake read's cleanup crosses it on the loop's clock, once the drain has
    cancelled the read and waits for it inside the shield.
    """

    TIMEOUT = 30.0

    @staticmethod
    def _server_and_reads(mcp_timeout: float, cross_the_deadline: Callable[[], None]):
        from linkedin_mcp_server.tools.feed import register_feed_tools

        reads: list[asyncio.Task[None]] = []

        async def extract_feed(
            num_posts: int = 1,
            max_scrolls: int | None = None,
            *,
            sort_by: str | None = None,
        ) -> FeedSection:
            started = asyncio.Event()

            async def read() -> None:
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    # Runs inside the shield. The drain resumes on a later
                    # pass of the loop than the one that runs the expired
                    # deadline.
                    cross_the_deadline()

            task = asyncio.create_task(read())
            reads.append(task)
            await started.wait()
            await FeedReader._drain_listener_tasks([task])
            return FeedSection(text="synthetic feed", references=[])

        mcp = FastMCP("deadline-test")
        register_feed_tools(mcp, tool_timeout=mcp_timeout)
        return mcp, reads, SimpleNamespace(extract_feed=extract_feed)

    async def _call(self, skip_loop_time: Callable[[float], None], use_session: bool):
        from fastmcp import Client

        from linkedin_mcp_server.tools import feed as feed_tools

        crossed: list[bool] = []

        def cross_the_deadline() -> None:
            skip_loop_time(self.TIMEOUT)
            crossed.append(True)

        mcp, reads, extractor = self._server_and_reads(self.TIMEOUT, cross_the_deadline)
        try:
            with patch.object(
                feed_tools,
                "get_ready_extractor",
                AsyncMock(return_value=extractor),
            ):
                async with Client(mcp) as client:
                    if use_session:
                        # No progress token: report_progress never suspends.
                        result = await client.session.call_tool(
                            "get_feed", {"num_posts": 1}
                        )
                    else:
                        # Client.call_tool installs a progress handler, so the
                        # request carries a token and report_progress awaits.
                        result = await client.call_tool(
                            "get_feed", {"num_posts": 1}, raise_on_error=False
                        )
        finally:
            for task in reads:
                if not task.done():
                    task.cancel()
            if reads:
                await asyncio.wait(reads, timeout=2.0)

        assert crossed, "the deadline did not fall due inside the cleanup"
        return result

    async def test_the_deadline_fires_without_a_progress_token(self, skip_loop_time):
        result = await self._call(skip_loop_time, use_session=True)

        assert result.is_error, "expired call returned a feed result"
        assert "timed out" in str(result.content)

    async def test_the_deadline_fires_with_a_progress_token(self, skip_loop_time):
        result = await self._call(skip_loop_time, use_session=False)

        assert result.is_error, "expired call returned a feed result"
        assert "timed out" in str(result.content)
