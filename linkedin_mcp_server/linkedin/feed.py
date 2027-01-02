"""Home-feed reading with SDUI permalink capture."""

from __future__ import annotations

from typing import Any

import asyncio
import logging
import math

import anyio
import anyio.lowlevel
from patchright.async_api import TimeoutError as PlaywrightTimeoutError

from linkedin_mcp_server.core.exceptions import LinkedInOperationError
from linkedin_mcp_server.error_diagnostics import build_issue_diagnostics
from linkedin_mcp_server.linkedin.content import PageContentReader
from linkedin_mcp_server.linkedin.contracts import (
    RATE_LIMITED_SECTION_TEXT,
    ExtractedSection,
)
from linkedin_mcp_server.linkedin.feed_payload import (
    POST_SLUG_URL_RE,
    build_feed_references,
    is_feed_payload_response,
)
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.session import PageSession
from linkedin_mcp_server.linkedin.text import (
    filter_linkedin_noise_lines,
    truncate_linkedin_noise,
)

logger = logging.getLogger(__name__)

# collectPostBoundaries: pair each rendered feed post with its own URN.
# The scroll-progress signal and the text read stay as they are; this second
# walk answers the question the flat structures cannot — which post a
# captured URL belongs to (#817). Identity comes only from a post URN in a
# `data-urn` or `data-id` attribute that belongs to the boundary itself: an
# element inside a nested article belongs to that embedded post, and a
# permalink anchor proves only that a post is linked, not that it is this
# one. A boundary that does not name exactly one post gets no URN, and the
# caller emits no paired reference for it rather than a guessed one.
FEED_POST_BOUNDARIES_JS = r"""() => {
    const POST_URN = /^urn:li:(activity|share|ugcPost):\d+$/;
    const collectPostBoundaries = main => {
        const roots = Array.from(
            main.querySelectorAll('article, [data-id^="urn:li:activity:"]')
        );
        const outermost = roots.filter(
            root => !roots.some(other => other !== root && other.contains(root))
        );
        return outermost.map(root => {
            const owned = element => {
                const article = element.closest('article');
                return !article || article === root || !root.contains(article);
            };
            const ids = [...new Set(
                [root, ...root.querySelectorAll('[data-urn],[data-id]')]
                    .filter(owned)
                    .flatMap(element => [
                        element.getAttribute('data-urn'),
                        element.getAttribute('data-id'),
                    ])
                    .filter(value => POST_URN.test(value || ''))
            )];
            return {
                text: (root.innerText || '').trim(),
                urn: ids.length === 1 ? ids[0] : null,
            };
        });
    };
    const main = document.querySelector('main');
    return { posts: main ? collectPostBoundaries(main) : [] };
}"""


