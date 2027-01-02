"""Utility functions for page-reading operations."""

import asyncio
import logging
import time
from typing import Any

import anyio
from patchright.async_api import (
    JSHandle,
    Page,
    TimeoutError as PlaywrightTimeoutError,
)

from .auth import raise_if_auth_route
from .destination import linkedin_element, raise_if_off_linkedin
from .exceptions import OffLinkedInLandingError, RateLimitError

logger = logging.getLogger(__name__)

# Both card shapes. The classic result is an anchor to the job permalink;
# the redesigned search at `/jobs/search-results` renders cards that carry no
# permalink at all and keep the id only in `componentkey`. A selector matching
# just the anchor finds nothing there, which is what made the search return an
# empty `job_ids` while its text listed real jobs.
_JOB_CARD_SELECTOR = 'a[href*="/jobs/view/"], [componentkey^="job-card-component-ref-"]'

# The rule that decides which container holds the search results. Shared
# verbatim by the scroll and by id extraction, because extraction re-runs it
# rather than trusting a mark the scroll left behind: an attribute dies with
# the node it sits on, a re-render between the scroll returning and the ids
# being read leaves none, and nothing then distinguishes that from a page
# nobody scrolled. Everything outside the rail is not a search result: the
# detail pane carries its own permalink and, once opened, a similar-jobs
# module, and counting those advances the offset past results the rail never
# showed. Expects `selector` in scope.
_RAIL_PICK_JS = r"""
            const idOf = (node) => {
                const href = (node.getAttribute('href') || '').match(
                    /\/jobs\/view\/(?:[^/?#]*-)?(\d+)(?=[/?#]|$)/
                );
                if (href) return href[1];
                // The redesigned card has no permalink, so the attribute is
                // the only place the id exists. Anchored at the start, since
                // the selector already matched that prefix and a bare
                // `includes` would accept an unrelated key holding it.
                const key = (node.getAttribute('componentkey') || '').match(
                    /^job-card-component-ref-(\d+)/
                );
                return key ? key[1] : null;
            };
            const idsIn = (scope) => {
                const ids = new Set();
                for (const node of scope.querySelectorAll(selector)) {
                    const id = idOf(node);
                    if (id) ids.add(id);
                }
                return ids.size;
            };

            // Every scrollable ancestor of every card, collected fresh on
            // each pick because a re-render replaces the nodes. Scrollable by
            // its own overflow style and not by whether it currently
            // overflows: a result set short enough to fit inside the rail
            // left the rail out of the candidates entirely, and the detail
            // pane, which overflows on one job description, won by default.
            // Measured live on a full page: dropping the size test adds one
            // candidate, the pane's own parent at one job id, and nothing
            // that holds the rail and the pane together.
            const collect = () => {
                const found = [];
                for (const card of document.querySelectorAll(selector)) {
                    let node = card.parentElement;
                    while (node && node !== document.body) {
                        const style = window.getComputedStyle(node);
                        const overflowY = style.overflowY;
                        if ((overflowY === 'auto' || overflowY === 'scroll')
                            && !found.includes(node)) {
                            found.push(node);
                        }
                        node = node.parentElement;
                    }
                }
                return found;
            };

            // Most job ids wins, and a tie is not broken but kept: every
            // candidate holding the winning count is scrolled. Picking one
            // loses either way round, because a tie means one candidate
            // contains the other and only the inner one appends cards.
            // Measured on both shapes: a per-card wrapper inside a rail that
            // has rendered a single card leaves the rail unscrolled at one
            // card, and a scrollable container wrapping the rail leaves it
            // unscrolled at five. Live the two candidates are siblings, rail
            // 7 ids and pane 1, so the tie itself has not been observed;
            // scrolling both costs one extra assignment when it happens.
            const railGroup = () => {
                const nodes = collect();
                let best = 0;
                for (const node of nodes) {
                    best = Math.max(best, idsIn(node));
                }
                return best ? nodes.filter(n => idsIn(n) === best) : [];
            };

            // One node still represents the group for measuring growth: the
            // outermost of the tied, so its id count covers every card the
            // inner ones append.
            const pickRail = () => {
                let picked = null;
                for (const node of railGroup()) {
                    if (!picked || node.contains(picked)) picked = node;
                }
                return picked;
            };
"""

