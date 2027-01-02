"""Generic page and overlay section capture."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Flag, auto
from urllib.parse import parse_qs, urlparse, urlsplit

import logging
import math
import time

import asyncio
from typing import Any

import anyio
import anyio.lowlevel
from patchright.async_api import TimeoutError as PlaywrightTimeoutError

from linkedin_mcp_server.core.destination import (
    is_another_site,
    linkedin_element,
    raise_if_off_linkedin,
)
from linkedin_mcp_server.core.exceptions import (
    LinkedInOperationError,
    OffLinkedInLandingError,
)
from linkedin_mcp_server.core.throttle import throttle_evidence, throttled_count
from linkedin_mcp_server.core.utils import _FIND_MAIN_SCROLL_CONTAINER_JS
from linkedin_mcp_server.error_diagnostics import build_issue_diagnostics
from linkedin_mcp_server.linkedin.content import PageContentReader
from linkedin_mcp_server.linkedin.contracts import (
    list_incomplete_section_error,
    RATE_LIMITED_SECTION_TEXT,
    ExtractedSection,
    unsettled_page_section_error,
)
from linkedin_mcp_server.linkedin.feed_payload import (
    append_permalink_references,
    canonical_post_id,
    decode_post_urn_timestamp,
    extract_post_urn_id,
    is_permalink_payload_response,
    merge_post_id_aliases,
    permalink_paths_from_payload,
    post_id_aliases_from_payload,
    post_reference_stats,
)
from linkedin_mcp_server.linkedin.link_metadata import build_references
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.session import PageSession
from linkedin_mcp_server.linkedin.text import (
    DETAIL_CAPTURE_EN_US,
    JOB_POSTING_EN_US,
    DetailCaptureTextTable,
    JobPostingTextTable,
    detail_capture_text_for_language,
    filter_linkedin_noise_lines,
    truncate_linkedin_noise,
)

logger = logging.getLogger(__name__)

# Backoff before retrying a temporarily blocked page. Owned here rather than
# copied, because the job-page reads that still sit on the facade share it: two
# constants would let one relocation give the two retry paths different policies
# without anything failing.
RATE_LIMIT_RETRY_DELAY = 5.0

# Wheel loading (CaptureMode.WHEEL_LOAD). The delta matches the feed's wheel
# scroll. A list stops loading after this many rounds in a row without growth,
# and never wheels more than the round ceiling unless the caller's max_scrolls
# says otherwise.
_WHEEL_LOAD_DELTA = 2000
_WHEEL_LOAD_PAUSE = 1.5
_WHEEL_LOAD_MAX_STALE = 3
_WHEEL_LOAD_MAX_ROUNDS = 20
_DEEP_SCROLL_DEFAULT_ROUNDS = 15
_DEEP_SCROLL_EXTRACT_RESERVE = 8.0
_DEEP_SCROLL_MAX_BUDGET = 90.0
_INVALID_DEEP_SCROLL_STATE = "Scroll state probe returned an unexpected payload."
# The button label can also occur inside a post. Check its ancestors to identify list controls.
_DEEP_SCROLL_IN_CARD = """el => Boolean(el.closest('[role="listitem"], article'))"""
# Length of the text in <main>: the only progress signal the loop needs, and
# one that reads the same in every locale. A function expression, as
# PageSession.run_on_linkedin takes it.
_WHEEL_LOAD_TEXT_LENGTH = (
    "() => { const wheelLoadMain = document.querySelector('main');"
    " return (wheelLoadMain?.innerText || '').length; }"
)


# The scroll range and visible wheel target depend on the rendered layout.
_DEEP_SCROLL_STATE = (
    "(function deepScrollState() {"
    + _FIND_MAIN_SCROLL_CONTAINER_JS
    + """
    const main = document.querySelector('main');
    const length = main ? main.innerText.length : 0;
    const container = findMainScrollContainer();
    if (container) {
        const {left, top, right, bottom} = clipToViewport(container);
        if (right > left && bottom > top) {
            return {length, x: (left + right) / 2, y: (top + bottom) / 2,
                    scrollTop: container.scrollTop, scrollHeight: container.scrollHeight,
                    clientHeight: container.clientHeight, isContainer: true};
        }
    }

    let x = window.innerWidth / 2;
    let y = window.innerHeight / 2;
    if (main) {
        const {left, top, right, bottom} = clipToViewport(main);
        if (right > left && bottom > top) {
            x = (left + right) / 2;
            y = (top + bottom) / 2;
        }
    }
    const scroller = document.scrollingElement || document.documentElement || document.body;
    return {length, x, y, scrollTop: scroller ? scroller.scrollTop : 0,
            scrollHeight: scroller ? scroller.scrollHeight : 0,
            clientHeight: window.innerHeight, isContainer: false};
})"""
)
_DEEP_SCROLL_ADVANCE = (
    "(function deepScrollAdvance() {"
    + _FIND_MAIN_SCROLL_CONTAINER_JS
    + """
    const container = findMainScrollContainer();
    if (container) {
        const {left, top, right, bottom} = clipToViewport(container);
        if (right > left && bottom > top) {
            container.scrollTop = container.scrollHeight;
            return {scrollTop: container.scrollTop, scrollHeight: container.scrollHeight,
                    clientHeight: container.clientHeight};
        }
    }

    const scroller = document.scrollingElement || document.documentElement || document.body;
    window.scrollTo(0, scroller.scrollHeight);
    return {scrollTop: window.scrollY, scrollHeight: scroller.scrollHeight,
            clientHeight: window.innerHeight};
})"""
)


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _parse_deep_scroll_state(raw: object) -> tuple[int, dict[str, float] | None] | None:
    if not isinstance(raw, bool) and isinstance(raw, int):
        return raw, None
    if not isinstance(raw, dict):
        return None

    length = _finite_number(raw.get("length"))
    if length is None:
        return None
    target: dict[str, float] = {}
    for key in ("x", "y", "scrollTop", "scrollHeight", "clientHeight"):
        number = _finite_number(raw.get(key))
        if number is None:
            return None
        target[key] = number
    return int(length), target


class OverlayRootNotFoundError(RuntimeError):
    """The overlay read found neither accepted overlay root on the page."""


class CaptureMode(Flag):
    """Independent post-navigation behaviors applied during section capture."""

    STANDARD = 0
    ACTIVITY = auto()
    SEARCH_RESULTS = auto()
    COMPANY_PEOPLE = auto()
    DETAILS = auto()
    OVERLAY = auto()
    POST_PERMALINKS = auto()
    JOB_POSTING = auto()
    WHEEL_LOAD = auto()
    SETTLE = auto()
    DEEP_SCROLL = auto()


@dataclass(frozen=True)
class CapturePlan:
    """Immutable policy for one section capture."""

    mode: CaptureMode = CaptureMode.STANDARD
    max_scrolls: int | None = None
    permalink_cap: int | None = None
    include_published_at: bool = False
    max_posts: int | None = None
    since_date: str | None = None
    until_date: str | None = None
    stop_on_since_date: bool = False
    deadline: float | None = None
    reference_cap: int | None = None


def deep_scroll_budget(tool_timeout: float) -> float:
    # Standard MCP clients time out around 120 seconds. Cap deep scrolling at
    # 90 seconds so it can return collected posts with time_budget even when
    # the server's timeout is 180 or 300 seconds.
    return min(tool_timeout * 0.85, _DEEP_SCROLL_MAX_BUDGET)


def capture_plan_for_url(url: str, max_scrolls: int | None = None) -> CapturePlan:
    """Translate a generic compatibility URL into its historical capture policy."""
    path = urlparse(url).path
    mode = CaptureMode.STANDARD
    if "/recent-activity/" in path or (
        "/company/" in path and path.rstrip("/").endswith("/posts")
    ):
        mode |= CaptureMode.ACTIVITY | CaptureMode.POST_PERMALINKS
    if "/search/results/" in path:
        mode |= CaptureMode.SEARCH_RESULTS
    if path.startswith("/search/results/content"):
        mode |= CaptureMode.POST_PERMALINKS
    if "/company/" in path and "/people/" in path:
        mode |= CaptureMode.COMPANY_PEOPLE
    if "/details/" in path:
        mode |= CaptureMode.DETAILS
    return CapturePlan(mode=mode, max_scrolls=max_scrolls)


# The profile main page loads in stages. Its first paint holds the top card and
# the sidebar only. About, Services, Activity and the other cards arrive later
# through React Server Component fetches (/flagship-web/rsc-action/actions/...),
# which start about 0.7 s after the load event and finish 2-3 s after it. A
# capture right after navigation returned the top card only (measured on a
# profile in 11/2026: 1,505 characters at first paint, 6,170 when settled, with
# the text unchanged for 1.7 s before the cards arrived). So text stability
# alone is not a safe signal. SETTLE waits for those fetches instead.
_LAZY_COMPONENT_PATH = "/flagship-web/rsc-action/actions/"
# One of those requests is a long-lived stream that stays open while the page
# is open (measured 11/2026: the cards were in after 1 s, the stream still open
# at 15 s). It marks that hydration started but is never waited for.
_LAZY_COMPONENT_STREAM = "/flagship-web/rsc-action/actions/server-stream-request"
_SETTLE_POLL = 0.5
# Text unchanged and no component fetch in flight for this long: settled.
_SETTLE_QUIET = 1.0
# How long to wait for the first component fetch before trusting the text alone.
_SETTLE_FIRST_FETCH = 4.0
# Without a tracker (main page already loaded before the capture started), the
# text alone must hold still longer than the 1.7 s gap measured above.
_SETTLE_FALLBACK_QUIET = 3.0
# Hard cap. The capture then reads what rendered and logs a warning.
_SETTLE_CAP = 15.0
# A function expression, as PageSession.run_on_linkedin takes it. Text length
# only, so it reads the same in every locale.
_SETTLE_TEXT_LENGTH = (
    "() => { const settleMain = document.querySelector('main');"
    " return (settleMain?.innerText || '').length; }"
)


def _is_lazy_component_request(url: str) -> bool:
    """True for the server-component fetches that fill in a profile page."""
    return _LAZY_COMPONENT_PATH in urlparse(url).path


class _HydrationTracker:
    """Count lazy component fetches started and still in flight on a page.

    Installed before navigation, like the permalink listener, because the
    first fetches start right after the load event.
    """

    def __init__(self, page: Any):
        self._page = page
        # Keyed by identity, holding the request so its id cannot be reused
        # while it is tracked. Playwright does not promise hashable requests.
        self._in_flight: dict[int, Any] = {}
        self.started = 0

    @property
    def pending(self) -> int:
        return len(self._in_flight)

    def install(self) -> None:
        self._page.on("request", self._on_request)
        self._page.on("requestfinished", self._on_done)
        self._page.on("requestfailed", self._on_done)

    def remove(self) -> None:
        for event, handler in (
            ("request", self._on_request),
            ("requestfinished", self._on_done),
            ("requestfailed", self._on_done),
        ):
            try:
                self._page.remove_listener(event, handler)
            except Exception:
                logger.debug("Failed to remove hydration listener", exc_info=True)

    def reset(self) -> None:
        """Forget an attempt that will be retried after a fresh navigation."""
        self._in_flight.clear()
        self.started = 0

    def _on_request(self, request: Any) -> None:
        try:
            url = request.url
        except Exception:  # noqa: BLE001
            return
        if _is_lazy_component_request(url):
            self.started += 1
            if urlparse(url).path.rstrip("/") != _LAZY_COMPONENT_STREAM:
                self._in_flight[id(request)] = request

    def _on_done(self, request: Any) -> None:
        self._in_flight.pop(id(request), None)


class _PermalinkResponseListener:
    """Collect post permalinks from payload responses while a page is captured.

    LinkedIn renders no permalink anchor per post on the content-search tab,
    so the permalinks are read from the JSON/document responses the way the
    feed reader reads its SDUI payloads. The response listener must be
    installed before navigation: the initial document response already
    carries the first batch of permalinks.
    """

    # Stop waiting on a slow body read inside mid-scroll drains after 5 seconds
    # so later rounds do not stall, while keeping the task alive until capture
    # ends so slow valid downloads still deliver their post links.
    _SLOW_READ_WAIT_CAP = 5.0
    _READ_DRAIN_TIMEOUT = 2.0
    _CANCEL_DRAIN_TIMEOUT = 1.0

    def __init__(self, page: Any, *, preserve_order: bool = False):
        self._page = page
        self._urls: list[str] = []
        self._seen: set[str] = set()
        self._post_id_aliases: dict[int, int] = {}
        self._pending: list[asyncio.Task[None]] = []
        self._pending_started: dict[asyncio.Task[None], float] = {}
        self._armed = False
        self._preserve_order = preserve_order

    def install(self) -> None:
        self._armed = True
        self._page.on("response", self._handle_response)

    def remove(self) -> None:
        self._armed = False
        try:
            # The registered closure itself, never an equivalent: Playwright
            # matches listeners by identity (see feed.py for the failure this
            # avoids: a re-created closure removes nothing).
            self._page.remove_listener("response", self._handle_response)
        except Exception:
            logger.debug(
                "Failed to remove permalink response listener",
                exc_info=True,
            )

    def _handle_response(self, response: Any) -> None:
        if not self._armed:
            return
        self._prune_pending()
        try:
            content_type = response.headers.get("content-type", "")
        except Exception:  # noqa: BLE001
            return
        if not is_permalink_payload_response(response.url, content_type):
            return

        async def _read() -> None:
            try:
                body = await response.body()
            except Exception:  # noqa: BLE001
                return
            if not body:
                return
            text = body.decode("utf-8", errors="replace")
            del body
            merge_post_id_aliases(
                self._post_id_aliases, post_id_aliases_from_payload(text)
            )
            paths = permalink_paths_from_payload(
                text,
                preserve_order=self._preserve_order,
            )
            for path in paths:
                if path not in self._seen:
                    self._seen.add(path)
                    self._urls.append(path)

        task = asyncio.create_task(_read())
        self._pending.append(task)
        self._pending_started[task] = time.monotonic()

    def _prune_pending(self) -> None:
        for task in self._pending:
            if task.done():
                if not task.cancelled():
                    task.exception()
                self._pending_started.pop(task, None)
        self._pending = [task for task in self._pending if not task.done()]

    async def drain_ready(
        self, timeout: float = 1.0, *, include_slow: bool = False
    ) -> None:
        """Give current reads time to finish and release completed tasks."""
        self._prune_pending()
        if not self._pending:
            return
        if include_slow:
            targets = list(self._pending)
        else:
            now = time.monotonic()
            targets = [
                task
                for task in self._pending
                if now - self._pending_started.get(task, now) < self._SLOW_READ_WAIT_CAP
            ]
        if targets:
            try:
                await asyncio.wait(targets, timeout=timeout)
            finally:
                self._prune_pending()

    def captured_count(self) -> int:
        """Return the number of distinct permalink paths captured."""
        return len(self._urls)

    def snapshot_paths(self) -> list[str]:
        """Return the paths captured so far in first-seen order."""
        return list(self._urls)

    def post_id_aliases(self) -> dict[int, int]:
        """Return paired post-ID aliases discovered across captured payloads."""
        return dict(self._post_id_aliases)

    async def collect(self) -> list[str]:
        """Await in-flight response reads, then snapshot the captured paths."""
        await self.drain_ready(timeout=self._READ_DRAIN_TIMEOUT, include_slow=True)
        return self.snapshot_paths()

    async def discard_attempt(self) -> None:
        """Drop URLs and in-flight reads from an attempt that will not be kept."""
        self._armed = False
        await self.drain()
        self._urls.clear()
        self._seen.clear()
        self._post_id_aliases.clear()
        self._pending_started.clear()

    async def drain(self) -> None:
        """Bounded teardown for fire-and-forget response listener tasks.

        The capture path appends a read task per matching response; those
        tasks must finish (or be cancelled) before we leave the extractor or
        the event loop's "Task exception was never retrieved" warnings will
        surface unrelated errors. The caps below let a stuck ``resp.body()``
        call burn at most three seconds of teardown budget.
        """
        pending = self._pending
        if not pending:
            return
        try:
            await asyncio.wait(pending, timeout=self._READ_DRAIN_TIMEOUT)
        finally:
            for task in pending:
                if not task.done():
                    task.cancel()
            with anyio.CancelScope(shield=True):
                try:
                    await asyncio.wait(pending, timeout=self._CANCEL_DRAIN_TIMEOUT)
                finally:
                    leftover = [task for task in pending if not task.done()]
                    for task in pending:
                        if task.done() and not task.cancelled():
                            task.exception()
                    if leftover:
                        logger.warning(
                            "Permalink listener tasks did not drain after "
                            "cancel; leaking %d task(s)",
                            len(leftover),
                        )
            await anyio.lowlevel.checkpoint()
        self._pending = [task for task in pending if not task.done()]
        for task in pending:
            if task.done():
                self._pending_started.pop(task, None)


class SectionCapture:
    """Capture one section from a loaded page or from an overlay dialog."""

    def __init__(
        self,
        session: PageSession,
        navigator: PageNavigator,
        content: PageContentReader,
        detail_text: DetailCaptureTextTable = DETAIL_CAPTURE_EN_US,
        job_posting_text: JobPostingTextTable = JOB_POSTING_EN_US,
    ):
        self._session = session
        self._navigator = navigator
        self._content = content
        self._detail_text = detail_text
        self._job_posting_text = job_posting_text

    async def extract_page(
        self,
        url: str,
        section_name: str,
        max_scrolls: int | None = None,
    ) -> ExtractedSection:
        """Compatibility adapter for generic URL-derived page capture."""
        return await self.capture(
            url,
            section_name,
            capture_plan_for_url(url, max_scrolls),
        )

    async def capture(
        self,
        url: str,
        section_name: str,
        plan: CapturePlan,
    ) -> ExtractedSection:
        """Navigate and capture a section according to an explicit plan."""
        # Installed before any navigation and removed after every attempt: the
        # initial document response is part of what the listener must catch,
        # and the retry would otherwise leak the first registration.
        listener: _PermalinkResponseListener | None = None
        if CaptureMode.POST_PERMALINKS in plan.mode:
            listener = _PermalinkResponseListener(
                self._session.page,
                preserve_order=CaptureMode.DEEP_SCROLL in plan.mode,
            )
            listener.install()
        tracker: _HydrationTracker | None = None
        if CaptureMode.SETTLE in plan.mode:
            tracker = _HydrationTracker(self._session.page)
            tracker.install()
        try:
            try:
                result = await self._capture_once(
                    url, section_name, plan, listener, tracker
                )
                if result.text != RATE_LIMITED_SECTION_TEXT:
                    return result

                if CaptureMode.OVERLAY in plan.mode:
                    logger.info(
                        "Retrying overlay %s after %.0fs backoff",
                        url,
                        RATE_LIMIT_RETRY_DELAY,
                    )
                else:
                    logger.info(
                        "Retrying %s after %.0fs backoff",
                        url,
                        RATE_LIMIT_RETRY_DELAY,
                    )
                if listener is not None:
                    # The noise-only first attempt never collected, but the
                    # listener already stored whatever payloads arrived. Drop
                    # those paths, ignore first-document traffic during the
                    # backoff, then arm again before the retry navigates.
                    listener.remove()
                    await listener.discard_attempt()
                await self._session.delay(RATE_LIMIT_RETRY_DELAY)
                if listener is not None:
                    listener.install()
                if tracker is not None:
                    tracker.reset()
                return await self._capture_once(
                    url, section_name, plan, listener, tracker
                )

            except LinkedInOperationError:
                raise
            except OverlayRootNotFoundError as e:
                logger.warning("Failed to extract overlay %s: %s", url, e)
                return ExtractedSection(
                    text="",
                    references=[],
                    error={
                        "error_type": type(e).__name__,
                        "error_message": str(e),
                    },
                )
            except Exception as e:  # noqa: BLE001
                # A redirect landing mid-read destroys the context under
                # whichever read was running, and that read's error would be
                # recorded instead of where the page went.
                landed = self._session.page.url
                if is_another_site(landed):
                    raise_if_off_linkedin(landed)
                is_overlay = CaptureMode.OVERLAY in plan.mode
                logger.warning(
                    "Failed to extract %s %s: %s",
                    "overlay" if is_overlay else "page",
                    url,
                    e,
                )
                return ExtractedSection(
                    text="",
                    references=[],
                    error=build_issue_diagnostics(
                        e,
                        context="extract_overlay" if is_overlay else "extract_page",
                        target_url=url,
                        section_name=section_name,
                    ),
                )

        finally:
            if tracker is not None:
                tracker.remove()
            if listener is not None:
                listener.remove()
                await listener.drain()

    async def _capture_once(
        self,
        url: str,
        section_name: str,
        plan: CapturePlan,
        permalink_capture: _PermalinkResponseListener | None = None,
        hydration: _HydrationTracker | None = None,
    ) -> ExtractedSection:
        """Single attempt to navigate and capture a section."""
        if plan.deadline is None:
            await self._navigator._navigate_to_page(url)
        else:
            await self._navigator._navigate_to_page(url, deadline=plan.deadline)
        if CaptureMode.OVERLAY in plan.mode:
            return await self._extract_overlay_content(url, section_name)
        return await self._extract_loaded_section(
            url,
            section_name,
            plan,
            permalink_capture=permalink_capture,
            hydration=hydration,
        )

    async def _settle(self, url: str, hydration: _HydrationTracker | None) -> bool:
        """Wait until a staged page has loaded its lazy cards. See _SETTLE_* above.

        Counts time in poll steps through the session delay, so the wait is the
        same under a fake clock. Returns False when the cap was reached.
        """
        quiet_needed = (
            _SETTLE_QUIET if hydration is not None else _SETTLE_FALLBACK_QUIET
        )
        last = await self._session.run_on_linkedin(_SETTLE_TEXT_LENGTH)
        elapsed = quiet = 0.0
        while elapsed < _SETTLE_CAP:
            await self._session.delay(_SETTLE_POLL)
            elapsed += _SETTLE_POLL
            length = await self._session.run_on_linkedin(_SETTLE_TEXT_LENGTH)
            busy = hydration is not None and hydration.pending > 0
            waiting_first = (
                hydration is not None
                and hydration.started == 0
                and elapsed < _SETTLE_FIRST_FETCH
            )
            if length != last or busy or waiting_first:
                last, quiet = length, 0.0
            else:
                quiet += _SETTLE_POLL
                if quiet >= quiet_needed:
                    logger.debug(
                        "Page %s settled after %.1fs, %d component fetches",
                        url,
                        elapsed,
                        hydration.started if hydration is not None else -1,
                    )
                    return True
        logger.warning("Page %s did not settle within %.0fs", url, _SETTLE_CAP)
        return False

    async def _extract_loaded_section(
        self,
        url: str,
        section_name: str,
        plan: CapturePlan,
        *,
        permalink_capture: _PermalinkResponseListener | None = None,
        hydration: _HydrationTracker | None = None,
    ) -> ExtractedSection:
        """Run an explicit post-navigation extraction plan on the current page."""
        await self._session.check_rate_limit()

        try:
            await self._session.page.wait_for_selector("main")
        except PlaywrightTimeoutError:
            logger.debug("No <main> element found on %s", url)

        await self._session.dismiss_modal()

        settled = True
        if CaptureMode.SETTLE in plan.mode:
            settled = await self._settle(url, hydration)

        if CaptureMode.ACTIVITY in plan.mode:
            try:
                await self._session.page.wait_for_function(
                    """() => {
                        const main = document.querySelector('main');
                        if (!main) return false;
                        return main.innerText.length > 200;
                    }""",
                    timeout=10000,
                )
            except PlaywrightTimeoutError:
                logger.debug("Activity feed content did not appear on %s", url)

        if CaptureMode.SEARCH_RESULTS in plan.mode:
            try:
                await self._session.page.wait_for_function(
                    """() => {
                        const main = document.querySelector('main');
                        if (!main) return false;
                        return main.innerText.length > 100;
                    }""",
                    timeout=10000,
                )
            except PlaywrightTimeoutError:
                logger.debug("Search results content did not appear on %s", url)

        # Employee text hydrates after the company header. The profile anchors
        # are the only stable structural signal that the listing has arrived.
        # Empty and restricted listings are common, so keep the shorter timeout.
        if CaptureMode.COMPANY_PEOPLE in plan.mode:
            try:
                await self._session.page.wait_for_function(
                    """() => {
                        const main = document.querySelector('main');
                        if (!main) return false;
                        return main.querySelectorAll('a[href*="/in/"]').length > 0;
                    }""",
                    timeout=5000,
                )
            except PlaywrightTimeoutError:
                logger.debug("Company people listing did not appear on %s", url)

        if CaptureMode.DETAILS in plan.mode:
            try:
                await self._session.page.wait_for_function(
                    self._detail_text.readiness_expression(),
                    timeout=10000,
                )
            except PlaywrightTimeoutError:
                logger.debug("Detail section content did not appear on %s", url)

        # Detail pages and the company /people/ listing (issue #1077) both
        # grow through a "Show more" button at the end of the list.
        pager_error: dict[str, str] | None = None
        clicks = 0
        # True once the loop saw the pager gone.
        ended = False
        if plan.mode & (CaptureMode.DETAILS | CaptureMode.COMPANY_PEOPLE):
            people = CaptureMode.COMPANY_PEOPLE in plan.mode
            pattern = (
                self._detail_text.people_pager_pattern
                if people
                else self._detail_text.expansion_button_pattern
            )
            max_clicks = plan.max_scrolls if plan.max_scrolls is not None else 5
            for i in range(max_clicks):
                if people:
                    # The people pager renders at the end of the list, so the
                    # page is at its end before each look.
                    await self._session.scroll_body(pause_time=0.5, max_scrolls=1)
                button = self._session.page.locator("main button").filter(
                    has_text=pattern
                )
                try:
                    if await button.count() == 0:
                        logger.debug("No 'Show more' button after %d clicks", i)
                        ended = True
                        break
                    # The people pager follows the list, so it is the last
                    # match in <main>.
                    target = button.last if people else button.first
                    if not await target.is_visible():
                        break
                    async with linkedin_element(target, timeout=2000) as button:
                        await button.scroll_into_view_if_needed(timeout=2000)
                        await button.click(timeout=2000)
                    clicks += 1
                    await self._session.delay(1.0)
                except OffLinkedInLandingError:
                    raise
                except PlaywrightTimeoutError:
                    logger.debug("Show more click timed out after %d clicks", i)
                    break
                except Exception as e:  # noqa: BLE001
                    logger.debug("Show more click failed: %s", e)
                    break

        # Some lists (the skills details page, issue #590) have no "Show more"
        # pager and ignore window.scrollTo: they append the next batch only on a
        # real wheel event over the page.
        wheel_error: dict[str, str] | None = None
        if CaptureMode.WHEEL_LOAD in plan.mode:
            wheel_error = await self._wheel_load(plan.max_scrolls)

        # A posting renders its header, apply controls and company boilerplate
        # before the description panel, so a page read once `<main>` exists
        # can come back whole except for the description. Nothing structural
        # marks the panel as loaded; its heading is the only signal, hence the
        # locale table. A timeout still extracts what rendered.
        if CaptureMode.JOB_POSTING in plan.mode:
            try:
                await self._session.page.wait_for_function(
                    self._job_posting_text.readiness_expression(),
                    timeout=10000,
                )
            except PlaywrightTimeoutError:
                logger.debug("Job description did not appear on %s", url)

        deep_metadata: dict[str, Any] | None = None
        deep_error: dict[str, str] | None = None
        if CaptureMode.DEEP_SCROLL in plan.mode:
            deep_metadata, deep_error = await self._deep_scroll(plan, permalink_capture)
        elif CaptureMode.ACTIVITY in plan.mode:
            scrolls = plan.max_scrolls if plan.max_scrolls is not None else 10
            await self._session.scroll_body(pause_time=1.0, max_scrolls=scrolls)
        else:
            scrolls = plan.max_scrolls if plan.max_scrolls is not None else 5
            await self._session.scroll_body(pause_time=0.5, max_scrolls=scrolls)

        # Checked after the read's own scroll, which can bring back a pager
        # the click loop saw gone.
        if CaptureMode.COMPANY_PEOPLE in plan.mode:
            pager_error = await self._pager_outlasted(clicks, ended=ended)

        raw_result = await self._content._extract_root_content(["main"])
        raw = raw_result["text"]

        if not raw and deep_metadata is None:
            return ExtractedSection(text="", references=[])
        truncated = truncate_linkedin_noise(raw)
        if not truncated and raw.strip() and deep_error is None:
            logger.warning(
                "Page %s returned only LinkedIn chrome (likely rate-limited)", url
            )
            if deep_metadata is not None:
                deep_metadata.update(post_reference_stats([]))
            return ExtractedSection(
                text=RATE_LIMITED_SECTION_TEXT, references=[], metadata=deep_metadata
            )
        cleaned = filter_linkedin_noise_lines(truncated)
        references = build_references(
            raw_result["references"],
            section_name,
            apply_cap=plan.until_date is None or permalink_capture is None,
            cap=plan.reference_cap,
        )
        post_id_aliases: dict[int, int] | None = None
        if permalink_capture is not None:
            captured = await permalink_capture.collect()
            post_id_aliases = permalink_capture.post_id_aliases()
            references = append_permalink_references(
                references,
                captured,
                context=section_name,
                cap=plan.permalink_cap,
                include_published_at=plan.include_published_at,
                dedupe_by_urn=plan.include_published_at,
                post_id_aliases=post_id_aliases,
                until_date=plan.until_date,
                dom_cap=(
                    plan.reference_cap
                    if plan.reference_cap is not None
                    else (
                        (15 if section_name == "search_results" else 12)
                        if plan.until_date is not None
                        else None
                    )
                ),
            )
        if deep_metadata is not None:
            deep_metadata.update(
                post_reference_stats(references, post_id_aliases=post_id_aliases)
            )
        error = deep_error or wheel_error or pager_error
        if error is None and not settled:
            error = unsettled_page_section_error(_SETTLE_CAP)
        return ExtractedSection(
            text=cleaned, references=references, error=error, metadata=deep_metadata
        )

    async def _move_mouse_to_visible_main(self) -> None:
        """Position the pointer inside the visible portion of `<main>`."""
        page = self._session.page
        viewport = page.viewport_size
        if viewport is None:
            viewport = await self._session.run_on_linkedin(
                "() => ({width: innerWidth, height: innerHeight})"
            )
        vp_width = float(viewport["width"])
        vp_height = float(viewport["height"])
        try:
            box = await page.locator("main").first.bounding_box(timeout=2000)
        except OffLinkedInLandingError:
            raise
        except Exception:
            box = None
        raise_if_off_linkedin(page.url)
        if box is not None:
            left = max(float(box["x"]), 0.0)
            top = max(float(box["y"]), 0.0)
            right = min(float(box["x"]) + float(box["width"]), vp_width)
            bottom = min(float(box["y"]) + float(box["height"]), vp_height)
            if right > left and bottom > top:
                await page.mouse.move((left + right) / 2, (top + bottom) / 2)
                return
        await page.mouse.move(vp_width / 2, vp_height / 2)

    async def _deep_scroll(
        self, plan: CapturePlan, permalink_capture: _PermalinkResponseListener | None
    ) -> tuple[dict[str, Any], dict[str, str] | None]:
        """Wheel the main list until it stops growing or reaches a plan limit."""
        page = self._session.page
        refused_before = throttled_count()
        parsed = _parse_deep_scroll_state(
            await self._session.run_on_linkedin(_DEEP_SCROLL_STATE)
        )
        last_length, target = parsed if parsed is not None else (0, None)
        if parsed is not None and target is None:
            await self._move_mouse_to_visible_main()

        post_ids: set[int | str] = set()
        eligible_post_ids: set[int | str] = set()
        dates: list[str] = []

        def remember_posts() -> None:
            if permalink_capture is None:
                return
            paths = permalink_capture.snapshot_paths()
            aliases = permalink_capture.post_id_aliases()
            post_ids.clear()
            eligible_post_ids.clear()
            dates.clear()
            for path in paths:
                raw_id = extract_post_urn_id(path)
                post_id: int | str = (
                    canonical_post_id(raw_id, aliases) if raw_id is not None else path
                )
                if post_id not in post_ids:
                    post_ids.add(post_id)
                    published = decode_post_urn_timestamp(path)
                    date_str = published.strftime("%Y-%m-%d") if published else None
                    if date_str is not None:
                        dates.append(date_str)
                    if (
                        plan.until_date is None
                        or date_str is None
                        or date_str <= plan.until_date
                    ):
                        eligible_post_ids.add(post_id)

        def remaining_scroll_budget() -> float | None:
            if plan.deadline is None:
                return None
            return (
                plan.deadline - self._session.monotonic() - _DEEP_SCROLL_EXTRACT_RESERVE
            )

        rounds = (
            plan.max_scrolls
            if plan.max_scrolls is not None
            else _DEEP_SCROLL_DEFAULT_ROUNDS
        )
        stale = scrolls_done = 0
        reason = "max_scrolls"
        error = None

        can_stop_on_since_date = plan.stop_on_since_date
        if (
            can_stop_on_since_date
            and CaptureMode.SEARCH_RESULTS in plan.mode
            and isinstance(page.url, str)
            and page.url.startswith(("http://", "https://"))
        ):
            sort_values = parse_qs(urlsplit(page.url).query).get("sortBy", [])
            can_stop_on_since_date = any("date_posted" in v for v in sort_values)

        def check_since_date() -> bool:
            if plan.since_date is None or not can_stop_on_since_date:
                return False
            # The first two dated posts may be pinned or featured.
            streak = 0
            for date in dates[2:]:
                streak = streak + 1 if date < plan.since_date else 0
                if streak == 3:
                    return True
            return False

        # Inspect initial document payloads before wheeling or clicking.
        if permalink_capture is not None:
            rem = remaining_scroll_budget()
            initial_drain = 1.0 if rem is None else max(0.0, min(1.0, rem))
            if initial_drain > 0:
                await permalink_capture.drain_ready(timeout=initial_drain)
            remember_posts()
        last_count = permalink_capture.captured_count() if permalink_capture else 0

        if parsed is None:
            if throttled_count() > refused_before:
                reason = "rate_limited"
                error = list_incomplete_section_error(
                    "LinkedIn throttled a request while the list loaded. "
                    + (throttle_evidence() or "")
                )
            else:
                reason = "invalid_state"
                error = list_incomplete_section_error(_INVALID_DEEP_SCROLL_STATE)
            rounds = 0
        elif plan.max_posts is not None and len(eligible_post_ids) >= plan.max_posts:
            reason = "max_posts"
            rounds = 0
        elif check_since_date():
            reason = "since_date_reached"
            rounds = 0

        for _ in range(rounds):
            rem = remaining_scroll_budget()
            if rem is not None and rem <= 0:
                reason = "time_budget"
                break

            remaining = 0.0
            delta_y = _WHEEL_LOAD_DELTA
            if target is not None:
                raise_if_off_linkedin(page.url)
                await page.mouse.move(target["x"], target["y"])
                client_height = target["clientHeight"]
                remaining = max(
                    0.0,
                    target["scrollHeight"] - (target["scrollTop"] + client_height),
                )
                distance = remaining + client_height
                if math.isfinite(distance):
                    delta_y = max(delta_y, int(distance))
            raise_if_off_linkedin(page.url)
            await page.mouse.wheel(0, delta_y)
            scrolls_done += 1

            if target is not None and remaining > 20:
                parsed_after = _parse_deep_scroll_state(
                    await self._session.run_on_linkedin(_DEEP_SCROLL_STATE)
                )
                if (
                    parsed_after is not None
                    and (after_target := parsed_after[1]) is not None
                    and after_target["scrollTop"] <= target["scrollTop"] + 1
                    and after_target["scrollTop"] + after_target["clientHeight"]
                    < after_target["scrollHeight"] - 20
                    and parsed_after[0] <= last_length
                ):
                    await self._session.run_on_linkedin(_DEEP_SCROLL_ADVANCE)

            rem = remaining_scroll_budget()
            pause = (
                _WHEEL_LOAD_PAUSE
                if rem is None
                else max(0.0, min(_WHEEL_LOAD_PAUSE, rem))
            )
            if pause > 0:
                await self._session.delay(pause)
            if permalink_capture is not None:
                rem = remaining_scroll_budget()
                drain_t = 1.0 if rem is None else max(0.0, min(1.0, rem))
                if drain_t > 0:
                    await permalink_capture.drain_ready(timeout=drain_t)

            rem = remaining_scroll_budget()
            can_click = rem is None or rem > 1.5
            click_deadline = (
                None
                if plan.deadline is None
                else plan.deadline - _DEEP_SCROLL_EXTRACT_RESERVE - 1.0
            )
            if (
                can_click
                and throttled_count() == refused_before
                and await self._click_deep_scroll_more(deadline=click_deadline)
            ):
                rem = remaining_scroll_budget()
                click_pause = 1.0 if rem is None else max(0.0, min(1.0, rem))
                if click_pause > 0:
                    await self._session.delay(click_pause)
                if permalink_capture is not None:
                    rem = remaining_scroll_budget()
                    drain_t = 1.0 if rem is None else max(0.0, min(1.0, rem))
                    if drain_t > 0:
                        await permalink_capture.drain_ready(timeout=drain_t)

            count = permalink_capture.captured_count() if permalink_capture else 0
            parsed_next = _parse_deep_scroll_state(
                await self._session.run_on_linkedin(_DEEP_SCROLL_STATE)
            )
            if throttled_count() > refused_before:
                reason = "rate_limited"
                error = list_incomplete_section_error(
                    "LinkedIn throttled a request while the list loaded. "
                    + (throttle_evidence() or "")
                )
                break

            if permalink_capture is not None:
                remember_posts()
            if parsed_next is None:
                reason = "invalid_state"
                error = list_incomplete_section_error(_INVALID_DEEP_SCROLL_STATE)
                break
            length, next_target = parsed_next
            if plan.max_posts is not None and len(eligible_post_ids) >= plan.max_posts:
                reason = "max_posts"
                break
            if check_since_date():
                reason = "since_date_reached"
                break

            rem = remaining_scroll_budget()
            if rem is not None and rem <= 0:
                reason = "time_budget"
                break

            still_scrolling = (
                target is not None
                and next_target is not None
                and next_target["scrollTop"] > target["scrollTop"] + 1
                and next_target["scrollTop"] + next_target["clientHeight"]
                < next_target["scrollHeight"] - 20
            )
            if count > last_count or length > last_length or still_scrolling:
                stale = 0
            else:
                stale += 1
            if stale >= _WHEEL_LOAD_MAX_STALE:
                reason = "complete"
                break
            last_count, last_length = count, length
            target = next_target

        remember_posts()
        return (
            {
                "scrolls_done": scrolls_done,
                "posts_found": len(post_ids),
                "oldest_date": min(dates, default=None),
                "newest_date": max(dates, default=None),
                "reason": reason,
                "throttled": reason == "rate_limited",
            },
            error,
        )

    async def _click_deep_scroll_more(self, *, deadline: float | None = None) -> bool:
        """Look for a visible list expansion button from the bottom of the list."""
        page = self._session.page
        raise_if_off_linkedin(page.url)
        try:
            lang = await self._session.run_on_linkedin(
                "() => document.documentElement.lang || ''"
            )
        except OffLinkedInLandingError:
            raise
        except Exception:
            return False
        if not isinstance(lang, str):
            return False
        normalized = lang.strip().lower()
        if not normalized:
            return False
        detail_text = (
            self._detail_text
            if any(
                code.lower() == normalized for code in self._detail_text.page_languages
            )
            else detail_capture_text_for_language(normalized)
        )
        if detail_text is None:
            return False
        buttons = page.locator("main button").filter(
            has_text=detail_text.expansion_button_pattern
        )

        def step_timeout_ms() -> int | None:
            if deadline is None:
                return 2000
            left_ms = int((deadline - self._session.monotonic()) * 1000)
            return None if left_ms < 150 else min(2000, left_ms)

        try:
            total = await buttons.count()
            for index in range(total - 1, -1, -1):
                timeout_ms = step_timeout_ms()
                if timeout_ms is None:
                    return False
                candidate = buttons.nth(index)
                if not await candidate.is_visible():
                    continue
                async with linkedin_element(candidate, timeout=timeout_ms) as target:
                    if await target.evaluate(_DEEP_SCROLL_IN_CARD) is True:
                        continue
                    timeout_ms = step_timeout_ms()
                    if timeout_ms is None:
                        return False
                    await target.scroll_into_view_if_needed(timeout=timeout_ms)
                    timeout_ms = step_timeout_ms()
                    if timeout_ms is None:
                        return False
                    await target.click(timeout=timeout_ms)
                return True
        except OffLinkedInLandingError:
            raise
        except Exception:
            logger.debug("Could not click the list expansion button", exc_info=True)
        return False

    async def _pager_outlasted(
        self, clicks: int, *, ended: bool
    ) -> dict[str, str] | None:
        """The ``list_incomplete`` error when the people pager outlasted the loop.

        Runs once the page is scrolled to its end. Returns None once the pager
        is gone or hidden. A pager still shown after the click loop stopped,
        whether its budget ran out, a click failed or a late batch brought it
        back, means the list holds more than the read loaded. A check that
        fails cannot show the list ended, so it reports it incomplete too,
        unless the loop already saw the pager gone (``ended``).
        """
        try:
            button = self._session.page.locator("main button").filter(
                has_text=self._detail_text.people_pager_pattern
            )
            if await button.count() == 0 or not await button.last.is_visible():
                return None
        except OffLinkedInLandingError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.debug("Show more check failed: %s", e)
            if ended:
                return None
        logger.warning("Show more pager still shown after %d clicks", clicks)
        return list_incomplete_section_error(
            f'The read stopped after {clicks} "Show more results" clicks before '
            "the list showed its end; a higher max_scrolls or another call may "
            "return more."
        )

    async def _wheel_load(self, max_scrolls: int | None) -> dict[str, str] | None:
        """Wheel over the page until the text in ``<main>`` stops growing.

        Wheels at the viewport centre, as the feed does. It stops after
        ``_WHEEL_LOAD_MAX_STALE`` rounds in a row without growth, or after
        ``max_scrolls`` rounds (``_WHEEL_LOAD_MAX_ROUNDS`` when unset).

        Returns None once the list stopped growing, or the ``list_incomplete``
        section error when the ceiling ended the read first or LinkedIn
        throttled a request while the list loaded: a refused batch leaves the
        list as flat as its end does.
        """
        page = self._session.page
        viewport = page.viewport_size or {"width": 1280, "height": 720}
        await page.mouse.move(viewport["width"] // 2, viewport["height"] // 2)
        rounds = max_scrolls if max_scrolls is not None else _WHEEL_LOAD_MAX_ROUNDS
        refused_before = throttled_count()
        last = await self._session.run_on_linkedin(_WHEEL_LOAD_TEXT_LENGTH)
        stale = 0
        for i in range(rounds):
            await page.mouse.wheel(0, _WHEEL_LOAD_DELTA)
            await self._session.delay(_WHEEL_LOAD_PAUSE)
            length = await self._session.run_on_linkedin(_WHEEL_LOAD_TEXT_LENGTH)
            if length > last:
                last, stale = length, 0
                continue
            stale += 1
            if stale >= _WHEEL_LOAD_MAX_STALE:
                logger.debug("Wheel load stopped growing after %d rounds", i + 1)
                if throttled_count() > refused_before:
                    return list_incomplete_section_error(
                        "LinkedIn throttled a request while the list loaded. "
                        + (throttle_evidence() or "")
                    )
                return None
        logger.warning("Wheel load hit its ceiling of %d rounds", rounds)
        return list_incomplete_section_error(
            f"The read reached its limit of {rounds} scroll rounds before the "
            "list showed its end; a higher max_scrolls may return more."
        )

    async def _extract_overlay(
        self,
        url: str,
        section_name: str,
        plan: CapturePlan | None = None,
    ) -> ExtractedSection:
        """Compatibility seam for explicit overlay capture."""
        return await self.capture(
            url,
            section_name,
            plan or CapturePlan(CaptureMode.OVERLAY),
        )

    async def _extract_overlay_once(
        self,
        url: str,
        section_name: str,
    ) -> ExtractedSection:
        """Compatibility seam for a single overlay attempt."""
        return await self._capture_once(
            url,
            section_name,
            CapturePlan(CaptureMode.OVERLAY),
        )

    async def _extract_overlay_content(
        self,
        url: str,
        section_name: str,
    ) -> ExtractedSection:
        """Extract content from the loaded overlay without dismissing it."""
        await self._session.check_rate_limit()

        try:
            await self._session.page.wait_for_selector(
                "dialog[open], .artdeco-modal__content"
            )
        except PlaywrightTimeoutError:
            logger.debug(
                "Overlay wait timed out on %s; checking roots at read time", url
            )

        # Do not dismiss the contact-info modal. Only the source from this read
        # may authorize contact content; its body fallback must never do so (#1094).
        raw_result = await self._content._extract_root_content(
            ["dialog[open]", ".artdeco-modal__content"],
        )
        if raw_result.get("source") != "root":
            if raw_result.get("source") == "body":
                # Preserve the old main-then-body noise heuristic, not its payload.
                # Body-wide classification alone changes that heuristic's scope.
                throttle_result = await self._content._extract_root_content(["main"])
                throttle_text = throttle_result["text"]
                if throttle_text.strip() and not truncate_linkedin_noise(throttle_text):
                    logger.warning(
                        "Overlay %s returned only LinkedIn chrome (likely rate-limited)",
                        url,
                    )
                    return ExtractedSection(
                        text=RATE_LIMITED_SECTION_TEXT, references=[]
                    )
            raise OverlayRootNotFoundError(
                f"No overlay root (dialog[open] or .artdeco-modal__content) "
                f"matched on {url}; no underlying-page text or links were "
                f"returned for {section_name}"
            )

        raw = raw_result["text"]
        if not raw:
            return ExtractedSection(text="", references=[])
        truncated = truncate_linkedin_noise(raw)
        if not truncated and raw.strip():
            logger.warning(
                "Overlay %s returned only LinkedIn chrome (likely rate-limited)",
                url,
            )
            return ExtractedSection(text=RATE_LIMITED_SECTION_TEXT, references=[])
        cleaned = filter_linkedin_noise_lines(truncated)
        return ExtractedSection(
            text=cleaned,
            references=build_references(raw_result["references"], section_name),
        )