class FeedReader:
    """Read the home feed and the post permalinks its SDUI payloads carry."""

    # Stop waiting on a stalled response body inside the scroll loop after
    # 5 seconds so later scroll polls do not block, while keeping the task alive
    # until teardown so slow valid downloads still deliver their post links.
    _SLOW_READ_WAIT_CAP = 5.0
    # Like search_jobs, stop scrolling within 60 seconds. Stop sooner if the
    # call needs that time to return the posts already loaded.
    _FEED_SCROLL_BUDGET = 60.0
    _FEED_EXTRACT_RESERVE = 8.0

    def __init__(
        self,
        session: PageSession,
        navigator: PageNavigator,
        content: PageContentReader,
    ):
        self._session = session
        self._navigator = navigator
        self._content = content
        self._pending_read_started: dict[asyncio.Task[None], float] = {}

    @staticmethod
    async def _drain_listener_tasks(pending: list[asyncio.Task[None]]) -> None:
        """Bounded teardown for fire-and-forget response listener tasks.

        The feed scroll loop appends a read task per matching response;
        those tasks must finish (or be cancelled) before we leave the
        extractor or the event loop's "Task exception was never retrieved"
        warnings will surface unrelated errors. The caps below let a stuck
        ``resp.body()`` call burn at most three seconds of teardown budget.
        """
        if not pending:
            return
        try:
            await asyncio.wait(pending, timeout=2.0)
        finally:
            # Cancel on *every* exit of that wait, the caller's own cancellation
            # included. The response listener is unsubscribed before we get here,
            # so no one else will ever ask these reads to stop; returning through
            # the cancelled path without asking left a real ``resp.body()``
            # running with no cancellation requested at all.
            for task in pending:
                if not task.done():
                    task.cancel()
            # FastMCP wraps each tool call in ``anyio.fail_after``, whose scope
            # re-delivers its cancellation on every loop iteration until the task
            # leaves it. Unshielded, the wait below would be cancelled before the
            # reads it watches can act on the cancel above, which is the case the
            # budget exists for. The shield covers a bounded wait only, and the
            # outer cancellation resumes as soon as the scope closes.
            with anyio.CancelScope(shield=True):
                try:
                    await asyncio.wait(pending, timeout=1.0)
                finally:
                    # A shield only holds off AnyIO's own delivery, so a second
                    # plain ``Task.cancel()`` still cuts that wait short. Read
                    # and report the reads as they actually stand, or a failure
                    # that arrived before the cancel is left for the loop to
                    # report and a task still running is left unmentioned.
                    leftover = [task for task in pending if not task.done()]
                    for task in pending:
                        if task.done() and not task.cancelled():
                            # Consume the failure; unretrieved, it reaches the
                            # loop's handler long after the feed call returned.
                            task.exception()
                    if leftover:
                        logger.warning(
                            "SDUI feed listener tasks did not drain after cancel; leaking %d task(s)",
                            len(leftover),
                        )
        # A deadline that first comes due inside the shield has nowhere to land:
        # AnyIO skips a shielded scope while delivering, and the restart on the
        # way out runs in this very task, so it can only schedule delivery for the
        # next turn. get_feed's next step is report_progress, which never suspends
        # when the client sent no progress token, and the expired call would then
        # return a result. This unshielded checkpoint is that next turn. It is
        # outside the block above so that a cancellation already on its way keeps
        # propagating without waiting on anything.
        await anyio.lowlevel.checkpoint()

    async def extract_feed(
        self,
        num_posts: int = 10,
        max_scrolls: int | None = None,
    ) -> ExtractedSection:
        """Read the LinkedIn home feed, scrolling until *num_posts* are loaded.

        *max_scrolls* caps the scroll loop; None keeps the default of 12.
        """
        try:
            return await self._extract_feed_once(num_posts, max_scrolls)
        except LinkedInOperationError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("Failed to extract feed: %s", e)
            return ExtractedSection(
                text="",
                references=[],
                error=build_issue_diagnostics(e, context="extract_feed"),
            )

    async def _extract_feed_once(
        self,
        num_posts: int,
        max_scrolls: int | None = None,
    ) -> ExtractedSection:
        """Single attempt: navigate, scroll until post count, extract."""
        url = "https://www.linkedin.com/feed/"
        page = self._session.page

        # Post permalinks live in the SDUI pagination response (field:
        # "postSlugUrl"). The initial /feed/ HTML embeds the same data in
        # an RSC flight payload. Listen for both during the whole scroll
        # loop. ``seen_urls`` doubles as the locale-independent scroll
        # progress signal, replacing the previous "Feed post" innerText
        # marker that broke on non-English UIs.
        captured_urls: list[str] = []
        seen_urls: set[str] = set()
        pending_reads: list[asyncio.Task[None]] = []
        self._pending_read_started.clear()

        def _handle_response(resp: Any) -> None:
            if not is_feed_payload_response(resp.url):
                return

            async def _read() -> None:
                try:
                    body = await resp.body()
                except Exception:  # noqa: BLE001
                    return
                if not body:
                    return
                text = body.decode("utf-8", errors="replace")
                for match in POST_SLUG_URL_RE.finditer(text):
                    post_url = f"https://www.linkedin.com/posts/{match.group('slug')}"
                    if post_url not in seen_urls:
                        seen_urls.add(post_url)
                        captured_urls.append(post_url)

            task = asyncio.create_task(_read())
            pending_reads.append(task)
            self._pending_read_started[task] = self._session.monotonic()

        page.on("response", _handle_response)
        try:
            return await self._extract_feed_body(
                url,
                num_posts,
                captured_urls,
                pending_reads,
                max_scrolls,
            )
        finally:
            try:
                # The very object that was registered, never a fresh equivalent:
                # Playwright matches a listener by identity, so a re-created
                # closure removes nothing and leaves the read subscribed for the
                # rest of the page's life. The drain below runs either way,
                # because a removal that raised is exactly the case where the
                # reads still need stopping.
                page.remove_listener("response", _handle_response)
            except Exception:
                logger.debug(
                    "Failed to remove feed response listener",
                    exc_info=True,
                )
            try:
                await self._drain_listener_tasks(pending_reads)
            finally:
                self._pending_read_started.clear()

    async def _extract_feed_body(
        self,
        url: str,
        num_posts: int,
        captured_urls: list[str],
        pending_reads: list[asyncio.Task[None]],
        max_scrolls: int | None = None,
    ) -> ExtractedSection:
        page = self._session.page
        await self._navigator._navigate_to_page(url)
        await self._session.check_rate_limit()

        try:
            await page.wait_for_selector("main")
        except PlaywrightTimeoutError:
            logger.debug("No <main> element found on %s", url)

        await self._session.dismiss_modal()

        try:
            await page.wait_for_function(
                """() => {
                    const main = document.querySelector('main');
                    if (!main) return false;
                    return main.innerText.length > 200;
                }""",
                timeout=10000,
            )
        except PlaywrightTimeoutError:
            logger.debug("Feed content did not appear on %s", url)

        # The feed has its own scroll container — window.scrollTo is a no-op.
        # mouse.wheel over the viewport center triggers the real scroll.
        _MAX_SCROLLS = 12
        _MAX_STALE = 3
        _BATCH_WAIT = 6.0
        _WHEEL_DELTA = 2000
        _IN_LOOP_DRAIN_TIMEOUT = 1.0
        stale_count = 0

        viewport = page.viewport_size or {"width": 1280, "height": 720}
        cx, cy = viewport["width"] // 2, viewport["height"] // 2
        await page.mouse.move(cx, cy)

        scroll_budget = self._FEED_SCROLL_BUDGET
        try:
            call_deadline = anyio.current_effective_deadline()
        except anyio.NoEventLoopError:
            call_deadline = math.inf
        if not math.isinf(call_deadline):
            call_left = max(
                0.0, call_deadline - anyio.current_time() - self._FEED_EXTRACT_RESERVE
            )
            scroll_budget = min(scroll_budget, call_left)
        scroll_deadline = self._session.monotonic() + scroll_budget

        scroll_limit = max_scrolls if max_scrolls is not None else _MAX_SCROLLS
        for i in range(scroll_limit):
            if self._session.monotonic() >= scroll_deadline:
                break
            count = len(captured_urls)
            logger.debug("Feed scroll %d: %d permalinks captured", i, count)
            if count >= num_posts:
                break

            await page.mouse.wheel(0, _WHEEL_DELTA)

            new_count = count
            for _ in range(int(_BATCH_WAIT)):
                remaining = scroll_deadline - self._session.monotonic()
                if remaining <= 0:
                    break
                await self._session.delay(min(1.0, remaining))
                # Drain in-flight response reads so captured_urls reflects
                # everything Playwright already delivered. Without this,
                # the count comparison races: the wheel fires a network
                # response, the listener creates a read task, and the loop
                # sleeps and re-checks before _read() finishes appending —
                # producing false-stale verdicts.
                remaining = scroll_deadline - self._session.monotonic()
                if pending_reads and remaining > 0:
                    now = self._session.monotonic()
                    eligible = [
                        task
                        for task in pending_reads
                        if task.done()
                        or now - self._pending_read_started.get(task, now)
                        < self._SLOW_READ_WAIT_CAP
                    ]
                    if eligible:
                        done, _still = await asyncio.wait(
                            eligible, timeout=min(_IN_LOOP_DRAIN_TIMEOUT, remaining)
                        )
                        if done:
                            # Surface unexpected exceptions. _read() catches
                            # expected playwright errors, but a parser bug
                            # would otherwise vanish into the loop. Log them
                            # rather than raising so a single bad response
                            # doesn't abort the whole scroll session.
                            for result in await asyncio.gather(
                                *done, return_exceptions=True
                            ):
                                if isinstance(result, BaseException):
                                    logger.warning(
                                        "Unhandled error in feed _read task: %r",
                                        result,
                                    )
                            for task in done:
                                self._pending_read_started.pop(task, None)
                    pending_reads[:] = [t for t in pending_reads if not t.done()]
                if self._session.monotonic() >= scroll_deadline:
                    break
                new_count = len(captured_urls)
                if new_count > count:
                    break

            if self._session.monotonic() >= scroll_deadline:
                break
            if new_count > count:
                stale_count = 0
            else:
                stale_count += 1
                logger.debug(
                    "Feed stale scroll %d/%d (still at %d permalinks)",
                    stale_count,
                    _MAX_STALE,
                    new_count,
                )
                if stale_count >= _MAX_STALE:
                    logger.debug("Feed stopped producing new posts")
                    break

        # Give any in-flight response reads a beat to finish recording URLs.
        remaining = scroll_deadline - self._session.monotonic()
        if remaining > 0:
            await self._session.delay(min(0.2, remaining))
        else:
            logger.debug("Feed scroll budget expired. Extracting loaded posts.")

        raw_result = await self._content._extract_root_content(["main"])
        raw = raw_result["text"]

        if not raw:
            return ExtractedSection(text="", references=[])
        truncated = truncate_linkedin_noise(raw)
        if not truncated and raw.strip():
            logger.warning(
                "Page %s returned only LinkedIn chrome (likely rate-limited)", url
            )
            return ExtractedSection(text=RATE_LIMITED_SECTION_TEXT, references=[])
        cleaned = filter_linkedin_noise_lines(truncated)
        try:
            post_boundaries = await self._session.run_on_linkedin(
                FEED_POST_BOUNDARIES_JS
            )
        except Exception:
            # The pairing read is additive: its failure must not cost a
            # feed that already extracted cleanly.
            logger.debug("Feed post boundary read failed", exc_info=True)
            post_boundaries = None
        if pending_reads:
            # Drain in-flight reads before building references, then cancel any
            # still-stuck reads here so teardown in finally does not spend a
            # second 2-second wait past a tight call deadline.
            drain_cap = 2.0
            if not math.isinf(call_deadline):
                drain_cap = min(
                    drain_cap, max(0.0, call_deadline - anyio.current_time() - 1.5)
                )
            if drain_cap > 0:
                done, _still = await asyncio.wait(pending_reads, timeout=drain_cap)
                if done:
                    for result in await asyncio.gather(*done, return_exceptions=True):
                        if isinstance(result, BaseException):
                            logger.warning(
                                "Unhandled error in feed _read task: %r",
                                result,
                            )
                    for task in done:
                        self._pending_read_started.pop(task, None)
            still_pending = [t for t in pending_reads if not t.done()]
            if still_pending:
                for task in still_pending:
                    task.cancel()
                with anyio.CancelScope(shield=True):
                    await asyncio.wait(still_pending, timeout=1.0)
                    for task in still_pending:
                        if task.done() and not task.cancelled():
                            task.exception()
                        if task.done():
                            self._pending_read_started.pop(task, None)
                await anyio.lowlevel.checkpoint()
            pending_reads[:] = [t for t in pending_reads if not t.done()]
        return ExtractedSection(
            text=cleaned,
            references=build_feed_references(
                raw_result["references"],
                captured_urls,
                post_boundaries=(post_boundaries or {}).get("posts"),
            ),
        )