# One look at the rail and, when asked, one scroll of it. Synchronous on
# purpose: every wait and every repeat belongs to `scroll_job_sidebar`, so a
# cancelled call has nothing left running in the page. Cancelling the task that
# awaits `page.evaluate()` does not cancel a promise the page is running, and
# the polling loop that used to live here went on scrolling the shared page
# after a tool timeout had handed it to the next call (#763).
#
# The rail a step measured is kept in `holder`, an object only the caller's
# handle reaches, and stays the rail while it is attached and still ties the
# pick. Measuring whichever candidate wins instead compares one container's
# height against another's: a taller tied container appearing mid-wait then
# reads as a batch, which spends one of `maxScrolls` and can end the page with
# the batch still in flight. Only the node itself identifies it. Its position
# does not: wrapping the rail, or inserting a tied sibling before it, puts
# another container where the rail was. A rail a re-render detached is
# replaced by a fresh pick, which is what adopting a replacement always did.
_RAIL_STEP_JS = (
    r"""(opts) => {
            const {selector, scroll, holder} = opts;
"""
    + _RAIL_PICK_JS
    + r"""
            if (!document.querySelectorAll(selector).length) {
                return {status: 'gone'};
            }
            const tied = railGroup();
            let picked = null;
            for (const node of tied) {
                if (!picked || node.contains(picked)) picked = node;
            }
            if (!picked) return {status: 'no-container'};
            // `tied` holds attached nodes only, so a rail a re-render
            // detached falls back to the pick here.
            const kept = holder.rail;
            const rail = kept && tied.includes(kept) ? kept : picked;
            holder.rail = rail;

            // Measured before the scroll, so the batch it asks for reads as
            // growth against this step.
            const measured = {
                status: 'ok',
                cards: idsIn(rail),
                height: rail.scrollHeight,
            };
            if (scroll) {
                // Only the tied candidates nested with the pick. Two tied
                // siblings are the live shape, rail and detail pane, and
                // scrolling the pane loads its similar-jobs module into the
                // document, where the caller reads those ids as search
                // results. Measured on a 6-to-6 tie: the pane reached 31 ids
                // and the search returned 37, of which 31 were not results,
                // while the rail stayed at 6 because growth was then read
                // off the pane instead.
                for (const node of tied) {
                    if (node === picked
                        || node.contains(picked) || picked.contains(node)) {
                        node.scrollTop = node.scrollHeight;
                    }
                }
            }
            return measured;
        }"""
)

# How long a cancelled call waits for a scroll step it has already sent. A
# renderer busy with a long task holds the step in its queue, and a cancel does
# not take it back out: measured behind a 1s task, the rail scrolled about
# 0.9s after the cancel had released the page to the next call. The wait is
# bounded so that a page that never answers cannot hold the page lock forever.
_SENT_SCROLL_GRACE = 5.0


async def _rail_step(page: Page, holder: JSHandle, *, scroll: bool) -> dict[str, Any]:
    """Measure the rail, scrolling it afterwards when ``scroll`` is set.

    A step that only measures writes nothing, so a cancel may abandon it. A
    step that scrolls is waited for: until it has run, the page may still move
    after this call has given it up.
    """
    step = asyncio.ensure_future(
        page.evaluate(
            _RAIL_STEP_JS,
            {"selector": _JOB_CARD_SELECTOR, "scroll": scroll, "holder": holder},
        )
    )
    if not scroll:
        return await step
    try:
        return await asyncio.shield(step)
    except asyncio.CancelledError:
        await _let_the_scroll_land(step)
        raise


async def _let_the_scroll_land(step: asyncio.Future[Any]) -> None:
    """Wait, within the grace period, for a sent scroll step to finish.

    Shielded from AnyIO as well as from asyncio: a tool timeout is an AnyIO
    cancel scope, which cancels the task again on every pass of the event loop
    and would end a plain wait at once. A second native cancel does not end it
    either; only the step or the grace period does, and the caller re-raises
    the cancel it is already handling.
    """
    until = time.monotonic() + _SENT_SCROLL_GRACE
    with anyio.CancelScope(shield=True):
        while not step.done() and time.monotonic() < until:
            try:
                await asyncio.wait({step}, timeout=until - time.monotonic())
            except asyncio.CancelledError:
                continue
    if not step.done():
        # The one residual: past the grace the step is let go, and if the
        # renderer comes back later it still runs. That is at most one late
        # scroll, and only after a stall longer than the grace. Holding the
        # page lock without a limit or tearing the page down would close it,
        # and both cost more than the scroll does.
        logger.warning(
            "A cancelled sidebar scroll did not finish within %.0fs and may "
            "still move the page",
            _SENT_SCROLL_GRACE,
        )
        step.cancel()
    elif not step.cancelled():
        # Retrieved so asyncio does not report it; the cancel is what the
        # caller propagates, whatever the step raised.
        step.exception()


