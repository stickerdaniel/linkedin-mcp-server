"""Generic page and overlay section capture."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from enum import Flag, auto
from urllib.parse import parse_qs, urlparse, urlsplit

import json
import logging
import re

import asyncio
from typing import Any

import anyio
import anyio.lowlevel
from patchright.async_api import TimeoutError as PlaywrightTimeoutError

from linkedin_mcp_server.core.destination import (
    LINKEDIN_HOST_PATTERN,
    is_another_site,
    linkedin_element,
    raise_if_off_linkedin,
)
from linkedin_mcp_server.core.exceptions import (
    LinkedInOperationError,
    NetworkError,
    OffLinkedInLandingError,
    RateLimitError,
)
from linkedin_mcp_server.core.throttle import throttle_evidence, throttled_count
from linkedin_mcp_server.error_diagnostics import build_issue_diagnostics
from linkedin_mcp_server.linkedin.content import PageContentReader
from linkedin_mcp_server.linkedin.contracts import (
    list_incomplete_section_error,
    RATE_LIMITED_SECTION_TEXT,
    ExtractedSection,
    FilterValidationError,
    rate_limited_section_error,
    unsettled_page_section_error,
)
from linkedin_mcp_server.linkedin.feed_payload import (
    append_permalink_references,
    is_permalink_payload_response,
    permalink_paths_from_payload,
)
from linkedin_mcp_server.linkedin.link_metadata import (
    Reference,
    build_references,
    dedupe_references,
)
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.session import NAV_DELAY, PageSession
from linkedin_mcp_server.linkedin.text import (
    DETAIL_CAPTURE_EN_US,
    JOB_POSTING_EN_US,
    DetailCaptureTextTable,
    JobPostingTextTable,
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
# Length of the text in <main>: the only progress signal the loop needs, and
# one that reads the same in every locale. A function expression, as
# PageSession.run_on_linkedin takes it.
_WHEEL_LOAD_TEXT_LENGTH = (
    "() => { const wheelLoadMain = document.querySelector('main');"
    " return (wheelLoadMain?.innerText || '').length; }"
)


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


@dataclass(frozen=True)
class CapturePlan:
    """Immutable policy for one section capture."""

    mode: CaptureMode = CaptureMode.STANDARD
    max_scrolls: int | None = None
    deadline: float | None = None
    reference_cap: int | None = None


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
        except Exception:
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

    _READ_DRAIN_TIMEOUT = 2.0
    _CANCEL_DRAIN_TIMEOUT = 1.0

    def __init__(self, page: Any):
        self._page = page
        self._urls: list[str] = []
        self._seen: set[str] = set()
        self._pending: list[asyncio.Task[None]] = []
        self._armed = False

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
        try:
            content_type = response.headers.get("content-type", "")
        except Exception:
            return
        if not is_permalink_payload_response(response.url, content_type):
            return

        async def _read() -> None:
            try:
                body = await response.body()
            except Exception:
                return
            if not body:
                return
            text = body.decode("utf-8", errors="replace")
            for path in permalink_paths_from_payload(text):
                if path not in self._seen:
                    self._seen.add(path)
                    self._urls.append(path)

        self._pending.append(asyncio.create_task(_read()))

    async def collect(self) -> list[str]:
        """Await in-flight response reads, then snapshot the captured paths."""
        if self._pending:
            await asyncio.wait(self._pending, timeout=self._READ_DRAIN_TIMEOUT)
        return list(self._urls)

    async def discard_attempt(self) -> None:
        """Drop URLs and in-flight reads from an attempt that will not be kept."""
        self._armed = False
        await self.drain()
        self._urls.clear()
        self._seen.clear()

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
            listener = _PermalinkResponseListener(self._session.page)
            listener.install()
        tracker: _HydrationTracker | None = None
        if CaptureMode.SETTLE in plan.mode:
            tracker = _HydrationTracker(self._session.page)
            tracker.install()

        async def _attempt() -> ExtractedSection:
            result = await self._capture_once(
                url, section_name, plan, listener, tracker
            )
            if result.text != RATE_LIMITED_SECTION_TEXT:
                return result
            if (
                plan.deadline is not None
                and self._session.monotonic() + RATE_LIMIT_RETRY_DELAY > plan.deadline
            ):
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
            return await self._capture_once(url, section_name, plan, listener, tracker)

        try:
            try:
                if plan.deadline is None:
                    return await _attempt()
                remaining = plan.deadline - self._session.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Capture deadline exceeded before reading {url}"
                    )
                return await asyncio.wait_for(_attempt(), timeout=remaining)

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
            except Exception as e:
                if plan.deadline is not None and (
                    isinstance(e, TimeoutError)
                    or (
                        isinstance(e, PlaywrightTimeoutError)
                        and self._session.monotonic() >= plan.deadline
                    )
                ):
                    raise TimeoutError(f"Capture deadline exceeded on {url}") from e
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

        def _wait_timeout_ms(default_ms: int) -> int:
            if plan.deadline is None:
                return default_ms
            left = plan.deadline - self._session.monotonic()
            if left <= 0:
                raise TimeoutError(f"Capture deadline exceeded while reading {url}")
            return max(1, min(default_ms, int(left * 1000)))

        await self._session.check_rate_limit()

        try:
            if plan.deadline is None:
                await self._session.page.wait_for_selector("main")
            else:
                await self._session.page.wait_for_selector(
                    "main", timeout=_wait_timeout_ms(30000)
                )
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
                    timeout=_wait_timeout_ms(10000),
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
                    timeout=_wait_timeout_ms(10000),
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
                except Exception as e:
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

        if plan.deadline is not None and self._session.monotonic() >= plan.deadline:
            raise TimeoutError(f"Capture deadline exceeded before scrolling {url}")

        if CaptureMode.ACTIVITY in plan.mode:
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

        if not raw:
            return ExtractedSection(text="", references=[])
        truncated = truncate_linkedin_noise(raw)
        if not truncated and raw.strip():
            logger.warning(
                "Page %s returned only LinkedIn chrome (likely rate-limited)", url
            )
            return ExtractedSection(text=RATE_LIMITED_SECTION_TEXT, references=[])
        cleaned = filter_linkedin_noise_lines(truncated)
        references = build_references(
            raw_result["references"], section_name, cap=plan.reference_cap
        )
        if permalink_capture is not None:
            captured = await permalink_capture.collect()
            references = append_permalink_references(
                references, captured, context=section_name
            )
        list_error = wheel_error or pager_error
        if list_error is not None:
            return ExtractedSection(
                text=cleaned, references=references, error=list_error
            )
        if not settled:
            return ExtractedSection(
                text=cleaned,
                references=references,
                error=unsettled_page_section_error(_SETTLE_CAP),
            )
        return ExtractedSection(text=cleaned, references=references)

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
        except Exception as e:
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


def _facet_retained(landed_values: list[str], requested_raw: str) -> bool:
    if len(landed_values) != 1:
        return False
    try:
        landed_parsed = json.loads(landed_values[0])
        requested_parsed = json.loads(requested_raw)
    except ValueError:
        return landed_values[0] == requested_raw
    if isinstance(landed_parsed, list) and isinstance(requested_parsed, list):
        return Counter(
            json.dumps(item, sort_keys=True) for item in landed_parsed
        ) == Counter(json.dumps(item, sort_keys=True) for item in requested_parsed)
    return landed_parsed == requested_parsed


# Standard MCP clients time out after about 120 seconds. Limit multi-page
# people and company searches to 90 seconds so they can return collected pages
# with next_page before the client times out, even with a longer server timeout.
_SEARCH_PAGES_MAX_BUDGET = 90.0


async def walk_search_pages(
    session: PageSession,
    capture: SectionCapture,
    build_url: Callable[[int], str],
    *,
    reference_prefix: str,
    page: int,
    max_pages: int,
    tool_timeout: float,
) -> dict[str, Any]:
    """Collect numbered LinkedIn people or company search pages."""
    if not 1 <= max_pages <= 10:
        raise FilterValidationError(
            f"max_pages must be between 1 and 10, got {max_pages!r}."
        )

    url = build_url(page)
    requested = urlsplit(url)
    requested_path = requested.path.rstrip("/")
    requested_query = parse_qs(requested.query, keep_blank_values=True)
    requested_keywords = requested_query.get("keywords", [""])[0]
    requested_facets = {
        key: values[0]
        for key, values in requested_query.items()
        if key not in {"keywords", "page"} and values
    }

    started = session.monotonic()
    budget = min(tool_timeout * 0.85, _SEARCH_PAGES_MAX_BUDGET)
    plan = CapturePlan(
        CaptureMode.SEARCH_RESULTS, deadline=started + budget, reference_cap=50
    )
    slowest_page = 0.0
    page_texts: list[str] = []
    all_refs: list[Reference] = []
    seen_urls: set[str] = set()
    stop_reason: str | None = None
    section_error: dict[str, Any] | None = None
    dropped_facets: set[str] = set()
    dropped_landed_url: str | None = None

    for page_idx in range(max_pages):
        current_page = page + page_idx
        if current_page > 100:
            stop_reason = "complete"
            break
        if page_idx > 0:
            elapsed = session.monotonic() - started
            if elapsed + NAV_DELAY + slowest_page > budget:
                stop_reason = "time_budget"
                break
            await session.delay(NAV_DELAY)

        page_url = build_url(current_page) if page_idx > 0 else url
        page_started = session.monotonic()
        remaining = (started + budget) - page_started
        try:
            if remaining <= 0:
                raise TimeoutError(
                    f"Search page {current_page} exceeded the {budget:.1f}s time budget."
                )
            extracted = await asyncio.wait_for(
                capture.capture(page_url, "search_results", plan),
                timeout=remaining,
            )
        except TimeoutError as exc:
            if page_texts:
                stop_reason = "time_budget"
                break
            section_error = build_issue_diagnostics(
                exc,
                context="extract_page",
                target_url=page_url,
                section_name="search_results",
            )
            if current_page > 1:
                section_error = {**section_error, "resume_page": current_page}
            break
        except RateLimitError:
            if not page_texts:
                raise
            section_error = {
                **rate_limited_section_error(),
                "resume_page": current_page,
            }
            break
        except NetworkError as exc:
            if not page_texts:
                raise
            section_error = {
                "error_type": type(exc).__name__,
                "error_message": str(exc),
                "resume_page": current_page,
            }
            break
        slowest_page = max(slowest_page, session.monotonic() - page_started)

        if extracted.text == RATE_LIMITED_SECTION_TEXT:
            section_error = {
                **rate_limited_section_error(),
                "resume_page": current_page,
            }
            break
        if extracted.error:
            section_error = extracted.error
            if page_texts or current_page > 1:
                section_error = {**section_error, "resume_page": current_page}
            break

        landed = session.page.url
        if isinstance(landed, str) and landed.startswith(("http://", "https://")):
            parsed = urlsplit(landed)
            host = (parsed.hostname or "").removesuffix(".")
            landed_query = parse_qs(parsed.query, keep_blank_values=True)
            if (
                not re.fullmatch(LINKEDIN_HOST_PATTERN, host)
                or parsed.path.rstrip("/") != requested_path
            ):
                section_error = {
                    "error_type": "route_changed",
                    "error_message": (
                        f"LinkedIn redirected search page {current_page} away from "
                        f"{requested_path} (landed on {landed}); resume from "
                        f"page={current_page}."
                    ),
                    "resume_page": current_page,
                }
                break
            landed_keywords = landed_query.get("keywords", [""])[0]
            if "keywords" in requested_query and landed_keywords != requested_keywords:
                section_error = {
                    "error_type": "keywords_lost",
                    "error_message": (
                        f"LinkedIn did not keep keywords={requested_keywords!r} "
                        f"(landed on {landed}); resume from page={current_page}."
                    ),
                    "resume_page": current_page,
                }
                break
            landed_page = landed_query.get("page", ["1"])[0]
            if landed_page != str(current_page):
                section_error = {
                    "error_type": "offset_dropped",
                    "error_message": (
                        f"LinkedIn did not keep page={current_page} "
                        f"(landed on {landed}); resume from page={current_page}."
                    ),
                    "resume_page": current_page,
                }
                break
            page_dropped = [
                key
                for key, expected_raw in requested_facets.items()
                if not _facet_retained(landed_query.get(key, []), expected_raw)
            ]
            if page_dropped:
                dropped_facets.update(page_dropped)
                dropped_landed_url = landed

        if not extracted.text:
            stop_reason = "complete"
            break

        result_urls = {
            ref["url"]
            for ref in extracted.references
            if ref["url"].startswith(reference_prefix)
        }
        if page_texts:
            if result_urls:
                if result_urls <= seen_urls:
                    stop_reason = "no_new_ids"
                    break
            elif seen_urls or extracted.text == page_texts[-1]:
                stop_reason = "no_new_ids"
                break

        page_texts.append(extracted.text)
        all_refs.extend(extracted.references[:15])
        seen_urls.update(result_urls)
    else:
        stop_reason = "max_pages"

    pages_fetched = len(page_texts)
    result: dict[str, Any] = {
        "url": url,
        "sections": {"search_results": "\n\n---\n\n".join(page_texts)}
        if page_texts
        else {},
    }
    if all_refs:
        result["references"] = {
            "search_results": dedupe_references(
                all_refs, cap=15 * max(1, pages_fetched)
            )
        }
    filters_warning: dict[str, Any] | None = None
    if dropped_facets:
        filters_warning = {
            "error_type": "filters_dropped",
            "error_message": (
                f"LinkedIn did not keep {', '.join(sorted(dropped_facets))} "
                f"(landed on {dropped_landed_url})."
            ),
        }
    if section_error is not None and filters_warning is not None:
        error = {
            **section_error,
            "error_message": (
                f"{section_error['error_message']} {filters_warning['error_message']}"
            ),
        }
    else:
        error = section_error or filters_warning
    if error:
        result["section_errors"] = {"search_results": error}
    if stop_reason is not None and pages_fetched:
        next_page = page + pages_fetched
        pagination: dict[str, Any] = {
            "pages_fetched": pages_fetched,
            "reason": (
                "complete"
                if next_page > 100 and stop_reason == "max_pages"
                else stop_reason
            ),
        }
        if next_page <= 100:
            pagination["next_page"] = next_page
        result["pagination"] = pagination
    return result
