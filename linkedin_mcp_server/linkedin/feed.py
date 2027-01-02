"""Home-feed reading with SDUI permalink capture."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

import asyncio
import logging
import re

import anyio
import anyio.lowlevel
from patchright.async_api import TimeoutError as PlaywrightTimeoutError
from patchright.async_api import Response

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
FEED_POST_BOUNDARIES_JS = r"""visibleOnly => {
    const POST_URN = /^urn:li:(activity|share|ugcPost):\d+$/;
    const collectPostBoundaries = main => {
        const roots = Array.from(
            main.querySelectorAll('article, [data-id^="urn:li:activity:"]')
        ).filter(root => !visibleOnly || (root.getClientRects().length
            && getComputedStyle(root).visibility === 'visible'));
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


# The sort control has no destination URL or stable attribute for the current
# order. Match its visible label and menu choices for the document's locale.
_FEED_SORT_JS = r"""async action => {
    const lang = document.documentElement.lang.toLowerCase().split('-')[0];
    const labels = new Map([
        ['en', { prefix: 'Sort by:', choices: { top: 'Top', recent: 'Recent' } }]
    ]).get(lang);
    const main = document.querySelector('main');
    if (!labels || !main) return action === 'read' ? 'unknown' : false;

    const text = element => (element.innerText || '').replace(/\s+/g, ' ').trim();
    const visible = element => element.getClientRects().length
        && getComputedStyle(element).visibility === 'visible';
    const clickable = element => visible(element)
        && !element.matches(':disabled, [aria-disabled="true"]');

    const current = button => {
        const label = text(button);
        const parent = text(button.parentElement);
        const prefix = button.previousElementSibling;
        for (const [sort, choice] of Object.entries(labels.choices)) {
            const full = value => value.startsWith(labels.prefix)
                && value.slice(labels.prefix.length).trim() === choice;
            if (full(label) || (label === choice && (full(parent)
                || (prefix && text(prefix) === labels.prefix)))) return sort;
        }
        return null;
    };
    const controls = [...main.querySelectorAll('button, [role="button"]')]
        .filter(visible)
        .map(button => [button, current(button)])
        .filter(([, sort]) => sort);
    if (controls.length !== 1) return action === 'read' ? 'unknown' : false;
    const [[trigger, sort]] = controls;
    if (action === 'read') return sort;
    if (!clickable(trigger)) return false;

    const close = menu => {
        if (trigger.getAttribute('aria-expanded') === 'true' || (menu && visible(menu))) {
            trigger.click();
        } else {
            trigger.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
        }
    };
    const menuSelector = '[role="menu"], [role="listbox"]';
    const visibleMenus = () => [...document.querySelectorAll(menuSelector)].filter(visible);
    const previouslyVisible = new Set(visibleMenus());
    const associatedMenus = () => {
        const ids = ['aria-controls', 'aria-owns'].flatMap(attribute =>
            (trigger.getAttribute(attribute) || '').split(/\s+/).filter(Boolean)
        );
        if (ids.length) {
            return [...new Set(ids.map(id => document.getElementById(id)))].filter(menu =>
                menu && !menu.contains(trigger) && visible(menu)
            );
        }
        const opened = visibleMenus().filter(menu =>
            !previouslyVisible.has(menu) && !menu.contains(trigger)
        );
        const wrapper = trigger.parentElement;
        const local = opened.filter(menu => wrapper !== main && wrapper.contains(menu));
        return local.length ? local : opened;
    };
    const matchesChoice = element => clickable(element)
        && text(element) === labels.choices[action];

    trigger.click();
    for (let attempt = 0; attempt < 5; attempt++) {
        const menus = associatedMenus();
        if (menus.length === 1) {
            const items = [...menus[0].querySelectorAll(
                '[role="menuitem"], [role="menuitemradio"], [role="option"], ' +
                'button, [role="button"]'
            )].filter(matchesChoice);
            const options = items.filter(item =>
                !items.some(other => other !== item && item.contains(other))
            );
            if (options.length === 1) {
                const before = (POST_BOUNDARIES)(true);
                // Use the browser clock so requests emitted during click() can be classified.
                const clickedAt = performance.timeOrigin + performance.now();
                options[0].click();
                return { clickedAt, before, locale: lang };
            }
        }
        await new Promise(resolve => setTimeout(resolve, 100));
    }
    const menus = associatedMenus();
    close(menus.length === 1 ? menus[0] : null);
    return false;
}""".replace("POST_BOUNDARIES", FEED_POST_BOUNDARIES_JS)


# Counter/timestamp lines ignored when comparing URN-less cards across a sort
# switch, keyed explicitly by document.documentElement.lang per AGENTS.md.
_COUNTER_LINE_BY_LOCALE: dict[str, re.Pattern[str]] = {
    "en": re.compile(
        r"^(?:[\d,]+(?:\.\d+)?[KkMm]?\s*"
        r"(?:likes?|reactions?|comments?|reposts?|views?|impressions?|followers?)?"
        r"|[\d,]+[smhdwy](?:\s*[•·].*)?|just now|edited|[•·])$",
        re.IGNORECASE,
    )
}


def _post_key(post: dict[str, Any], *, locale: str | None = None) -> str:
    if post.get("urn"):
        return str(post["urn"])
    counter_re = _COUNTER_LINE_BY_LOCALE.get((locale or "").split("-", 1)[0].lower())
    lines = [
        " ".join(line.split())
        for line in str(post.get("text") or "").splitlines()
        if line.strip() and not (counter_re and counter_re.match(line.strip()))
    ]
    return "\n".join(lines[:4])[:200]


def _post_keys(snapshot: dict[str, Any], *, locale: str | None = None) -> list[str]:
    return [
        key for post in snapshot["posts"] if (key := _post_key(post, locale=locale))
    ]


class _FeedCaptures:
    def __init__(self) -> None:
        self.urls: dict[str, None] = {}
        self.epoch = 0
        self._original = self.urls
        self._transition: dict[str, None] | None = {}
        self._transition_active = False
        self._min_start_time: float | None = None
        self._discarded_epochs: set[int] = set()
        self.click_time: asyncio.Future[float | None] | None = None

    def begin_transition(self, click_time: asyncio.Future[float | None]) -> None:
        self.epoch += 1
        self._transition = {}
        self._transition_active = True
        self.click_time = click_time

    async def record(self, response: Response, body: bytes, *, epoch: int = 0) -> None:
        if epoch in self._discarded_epochs:
            return
        target = self.urls
        if self._transition_active and self.click_time is not None:
            clicked_at = await asyncio.shield(self.click_time)
            if (
                clicked_at is not None
                and response.request.timing["startTime"] > clicked_at
            ):
                if self._transition is None:
                    return
                target = self._transition
            else:
                target = self._original
        elif (
            self._min_start_time is not None
            and response.request.timing["startTime"] <= self._min_start_time
        ):
            return
        for match in POST_SLUG_URL_RE.finditer(body.decode("utf-8", errors="replace")):
            target[f"https://www.linkedin.com/posts/{match.group('slug')}"] = None

    def finish_transition(
        self, confirmed: bool, *, discard_original: bool = False
    ) -> None:
        clicked_at = (
            self.click_time.result()
            if self.click_time is not None
            and self.click_time.done()
            and not self.click_time.cancelled()
            else None
        )
        transition_epoch = self.epoch
        self._transition_active = False
        self.click_time = None
        if confirmed and self._transition is not None:
            self.urls = self._transition
            if clicked_at is not None:
                self._min_start_time = clicked_at
        elif discard_original:
            self._discarded_epochs.add(transition_epoch)
            if clicked_at is not None:
                self._min_start_time = clicked_at
            self.urls = {}
            self._transition = None
        else:
            self.urls = self._original
            self._transition = None
        self.epoch += 1


@dataclass
class FeedSection(ExtractedSection):
    effective_sort: Literal["top", "recent", "unknown"] = "unknown"


class FeedReader:
    """Read the home feed and the post permalinks its SDUI payloads carry."""

    def __init__(
        self,
        session: PageSession,
        navigator: PageNavigator,
        content: PageContentReader,
    ):
        self._session = session
        self._navigator = navigator
        self._content = content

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
        *,
        sort_by: str | None = None,
    ) -> FeedSection:
        """Read the LinkedIn home feed, scrolling until *num_posts* are loaded.

        *max_scrolls* caps the scroll loop; None keeps the default of 12.
        """
        try:
            return await self._extract_feed_once(
                num_posts, max_scrolls, sort_by=sort_by
            )
        except LinkedInOperationError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("Failed to extract feed: %s", e)
            return FeedSection(
                text="",
                references=[],
                error=build_issue_diagnostics(e, context="extract_feed"),
            )

    async def _extract_feed_once(
        self,
        num_posts: int,
        max_scrolls: int | None = None,
        *,
        sort_by: str | None = None,
    ) -> FeedSection:
        """Single attempt: navigate, scroll until post count, extract."""
        url = "https://www.linkedin.com/feed/"
        page = self._session.page

        # Post permalinks live in the SDUI pagination response (field:
        # "postSlugUrl"). The initial /feed/ HTML embeds the same data in
        # an RSC flight payload. Listen for both during the whole scroll
        # loop. The number of unique URLs is the locale-independent scroll
        # progress signal, replacing the previous "Feed post" innerText
        # marker that broke on non-English UIs.
        captures = _FeedCaptures()
        pending_reads: list[asyncio.Task[None]] = []

        def _handle_response(resp: Response) -> None:
            if not is_feed_payload_response(resp.url):
                return
            epoch = captures.epoch

            async def _read() -> None:
                try:
                    body = await resp.body()
                except Exception:  # noqa: BLE001
                    return
                if body:
                    await captures.record(resp, body, epoch=epoch)

            pending_reads.append(asyncio.create_task(_read()))

        page.on("response", _handle_response)
        try:
            return await self._extract_feed_body(
                url,
                num_posts,
                captures,
                pending_reads,
                max_scrolls,
                sort_by=sort_by,
            )
        finally:
            try:
                page.remove_listener("response", _handle_response)
            except Exception:
                logger.debug("Failed to remove feed response listener", exc_info=True)
            await self._drain_listener_tasks(pending_reads)

    async def _read_sort(self) -> Literal["top", "recent", "unknown"]:
        try:
            current = await self._session.run_on_linkedin(_FEED_SORT_JS, "read")
        except LinkedInOperationError:
            raise
        except Exception:
            logger.debug("Feed sort read failed", exc_info=True)
            return "unknown"
        return current if current in ("top", "recent") else "unknown"

    async def _set_sort(self, sort_by: str, captures: _FeedCaptures) -> bool:
        """Return whether the click left the requested order unverified."""
        current = await self._read_sort()
        if current in ("unknown", sort_by):
            return False

        click_time = asyncio.get_running_loop().create_future()
        captures.begin_transition(click_time)
        clicked = False
        confirmed = False
        try:
            selection = await self._session.run_on_linkedin(_FEED_SORT_JS, sort_by)
            if not selection:
                return False
            click_time.set_result(selection["clickedAt"])
            clicked = True
            locale = selection.get("locale") or "en"
            before = _post_keys(selection["before"], locale=locale)
            for _ in range(5):
                await self._session.delay(1.0)
                if await self._read_sort() == sort_by:
                    after = _post_keys(
                        await self._session.run_on_linkedin(
                            FEED_POST_BOUNDARIES_JS, True
                        ),
                        locale=locale,
                    )
                    # Appending posts to the same feed does not confirm a reorder.
                    if any(old != new for old, new in zip(before, after, strict=False)):
                        confirmed = True
                        return False
        except LinkedInOperationError:
            raise
        except Exception:
            logger.debug("Feed sort change failed", exc_info=True)
        finally:
            if not click_time.done():
                click_time.set_result(None)
            captures.finish_transition(
                confirmed, discard_original=clicked and not confirmed
            )

        if clicked:
            try:
                await self._session.page.keyboard.press("Escape")
            except Exception:
                logger.debug("Failed to close feed sort menu", exc_info=True)
        return clicked

    async def _extract_feed_body(
        self,
        url: str,
        num_posts: int,
        captures: _FeedCaptures,
        pending_reads: list[asyncio.Task[None]],
        max_scrolls: int | None = None,
        *,
        sort_by: str | None,
    ) -> FeedSection:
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

        unverified_sort = sort_by is not None and await self._set_sort(
            sort_by, captures
        )
        captured_urls = captures.urls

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

        scroll_limit = max_scrolls if max_scrolls is not None else _MAX_SCROLLS
        for i in range(scroll_limit):
            count = len(captured_urls)
            logger.debug("Feed scroll %d: %d permalinks captured", i, count)
            if count >= num_posts:
                break

            await page.mouse.wheel(0, _WHEEL_DELTA)

            new_count = count
            for _ in range(int(_BATCH_WAIT)):
                await self._session.delay(1.0)
                # Drain in-flight response reads so captured_urls reflects
                # everything Playwright already delivered. Without this,
                # the count comparison races: the wheel fires a network
                # response, the listener creates a read task, and the loop
                # sleeps and re-checks before _read() finishes appending —
                # producing false-stale verdicts.
                if pending_reads:
                    done, _still = await asyncio.wait(
                        pending_reads, timeout=_IN_LOOP_DRAIN_TIMEOUT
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
                    pending_reads[:] = [t for t in pending_reads if not t.done()]
                new_count = len(captured_urls)
                if new_count > count:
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
        await self._session.delay(0.2)

        effective_sort = await self._read_sort()
        if unverified_sort and effective_sort == sort_by:
            effective_sort = "unknown"
        raw_result = await self._content._extract_root_content(["main"])
        raw = raw_result["text"]

        if not raw:
            return FeedSection(text="", references=[], effective_sort=effective_sort)
        truncated = truncate_linkedin_noise(raw)
        if not truncated and raw.strip():
            logger.warning(
                "Page %s returned only LinkedIn chrome (likely rate-limited)", url
            )
            return FeedSection(text=RATE_LIMITED_SECTION_TEXT, references=[])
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
        return FeedSection(
            text=cleaned,
            effective_sort=effective_sort,
            references=build_feed_references(
                raw_result["references"],
                list(captured_urls),
                post_boundaries=(post_boundaries or {}).get("posts"),
            ),
        )