# How long the end of a scroll waits to let go of the rail it held. Bounded
# for the same reason as `_SENT_SCROLL_GRACE`; a handle left behind holds one
# node until the next navigation and nothing else.
_RELEASE_GRACE = 1.0

_NEW_HOLDER_JS = "() => ({rail: null})"


async def _release(holder: JSHandle) -> None:
    """Dispose of the rail handle, also when the call was cancelled.

    Shielded from AnyIO for the reason `_let_the_scroll_land` is; disposing
    writes nothing to the page, so failing to is only logged.
    """
    release = asyncio.ensure_future(holder.dispose())
    with anyio.CancelScope(shield=True):
        try:
            await asyncio.wait({release}, timeout=_RELEASE_GRACE)
        finally:
            if not release.done():
                release.cancel()
            elif not release.cancelled() and release.exception() is not None:
                logger.debug(
                    "Releasing the rail handle failed: %s", release.exception()
                )
    # A deadline that expired inside the shield is delivered here, so a caller
    # that returns right after the scroll does not report success past it.
    await anyio.lowlevel.checkpoint()


async def detect_rate_limit(page: Page) -> None:
    """Detect if LinkedIn has rate-limited or security-challenged the session.

    Checks (in order):
    1. URL is a login, authwall or checkpoint route (security challenge)
    2. Body text contains rate-limit phrases on error-shaped pages (throttling)

    The body-text heuristic only runs on pages without a ``<main>`` element
    and with short body text (<2000 chars), since real rate-limit pages are
    minimal error pages.  This avoids false positives from profile content
    that happens to contain phrases like "slow down" or "try again later".

    Raises:
        AuthenticationError: On a security challenge, which waiting does not
            clear, so it gets the same re-login as one met on navigation.
        AccountRestrictedError: On LinkedIn's account-restriction route.
        RateLimitError: If a throttling page is detected
    """
    raise_if_auth_route(page.url)

    # Check for rate limit messages — only on error-shaped pages.
    # Real rate-limit pages have no <main> element and short body text.
    # Normal LinkedIn pages (profiles, jobs) have <main> and long content
    # that may incidentally contain phrases like "slow down".
    try:
        has_main = await page.locator("main").count() > 0
        if has_main:
            return  # Normal page with content, skip body text heuristic

        body_text = await page.locator("body").inner_text(timeout=1000)
        if body_text and len(body_text) < 2000:
            body_lower = body_text.lower()
            if any(
                phrase in body_lower
                for phrase in [
                    "too many requests",
                    "rate limit",
                    "slow down",
                    "try again later",
                ]
            ):
                raise RateLimitError(
                    "Rate limit message detected on page.",
                    suggested_wait_time=30,
                )
    except RateLimitError:
        raise
    except PlaywrightTimeoutError:
        pass


# Page text and URLs cannot identify which element around <main> scrolls.
_FIND_MAIN_SCROLL_CONTAINER_JS = """
    function clipToViewport(node) {
        const rect = node.getBoundingClientRect();
        return {
            left: Math.max(rect.left, 0),
            top: Math.max(rect.top, 0),
            right: Math.min(rect.right, window.innerWidth),
            bottom: Math.min(rect.bottom, window.innerHeight)
        };
    }

    function isScrollable(node) {
        const style = getComputedStyle(node);
        if (style.visibility === 'hidden' || style.visibility === 'collapse') return false;
        const overflow = style.overflowY;
        return (overflow === 'auto' || overflow === 'scroll' || overflow === 'overlay') &&
            node.scrollHeight > node.clientHeight + 1;
    }

    function findMainScrollContainer() {
        const main = document.querySelector('main');
        const {body, documentElement: root} = document;
        for (let node = main; node && node !== body && node !== root;
             node = node.parentElement) {
            if (isScrollable(node)) return node;
        }

        const rootDoesNotScroll = root.scrollHeight <= window.innerHeight + 1 ||
            getComputedStyle(root).overflowY === 'hidden';
        if (rootDoesNotScroll && isScrollable(body) &&
            body.clientHeight <= window.innerHeight + 1) return body;
        if (!main || (!rootDoesNotScroll && getComputedStyle(body).overflowY !== 'hidden')) {
            return null;
        }

        const minHeight = Math.min(200, window.innerHeight * 0.35);
        const minWidth = Math.min(240, window.innerWidth * 0.35);
        let best = null;
        let bestArea = 0;
        for (const node of main.querySelectorAll('*')) {
            if (!isScrollable(node)) continue;
            const {left, top, right, bottom} = clipToViewport(node);
            const width = right - left;
            const height = bottom - top;
            if (width < minWidth || height < minHeight) continue;
            const area = width * height;
            if (!best || area > bestArea ||
                (area === bestArea && node.scrollHeight > best.scrollHeight)) {
                best = node;
                bestArea = area;
            }
        }
        return best;
    }
"""

MAIN_SCROLL_TARGET_JS = (
    "() => {"
    + _FIND_MAIN_SCROLL_CONTAINER_JS
    + """
    const node = findMainScrollContainer();
    if (!node) return null;
    const {left, top, right, bottom} = clipToViewport(node);
    if (right <= left || bottom <= top) return null;
    return {x: (left + right) / 2, y: (top + bottom) / 2,
            height: node.scrollHeight, scrollTop: node.scrollTop, clientHeight: node.clientHeight};
}"""
)
_MAIN_SCROLL_TARGET = MAIN_SCROLL_TARGET_JS

ADVANCE_MAIN_SCROLL_JS = (
    "(function advanceMainScroll() {"
    + _FIND_MAIN_SCROLL_CONTAINER_JS
    + """
    const node = findMainScrollContainer();
    if (!node) return null;
    const {left, top, right, bottom} = clipToViewport(node);
    if (right <= left || bottom <= top) return null;
    node.scrollTop = node.scrollHeight;
    return {scrollTop: node.scrollTop, height: node.scrollHeight, clientHeight: node.clientHeight};
})"""
)


_INF = float("inf")


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if abs(number) < _INF else None


def _main_scroll_target(
    payload: object,
) -> tuple[float, float, float, float, float] | None:
    if not isinstance(payload, dict):
        return None
    x = _finite_number(payload.get("x"))
    y = _finite_number(payload.get("y"))
    height = _finite_number(payload.get("height"))
    top = _finite_number(payload.get("scrollTop", 0.0))
    client_height = _finite_number(payload.get("clientHeight", 0.0))
    if x is None or y is None or height is None or top is None or client_height is None:
        return None
    return x, y, height, top, client_height


def _scroll_metrics(payload: object) -> tuple[float, float, float] | None:
    if not isinstance(payload, dict):
        return None
    top = _finite_number(payload.get("scrollTop"))
    height = _finite_number(payload.get("height"))
    client_height = _finite_number(payload.get("clientHeight"))
    if top is None or height is None or client_height is None:
        return None
    return top, height, client_height


async def scroll_to_bottom(
    page: Page, pause_time: float = 1.0, max_scrolls: int = 10
) -> None:
    """Scroll the document or its main content container to load more content.

    Args:
        page: Patchright page object
        pause_time: Time to pause between scrolls (seconds)
        max_scrolls: Maximum number of scroll attempts
    """
    viewport = page.viewport_size
    for i in range(max_scrolls):
        raise_if_off_linkedin(page.url)
        target = _main_scroll_target(await page.evaluate(MAIN_SCROLL_TARGET_JS))
        if target is not None:
            x, y, previous_height, before_top, client_height = target
            delta_y = int(previous_height)
            if client_height > 0:
                remaining = max(0.0, previous_height - (before_top + client_height))
                distance = remaining + client_height
                if abs(distance) < _INF:
                    delta_y = max(delta_y, int(distance))
            raise_if_off_linkedin(page.url)
            await page.mouse.move(x, y)
            raise_if_off_linkedin(page.url)
            await page.mouse.wheel(0, delta_y)
            if client_height > 0 and before_top + client_height < previous_height - 20:
                raise_if_off_linkedin(page.url)
                after_wheel = _scroll_metrics(
                    await page.evaluate(MAIN_SCROLL_TARGET_JS)
                )
                if after_wheel is not None:
                    top, height, after_client_height = after_wheel
                    if (
                        top <= before_top + 1
                        and height <= previous_height
                        and top + after_client_height < height - 20
                    ):
                        raise_if_off_linkedin(page.url)
                        await page.evaluate(ADVANCE_MAIN_SCROLL_JS)
            await asyncio.sleep(pause_time)
            raise_if_off_linkedin(page.url)
            current = await page.evaluate(MAIN_SCROLL_TARGET_JS)
            new_height = (
                _finite_number(current.get("height"))
                if isinstance(current, dict)
                else None
            )
            if new_height is None:
                raise_if_off_linkedin(page.url)
                body_height = await page.evaluate("document.body.scrollHeight")
                if (
                    isinstance(body_height, int)
                    and not isinstance(body_height, bool)
                    and (viewport is None or body_height > viewport["height"])
                ):
                    # Container handed scrolling back to the document body; continue.
                    continue
                new_height = previous_height
        else:
            raise_if_off_linkedin(page.url)
            previous_height = await page.evaluate("document.body.scrollHeight")
            raise_if_off_linkedin(page.url)
            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await asyncio.sleep(pause_time)
            raise_if_off_linkedin(page.url)
            new_height = await page.evaluate("document.body.scrollHeight")
        if new_height == previous_height:
            logger.debug("Reached bottom after %d scrolls", i + 1)
            break


async def scroll_job_sidebar(
    page: Page,
    settle_timeout: float = 3.0,
    poll_interval: float = 0.15,
    min_budget: float = 0.4,
    max_scrolls: int = 10,
    deadline: float = 12.0,
) -> bool:
    """Scroll the job search sidebar until it stops producing cards.

    LinkedIn renders job search results in a scrollable sidebar container,
    not the main page body. Finding it means looking at every scrollable
    ancestor of every card: the job detail pane scrolls on its own, and a
    card may sit in a scrollable wrapper of its own. The rail is the
    candidate holding the most distinct job ids, so the pane's "similar
    jobs" module is not pulled into the page. Measured on a live search:
    the rail held 7 ids before scrolling and 11 after, the pane held 1
    throughout. Candidates tied with the pick are scrolled alongside it when
    one contains the other, because only the inner one appends cards. Tied
    siblings are not: those two are the rail and the pane, and scrolling the
    pane is what loads the similar-jobs module.

    There is no target count. How many cards a page yields belongs to
    LinkedIn, and assuming a number is what this function used to get wrong
    in the other direction. It stops when the rail stops growing, and
    ``search_jobs`` pages by what actually loaded.

    Each scroll waits for the next batch by polling instead of sleeping a
    fixed amount, because how long a batch takes belongs to the user's
    connection. A round that sees nothing waits once more at the full
    ``settle_timeout`` before the rail counts as exhausted: deciding that
    after a single fixed 0.5s look is what cost a measured search 4 of its
    11 cards. It is the wait that buys those cards and not the second
    scroll, which lands on a rail already at ``scrollHeight`` and fires no
    event; it is kept for the case where the rail moved during the first
    wait. A round therefore waits at most ``2 * settle_timeout``. Later
    rounds start from three times what the previous batch took, floored at
    ``min_budget``, which shortens the terminating round on a fast link.

    Returns whether a step on the page raised, which the caller needs and
    cannot see for itself. A navigation destroys the execution context and
    the step raises, and ``page.url`` still reports the address it left for
    about 6ms after that, measured over ten runs at 6ms min and max alike, so
    a caller sampling the URL right here compares two copies of the old one.
    Awaiting the load state does not close that window: the previous document
    is loaded already, so it returns at once.

    DOM dependency: scrolling requires an element reference, which innerText
    extraction cannot provide.

    Args:
        page: Patchright page object
        settle_timeout: Longest wait for one batch; a round may use it twice
        poll_interval: How often to look for the batch (seconds)
        min_budget: Smallest wait a fast connection may shrink to (seconds)
        max_scrolls: Backstop on scroll attempts; ``deadline`` is the real bound
        deadline: Wall-clock bound for the whole call, the wait for the
            first card included (seconds). That wait is separately capped at
            5s, so a longer deadline buys scrolling and not patience: a search
            page still holding no card after 5s is throttled or empty, and
            waiting the full deadline for it would cost that again on every
            one of ``max_pages`` navigations.
    """
    started = time.monotonic()
    if deadline <= 0:
        logger.debug("No scroll budget left for %s, skipping sidebar scroll", page.url)
        return False

    try:
        # Never zero: Patchright reads a zero timeout as no timeout at all
        # ("Pass `0` to disable timeout", `wait_for_selector` in the installed
        # 1.64.4 API), so a spent budget would wait on a page with no job card
        # until the tool is cancelled and every page gathered so far is thrown
        # away with it. A sub-millisecond deadline truncates to zero the same
        # way, which the guard above does not catch.
        await page.wait_for_selector(
            _JOB_CARD_SELECTOR, timeout=max(1, min(5000, int(deadline * 1000)))
        )
    except PlaywrightTimeoutError:
        logger.debug("No job card links found, skipping sidebar scroll")
        return False
    except Exception as exc:  # noqa: BLE001
        logger.warning("Job sidebar scroll failed, page may be short: %s", exc)
        return True

    # The wait above is part of the deadline, not extra time on top of it. A
    # slow link can spend it down to nothing before the first card appears, and
    # the caller sized this deadline to fit a whole search inside one tool call.
    hard_deadline = started + deadline
    if time.monotonic() >= hard_deadline:
        logger.debug("Deadline spent waiting for the first job card, skipping scroll")
        return False

    # Every wait is a sleep here and every look at the page is one synchronous
    # step, so a cancel lands between steps and the next one is never sent.
    # Moving a wait back into the page puts a loop there that outlives the
    # cancel; see `_RAIL_STEP_JS`.
    holder: JSHandle | None = None
    try:
        holder = await page.evaluate_handle(_NEW_HOLDER_JS)
        latest = await _rail_step(page, holder, scroll=False)
        status = latest.get("status")
        if status == "gone":
            logger.debug("Job card link disappeared before evaluate, skipping scroll")
            return False
        if status == "no-container":
            logger.debug("No scrollable container found for job sidebar")
            return False

        async def grew_since(before: dict[str, Any], budget: float) -> bool:
            nonlocal latest
            until = min(time.monotonic() + budget, hard_deadline)
            while time.monotonic() < until:
                await asyncio.sleep(poll_interval)
                now = await _rail_step(page, holder, scroll=False)
                if now.get("status") != "ok":
                    # A re-render can leave no rail for a moment. That is not
                    # growth, and the next step picks whatever replaced it.
                    continue
                latest = now
                # Growth is a larger id count or a taller rail, measured on
                # the rail the last step held while it still ties. A rail a
                # re-render replaced is measured in its successor, and
                # adopting that successor is not growth by itself: a
                # framework that re-renders the same cards would otherwise
                # spend one of `max_scrolls` per render and end the page
                # while the batch it waited for is in flight.
                # A virtualized rail that swapped its ids while holding both
                # steady would read as exhausted here; LinkedIn has not been
                # observed doing that, and no sample pins it either way.
                if now["cards"] > before["cards"] or now["height"] > before["height"]:
                    return True
            return False

        started_with = latest["cards"]
        budget = settle_timeout
        scrolls = 0
        timed_out = False
        capped_out = False

        while True:
            if scrolls >= max_scrolls:
                capped_out = True
                break
            if time.monotonic() >= hard_deadline:
                timed_out = True
                break

            round_started = time.monotonic()
            before = await _rail_step(page, holder, scroll=True)
            if before.get("status") == "ok":
                latest = before
            else:
                before = latest
            grew = await grew_since(before, budget)
            if not grew:
                # One confirmation round at the full budget: a batch slower
                # than the shrunken budget is not an empty rail.
                await _rail_step(page, holder, scroll=True)
                grew = await grew_since(before, settle_timeout)
            if not grew:
                timed_out = time.monotonic() >= hard_deadline
                break

            took = time.monotonic() - round_started
            budget = min(settle_timeout, max(min_budget, took * 3))
            scrolls += 1
    except Exception as exc:  # noqa: BLE001
        # Scrolling is best effort: a navigation or a destroyed context during
        # a step must not discard the page the caller is about to read.
        logger.warning("Job sidebar scroll failed, page may be short: %s", exc)
        return True
    finally:
        # Also on a cancel, after any scroll it interrupted has landed.
        if holder is not None:
            await _release(holder)

    logger.debug(
        "Job sidebar holds %d cards, %+d from %d scrolls%s",
        latest["cards"],
        latest["cards"] - started_with,
        scrolls,
        " (deadline)" if timed_out else " (scroll cap reached)" if capped_out else "",
    )
    return False


async def handle_modal_close(page: Page) -> bool:
    """Close any popup modals that might be blocking content.

    Returns:
        True if a modal was closed, False otherwise
    """
    try:
        close_button = page.locator(
            'button[aria-label="Dismiss"], '
            'button[aria-label="Close"], '
            "button.artdeco-modal__dismiss"
        ).first

        if await close_button.is_visible(timeout=1000):
            async with linkedin_element(close_button, timeout=1000) as button:
                await button.click()
            await asyncio.sleep(0.5)
            logger.debug("Closed modal")
            return True
    except PlaywrightTimeoutError:
        pass
    except OffLinkedInLandingError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.debug("Error closing modal: %s", e)

    return False
